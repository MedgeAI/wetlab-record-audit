"""Optional comparison of visible pages. Keep only page positions and fingerprints."""
from collections import defaultdict
import hashlib
from pathlib import PurePosixPath
from zipfile import ZipFile, BadZipFile
import zlib

_LIMIT = 96 * 1024 * 1024
_DPI = 96


def _render(engine, stream, expected):
    data = stream.read(_LIMIT + 1)
    if len(data) > _LIMIT or hashlib.sha256(data).hexdigest() != expected:
        raise ValueError("size or digest")
    hashes = []
    with engine.open(stream=data, filetype="pdf") as doc:
        if doc.needs_pass or not 0 < len(doc) <= 160:
            raise ValueError("pages")
        for page in doc:
            box = page.rect
            if not (0 < box.width <= 7200 and 0 < box.height <= 7200 and
                    box.width * box.height * (_DPI / 72) ** 2 <= 8_000_000):
                raise ValueError("dimensions")
            pix = page.get_pixmap(dpi=_DPI, colorspace=engine.csRGB, alpha=False, annots=True)
            h = hashlib.sha256(f"{pix.width}x{pix.height}:".encode("ascii"))
            h.update(pix.samples)
            hashes.append(h.hexdigest())
    return hashes


def compare(inputs):
    """Compare only different byte streams verified in this intake."""
    try:
        import pymupdf as engine
    except (ImportError, OSError, RuntimeError):
        try:
            import fitz as engine
        except (ImportError, OSError, RuntimeError):
            engine = None
    note = {"dpi": _DPI, "rendered_files": 0, "skipped": [], "matches": [],
            "notice": "同像素仅提示目核。不可据此认定同一原件、独立证据或直接合并。"}
    grouped = defaultdict(list)
    cached = {}
    for slot, archive, members in inputs:
        for path, expected in members.items():
            if not path.lower().endswith(".pdf"):
                continue
            pos = {"slot": slot, "path": path}
            if engine is None or not hasattr(engine, "csRGB"):
                note["skipped"].append(dict(pos, reason="缺少可用的 PyMuPDF"))
                continue
            if expected not in cached:
                try:
                    with ZipFile(archive) as z:
                        metas = [p for p in z.namelist() if PurePosixPath(p).name == "meta.json"]
                        if len(metas) != 1:
                            raise ValueError("meta")
                        name = str(PurePosixPath(metas[0]).parent / path)
                        with z.open(name) as file:
                            cached[expected] = _render(engine, file, expected)
                except (ValueError, TypeError, KeyError, OSError, RuntimeError, BadZipFile,
                        EOFError, zlib.error, OverflowError, AttributeError):
                    note["skipped"].append(dict(pos, reason="无法按本次摘要完整比对，请直接读原页"))
                    continue
                note["rendered_files"] += 1
            for n, value in enumerate(cached[expected], 1):
                grouped[value].append(dict(pos, page=n, file_sha256=expected))
    note["matches"] = [{"pixel_sha256": k, "locations": rows} for k, rows in sorted(grouped.items())
                       if len({p["file_sha256"] for p in rows}) > 1]
    return note
