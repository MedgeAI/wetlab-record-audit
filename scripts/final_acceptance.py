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

RULE = "unipat-20261230.1"
INDEX = "_work/终检/原件索引.sqlite3"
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


def inspect(path):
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
    after = path.stat()
    if (before.st_size, before.st_mtime_ns, before.st_ino) != (after.st_size, after.st_mtime_ns, after.st_ino):
        raise ValueError("扫描期间文件变化")
    if not entries:
        raise ValueError("未附原件")
    return code, entries


def build(db_path, history, batch, roster=None):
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
                        code, entries = inspect(p)
                    except (ValueError, OSError, BadZipFile, RuntimeError, EOFError, zlib.error) as exc:
                        conn.execute("INSERT INTO skipped VALUES (?,?,?)", (kind, label, str(exc)[:160]))
                        continue
                    conn.executemany("INSERT INTO files VALUES (?,?,?,?,?)",
                                     ((kind, code, label, n, h) for n, h in entries))
            conn.executescript("CREATE INDEX hashes ON files(digest); CREATE INDEX cases ON files(code);")
            counts = dict(conn.execute("SELECT kind,count(DISTINCT code) FROM files GROUP BY kind"))
            if not counts.get("历史") or not counts.get("本批"):
                raise ValueError("历史或本批无可用单例，原索引不变")
            stats = dict(rule=RULE, counts=counts, roots=[p.name for _, p in roots],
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
            db.execute("INSERT INTO main.files SELECT kind,code,'peer/'||path,member,digest FROM peer.files")
            db.execute("INSERT INTO main.skipped SELECT kind,'peer/'||path,reason FROM peer.skipped")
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
    code, entries = inspect(path)
    if not db_path.is_file() or db_path.is_symlink():
        raise ValueError("未建立可核对的历史及同批索引")
    db = sqlite3.connect(db_path.resolve().as_uri()+"?mode=ro", uri=True)
    try:
        stats = json.loads(db.execute("SELECT data FROM stats").fetchone()[0])
        if stats["rule"] != RULE or not stats["counts"]["历史"] or not stats["counts"]["本批"]:
            raise ValueError("索引版本或范围无效")
        hits = []
        for name, digest in entries:
            for kind, other, member, src in db.execute(
                    "SELECT kind,code,member,min(path) FROM files WHERE digest=? AND code<>? "
                    "GROUP BY kind,code,member ORDER BY kind,code,member", (digest, code)):
                hits.append([name, kind, other, member, src, digest])
        tasks = [r[0] for r in db.execute("SELECT task FROM roster WHERE code=? ORDER BY task", (code,))]
        return dict(code=code, stats=stats, tasks=tasks, hits=hits)
    finally:
        db.close()


CHECKS = {
    "1": "来源。确认时在依据开头写「闭源一手私有数据」，注明包内文件名与位置；无法确认填 unknown。核闭源一手私有依据、真实日期、操作原页与实测附件。对照公开全文、附录或来源证明。仅多几个读数、搜索未命中不能证明私有。完全公开撤回，来源不清待核。",
    "2": "同批。核本批和历史的对象、批号和覆盖范围。共用实测 PDF 或队列表默认合并。分批须逐批定位独立制备、独立上机和完整原图。定量核导出、定标、质控和单位。",
    "3": "流程。至少三个实质步骤，不拆动作凑数。独立阶段须有独立产物与实测表征，单个指标、行或技术重复不另计。",
    "4": "重复。查历史、同批和早期试交，列明匹配题号及两端原件位置。共用方法说明可保留，已覆盖结果不得重交；无匹配仍核改名、另存、裁剪及同队列。",
    "5": "真实性。查模拟、占位、共用参考膜及不可能读数。须有真实同期原件并复算；删数、改为定性不能消除问题。",
    "6": "配图。逐图核样品和原始出处。检查嵌图、模板图与实拍图。移除错图后仍须核对应原图及原始结果。",
    "7": "原件。写包内原件文件名与位置，定位可复核的原始记录和结果、样品映射及必要对照。转写表、重绘曲线或说明书不能替代缺失原件。",
    "8": "一致性。核原图标签、实测数据与复算。单处笔误以可定位原件交叉验证。实质矛盾不能仅删句。",
    "9": "返修。核实际送审版本、历轮机器回执和人工意见，逐项定位实质修订。未取得应有回执不得判首交。首交写明核对依据。",
}


def prompts(report):
    groups = {}
    for name, kind, code, member, src, digest in report["hits"]:
        key = name, digest
        groups.setdefault(key, set()).add(code)
    checks = {"final:"+key: value for key, value in CHECKS.items()}
    checks["final:4"] += " 原清单同名题号 " + str(report["tasks"]) + "，按题号核版本。"
    if report["stats"]["skipped"] or report["stats"]["missing"] or not report["stats"]["roster"]:
        checks["final:4"] += " 索引有未覆盖范围，须给出补查依据，未核清不得通过。"
    for i, ((name, digest), others) in enumerate(sorted(groups.items())):
        ids = sorted(others)
        checks["final:match:"+str(i)] = dict(
            file=name, digest=digest, count=len(ids), examples=ids[:12],
            group=hashlib.sha256(json.dumps(ids).encode()).hexdigest(),
            check="按索引展开全部关联编号，核两端位置。依据开头按实际写「共用辅助材料」「独立批次」「归入主单」之一，附关联编号。独立批次须逐项写明制备、上机、原图位置；合并只允许本题为主单时申请，并注明「本题为主单」。原图重复未排除时不得通过。")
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


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--index", type=Path, default=Path(INDEX))
    sub = cli.add_subparsers(dest="action", required=True)
    cmd = sub.add_parser("index")
    cmd.add_argument("--history", action="append", required=True)
    cmd.add_argument("--batch", action="append", required=True)
    cmd.add_argument("--roster", type=Path)
    sub.add_parser("combine").add_argument("other", type=Path)
    sub.add_parser("inspect").add_argument("zip", type=Path)
    args = cli.parse_args()
    if args.action == "index":
        result = build(args.index, args.history, args.batch, args.roster)
    elif args.action == "combine":
        result = combine(args.index, args.other)
    else:
        result = match(args.zip, args.index)
        result["checks"] = prompts(result)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
