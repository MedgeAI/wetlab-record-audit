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


def _normalize(s):
    return unicodedata.normalize("NFKC", s).replace("−", "-")


def norm(s):
    return _normalize(s).strip()


# Only clear, adjacent units are candidates for a hard mismatch. No conversions.
_ALIASES = {"纳米": "nm", "微米": "μm", "毫米": "mm", "厘米": "cm", "米": "m", "千米": "km"}
_UNITS = set(_ALIASES.values()) | {"%", "‰"}
_LABEL = r"(?:(?:平方|立方)?(?:纳米|微米|毫米|厘米|千米|米)|[A-Za-zμ°%‰]+)(?:[-+]?[0-9]+)?"
_SUFFIX = re.compile(rf"[ \t]*({_LABEL}(?:[ \t]*[/·*^][ \t]*(?:{_LABEL}|[0-9]+))*)")
# NFKC folds full-width commas. Only complete groups of three following
# an integer can mark thousands. Clock components are not scalar readings.
_GROUPED = re.compile(r"(?<![\d.])\d+(?:[, ]\d{3})+(?!\d)")
_CLOCK = re.compile(r"(?<![A-Za-z\d.])(?:[01]?\d|2[0-3]):[0-5]\d(?::[0-5]\d)?(?!\d)")


def unit_name(value):
    value = norm(value)
    return _ALIASES.get(value, value)


def quoted_unit(target, excerpt, number, key, field_offset=None):
    """Read units in full context. Optional offset counts raw characters from
    zero to the start of the signed number, never from the start of a quote.
    """
    numeric = re.compile(r"(?<![0-9.+\-])" + re.escape(number) + r"(?![0-9.])")
    literal = re.compile(r"(?=(" + re.escape(excerpt) + r"))")
    units = set()
    for raw in target:
        if excerpt not in raw:
            continue
        field = _normalize(raw)
        protected = [m.span() for pattern in (_GROUPED, _CLOCK) for m in pattern.finditer(field)]
        position = None if field_offset is None else len(_normalize(raw[:field_offset]))
        # Locate verbatim excerpts before normalization can merge distinct
        # readings or expand characters such as ㎜. Include overlapping quotes.
        for quote in literal.finditer(raw):
            left, right = quote.span(1)
            if field_offset is not None and not left <= field_offset < right:
                continue
            if field != raw:
                left, right = len(_normalize(raw[:left])), len(_normalize(raw[:right]))
            for item in numeric.finditer(field, left):
                if item.end() > right:
                    break
                if position is not None and item.start() != position:
                    continue
                if (any(a < item.end() and item.start() < b for a, b in protected)
                        or re.match(r"[eE][+-]?\d", field[item.end():])
                        or re.search(r"\d[eE]$", field[:item.start()])):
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
            if "field_offset" in row:
                offset = row["field_offset"]
                require(isinstance(values[key], str) and type(offset) is int
                        and 0 <= offset < len(values[key]), "数字位置须为文本字段内的字符下标 " + key)
            adjacent = quoted_unit(target, excerpt, a, key, row.get("field_offset"))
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
