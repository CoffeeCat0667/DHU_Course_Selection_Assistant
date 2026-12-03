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
    "- courses：字符串数组。只填**本轮**用户明确点名的课程名称或 6 位课程代码；"
    "上一轮方案里的课程由程序自动保留，不要重复填进来；"
    "没点名、或说「任意 / 随便 / 都行」就给 []。\n"
    "- exclude：字符串数组。用户明确说不要选的课程名称或代码"
    "（例如「不要选计算思维、概率论」→ [\"计算思维\", \"概率论\"]）；没提给 []。\n"
    "- avoid_days：字符串数组，取值只能是 周一/周二/周三/周四/周五/周六/周日；"
    "用户不想上课的星期。\n"
    "- avoid_periods：整数数组，取值 1-13；用户不想上课的节次。"
    "「早八」只指第 1 节（8:15 开始），对应 [1] 或 [1,2]，绝不能填 3、4 节；"
    "只有用户明确说「上午都别排」才用 [1,2,3,4]。\n"
    "- max_credit：数字或 null。学分目标：「至少 6 学分」「不超过 6 学分」「凑 6 学分」都填 6；"
    "没提给 null。\n"
    "- course_count：整数或 null。用户明确要几门课（「再选一门」→ 1，「选两门」→ 2）；"
    "没提给 null。\n"
    "- question：字符串或 null。只有当 courses、max_credit、course_count 全为空时，"
    "才用一句中文提问，并给出具体可选项"
    "（例如「要按必修缺口随便选 1 门，还是凑到某个学分数？」）；其余情况一律给 null。\n"
    "- reset：布尔。用户说「只要 / 全部换成 / 重新排」等要丢弃上一轮方案时给 true，"
    "否则给 false。\n"
    "多轮修正时，把上一轮约束与本轮反馈合并，输出合并后的完整 JSON；"
    "上一轮排除过的课程要保留在 exclude 里，除非用户明确说可以选。"
)


class AgentError(Exception):
    """Agent 无法继续；消息可直接展示给用户。"""


def parse_requirements(llm_cfg: dict, text: str, previous: dict | None = None,
                       feedback: str = "", previous_plan: list | None = None) -> dict:
    """自然语言 → 结构化约束。"""
    base = (llm_cfg or {}).get("base_url", "")
    key = (llm_cfg or {}).get("api_key", "")
    model = (llm_cfg or {}).get("model", "")
    if not (base and key and model):
        raise AgentError("「配置」页未填完 LLM 的 baseURL / API Key / 模型")

    user = (text or "").strip() or "（无）"
    if previous:
        context = {k: v for k, v in previous.items() if k not in ("courses", "reset")}
        if context:
            user += "\n\n上一轮约束（不含 courses）：" + json.dumps(context, ensure_ascii=False)
    if previous_plan:
        plan_text = "；".join(
            f"{c.get('code')} {c.get('name') or ''}" for c in previous_plan[:40])
        user += ("\n\n上一轮方案：" + plan_text
                 + "\n默认保留上一轮方案中的课程；用户说「加 / 也加上 / 再加」"
                   "就在保留的基础上追加；只有明确说「不要 / 去掉 / 删除 / 只要」时才移除。")
    if feedback:
        user += "\n\n本轮修正意见：" + feedback

    reply = llm.chat_once(base, key, model,
                          [{"role": "system", "content": SYSTEM_PROMPT},
                           {"role": "user", "content": user}],
                          temperature=0.0)
    return _clamp_early_eight(normalize_constraints(_loads(reply)), text, feedback)


def _clamp_early_eight(constraints: dict, *texts) -> dict:
    """「早八」只约束第 1 节（最多到第 2 节），避免模型把上午 1-4 节全排除。"""
    haystack = "".join(str(t or "") for t in texts)
    if "早八" in haystack and "上午" not in haystack:
        periods = {1} | {p for p in constraints.get("avoid_periods") or [] if p <= 2}
        constraints["avoid_periods"] = sorted(periods)
    return constraints


MAP_PROMPT = (
    "你是课程名称匹配器。用户常用简称、漏写括号或中文数字来指代课程"
    "（例如「大学物理一」「大学物理A1」都可能是「大学物理A(1)」）。\n"
    "下面给你课程目录（每行：代码 名称）和两组词：想选的课程、想排除的课程。\n"
    "请把每个词映射到目录中最匹配的课程代码；无法确定就给 null，不要猜。\n"
    "只输出 JSON，不要解释：\n"
    "{\"courses\": {\"词\": \"代码或null\"}, \"exclude\": {\"词\": \"代码或null\"}}\n"
    "6 位数字词直接原样作为代码返回；只能使用目录里出现过的代码。"
)


def map_courses(llm_cfg: dict, constraints: dict, catalog: list[dict],
                limit: int = 400) -> dict:
    """让模型把用户说的课程名映射到目录代码；返回 {courses: {...}, exclude: {...}}。"""
    tokens_c = [str(t) for t in constraints.get("courses") or []]
    tokens_x = [str(t) for t in constraints.get("exclude") or []]
    if not tokens_c and not tokens_x:
        return {"courses": {}, "exclude": {}}

    base = (llm_cfg or {}).get("base_url", "")
    key = (llm_cfg or {}).get("api_key", "")
    model = (llm_cfg or {}).get("model", "")
    if not (base and key and model):
        return {"courses": {}, "exclude": {}}

    lines = [f"{c.get('code')} {c.get('name')}" for c in (catalog or [])[:limit]]
    user = ("课程目录：\n" + "\n".join(lines)
            + "\n\n想选的课程：" + json.dumps(tokens_c, ensure_ascii=False)
            + "\n想排除的课程：" + json.dumps(tokens_x, ensure_ascii=False))
    reply = llm.chat_once(base, key, model,
                          [{"role": "system", "content": MAP_PROMPT},
                           {"role": "user", "content": user}],
                          temperature=0.0)
    return _clean_mapping(_loads(reply), catalog)


def _clean_mapping(raw: dict, catalog: list[dict]) -> dict:
    valid = {str(c.get("code")) for c in catalog or []}
    result = {"courses": {}, "exclude": {}}
    for field in ("courses", "exclude"):
        block = (raw or {}).get(field)
        if not isinstance(block, dict):
            continue
        for token, code in block.items():
            token = str(token).strip()
            if not token:
                continue
            text = str(code).strip() if code is not None else ""
            if re.fullmatch(r"\d{6}", text):
                result[field][token] = text
            elif text in valid:
                result[field][token] = text
            else:
                result[field][token] = None
    return result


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

    exclude = []
    for token in (raw or {}).get("exclude") or []:
        token = str(token).strip()
        if token:
            exclude.append(token)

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
        "exclude": list(dict.fromkeys(exclude)),
        "reset": bool((raw or {}).get("reset")),
        "avoid_days": list(dict.fromkeys(days)),
        "avoid_periods": sorted(set(periods)),
        "max_credit": credit,
        "course_count": count,
        "question": question or None,
    }


def resolve_courses(constraints: dict, catalog: list[dict],
                    selected_codes: set[str],
                    mapping: dict | None = None) -> dict:
    """课程名/代码 → 目录条目。

    优先用模型给出的映射（mapping）；模型没给的词才用本地精确/子串兜底。
    """
    items, unresolved, skipped = [], [], []
    seen: set[str] = set()
    by_code = {str(c.get("code")): c for c in catalog or []}
    course_map = (mapping or {}).get("courses") or {}
    exclude_map = (mapping or {}).get("exclude") or {}

    exclude_codes = {str(v) for v in exclude_map.values() if v}
    exclude = list(constraints.get("exclude") or []) + sorted(exclude_codes)

    for token in constraints.get("courses") or []:
        token = str(token)
        if re.fullmatch(r"\d{6}", token):
            hit = {"code": token, "name": "", "credit": None,
                   "category": "", "plan": "", "source": "code"}
        elif token in course_map:
            code = course_map[token]
            if not code:
                unresolved.append(token)
                continue
            hit = dict(by_code.get(str(code)) or {"code": str(code), "name": "",
                                                  "credit": None, "category": "",
                                                  "plan": ""})
            hit["source"] = "catalog" if hit.get("name") else "code"
        else:
            hit = _match(token, catalog)
            if hit is None:
                unresolved.append(token)
                continue
        if _is_excluded(hit, exclude):
            skipped.append(f"{hit.get('name') or token}（已排除）")
            continue
        code = hit["code"]
        if code in selected_codes:
            skipped.append(f"{hit.get('name') or token}（已选过，跳过）")
            continue
        if code in seen:
            continue
        seen.add(code)
        items.append(hit)
    return {"items": items, "unresolved": unresolved, "skipped": skipped,
            "exclude_codes": sorted(exclude_codes)}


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


def _mentioned(token: str, text: str) -> bool:
    """本轮消息是否提到这门课（允许简称：任意相邻两字命中即可）。"""
    token, text = str(token or ""), str(text or "")
    if not token or not text:
        return False
    if token in text:
        return True
    if len(token) < 2:
        return False
    return any(token[i:i + 2] in text for i in range(len(token) - 1))


def _norm(text) -> str:
    return re.sub(r"\s+", "", str(text or ""))


def _is_excluded(course: dict, exclude, exclude_codes=None) -> bool:
    """课程是否命中「不要选」列表（代码或名称子串匹配）。"""
    code = _norm((course or {}).get("code"))
    if code and exclude_codes and code in {_norm(c) for c in exclude_codes}:
        return True
    if not exclude:
        return False
    name = _norm((course or {}).get("name"))
    for token in exclude:
        text = _norm(token)
        if not text:
            continue
        if text == code or text in name:
            return True
    return False


def auto_fill(groups: list[dict], max_credit: float | None,
              selected_codes: set[str] | None = None,
              count: int | None = None,
              exclude=None, exclude_codes=None) -> list[dict]:
    """必修补足：按学分目标或门数目标，从必修缺口里挑课。

    selected_codes 里的课程本学期已经选过，必须跳过；exclude 里的课程不选。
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
            if _is_excluded(course, exclude, exclude_codes):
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
                         "explicit": item.get("source") in ("catalog", "code"),
                         "_blocked_avoid": blocked_avoid,
                         "_blocked_occupied": blocked_occupied,
                         "_blocked_cross": blocked_cross})

    def _rank(item):
        if item.get("explicit"):
            return 0
        return 1 if item.get("source") == "previous" else 2

    def _greedy(order_key, section_key):
        kept: list = []
        used = set(occupied)
        for item in sorted(prepared, key=order_key):
            for section in sorted(item["_candidates"], key=section_key):
                cells = section_cells(section)
                if not (cells & used):
                    used |= cells
                    kept.append(item)
                    break
        return kept

    def _by_few(section):
        return (bool(section.get("full")), len(section_cells(section)))

    def _by_room(section):
        return (bool(section.get("full")),
                -(int(section.get("capacity") or 0) - int(section.get("enrolled") or 0)))

    # 多试几种顺序，取“学分最多、门数最多”的那组，避免只按候选数丢课
    options = [
        _greedy(lambda c: (_rank(c), -float(c.get("credit") or 0),
                           len(c["_candidates"])), _by_room),
        _greedy(lambda c: (_rank(c), -float(c.get("credit") or 0),
                           len(c["_candidates"])), _by_few),
        _greedy(lambda c: (_rank(c), -(float(c.get("credit") or 0)
                                       / max(1, len(c["_candidates"])))), _by_room),
    ]
    remaining = max(options, key=lambda xs: (
        round(sum(float(c.get("credit") or 0) for c in xs), 2), len(xs)))

    chosen: dict = {}
    if not _solve(remaining, set(occupied), chosen):
        chosen = {}
        remaining = list(prepared)
        while remaining and not _solve(remaining, set(occupied), chosen):
            pool = [c for c in remaining if c.get("source") == "auto"]
            if not pool:
                pool = [c for c in remaining if not c.get("explicit")] or remaining
            victim = min(pool, key=lambda c: len(c["_candidates"]))
            remaining = [c for c in remaining if c is not victim]
            chosen.clear()
    kept_ids = {id(c) for c in remaining}
    dropped = [c for c in prepared if id(c) not in kept_ids]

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
    if auto:
        basis = ("你点名的课程优先，其余按必修学分缺口补足"
                 if constraints.get("courses")
                 else "按必修学分缺口，从计划学期最早、学分最小的课程开始补足")
    else:
        basis = "按你点名的课程/代码抓取本学期教学班"
    lines.append("选课依据：" + basis)

    rules = ["在满足避让且不与已选课程冲突的前提下，优先选择仍有余量的教学班"]
    if plan.get("home_campus"):
        rules.append(f"不排跨校区课程（当前校区：{plan['home_campus']}）")
    if constraints.get("avoid_days"):
        rules.append("避开 " + "、".join(constraints["avoid_days"]))
    if constraints.get("avoid_periods"):
        rules.append("避开第 " + "、".join(str(p) for p in constraints["avoid_periods"]) + " 节")
    lines.append("排课规则：" + "；".join(rules))
    if constraints.get("exclude"):
        lines.append("已排除：" + "、".join(constraints["exclude"]))
    aliases = plan.get("aliases") or {}
    if aliases:
        lines.append("名称识别：" + "；".join(
            f"{token} → {name}" for token, name in aliases.items()))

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
            elif source == "previous":
                why = "保留上一轮方案"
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
    assert parser.week_numbers("第1-16周") == set(range(1, 17))
    assert not parser.weeks_overlap("第1-8周", "第9-16周")
    assert parser.weeks_overlap("第1-8周", "第8-16周")
    assert _loads('```json\n{"a": 1}\n```') == {"a": 1}
    assert _mentioned("马克思主义基本原理", "马克思，凑到30学分")
    assert not _mentioned("马克思主义基本原理", "选大约30学分的课程，不要选早八")
    assert _mentioned("216011", "加 216011 这门")
    original_chat = llm.chat_once
    llm.chat_once = lambda *a, **k: '{"courses": {"大学物理一": "216061"}, "exclude": {}}'
    try:
        mapped = map_courses({"base_url": "x", "api_key": "k", "model": "m"},
                             {"courses": ["大学物理一"], "exclude": []},
                             [{"code": "216061", "name": "大学物理A(1)"}])
        assert mapped["courses"]["大学物理一"] == "216061", mapped
    finally:
        llm.chat_once = original_chat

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
    chosen_a = next(c for c in plan["courses"] if c["code"] == "A")
    assert chosen_a["section"]["class_no"] == "1", "有名额的班优先"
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
    assert normalize_constraints({"exclude": ["计算思维", "概率论"]})["exclude"] == [
        "计算思维", "概率论"]

    early = _clamp_early_eight(
        normalize_constraints({"avoid_periods": [1, 2, 3, 4]}), "别排早八")
    assert early["avoid_periods"] == [1, 2], early
    keep = _clamp_early_eight(
        normalize_constraints({"avoid_periods": [1, 2, 3, 4]}), "别排早八，上午都别排")
    assert keep["avoid_periods"] == [1, 2, 3, 4], keep

    groups = [{"category": "通识教育-必修课", "required": 10, "earned": 0,
               "courses": [{"code": "1", "name": "计算思维与人工智能", "credit": 3, "plan": "大一上"},
                           {"code": "2", "name": "概率论与数理统计", "credit": 3, "plan": "大二上"},
                           {"code": "3", "name": "材料力学", "credit": 4, "plan": "大二下"}]}]
    picks = auto_fill(groups, 30, set(), None, ["计算思维", "概率论"])
    assert [p["code"] for p in picks] == ["3"], picks
    resolved = resolve_courses({"courses": ["计算思维与人工智能", "材料力学"],
                                "exclude": ["计算思维"]},
                               [{"code": "1", "name": "计算思维与人工智能", "credit": 3},
                                {"code": "3", "name": "材料力学", "credit": 4}], set())
    assert [i["code"] for i in resolved["items"]] == ["3"], resolved
    assert any("已排除" in s for s in resolved["skipped"]), resolved

    physics = [{"code": "216061", "name": "大学物理A(1)", "credit": 3},
               {"code": "216062", "name": "大学物理A(2)", "credit": 3},
               {"code": "216063", "name": "大学物理实验A(1)", "credit": 1}]
    mapped = resolve_courses(
        {"courses": ["大学物理一", "大学物理A1"], "exclude": []},
        physics, set(),
        {"courses": {"大学物理一": "216061", "大学物理A1": "216061"}, "exclude": {}})
    assert [i["code"] for i in mapped["items"]] == ["216061"], mapped
    missing = resolve_courses(
        {"courses": ["大学物理一"], "exclude": []}, physics, set(),
        {"courses": {"大学物理一": None}, "exclude": {}})
    assert missing["unresolved"] == ["大学物理一"], missing
    excluded = resolve_courses(
        {"courses": ["大学物理A(1)"], "exclude": ["大物"]}, physics, set(),
        {"courses": {}, "exclude": {"大物": "216061"}})
    assert not excluded["items"] and excluded["skipped"], excluded
    clean = _clean_mapping({"courses": {"x": "216061", "y": "999999", "z": "BAD"},
                            "exclude": {"w": "216062"}}, physics)
    assert clean["courses"] == {"x": "216061", "y": "999999", "z": None}, clean
    assert clean["exclude"] == {"w": "216062"}, clean

    def one_slot(code, name, source):
        return {"code": code, "name": name, "credit": 2, "source": source,
                "detail": {"name": name, "credit": 2,
                           "sections": [{"class_no": code, "capacity": 10, "enrolled": 1,
                                         "full": False,
                                         "slots": [{"room": "松1", "periods": [(0, 1)]}]}]}}
    priority = schedule([one_slot("100001", "点名课", "catalog"),
                         one_slot("100002", "补足课", "auto")], set(), {})
    assert [c["code"] for c in priority["courses"]] == ["100001"], priority
    assert any(f["code"] == "100002" for f in priority["failures"]), priority

    keep_prev = schedule([one_slot("200001", "上一轮", "previous"),
                          one_slot("200002", "补足", "auto")], set(), {})
    assert [c["code"] for c in keep_prev["courses"]] == ["200001"], keep_prev
    three = schedule([one_slot("300001", "点名", "catalog"),
                      one_slot("300002", "上一轮", "previous"),
                      one_slot("300003", "补足", "auto")], set(), {})
    assert [c["code"] for c in three["courses"]] == ["300001"], three
    assert normalize_constraints({"reset": True})["reset"] is True

    orig_chat = llm.chat_once
    seen_user = {}
    def fake_chat(base, key, model, messages, temperature=0.0):
        seen_user["text"] = messages[1]["content"]
        return ('{"courses": ["大学物理一"], "exclude": [], "reset": false,'
                ' "avoid_days": [], "avoid_periods": [], "max_credit": null,'
                ' "course_count": null, "question": null}')
    llm.chat_once = fake_chat
    try:
        parse_requirements({"base_url": "x", "api_key": "k", "model": "m"},
                           "选课", None, "大学物理一也加上",
                           [{"code": "216061", "name": "大学物理A(1)"}])
        assert "上一轮方案" in seen_user["text"], seen_user
        assert "216061 大学物理A(1)" in seen_user["text"], seen_user
    finally:
        llm.chat_once = orig_chat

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
