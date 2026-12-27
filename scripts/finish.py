"""Assemble a local transfer or recover original bytes from an extracted transfer."""
import argparse
import hashlib
from io import BytesIO
import json
from pathlib import Path
import re
import tempfile
import zlib
from zipfile import BadZipFile, ZipFile

if __package__:
    from . import start
    from .record_format import FIELDS, PLACEHOLDERS, delivery_fields, pending_admin
else:
    import start
    from record_format import FIELDS, PLACEHOLDERS, delivery_fields, pending_admin

parse, require, text = start.parse, start.require, start.text
INDEX = "交接索引.json"


def check_paths(paths):
    seen = set()
    for path in paths:
        require(text(path), "缺少文件路径")
        start.portable(path)
        key = start.key(path)
        require(key not in seen, "路径重复或大小写冲突 " + path)
        seen.add(key)


def check_output(out, *roots):
    require(not out.exists() and not out.is_symlink(), "输出位置已存在，请换用新位置")
    for root in roots:
        require(not out.resolve().is_relative_to(root.resolve()), "输出应在原件和工作目录外")
    for path in (out, *roots):
        for parent in path.absolute().parents:
            if parent.exists():
                start.regular(parent)


def check_id(code, known):
    require(text(code) and re.fullmatch(r"[a-zA-Z0-9_-]+", code), "记录编号格式不符")
    start.portable(code)
    require(start.key(code) not in known, "一批内编号重复 " + code)
    known.add(start.key(code))


def save(bundle, index, path, source):
    with bundle.open(path, "w", force_zip64=True) as dest:
        value = start.digest(source, dest)
    index["files"][path] = value
    return value


def add_ready(folder, payload, bundle, index, locations, known, skip):
    """Verify the actual archive before reusing its bytes to restore originals."""
    require("handoff.json" in payload, "缺已整理记录清单 " + folder.name)
    raw = (folder / "handoff.json").read_bytes()
    ledger = parse(raw)
    require(isinstance(ledger, dict) and ledger.get("status") == "schema_ready"
            and ledger.get("mode") == "schema", "需要已打包的交接清单")
    code = ledger.get("record_id")
    check_id(code, known)
    name = code + ".zip"
    require(ledger.get("file") == name and payload == {"handoff.json", name},
            "已整理目录应只含同版 ZIP 和 handoff.json")
    target = f"已整理/{code}/{name}"
    with start.inputs(folder / name) as (paths, read):
        names = start.inventory(paths)
        require(names.get("meta.json") == code + "/meta.json", "包内正文位置或编号不符")
        with read(names.pop("meta.json")) as f:
            form = parse(f.read())
        start.validate(form)
        require(form["record_id"] == code and ledger.get("pending_admin", []) == pending_admin(form)
                and ledger.get("steps") == len(form["steps"]), "清单与正文不一致")
        rows = ledger.get("attachments")
        require(isinstance(rows, list) and len(rows) == len(names) and names, "附件数与清单不符")
        require({a["path"] for _, a in start.references(form)} == names.keys(), "正文附件引用不完整")
        check_paths(row["source"] for row in rows)
        for row in rows:
            require(row["source"] not in skip, "排除项已进入单例包 " + row["source"])
            require(row.get("path") in names, "附件清单含未知路径或重复项")
            member = names.pop(row["path"])
            with read(member) as attachment:
                sha = start.digest(attachment)
            require(sha == row["sha256"], "附件摘要不符 " + member)
            locations.setdefault(sha, {"file": target, "member": member})
    with (folder / name).open("rb") as f:
        require(save(bundle, index, target, f) == ledger.get("sha256"), "单例包与清单摘要不符")
    save(bundle, index, f"已整理/{code}/handoff.json", BytesIO(raw))
    index["ready"].append(code)
    return ledger


def add_draft(folder, payload, bundle, index, notes, known, originals):
    required = {"meta.draft.json", "待补.txt"}
    require(required <= payload <= required | {"handoff.json"}, "待补材料需要可编辑草稿和待补.txt")
    raw = (folder / "meta.draft.json").read_bytes()
    form = parse(raw)
    require(isinstance(form, dict), "草稿应为 JSON 对象")
    delivery_fields.require_public(form)
    if not text(form.get("record_id")) or not text(form.get("provider")):
        # Supplement the serialized copy only. Leave editable drafts and existing values intact.
        start.complete_defaults(form, None, folder.parent)
        raw = start.encode(form)
    code = form.get("record_id")
    check_id(code, known)
    facts = [form.get("objective"), form.get("conclusion"), form.get("design", {}).get("summary")]
    facts.extend(step.get(k) for step in form.get("steps", []) for k in FIELDS)
    require(text(form.get("title")) and any(text(v) and v.strip() not in PLACEHOLDERS for v in facts),
            "请先把有出处的内容写入草稿 " + code)
    refs = [item for _, item in start.references(form)]
    require(refs, "待补稿缺原件定位 " + code)
    for ref in refs:
        require(isinstance(ref, dict) and ref.get("path") in originals,
                "待补稿引用未在本批原件中找到 " + code)
        desc = ref.get("description")
        require(text(desc) and desc.strip() not in PLACEHOLDERS and desc.strip() != ref["path"],
                "请说明在原件何处核对 " + code)
    note = (folder / "待补.txt").read_text(encoding="utf-8-sig").strip()
    require(note and note not in PLACEHOLDERS, "缺少待补说明 " + code)
    notes.append(f"{form['title'].strip()} · {refs[0]['path']}\n{note}")
    save(bundle, index, f"待补/{code}/meta.draft.json", BytesIO(raw))
    index["pending"].append(code)


def require_sources(root, rows, missing):
    """A packaged attachment must match a selected file or a selected ZIP member."""
    for row in rows:
        if not missing:
            return
        if not row["path"].lower().endswith(".zip"):
            continue
        path = root / row["path"]
        with path.open("rb") as stream:
            require(start.digest(stream) == row["sha256"], "原始 ZIP 发生变化")
            with ZipFile(stream) as z:
                for item in z.infolist():
                    if not missing:
                        return
                    if item.is_dir() or item.flag_bits & 1:
                        continue
                    with z.open(item) as f:
                        missing.discard(start.digest(f))
    require(not missing, f"{len(missing)} 个单例附件与所选原件不一致或不在本次交接范围内")


def stamp(path):
    info = start.regular(path)
    return info.st_size, info.st_mtime_ns, info.st_ino


def pack(source, work, out, *, exclude=None):
    """Source is the explicitly selected, authorized original set, not the workspace."""
    check_output(out, source, work)
    require(out.suffix.lower() == ".zip", "请使用 ZIP 输出文件")
    start.regular(work)
    require(work.is_dir() and not (work.resolve().is_relative_to(source.resolve())
            or source.resolve().is_relative_to(work.resolve())), "原件和工作目录必须分开")
    require(all(p.name in ("已整理", "待补") for p in work.iterdir()),
            "工作目录中有未归类的材料，请分别放入已整理或待补目录，其他文件留在工作目录外")
    require(not Path(__file__).resolve().is_relative_to(source.resolve()), "原件目录不能包含技能目录")
    # A source archive is itself an original. Never replace it with extracted members.
    paths = sorted(start.files(source))
    check_paths(paths)
    root = source if source.is_dir() else source.parent
    skip = {}
    if exclude is not None:
        start.regular(exclude)
        require(not exclude.resolve().is_relative_to(source.resolve()), "排除清单应放在原件目录外")
        skip = parse(exclude.read_bytes())
        require(isinstance(skip, dict) and skip.keys() <= set(paths) and all(text(v) for v in skip.values()),
                "请按原相对路径逐项填写排除理由")
    paths = [p for p in paths if p not in skip]
    require(paths, "没有可交接的原件")
    originals = set(paths)
    index = {"version": 1, "ready": [], "pending": [], "files": {}, "originals": []}
    locations, notes, known, reused = {}, [], set(), {}
    snapshot = {p: stamp(root / p) for p in paths}
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        candidate = Path(tmp) / "transfer.zip"
        with ZipFile(candidate, "x") as bundle:
            for category in ("已整理", "待补"):
                base = work / category
                if not base.exists() and not base.is_symlink():
                    continue
                start.regular(base)
                for folder in sorted(base.iterdir()):
                    start.regular(folder)
                    require(folder.is_dir(), "每份材料应有独立目录 " + folder.name)
                    payload = set(start.files(folder))
                    if category == "已整理":
                        ledger = add_ready(folder, payload, bundle, index, locations, known, skip)
                        if ledger.get("reused"):
                            reused[ledger["sha256"]] = {a["sha256"] for a in ledger["attachments"]}
                    else:
                        add_draft(folder, payload, bundle, index, notes, known, originals)
            require(known, "没有可交接的标准包或有内容的工作稿")
            if notes:
                save(bundle, index, "待补清单.txt", BytesIO(("\n\n".join(notes) + "\n").encode()))
            unmatched = set(locations)
            # Whole original ZIPs that are also deliverables can use the existing v1 file pointer.
            for code in index["ready"]:
                target = f"已整理/{code}/{code}.zip"
                locations.setdefault(index["files"][target], {"file": target})
            for rel in paths:
                path = root / rel
                with path.open("rb") as stream:
                    sha = start.digest(stream)
                    unmatched.discard(sha)
                    # Exact original ZIP match also verifies its already checked members.
                    if rel.lower().endswith(".zip") and sha in reused:
                        unmatched.difference_update(reused.pop(sha))
                    if sha not in locations:
                        stream.seek(0)
                        target = "原件/" + rel
                        require(save(bundle, index, target, stream) == sha, "复制时原件发生变化 " + rel)
                        locations[sha] = {"file": target}
                index["originals"].append(dict(path=rel, size=snapshot[rel][0], sha256=sha, **locations[sha]))
            require(not reused, "已复用的单例包与本批原始 ZIP 不一致，请核对原包版本")
            require_sources(root, index["originals"], unmatched)
            index["index_sha256"] = hashlib.sha256(start.encode(index)).hexdigest()
            manifest = start.encode(index)
            bundle.writestr(INDEX, manifest)
        with ZipFile(candidate) as check:
            require(set(check.namelist()) == set(index["files"]) | {INDEX}
                    and check.read(INDEX) == manifest, "交接包索引异常")
            for path, sha in index["files"].items():
                with check.open(path) as f:
                    require(start.digest(f) == sha, "交接包回读异常 " + path)
        require(snapshot == {p: stamp(root / p) for p in start.files(source) if p not in skip},
                "打包期间原件或文件清单发生变化，请重新核对")
        require(not out.exists() and not out.is_symlink(), "不能覆盖已有交接包")
        candidate.rename(out)
    return {"status": "packed", "ready": len(index["ready"]), "pending": len(notes),
            "originals": len(paths), "excluded": len(skip), "file": str(out)}


def restore(folder, out):
    """Verify an extracted transfer; recover originals without trusting stored paths."""
    check_output(out, folder)
    files = set(start.files(folder))
    require(INDEX in files, "缺交接索引")
    index = parse((folder / INDEX).read_bytes())
    require(index.get("version") == 1 and isinstance(index.get("files"), dict), "交接索引格式异常")
    checksum = index.pop("index_sha256", None)
    require(checksum == hashlib.sha256(start.encode(index)).hexdigest(), "交接索引发生变化")
    require(files == set(index["files"]) | {INDEX}, "解压文件与交接索引不一致")
    check_paths(files)
    for path, sha in index["files"].items():
        with (folder / path).open("rb") as f:
            require(start.digest(f) == sha, "交接文件摘要不符 " + path)
    rows = index["originals"]
    require(isinstance(rows, list) and rows, "没有原件目录")
    check_paths(row["path"] for row in rows)
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        stage = Path(tmp) / "originals"
        for row in rows:
            name, source = row["path"], row["file"]
            require(source in index["files"], "原件位置未登记")
            target = stage / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as dst:
                if "member" in row:
                    with ZipFile(folder / source) as z, z.open(row["member"]) as src:
                        sha = start.digest(src, dst)
                else:
                    with (folder / source).open("rb") as src:
                        sha = start.digest(src, dst)
            require(sha == row["sha256"] and target.stat().st_size == row["size"], "原件还原失败 " + name)
        require(not out.exists() and not out.is_symlink(), "不能覆盖已有还原目录")
        stage.rename(out)
    return {"status": "restored", "originals": len(rows), "folder": str(out)}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    modes = cli.add_subparsers(dest="mode", required=True)
    create = modes.add_parser("pack", help="打包本次授权的原件、成品与待补稿")
    create.add_argument("source", type=Path, help="仅含本次可交接资料的目录，或单个文件")
    create.add_argument("work", type=Path, help="内含已整理或待补子目录")
    create.add_argument("--exclude", type=Path, help="逐文件排除理由 JSON，留在本地")
    recover = modes.add_parser("restore", help="核对解压后的交接目录并还原原件")
    recover.add_argument("folder", type=Path)
    for op in (create, recover):
        op.add_argument("--out", type=Path, required=True)
    args = cli.parse_args()
    try:
        if args.mode == "pack":
            result = pack(args.source, args.work, args.out, exclude=args.exclude)
        else:
            result = restore(args.folder, args.out)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, BadZipFile, RuntimeError, EOFError, zlib.error) as exc:
        detail = str(exc)
        if "编号重复" in detail:
            detail = "同一份记录重复放入，请核对已整理和待补目录，保留对应版本。"
        elif detail.startswith(("记录编号", "包内正文位置或编号", "缺少 record_id", "缺少 provider")):
            detail = "单例包和清单不配套，请从原件重新生成并保持原名。"
        else:
            detail = re.sub(r"TMP-[A-Fa-f0-9]{16}", "", detail).strip()
        print(json.dumps({"status": "input_error", "detail": detail}, ensure_ascii=False))
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
