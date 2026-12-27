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
from zipfile import BadZipFile, ZipFile, ZipInfo, ZIP_STORED

if __package__:
    from .preflight import screen
    from .record_format import archive_member, draft, parse, portable, references, require, text, validate
else:
    from preflight import screen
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
    require(len(metas) <= 1, "多份 meta.json，请按单例分开")
    prefix = metas[0][:-len("meta.json")] if metas else ""
    require(all(p.startswith(prefix) for p in names), "单例目录外还有文件，先确认收件范围")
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
                "notice": "仅结构与附件回读完成，尚未严格质检或提交。"}


def prepare(source, out, meta=None, exclude=None, *, gaps=None, preview=False):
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
            info.update(status="needs_fields", sources=list(names),
                        notice="已建工作草稿。请读取本例原件填写正文和引用，未生成交接包。")
            out.mkdir(parents=True, mode=0o700)
            (out / "meta.draft.json").write_bytes(encode(draft()))
        else:
            validate(form)
            for k in ("record_id", "provider"):
                if existing and existing.get(k):
                    require(form[k] == existing[k], "不能用覆盖稿更换 " + k)
            code = form["record_id"]
            portable(code)
            require(re.fullmatch(r"[a-zA-Z0-9_-]+", code), "记录编号应可直接用作单例文件名")
            exclusions = parse(exclude.read_bytes()) if exclude else {}
            selected = mapping(form, names, exclusions)
            info["preflight"] = screen(form, {p: names[p] for p in sorted(selected)}, reader)
            if preview:
                return dict(info, status="preview", record_id=code, steps=len(form["steps"]),
                            notice="仅预览，未打包或评分。")
            out.mkdir(parents=True, mode=0o700)
            with tempfile.TemporaryDirectory(dir=out) as temp:
                archive = Path(temp) / (code + ".zip")
                info.update(build(archive, form, names, reader, selected), excluded=exclusions)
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
        result = prepare(args.source, args.out, args.meta, args.exclude, gaps=args.gaps, preview=args.preview)
    except (ValueError, TypeError, OSError, BadZipFile, RuntimeError) as exc:
        print(json.dumps({"status": "input_error", "detail": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps({k: v for k, v in result.items() if k not in ("sources", "attachments", "excluded", "known_gaps")},
                     ensure_ascii=False))
    return 0 if result["status"] in ("schema_ready", "preview") else 3


if __name__ == "__main__":
    raise SystemExit(main())
