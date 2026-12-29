"""Read-only checks for reserved extension metadata in a delivery record."""
import hashlib
import re

# Reserved names are matched by digest to keep this tool neutral and self-contained.
_RESERVED = {
    "027fbdb2b736ab1d6f9a00fd4563169a851b09dad09ade028ea5f78bae1ff2b6",
    "1596a42217bb19bedd5eaa1830bb8e7d9c4714f0bc87345e3d9c476792d0d512",
    "284db73755c674362b2f4d138c379270ea5ed25635e5cf41f45d5703ab4b0317",
    "28e6d5af82bd364f8a0ab26bea4181dc7d650ccdad19d94bfb7630cd125dfbee",
    "5ca0259cb907c427324e10eeaf952a43ed59e34326bb1209a3cc14619d1a18f8",
    "60491bf114f41f85ba428e3d79b8faab005fdef6203d6c758599aeb821b3fbb6",
    "67e9e3814e47fb4509e17135a1f1161e21f2f56f1a33ccad4191a6367f5e8de1",
    "8b6ef1f2663c3d3b4b49c6734bf7f75784b6a225c516628e93326583e233a5fc",
    "bb362329a0025779fe7ab7c48037875dba790019b399692f886d3b05e38c5255",
    "bc1a409e94c53231b41c71828b15b80e0729b401931086734b505c3061f0003e",
    "c1f956fa87b6503747867cd74ee0bc3154f089081078ea678b97f12054eb489d",
    "d45a24d4f72a2b89f8f10846de340974e891ab5a6de4fc26b7d153fb1e460de4",
    "e6eeb64a8af4274a935205b4c792eaad66eb8c6454be9b0f43fd3f8b6eb3e0ed",
    "ecac3dd6fd61c58b4b14210f4d9ff7beae452392dd7b4b50a874902d3d197685",
}
_TOKEN = re.compile(r"(?<![a-z0-9_])x_[a-z0-9_]+", re.I | re.ASCII)
GUIDE = (
    "批注、版本日志和对照说明留在包外底稿。将真实缺件、来源、样品归属及对结论的影响"
    "逐项核对并写入相关正式字段或已引用的来源说明。禁止批量删键或改名掩盖缺口。"
)


def _reserved(name):
    key = name.strip().lower()
    if not key.startswith("x_"):
        return False
    for end in range(2, len(key) + 1):
        if end == len(key) or key[end] == "_":
            if hashlib.sha256(key[:end].encode()).hexdigest() in _RESERVED:
                return True
    return False


def findings(record):
    """Return JSON Pointers only. Never echo reserved values into diagnostics."""
    result = []

    def walk(obj, path):
        if isinstance(obj, dict):
            for name, value in obj.items():
                ptr = path + "/" + name.replace("~", "~0").replace("/", "~1")
                if _reserved(name):
                    result.append({"path": ptr, "kind": "保留字段", "field": name})
                walk(value, ptr)
        elif isinstance(obj, list):
            for i, value in enumerate(obj):
                walk(value, path + "/" + str(i))
        elif isinstance(obj, str):
            for token in dict.fromkeys(_TOKEN.findall(obj)):
                if _reserved(token):
                    result.append({"path": path, "kind": "保留字段引用", "field": token})

    walk(record, "")
    return result


def describe(hit):
    return f"{hit['kind']} meta.json#{hit['path']} ({hit['field']})"


def require_clean(record):
    hits = findings(record)
    if hits:
        raise ValueError("、".join(map(describe, hits)) + "。" + GUIDE)
