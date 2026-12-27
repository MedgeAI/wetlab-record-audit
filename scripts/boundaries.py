"""Read-only evidence and prior-coverage inventory. Never splits records or grants release."""
import argparse
from collections import defaultdict
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path, PurePosixPath
import re
import unicodedata
from zipfile import ZipFile, BadZipFile
import zlib

if __package__:
    from . import start
    from .finish import check_output, check_paths
    from .record_format import PLACEHOLDERS, archive_member, parse, require, text
else:
    import start
    from finish import check_output, check_paths
    from record_format import PLACEHOLDERS, archive_member, parse, require, text

RULE = "archive-boundaries-v1"
DOC_MAX = 128 * 1024 * 1024
META_MAX = 16 * 1024 * 1024
EVENT = {"action": "", "source": "", "location": "", "output": ""}


def entries(archive):
    for item in archive.infolist():
        archive_member(item)
    names = [item.filename for item in archive.infolist() if not item.is_dir()]
    check_paths(names)
    return sorted(names)


def fingerprint(stream, source):
    """Never write out ZIP members. Ignore document properties only in the secondary comparison."""
    if not source.lower().endswith(".docx"):
        digest = content = start.digest(stream)
    else:
        raw = stream.read(DOC_MAX + 1)
        require(len(raw) <= DOC_MAX, "Word 文件过大，请单独核对")
        digest = sha256(raw).hexdigest()
        with ZipFile(BytesIO(raw)) as doc:
            names = entries(doc)
            require("word/document.xml" in names and
                    sum(x.file_size for x in doc.infolist()) <= DOC_MAX, "Word 结构或大小异常")
            parts = []
            for name in names:
                if not name.startswith("docProps/"):
                    with doc.open(name) as part:
                        parts.append([name, start.digest(part)])
            content = sha256(start.encode(parts)).hexdigest()
    return {"source": source, "sha256": digest, "content_sha256": content}


def inspect(path, rel):
    before = start.regular(path)
    row = inspect_file(path, rel)
    after = start.regular(path)
    require((before.st_size, before.st_mtime_ns, before.st_ino) ==
            (after.st_size, after.st_mtime_ns, after.st_ino), "扫描期间文件发生变化")
    return row


def inspect_file(path, rel):
    with path.open("rb") as stream:
        if path.suffix.lower() != ".zip":
            entry = fingerprint(stream, rel)
            return {"path": rel, "sha256": entry["sha256"], "entries": [entry]}
        row = {"path": rel, "sha256": start.digest(stream), "entries": []}
        with ZipFile(stream) as archive:
            for name in entries(archive):
                require(not name.lower().endswith(".zip"), "请先还原交接目录，选择单例包或原件")
                with archive.open(name) as member:
                    if PurePosixPath(name).name == "meta.json":
                        require("record_id" not in row, "请逐份选择单例 ZIP")
                        raw = member.read(META_MAX + 1)
                        require(len(raw) <= META_MAX, "正文过大，请单独核对")
                        meta = parse(raw)
                        require(meta.get("schema_version") == "1.0", "单例包应为 Schema 1.0")
                        row["record_id"] = meta.get("record_id")
                    else:
                        row["entries"].append(fingerprint(member, rel + "!/" + name))
    require(row["entries"], "空包或只有正文 " + rel)
    return row


def inventory(root, *, history=False):
    require(root.is_dir(), "请指定目录")
    paths = sorted(start.files(root))
    check_paths(paths)
    require(all("!/" not in name for name in paths), "原文件路径与 ZIP 成员路径有歧义")
    files = [inspect(root / name, name) for name in paths if not history or name.lower().endswith(".zip")]
    require(files, "没有历史单例 ZIP" if history else "没有原件")
    if history:
        require(all(text(row.get("record_id")) for row in files), "历史目录须放已核实的单例 ZIP")
    return files


def scan(root, history=None):
    if history is not None:
        require(not (history.resolve().is_relative_to(root.resolve()) or
                     root.resolve().is_relative_to(history.resolve())), "原件和历史目录请分开")
    items = inventory(root)
    prior = inventory(history, history=True) if history else []
    previous = defaultdict(list)
    for row in prior:
        for att in row["entries"]:
            previous[att["content_sha256"]].append((row, att))
    matches = []
    for row in items:
        for entry in row["entries"]:
            for old, att in previous[entry["content_sha256"]]:
                matches.append({"source": entry["source"], "history": old["path"],
                                "record_id": old["record_id"], "member": att["source"],
                                "match": "exact" if entry["sha256"] == att["sha256"] else "docx_content"})
    return {"rule": RULE, "inventory": items, "history": prior, "matches": matches,
            "history_scope": "", "candidates": [],
            "template": {"unit": "待核", "question": "", "start": "", "output": "", "basis": "",
                         "result": {"source": "", "location": ""},
                         "events": [EVENT.copy() for _ in range(3)], "conflicts": "unknown",
                         "history": {}, "other_history": "", "peers": {}}}


def normalized(value):
    if not text(value):
        return ""
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", value).casefold())


EMPTY = {normalized(v) for v in PLACEHOLDERS | {"unknown", "待填", "待核", "待补", "不详", "同上", "见附件"}}


def known(value):
    return normalized(value) not in EMPTY


def relation(value):
    """Only explicit, substantiated judgements count. A matching digest is not a judgement."""
    return value.get("relation") if isinstance(value, dict) and known(value.get("basis")) else None


def record_key(item):
    value = item.get("record_id")
    return start.key(value.strip()).removeprefix("isoplex_") if text(value) else None


def evaluate(row, slot, source_index, prior, matches, scope):
    require(isinstance(row, dict), "候选应为对象")
    sources, issues = set(), []

    def locate(item):
        require(isinstance(item, dict), "原件定位应为对象")
        source = item.get("source")
        if source in source_index and known(item.get("location")):
            sources.add(source)
            return source_index[source][0], normalized(item["location"])
        return None

    result = locate(row.get("result", {}))
    if not result:
        issues.append("未定位最终产出")
    for key in ("question", "start", "output", "basis"):
        if not known(row.get(key)):
            issues.append("未核实 " + key)
    if row.get("unit") not in ("单独", "全组"):
        issues.append("仅覆盖局部或独立范围待核")
    if row.get("conflicts") != "clear":
        issues.append("关键冲突未核清")
    events = row.get("events", [])
    require(isinstance(events, list), "活动应为列表")
    anchors, actions, outputs = set(), set(), set()
    for item in events:
        anchor = locate(item)
        if (not anchor or item.get("role", "event") != "event" or
                not known(item.get("action")) or not known(item.get("output"))):
            issues.append("活动、产出或位置未核清")
            continue
        action, output = normalized(item["action"]), normalized(item["output"])
        if anchor in anchors or action in actions or output in outputs:
            issues.append("活动、产出或证据位置重复，须核对活动边界")
            continue
        anchors.add(anchor)
        actions.add(action)
        outputs.add(output)

    history = row.get("history", {})
    require(isinstance(history, dict) and history.keys() <= prior.keys(), "关联了清单以外的历史包")
    hits = {path for source in sources for path in matches[source]}
    # A former delivery itself cannot earn another credit simply by rewording its conclusion.
    frozen = {source_index[s][1] for s in sources}
    existing = {source_index[s][2] for s in sources} - {None}
    covered, uncertain = [], []
    for path, archived in prior.items():
        decision = relation(history.get(path))
        if decision == "covered" and result and known(row.get("basis")):
            covered.append(path)
        elif archived["sha256"] in frozen or record_key(archived) in existing:
            uncertain.append(path)
        elif decision != "distinct" and (path in hits or path in history or not known(row.get("other_history"))):
            uncertain.append(path)
    return dict(slot=slot, sources=sorted(sources), issues=issues, result=result, anchors=anchors,
                output=normalized(row.get("output")), start=normalized(row.get("start")),
                peers=row.get("peers", {}), covered=covered, history_unresolved=uncertain,
                scoped=bool(prior and known(scope)))


def check(expected, review):
    for key in ("rule", "inventory", "history", "matches"):
        require(review.get(key) == expected[key], "原件、历史包或匹配清单变化，请重新扫描 " + key)
    index = {entry["source"]: (entry["content_sha256"], row["sha256"], record_key(row))
             for row in expected["inventory"] for entry in row["entries"]}
    prior = {row["path"]: row for row in expected["history"]}
    matches = defaultdict(set)
    for match in expected["matches"]:
        matches[match["source"]].add(match["history"])
    scope = review.get("history_scope", "")
    candidates = review.get("candidates")
    require(isinstance(candidates, list) and candidates, "请先填写候选或待核材料")
    rows = [evaluate(row, str(i), index, prior, matches, scope) for i, row in enumerate(candidates, 1)]
    items, used = [], set()
    counts = dict(independent=0, covered=0, new=0, pending=0, history_unverified=0)
    for row in rows:
        issues = row["issues"]
        used.update(row["sources"])
        require(isinstance(row["peers"], dict) and row["peers"].keys() <=
                {other["slot"] for other in rows if row is not other}, "同批关系指向不存在的候选")
        unique = row["anchors"].copy()
        for other in rows:
            if row is other:
                continue
            unique.difference_update(other["anchors"])
            if row["result"] and (row["result"] == other["result"] or
                                  (row["start"] and row["output"] and row["start"] == other["start"]
                                   and row["output"] == other["output"])):
                issues.append("与候选 " + other["slot"] + " 起点和产出或产出位置重叠")
            if (relation(row["peers"].get(other["slot"])) != "distinct" or
                    relation(other["peers"].get(row["slot"])) != "distinct"):
                issues.append("与候选 " + other["slot"] + " 的边界未双向核清")
        if len(unique) < 3:
            issues.append("不足三项具有各自产出与位置的独立活动")
        if row["covered"]:
            status = "covered"
        elif issues:
            status = "pending"
        elif row["history_unresolved"] or not row["scoped"]:
            status = "history_unverified"
        else:
            status = "new"
        counts[status] += 1
        counts["independent"] += int(not issues)
        items.append(dict(slot=row["slot"], sources=row["sources"], status=status,
                          independent=not issues, unique_activities=len(unique),
                          covered=row["covered"], history_unresolved=row["history_unresolved"],
                          issues=list(dict.fromkeys(issues))))
    return dict(rule=RULE, counts=counts, items=items, history_scope=scope,
                unassigned=sorted(index.keys() - used), review_sha256=sha256(start.encode(review)).hexdigest(),
                submitted=False, notice="仅按已核对范围清点候选。已覆盖可包括关联片段。未评分、未提交。")


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    modes = cli.add_subparsers(dest="mode", required=True)
    for mode in ("scan", "check"):
        cmd = modes.add_parser(mode)
        cmd.add_argument("source", type=Path)
        cmd.add_argument("--history", type=Path)
        cmd.add_argument("--out", type=Path, required=True)
        if mode == "check":
            cmd.add_argument("--review", type=Path, required=True)
    args = cli.parse_args()
    try:
        check_output(args.out, args.source, *([args.history] if args.history else []))
        form = scan(args.source, args.history)
        if args.mode == "scan":
            filename, data = "review.json", form
            info = {"files": len(form["inventory"]), "matches": len(form["matches"])}
        else:
            start.regular(args.review)
            filename, data = "result.json", check(form, parse(args.review.read_bytes()))
            info = data["counts"]
        args.out.mkdir(parents=True, mode=0o700)
        (args.out / filename).write_bytes(start.encode(data))
        print(json.dumps(info, ensure_ascii=False))
        return 0
    except (ValueError, OSError, TypeError, KeyError, AttributeError, EOFError, RuntimeError,
            BadZipFile, zlib.error) as exc:
        print(json.dumps({"status": "input_error", "detail": str(exc)}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
