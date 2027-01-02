"""UniPat final review. Read only case files. Index matches are leads, never verdicts."""
import argparse
import csv
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import tempfile
from zipfile import ZipFile, BadZipFile
import zlib

if __package__:
    from . import final_signals as evidence
else:
    import final_signals as evidence

RULE = "unipat-20270102.1"
INDEX = "_work/终检/原件索引_v3.sqlite3"
OFFICE = (".docx", ".xlsx", ".pptx", ".xlsm")
LIMIT = 128 * 1024 * 1024


def hash_stream(stream):
    h = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        h.update(chunk)
    return h.hexdigest()


def fingerprint(z, member):
    name = member.filename
    with z.open(member) as f:
        if not name.lower().endswith(OFFICE):
            return [(name, hash_stream(f))]
        raw = f.read(LIMIT + 1)
    if len(raw) > LIMIT:
        raise ValueError("Office 大文件须另核")
    with ZipFile(io.BytesIO(raw)) as doc:
        if sum(p.file_size for p in doc.infolist()) > 4 * LIMIT:
            raise ValueError("Office 展开过大")
        parts, media = [], []
        for part in sorted(doc.infolist(), key=lambda x: x.filename):
            sub = part.filename
            if part.is_dir() or sub.startswith("docProps/"):
                continue
            with doc.open(part) as f:
                digest = hash_stream(f)
            parts.append((sub, digest))
            if sub.startswith(("word/media/", "xl/media/", "ppt/media/")):
                media.append((name + "!/" + sub, digest))
        if not parts:
            raise ValueError("Office 结构异常")
        return [(name, hashlib.sha256(json.dumps(parts).encode()).hexdigest())] + media


def _scan(path, *, index_only=False, hashes_only=False):
    before = path.stat()
    with ZipFile(path) as z:
        infos = [m for m in z.infolist() if not m.is_dir()]
        metas = [m for m in infos if Path(m.filename).name == "meta.json"]
        if len(metas) != 1 or metas[0].file_size > 16 * 1024**2:
            raise ValueError("非单例或无有效正文")
        meta = json.loads(z.read(metas[0]))
        code = meta.get("record_id") if isinstance(meta, dict) else None
        if not isinstance(code, str) or not code:
            raise ValueError("缺编号")
        if len({m.filename for m in infos}) != len(infos) or sum(m.file_size for m in infos) > 4*1024**3:
            raise ValueError("重名或超限")
        entries = []
        for item in infos:
            if item == metas[0]:
                continue
            if item.filename.lower().endswith(".zip"):
                raise ValueError("嵌套压缩包")
            entries.extend(fingerprint(z, item))
        view = None if hashes_only else evidence.analyze(z, infos, meta, entries, index_only=index_only)
    after = path.stat()
    if (before.st_size, before.st_mtime_ns, before.st_ino) != (after.st_size, after.st_mtime_ns, after.st_ino):
        raise ValueError("扫描期间文件变化")
    if not entries:
        raise ValueError("未附原件")
    return code, entries, view


def inspect(path):
    return _scan(path, hashes_only=True)[:2]


def index_one(conn, kind, path, label, expected=None):
    code, entries, view = _scan(path, index_only=True)
    if expected and expected != code and expected != code + "_候选":
        raise ValueError("归档编号不符")
    conn.executemany("INSERT INTO files VALUES (?,?,?,?,?)",
                     ((kind, code, label, n, h) for n,h in entries))
    evidence.add_profiles(conn, kind, code, label, view)
    return [(item["file"],item["location"]) for item in view["signals"] if item["kind"]=="unread"]


def build(db_path, history, batch, roster=None, public=None):
    roots = [("历史", Path(p).resolve()) for p in history] + [("本批", Path(p).resolve()) for p in batch]
    if not history or not batch or any(not root.is_dir() for _, root in roots):
        raise ValueError("须同时提供历史单例和同批候验目录")
    for i, (_, a) in enumerate(roots):
        if any(a == b or b in a.parents or a in b.parents for _, b in roots[:i]):
            raise ValueError("目录范围重叠")
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.is_symlink():
        raise ValueError("索引不能是链接")
    with tempfile.TemporaryDirectory(dir=db_path.parent) as tmp:
        dest = Path(tmp) / "index.db"
        conn = sqlite3.connect(dest)
        try:
            conn.executescript("""
                CREATE TABLE files(kind, code, path, member, digest);
                CREATE TABLE skipped(kind, path, reason);
                CREATE TABLE stats(data);
                CREATE TABLE roster(task PRIMARY KEY, code);
            """)
            evidence.create_index(conn, public)
            if roster:
                with roster.open(encoding="utf-8-sig", newline="") as f:
                    conn.executemany("INSERT INTO roster VALUES (?,?)",
                                     ((r["题号"], r["题目名称"]) for r in csv.DictReader(f)))
            for i, (kind, root) in enumerate(roots):
                for p in sorted(root.rglob("*")):
                    if p.suffix.lower() != ".zip" or p.name.startswith("._"):
                        continue
                    label = str(i) + "/" + p.relative_to(root).as_posix()
                    try:
                        if p.is_symlink() or not p.is_file():
                            raise ValueError("非常规包")
                        if getattr(p.stat(), "st_flags", 0) & 0x40000000:
                            raise ValueError("iCloud 未落盘，不触发下载")
                        limits = index_one(conn, kind, p, label)
                    except (ValueError, OSError, BadZipFile, RuntimeError, EOFError, zlib.error) as exc:
                        conn.execute("INSERT INTO skipped VALUES (?,?,?)", (kind, label, str(exc)[:160]))
                        continue
                    for member,reason in limits:
                        conn.execute("INSERT INTO skipped VALUES (?,?,?)", (kind, label+"!/"+member, reason))
            conn.execute("CREATE INDEX specimen_group ON specimens(kind,code,path,member,location)")
            conn.executescript("CREATE INDEX hashes ON files(digest); CREATE INDEX cases ON files(code);")
            counts = dict(conn.execute("SELECT kind,count(DISTINCT code) FROM files GROUP BY kind"))
            if not counts.get("历史") or not counts.get("本批"):
                raise ValueError("历史或本批无可用单例，原索引不变")
            stats = dict(rule=RULE, counts=counts,
                         visual_missing=evidence.extra.missing_count(conn),
                         visual=conn.execute("SELECT count(*) FROM visual").fetchone()[0],
                         public_values=conn.execute("SELECT count(*) FROM published").fetchone()[0],
                         sample_sets=conn.execute("SELECT count(*) FROM (SELECT 1 FROM specimens GROUP BY kind,code,path,member,location)").fetchone()[0],
                         roots=[p.name for _, p in roots],
                         skipped=conn.execute("SELECT count(*) FROM skipped").fetchone()[0],
                         roster=conn.execute("SELECT count(*) FROM roster").fetchone()[0],
                         missing=conn.execute("SELECT count(*) FROM roster r WHERE NOT EXISTS "
                            "(SELECT 1 FROM files f WHERE f.code=r.code AND f.kind='历史')").fetchone()[0])
            conn.execute("INSERT INTO stats VALUES (?)", (json.dumps(stats),))
            conn.commit()
        finally:
            conn.close()
        dest.chmod(0o600)
        dest.replace(db_path)
    return stats


def combine(local, other):
    """Union snapshots with identical rosters. Never import decisions or replace source files."""
    if not other.is_file() or not local.is_file() or local.samefile(other):
        raise ValueError("需要两份不同的已建索引")
    with tempfile.TemporaryDirectory(dir=local.parent) as tmp:
        target = Path(tmp) / "combined.db"
        db = sqlite3.connect(target.resolve().as_uri(), uri=True)
        src = sqlite3.connect(local.resolve().as_uri()+"?mode=ro",uri=True)
        try:
            src.backup(db)
            db.execute("ATTACH DATABASE ? AS peer", (other.resolve().as_uri()+"?mode=ro",))
            a,b = (json.loads(db.execute("SELECT data FROM "+x+".stats").fetchone()[0]) for x in ("main","peer"))
            if a["rule"] != RULE or b["rule"] != RULE or a.get("peer") or b.get("peer"):
                raise ValueError("仅合并两份同版单机索引")
            if set(db.execute("SELECT * FROM main.roster")) != set(db.execute("SELECT * FROM peer.roster")):
                raise ValueError("清单不同")
            db.execute("INSERT INTO main.specimens SELECT kind,code,'peer/'||path,member,location,digest FROM peer.specimens")
            db.execute("INSERT OR IGNORE INTO main.published SELECT * FROM peer.published")
            db.execute("INSERT OR IGNORE INTO main.visual SELECT * FROM peer.visual")
            a["visual"]=db.execute("SELECT count(*) FROM main.visual").fetchone()[0]
            a.update(public_values=db.execute("SELECT count(*) FROM main.published").fetchone()[0],
                     sample_sets=a["sample_sets"]+b["sample_sets"])
            db.execute("INSERT INTO main.files SELECT kind,code,'peer/'||path,member,digest FROM peer.files")
            db.execute("INSERT INTO main.skipped SELECT kind,'peer/'||path,reason FROM peer.skipped")
            a["visual_missing"]=evidence.extra.missing_count(db)
            a.update(peer=b["roots"], skipped=a["skipped"]+b["skipped"],
                     counts=dict(db.execute("SELECT kind,count(DISTINCT code) FROM main.files GROUP BY kind")),
                     missing=db.execute("SELECT count(*) FROM main.roster r WHERE NOT EXISTS "
                       "(SELECT 1 FROM main.files f WHERE f.code=r.code AND f.kind='历史')").fetchone()[0])
            db.execute("UPDATE main.stats SET data=?", (json.dumps(a),))
            db.commit()
        finally:
            src.close()
            db.close()
        target.chmod(0o600)
        target.replace(local)
    return a


def match(path, db_path):
    code, entries, view = _scan(path)
    if not db_path.is_file() or db_path.is_symlink():
        raise ValueError("未建立可核对的历史及同批索引")
    db = sqlite3.connect(db_path.resolve().as_uri()+"?mode=ro", uri=True)
    try:
        stats = json.loads(db.execute("SELECT data FROM stats").fetchone()[0])
        if stats["rule"] != RULE or not stats["counts"]["历史"] or not stats["counts"]["本批"]:
            raise ValueError("索引版本或范围无效，须重建本批与历史样本索引后核对")
        hits = []
        for name, digest in entries:
            for kind, other, member, src in db.execute(
                    "SELECT kind,code,member,min(path) FROM files WHERE digest=? AND code<>? "
                    "GROUP BY kind,code,member ORDER BY kind,code,member", (digest, code)):
                hits.append([name, kind, other, member, src, digest])
        tasks = [r[0] for r in db.execute("SELECT task FROM roster WHERE code=? ORDER BY task", (code,))]
        aliases = [r[0] for r in db.execute("SELECT task FROM roster WHERE code=? ORDER BY task",
                                             (code[:-3] if code.endswith("_候选") else code+"_候选",))]
        signals = view["signals"] + evidence.cross_checks(db,code,view)
        coverage = dict(indexed=stats.get("visual",0), current=len(view["visual"]),
                        candidates=len(view["visual_names"]))
        blocks = [s["file"]+" 含程序或临时文件，须先清理送审副本" for s in signals if s["kind"]=="software"]
        return dict(code=code, stats=stats, visual_coverage=coverage, tasks=tasks, aliases=aliases, hits=hits, signals=signals,
                    inventory=view['files'], blocks=blocks)
    finally:
        db.close()


CHECKS = {
    "1": "来源。只接受未公开的一手记录。核真实日期、操作、原生导出或未裁剪原图及复算依据。对照论文全文、预印本、教材、附录和数据库。引用方法不能证明结果来自公开资料，未检出或多几个数也不能证明私有。确认时依据以「闭源一手私有数据」开头，列实际文件和位置，未确认填 unknown。",
    "2": "同批。核样本、批次、方法及以往整组覆盖范围。同一次联检按分组、指标或行拆题须合回主单。共用实测原单时逐批核独立制备、独立上机和完整原始图谱。定量核导出、定标、质控和单位。",
    "3": "流程。至少三个实质操作、观测或决策步骤，推荐六步。保留完整排错和验证过程。单列阶段须有独立产物和实测表征。真实失败、轻微记录瑕疵据实复核。实测图不可跨题复用。",
    "4": "重复。查同批、历史、早期试交、候选和正式版。核关联题号及双方附件位置。共用辅助材料与复用结果分开核对。未命中仍查转写、裁剪和改名。",
    "5": "真实性。查模拟、虚构、占位、共用参考膜或异常雷同读数。命中须核同期原始记录、上机文件和复算依据。删数或改定性不能消除问题。",
    "6": "配图。逐图核样品、步骤及出处。区分文档内嵌图和实际展示图。去掉错图后仍须有本批未裁剪实测图和原生导出，说明书与模板只能辅助说明。",
    "7": "原件。写包内原始记录文件名与位置。核原生导出、完整原册扫描或未裁剪实测图，查样品对应、异常点、对照及设备。手抄、重绘和截图不能替代。程序和临时文件不得随包交付。",
    "8": "一致性。核图文、数量、物料、原始读数与计算。缺关键图表须补原件。仅当操作栏、原图文件名和原始测量表一致，只有一处非核心文字错，才按笔误更正。",
    "9": "返修。核原任务实际送审版本、qc-report.md 与人审意见，逐项写明原件及实质修订位置。缺回执不能判首交。核实首交依据。重提须再过单题质检和跨题终检，单题至少80分、零事实冲突、零步骤空字段。",
}


def prompts(report):
    groups = {}
    for name, kind, code, member, src, digest in report["hits"]:
        key = name, digest
        groups.setdefault(key, set()).add(code)
    checks = {"final:"+key: value for key, value in CHECKS.items()}
    checks["final:4"] += " 原清单同名题号 " + str(report["tasks"]) + "，按题号核版本。"
    if report.get("aliases"):
        checks["final:4"] += " 正式版与候选版另有题号 " + str(report["aliases"]) + "，核实两个版本和提交范围。"
    if report["stats"]["skipped"] or report["stats"]["missing"] or not report["stats"]["roster"]:
        checks["final:4"] += " 索引有未覆盖范围，须给出补查依据，未核清不得通过。"
    if not report["stats"].get("public_values"):
        checks["final:1"] += " 未加载公开数值对照，须另核公开原文和附录。"
    for i, ((name, digest), others) in enumerate(sorted(groups.items())):
        ids = sorted(others)
        checks["final:match:"+str(i)] = dict(
            file=name, digest=digest, count=len(ids), examples=ids[:12],
            group=hashlib.sha256(json.dumps(ids).encode()).hexdigest(),
            check="按索引展开全部关联编号，核两端位置。依据开头按实际写「共用辅助材料」「独立批次」「归入主单」之一，附关联编号。独立批次须逐项写明制备、上机、原图位置；合并只允许本题为主单时申请，并注明「本题为主单」。原图重复未排除时不得通过。")
    vis = report.get("visual_coverage", {})
    if vis.get("candidates") and (vis["current"] < vis["candidates"] or not vis["indexed"] or report["stats"].get("visual_missing")):
        checks["final:3"] += " 近图指纹覆盖不全，须人工比对未覆盖图片，未命中不证明未复用。"
    for signal in report.get("signals",[]):
        key = "final:" + str(signal["category"])
        if isinstance(checks[key], str):
            checks[key] = dict(check=checks[key], signals=[])
        checks[key]["signals"].append(signal)
    return checks


def evidence_errors(audit, actual_names):
    errors = []
    for key, row in audit.items():
        if not key.startswith("final:") or not isinstance(row, dict) or row.get("status") != "pass":
            continue
        basis = str(row.get("basis", "")).strip()
        trace = str(row.get("source", "")) + " " + basis
        if key == "final:1" and not basis.startswith("闭源一手私有数据"):
            errors.append("终检来源须有闭源一手私有数据依据")
        if key in ("final:1", "final:7") and not any(n and n in trace for n in actual_names):
            errors.append(key + " 未定位本包实际附件名")
        if key == "final:4" and "补查依据" in str(row.get("prompt")) and "补查" not in trace:
            errors.append("终检索引未覆盖全部记录，须注明补查依据")
        prompt = row.get("prompt")
        if isinstance(prompt,dict):
            for s in prompt.get("signals",[]):
                filename = Path(s["file"]).name
                if s["kind"] in ("near_image","stage_scope","report_layout","temperature",
                                  "named_gap","caption_conflict","plate_drift","overflow"):
                    if Path(s["file"].split("!/")[0]).name not in trace or s["location"].split("、")[0] not in trace:
                        errors.append(key+" 缺命中文件及位置 "+s["file"]+" "+s["location"])
                    if s["kind"] == "near_image" and (filename not in trace or not all(a["code"] in trace for a in s["peers"])):
                        errors.append(key+" 未核对近图关联编号")
                    if s["kind"] == "plate_drift" and (Path(s["other_file"]).name not in trace or s["other_location"] not in trace):
                        errors.append(key+" 未核对跨日对照表")
                if s["kind"]=="software":
                    errors.append(key+" 不得保留程序或临时文件 "+filename)
                if s["kind"] in ("arithmetic","repeat_value","unread","public_values","sample_overlap","simulation"):
                    if filename not in trace:
                        errors.append(key+" 未核实命中文件 "+filename)
                if s["kind"]=="sample_overlap" and not any(a["code"] in trace for a in s["peers"]):
                    errors.append(key+" 未列明同样本对照编号")
                if s["kind"]=="public_values" and not (s["source"] in trace and s["place"] in trace):
                    errors.append(key+" 未定位公开来源和位置")
                if s["kind"]=="arithmetic" and not any(n in trace for n in s["locations"]):
                    errors.append(key+" 未定位复算表或单元格")
                if s["kind"]=="unread" and not any(x in trace for x in ("人工核读", "人工核对", "另行核读", "人工复核", "重新解析")):
                    errors.append(key+" 缺内部复读或重新解析依据 "+filename)
        if key.startswith("final:match:"):
            prompt = row.get("prompt")
            if not isinstance(prompt, dict) or not any(x in trace for x in prompt.get("examples", [])):
                errors.append(key + " 未给出关联编号")
            if not basis.startswith(("共用辅助材料", "独立批次", "归入主单")):
                errors.append(key + " 未核实重复材料用途")
            elif basis.startswith("独立批次") and not all(x in trace for x in ("制备", "上机", "原图")):
                errors.append(key + " 未列明独立制备、上机、原图")
            elif basis.startswith("归入主单") and "本题为主单" not in trace:
                errors.append(key + " 仅合并主单可申请，子题不重复提交")
    return errors


def examples(doc, roster):
    """Match explicit numbered citations after independent review. Never feeds the blind index."""
    import re
    with ZipFile(doc) as z:
        root = evidence.docs.xml(z,"word/document.xml")
    with roster.open(encoding="utf-8-sig",newline="") as f:
        records={}
        for r in csv.DictReader(f):
            task=r["题号"]
            if not task.isdecimal() or task in records:
                raise ValueError("原表题号重复或无效")
            records[task]=r
    groups=set()
    section=0
    found=[]
    for paragraph in root.iterfind(".//{*}p"):
        line=evidence.docs.words(paragraph)
        head=re.match(r"^([1-9])\s*[.、．].*?全量拒收",line)
        if head:
            section=int(head[1])
            groups.add(section)
        if line.startswith("三、"):
            section=0
        if not section or "#" not in line:
            continue
        for sentence in re.split("；(?=\\s*ISOPLEX_)",line):
            mentions=list(re.finditer(r"(ISOPLEX_[A-Z0-9]+(?:_候选)?)\s*[（(]\s*#(\d+)",sentence))
            if len(mentions)!=len(re.findall(r"#\d+",sentence)):
                raise ValueError("反例中的题号与题名需人工配对")
            for mention in mentions:
                code,task=mention.groups()
                row=records.get(task)
                if not row or row["题目名称"]!=code:
                    raise ValueError("反例与总表题号或名称不符 "+task)
                peer="与" in sentence[:mention.start()].rsplit("：",1)[-1] and "：" in re.sub("（[^）]+）","",sentence[:mention.start()])
                found.append(dict(task=task,code=code,section=section,
                      role="对照题" if peer or row["质检结论"]=="通过" else "反例",
                      feedback=row["简要说明"],category=row["问题类型"],excerpt=sentence.strip("◦ \t")))
    if groups!=set(range(1,10)) or not found:
        raise ValueError("未识别完整九类终检反例，须核对文档版本")
    return found


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--index", type=Path, default=Path(INDEX))
    sub = cli.add_subparsers(dest="action", required=True)
    cmd = sub.add_parser("index")
    cmd.add_argument("--history", action="append", required=True)
    cmd.add_argument("--batch", action="append", required=True)
    cmd.add_argument("--roster", type=Path)
    cmd.add_argument("--public", type=Path, help="可选，已核对的公开数值 CSV")
    sub.add_parser("combine").add_argument("other", type=Path)
    sub.add_parser("inspect").add_argument("zip", type=Path)
    cmd = sub.add_parser("examples", help="独审后对照平台 Word 反例，仅供核查")
    cmd.add_argument("document", type=Path)
    cmd.add_argument("--roster", type=Path, required=True)
    args = cli.parse_args()
    if args.action == "index":
        result = build(args.index, args.history, args.batch, args.roster, args.public)
    elif args.action == "examples":
        result = examples(args.document, args.roster)
    elif args.action == "combine":
        result = combine(args.index, args.other)
    else:
        result = match(args.zip, args.index)
        result["checks"] = prompts(result)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
