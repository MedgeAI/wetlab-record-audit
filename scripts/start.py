"""Default: prepare a single schema 1.0 handoff. Never scores or submits."""
import argparse
import hashlib
import json
import os
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
import re
import stat
import tempfile
import unicodedata
import uuid
import zlib
from zipfile import BadZipFile, ZipFile, ZipInfo, ZIP_STORED

if __package__:
    from .preflight import screen
    from .record_format import PENDING_PROVIDER, pending_admin
    from .record_format import archive_member, draft, parse, portable, references, require, text, validate
else:
    from preflight import screen
    from record_format import PENDING_PROVIDER, pending_admin
    from record_format import archive_member, draft, parse, portable, references, require, text, validate


def encode(data):
    return (json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2) + "\n").encode("utf-8")


def digest(stream, target=None):
    h = hashlib.sha256()
    for part in iter(lambda: stream.read(1024 * 1024), b""):
        h.update(part)
        if target is not None:
            target.write(part)
    return h.hexdigest()


def key(name):
    return unicodedata.normalize("NFC", name).casefold()


def regular(path):
    info = path.lstat()
    require(not path.is_symlink() and not getattr(info, "st_file_attributes", 0) & 1024,
            "输入含链接或重解析点 " + path.name)
    return info


def files(source):
    regular(source)
    if source.is_file():
        yield source.name
        return
    require(source.is_dir(), "输入应为文件或目录")

    def fail(error):
        raise error

    for parent, dirs, members in os.walk(source, onerror=fail):
        for name in dirs + members:
            path = Path(parent) / name
            info = regular(path)
            if name in members:
                require(stat.S_ISREG(info.st_mode), "输入含特殊文件")
                yield path.relative_to(source).as_posix()


@contextmanager
def inputs(source):
    """Keep original paths for the ledger. Never extract input archives."""
    regular(source)
    if source.is_file() and source.suffix.lower() == ".zip":
        with ZipFile(source) as z:
            names = []
            for entry in z.infolist():
                archive_member(entry)
                if not entry.is_dir():
                    names.append(entry.filename)
            yield names, z.open
    else:
        folder = source.parent if source.is_file() else source
        yield list(files(source)), lambda name: (folder / name).open("rb")


def inventory(names):
    require(names, "未找到输入文件")
    for name in names:
        portable(name)
    require(len({key(n) for n in names}) == len(names), "输入文件路径重复或大小写冲突")
    metas = [n for n in names if PurePosixPath(n).name == "meta.json"]
    require(len(metas) <= 1, "找到多个 meta.json，请将输入路径指向当前记录所在目录")
    prefix = metas[0][:-len("meta.json")] if metas else ""
    require(all(p.startswith(prefix) for p in names), "单例目录外还有文件，先确认本次交接范围")
    return {n[len(prefix):]: n for n in sorted(names)}


def mapping(record, sources, exclusions):
    """Map only referenced attachments. Any other file needs a recorded disposition."""
    require(isinstance(exclusions, dict) and all(text(r) for r in exclusions.values()),
            "排除清单应为原相对路径与逐项理由的对象")
    refs = list(references(record))
    used = {a["path"] for _, a in refs}
    require(not (used - sources.keys()), "引用未找到 " + str(sorted(used - sources.keys())))
    require(not (used & exclusions.keys()), "引用文件不能同时排除")
    require(not (exclusions.keys() - sources.keys()), "排除清单有未知路径")
    missing = sources.keys() - used - exclusions.keys()
    require(not missing, "有文件未分配，请核引用或包外排除理由 " + str(sorted(missing)))
    require(used, "缺少实际附件，请保留草稿并说明缺口")
    result = {}
    for raw in sorted(used):
        name = PurePosixPath(raw)
        require(name.suffix.lower() != ".zip", "单例内不能嵌套 ZIP")
        require(not name.name.startswith(("~$", ".")) and name.name.lower() not in ("thumbs.db", "desktop.ini"),
                "不能交付临时文件 " + raw)
        if re.fullmatch(r"(?:files|tables|images)/[a-zA-Z0-9_-]+(?:\.[A-Za-z0-9]+)?", raw):
            result[raw] = raw
    taken = {key(path) for path in result.values()}
    number = 0
    for raw in sorted(used - result.keys()):
        ext = PurePosixPath(raw).suffix.lower()
        require(not ext or re.fullmatch(r"\.[a-z0-9]+", ext), "附件扩展名待核 " + raw)
        folder = "files"
        if ext in (".xlsx", ".xls", ".csv", ".tsv"):
            folder = "tables"
        elif ext in (".jpg", ".jpeg", ".tif", ".tiff", ".png", ".bmp"):
            folder = "images"
        while True:
            number += 1
            dest = f"{folder}/source_{number:03}{ext}"
            if key(dest) not in taken:
                break
        result[raw] = dest
        taken.add(key(dest))
    for _, entry in refs:
        entry["path"] = result[entry["path"]]
    return result


def build(archive, record, names, reader, selected):
    prefix = record["record_id"] + "/"
    meta = encode(record)
    index = []
    with ZipFile(archive, "x", compression=ZIP_STORED) as package:
        package.writestr(ZipInfo(prefix + "meta.json"), meta)
        for raw, dest in sorted(selected.items(), key=lambda item: item[1]):
            with reader(names[raw]) as src, package.open(ZipInfo(prefix + dest), "w", force_zip64=True) as dst:
                fingerprint = digest(src, dst)
            index.append({"source": raw, "path": dest, "sha256": fingerprint})
    with ZipFile(archive) as package:
        require(len(package.namelist()) == 1 + len(index) and package.read(prefix + "meta.json") == meta,
                "回读文件集合或正文异常")
        for item in index:
            with package.open(prefix + item["path"]) as src:
                require(digest(src) == item["sha256"], "原件字节不一致 " + item["source"])
    with archive.open("rb") as src:
        return {"status": "schema_ready", "record_id": record["record_id"], "file": archive.name,
                "sha256": digest(src), "attachments": index, "steps": len(record["steps"]),
                "notice": "仅结构与附件回读完成，尚未完成完整性核查。"}


def reuse(source, archive, record, names, reader, selected):
    """Keep compatible ZIP bytes, including original metadata formatting and ZIP comments."""
    prefix = record["record_id"] + "/"
    if any(dest != raw or names[raw] != prefix + raw for raw, dest in selected.items()):
        return None
    with ZipFile(source) as original:
        members = original.namelist()
        expected_files = {prefix + "meta.json", *(prefix + p for p in selected)}
        directories = {prefix} | {prefix + str(PurePosixPath(p).parent) + "/" for p in selected}
        if (len({key(n) for n in members}) != len(members)
                or {n for n in members if not n.endswith("/")} != expected_files
                or set(members) - expected_files - directories):
            return None
        raw_meta = original.read(prefix + "meta.json")
        if raw_meta.startswith(b"\xef\xbb\xbf") or encode(parse(raw_meta)) != encode(record):
            return None
    rows = []
    for raw in sorted(selected):
        with reader(names[raw]) as f:
            rows.append({"source": raw, "path": raw, "sha256": digest(f)})
    with source.open("rb") as src, archive.open("xb") as dst:
        expected = digest(src, dst)
    with archive.open("rb") as check:
        require(digest(check) == expected, "原包复制后摘要不符")
    with ZipFile(archive) as check:
        require(check.namelist() == members and check.read(prefix + "meta.json") == raw_meta,
                "复用时原包内容发生变化")
        for item in rows:
            with check.open(prefix + item["path"]) as f:
                require(digest(f) == item["sha256"], "复用时附件发生变化")
    return {"status": "schema_ready", "record_id": record["record_id"], "file": archive.name,
            "sha256": expected, "attachments": rows, "steps": len(record["steps"]),
            "notice": "已核验并原样复用现有单例包。", "reused": True}


def complete_defaults(form, existing, source):
    """Retain recorded identities. Only the two administrative fields may be deferred."""
    require(isinstance(form, dict), "正文应为对象")
    for field in ("record_id", "provider"):
        previous = (existing or {}).get(field)
        value = form.get(field)
        if value is None or (isinstance(value, str) and not value.strip()):
            if text(previous):
                form[field] = previous
            elif field == "provider":
                form[field] = PENDING_PROVIDER
            else:
                # Pre-existing forms without a draft need the same ID on preview and retry.
                data = {k: v for k, v in form.items() if k not in ("record_id", "provider")}
                seed = json.dumps([str(source.absolute()), data], ensure_ascii=False, sort_keys=True)
                form[field] = "TMP-" + hashlib.sha256(seed.encode()).hexdigest()[:16].upper()
        elif text(previous):
            require(value == previous, "不能用覆盖稿更换 " + field)


def prepare(source, out, meta=None, exclude=None, *, gaps=None, preview=False, content_only=False):
    if preview:
        require(out is None, "预览不写入目录")
    else:
        require(out is not None and not out.exists(), "请使用新的包外输出目录")
        require(not source.is_dir() or not out.resolve().is_relative_to(source.resolve()), "输出必须放在输入目录外")
    with inputs(source) as (paths, reader):
        names = inventory(paths)
        existing = None
        if "meta.json" in names:
            with reader(names.pop("meta.json")) as f:
                existing = parse(f.read())
            require(isinstance(existing, dict), "原正文应为对象")
        form = parse(meta.read_bytes()) if meta else existing
        info = {"mode": "schema", "strict_qc": "not_run", "submitted": False}
        if gaps is not None:
            # Notes are for the recipient, never copied into the submitted ZIP.
            if source.is_dir():
                require(not gaps.resolve().is_relative_to(source.resolve()), "请把交接说明放在输入目录外")
            else:
                require(not gaps.samefile(source), "原件不能兼作交接说明")
            require(not any(gaps.samefile(other) for other in (meta, exclude) if other is not None),
                    "请分开提供正文、排除清单和交接说明")
            lines = gaps.read_text(encoding="utf-8-sig").splitlines()
            info["known_gaps"] = list(dict.fromkeys(s.strip() for s in lines if s.strip()))
        if form is None and meta is None:
            info["preflight"] = screen(None, names, reader)
            if preview:
                return dict(info, status="needs_fields", sources=list(names), notice="仅预览，缺正文，未写文件。")
            work = draft()
            info.update(status="needs_fields", sources=list(names),
                        notice="已建草稿。根据原件填写正文和附件引用。")
            if content_only:
                # CLI drafts are editable content, not the serialized Schema 1.0 record.
                for field in ("record_id", "provider"):
                    work.pop(field)
            else:
                # Keep the existing Python API for callers that resume an internal draft.
                work.update(record_id="TMP-" + uuid.uuid4().hex[:16].upper(), provider=PENDING_PROVIDER)
                info.update(record_id=work["record_id"], pending_admin=pending_admin(work))
            out.mkdir(parents=True, mode=0o700)
            (out / "meta.draft.json").write_bytes(encode(work))
        else:
            complete_defaults(form, existing, source)
            validate(form)
            pending = pending_admin(form)
            if pending:
                info["pending_admin"] = pending
            code = form["record_id"]
            portable(code)
            require(re.fullmatch(r"[a-zA-Z0-9_-]+", code), "原包名称与原有规范不符，请保留原件和待补稿")
            exclusions = parse(exclude.read_bytes()) if exclude else {}
            selected = mapping(form, names, exclusions)
            info["preflight"] = screen(form, {p: names[p] for p in sorted(selected)}, reader)
            if preview:
                return dict(info, status="preview", record_id=code, steps=len(form["steps"]),
                            notice="仅预览，未打包或评分。")
            out.mkdir(parents=True, mode=0o700)
            with tempfile.TemporaryDirectory(dir=out) as temp:
                archive = Path(temp) / (code + ".zip")
                reused = None
                if existing is not None and meta is None and source.is_file() and source.suffix.lower() == ".zip":
                    reused = reuse(source, archive, form, names, reader, selected)
                info.update(reused or build(archive, form, names, reader, selected), excluded=exclusions)
                ledger = Path(temp) / "handoff.json"
                ledger.write_bytes(encode(info))
                archive.rename(out / archive.name)
                ledger.rename(out / ledger.name)
            return info
        (out / "handoff.json").write_bytes(encode(info))
        return info


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="单份原始文件、单例目录或 ZIP")
    destination = parser.add_mutually_exclusive_group(required=True)
    destination.add_argument("--out", type=Path, help="新建的包外工作目录")
    destination.add_argument("--preview", action="store_true", help="只读检查正文与材料线索，不建工作目录")
    parser.add_argument("--meta", type=Path, help="整理人依据原件填好的 1.0 正文")
    parser.add_argument("--exclude", type=Path, help="可选，包外 JSON 对象，逐项说明不随包文件的理由")
    parser.add_argument("--gaps", type=Path, help="可选，包外已有缺口说明，UTF-8 每行一项")
    args = parser.parse_args()
    try:
        result = prepare(args.source, args.out, args.meta, args.exclude, gaps=args.gaps,
                         preview=args.preview, content_only=True)
    except (ValueError, TypeError, OSError, BadZipFile, RuntimeError, EOFError, zlib.error) as exc:
        detail = str(exc)
        if detail.startswith("不能用覆盖稿更换 "):
            detail = "修改稿与已有记录的来源信息不一致，请沿用原件。"
        print(json.dumps({"status": "input_error", "detail": detail}, ensure_ascii=False))
        return 2
    visible = ("status", "steps", "notice", "preflight", "reused")
    print(json.dumps({k: result[k] for k in visible if k in result}, ensure_ascii=False))
    return 0 if result["status"] in ("schema_ready", "preview") else 3


if __name__ == "__main__":
    raise SystemExit(main())
