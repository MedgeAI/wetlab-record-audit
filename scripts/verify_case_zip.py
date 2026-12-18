"""Verify one supplier-format wet-lab ZIP without extracting or changing it."""

import argparse
import hashlib
import json
import re
from pathlib import Path, PurePosixPath

if __package__:
    from . import delivery_fields
else:
    import delivery_fields
from zipfile import ZipFile


def require(condition, message):
    if not condition:
        raise ValueError(message)


_PLACEHOLDERS = {
    "原记录未记载", "未记载", "未记录", "无记录", "无", "不适用",
    "N/A", "NA", "n/a", "na", "-", "—",
}


def verify(archive, originals=None, *, ai_only=False):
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
    args = parser.parse_args()
    result = verify(args.archive, args.originals, ai_only=args.ai_only)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.ai_only and result["步骤数"] < 3:
        raise SystemExit(1)
