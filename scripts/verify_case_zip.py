"""Verify one supplier-format wet-lab ZIP without extracting or changing it."""

import argparse
import hashlib
import json
import re
from pathlib import Path, PurePosixPath

if __package__:
    from . import delivery_fields, audit_controls as controls
    from .review_checks import review_prompts
else:
    import delivery_fields, audit_controls as controls
    from review_checks import review_prompts
from zipfile import ZipFile


def require(condition, message):
    if not condition:
        raise ValueError(message)


_PLACEHOLDERS = {
    "原记录未记载", "未记载", "未记录", "无记录", "无", "不适用",
    "N/A", "NA", "n/a", "na", "-", "—",
}


def verify(archive, originals=None, *, ai_only=False, review=None):
    if originals is not None:
        require(originals.is_dir(), f"原实验目录不存在 {originals}")
    with ZipFile(archive) as package:
        names = package.namelist()
        require(len(names) == len(set(names)), "ZIP 包含重复条目")
        for name in names:
            parts = name.rstrip("/").split("/")
            require(all(p not in ("", ".", "..") for p in parts)
                    and "\\" not in name and ":" not in name, f"非法路径 {name}")
            require(not name.lower().endswith(".zip"), f"发现嵌套 ZIP {name}")
        files = {name for name in names if not name.endswith("/")}
        metas = [name for name in files if PurePosixPath(name).name == "meta.json"]
        require(len(metas) == 1, "单例包应只有一份 meta.json")
        base = PurePosixPath(metas[0]).parent
        require(all(PurePosixPath(p).is_relative_to(base) for p in files),
                "实验目录之外存在文件")
        require(package.testzip() is None, "ZIP CRC 校验失败")
        record = json.loads(package.read(metas[0]).decode("utf-8"))
        require(record["schema_version"] == "1.0", "版本与 1.0 规范不符")
        if not ai_only:
            delivery_fields.require_public(record)
        root_keys = {"schema_version", "record_id", "title", "provider", "operator", "objective",
                     "conditions", "design", "steps", "conclusion"}
        require(all(k in root_keys or k.startswith("x_") for k in record), "正文扩展字段应以 x_ 开头")
        for key in ("record_id", "provider", "title", "objective", "conclusion"):
            require(isinstance(record[key], str) and record[key].strip(), f"缺少 {key}")
        for key in ("equipment", "materials", "consumables"):
            items = record["conditions"][key]
            require(isinstance(items, list) and all(isinstance(v, str) for v in items),
                    f"清单类型错误 {key}")
        design = record["design"]
        require(isinstance(design["summary"], str) and isinstance(design["planned_steps"], list)
                and all(isinstance(v, str) for v in design["planned_steps"]), "计划字段类型错误")
        steps = record["steps"]
        require(isinstance(steps, list) and steps, "缺少实际步骤")
        text_fields = ("purpose", "procedure", "result", "analysis", "next_action", "next_reason")
        step_keys = {"step_no", "name", "attachments", *text_fields}
        for number, step in enumerate(steps, 1):
            require(all(k in step_keys or k.startswith("x_") for k in step),
                    f"步骤 {number} 有未加 x_ 前缀的扩展字段")
            require(type(step["step_no"]) is int and step["step_no"] == number,
                    f"步号异常 {number}")
            require(isinstance(step["name"], str) and step["name"].strip(), f"步骤 {number} 无名称")
            for key in text_fields:
                require(isinstance(step[key], str), f"步骤 {number} 的 {key} 应为文本")
                value = step[key].strip()
                require(value, f"步骤 {number} 的 {key} 为空字段，结构不合格")
                require(value not in _PLACEHOLDERS,
                        f"步骤 {number} 的 {key} 为占位话，结构不合格")
        references = set()
        count = 0
        for owner in [design, *steps]:
            for attachment in owner.get("attachments", []):
                path = attachment["path"]
                parts = path.split("/")
                require(parts[0] in ("images", "tables", "files") and len(parts) >= 2
                        and all(p not in ("", ".", "..") for p in parts)
                        and "\\" not in path and ":" not in path, f"非法附件路径 {path}")
                require(re.fullmatch(r"[A-Za-z0-9_-]+", PurePosixPath(path).stem),
                        f"附件主名不合规范 {path}")
                require(str(base / path) in files, f"附件未入包 {path}")
                require(isinstance(attachment["description"], str) and attachment["description"].strip(),
                        f"缺少附件说明 {path}")
                references.add(path)
                count += 1
        matched = 0
        if originals is not None:
            for path in sorted(files - set(metas)):
                relative = PurePosixPath(path).relative_to(base)
                source = originals / relative
                if source.is_file():
                    require(hashlib.sha256(source.read_bytes()).digest()
                            == hashlib.sha256(package.read(path)).digest(),
                            f"附件与原件不同 {relative}")
                    matched += 1
        result = {"记录编号": record["record_id"], "步骤数": len(steps), "包内附件数": len(files)-1,
                "附件引用数": count, "被引用文件数": len(references), "逐字节核对原件数": matched}
        notes = {}
        for path in ("files/source_note.txt", "files/source_note.md", "files/evidence_scope.txt", "files/evidence_scope.md", "files/delivery_notes.txt"):
            member = str(base / path)
            if member in files:
                notes[path] = package.read(member).decode("utf-8-sig", errors="replace")
        result["逐字段核查提示（不自动扣分）"] = review_prompts(record, notes)
        plan = controls.plan_check(design["planned_steps"], len(steps))
        result["计划覆盖"] = plan
        result["准入及扣分待查"] = controls.prompts(record, notes)
        prefix = "" if str(base) == "." else str(base) + "/"
        claims = controls.inspect_claims(record, package, prefix)
        result["附件断言"] = claims
        require(not design["planned_steps"] or plan["coverageOK"], "计划未连续覆盖实际步骤，检查步号与范围")
        require(not any(c["state"]=="mismatch" for c in claims),
                "附件说明与文件不一致 "+str([c for c in claims if c["state"]=="mismatch"][:5]))
        if review is not None:
            audit = json.loads(review.read_text(encoding="utf-8-sig"))
            require(audit.get("record_id") == record["record_id"], "底稿编号不符")
            digest = hashlib.sha256()
            with Path(archive).open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
            require(audit.get("zip_sha256") == digest.hexdigest(), "底稿与 ZIP 摘要不符")
            require(isinstance(audit.get("decisions"), dict) and audit["decisions"], "缺逐字段裁决")
            if "source" in result["准入及扣分待查"]:
                require(audit.get("evidence_review",{}).get("admission:source",{}).get("status")=="pass",
                        "先核实实际执行团队和一手记录，再核收件范围")
            if "step_evidence" in audit:
                errors = controls.evidence_errors(audit,record)
                require(not errors, "；".join(errors))
        if ai_only:
            result["初筛"] = "不足三步" if len(steps) < 3 else "待逐字段核证，未评分"
            result["交付前清理"] = delivery_fields.findings(record)
            result["计划缺项需实扣"] = not design["planned_steps"]
        return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--originals", type=Path, help="原实验文件夹，核对同路径附件的 SHA-256")
    parser.add_argument("--ai-only", action="store_true", help="只读初筛，单列交付前清理项，不作放行依据")
    parser.add_argument("--review", type=Path, help="校验底稿编号、ZIP 摘要及逐字段裁决是否存在，不代替评分")
    args = parser.parse_args()
    try:
        result = verify(args.archive, args.originals, ai_only=args.ai_only, review=args.review)
    except (ValueError, OSError) as exc:
        parser.exit(1, f"核对失败：{exc}\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.ai_only and result["步骤数"] < 3:
        raise SystemExit(1)
