"""Deterministic pre-submission checks for a rework package.

This is intentionally narrower than semantic review: it catches recurring
mechanical blockers observed in platform AI-QC rejects and in independent
verify runs (stale notes, stale hashes, residual tone, legacy Word properties,
placeholder result fields, inconsistent plan notes).  It does not decide
whether the experiment is true or whether every QC item is interpretively
satisfied; verify_case_zip.py and the independent verifier remain required.
"""
import argparse
import hashlib
import io
import json
import re
import sys
from pathlib import PurePosixPath
from zipfile import BadZipFile, ZipFile
from xml.etree import ElementTree

NOTE_NAMES = {
    "source_note.txt", "source_note.md", "evidence_scope.txt",
    "evidence_scope.md", "delivery_notes.txt", "source_scope.md",
}
BANNED_TONE = re.compile(
    r"原记录|原件|原文|原句|本包|随包|记录称|记录正文|Word 正文|所载|"
    r"已按质检意见|按项目规则|本说明|所附|原表"
)
LEGACY_TITLES = (
    "BsLA-WT 镍柱洗脱组分电泳检测",
    "ClpA 分子筛分离与峰位测定",
)
PLACEHOLDER = re.compile(
    r"^\s*(?:原件未记录.*|原记录未记录.*|本步未记录.*|无记录.*|未记录.*|"
    r"未载.*|待补.*|不适用|N/A|无)\s*[。；;.]?\s*$"
)
PLACEHOLDER_HINT = re.compile(r"未记录|未载|无记录|不适用|N/A|待补")
HEX64 = re.compile(r"\b[a-f0-9]{64}\b")
RAW_PATH = re.compile(r"(?:^|[\s（(])(?:raw/[A-Za-z0-9_.-]+)")
PATH_REF = re.compile(r"(?:files|images|tables|raw)/[A-Za-z0-9_./-]+")
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
SUSPECT_DOCPR = ("ClpA", "ClpBa", "BsLA")


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def strings(value, path="$"):
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, dict):
        for key, child in value.items():
            yield from strings(child, f"{path}.{key}")
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from strings(child, f"{path}[{index}]")


def docx_visible_text(data):
    with ZipFile(io.BytesIO(data)) as package:
        if "word/document.xml" not in package.namelist():
            return ""
        root = ElementTree.fromstring(package.read("word/document.xml"))
    return "\n".join("".join(t.text or "" for t in p.iter(W + "t"))
                     for p in root.iter(W + "p"))


def inspect(archive):
    blockers, warnings = [], []
    with ZipFile(archive) as package:
        names = package.namelist()
        files = {name for name in names if not name.endswith("/")}
        metas = [name for name in files if PurePosixPath(name).name == "meta.json"]
        if len(metas) != 1:
            return {"archive": str(archive), "blockers": ["meta.json 数量不为 1"],
                    "warnings": []}
        base = PurePosixPath(metas[0]).parent
        prefix = "" if str(base) == "." else str(base) + "/"
        record = json.loads(package.read(metas[0]).decode("utf-8-sig"))
        members = {str(PurePosixPath(n).relative_to(base)): package.read(n)
                   for n in files if str(PurePosixPath(n).relative_to(base)) != "meta.json"}
        actual_hashes = {sha256(data) for data in members.values()}

        def rel(path):
            return path[len(prefix):] if prefix and path.startswith(prefix) else path

        # 1. Meta narrative tone and placeholders.
        meta_fields = list(strings(record))
        for path, text in meta_fields:
            hit = BANNED_TONE.search(text)
            if hit:
                blockers.append(f"口吻残留 meta {path}: {hit.group(0)}")
        for index, step in enumerate(record.get("steps", [])):
            for key in ("purpose", "procedure", "result", "analysis",
                        "next_action", "next_reason"):
                value = (step.get(key) or "").strip()
                if not value:
                    blockers.append(f"必填字段为空 steps[{index}].{key}")
                    continue
                if PLACEHOLDER.search(value):
                    if key == "result":
                        blockers.append(f"结果占位句 steps[{index}].result")
                    else:
                        warnings.append(f"字段似占位句 steps[{index}].{key}")
                elif (key == "result" and len(value) <= 90 and
                      re.match(r"^\s*(?:本步)?(?:仅|只)?(?:原件未记录|原记录未记录|未记录|未载|无记录)", value)):
                    blockers.append(f"结果过短且仅列缺口 steps[{index}].result")
        plans = record.get("design", {}).get("planned_steps") or []
        if not plans:
            joined = "\n".join((s.get("procedure", "") or "") + "\n" +
                               (s.get("purpose", "") or "")
                               for s in record.get("steps", []))
            if "计划外新增" not in joined:
                blockers.append("planned_steps 为空且步骤未标计划外新增")
        else:
            for i, plan in enumerate(plans, 1):
                if not re.search(rf"步骤\s*[{i}]?|step\s*{i}\b|对应步骤", str(plan), re.I):
                    warnings.append(f"planned_steps[{i - 1}] 未显式对应步号")

        # 2. Sidecar notes: tone, stale plan/claims, stale hashes, bad paths.
        for name, data in members.items():
            if PurePosixPath(name).name not in NOTE_NAMES:
                continue
            text = data.decode("utf-8-sig", errors="replace")
            hits = BANNED_TONE.findall(text)
            if hits:
                blockers.append(f"口吻残留 {name}: 命中 {sorted(set(hits))[:5]} 共 {len(hits)} 处")
            if plans and re.search(r"planned_steps[^。\n]{0,30}(?:为空|空列表|\[\])", text):
                blockers.append(f"{name} 仍称 planned_steps 为空")
            if re.search(r"保留原字节.{0,8}未修改|原字节.{0,8}未修改", text):
                blockers.append(f"{name} 仍称文档保留原字节未修改")
            if RAW_PATH.search(text):
                blockers.append(f"{name} 引用包内不存在的 raw/ 文件")
            hashes = set(HEX64.findall(text))
            if hashes and not (hashes & actual_hashes):
                blockers.append(f"{name} 所有 SHA-256 均与修订包成员不符")
            if len(hashes) > 1 and not (hashes & actual_hashes):
                blockers.append(f"{name} SHA-256 与修订包成员不符")
            for path in sorted(set(PATH_REF.findall(text))):
                path = path.rstrip(".,;:，。；：)")
                if path.startswith("raw/") or path not in members:
                    warnings.append(f"{name} 引用的路径不在包内: {path}")

        # 3. Word properties, object names, captions/body tone.
        for name, data in members.items():
            if not name.lower().endswith(".docx"):
                continue
            try:
                with ZipFile(io.BytesIO(data)) as doc:
                    dz = {n: doc.read(n) for n in doc.namelist()}
            except (BadZipFile, OSError, KeyError):
                blockers.append(f"附件无法读取: {name}")
                continue
            core = dz.get("docProps/core.xml", b"").decode("utf-8", errors="ignore")
            title_match = re.search(r"<dc:title>(.*?)</dc:title>", core)
            title = title_match.group(1) if title_match else ""
            for legacy in LEGACY_TITLES:
                if legacy in title:
                    blockers.append(f"{name} 文档属性标题仍为旧模板: {legacy}")
            if "2013-12-23" in core:
                warnings.append(f"{name} core.xml 仍保留 2013-12-23 模板日期")
            xml = dz.get("word/document.xml", b"").decode("utf-8", errors="ignore")
            for m in re.finditer(r"<wp:docPr[^>]*>", xml):
                tag = m.group(0)
                nm = re.search(r'name="([^"]*)"', tag)
                ds = re.search(r'descr="([^"]*)"', tag)
                label = (nm.group(1) if nm else "") + " " + (ds.group(1) if ds else "")
                for token in SUSPECT_DOCPR:
                    body_meta = (record.get("title", "") + " " + record.get("objective", ""))
                    if token in label and token not in body_meta:
                        blockers.append(f"{name} 内嵌图对象名残留他实验标识 {token}: {label.strip()[:60]}")
                        break
            try:
                visible = docx_visible_text(data)
            except (BadZipFile, ElementTree.ParseError, KeyError):
                visible = ""
            m = BANNED_TONE.search(visible)
            if m:
                blockers.append(f"{name} 正文仍有口吻残留: {m.group(0)}")

        # 4. Legacy title echoed in meta (risk of keyword QC).
        meta_text = "\n".join(text for _, text in meta_fields)
        for legacy in LEGACY_TITLES:
            if legacy in meta_text:
                # If not the actual docx title, it is usually an old-title leak.
                warnings.append(f"meta 出现旧模板标题字样: {legacy}")

    return {"archive": str(archive), "blockers": list(dict.fromkeys(blockers)),
            "warnings": list(dict.fromkeys(warnings))}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive")
    parser.add_argument("--json", action="store_true", help="输出完整 JSON")
    args = parser.parse_args()
    try:
        result = inspect(args.archive)
    except (OSError, BadZipFile, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(json.dumps({"archive": args.archive, "blockers": [f"lint 读取失败: {exc}"],
                          "warnings": []}, ensure_ascii=False, indent=2))
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        status = "PASS" if not result["blockers"] else "BLOCK"
        print(f"[{status}] {result['archive']}")
        for item in result["blockers"]:
            print("  BLOCKER:", item)
        for item in result["warnings"]:
            print("  WARN:", item)
    return 1 if result["blockers"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
