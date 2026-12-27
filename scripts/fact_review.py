"""Verify independent documentary comparisons. No OCR, inference or portal access."""
from decimal import Decimal
import re
import unicodedata

if __package__:
    from .record_format import require, text
    from .review_sheet import fields
else:
    from record_format import require, text
    from review_sheet import fields


def blank():
    return {"complete": False, "coverage": "", "items": [
        {"field": "", "quote": "", "subject": "", "source_file": "", "location": "",
         "kind": "unknown", "claimed": "", "observed": "", "unit": "", "source_unit": "",
         "status": "unknown", "basis": ""}]}


def norm(s):
    return unicodedata.normalize("NFKC", s).strip().replace("−", "-")


# Only clear, adjacent units are candidates for a hard mismatch. No conversions.
_ALIASES = {"纳米": "nm", "微米": "μm", "毫米": "mm", "厘米": "cm", "米": "m", "千米": "km"}
_UNITS = set(_ALIASES.values()) | {"%", "‰"}
_LABEL = r"(?:(?:平方|立方)?(?:纳米|微米|毫米|厘米|千米|米)|[A-Za-zμ°%‰]+)(?:[-+]?[0-9]+)?"
_SUFFIX = re.compile(rf"[ \t]*({_LABEL}(?:[ \t]*[/·*^][ \t]*(?:{_LABEL}|[0-9]+))*)")


def unit_name(value):
    value = norm(value)
    return _ALIASES.get(value, value)


def quoted_unit(target, excerpt, number, key):
    """Bind the number to its excerpt but read its suffix in the full field."""
    numeric = re.compile(r"(?<![0-9.+\-])" + re.escape(number) + r"(?![0-9.])")
    units = set()
    for raw in target:
        if excerpt not in raw:
            continue
        field = norm(raw)
        for quote in re.finditer(re.escape(norm(excerpt)), field):
            for item in numeric.finditer(field, quote.start()):
                if item.end() > quote.end():
                    break
                # A fragment of a grouped value or an exponent is not a separate reading.
                if (re.match(r"[, ]\d{3}(?!\d)|[eE][+-]?\d", field[item.end():])
                        or re.search(r"\d[, ]$|\d[eE]$", field[:item.start()])):
                    return None
                suffix = _SUFFIX.match(field, item.end())
                if suffix and re.match(r"[ \t]*[/·*^]", field[suffix.end():]):
                    return None  # A compound unit must not be reduced to its prefix.
                units.add(unit_name(suffix[1]) if suffix else "")
    require(units, "主张数字与原文不符 " + key)
    return units.pop() if len(units) == 1 else None


def review(meta, facts, verified_attachments):
    """Return only local field addresses. A missing or ambiguous reading is not a conflicting value."""
    require(isinstance(facts, dict) and isinstance(facts.get("items"), list), "事实清单格式不符")
    values = {key: value for key, value, _ in fields(meta)}
    values.update(title=meta["title"])
    conflicts, unresolved, checked = [], [], []
    if not (facts.get("complete") is True and text(facts.get("coverage")) and facts["items"]):
        unresolved.append("coverage")
    for n, row in enumerate(facts["items"], 1):
        require(isinstance(row, dict), "事实条目格式不符")
        status, kind = row.get("status"), row.get("kind")
        require(status in ("match", "conflict", "unknown"), "未知事实裁决")
        require(kind in ("number", "text", "unknown"), "未知事实类型")
        tag = f"fact:{n}"
        if status == "unknown" or kind == "unknown":
            unresolved.append(tag)
            continue
        if not all(text(row.get(k)) for k in ("field", "quote", "subject", "source_file",
                                               "location", "basis", "claimed", "observed")):
            unresolved.append(tag)
            continue
        key = row["field"]
        require(key in values and row["source_file"] in verified_attachments, "事实缺本版字段或附件")
        excerpt = row["quote"]
        target = values[key] if isinstance(values[key], list) else [values[key]]
        require(any(excerpt in s for s in target), "事实摘录与正文不符 " + key)
        a, b = norm(row["claimed"]), norm(row["observed"])
        bad = status == "conflict"
        if kind == "number":
            for num in (a, b):
                require(re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)", num),
                        "数字须逐项登记，不识读算式、范围或模糊数字")
            adjacent = quoted_unit(target, excerpt, a, key)
            if not text(row.get("unit")) or not text(row.get("source_unit")):
                unresolved.append(tag)
                continue
            unit = unit_name(row["unit"])
            if adjacent in _UNITS and adjacent != unit:
                bad = True
            # Do not assume a conversion or silently round. Reviewer must verify a common basis.
            same_unit = unit == unit_name(row["source_unit"])
            if same_unit and Decimal(a) != Decimal(b):
                bad = True
            if not bad and (not same_unit or adjacent is None or (adjacent and adjacent != unit)):
                unresolved.append(tag)
                continue
        else:
            require(a in norm(excerpt), "主张文字与原文不符 " + key)
        if bad:
            conflicts.append(tag + ":" + key)
        else:
            checked.append(tag + ":" + key)
    state = "conflict" if conflicts else "unknown" if unresolved else "checked"
    return {"status": state, "conflicts": conflicts, "unresolved": unresolved, "checked": checked}
