"""Bounded, read-only views of existing CSV, OOXML, PDF and text attachments."""

import csv
import io
import re
from pathlib import PurePosixPath
import xml.etree.ElementTree as ET
from zipfile import ZipFile

MAX_XML = 12 * 1024**2
MAX_CELLS = 120000
MAX_ROWS = 12000
MAX_COLS = 256
MAX_TEXT = 1024**2


def xml(book, name):
    if book.getinfo(name).file_size > MAX_XML:
        raise ValueError("XML 超限")
    raw = book.read(name)
    if b"<!DOCTYPE" in raw.replace(b"\0", b"").upper():
        raise ValueError("XML 含文档类型定义")
    return ET.fromstring(raw)


def words(node):
    return "".join(x.text or "" for x in node.iterfind(".//{*}t")).strip()


def docx(book):
    body = xml(book, "word/document.xml")
    pars = [words(p) for p in body.findall(".//{*}p")]
    for n, table in enumerate(body.findall(".//{*}tbl"), 1):
        rows = [[words(c) for c in tr.findall("./{*}tc")] for tr in table.findall("./{*}tr")]
        yield "表%d" % n, rows
    yield "正文", [[p] for p in pars if p]
    # References are often fields, not visible paragraphs. Do not follow links.
    instructions = [el.text or "" for el in body.iterfind(".//{*}instrText")]
    for el in body.iter():
        for attr, value in el.attrib.items():
            if attr.rsplit("}", 1)[-1] in ("instr", "descr", "title", "href"):
                instructions.append(value)
    for key in ("word/_rels/document.xml.rels", "word/footnotes.xml", "word/endnotes.xml"):
        if key in book.namelist():
            root = xml(book, key)
            if key.endswith(".rels"):
                instructions.extend(
                    link.get("Target", "") for link in root if link.get("TargetMode") == "External"
                )
            else:
                instructions.extend(words(p) for p in root.findall(".//{*}p"))
    if instructions:
        yield "链接或脚注", [[v] for v in instructions]


def column(ref):
    n = 0
    for x in re.match(r"[A-Z]{1,3}", ref)[0]:
        n = n * 26 + ord(x) - 64
    return n - 1


def letters(n):
    s = ""
    while n:
        n, x = divmod(n - 1, 26)
        s = chr(x + 65) + s
    return s


def xlsx(book):
    shared = []
    if "xl/sharedStrings.xml" in book.namelist():
        shared = [words(item) for item in xml(book, "xl/sharedStrings.xml")]
    labels = {}
    if "xl/workbook.xml" in book.namelist() and "xl/_rels/workbook.xml.rels" in book.namelist():
        paths = {el.get("Id"): el.get("Target", "") for el in xml(book, "xl/_rels/workbook.xml.rels")}
        for sheet in xml(book, "xl/workbook.xml").findall(".//{*}sheet"):
            rid = next((v for k, v in sheet.attrib.items() if k.endswith("}id")), "")
            labels[PurePosixPath(paths.get(rid, "")).name] = sheet.get("name")
    sheets = sorted(n for n in book.namelist() if re.fullmatch(r"xl/worksheets/[^/]+\.xml", n))
    if not sheets:
        raise ValueError("无可读取工作表")
    for member in sheets:
        rows = []
        uncached = 0
        for row in xml(book, member).findall(".//{*}sheetData/{*}row"):
            n = int(row.get("r", len(rows) + 1))
            cells = []
            if not 1 <= n <= MAX_ROWS or n <= len(rows):
                raise ValueError("行坐标异常或超限")
            for c in row.findall("./{*}c"):
                ref = c.get("r")
                if ref and not re.fullmatch(r"[A-Z]{1,3}[0-9]+", ref):
                    raise ValueError("单元格坐标无效")
                j = column(ref) if ref else len(cells)
                if j >= MAX_COLS:
                    raise ValueError("列超限")
                kind = c.get("t")
                v = c.findtext("./{*}v") or ""
                if kind == "s":
                    if not v.isdigit() or int(v) >= len(shared):
                        raise ValueError("工作表字符串索引异常")
                    v = shared[int(v)]
                if kind == "inlineStr":
                    v = words(c)
                if not v and c.find("./{*}f") is not None:
                    uncached += 1
                if v:
                    cells.extend([""] * (j + 1 - len(cells)))
                    cells[j] = v.strip()
            rows.extend([] for _ in range(n - 1 - len(rows)))
            rows.append(cells)
        label = labels.get(PurePosixPath(member).name) or PurePosixPath(member).stem
        yield label, rows
        if uncached:
            yield label + "中有%d个公式无缓存值" % uncached, None


def text_file(raw):
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("gb18030")


def read_tables(suffix, raw):
    if suffix in (".xlsx", ".xlsm", ".docx"):
        with ZipFile(io.BytesIO(raw)) as book:
            if len(book.infolist()) > 4096 or sum(i.file_size for i in book.infolist()) > 512 * 1024**2:
                raise ValueError("文档展开超限")
            yield from (docx(book) if suffix == ".docx" else xlsx(book))
    elif suffix in (".csv", ".tsv"):
        data = text_file(raw)
        delimiter = "\t" if suffix == ".tsv" or data[:2048].count("\t") > data[:2048].count(",") else ","
        rows = []
        for row in csv.reader(io.StringIO(data), delimiter=delimiter):
            if len(rows) >= MAX_ROWS or len(row) > MAX_COLS:
                raise ValueError("表格超限")
            rows.append([s.strip() for s in row])
        yield "数据表", rows
    elif suffix in (".md", ".txt"):
        yield "正文", [[line] for line in text_file(raw).splitlines() if line.strip()]
    elif suffix == ".pdf":
        if isinstance(raw, bytes) and not raw[:1024].lstrip().startswith(b"%PDF-"):
            raise ValueError("文件头与 PDF 不符")
        try:
            import pymupdf as fitz
        except ImportError:
            try:
                import fitz
            except ImportError:
                yield "未安装 PDF 文本解析器", None
                return
        with fitz.open(stream=raw, filetype="pdf") if isinstance(raw, bytes) else fitz.open(raw) as pdf:
            if pdf.needs_pass or not pdf.page_count:
                raise ValueError("PDF 加密或缺页")
            if pdf.page_count > 80:
                raise ValueError("PDF 超过自动读取页数")
            for num, page in enumerate(pdf, 1):
                yield "第%d页" % num, [[page.get_text()[:MAX_TEXT]]]
