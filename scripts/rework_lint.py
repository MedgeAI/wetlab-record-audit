"""Deterministic pre-submission checks for a rework package.

This is intentionally narrower than semantic review: it catches recurring
mechanical blockers observed in platform AI-QC rejects and in independent
verify runs (empty required fields, placeholder result fields, stale notes and
hashes, inconsistent plan notes, malformed references).  It does not decide
whether the experiment is true or whether every QC item is interpretively
satisfied; verify_case_zip.py and the independent verifier remain required.

Project-specific template identifiers (legacy document titles, object-name
tokens, template dates) are supplied via an optional external profile file
rather than being hard-coded here.
"""
import argparse
import hashlib
import io
import json
import re
from pathlib import PurePosixPath
from zipfile import BadZipFile, ZipFile
from xml.etree import ElementTree

NOTE_NAMES = {
    "source_note.txt", "source_note.md", "evidence_scope.txt",
    "evidence_scope.md", "delivery_notes.txt", "source_scope.md",
}
# Explicit audit/rework meta-language: safe to treat as a hard blocker.
HARD_TONE = re.compile(
    r"已按(?:质检|审核|评审)意见|按项目(?:规则|要求)|按本次?返修(?:说明|记录)|"
    r"(?:质检|审阅)意见"
)
# Potentially legitimate words (e.g. "原件未随包留存") that often accompany
# commentary or recounting prose.  Reported as warnings for semantic review so
# authors do not mechanically swap synonyms just to satisfy the linter.
SOFT_TONE = re.compile(
    r"原记录|原件|原文|原句|本包|随包|记录称|记录正文|Word 正文|所载|本说明|所附|原表"
)
PLACEHOLDER = re.compile(
    r"^\s*(?:原件未记录.*|原记录未记录.*|本步未记录.*|无记录.*|未记录.*|"
    r"未载.*|待补.*|不适用|N/A|无)\s*[。；;.]?\s*$"
)
HEX64 = re.compile(r"\b[a-f0-9]{64}\b")
PATH_REF = re.compile(r"(?:files|images|tables|raw)/[A-Za-z0-9_./-]+")
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
DEFAULT_PROFILE = {
    "legacy_titles": (),
    "suspect_docpr_tokens": (),
    "template_dates": (),
}


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def normalize_profile(profile=None):
    merged = {key: tuple(value) for key, value in DEFAULT_PROFILE.items()}
    if profile:
        for key in merged:
            if key in profile and profile[key] is not None:
                merged[key] = tuple(str(item) for item in profile[key])
    return merged


def load_profile(path):
    if not path:
        return normalize_profile()
    with open(path, encoding="utf-8-sig") as handle:
        return normalize_profile(json.load(handle))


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


def inspect(archive, profile=None):
    profile = normalize_profile(profile)
    blockers, warnings = [], []
    with ZipFile(archive) as package:
        names = package.namelist()
        files = {name for name in names if not name.endswith("/")}
        metas = [name for name in files if PurePosixPath(name).name == "meta.json"]
        if len(metas) != 1:
            return {"archive": str(archive), "blockers": ["meta.json 数量不为 1"],
                    "warnings": []}
        base = PurePosixPath(metas[0]).parent
        record = json.loads(package.read(metas[0]).decode("utf-8-sig"))
        members = {str(PurePosixPath(n).relative_to(base)): package.read(n)
                   for n in files if str(PurePosixPath(n).relative_to(base)) != "meta.json"}
        actual_hashes = {sha256(data) for data in members.values()}

        # 1. Meta narrative tone and placeholders.
        meta_fields = list(strings(record))
        soft_meta = {}
        for path, text in meta_fields:
            for hit in sorted(set(HARD_TONE.findall(text))):
                blockers.append(f"审核/返修元语言 meta {path}: {hit}")
            for hit in sorted(set(SOFT_TONE.findall(text))):
                soft_meta.setdefault(hit, path)
        for hit, path in sorted(soft_meta.items()):
            warnings.append(
                f"疑似整理/转述口吻 meta 出现“{hit}”（如 {path}）；"
                "请按语义直述改写，勿仅为过 lint 做同义替换"
            )
        steps = record.get("steps", []) or []
        for index, step in enumerate(steps):
            for key in ("purpose", "procedure", "result", "analysis",
                        "next_action", "next_reason"):
                value = (step.get(key) or "").strip()
                if not value:
                    blockers.append(f"必填字段为空 steps[{index}].{key}")
                    continue
                if PLACEHOLDER.search(value):
                    if key == "result":
                        blockers.append(
                            f"结果占位句 steps[{index}].result；如确无可核结果，"
                            "应写明可核状态/去向及缺口，不得编造读数"
                        )
                    else:
                        warnings.append(f"字段似占位句 steps[{index}].{key}")
                elif (key == "result" and len(value) <= 90 and
                      re.match(r"^\s*(?:本步)?(?:仅|只)?(?:原件未记录|原记录未记录|未记录|未载|无记录)", value)):
                    warnings.append(
                        f"结果过短且仅列缺口 steps[{index}].result；"
                        "确认无可用结果时写明可核现状，勿编造"
                    )
        plans = record.get("design", {}).get("planned_steps") or []
        if not plans:
            blockers.append("design.planned_steps 为空")
        elif steps and len(plans) != len(steps):
            warnings.append(
                f"planned_steps 条数({len(plans)})与 steps({len(steps)})不一致，请逐条对应"
            )

        # 2. Sidecar notes: tone, stale plan/claims, hashes, bad paths.
        for name, data in members.items():
            if PurePosixPath(name).name not in NOTE_NAMES:
                continue
            text = data.decode("utf-8-sig", errors="replace")
            hard_hits = HARD_TONE.findall(text)
            if hard_hits:
                blockers.append(f"审核/返修元语言 {name}: 命中 {sorted(set(hard_hits))[:5]}")
            soft_hits = SOFT_TONE.findall(text)
            if soft_hits:
                warnings.append(
                    f"疑似整理/转述口吻 {name}: 出现 {sorted(set(soft_hits))[:5]} "
                    f"共 {len(soft_hits)} 处；请按语义判断是否需要直述改写"
                )
            if plans and re.search(r"planned_steps[^。\n]{0,30}(?:为空|空列表|\[\])", text):
                blockers.append(f"{name} 仍称 planned_steps 为空")
            if re.search(r"保留原字节.{0,8}未修改|原字节.{0,8}未修改", text):
                warnings.append(f"{name} 声称文档保留原字节未修改；请确认与当前成员一致")
            hashes = set(HEX64.findall(text))
            if hashes and not (hashes & actual_hashes):
                blockers.append(f"{name} 所有 SHA-256 均与修订包成员不符")
            elif hashes - actual_hashes:
                warnings.append(
                    f"{name} 含与当前包成员不符的 SHA-256（可能为旧版引用，请核对对应文件）"
                )
            for path in sorted(set(PATH_REF.findall(text))):
                path = path.rstrip(".,;:，。；：)")
                if path not in members:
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
            for legacy in profile["legacy_titles"]:
                if legacy in title:
                    blockers.append(f"{name} 文档属性标题命中配置的旧模板: {legacy}")
            for date in profile["template_dates"]:
                if date in core:
                    warnings.append(f"{name} core.xml 仍保留配置的模板日期 {date}")
            xml = dz.get("word/document.xml", b"").decode("utf-8", errors="ignore")
            for m in re.finditer(r"<wp:docPr[^>]*>", xml):
                tag = m.group(0)
                nm = re.search(r'name="([^"]*)"', tag)
                ds = re.search(r'descr="([^"]*)"', tag)
                label = (nm.group(1) if nm else "") + " " + (ds.group(1) if ds else "")
                body_meta = (str(record.get("title", "")) + " " +
                             str(record.get("objective", "")) + " " +
                             str(record.get("record_id", "")))
                for token in profile["suspect_docpr_tokens"]:
                    if token in label and token not in body_meta:
                        blockers.append(
                            f"{name} 内嵌图对象名含配置的他实验标识 {token}: {label.strip()[:60]}"
                        )
                        break
            try:
                visible = docx_visible_text(data)
            except (BadZipFile, ElementTree.ParseError, KeyError):
                visible = ""
            m = HARD_TONE.search(visible)
            if m:
                blockers.append(f"{name} 正文含审核/返修元语言: {m.group(0)}")
            soft_visible = sorted(set(SOFT_TONE.findall(visible)))
            if soft_visible:
                warnings.append(
                    f"{name} 正文疑似整理/转述口吻: 出现 {soft_visible[:5]}"
                )

        # 4. Legacy title echoed in meta (only when configured).
        meta_text = "\n".join(text for _, text in meta_fields)
        for legacy in profile["legacy_titles"]:
            if legacy in meta_text:
                warnings.append(f"meta 出现配置的旧模板标题字样: {legacy}")

    return {"archive": str(archive), "blockers": list(dict.fromkeys(blockers)),
            "warnings": list(dict.fromkeys(warnings))}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive")
    parser.add_argument("--json", action="store_true", help="输出完整 JSON")
    parser.add_argument("--profile", help="可选 JSON：legacy_titles/suspect_docpr_tokens/template_dates")
    args = parser.parse_args()
    try:
        profile = load_profile(args.profile)
        result = inspect(args.archive, profile=profile)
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
