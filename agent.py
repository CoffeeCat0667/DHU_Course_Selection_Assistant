"""选课 Agent 的纯逻辑：需求解析、课程解析、自动补足、排课。

LLM 只负责把自然语言变成结构化约束；排课全部是确定性算法，不交给模型。
不依赖 Qt，可单独运行自检：python agent.py
"""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor, as_completed

import llm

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
            picks.append(dict(course, source="auto"))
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


def schedule(items: list[dict], occupied: set, constraints: dict) -> dict:
    """每门课选一个教学班，保证 (星期, 节次) 不重叠。

    items: [{code, name, credit, detail:{sections:[...]}}]
    occupied: 已选课程占用的 {(day, period)}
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
        for section in sections:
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
                         "_blocked_occupied": blocked_occupied})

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
                       "credit": float(credit), "section": section})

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
        elif item.get("_blocked_avoid") and not item.get("_blocked_occupied"):
            reason = "教学班都被避让规则排除"
        elif item.get("_blocked_occupied") and not item.get("_blocked_avoid"):
            reason = "与已选课程时间冲突"
        else:
            reason = "教学班都被避让规则或已选课程排除"
        failures.append({"code": item["code"],
                         "name": detail.get("name") or item.get("name") or item["code"],
                         "reason": reason})

    return {
        "courses": placed,
        "failures": failures,
        "credits": round(sum(p["credit"] for p in placed), 2),
        "full_count": sum(1 for p in placed if p["section"].get("full")),
    }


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
    print("agent selfcheck ok")


if __name__ == "__main__":
    _selfcheck()
