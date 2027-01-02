"""Read-only provenance, figure and consistency checks. Signals are questions, not decisions."""

import hashlib
import io
import re
import statistics
import unicodedata
import warnings
from collections import defaultdict
from pathlib import PurePosixPath
from zipfile import ZipFile, BadZipFile
import zlib

VISUAL = {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp", ".gif"}
MAX_IMAGE = 32 * 1024**2


def picture(name):
    return PurePosixPath(name).suffix.lower() in VISUAL


def signature(data):
    """Two independent binary thumbnails. Ignore tiny, low-information and multipage images."""
    if not data:
        return None
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            source = Image.open(io.BytesIO(data), formats=("PNG", "JPEG", "TIFF", "BMP", "GIF"))
        with source as im:
            if min(im.size) < 64 or im.width * im.height > 24000000 or getattr(im, "n_frames", 1) != 1:
                return None
            gray = ImageOps.exif_transpose(im).convert("L")
            a = gray.resize((17, 16), 1).tobytes()
            b = gray.resize((16, 16), 1).tobytes()
            if statistics.pstdev(b) < 8:
                return None
            avg = sum(b) / len(b)
            dh = sum(1 << i for i in range(256) if a[i + i // 16] > a[i + i // 16 + 1])
            ah = sum(1 << i for i, val in enumerate(b) if val > avg)
            if not all(16 <= bin(n).count("1") <= 240 for n in (dh, ah)):
                return None
            return (round(gray.width / gray.height, 6), "%064x" % dh, "%064x" % ah)
    except (
        ValueError,
        OSError,
        SyntaxError,
        OverflowError,
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
        EOFError,
        IndexError,
        KeyError,
    ):
        return None


def visual_profiles(z, entries):
    done = {}
    budget = 128 * 1024**2
    # Open each Office container once, also bounding total uncompressed image bytes.
    grouped = defaultdict(list)
    for name, digest in entries:
        if picture(name):
            parent, _, child = name.partition("!/")
            grouped[parent].append((child, digest))

    def read(container, member, digest):
        nonlocal budget
        if digest in done or len(done) >= 128:
            return
        info = container.getinfo(member)
        if info.file_size > min(MAX_IMAGE, budget):
            return
        budget -= info.file_size
        raw = container.read(info)
        if hashlib.sha256(raw).hexdigest() == digest:
            done[digest] = signature(raw)

    for parent, items in grouped.items():
        if budget <= 0 or len(done) >= 128:
            break
        try:
            if not items[0][0]:
                read(z, parent, items[0][1])
            elif z.getinfo(parent).file_size <= 128 * 1024**2:
                with ZipFile(io.BytesIO(z.read(parent))) as doc:
                    for child, digest in items:
                        read(doc, child, digest)
        except (BadZipFile, KeyError, ValueError, RuntimeError, OSError, EOFError, zlib.error):
            continue
    return {k: v for k, v in done.items() if v}


def missing_count(db):
    return len(
        {
            digest
            for name, digest in db.execute(
                "SELECT DISTINCT member,f.digest FROM main.files f LEFT JOIN main.visual v ON f.digest=v.digest "
                "WHERE v.digest IS NULL"
            )
            if picture(name)
        }
    )


def create_visual(db):
    db.execute("CREATE TABLE visual(digest TEXT PRIMARY KEY, ratio REAL, dh TEXT, ah TEXT)")
    db.execute("CREATE INDEX visual_ratio ON visual(ratio)")


def add_visual(db, profiles):
    db.executemany(
        "INSERT OR IGNORE INTO visual VALUES(?,?,?,?)", ((key, *value) for key, value in profiles.items())
    )


def lead(cat, kind, name, label, detail, **fields):
    return dict(category=cat, kind=kind, file=name, location=label, detail=detail, **fields)


def comparable(db, code, view):
    """Keep nearest different case per picture. Never merge, including for identical pixels."""
    images = view["visual"]
    if not images:
        return []
    output = []
    for digest, (ratio, dh, ah) in images.items():
        name = view["visual_names"][digest]
        if any(f["role"] == "auxiliary" and f["file"] == name.split("!/")[0] for f in view["files"]):
            continue
        peers = {}
        for other, h, a in db.execute(
            "SELECT digest,dh,ah FROM visual WHERE ratio BETWEEN ? AND ? AND digest<>? ORDER BY digest",
            (ratio * 0.98, ratio * 1.02, digest),
        ):
            d = bin(int(dh, 16) ^ int(h, 16)).count("1")
            if d > 6:
                continue
            e = bin(int(ah, 16) ^ int(a, 16)).count("1")
            if e > 6:
                continue
            for c, src, entry, scope in db.execute(
                "SELECT code,path,member,kind FROM files WHERE digest=? AND code<>? ORDER BY code,path,member",
                (other, code),
            ):
                if c.removesuffix("_候选") == code.removesuffix("_候选"):
                    continue
                info = dict(code=c, file=entry, path=src, scope=scope, digest=other, distance=[d, e])
                if c not in peers or sum(peers[c]["distance"]) > d + e:
                    peers[c] = info
        if peers:
            output.append(
                lead(
                    3,
                    "near_image",
                    name,
                    "图片指纹",
                    "尺寸比例及两种图像指纹接近。核双方原图、提交范围和图片用途，排除通用图表及相同版式。",
                    peers=[peers[c] for c in sorted(peers)],
                    digest=digest,
                )
            )
    return output


GAP = r"(?:未(?:附|给|列出|标明|标注|标|提供|保存|留存|记录|载明|保留)|缺少|缺失|丢失|遗失|没有|无独立|仅有文字)"
OBJECT = r"(?:原始(?:仪器|测量|检测)?(?:文件|导出|数据|读数|图像)|原生导出|原图|原胶|胶图|峰图|色谱图|谱图|仪器导出|泳道(?:号|对应)?|上样(?:布局|表|图)|图谱|原始曝光|定量表|原始曲线)"
ABSENT = re.compile(
    OBJECT + r"(?!条件|参数)[^，。；、,()\n]{0,6}" + GAP + "|" + GAP + r"[^，。；、,()\n]{0,9}" + OBJECT
)
MISMATCH = re.compile(
    r"(?:图题|图注|图中|图片|照片|图示|标签|与图|与原图|图上|图内|图例|图文|图签)[^。；\n]{0,42}?(?:不符|不一致|矛盾|错位|错标|标反|相反|冲突)"
)
NEG = re.compile(r"(?:未见|没有|不存在|并无|排除|并非|无此|未发现|否认|无)$")
SPLIT = re.compile(
    r"同一(?:次|批|张|份|个|块|轮|样品)|前后两段|中断|重新计数|同胶|前后比较|分段|分时段|不同阶段"
)
NO_RESULT = re.compile(
    r"(?:未留|无独立|未保存|未提供|未记录|缺少).{0,15}(?:验收结果|阶段结果|实测结果|独立产物|独立记录)"
)
TEMP = r"(-?\d{1,3}(?:\.\d{1,4})?)\s*°\s*[Cc]"
OBSERVED = re.compile(r"(?:实测|实际|记录|显示)(?:温度|读数|值|为|[:：]|\s){0,6}" + TEMP)
EXPECTED = re.compile(r"(?:方案|计划|要求|目标|标称)(?:温度|要求|设定|为|的|[:：]|\s){0,6}" + TEMP)
PUBLIC_HEADING = re.compile(
    r"^(?:[一二三四五六七八九十0-9]+[.、]|第.{1,3}[节章])?\s*(实验目的|实验原理|实验步骤|实验方法|结果与分析|结果分析|结果与讨论|实验结果|结论|参考文献)"
)
TOOL = re.compile(r"吸光度|吸收光|酶标仪|读板|\bOD\s*\d*", re.I)


def strings(item, field, depth=0):
    if depth > 10:
        return
    if isinstance(item, str):
        yield field, item[:16384]
    elif isinstance(item, dict):
        for key, value in item.items():
            if key not in ("path", "url", "record_id", "provider", "operator"):
                yield from strings(value, field + "." + key[:100], depth + 1)
    elif isinstance(item, list):
        for i, value in enumerate(item):
            yield from strings(value, f"{field}[{i}]", depth + 1)


def prose_checks(name, loc, text, seen, flags):
    for clause in re.split(r"[。；;\n]", unicodedata.normalize("NFKC", text)):
        if ("caption_conflict", name) not in seen:
            match = MISMATCH.search(clause)
            if (
                match
                and not NEG.search(clause[: match.start()].rstrip())
                and not re.search(
                    r"(?:没有|未见|并无|无|未发现|不存在)(?:明显)?(?:矛盾|冲突|不符|不一致)", match[0]
                )
            ):
                seen.add(("caption_conflict", name))
                flags.append(
                    lead(
                        6,
                        "caption_conflict",
                        name,
                        loc,
                        "文字明确提到图文或标签不符，须对照原图核实。此处只定位文字。",
                        cue=match[0][:52],
                    )
                )
        if ("named_gap", name) not in seen:
            match = ABSENT.search(clause)
            if (
                match
                and not NEG.search(clause[: match.start()].rstrip())
                and not re.search(
                    r"(?:未见|无|未|未发现|并非|没有|不存在).{0,8}缺失|(?:并非|没有|不存在|未见).{0,6}未附",
                    clause,
                )
            ):
                seen.add(("named_gap", name))
                flags.append(
                    lead(
                        7,
                        "named_gap",
                        name,
                        loc,
                        "记录明示附件或对应标注缺口。核原件清单及相关图位，不能按文件数直接判缺件。",
                        cue=match[0][:36],
                    )
                )
        if ("temperature", name) not in seen and "°" in clause:
            a, b = OBSERVED.search(clause), EXPECTED.search(clause)
            if (
                a
                and b
                and not NEG.search(clause[: a.start()].rstrip())
                and float(a[1]) != float(b[1])
                and not re.search(r"范围|[~～至]|允许偏差|±", clause)
            ):
                seen.add(("temperature", name))
                flags.append(
                    lead(
                        8,
                        "temperature",
                        name,
                        loc,
                        f"实测或记录温度 {a[1]} ℃，方案或标称温度 {b[1]} ℃。核对是否同一环节及已披露偏差，不能直接认定矛盾。",
                    )
                )


def report_layout(name, label, rows, view):
    if not name.lower().endswith(".docx") or label != "正文":
        return
    found = {}
    for n, row in enumerate(rows[:500], 1):
        if not row:
            continue
        m = PUBLIC_HEADING.match(unicodedata.normalize("NFKC", row[0].strip())[:40])
        if m:
            found.setdefault(m[1], n)
    if {"实验目的", "实验原理"} <= found.keys() and len(found) >= 4:
        view["reports"].append((name, found))


def plate(name, label, rows, view):
    """Read explicitly numbered plate matrices only. Ignore blanks, metadata and percent columns."""
    if not view["reader"] or len(rows) < 5:
        return
    for i, header in enumerate(rows[:128]):
        for start in range(min(5, len(header))):
            if header[start : start + 6] != list("123456") or start == 0:
                continue
            width = 6
            while width < 24 and header[start + width : start + width + 1] == [str(width + 1)]:
                width += 1
            if width not in (6, 12, 24) or header[start + width : start + width + 1] == [str(width + 1)]:
                continue
            values = {}
            for j, row in enumerate(rows[i + 1 : i + 1 + min(16, width * 2 // 3)]):
                if len(row) <= start or row[start - 1].strip().upper() != chr(65 + j):
                    break
                for k, x in enumerate(row[start : start + width]):
                    if re.fullmatch(r"[+-]?\d{1,9}(?:\.\d{1,22})?(?:[Ee][+-]?\d{1,2})?", x.strip()):
                        values[chr(65 + j) + str(k + 1)] = float(x)
                    elif re.fullmatch(r"OVER(?:FLOW)?|OVR|超量程|超出量程|饱和", x.strip(), re.I):
                        if not any(s["kind"] == "overflow" and s["file"] == name for s in view["signals"]):
                            view["signals"].append(
                                lead(
                                    7,
                                    "overflow",
                                    name,
                                    label + f" 第{i + 2 + j}行 {chr(65 + j)}{k + 1}",
                                    "原表有超量程或饱和标志，按原记录核含义，不能当作有效数值。",
                                )
                            )
            if len(values) >= 24 and len(view["plates"]) < 32:
                view["plates"].append((name, label + " 第%d行起" % (i + 2), width, values))
            break


def check_plates(view):
    if not view["longitudinal"]:
        return
    for a, (name, label, w, values) in enumerate(view["plates"]):
        for other, where, width, prev in view["plates"][:a]:
            if width != w or name == other:
                continue
            pairs = [(k, values[k], prev[k]) for k in sorted(values.keys() & prev.keys())]
            if len(pairs) < 24:
                continue
            diff = [abs(x - y) for k, x, y in pairs]
            # Relative screen, not an instrument range or a biological threshold.
            mid = statistics.median(diff)
            mad = statistics.median(abs(v - mid) for v in diff)
            base = statistics.median(abs(v) for _, x, y in pairs for v in (x, y))
            out = [
                (k, x, y)
                for k, x, y in pairs
                if abs(x - y) > max(mid + 8 * mad, base, 1e-9)
                and min(abs(x), abs(y)) > 0
                and max(abs(x), abs(y)) >= 1.5 * min(abs(x), abs(y))
            ]
            if out:
                view["signals"].append(
                    lead(
                        7,
                        "plate_drift",
                        name,
                        label,
                        "记录提到跨日，同尺寸表格部分位置差异突出，核对日期、样本对应及量程。未确认同一实物或仪器上限，不判饱和。",
                        other_file=other,
                        other_location=where,
                        common=len(pairs),
                        count=len(out),
                        examples=sorted(out, key=lambda r: -abs(r[1] - r[2]))[:3],
                    )
                )


def finish(view, meta):
    flags = view["signals"]
    roles = {f["role"] for f in view["files"]}
    if (
        roles <= {"document", "embedded"}
        and not any(s["kind"] == "unread" for s in flags)
        and any(s["kind"] in ("only_text", "origin_gap", "separate_source") for s in flags)
    ):
        for name, found in view["reports"]:
            flags.append(
                lead(
                    1,
                    "report_layout",
                    name,
                    "正文 " + "、".join(k + "第%d行" % v for k, v in found.items()),
                    "成套实验报告章节，仅见文档。核论文、教材及原始记录是否独立，版式不能证明公开。",
                )
            )
    steps = meta.get("steps")
    if isinstance(steps, list) and len(steps) >= 3 and all(isinstance(s, dict) for s in steps):
        links = defaultdict(list)
        missing = []
        for i, s in enumerate(steps):
            attachments = s.get("attachments")
            if isinstance(attachments, list):
                for a in attachments:
                    if isinstance(a, dict) and isinstance(a.get("path"), str):
                        links[a["path"]].append(i)
            if any(NO_RESULT.search(str(s.get(k, ""))) for k in ("result", "analysis", "next_reason")):
                missing.append(i)
        for file, ids in links.items():
            ids = sorted(set(ids))
            if not file or len(ids) < 3 or not file.lower().endswith(".docx"):
                continue
            actual = [f["file"] for f in view["files"] if f["file"].endswith("/" + file) or f["file"] == file]
            if len(actual) != 1:
                continue
            split = next(
                (
                    (loc, m.group())
                    for i in ids
                    for loc, txt in strings(steps[i], f"steps[{i}]")
                    if (m := SPLIT.search(txt))
                ),
                None,
            )
            if len(set(ids) & set(missing)) >= 2 or (
                len(links) == 1 and split and roles <= {"document", "embedded"}
            ):
                flags.append(
                    lead(
                        3,
                        "stage_scope",
                        actual[0],
                        "、".join(f"steps[{i}]" for i in ids),
                        "多步共引同份记录，且有分段描述或阶段验收缺口。核独立产出与原始记录范围，不因共用文档合并。",
                        split=split,
                        unverified_steps=sorted(set(missing) & set(ids)),
                    )
                )
    check_plates(view)
