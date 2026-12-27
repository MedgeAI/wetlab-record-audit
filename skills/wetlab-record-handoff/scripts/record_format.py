"""The shared 1.0 field contract. No scoring, file parsers or network dependencies."""
import json
import re
import stat

if __package__:
    from . import delivery_fields
else:
    import delivery_fields

FIELDS = ("purpose", "procedure", "result", "analysis", "next_action", "next_reason")
LISTS = ("equipment", "materials", "consumables")
PENDING_PROVIDER = "待接收方补录"
PLACEHOLDERS = {"原记录未记载", "未记载", "未记录", "无记录", "无", "不适用",
                "N/A", "NA", "n/a", "na", "-", "—"}


def pending_admin(record):
    """Only the reserved handoff values are provisional, even without the ledger."""
    missing = []
    code = record.get("record_id")
    if isinstance(code, str) and re.fullmatch(r"TMP-[A-Fa-f0-9]{16}", code):
        missing.append("record_id")
    if record.get("provider") == PENDING_PROVIDER:
        missing.append("provider")
    return missing


def require(test, message):
    if not test:
        raise ValueError(message)


def unique(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "JSON 重复键 " + key)
        result[key] = value
    return result


def invalid_number(value):
    raise ValueError("JSON 非法数字 " + value)


def parse(raw):
    return json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique,
                      parse_constant=invalid_number)


def draft():
    """An empty working form, never a record that can be packaged as-is."""
    step = {"step_no": 1, "name": "", **dict.fromkeys(FIELDS, ""), "attachments": []}
    return {"schema_version": "1.0", "record_id": "", "provider": "", "title": "",
            "objective": "", "conclusion": "", "operator": "",
            "conditions": {key: [] for key in LISTS},
            "design": {"summary": "", "planned_steps": [], "attachments": []},
            "steps": [step]}


def text(value):
    return isinstance(value, str) and bool(value.strip())


def keys(obj, allowed, label, extensions=True):
    require(isinstance(obj, dict), label + " 应为对象")
    for key in obj:
        require(key in allowed or (extensions and key.startswith("x_")),
                label + " 未定义字段 " + key)


def validate(record, *, allow_private=False):
    """Validate field types and structure before resolving attachment paths."""
    keys(record, draft().keys(), "正文")
    if not allow_private:
        delivery_fields.require_public(record)
    require(record.get("schema_version") == "1.0", "版本与 1.0 规范不符")
    for field in ("record_id", "provider", "title", "objective", "conclusion"):
        require(text(record.get(field)), "缺少 " + field)
    require(isinstance(record.get("operator", ""), str), "operator 应为文本")
    conditions = record.get("conditions")
    keys(conditions, LISTS, "conditions")
    for field in LISTS:
        values = conditions.get(field)
        require(isinstance(values, list) and all(text(v) for v in values), "清单类型错误 " + field)
    design = record.get("design")
    keys(design, ("summary", "planned_steps", "attachments"), "design")
    require(text(design.get("summary")), "缺少 design.summary")
    plans = design.get("planned_steps")
    require(isinstance(plans, list) and all(text(v) for v in plans), "计划字段类型错误")
    steps = record.get("steps")
    require(isinstance(steps, list) and steps, "缺少实际步骤")
    for number, step in enumerate(steps, 1):
        label = f"步骤 {number}"
        keys(step, ("step_no", "name", "attachments", *FIELDS), label, extensions=False)
        require(type(step.get("step_no")) is int and step["step_no"] == number, label + " 步号异常")
        require(text(step.get("name")), label + " 无名称")
        for key in FIELDS:
            value = step.get(key)
            require(text(value), f"{label} 的 {key} 为空或非文本")
            require(value.strip() not in PLACEHOLDERS, f"{label} 的 {key} 为占位话")
    for label, entry in references(record):
        keys(entry, ("path", "description"), label)
        require(text(entry.get("path")), label + " 缺少附件路径")
        require(text(entry.get("description")), label + " 缺少附件说明")


def references(record):
    for index, owner in enumerate([record["design"], *record["steps"]]):
        where = "design" if index == 0 else f"steps[{index - 1}]"
        refs = owner.get("attachments", [])
        require(isinstance(refs, list), where + ".attachments 应为数组")
        for number, item in enumerate(refs):
            yield f"{where}.attachments[{number}]", item


def portable(name):
    """Portable archive member, including Windows extraction."""
    parts = name.split("/")
    for part in parts:
        require(part not in ("", ".", "..") and not part.endswith((" ", "."))
                and not re.search(r'[\\:*?"<>|\x00-\x1f]', part)
                and not re.fullmatch(r"CON|AUX|PRN|NUL|COM[1-9]|LPT[1-9]", part.split(".")[0], re.I),
                "文件路径不适合交接 " + name)


def archive_member(entry):
    # On Windows ZipInfo may already have replaced backslashes in filename.
    require(entry.orig_filename == entry.filename, "ZIP 条目原始路径不明确")
    portable(entry.filename.removesuffix("/"))
    require(not entry.flag_bits & 1 and not stat.S_ISLNK(entry.external_attr >> 16),
            "加密文件或链接 " + entry.filename)
