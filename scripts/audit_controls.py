"""Offline, read-only checks for supplier records. No scores or automatic approvals."""

from collections import defaultdict, OrderedDict
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import re
from threading import RLock

REV = "2026-12-27.2"
REF = re.compile(
    r"(?:步骤\s*|第\s*(?=\d+(?:\s*步|\s*[-–—~～至到]\s*第?\d+\s*步)))(\d{1,6})(?!\d)(?:\s*(?:步\s*)?[-–—~～至到]\s*(?:第|步骤)?\s*(\d{1,6})(?!\d))?\s*步?"
)
NUM = r"[-+]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?"
# Preserve grouped display strings for review instead of parsing a numeric prefix.
_GROUPED = r"[-+]?\d{1,3}(?:[,， \u00a0\u2009\u202f]\d{3})+(?:\.\d+)?(?:[eE][+-]?\d+)?"
_CELL_NUM = rf"(?:{_GROUPED}|{NUM})"
CELL = re.compile(
    r"(?<![A-Za-z0-9_:：])(?:(?:'([^']+)'|([A-Za-z0-9_.]+))!)?\$?([a-zA-Z]{1,3})\$?([1-9]\d{0,6})\s*(?:的值|单元格)?\s*(更正为|修正为|改为|实际为|数值为|值为|为|=|是|：|:)\s*("
    + _CELL_NUM
    + r")(?![\d.])"
)
# Ranges need context. Never compare a range's first value to its last cell.
_ADDR = r"\$?[A-Za-z]{1,3}\$?[1-9]\d{0,6}"
_SPAN = r"\s*[-–—~～至到]\s*"
_VALUE = r"\s*(?:的值|单元格)?\s*(?:更正为|修正为|改为|实际为|数值为|值为|为|=|是|：|:)\s*"
# A following cell reference is not the unit of the previous number.
_UNIT = re.compile(rf"\s*(?:[（(]\s*)?(?!{_ADDR}{_VALUE})([A-Za-zµμ°%‰/·]+)")
_CONTEXT = re.compile(
    r"\s*(?:[（(]\s*)?(?:[千万亿年月日倍％±]|[-–~至到/]\d|"
    r"(?:平方|立方)?(?:毫|厘|分|微|纳|公)?米|公斤|(?:毫|微)?[克升秒]|分钟|小时|元|摄氏度|℃)"
)
RANGE = re.compile(
    rf"(?<![A-Za-z0-9_])(?P<address>{_ADDR}(?P<cells>\s*[:：\-–—~～至到]\s*{_ADDR})?)"
    rf"{_VALUE}{_CELL_NUM}(?P<values>{_SPAN}{_CELL_NUM})?(?![\d.])"
)
RGB = re.compile(
    r"RGB\s*(?:各通道)?\s*(?:全图)?最大(?:值)?\s*(?:为|=|是|:|：)?\s*(\d{1,3})(?![\d.])",
    re.I,
)
GAP = re.compile(
    r"(?:未记录|未留存|无从确认|不能确认|无法确认|无法核实|未能核实|缺少|无本批)"
)
PUBLIC = re.compile(
    r"公开(?:研究|数据|历史|论文|仓库|发表)|论文[及与和的]*补充|第三方公开|公共数据库|二次(?:整理|复算)|原研究团队|原项目.{0,100}(?:LAB|团队)|数据仓库|Zenodo|Dryad",
    re.I,
)
SECONDARY = re.compile(
    r"公开数据复核|仅(?:对|依据|基于|据|为|做|作|将|从)?.{0,18}(?:论文|发表|公开数据|公开历史).{0,30}(?:复算|整理|转录|提取)|(?:本次|本项目|整理方|本团队).{0,12}未(?:开展|进行|实施|执行).{0,8}(?:湿实验|实际实验)"
)
PROOF = re.compile(
    r"(?:请|需|须|务必|要求|仍需).{0,12}(?:补附|补交|提供|补充|提交|补齐|附上).{0,45}(?:原始|独立|同期|原件|凭证|记录|原图|导出|读数)"
)
GENERIC = re.compile(
    r"^(?:.{0,50}对应产出|(?:本步|该步)?(?:产出|产物|已完成|同上|见附件|见原件)|.{0,24}步骤\s*\d+\s*产物)$"
)
LOC = re.compile(
    r"[A-Za-z]{1,3}\$?\d+|[第页行列图表段孔道]\s*\d+|\d+\s*[页行列图段孔道]|[!#]|(?:全图|整图|文件头|图像标签|整份|整表|全页|全文|全幅|全表|ROI|像素|正文段落|Sheet|全文检索|整张|行号)",
    re.I,
)


def plan_check(plans, count):
    missing, runs, cursor = [], [], 1
    for idx, text in enumerate(plans, 1):
        m = REF.search(str(text))
        if not m:
            missing.append(idx)
            continue
        a, b = int(m[1]), int(m[2] or m[1])
        if a != cursor or b < a or b > count:
            missing.append(idx)
        runs.append([a, b])
        cursor = b + 1
    ok = bool(plans) and not missing and cursor == count + 1
    return dict(
        plannedCount=len(plans),
        stepCount=count,
        allNamesMatch1to1=ok and len(plans) == count,
        plansWithoutExplicitStepRef=missing,
        coverageOK=ok,
        ranges=runs,
    )


# Only immutable parsed cells/paragraphs are reused. Never cache verdicts or failures.
_CACHE = OrderedDict()
_LOCK = RLock()
_LIMIT = 12 * 1024 * 1024


def cached_rows(raw, ext, parse):
    key = (REV, ext, sha256(raw).digest())
    with _LOCK:
        if key in _CACHE:
            _CACHE.move_to_end(key)
            cached = _CACHE[key][0]
        else:
            cached = None
    if cached is not None:
        yield from cached
        return
    values = []
    cost = 0
    for pos, val in parse(BytesIO(raw), "file" + ext):
        cost += 192 + 4 * (len(pos) + len(val))
        if cost <= _LIMIT // 3:
            values.append((pos, val))
        yield pos, val
    if cost <= _LIMIT // 3:
        with _LOCK:
            _CACHE[key] = (tuple(values), cost)
            while len(_CACHE) > 48 or sum(c for _, c in _CACHE.values()) > _LIMIT:
                _CACHE.popitem(last=False)


def sources(record, notes):
    s = "\n".join(
        [
            str(record.get(k, ""))
            for k in ("provider", "objective", "title", "conclusion")
        ]
        + list(notes.values())
    )
    if SECONDARY.search(s):
        return "核实是否仅公开数据二次整理。须独立定位本批执行团队、实际操作与一手记录，授权或复算本身不计步"
    if PUBLIC.search(s):
        return "核公开资料与本批记录的关系，区分引用、原团队一手交付和二次整理"
    return ""


def prompts(record, notes):
    out = {}
    public = sources(record, notes)
    if public:
        out["source"] = public
    for i, step in enumerate(record.get("steps", []), 1):
        for field in ("procedure", "result", "analysis", "next_reason"):
            value = step.get(field, "")
            if isinstance(value, str) and GAP.search(value):
                out.setdefault("gap:" + str(i), []).append(field)
    for i, p in enumerate(record.get("design", {}).get("planned_steps", []), 1):
        if str(p).rstrip().endswith(("，", ",", "；", "：", "、", ":", ";")):
            out["plan:" + str(i)] = "核对计划条目末尾是否截断"
    return out


def claims(record):
    found = {}
    for key, owner in [("design", record.get("design", {}))] + [
        ("steps[%s]" % i, s) for i, s in enumerate(record.get("steps", []))
    ]:
        for j, a in enumerate(owner.get("attachments", [])):
            path, desc = a.get("path", ""), a.get("description", "") or ""
            if not isinstance(desc, str) or not isinstance(path, str):
                continue
            loc = f"{key}.attachments[{j}].description"
            ext = Path(path).suffix.lower()
            ranges = []
            if ext == ".xlsx":
                for match in RANGE.finditer(desc):
                    if not (match["cells"] or match["values"]):
                        continue
                    ranges.append(match.span())
                    item = found.setdefault((path, "range", match[0]), dict(
                        file=path, sheet="", address=match["address"], claim=None,
                        unit="需核语境", range_text=match[0], state="manual", locations=[]))
                    if loc not in item["locations"]:
                        item["locations"].append(loc)
            for mat in (
                CELL.finditer(desc)
                if ext == ".xlsx"
                else RGB.finditer(desc)
                if ext in (".jpg", ".jpeg", ".png")
                else []
            ):
                if any(mat.start() < end and start < mat.end() for start, end in ranges):
                    continue
                if ext == ".xlsx":
                    sheet = mat[1] or mat[2] or ""
                    address = mat[3].upper() + mat[4]
                    number = mat[6]
                else:
                    sheet, address, number = "", "RGB.max", mat[1]
                if re.search(
                    r"(?:不是|并非|曾误写|原写|旧版|误写|不应写|勿写).{0,6}$",
                    desc[: mat.start()],
                ):
                    continue
                unit = _UNIT.match(desc, mat.end())
                unit = unit[1] if unit else ""
                if not re.fullmatch(NUM, number) or _CONTEXT.match(desc, mat.end()):
                    unit = "需核语境"
                ref = (path, sheet, address, number, unit)
                v = found.setdefault(
                    ref,
                    dict(
                        file=path,
                        sheet=sheet,
                        address=address,
                        claim=number,
                        unit=unit,
                        locations=[],
                    ),
                )
                if loc not in v["locations"]:
                    v["locations"].append(loc)
    return list(found.values())


def inspect_claims(record, archive, prefix, cells=None):
    """Compare explicit numeric claims only. Multiple sheets, conversions and formulas require review."""
    items = claims(record)
    byfile = defaultdict(list)
    for item in items:
        if "range_text" not in item:
            byfile[item["file"]].append(item)
    for path, group in byfile.items():
        try:
            if path.lower().endswith(".xlsx"):
                if cells is None:
                    raw = archive.read(prefix + path)
                    values = cached_rows(raw, ".xlsx", workbook_rows)
                else:
                    values = cells.get(path, ())
                targets = {g["address"] for g in group}
                lookup = defaultdict(list)
                for pos, val in values:
                    name, _, coord = pos.rpartition("!")
                    if coord in targets:
                        lookup[coord].append((name, str(val)))
                for item in group:
                    matches = [
                        (n, v)
                        for n, v in lookup[item["address"]]
                        if not item["sheet"] or n.casefold() == item["sheet"].casefold()
                    ]
                    item["read"] = [[n, v[:96]] for n, v in matches[:4]]
                    if (
                        len(matches) == 1 and re.fullmatch(NUM, matches[0][1].strip())
                    ):
                        item["actual"] = matches[0][1].strip()
            else:
                from PIL import Image

                with Image.open(BytesIO(archive.read(prefix + path))) as img:
                    if img.mode == "RGB" and getattr(img, "n_frames", 1) == 1:
                        top = max(v[1] for v in img.getextrema())
                        for item in group:
                            item["actual"] = str(top)
        except Exception as exc:
            for item in group:
                item["error"] = type(exc).__name__
        for item in group:
            actual = item.get("actual")
            item["state"] = (
                "manual"
                if actual is None or item["unit"]
                else "match"
                if Decimal(actual) == Decimal(item["claim"])
                else "mismatch"
            )
    return items


def workbook_rows(stream, path):
    from openpyxl import load_workbook

    wb = load_workbook(stream, read_only=True, keep_links=False)
    try:
        for sheet in wb.worksheets:
            sheet.reset_dimensions()
            for row in sheet:
                for cell in row:
                    if cell.value is not None:
                        yield f"{sheet.title}!{cell.coordinate}", str(cell.value)
    finally:
        wb.close()


def review_items(analysis):
    checks = {}
    for i, item in enumerate(analysis.get("assertions", []), 1):
        checks[f"claim:{i}"] = item
    for k, v in analysis.get("controlReview", {}).items():
        if k.startswith("gap:"):
            group = checks.setdefault(
                "deduction:fields",
                {
                    "逐步位置": {},
                    "要求": "逐字段实扣或写保留得分的依据，此处只汇总影响，不重复抄录。披露本身不补分",
                },
            )
            group["逐步位置"][k[4:]] = v
        else:
            checks["admission:" + k] = v
    return checks


def evidence_errors(audit, record):
    errors = []
    for key, item in audit.get("step_evidence", {}).items():
        if not isinstance(item, dict) or item.get("status") != "pass":
            continue
        out = str(item.get("output") or "").strip()
        if not out or GENERIC.fullmatch(out):
            errors.append(f"步骤{key}未写实际对象及独立产出或去向")
        if not LOC.search(
            str(item.get("source") or "")
            + " "
            + str(item.get("primary") or "")
            + " "
            + str(item.get("basis") or "")
        ):
            errors.append(f"步骤{key}缺可复查原件位置")
    for name, item in audit.get("decisions", {}).items():
        if not isinstance(item, dict) or item.get("status") != "pass":
            continue
        m = re.fullmatch(
            r"steps\[(\d+)\]\.(procedure|result|analysis|next_reason)", name
        )
        if not m or int(m[1]) >= len(record.get("steps", [])):
            continue
        text = record["steps"][int(m[1])].get(m[2], "")
        if re.fullmatch(
            r"(?:本步|本批|该项|当次|实际|该步)?(?:操作|结果|分析|原因|条件|参数|数据|情况)?[：: ]*(?:均)?(?:未记录|未留存|无法核实|无法确认|不能确认|未能核实)[。 ]*",
            str(text),
        ) and GAP.search(text):
            errors.append(name + "仅有缺项占位，不得判通过，核实影响后实扣或待核")
    for key, item in audit.get("evidence_review", {}).items():
        if not isinstance(item, dict) or item.get("status") != "pass":
            continue
        src = str(item.get("source", ""))
        basis = str(item.get("basis", ""))
        if key.startswith("deduction:") and re.fullmatch(
            r"(?:本步)?(?:缺失|缺项|缺口)?(?:已经|已)?(?:说明|披露|注明)(?:，?(?:可)?通过)?[。 ]*",
            basis,
        ):
            errors.append(key + " 未判断缺项对本步操作和结果的实际影响")
        if key == "admission:source":
            if (
                not LOC.search(src + " " + basis)
                or not re.search(
                    r"一手|实际执行|原团队|原始记录|本批执行|同期|自行开展|原始采集|实测记录|原始数据",
                    basis,
                )
                or re.search(
                    r"仅(?:为|有|做|据)?.{0,6}(?:二次整理|公开复算|论文复算)|无(?:实际|本批)?一手(?:记录|证据)",
                    basis,
                )
            ):
                errors.append("准入未核清：须定位原团队一手执行依据，纯复算不计交")
    return errors


def cross_case(rows):
    # Independent observations only. Shared paths or bytes are never a conflict.
    buckets = defaultdict(list)
    for code, items in rows:
        for x in items:
            key = (x["address"], x["claim"], x["unit"])
            if x["state"] == "mismatch":
                buckets[key].append({"record": code, **x})
    return [v for v in buckets.values() if len({x["record"] for x in v}) > 1]
