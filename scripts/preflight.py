"""Small, advisory checks for existing records. Never supplies facts or changes grades."""
import io
import re
import zlib
from pathlib import PurePosixPath
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

_DOC_LIMIT = 8 * 1024 * 1024
_XML_LIMIT = 2 * 1024 * 1024
_WORD = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_TIME = re.compile(r"(?<!\d)(?:[01]?\d|2[0-3]):[0-5]\d:[0-5]\d(?!\d)")
_BAND = re.compile(r"(?<![\d.])(\d{3,4})\s*(?:nm(?![A-Za-z])|纳米)", re.I)


def _document(stream):
    """Read bounded visible Word text only. No extraction, fields, macros or links."""
    raw = stream.read(_DOC_LIMIT + 1)
    if len(raw) > _DOC_LIMIT:
        raise ValueError("size")
    with ZipFile(io.BytesIO(raw)) as doc:
        entries = [e for e in doc.infolist() if e.filename == "word/document.xml"]
        if len(entries) != 1 or entries[0].file_size > _XML_LIMIT:
            raise ValueError("document")
        has_media = any(n.startswith("word/media/") and not n.endswith("/") for n in doc.namelist())
        with doc.open(entries[0]) as part:
            xml = part.read(_XML_LIMIT + 1)
    if len(xml) > _XML_LIMIT or b'\0' in xml or re.search(br"<!DOCTYPE|<!ENTITY", xml, re.I):
        raise ValueError("xml")
    root = ElementTree.fromstring(xml.decode("utf-8-sig"))
    text = "\n".join("".join(t.text or "" for t in p.iter(_WORD + "t"))
                     for p in root.iter(_WORD + "p"))
    if not text.strip():
        raise ValueError("text")
    return text, has_media


def _body(record):
    return "\n".join([record["title"], record["objective"], record["design"]["summary"],
                       record["conclusion"], *record["conditions"]["equipment"],
                       *(s[k] for s in record["steps"] for k in
                         ("name", "purpose", "procedure", "result", "analysis", "next_action", "next_reason"))])


def screen(record, names, reader=None):
    """names maps source-relative paths to reader handles; record, when present, is validated."""
    files = list(names)
    types = {PurePosixPath(p).suffix.lower() for p in files}
    cues, docs, skipped = [], [], []
    body = _body(record) if record else ""

    def hint(code, note):
        cues.append({"code": code, "question": note})

    if ".pdf" in types and types.intersection({".xlsx", ".csv", ".md", ".txt"}):
        hint("source_roles", "表、转写件和原页是否同源？核对结论所指的行、遮挡及手写改注。")
    if record:
        if re.search(r"同一(?:批|序列|次运行)|共用(?:原册|对照|外标|序列)|同批|同序列", body):
            hint("shared_scope", "同组各项是否有独立产出？核整组范围、共用部分与本例结果。")
        if re.search(r"划去|涂改|字迹|手写|遮[盖挡]|识读|印刷.{0,8}差异", body):
            hint("original_marks", "检查原页改写、旁注和遮挡是否改变关键事实。")
        if re.search(r"汇总|统计|拟合|判读|读图|转写|归档|结果比较", record["steps"][-1]["name"]):
            hint("outcome_only", "末项是否只有结果整理？按原件定位实际活动和各自产出，不单独计算复述。")
    if reader:
        for name in files:
            if PurePosixPath(name).suffix.lower() != ".docx":
                continue
            if len(docs) + len(skipped) >= 8:
                skipped.append(name)
                continue
            try:
                with reader(names[name]) as stream:
                    content, media = _document(stream)
                    docs.append(content)
                    if media and sum(k in content for k in ("目的", "步骤", "结果", "记录图")) >= 2:
                        hint("embedded_record", "文档包含分节及嵌入资源，请先核对图、表和同批来源，再判断是否缺件。")
            except (OSError, ValueError, KeyError, RuntimeError, BadZipFile, ElementTree.ParseError,
                    NotImplementedError, LookupError, EOFError, zlib.error):
                skipped.append(name)
    joined = "\n".join(docs)
    if docs:
        if len(set(_TIME.findall(joined))) >= 2 and (not record or any(
                c["code"] == "outcome_only" for c in cues)):
            hint("multiple_times", "不同时间对应的是多次独立采集、同一序列，还是同一事件的重复描述？")
        bands = set(_BAND.findall(joined))
        if "吸光度" in joined and len(bands) == 1 and (not record or bands.isdisjoint(_BAND.findall(body))):
            hint("signal_scope", "原件有吸光度波长。核正文是否交代所比较的信号，勿从图注推断其他条件。")
        if "方案" in joined and re.search(r"未设|偏离|未按", joined) and not re.search(r"未设|偏离|未按", body):
            hint("plan_deviation", "原件同时出现计划与偏差，核是否应保留对结果解释的限制。")
    if skipped:
        hint("read_manually", "部分文档无法轻量读取，请直接查看原件。")
    return {"advisory_only": True, "word_text_read": len(docs),
            "word_not_read": skipped, "signals": cues}
