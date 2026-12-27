"""Construct and reconcile a read-only local review. No model calls, no release."""
from collections import Counter
from fractions import Fraction
from hashlib import sha256
import re

if __package__:
    from . import audit_controls as controls
    from .record_format import FIELDS, require, text
else:
    import audit_controls as controls
    from record_format import FIELDS, require, text

RULE = "wetlab-field-qc-binary-v15"
GLOBAL = {"objective": 5, "design.summary": 1, "design.planned_steps": 4,
          "conditions.equipment": 2, "conditions.materials": 2,
          "conditions.consumables": 1, "conclusion": 5}
STEP = dict(zip(FIELDS, (10, 20, 20, 15, 5, 10)))


def fields(meta):
    for name, points in GLOBAL.items():
        value = meta
        for component in name.split("."):
            value = value[component]
        yield name, value, points
    for index, step in enumerate(meta["steps"]):
        for name, points in STEP.items():
            yield f"steps[{index}].{name}", step[name], Fraction(points, len(meta["steps"]))


def feedback_items(raw):
    """Preserve verbatim lines. A reference to an original is a cue, not a verdict."""
    content = raw.decode("utf-8-sig")
    section = re.search(r"^##\s*本版人工退回原文[ \t]*\r?\n([\s\S]*?)(?=^## |\Z)", content, re.M)
    body = section[1] if section else content
    items = {}
    for line in body.splitlines():
        if not line.strip() or line.startswith("# "):
            continue
        items[f"feedback:{len(items)+1}"] = {
            "quote": line,
            "check_source": bool(controls.PROOF.search(line) or
                                 re.search(r"独立(?:的)?(?:原|凭|证)|原件不足|独立性", line))}
    require(items, "没有可核对的返修原文")
    return items


def blank(**extra):
    return {"status": "unknown", "source": "", "basis": "", **extra}


def template(meta, fingerprint, members, checks, feedback=None):
    prompts = controls.review_items({"assertions": checks["附件断言"],
                                     "controlReview": checks["准入及扣分待查"]})
    if feedback is not None:
        prompts.update(feedback_items(feedback))
    return {"rule": RULE, "record_id": meta["record_id"], "zip_sha256": fingerprint,
            "feedback_sha256": sha256(feedback).hexdigest() if feedback is not None else None,
            "reviewer": "", "scope_review": blank(scope=""), "open_issues": [],
            "effective_step_count": None,
            "step_evidence": {str(s["step_no"]): blank(output="") for s in meta["steps"]},
            "decisions": {key: blank(excerpt=value) for key, value, _ in fields(meta)},
            "attachment_review": {path: {"zip_member_sha256": h, "source": "",
                                         "scope": "", "original_sha256": ""}
                                  for path, h in members.items()},
            "evidence_review": {key: blank(prompt=value) for key, value in prompts.items()}}


def strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from strings(item)


def reconcile(sheet, expected, meta, notes):
    """A field score alone must never cancel a scope, evidence or feedback hold."""
    require(isinstance(sheet, dict), "底稿须为对象")
    require(sheet.get("handoff_sha256") == expected.get("handoff_sha256"), "交接清单变化或未提供")
    for name in ("record_id", "zip_sha256", "rule", "feedback_sha256"):
        require(sheet.get(name) == expected[name], "本版底稿不匹配 " + name)
    for group in ("decisions", "step_evidence", "attachment_review", "evidence_review"):
        items = sheet.get(group)
        require(isinstance(items, dict) and items.keys() == expected[group].keys()
                and all(isinstance(row, dict) for row in items.values()),
                "底稿条目与本版不符 " + group)

    holds = []
    if not text(sheet.get("reviewer")):
        holds.append("未登记复核人")
    if sheet.get("open_issues") != []:
        holds.append("尚有未决项或缺少未决项清单")

    def verdict(name, row, *, scored=False):
        state = row.get("status")
        require(state in ("pass", "fail", "conflict", "unknown"), name + " 裁决无效")
        if state != "pass" and not (scored and state == "fail"):
            holds.append(name + " " + state)
        elif not (text(row.get("source")) and text(row.get("basis"))):
            holds.append(name + " 缺核验位置或判断依据")
        return state

    scope = sheet.get("scope_review")
    require(isinstance(scope, dict), "缺范围复核")
    verdict("scope_review", scope)
    if not text(scope.get("scope")):
        holds.append("未界定本批与结论范围")
    count = 0
    for key, row in sheet["step_evidence"].items():
        if verdict("step:" + key, row) == "pass":
            count += 1
    if type(sheet.get("effective_step_count")) is not int or sheet["effective_step_count"] != count:
        holds.append("有效步数与逐步裁决不一致")
    if count < 3:
        holds.append("未确认三个有效步骤")
    for path, item in sheet["attachment_review"].items():
        require(item.get("handoff_source") == expected["attachment_review"][path].get("handoff_source"),
                "交接原路径与清单不符 " + path)
        require(item.get("zip_member_sha256") == expected["attachment_review"][path]["zip_member_sha256"],
                "底稿附件摘要不符 " + path)
        if not (text(item.get("scope")) and text(item.get("source"))
                and re.fullmatch("[0-9a-f]{64}", str(item.get("original_sha256", "")))):
            holds.append(path + " 缺原件来源、范围或原件摘要")
    evidence = sheet["evidence_review"]
    bases = Counter(str(item.get("basis", "")).strip() for item in evidence.values())
    for key, row in evidence.items():
        prompt = expected["evidence_review"][key]["prompt"]
        require("prompt" in row and row["prompt"] == prompt, "退回原文或核查提示变化 " + key)
        if key.startswith("feedback:"):
            if prompt["check_source"] and not text(row.get("source_basis")):
                holds.append(key + " 须说明要求的原始凭证及其独立性")
        if verdict(key, row) == "pass" and bases[str(row.get("basis", "")).strip()] > 1:
            holds.append(key + " 多项共用同一句裁决依据")

    earned, deductions = Fraction(), []
    for key, value, points in fields(meta):
        row = sheet["decisions"][key]
        require("excerpt" in row and row["excerpt"] == value, "底稿摘录与原文不符 " + key)
        state = verdict(key, row, scored=True)
        if state == "pass":
            if not value:
                holds.append(key + " 空项不能判满分")
            earned += points
        if state == "fail":
            deductions.append(key)
            quote, path = row.get("disclosure"), row.get("disclosure_file")
            target = [notes.get(str(path), "")] if path else strings(meta)
            if not (row.get("noncritical") is True and text(row.get("impact"))
                    and text(quote) and len(quote.strip()) >= 6 and any(quote in s for s in target)):
                holds.append(key + " 需核清影响并逐字定位非关键缺项披露")
    holds.extend(controls.evidence_errors(sheet, meta))
    if holds:
        return {"status": "hold", "score": None, "issues": holds, "deductions": deductions}
    return {"status": "review_complete" if earned >= 80 else "hold",
            "score": round(float(earned), 1), "deductions": deductions,
            "issues": [] if earned >= 80 else ["本地字段分低于 80"]}
