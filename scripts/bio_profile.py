"""Optional documentary review of BIO packages. No experiment reconstruction, writes or network."""
import re
from collections import Counter
from fractions import Fraction

if __package__:
    from . import fact_review
    from .record_format import require, text
    from .review_sheet import fields
else:
    import fact_review
    from record_format import require, text
    from review_sheet import fields

RULE = "bio-document-review-v2"
# These cues allocate review work. They never deduct points or grant a pass.
_REPORTED = re.compile(
    r"(?:(?:原文|正文|原表|原件|结果段|原始?记录|原始?资料|附件|工作簿|记录中)"
    r"(?!未|没有|缺|不含|无法|无|仅供)(?:中|内|另|还|同时|明确|所|亦|另有|已经|已|有|一并|上|的|分别){0,3}"
    r"(?:记载|记为|写明|报告|所列|显示|列示|列出|注明|提到|载明|描述|称|写作|表述|标为|为准|可见|指出|给出|写有|标注))"
    r"|(?:本稿|本表|本材料|本包)(?:仅|收录|保留|纳入|归并|摘录|将)"
    r"|(?:结果段|原文|原始记录|工作簿)(?:的)?(?:说法|表述|描述|记录)"
    r"|(?:据|按|参照)(?:原文|结果段|原始记录|原件)(?:的|所|记|列|说|[，、：])"
)
_SAMPLING = re.compile(r"留样|取样|采样|样品分装|分装留存")
_COMMENT = re.compile(r"判读|读图|观察记录|图像比较|记录整理|条带比较|汇总|誊录|转写|结果说明|复述")
_CITATION = re.compile(r"^(?:详见|请见|参见|同上|见(?:附件|原件|原文|图\s*\d|表\s*\d))")


def screen(meta):
    """No feedback, filenames, identity, reviewer verdicts or scores enter this screen."""
    signals = []

    def add(code, keys):
        if keys:
            signals.append({"code": code, "fields": keys})

    rows = meta["steps"]
    if len(rows) < 3:
        add("short_record", ["steps"])
    repeats = [f"steps[{i}].name" for i, s in enumerate(rows) if _SAMPLING.search(s["name"])]
    if len(repeats) >= 2 and len(rows) - len(repeats) < 2:
        add("repeated_sampling", repeats)
    comments = [f"steps[{i}].name" for i, s in enumerate(rows) if _COMMENT.search(s["name"])]
    if comments and len(rows) - len(comments) < 3:
        add("interpretation_is_not_an_event", comments)
    normalized = [re.sub(r"[\W_]+", "", r["procedure"]).casefold() for r in rows]
    counts = Counter(normalized)
    add("same_action_text", [f"steps[{i}].procedure" for i, s in enumerate(normalized)
                            if s and counts[s] > 1])
    # Strip references and internal prompts by enumerating only scored body fields.
    body = [(k, v.strip()) for k, v, _ in fields(meta) if isinstance(v, str)]
    add("reported_speech", [k for k, v in body if _REPORTED.search(v)])
    add("citation_only", [k for k, v in body if _CITATION.search(v) and
                         len(re.split(r"[，。；：\n]", v.rstrip("。； "))) == 1])
    if not meta["design"]["planned_steps"]:
        add("plan_evidence_missing", ["design.planned_steps"])
    add("empty_inventory", ["conditions." + k for k in ("equipment", "materials", "consumables")
                           if not meta["conditions"][k]])
    codes = {s["code"] for s in signals}
    if codes & {"short_record", "repeated_sampling", "interpretation_is_not_an_event", "same_action_text"}:
        priority = "scope_review"
    elif codes & {"reported_speech", "citation_only"}:
        priority = "body_review"
    else:
        priority = "standard_review"
    return {"priority": priority, "signals": signals}


def extra_sheet(meta, signals):
    return {
        "rule": RULE,
        "standalone": {"status": "unknown", "source": "", "basis": ""},
        "events": {str(s["step_no"]): {"role": "unknown", "group": ""}
                   for s in meta["steps"]},
        "body": {k: "unknown" for k, _, _ in fields(meta)},
        "facts": fact_review.blank(),
        "signals": signals,
    }


def evaluate(meta, sheet, result):
    """A reviewer separates source truth, document completeness and distinct events."""
    hints = screen(meta)
    info = dict(rule=RULE, **hints)
    if sheet is None:
        return info
    info.update(base_status=result["status"], base_score=result["score"])
    detail = sheet.get("bio_review")
    if detail is None:
        info["issues"] = ["旧版底稿没有 BIO 专项裁决，重新核对同版材料"]
        return info
    require(isinstance(detail, dict) and detail.get("rule") == RULE, "BIO 规则版本不匹配")
    require(detail.get("signals") == hints["signals"], "BIO 检查提示与本版不符")
    events, coverage = detail.get("events"), detail.get("body")
    require(isinstance(events, dict) and events.keys() == sheet["step_evidence"].keys(),
            "BIO 事件范围不符")
    require(isinstance(coverage, dict) and coverage.keys() == sheet["decisions"].keys(),
            "BIO 正文字段范围不符")
    scope = detail.get("standalone")
    require(isinstance(scope, dict) and scope.get("status") in ("pass", "fail", "unknown", "conflict"),
            "BIO 完整性裁决无效")
    issues, groups = [], set()
    facts = fact_review.review(meta, detail.get("facts"), sheet["attachment_review"])
    info["facts"] = facts
    if facts["conflicts"]:
        issues.append("关键事实冲突，停止计分")
    if facts["unresolved"]:
        issues.append("关键事实未核清，暂停计分")
    if any(row.get("status") == "conflict" for row in sheet["decisions"].values()):
        issues.append("逐字段复核已确认事实冲突")
    if scope["status"] != "pass" or not (text(scope.get("source")) and text(scope.get("basis"))):
        issues.append("未确认本例独立起点、产出和同批覆盖边界")
    for key, event in events.items():
        require(isinstance(event, dict) and event.get("role") in
                ("event", "repeat", "interpretation", "context", "unknown"), "BIO 事件类型无效")
        evidence = sheet["step_evidence"][key]
        group = event.get("group")
        if event["role"] == "unknown":
            issues.append("待判事件 " + key)
        elif event["role"] == "event":
            if not (text(group) and evidence["status"] == "pass" and text(evidence.get("output"))):
                issues.append("缺独立事件标识或产出 " + key)
            else:
                groups.add(group.strip().casefold())
        elif event["role"] == "repeat" and not text(group):
            issues.append("重复项未关联原事件 " + key)
    for key, event in events.items():
        if event["role"] == "repeat" and text(event.get("group")) and event["group"].strip().casefold() not in groups:
            issues.append("重复项无法回指原事件 " + key)
    info["independent_events"] = len(groups)
    if len(groups) < 3:
        issues.append("不足三个独立事件，暂停计分")
    omissions, unknown, score = [], [], Fraction()
    for name, _, points in fields(meta):
        verdict = coverage[name]
        require(verdict in ("reported", "omitted", "disputed", "unknown", "base_fail"),
                "BIO 正文裁决无效 " + name)
        state = sheet["decisions"][name]["status"]
        if verdict == "base_fail":
            require(state == "fail", "BIO 不能以原扣分跳过已判通过字段 " + name)
        elif verdict in ("unknown", "disputed"):
            unknown.append(name)
        elif verdict == "omitted":
            omissions.append(name)
        elif state == "pass":
            score += points
    if unknown:
        issues.append("正文仍有待判或冲突字段 " + "、".join(unknown))
    info.update(issues=issues, omitted=omissions)
    # Omitted fields were explicitly judged by a reviewer. No inferred keyword deductions.
    if not issues and result["score"] is not None:
        info["document_score"] = round(float(score), 1)
        if score < 80 and "本地字段分低于 80" not in result.get("issues", []):
            issues.append("BIO 正文字段分低于 80")
    if omissions:
        issues.append("核实正文缺项 " + "、".join(omissions))
    return info


def apply(meta, expected, result, reviewed):
    profile = evaluate(meta, reviewed, result)
    expected["bio_review"] = extra_sheet(meta, profile["signals"])
    result["bio_profile"] = profile
    if reviewed is not None:
        result["score"] = profile.get("document_score")
        if profile["issues"]:
            result["status"] = "hold"
            result["issues"] = list(dict.fromkeys(result.get("issues", []) + profile["issues"]))
        result["deductions"] = list(dict.fromkeys(result.get("deductions", []) + profile.get("omitted", [])))
