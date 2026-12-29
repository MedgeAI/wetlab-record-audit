"""按已核实的编号和供方补齐临时交接包，另存新包及清单。"""
import argparse
import json
from pathlib import Path
import re
import tempfile
import zlib
from zipfile import BadZipFile

if __package__:
    from . import start, strict_qc
    from .record_format import parse, pending_fields, portable, require, text, validate
else:
    import start, strict_qc
    from record_format import parse, pending_fields, portable, require, text, validate


def complete(archive, out, *, record_id=None, provider=None):
    require(not out.exists() and not out.is_symlink(), "请使用新的包外输出目录")
    before = start.regular(archive)
    require(archive.is_file() and archive.suffix.lower() == ".zip", "请提供单例 ZIP")
    handoff = archive.with_name("handoff.json")
    require(handoff.is_file(), "请将同版 handoff.json 与临时 ZIP 放在同一目录")
    start.regular(handoff)
    raw = handoff.read_bytes()
    ledger = parse(raw)
    require(isinstance(ledger, dict) and ledger.get("mode") == "schema"
            and ledger.get("status") == "schema_ready", "请使用已标准化的交接清单")
    with archive.open("rb") as stream:
        require(ledger.get("sha256") == start.digest(stream), "交接清单与 ZIP 摘要不符")

    with start.inputs(archive) as (paths, reader):
        names = start.inventory(paths)
        require("meta.json" in names, "缺少 meta.json")
        with reader(names.pop("meta.json")) as stream:
            original = parse(stream.read())
        validate(original)
        pending = strict_qc.missing_metadata(original)
        require(pending, "本包没有待补录的管理字段")
        require(strict_qc.ledger_pending(ledger) == pending, "交接清单与正文待补字段不一致")
        form = original.copy()
        for field, value in (("record_id", record_id), ("provider", provider)):
            if field in pending:
                require(text(value), "请补齐 " + field)
                form[field] = value.strip()
            else:
                require(value is None or value == original[field], "不能更换已有 " + field)
        validate(form)
        require(not strict_qc.missing_metadata(form), "请提供正式编号和真实供方")
        code = form["record_id"]
        portable(code)
        require(re.fullmatch(r"[a-zA-Z0-9_-]+", code), "记录编号应可直接用作单例文件名")
        selected = start.mapping(form, names, {})
        require(all(k == v for k, v in selected.items()), "待补包附件路径尚未标准化")

        out.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=out.parent) as temp:
            stage = Path(temp) / "completed"
            stage.mkdir(mode=0o700)
            info = start.build(stage / (code + ".zip"), form, names, reader, selected)
            # build hashes each unchanged member while copying it from the input ZIP.
            members = {a["path"]: a["sha256"] for a in info["attachments"]}
            bound = strict_qc.bind_handoff(ledger, raw, {"meta": original, "members": members})
            info.update(mode="schema", strict_qc="not_run", submitted=False,
                        attachments=ledger["attachments"], excluded=ledger.get("excluded", {}),
                        completed_from={"record_id": original["record_id"], "pending_fields": pending,
                                        "zip_sha256": ledger["sha256"], "handoff_sha256": bound["sha256"]})
            if "known_gaps" in ledger:
                info["known_gaps"] = ledger["known_gaps"]
            # Original paths label the inventory only. The reader opens ZIP members exclusively.
            sources = {a["source"]: names[a["path"]] for a in info["attachments"]}
            info["preflight"] = start.screen(form, sources, reader)
            after = start.regular(archive)
            require((before.st_ino, before.st_size, before.st_mtime_ns) ==
                    (after.st_ino, after.st_size, after.st_mtime_ns), "补录期间输入发生变化")
            (stage / "handoff.json").write_bytes(start.encode(info))
            stage.rename(out)
    return info


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path, help="与 handoff.json 同目录的临时交接包")
    parser.add_argument("--record-id", help="正式记录编号")
    parser.add_argument("--provider", help="经核实的供方名称")
    parser.add_argument("--out", required=True, type=Path, help="新建包外目录")
    args = parser.parse_args()
    try:
        result = complete(args.archive, args.out, record_id=args.record_id, provider=args.provider)
    except (ValueError, TypeError, KeyError, OSError, BadZipFile, RuntimeError, EOFError, zlib.error) as exc:
        print(json.dumps({"status": "input_error", "detail": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps({k: result[k] for k in ("status", "file", "sha256", "notice")}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
