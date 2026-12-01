"""选课 Agent 的纯逻辑：需求解析、课程解析、自动补足、排课。

LLM 只负责把自然语言变成结构化约束；排课全部是确定性算法，不交给模型。
不依赖 Qt，可单独运行自检：python agent.py
"""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor, as_completed

import llm
import parser

WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
PLAN_ORDER = {"大一上": 1, "大一下": 2, "大二上": 3, "大二下": 4,
              "大三上": 5, "大三下": 6, "大四上": 7, "大四下": 8}

SYSTEM_PROMPT = (
    "你是选课需求解析器。只输出一个 JSON 对象，不要输出解释、不要代码块。\n"
    "字段：\n"
    "- courses：字符串数组。用户明确点名的课程名称或 6 位课程代码；"
    "没点名、或说「任意 / 随便 / 都行」就给 []。\n"
    "- avoid_days：字符串数组，取值只能是 周一/周二/周三/周四/周五/周六/周日；"
    "用户不想上课的星期。\n"
    "- avoid_periods：整数数组，取值 1-13；用户不想上课的节次（不想上早八就是 1,2,3,4）。\n"
    "- max_credit：数字或 null。学分目标：「至少 6 学分」「不超过 6 学分」「凑 6 学分」都填 6；"
    "没提给 null。\n"
    "- course_count：整数或 null。用户明确要几门课（「再选一门」→ 1，「选两门」→ 2）；"
    "没提给 null。\n"
    "- question：字符串或 null。只有当 courses、max_credit、course_count 全为空时，"
    "才用一句中文提问，并给出具体可选项"
    "（例如「要按必修缺口随便选 1 门，还是凑到某个学分数？」）；其余情况一律给 null。\n"
    "多轮修正时，把上一轮约束与本轮反馈合并，输出合并后的完整 JSON。"
)


class AgentError(Exception):
    """Agent 无法继续；消息可直接展示给用户。"""


def parse_requirements(llm_cfg: dict, text: str, previous: dict | None = None,
                       feedback: str = "") -> dict:
    """自然语言 → 结构化约束。"""
    base = (llm_cfg or {}).get("base_url", "")
    key = (llm_cfg or {}).get("api_key", "")
    model = (llm_cfg or {}).get("model", "")
    if not (base and key and model):
        raise AgentError("「配置」页未填完 LLM 的 baseURL / API Key / 模型")

    user = (text or "").strip() or "（无）"
    if previous:
        user += "\n\n上一轮约束：" + json.dumps(previous, ensure_ascii=False)
    if feedback:
        user += "\n\n本轮修正意见：" + feedback

    reply = llm.chat_once(base, key, model,
                          [{"role": "system", "content": SYSTEM_PROMPT},
                           {"role": "user", "content": user}],
                          temperature=0.0)
    return normalize_constraints(_loads(reply))


def _loads(reply: str) -> dict:
    text = (reply or "").strip()
    fenced = re.search(r"```(?:json)?\s*(.+?)```", text, re.S)
    if fenced:
        text = fenced.group(1).strip()
    try:
        data = json.loads(text)
    except ValueError:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            raise AgentError("模型没有返回可解析的 JSON，请重试或换一个模型")
        try:
            data = json.loads(text[start:end + 1])
        except ValueError as exc:
            raise AgentError("模型返回的 JSON 无法解析：" + str(exc)) from exc
    if not isinstance(data, dict):
        raise AgentError("模型返回的不是 JSON 对象")
    return data


def normalize_constraints(raw: dict) -> dict:
    courses = []
    for token in (raw or {}).get("courses") or []:
        token = str(token).strip()
        if token:
            courses.append(token)

    days = [d for d in (raw or {}).get("avoid_days") or [] if d in WEEKDAYS]

    periods = []
    for value in (raw or {}).get("avoid_periods") or []:
        try:
            period = int(value)
        except (TypeError, ValueError):
            continue
        if 1 <= period <= 13:
            periods.append(period)

    credit = (raw or {}).get("max_credit")
    try:
        credit = float(credit) if credit not in (None, "", 0, "0") else None
    except (TypeError, ValueError):
        credit = None
    if credit is not None and credit <= 0:
        credit = None

    question = (raw or {}).get("question")
    question = question.strip() if isinstance(question, str) else ""
    if question.lower() in ("null", "none", "无", ""):
        question = ""

    count = (raw or {}).get("course_count")
    try:
        count = int(count) if count not in (None, "", 0, "0") else None
    except (TypeError, ValueError):
        count = None
    if count is not None and count <= 0:
        count = None

    return {
        "courses": list(dict.fromkeys(courses)),
        "avoid_days": list(dict.fromkeys(days)),
        "avoid_periods": sorted(set(periods)),
        "max_credit": credit,
        "course_count": count,
        "question": question or None,
    }


def resolve_courses(constraints: dict, catalog: list[dict],
                    selected_codes: set[str]) -> dict:
    """课程名/代码 → 目录条目。代码可以不在目录里（现场抓取）。"""
    items, unresolved, skipped = [], [], []
    seen: set[str] = set()
    for token in constraints.get("courses") or []:
        hit = _match(token, catalog)
        if hit is None:
            unresolved.append(token)
            continue
        code = hit["code"]
        if code in selected_codes:
            skipped.append(f"{hit.get('name') or token}（本学期已选）")
            continue
        if code in seen:
            continue
        seen.add(code)
        items.append(hit)
    return {"items": items, "unresolved": unresolved, "skipped": skipped}


def _match(token: str, catalog: list[dict]) -> dict | None:
    text = _norm(token)
    if not text:
        return None
    if re.fullmatch(r"\d{6}", text):
        return {"code": text, "name": "", "credit": None,
                "category": "", "plan": "", "source": "code"}
    exact = [c for c in catalog if _norm(c.get("name")) == text]
    if exact:
        return dict(exact[0], source="catalog")
    partial = [c for c in catalog
               if text in _norm(c.get("name")) or _norm(c.get("name")) in text]
    if partial:
        best = min(partial, key=lambda c: len(str(c.get("name"))))
        return dict(best, source="catalog")
    return None


def _norm(text) -> str:
    return re.sub(r"\s+", "", str(text or ""))


def auto_fill(groups: list[dict], max_credit: float | None,
              selected_codes: set[str] | None = None,
              count: int | None = None) -> list[dict]:
    """必修补足：按学分目标或门数目标，从必修缺口里挑课。

    selected_codes 里的课程本学期已经选过，必须跳过。
    """
    if not max_credit and not count:
        return []
    skip = {str(code) for code in (selected_codes or ())}
    picks: list[dict] = []
    total = 0.0
    for group in groups or []:
        if "必修" not in str(group.get("category") or ""):
            continue
        required, earned = group.get("required"), group.get("earned") or 0.0
        if required is not None:
            try:
                if float(required) - float(earned) <= 0:
                    continue
            except (TypeError, ValueError):
                pass
        courses = sorted(
            group.get("courses") or [],
            key=lambda c: (PLAN_ORDER.get(str(c.get("plan")), 99),
                           float(c.get("credit") or 0)))
        for course in courses:
            if str(course.get("code")) in skip:
                continue
            credit = float(course.get("credit") or 0)
            if max_credit and total + credit > max_credit:
                continue
            picks.append(dict(course, source="auto",
                              category=group.get("category", "")))
            total += credit
            if count and len(picks) >= count:
                return picks
            if max_credit and total >= max_credit:
                return picks
    return picks


def fetch_details(codes: list[str], fetcher, workers: int = 4):
    """并发现场抓取课程明细，返回 (details, failed)。"""
    details: dict = {}
    failed: dict = {}
    codes = list(dict.fromkeys(codes))
    if not codes:
        return details, failed
    pool = ThreadPoolExecutor(max_workers=max(1, workers))
    try:
        futures = {pool.submit(fetcher, code): code for code in codes}
        for future in as_completed(futures):
            code = futures[future]
            try:
                details[code] = future.result()
            except Exception as exc:
                failed[code] = str(exc) or type(exc).__name__
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return details, failed


def schedule(items: list[dict], occupied: set, constraints: dict,
             home_campus: str = "") -> dict:
    """每门课选一个教学班，保证 (星期, 节次) 不重叠；不排跨校区课程。

    items: [{code, name, credit, detail:{sections:[...]}}]
    occupied: 已选课程占用的 {(day, period)}
    home_campus: 当前校区（松江 / 延安路），为空则不限制
    """
    avoid_days = {WEEKDAYS.index(name) for name in constraints.get("avoid_days") or []
                  if name in WEEKDAYS}
    avoid_periods = set(constraints.get("avoid_periods") or [])

    prepared: list[dict] = []
    for item in items:
        sections = (item.get("detail") or {}).get("sections") or []
        candidates = []
        blocked_avoid = 0
        blocked_occupied = 0
        blocked_cross = 0
        for section in sections:
            camps = section_campuses(section)
            if parser.is_cross_campus(camps, home_campus):
                blocked_cross += 1
                continue
            cells = section_cells(section)
            if (any(day in avoid_days for day, _period in cells)
                    or any(period in avoid_periods for _day, period in cells)):
                blocked_avoid += 1
                continue
            if cells & occupied:
                blocked_occupied += 1
                continue
            candidates.append(section)
        candidates.sort(key=lambda s: (
            bool(s.get("full")),
            -(int(s.get("capacity") or 0) - int(s.get("enrolled") or 0)),
            len(s.get("slots") or []),
        ))
        prepared.append({**item, "_candidates": candidates,
                         "_blocked_avoid": blocked_avoid,
                         "_blocked_occupied": blocked_occupied,
                         "_blocked_cross": blocked_cross})

    chosen: dict = {}
    remaining = list(prepared)
    dropped: list[dict] = []
    while remaining and not _solve(remaining, set(occupied), chosen):
        victim = min(remaining, key=lambda c: len(c["_candidates"]))
        remaining = [c for c in remaining if c is not victim]
        dropped.append(victim)
        chosen.clear()

    placed = []
    for item in remaining:
        section = chosen.get(item["code"])
        if section is None:
            dropped.append(item)
            continue
        name = (item.get("detail") or {}).get("name") or item.get("name") or item["code"]
        credit = (item.get("detail") or {}).get("credit") or item.get("credit") or 0.0
        placed.append({"code": item["code"], "name": name,
                       "credit": float(credit), "section": section,
                       "source": item.get("source", ""),
                       "plan": item.get("plan", ""),
                       "category": item.get("category", ""),
                       "candidate_count": len(item.get("_candidates") or [])})

    failures = []
    for item in dropped:
        detail = item.get("detail") or {}
        if not detail.get("sections"):
            if item.get("fetch_error"):
                reason = "获取失败：" + item["fetch_error"]
            else:
                reason = "本学期不开课" if detail else "获取失败"
        elif item.get("_candidates"):
            reason = "与其他课程时间冲突，无法排入"
        elif (item.get("_blocked_cross") and not item.get("_blocked_avoid")
              and not item.get("_blocked_occupied")):
            other = (parser.CAMPUS_YANAN if home_campus == parser.CAMPUS_SONGJIANG
                     else parser.CAMPUS_SONGJIANG)
            reason = f"跨校区（{other}）"
        elif item.get("_blocked_avoid") and not item.get("_blocked_occupied"):
            reason = "教学班都被避让规则排除"
        elif item.get("_blocked_occupied") and not item.get("_blocked_avoid"):
            reason = "与已选课程时间冲突"
        else:
            reason = "教学班都被避让规则或已选课程排除"
        failures.append({"code": item["code"],
                         "name": detail.get("name") or item.get("name") or item["code"],
                         "reason": reason})

    cross = sum(1 for item in dropped
                if item.get("_blocked_cross") and not item.get("_candidates"))
    other_campus = ""
    if home_campus:
        other_campus = (parser.CAMPUS_YANAN if home_campus == parser.CAMPUS_SONGJIANG
                        else parser.CAMPUS_SONGJIANG)
    return {
        "courses": placed,
        "failures": failures,
        "credits": round(sum(p["credit"] for p in placed), 2),
        "full_count": sum(1 for p in placed if p["section"].get("full")),
        "home_campus": home_campus,
        "cross_count": cross,
        "cross_campus": other_campus,
    }


def section_campuses(section: dict) -> set:
    camps: set = set()
    for slot in (section or {}).get("slots") or []:
        camp = parser.room_campus(slot.get("room"))
        if camp:
            camps.add(camp)
    return camps


def explain(constraints: dict, plan: dict, auto: bool = False,
            unresolved=None, skipped=None) -> str:
    """用确定性文本解释方案：目标、实际、依据，以及未达成的原因。"""
    courses = plan.get("courses") or []
    failures = plan.get("failures") or []
    credits = float(plan.get("credits") or 0)
    count = len(courses)

    goals = []
    if constraints.get("max_credit"):
        goals.append(f"{float(constraints['max_credit']):g} 学分")
    if constraints.get("course_count"):
        goals.append(f"{int(constraints['course_count'])} 门")
    if constraints.get("courses"):
        goals.append("指定课程 " + "、".join(str(x) for x in constraints["courses"]))

    lines = ["目标：" + ("；".join(goals) if goals else "未指定")]
    lines.append(f"实际：{count} 门 / {credits:g} 学分")
    lines.append("选课依据：" + (
        "按必修学分缺口，从计划学期最早、学分最小的课程开始补足"
        if auto else "按你点名的课程/代码抓取本学期教学班"))

    rules = ["在满足避让且不与已选课程冲突的前提下，优先选择仍有余量的教学班"]
    if plan.get("home_campus"):
        rules.append(f"不排跨校区课程（当前校区：{plan['home_campus']}）")
    if constraints.get("avoid_days"):
        rules.append("避开 " + "、".join(constraints["avoid_days"]))
    if constraints.get("avoid_periods"):
        rules.append("避开第 " + "、".join(str(p) for p in constraints["avoid_periods"]) + " 节")
    lines.append("排课规则：" + "；".join(rules))

    if courses:
        lines.append("选课明细：")
        for course in courses:
            section = course.get("section") or {}
            source = str(course.get("source") or "")
            if source == "auto":
                why = "必修缺口补足"
                extra = " / ".join(x for x in (course.get("category"), course.get("plan")) if x)
                if extra:
                    why += f"（{extra}）"
            elif source == "catalog":
                why = "你点名指定（目录匹配）"
            elif source == "code":
                why = "你点名指定（课程代码）"
            else:
                why = "指定课程"

            bits = []
            seq = section.get("seq") or section.get("class_no")
            if seq:
                bits.append(f"教学班 {seq}")
            if section.get("teacher"):
                bits.append(str(section["teacher"]))
            when = " ".join(x for slot in section.get("slots") or []
                            for x in (slot.get("weeks"), slot.get("time"),
                                      slot.get("room")) if x)
            if when:
                bits.append(when)
            count = int(course.get("candidate_count") or 0)
            if count == 1:
                bits.append("唯一符合条件的教学班")
            elif count > 1:
                bits.append(f"候选 {count} 个教学班中优先选此班")
            if section.get("full"):
                bits.append("该班已满，确认后进入抢课")

            lines.append(
                f"- {course.get('name') or course['code']}（{course['code']}，"
                f"{float(course.get('credit') or 0):g} 学分）：{why}"
                + ("；" + "；".join(bits) if bits else ""))

    gaps = []
    if constraints.get("max_credit"):
        need = float(constraints["max_credit"]) - credits
        if need > 1e-6:
            gaps.append(f"比目标学分少 {need:g}")
    if constraints.get("course_count"):
        need = int(constraints["course_count"]) - count
        if need > 0:
            gaps.append(f"比目标门数少 {need} 门")

    reasons = []
    not_open = sum(1 for f in failures
                   if "本学期不开课" in f.get("reason", "") or "获取失败" in f.get("reason", ""))
    conflicts = sum(1 for f in failures if "时间冲突" in f.get("reason", ""))
    avoided = sum(1 for f in failures if "避让" in f.get("reason", ""))
    if not_open:
        reasons.append(f"{not_open} 门课程本学期不开课或查询不到")
    if conflicts:
        reasons.append(f"{conflicts} 门与已选课程或其他课程时间冲突")
    if avoided:
        reasons.append(f"{avoided} 门被避让规则排除")
    if plan.get("cross_count"):
        reasons.append(f"{plan['cross_count']} 门在{plan.get('cross_campus') or '其他'}校区"
                       "（跨校区已排除）")
    if unresolved:
        reasons.append("未识别的课程：" + "、".join(unresolved))
    if skipped:
        reasons.append("已跳过：" + "、".join(skipped))

    if gaps:
        lines.append("未达成：" + "；".join(gaps))
        if auto:
            reasons.append("可补的必修课已用尽（或剩余学分放不下任何一门）")
        if reasons:
            lines.append("原因：" + "；".join(reasons))
    elif reasons:
        lines.append("说明：" + "；".join(reasons))
    else:
        lines.append("已满足要求")

    full_count = plan.get("full_count", 0)
    if full_count:
        lines.append(f"{full_count} 门所选教学班已满，确认后加入 FQTS 抢课")
    return "\n".join(lines)


def _solve(courses: list[dict], occupied: set, chosen: dict) -> bool:
    if not courses:
        return True
    course = min(courses, key=lambda c: len(c["_candidates"]))
    rest = [c for c in courses if c is not course]
    for section in course["_candidates"]:
        cells = section_cells(section)
        if cells & occupied:
            continue
        chosen[course["code"]] = section
        if _solve(rest, occupied | cells, chosen):
            return True
        chosen.pop(course["code"], None)
    return False


def section_cells(section: dict) -> set:
    cells = set()
    for slot in section.get("slots") or []:
        for pair in slot.get("periods") or []:
            cells.add(tuple(pair))
    return cells


def occupied_from_selected(courses: list[dict]) -> set:
    """已选课程占用的 (星期, 节次)。"""
    occupied = set()
    for course in courses or []:
        for slot in course.get("slots") or []:
            for pair in slot.get("periods") or []:
                occupied.add(tuple(pair))
    return occupied


# ---------------------------------------------------------------------------
# 自检：python agent.py
# ---------------------------------------------------------------------------
def _selfcheck() -> None:
    sec_a = {"class_no": "1", "capacity": 10, "enrolled": 2, "full": False,
             "slots": [{"periods": [(0, 1)]}]}
    sec_b = {"class_no": "2", "capacity": 10, "enrolled": 10, "full": True,
             "slots": [{"periods": [(0, 1)]}]}
    items = [
        {"code": "A", "name": "甲", "credit": 2,
         "detail": {"name": "甲", "credit": 2, "sections": [sec_b, sec_a]}},
        {"code": "B", "name": "乙", "credit": 3,
         "detail": {"name": "乙", "credit": 3,
                    "sections": [{"class_no": "3", "capacity": 5, "enrolled": 0,
                                  "full": False, "slots": [{"periods": [(1, 2)]}]}]}},
    ]
    plan = schedule(items, {(2, 3)}, {"avoid_days": [], "avoid_periods": []})
    assert len(plan["courses"]) == 2, plan
    assert plan["courses"][0]["section"]["class_no"] == "1", "有名额的班优先"
    assert plan["full_count"] == 0

    clash = schedule([items[0]], {(0, 1)}, {})
    assert not clash["courses"] and clash["failures"][0]["reason"] == "与已选课程时间冲突"

    avoid = schedule([items[0]], set(), {"avoid_days": ["周一"]})
    assert not avoid["courses"], "避让规则应按硬约束生效"

    assert section_cells({"slots": [{"periods": [(2, 7), (2, 8)]}]}) == {(2, 7), (2, 8)}

    catalog = [{"code": "230071", "name": "中国近现代史纲要", "credit": 3,
                "category": "通识教育-必修课", "plan": "大一上"}]
    assert _match("中国近现代史", catalog)["code"] == "230071"
    assert _match("230071", catalog)["code"] == "230071"
    assert _match("不存在", catalog) is None

    groups = [{"category": "通识教育-必修课", "required": 10, "earned": 3,
               "courses": [{"code": "1", "name": "甲", "credit": 3, "plan": "大一下"},
                           {"code": "2", "name": "乙", "credit": 4, "plan": "大一上"}]},
              {"category": "专业基础-选修课", "required": 10, "earned": 0,
               "courses": [{"code": "3", "name": "丙", "credit": 2, "plan": "大一上"}]}]
    picked = auto_fill(groups, 5)
    assert [c["code"] for c in picked] == ["2"], picked
    picked = auto_fill(groups, 5, {"2"})
    assert [c["code"] for c in picked] == ["1"], picked
    assert auto_fill(groups, 5, {"1", "2"}) == []
    assert [c["code"] for c in auto_fill(groups, None, None, 1)] == ["2"]
    assert len(auto_fill(groups, None, None, 2)) == 2

    assert normalize_constraints({"courses": ["x"], "avoid_periods": [0, 3, 14]})[
        "avoid_periods"] == [3]
    assert normalize_constraints(
        {"courses": [], "question": "要凑多少学分？"})["question"] == "要凑多少学分？"
    assert normalize_constraints({"question": None})["question"] is None
    assert normalize_constraints({"question": "null"})["question"] is None
    assert normalize_constraints({"course_count": "2"})["course_count"] == 2
    assert normalize_constraints({"course_count": 0})["course_count"] is None

    yanan = {"class_no": "9", "capacity": 50, "enrolled": 1, "full": False,
             "slots": [{"room": "4教201", "periods": [(0, 5)]}]}
    cross = schedule([{"code": "X", "name": "x", "credit": 2,
                       "detail": {"name": "x", "credit": 2, "sections": [yanan]}}],
                     set(), {}, "松江")
    assert not cross["courses"], cross
    assert cross["failures"][0]["reason"] == "跨校区（延安路）", cross
    assert cross["cross_count"] == 1 and cross["cross_campus"] == "延安路"
    same = schedule([{"code": "Y", "name": "y", "credit": 2,
                      "detail": {"name": "y", "credit": 2,
                                 "sections": [{"class_no": "8", "capacity": 50,
                                               "enrolled": 1, "full": False,
                                               "slots": [{"room": "松2146",
                                                          "periods": [(0, 6)]}]}]}}],
                    set(), {}, "松江")
    assert len(same["courses"]) == 1, same

    short = {"courses": [{"code": "1", "credit": 3.0}], "credits": 3.0,
             "failures": [{"code": "9", "name": "缺课", "reason": "获取失败：本学期不开课"}],
             "full_count": 1}
    text = explain({"max_credit": 6, "course_count": None, "courses": [],
                    "avoid_days": [], "avoid_periods": [], "question": None},
                   short, auto=True)
    assert "比目标学分少 3" in text and "本学期不开课" in text, text
    assert "已满" in text
    met = explain({"max_credit": 2, "course_count": None, "courses": [],
                   "avoid_days": [], "avoid_periods": [], "question": None},
                  {"courses": [{"code": "1", "credit": 2.0}], "credits": 2.0,
                   "failures": [], "full_count": 0}, auto=True)
    assert "已满足要求" in met, met

    detail = {"courses": [{"code": "230071", "name": "史纲", "credit": 3.0,
                           "source": "auto", "category": "通识教育-必修课",
                           "plan": "大一上", "candidate_count": 2,
                           "section": {"seq": 16, "teacher": "吴荣", "full": True,
                                       "slots": [{"weeks": "第1-16周",
                                                  "time": "周四.10.11.12节",
                                                  "room": "松2146"}]}}],
              "credits": 3.0, "failures": [], "full_count": 1,
              "home_campus": "松江", "cross_count": 0, "cross_campus": "延安路"}
    text = explain({"max_credit": 6, "course_count": None, "courses": [],
                    "avoid_days": [], "avoid_periods": [], "question": None},
                   detail, auto=True)
    assert "选课明细" in text and "候选 2 个教学班中优先选此班" in text, text
    assert "该班已满" in text and "必修缺口补足" in text, text
    print("agent selfcheck ok")


if __name__ == "__main__":
    _selfcheck()
