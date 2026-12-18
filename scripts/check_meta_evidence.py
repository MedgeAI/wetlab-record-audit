"""Check per-step x_evidence links and package hashes in a 1.0 record."""
import csv
import hashlib
import io
import json
import re
import sys
import zipfile
from pathlib import Path, PurePosixPath

if __package__:
    from . import delivery_fields
else:
    import delivery_fields

RANGE = re.compile(r"^[A-Z]+[0-9]+:[A-Z]+[0-9]+$")


def load(target):
    target = Path(target)
    if target.is_dir():
        meta = json.loads((target / "meta.json").read_text(encoding="utf-8"))
        names = [str(p.relative_to(target)) for p in target.rglob("*") if p.is_file()]
        read = lambda n: (target / n).read_bytes()
    else:
        with zipfile.ZipFile(target) as z:
            names = z.namelist()
            metas = [n for n in names if PurePosixPath(n).name == "meta.json"]
            if len(metas) != 1:
                raise ValueError("ZIP 应恰有一份 meta.json")
            meta = json.loads(z.read(metas[0]).decode("utf-8"))
            base = str(PurePosixPath(metas[0]).parent)
            names = [n[len(base) + 1:] for n in names if n.startswith(base + "/")]
            def read(n, _target=target, _base=base):
                with zipfile.ZipFile(_target) as z2:
                    return z2.read(_base + "/" + n)
    return meta, set(names), read


def main():
    if len(sys.argv) != 2:
        sys.exit("用法：check_meta_evidence.py <包.zip|目录>")
    meta, names, read = load(sys.argv[1])
    errors = [delivery_fields.describe(hit) for hit in delivery_fields.findings(meta)]
    for step in meta.get("steps", []):
        no = step.get("step_no")
        ev = step.get("x_evidence")
        if not isinstance(ev, dict):
            errors.append(f"steps[{no}].x_evidence 缺失")
            continue
        for key in ("file", "sheet", "range", "values"):
            if key not in ev:
                errors.append(f"steps[{no}].x_evidence.{key} 缺失")
        if ev.get("file") and ev["file"] not in names:
            errors.append(f"steps[{no}] 证据文件未入包：{ev['file']}")
        if ev.get("range") and not RANGE.match(str(ev["range"])):
            errors.append(f"steps[{no}] range 不是 A1:B2 形式：{ev['range']}")
        if not ev.get("sheet"):
            errors.append(f"steps[{no}] sheet 为空")
        if not ev.get("values"):
            errors.append(f"steps[{no}] values 为空")
        dt = ev.get("derived_table")
        if dt and dt not in names:
            errors.append(f"steps[{no}] 派生表未入包：{dt}")
        expected = ev.get("expected_rows")
        if expected is not None and dt and dt.endswith(".csv") and dt in names:
            data = read(dt).decode("utf-8-sig")
            actual = max(0, sum(1 for _ in csv.reader(io.StringIO(data))) - 1)
            if actual != int(expected):
                errors.append(f"steps[{no}] 派生表行数 {actual} != expected_rows {expected}")
    prov = meta.get("x_provenance", {})
    for name, expected in (prov.get("source_sha256") or {}).items():
        if name not in names:
            errors.append(f"source_sha256 文件未入包：{name}")
            continue
        actual = hashlib.sha256(read(name)).hexdigest()
        if actual != expected:
            errors.append(f"source_sha256 不符：{name}")
    blob = json.dumps(meta, ensure_ascii=False)
    try:
        note = read("files/source_note.md").decode("utf-8")
    except Exception:
        note = ""
    if "项目已确认" in blob + note and "files/license_confirmation.md" not in names:
        errors.append("正文/来源说明称“项目已确认”，但未附 license_confirmation.md")
    print(json.dumps({"record_id": meta.get("record_id"), "status": "pass" if not errors else "fail",
                      "errors": errors}, ensure_ascii=False, indent=2))
    sys.exit(0 if not errors else 1)


if __name__ == "__main__":
    main()
