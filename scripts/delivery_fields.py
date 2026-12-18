"""Read-only checks for private review metadata in a delivery record."""
import re

# This is a local packaging policy. Supplier extensions are not categorically invalid.
_PRIVATE = re.compile(
    r"x_(?:(?:review|audit|ledger|internal|revision)(?:_[a-z0-9_]+)?"
    r"|content_review|id_map|plan_source|missing_attachments|original_corrections"
    r"|correction_(?:notes?|record)|file_name_mapping)",
    re.I | re.ASCII,
)
_TOKEN = re.compile(r"(?<![a-z0-9_])x_[a-z0-9_]+", re.I | re.ASCII)
GUIDE = (
    "内部审稿、版本日志和台账映射留在包外底稿。将真实缺件、来源、编号对应及对结论的影响"
    "逐项核对并写入相关正式字段或已引用的来源说明。禁止批量删键或改名掩盖缺口。"
)


def findings(record):
    """Return JSON Pointers only. Never echo private values into diagnostics."""
    result = []

    def walk(obj, path):
        if isinstance(obj, dict):
            for name, value in obj.items():
                ptr = path + "/" + name.replace("~", "~0").replace("/", "~1")
                if _PRIVATE.fullmatch(name.strip()):
                    result.append({"path": ptr, "kind": "内部字段", "field": name})
                walk(value, ptr)
        elif isinstance(obj, list):
            for i, value in enumerate(obj):
                walk(value, path + "/" + str(i))
        elif isinstance(obj, str):
            for token in dict.fromkeys(_TOKEN.findall(obj)):
                if _PRIVATE.fullmatch(token):
                    result.append({"path": path, "kind": "内部字段引用", "field": token})

    walk(record, "")
    return result


def describe(hit):
    return f"{hit['kind']} meta.json#{hit['path']} ({hit['field']})"


def require_public(record):
    hits = findings(record)
    if hits:
        raise ValueError("、".join(map(describe, hits)) + "。" + GUIDE)
