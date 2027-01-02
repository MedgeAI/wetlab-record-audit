"""Local evidence leads. No external lookup, automatic adjudication or raw identifiers in the index."""

from collections import defaultdict
import csv
import json
import re
import tempfile
import shutil
from contextlib import contextmanager
from pathlib import Path
from pathlib import PurePosixPath
from zipfile import BadZipFile
import xml.etree.ElementTree as ET

if __package__:
    from . import final_documents as docs, final_tables as tab, final_evidence as extra
else:
    import final_documents as docs, final_tables as tab, final_evidence as extra


READABLE = {".csv", ".tsv", ".md", ".txt", ".docx", ".xlsx", ".xlsm", ".pdf"}
IMAGES = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".gif"}
NATIVE = {
    ".fcs",
    ".pcrd",
    ".ab1",
    ".scn",
    ".raw",
    ".wiff",
    ".cdf",
    ".lif",
    ".czi",
    ".nd2",
    ".tif",
    ".tiff",
    ".mzml",
    ".mzxml",
    ".fid",
    ".jdx",
}
SCRIPTS = {".exe", ".cs", ".ps1", ".py", ".sh", ".bat", ".cmd", ".vbs", ".msi", ".com", ".dll", ".jar"}
AUX = re.compile(
    r"说明书|示意图|模板图|参考图|参考膜|示范图|示例图|重绘|转绘|软件绘图|截图|_map\b|marker[_-]?template|manual|redraw|illustration|datasheet|screenshot",
    re.I,
)
PUBLIC = re.compile(
    r"(?:源自|取自|摘[自录]|来源[为：:]|依据|根据|来自|转载|照录|由|基于).{0,14}(?:已发表|公开(?:数据|资料|论文|文献)|期刊论文|学位论文|论文(?:附件|附表|补充|数据|/SI))|(?:本科|教学|大学|学生|课程).{0,8}实验报告|毕业论文|学位论文|预印本|bioRxiv|CC[- ]BY|(?<!参考)(?:论文|文献)(?:中|内|材料|表格|数据|的|结果){0,3}(?:转录|摘录|复算|整理)|(?:10\.1101/|preprint\b)|(?:doi\s*[:：]?\s*|doi\.org/)10\.\d{4,9}/",
    re.I,
)
SIMULATED = re.compile(
    r"模拟(?:的)?(?:实验数据|数据|曲线|标准曲线|数值|读数|OD值?|浓度)|(?:标准曲线|标曲|读数|原始数据|OD值|测量值).{0,10}(?:均为|系|为|按|使用|经)(?:计算机)?模拟|虚构(?:的)?(?:数据|读数)|占位(?:数值|数据|读数)|(?:纯)?(?:计算机|分子动力学|计算机软件)模拟|(?:参考膜|内参膜).{0,8}(?:多题|共用|复用)|(?:共用|复用).{0,8}(?:参考膜|内参膜)",
    re.I,
)
MISSING = re.compile(
    r"(?:原始(?:记录|图谱|图像|导出|文件|数据)|原生(?:文件|数据|导出)|原图|复测(?:结果|峰表)).{0,6}(?:未提供|未附|无留存|未留存|丢失|遗失|未保存)|(?:缺少|无|未附|未留存|未提供|未见|没有)(?:对应|独立|本次|本批|同期|的|仪器){0,3}(?:原图|(?:原始|原生)(?:仪器|上机|测试|测量|数据)?(?:文件|记录|导出|实测|图像|谱图|图谱|数据|峰表)|仪器导出)|(?:跨日|跨天|不同日期).{0,22}(?:未留存|未提供|缺少|无法核实|未能确认)|(?:手工|手抄|人工)(?:转录|誊抄|抄录)|仅有转录"
)
NEGATED = re.compile(
    r"(?:无|并非|并无|非|不是|不含|不属于|未曾|未|不|没有|未见)(?:使用|采用|发现|包含|涉及|检出|依赖|有|任何|以|按|直接|作为){0,3}$"
)
GUIDE = {
    "public_text": (1, "有文献、课程或公开来源线索。区分引用方法与转录结果，对照原文、附录和同期记录。"),
    "simulation": (5, "核查模拟数值或共用参考图的范围及真实同期凭证。删除表述或改成定性不能解决。"),
    "origin_gap": (7, "材料提及转录或原件缺失。逐项核查对应原件和实际记录范围。"),
    "auxiliary": (6, "附件疑为示意、模板或重绘图。核图像用途及本批独立实测图。"),
    "software": (7, "发现程序或可执行文件。移出送审副本后核对原始凭证，保留原归档。"),
    "unread": (7, "附件未能完整解析。先内部核读原件，不能据此认定供方缺件。"),
    "only_text": (7, "仅见文字或整理文件，未识别到原始图、扫描原册或原生导出。核查原始凭证。"),
    "only_tables": (7, "仅见文档或表格，核实是否为原生导出及对应的实验日期、设备和样本。"),
    "one_image": (
        3,
        "仅发现一张独立图片，未识别到独立的原生数据。核对图片对应的步骤、实际产物与完整实验范围。",
    ),
    "teaching": (1, "教材式章节同时出现实验编号、目的和原理。核查教学来源或真实研究记录。"),
    "separate_source": (
        1,
        "只有整理文档及附图。核实附图是否为本批未裁剪原件，核对公开全文、附录和记录日期。",
    ),
}


def hint(cat, kind, name, loc, detail, **values):
    return dict(category=cat, kind=kind, file=name, location=loc, detail=detail, **values)


def mention(pat, text):
    return any(not NEGATED.search(text[max(0, m.start() - 18) : m.start()]) for m in pat.finditer(text))


def create_index(db, public=None):
    db.executescript("""
        CREATE TABLE specimens(kind,code,path,member,location,digest);
        CREATE INDEX specimen_digest ON specimens(digest);
        CREATE TABLE published(source,place,unit,digest,PRIMARY KEY(source,place,unit,digest));
        CREATE INDEX public_digest ON published(digest);
    """)
    extra.create_visual(db)
    if public:
        with public.open(encoding="utf-8-sig", newline="") as src:
            rows = csv.DictReader(src)
            if rows.fieldnames != ["来源", "位置", "公开值"]:
                raise ValueError("公开对照须为来源、位置、公开值三列，不得混入题号、结论或交付值")
            for row in rows:
                if None in row or not all(v and v.strip() for v in row.values()):
                    raise ValueError("公开对照缺来源、位置或数值")
                source, place = row["来源"].strip(), row["位置"].strip()
                if len(source) > 1024 or len(place) > 256 or len(row["公开值"]) > 2048:
                    raise ValueError("公开对照行超长")
                for unit, digest in tab.public_tokens(row["公开值"]):
                    db.execute(
                        "INSERT OR IGNORE INTO published VALUES (?,?,?,?)", (source, place, unit, digest)
                    )
        if not db.execute("SELECT 1 FROM published LIMIT 1").fetchone():
            raise ValueError("公开对照无可用的小数或均值与离散值组合")


def add_profiles(db, kind, code, path, view):
    extra.add_visual(db, view["visual"])
    db.executemany(
        "INSERT INTO specimens VALUES (?,?,?,?,?,?)",
        ((kind, code, path, name, loc, h) for name, loc, hashes in view["profiles"] for h in hashes),
    )


def cross_checks(db, code, view):
    found = []
    for name, location, hashes in view["profiles"]:
        # Contains matches as well as equal lists. Never compare raw row counters.
        groups = defaultdict(int)
        for i in range(0, len(hashes), 400):
            chunk = hashes[i : i + 400]
            sql = (
                "SELECT kind,code,path,member,location,count(DISTINCT digest) FROM specimens WHERE digest IN ("
                + ",".join("?" for _ in chunk)
                + ") AND code<>? GROUP BY kind,code,path,member,location"
            )
            for *peer, n in db.execute(sql, (*chunk, code)):
                groups[tuple(peer)] += n
        peers = {}
        for peer, n in sorted(groups.items()):
            if n < 3:
                continue
            kind, other, path, member, loc = peer
            size = db.execute(
                "SELECT count(*) FROM specimens WHERE kind=? AND code=? AND path=? AND member=? AND location=?",
                peer,
            ).fetchone()[0]
            if n * 5 < min(len(hashes), size) * 4:
                continue
            info = dict(code=other, scope=kind, path=path, file=member, location=loc, common=n, size=size)
            if other not in peers or peers[other]["common"] < n:
                peers[other] = info
        if peers:
            found.append(
                hint(
                    2,
                    "sample_overlap",
                    name,
                    location,
                    "有相同样本编号。核对是否同次检测、不同批次或多次测量；样本相同不能单独认定重复。",
                    size=len(hashes),
                    peers=list(peers.values()),
                )
            )
    for (name, location, unit), tokens in view["published"].items():
        counts = defaultdict(int)
        if len(tokens) < 3:
            continue
        for token in sorted(tokens):
            for src, place in db.execute(
                "SELECT source,place FROM published WHERE digest=? AND unit=?", (token, unit)
            ):
                counts[src, place] += 1
        for (src, place), n in sorted(counts.items()):
            if n >= (3 if unit == "组" else 6):
                found.append(
                    hint(
                        1,
                        "public_values",
                        name,
                        location,
                        "与公开表有%d%s读数吻合（按不同值计）。核对行列、单位、研究对象和未公开原始记录。"
                        % (n, unit),
                        source=src,
                        place=place,
                        common=n,
                    )
                )
    return found + extra.comparable(db, code, view)


@contextmanager
def read_member(z, item, ext):
    if ext == ".pdf" and item.file_size > 32 * 1024**2:
        # Bound peak memory for image-heavy PDFs. No member paths are extracted.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "input.pdf"
            with z.open(item) as src, path.open("xb") as dst:
                shutil.copyfileobj(src, dst, length=1024**2)
            yield str(path)
    else:
        yield z.read(item)


def analyze(z, infos, meta, entries, *, index_only=False):
    """Inspect final materials without executing macros, submitting data or claiming authenticity."""
    view = dict(profiles=[], published=defaultdict(set), signals=[], files=[])
    view.update(plates=[], reader=False, longitudinal=False, reports=[],
                visual=extra.visual_profiles(z, entries), visual_names={})
    for name, digest in entries:
        if extra.picture(name):
            view["visual_names"].setdefault(digest, name)
    flags = view["signals"]
    additional = []
    extra_seen = set()
    seen = set()
    budget = 64 * 1024**2
    total = 0
    pdf_budget = 512 * 1024**2

    def note(kind, name, location, extra=""):
        if (kind, name) in seen:
            return
        seen.add((kind, name))
        cat, guide = GUIDE[kind]
        flags.append(hint(cat, kind, name, location, guide + extra))

    def prose(s, name, label):
        if (
            ("teaching", name) not in seen
            and re.search(r"实验\s*[一二三四五六七八九十0-9]+", s)
            and "实验目的" in s
            and "实验原理" in s
        ):
            note("teaching", name, label)
        if ("arithmetic", name) not in seen:
            for detail in tab.text_statistics(s):
                flags.append(hint(8, "arithmetic", name, label, detail, locations=[label]))
                seen.add(("arithmetic", name))
                break
        for kind, pattern in (("public_text", PUBLIC), ("simulation", SIMULATED), ("origin_gap", MISSING)):
            if (kind, name) not in seen and mention(pattern, s):
                note(kind, name, label)

    if not index_only:
        for k in ("title","objective","conditions","design","steps","conclusion","x_image_note","x_evidence_notes"):
            for field, text in extra.strings(meta.get(k), k):
                extra.prose_checks("meta.json",field, text, extra_seen, additional)
                if extra.TOOL.search(text):
                    view["reader"] = True
                if re.search(r"跨日|跨天|不同日期|多日|逐日",text):
                    view["longitudinal"] = True
        for k in ("title", "objective", "conclusion", "design", "steps"):
            prose(json.dumps(meta.get(k), ensure_ascii=False)[: docs.MAX_TEXT], "meta.json", k)
        steps = meta.get("steps")
        if isinstance(steps, list) and len(steps) >= 3 and all(isinstance(s, dict) for s in steps):
            activity = [re.sub(r"\s+", "", str(s.get("procedure", ""))) for s in steps]
            if len(set(activity)) == 1 and activity[0]:
                flags.append(
                    hint(
                        3,
                        "repeated_step",
                        "meta.json",
                        "steps[].procedure",
                        "各步操作文字完全相同。核查是否确有不同的实质操作、观测或决策，按完整过程计步。",
                    )
                )
    embedded = {n.split("!/", 1)[0] for n, _ in entries if "!/" in n}
    for item in infos:
        name = item.filename
        base = PurePosixPath(name)
        ext = base.suffix.lower()
        if base.name == "meta.json":
            continue
        is_aux = bool(AUX.search(base.name))
        role = "other"
        if ext in SCRIPTS or base.name.lower() in ("__probe.txt", "_probe.txt"):
            role = "software"
            note("software", name, "附件清单")
        elif ext in IMAGES:
            role = "image"
            with z.open(item) as f:
                prefix = f.read(8192)
            if b"matplotlib" in prefix.lower():
                is_aux = True
            if not prefix.startswith(
                (b"\x89PNG\r\n\x1a\n", b"\xff\xd8", b"II*\0", b"MM\0*", b"GIF8", b"BM", b"II+\0", b"MM\0+")
            ):
                note("unread", name, "图像文件头")
        elif ext in NATIVE:
            role = "native"
        elif ext == ".pdf":
            role = "pdf"
        elif name in embedded:
            role = "embedded"
        elif ext in (".xlsx", ".xlsm", ".csv", ".tsv", ".xls", ".ods"):
            role = "table"
        elif ext in (".docx", ".doc", ".pptx", ".txt", ".md", ".rtf", ".json"):
            role = "document"
        if is_aux and role in ("image", "pdf", "embedded"):
            note("auxiliary", name, "文件名或绘图软件标记")
            role = "auxiliary"
        if item.file_size == 0 and role != "software":
            note("unread", name, "空文件")
        view["files"].append(dict(file=name, role=role))
        if ext not in READABLE:
            if ext in (".xls", ".doc", ".ods", ".rtf"):
                note("unread", name, "旧版或未支持格式")
            continue
        if index_only and ext not in (".docx", ".xlsx", ".xlsm", ".csv", ".tsv"):
            continue
        if item.file_size > (pdf_budget if ext == ".pdf" else min(budget, 32 * 1024**2)):
            note("unread", name, "超过自动读取范围")
            continue
        if ext == ".pdf":
            pdf_budget -= item.file_size
        else:
            budget -= item.file_size
        previous = None
        try:
            with read_member(z, item, ext) as raw:
                for label, rows in docs.read_tables(ext, raw):
                    if rows is None:
                        note("unread", name, label)
                        continue
                    total += sum(len(row) for row in rows)
                    if (
                        total > docs.MAX_CELLS
                        or len(rows) > docs.MAX_ROWS
                        or any(len(row) > docs.MAX_COLS for row in rows)
                    ):
                        raise ValueError("表格超限")
                    structured = ext not in (".txt", ".md", ".pdf") and not (
                        ext == ".docx" and label in ("正文", "链接或脚注")
                    )
                    if structured:
                        for loc, hashes in tab.profile(rows, label):
                            view["profiles"].append((name, loc, hashes))
                    if index_only:
                        continue
                    extra.report_layout(name, label, rows, view)
                    if structured and ext in (".xlsx",".xlsm",".csv",".tsv"):
                        extra.plate(name, label, rows, view)
                    if ext == ".docx" and label == "正文":
                        text = "".join(row[0] for row in rows[:48])[:16384]
                        if (
                            re.search(r"实验\s*[一二三四五六七八九十0-9]+", text)
                            and "实验目的" in text
                            and "实验原理" in text
                        ):
                            note("teaching", name, label)
                    for i, row in enumerate(rows, 1):
                        excerpt = " ".join(row)[:16384]
                        prose(excerpt, name, label + (" 第%d行" % i if ext != ".pdf" else ""))
                        if not structured or re.search(r"[一-鿿]",excerpt):
                            extra.prose_checks(name,label+" 第%d行"%i,excerpt,extra_seen,additional)
                        if not structured and ("±" in excerpt or "+/-" in excerpt):
                            for unit, token in tab.public_tokens(excerpt):
                                if unit == "组":
                                    view["published"][name, label, unit].add(token)
                        if structured:
                            for val in row:
                                for unit, token in tab.public_tokens(val):
                                    view["published"][name, label, unit].add(token)
                    if structured:
                        arithmetic = list(tab.row_means(rows, label))
                        if previous:
                            arithmetic.extend(tab.orthogonal(*previous, label, rows))
                        if arithmetic:
                            loc, detail = arithmetic[0]
                            flags.append(
                                hint(8, "arithmetic", name, loc, detail, locations=[s for s, _ in arithmetic])
                            )
                        duplicates = list(tab.repeated_values(rows, label))
                        if duplicates:
                            loc, detail = duplicates[0]
                            flags.append(
                                hint(
                                    5, "repeat_value", name, loc, detail, locations=[s for s, _ in duplicates]
                                )
                            )
                        previous = label, rows
        except (
            ValueError,
            KeyError,
            TypeError,
            ET.ParseError,
            csv.Error,
            BadZipFile,
            RuntimeError,
            IndexError,
            OverflowError,
            OSError,
            EOFError,
        ) as e:
            note("unread", name, "内容解析未完成（" + type(e).__name__ + "）")
    roles = {f["role"] for f in view["files"]}
    if not index_only and view["files"] and not any(s["kind"] == "unread" for s in flags):
        example = max(
            view["files"], key=lambda f: (f["role"] in ("table", "embedded"), z.getinfo(f["file"]).file_size)
        )
        if roles <= {"document", "table", "auxiliary", "software"}:
            note("only_tables" if "table" in roles else "only_text", example["file"], "附件清单")
        elif "embedded" in roles and not roles & {"native", "image", "pdf", "other", "table"}:
            note("separate_source", example["file"], "文档内嵌图片")
        elif "image" in roles and not roles & {"native", "pdf", "other", "table"}:
            media = {h for n, h in entries if PurePosixPath(n).suffix.lower() in IMAGES}
            if len(media) == 1:
                image = next(f["file"] for f in view["files"] if f["role"] == "image")
                note("one_image", image, "图片及嵌图去重")
    if not index_only:
        flags.extend(additional)
        extra.finish(view, meta)
    return view
