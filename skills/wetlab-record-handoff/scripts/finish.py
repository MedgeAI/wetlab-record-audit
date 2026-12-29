"""Assemble a local transfer or recover original bytes from an extracted transfer."""
import argparse
import hashlib
from io import BytesIO
import json
from pathlib import Path
import re
import tempfile
import zlib
from zipfile import BadZipFile, ZipFile

if __package__:
    from . import start
    from .record_format import FIELDS, PLACEHOLDERS, delivery_fields, pending_admin
else:
    import start
    from record_format import FIELDS, PLACEHOLDERS, delivery_fields, pending_admin

parse, require, text = start.parse, start.require, start.text
INDEX = "交接索引.json"


def check_paths(paths):
    seen = set()
    for path in paths:
        require(text(path), "缺少文件路径")
        start.portable(path)
        key = start.key(path)
        require(key not in seen, "路径重复或大小写冲突 " + path)
        seen.add(key)


def check_output(out, *roots):
    require(not out.exists() and not out.is_symlink(), "输出位置已存在，请换用新位置")
    for root in roots:
        require(not out.resolve().is_relative_to(root.resolve()), "输出应在原件和工作目录外")
    for path in (out, *roots):
        for parent in path.absolute().parents:
            if parent.exists():
                start.regular(parent)


def check_id(code, known):
    require(text(code) and re.fullmatch(r"[a-zA-Z0-9_-]+", code), "记录编号格式不符")
    start.portable(code)
    require(start.key(code) not in known, "一批内编号重复 " + code)
    known.add(start.key(code))


def save(bundle, index, path, source):
    with bundle.open(path, "w", force_zip64=True) as dest:
        value = start.digest(source, dest)
    index["files"][path] = value
    return value


def add_ready(folder, payload, bundle, index, locations, known, skip):
    """Verify the actual archive before reusing its bytes to restore originals."""
    require("handoff.json" in payload, "缺已整理记录清单 " + folder.name)
    raw = (folder / "handoff.json").read_bytes()
    ledger = parse(raw)
    require(isinstance(ledger, dict) and ledger.get("status") == "schema_ready"
            and ledger.get("mode") == "schema", "需要已打包的交接清单")
    code = ledger.get("record_id")
    check_id(code, known)
    name = code + ".zip"
    require(ledger.get("file") == name and payload == {"handoff.json", name},
            "已整理目录应只含同版 ZIP 和 handoff.json")
    target = f"已整理/{code}/{name}"
    with start.inputs(folder / name) as (paths, read):
        names = start.inventory(paths)
        require(names.get("meta.json") == code + "/meta.json", "包内正文位置或编号不符")
        with read(names.pop("meta.json")) as f:
            form = parse(f.read())
        start.validate(form)
        require(form["record_id"] == code and ledger.get("pending_admin", []) == pending_admin(form)
                and ledger.get("steps") == len(form["steps"]), "清单与正文不一致")
        rows = ledger.get("attachments")
        require(isinstance(rows, list) and len(rows) == len(names) and names, "附件数与清单不符")
        require({a["path"] for _, a in start.references(form)} == names.keys(), "正文附件引用不完整")
        check_paths(row["source"] for row in rows)
        for row in rows:
            require(row["source"] not in skip, "排除项已进入单例包 " + row["source"])
            require(row.get("path") in names, "附件清单含未知路径或重复项")
            member = names.pop(row["path"])
            with read(member) as attachment:
                sha = start.digest(attachment)
            require(sha == row["sha256"], "附件摘要不符 " + member)
            locations.setdefault(sha, {"file": target, "member": member})
    with (folder / name).open("rb") as f:
        require(save(bundle, index, target, f) == ledger.get("sha256"), "单例包与清单摘要不符")
    save(bundle, index, f"已整理/{code}/handoff.json", BytesIO(raw))
    index["ready"].append(code)
    return ledger, form, hashlib.sha256(raw).hexdigest()


def draft_row(raw, note):
    form = parse(raw)
    require(isinstance(form, dict) and text(form.get("title")), "草稿需要可核对的标题")
    return dict(title=form["title"], sha256=hashlib.sha256(raw).hexdigest(),
                note_sha256=hashlib.sha256(note).hexdigest(), scope="待核", basis="")


def add_draft(folder, payload, bundle, index, notes, known, originals):
    required = {"meta.draft.json", "待补.txt"}
    require(required <= payload <= required | {"handoff.json"}, "待补材料需要可编辑草稿和待补.txt")
    raw = (folder / "meta.draft.json").read_bytes()
    form = parse(raw)
    require(isinstance(form, dict), "草稿应为 JSON 对象")
    note_bytes = (folder / "待补.txt").read_bytes()
    template = draft_row(raw, note_bytes)
    delivery_fields.require_public(form)
    if not text(form.get("record_id")) or not text(form.get("provider")):
        # Supplement the serialized copy only. Leave editable drafts and existing values intact.
        start.complete_defaults(form, None, folder.parent)
        raw = start.encode(form)
    code = form.get("record_id")
    check_id(code, known)
    facts = [form.get("objective"), form.get("conclusion"), form.get("design", {}).get("summary")]
    facts.extend(step.get(k) for step in form.get("steps", []) for k in FIELDS)
    require(text(form.get("title")) and any(text(v) and v.strip() not in PLACEHOLDERS for v in facts),
            "请先把有出处的内容写入草稿 " + code)
    refs = [item for _, item in start.references(form)]
    require(refs, "待补稿缺原件定位 " + code)
    for ref in refs:
        require(isinstance(ref, dict) and ref.get("path") in originals,
                "待补稿引用未在本批原件中找到 " + code)
        desc = ref.get("description")
        require(text(desc) and desc.strip() not in PLACEHOLDERS and desc.strip() != ref["path"],
                "请说明在原件何处核对 " + code)
    note = note_bytes.decode("utf-8-sig").strip()
    require(note and note not in PLACEHOLDERS, "缺少待补说明 " + code)
    notes.append(f"{form['title'].strip()} · {refs[0]['path']}\n{note}")
    save(bundle, index, f"待补/{code}/meta.draft.json", BytesIO(raw))
    index["pending"].append(code)
    return template


def require_sources(root, rows, missing):
    """A packaged attachment must match a selected file or a selected ZIP member."""
    for row in rows:
        if not missing:
            return
        if not row["path"].lower().endswith(".zip"):
            continue
        path = root / row["path"]
        with path.open("rb") as stream:
            require(start.digest(stream) == row["sha256"], "原始 ZIP 发生变化")
            with ZipFile(stream) as z:
                for item in z.infolist():
                    if not missing:
                        return
                    if item.is_dir() or item.flag_bits & 1:
                        continue
                    with z.open(item) as f:
                        missing.discard(start.digest(f))
    require(not missing, f"{len(missing)} 个单例附件与所选原件不一致或不在本次交接范围内")


def stamp(path):
    info = start.regular(path)
    return info.st_size, info.st_mtime_ns, info.st_ino


# The single-case Schema 1.0 contract is unchanged. Only the batch index gets the
# supplementary count; a verified ZIP alone says nothing about experimental scope.
COVERAGE_RULE = "handoff-coverage-1"
# Accept previous review sheets. Always label the corresponding material consistently in new indexes.
RELATED_ROLES = ("相关材料", "另项")


def review_row(form, ledger, ledger_hash):
    steps = []
    for step in form["steps"]:
        refs = step.get("attachments") or form["design"].get("attachments", [])
        paths = sorted({r["path"] for r in refs})
        steps.append(dict(name=step["name"], choices=paths, role="待核",
                          path=paths[0] if len(paths) == 1 else "",
                          location=refs[0]["description"] if len(refs) == 1 else ""))
    return dict(title=form["title"], sha256=ledger["sha256"], handoff_sha256=ledger_hash,
                scope="待核", unit="待核", conflict="待核", basis="", steps=steps)


def review(work, out):
    check_output(out, work)
    start.regular(work)
    require(work.is_dir(), "请选择工作目录")
    rows = []
    base = work / "已整理"
    if base.exists() or base.is_symlink():
        start.regular(base)
        for folder in sorted(base.iterdir()):
            start.regular(folder)
            require(folder.is_dir(), "每份材料应有独立目录")
            payload = set(start.files(folder))
            require("handoff.json" in payload, "缺少同版清单")
            raw = (folder / "handoff.json").read_bytes()
            ledger = parse(raw)
            name = ledger.get("file")
            require(text(name) and name.lower().endswith(".zip") and "/" not in name
                    and payload == {name, "handoff.json"}, "请保留单例 ZIP 和同版清单")
            start.portable(name)
            archive = folder / name
            with archive.open("rb") as stream:
                require(start.digest(stream) == ledger["sha256"], "正文或附件与清单版本不符")
            with start.inputs(archive) as (paths, read):
                with read(start.inventory(paths)["meta.json"]) as src:
                    form = parse(src.read())
            start.validate(form)
            rows.append(review_row(form, ledger, hashlib.sha256(raw).hexdigest()))
    drafts = []
    base = work / "待补"
    if base.exists() or base.is_symlink():
        start.regular(base)
        for folder in sorted(base.iterdir()):
            start.regular(folder)
            require(folder.is_dir() and {"meta.draft.json", "待补.txt"} <= set(start.files(folder)),
                    "每份草稿需要独立目录、草稿及说明")
            drafts.append(draft_row((folder / "meta.draft.json").read_bytes(),
                                    (folder / "待补.txt").read_bytes()))
    require(rows or drafts, "工作目录中没有可核查的单例包或草稿")
    out.parent.mkdir(exist_ok=True, parents=True)
    with out.open("xb") as f:
        f.write(start.encode(dict(rule=COVERAGE_RULE, records=rows, drafts=drafts)))
    return dict(status="review_template", records=len(rows), drafts=len(drafts), file=str(out))


def token(value):
    return re.sub(r"[\W_]+", "", start.key(value))


def concrete(value):
    return (text(value) and value.strip() not in PLACEHOLDERS
            and token(value) not in ("", "待核", "待补", "未知", "见附件", "同上", "见原件", "待填写"))


def coverage(records, report, drafts):
    """Recompute every machine-checkable condition from the frozen package, not a submitted total."""
    supplied = report is not None
    if supplied:
        require(isinstance(report, dict) and set(report) == {"rule", "records", "drafts"}
                and isinstance(report["drafts"], list) and len(report["drafts"]) == len(drafts)
                and report["rule"] == COVERAGE_RULE and isinstance(report["records"], list),
                "请使用本版完整性核对稿")
        rows = report["records"]
        require(len(rows) == len(records), "已整理范围改变，请重新生成核对稿")
        keyed = {row["sha256"]: row for row in rows}
        require(len(keyed) == len(rows), "核对稿重复列入同一份记录")
    results, signatures = [], {}
    for form, ledger, ledger_hash in records:
        template = review_row(form, ledger, ledger_hash)
        row = keyed.get(template["sha256"]) if supplied else template
        require(isinstance(row, dict) and row.keys() == template.keys()
                and all(row[k] == template[k] for k in ("title", "sha256", "handoff_sha256")),
                "核对稿与单例包或清单不匹配")
        require(row["scope"] in ("完整", "缺件", "关联", "待核")
                and row["unit"] in ("待核", "单独", "全组", "局部")
                and row["conflict"] in ("无", "有", "待核") and isinstance(row["basis"], str)
                and isinstance(row["steps"], list) and len(row["steps"]) == len(template["steps"]),
                "核对稿的范围、冲突或步骤不正确")
        fingerprints = {r["path"]: r["sha256"] for r in ledger["attachments"]}
        issues, locators, activities, outputs = [], set(), set(), set()
        if row["unit"] not in ("单独", "全组"):
            issues.append("本次记录范围尚未核清或缺少同组材料")
        for item, ref, step in zip(row["steps"], template["steps"], form["steps"]):
            require(isinstance(item, dict) and item.keys() == ref.keys()
                    and item["name"] == ref["name"] and item["choices"] == ref["choices"]
                    and item["role"] in ("实做", "重复", "说明", "待核", *RELATED_ROLES)
                    and isinstance(item["path"], str) and isinstance(item["location"], str),
                    "步骤、附件或活动类型与核对稿不符")
            if item["role"] == "待核":
                issues.append("活动范围待核")
            if item["role"] not in ("实做", *RELATED_ROLES):
                continue
            path, location = item["path"], item["location"]
            if item["role"] in RELATED_ROLES:
                require(path in ref["choices"] and path in fingerprints and concrete(location)
                        and location.strip() != path, "相关材料也需标明本步附件和位置")
                continue
            if not path or not concrete(location) or location.strip() == path:
                issues.append("实际活动缺少原件定位")
                continue
            require(path in ref["choices"] and path in fingerprints, "核对稿指向非本步附件")
            if not all(concrete(step[field]) for field in ("procedure", "result")):
                issues.append("操作或产出不明确")
                continue
            where = (fingerprints[path], token(location))
            event = (token(step["procedure"]), token(step["result"]))
            if where in locators or event[0] in activities or event[1] in outputs:
                issues.append("出处、过程或结果重复，请对照原件核实")
            locators.add(where)
            activities.add(event[0])
            outputs.add(event[1])
        if min(len(locators), len(activities), len(outputs)) < 3:
            issues.append("未确认三项不同的实际活动及出处")
        if not all(concrete(v) for v in (form["title"], form["objective"], form["conclusion"],
                                          form["design"]["summary"])):
            issues.append("关键正文缺少可核内容")
        if not concrete(row["basis"]):
            issues.append("缺范围依据")
        if row["conflict"] != "无":
            issues.append("关键事实仍待核实")
        if row["scope"] in ("缺件", "关联"):
            require(concrete(row["basis"]), "请说明关联依据或缺什么及其影响")
            state = "missing" if row["scope"] == "缺件" else "related"
        elif row["scope"] == "完整" and not issues:
            state = "complete"
        else:
            state = "review"
        result = dict(title=form["title"], sha256=row["sha256"], state=state, unit=row["unit"],
                      basis=row["basis"], issues=list(dict.fromkeys(issues)) if state == "review" else [])
        # Keep only original locators and roles, not a second transcription of the record.
        result["positions"] = [dict(step=i, role="相关材料" if item["role"] in RELATED_ROLES else item["role"],
                                    path=item["path"], location=item["location"])
                               for i, item in enumerate(row["steps"], 1) if item["role"] in ("实做", *RELATED_ROLES)]
        results.append(result)
        # Recheck identical sets of references. A shared file alone is insufficient.
        if state == "complete":
            signatures.setdefault(frozenset(locators), []).append(result)
    for group in signatures.values():
        if len(group) > 1:
            for result in group:
                result.update(state="review", issues=["多份记录使用同一组证据位置"])
    draft_results = []
    for template, row in zip(drafts, report["drafts"] if supplied else drafts):
        require(isinstance(row, dict) and row.keys() == template.keys()
                and all(row[k] == template[k] for k in ("title", "sha256", "note_sha256")),
                "草稿或说明发生变化，请重新核对")
        require(row["scope"] in ("待核", "关联", "缺件") and isinstance(row["basis"], str),
                "草稿只能标为待核、关联或缺件")
        require(row["scope"] == "待核" or concrete(row["basis"]), "请说明关联依据或缺什么及其影响")
        state = {"待核": "review", "缺件": "missing", "关联": "related"}[row["scope"]]
        draft_results.append(dict(title=row["title"], sha256=row["sha256"],
                                  basis=row["basis"], state=state))
    all_items = results + draft_results
    counts = {state: sum(item["state"] == state for item in all_items)
              for state in ("complete", "review", "missing", "related")}
    reviewed = supplied and bool(all_items) and all(concrete(r["basis"]) for r in all_items)
    return dict(rule=COVERAGE_RULE, reviewed=reviewed, counts=counts, records=results,
                drafts=draft_results)


def _lint_ready(folder):
    """Advisory checks for the minimum complete-experiment floor (read-only)."""
    payload = set(start.files(folder))
    notes = []
    if "handoff.json" not in payload:
        return [{"title": folder.name, "notes": ["缺少同版 handoff.json，请重新生成单例包"]}]
    raw = (folder / "handoff.json").read_bytes()
    ledger = parse(raw)
    name = ledger.get("file")
    if not (text(name) and name.lower().endswith(".zip") and "/" not in name
            and payload == {name, "handoff.json"}):
        return [{"title": folder.name, "notes": ["已整理目录应只含单例 ZIP 和同版 handoff.json"]}]
    archive = folder / name
    with archive.open("rb") as stream:
        if start.digest(stream) != ledger.get("sha256"):
            return [{"title": folder.name, "notes": ["单例 ZIP 与同版 handoff.json 摘要不符"]}]
    with start.inputs(archive) as (paths, read):
        with read(start.inventory(paths)["meta.json"]) as src:
            form = parse(src.read())
    start.validate(form)
    title = form.get("title") or folder.name
    if not concrete(title) or not concrete(form.get("objective")) or not concrete(form.get("conclusion")):
        notes.append("标题、实验目的或结论缺少可核内容")
    if not concrete(form.get("design", {}).get("summary")):
        notes.append("实验流程概述缺少可核内容")
    fingerprints = {r["path"]: r["sha256"] for r in ledger.get("attachments", [])}
    activities, outputs, locators = set(), set(), set()
    for index, step in enumerate(form.get("steps", []), 1):
        refs = step.get("attachments") or form.get("design", {}).get("attachments", [])
        if not refs:
            notes.append(f"第{index}步未引用原件")
            continue
        for ref in refs:
            path = ref.get("path", "")
            desc = (ref.get("description") or "").strip()
            if (not path or path not in fingerprints or not concrete(desc) or desc == path):
                notes.append(f"第{index}步缺少具体原件位置")
        if not all(concrete(step.get(field)) for field in ("procedure", "result")):
            notes.append(f"第{index}步操作或产出不明确")
            continue
        first = refs[0]
        where = (fingerprints.get(first.get("path", "")), token(first.get("description", "")))
        if where in locators:
            notes.append(f"第{index}步与前面步骤使用了相同的原件位置，请核对是否为不同实际活动")
        locators.add(where)
        activities.add(token(step.get("procedure", "")))
        outputs.add(token(step.get("result", "")))
    if len(form.get("steps", [])) < 3:
        notes.append("实际活动少于 3 步；请核对是否至少支撑一次完整实验")
    elif min(len(locators), len(activities), len(outputs)) < 3:
        notes.append("不同的实际活动、产出或原件位置不足 3 项；请核对最低完整标准")
    return [{"title": title, "notes": list(dict.fromkeys(notes))}]


def _lint_draft(folder):
    notes = []
    try:
        form = parse((folder / "meta.draft.json").read_bytes())
    except (OSError, ValueError, TypeError):
        return [{"title": folder.name, "notes": ["草稿无法读取，请检查 JSON 格式"]}]
    title = form.get("title") if isinstance(form, dict) else None
    if not text(title):
        notes.append("草稿缺少可核对的标题")
    if isinstance(form, dict):
        for _, ref in start.references(form):
            desc = (ref.get("description") or "").strip()
            if not concrete(desc) or desc == ref.get("path"):
                notes.append("草稿附件缺少具体原件位置")
                break
    note = (folder / "待补.txt").read_text(encoding="utf-8-sig").strip()
    if not concrete(note):
        notes.append("待补.txt 为空，请写明缺什么、影响什么、需要补哪份已有材料")
    return [{"title": title or folder.name, "notes": list(dict.fromkeys(notes))}]


def lint(work):
    """Lightweight advisory lint for the handoff work directory; changes nothing."""
    start.regular(work)
    require(work.is_dir(), "请选择工作目录")
    require(all(p.name in ("已整理", "待补") for p in work.iterdir()),
            "工作目录中有未归类的材料，请分别放入已整理或待补目录")
    items = []
    ready = work / "已整理"
    if ready.exists():
        start.regular(ready)
        for folder in sorted(ready.iterdir()):
            start.regular(folder)
            if folder.is_dir():
                items.extend(_lint_ready(folder))
    pending = work / "待补"
    if pending.exists():
        start.regular(pending)
        for folder in sorted(pending.iterdir()):
            start.regular(folder)
            if folder.is_dir() and {"meta.draft.json", "待补.txt"} <= set(start.files(folder)):
                items.extend(_lint_draft(folder))
    flagged = [item for item in items if item["notes"]]
    return {"status": "lint_ok" if not flagged else "lint_notes",
            "items": len(items), "flagged": len(flagged), "results": items,
            "notice": "仅为最低完整标准的轻量提示，不改变文件，不替代原件核对和完整性核查。"}


def pack(source, work, out, *, exclude=None, review_file=None):
    """Source is the explicitly selected, authorized original set, not the workspace."""
    check_output(out, source, work)
    require(out.suffix.lower() == ".zip", "请使用 ZIP 输出文件")
    start.regular(work)
    require(work.is_dir() and not (work.resolve().is_relative_to(source.resolve())
            or source.resolve().is_relative_to(work.resolve())), "原件和工作目录必须分开")
    require(all(p.name in ("已整理", "待补") for p in work.iterdir()),
            "工作目录中有未归类的材料，请分别放入已整理或待补目录，其他文件留在工作目录外")
    require(not Path(__file__).resolve().is_relative_to(source.resolve()), "原件目录不能包含技能目录")
    # A source archive is itself an original. Never replace it with extracted members.
    paths = sorted(start.files(source))
    check_paths(paths)
    root = source if source.is_dir() else source.parent
    skip = {}
    if exclude is not None:
        start.regular(exclude)
        require(not exclude.resolve().is_relative_to(source.resolve()), "排除清单应放在原件目录外")
        skip = parse(exclude.read_bytes())
        require(isinstance(skip, dict) and skip.keys() <= set(paths) and all(text(v) for v in skip.values()),
                "请按原相对路径逐项填写排除理由")
    paths = [p for p in paths if p not in skip]
    require(paths, "没有可交接的原件")
    originals = set(paths)
    index = {"version": 1, "ready": [], "pending": [], "files": {}, "originals": []}
    locations, notes, known, reused = {}, [], set(), {}
    records, drafts, report = [], [], None
    if review_file is not None:
        start.regular(review_file)
        require(not any(review_file.resolve().is_relative_to(r.resolve()) for r in (source, work)),
                "核对稿请放在原件和工作目录外")
        report = parse(review_file.read_bytes())
        require(isinstance(report, dict), "核对稿须为 JSON 对象")
    snapshot = {p: stamp(root / p) for p in paths}
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        candidate = Path(tmp) / "transfer.zip"
        with ZipFile(candidate, "x") as bundle:
            for category in ("已整理", "待补"):
                base = work / category
                if not base.exists() and not base.is_symlink():
                    continue
                start.regular(base)
                for folder in sorted(base.iterdir()):
                    start.regular(folder)
                    require(folder.is_dir(), "每份材料应有独立目录 " + folder.name)
                    payload = set(start.files(folder))
                    if category == "已整理":
                        ledger, form, ledger_hash = add_ready(folder, payload, bundle, index, locations, known, skip)
                        records.append((form, ledger, ledger_hash))
                        if ledger.get("reused"):
                            reused[ledger["sha256"]] = {a["sha256"] for a in ledger["attachments"]}
                    else:
                        drafts.append(add_draft(folder, payload, bundle, index, notes, known, originals))
            require(known, "没有可交接的标准包或有内容的工作稿")
            assessment = coverage(records, report, drafts)
            index["coverage"] = assessment
            missing = [r["title"] + "\n" + r["basis"] for r in assessment["records"]
                       if r["state"] == "missing"]
            if review_file is None:
                missing.extend(notes)  # Legacy layout when no review was requested.
            else:
                other = []
                for note, row in zip(notes, assessment["drafts"]):
                    if row["state"] == "missing":
                        basis = row["basis"].strip()
                        missing.append(note if basis in note else note + "\n" + basis)
                    else:
                        other.append(note)
                if other:
                    save(bundle, index, "草稿说明.txt", BytesIO(("\n\n".join(other) + "\n").encode()))
            if missing:
                save(bundle, index, "待补清单.txt", BytesIO(("\n\n".join(missing) + "\n").encode()))
            unmatched = set(locations)
            # Whole original ZIPs that are also deliverables can use the existing v1 file pointer.
            for code in index["ready"]:
                target = f"已整理/{code}/{code}.zip"
                locations.setdefault(index["files"][target], {"file": target})
            for rel in paths:
                path = root / rel
                with path.open("rb") as stream:
                    sha = start.digest(stream)
                    unmatched.discard(sha)
                    # Exact original ZIP match also verifies its already checked members.
                    if rel.lower().endswith(".zip") and sha in reused:
                        unmatched.difference_update(reused.pop(sha))
                    if sha not in locations:
                        stream.seek(0)
                        target = "原件/" + rel
                        require(save(bundle, index, target, stream) == sha, "复制时原件发生变化 " + rel)
                        locations[sha] = {"file": target}
                index["originals"].append(dict(path=rel, size=snapshot[rel][0], sha256=sha, **locations[sha]))
            require(not reused, "已复用的单例包与本批原始 ZIP 不一致，请核对原包版本")
            require_sources(root, index["originals"], unmatched)
            index["index_sha256"] = hashlib.sha256(start.encode(index)).hexdigest()
            manifest = start.encode(index)
            bundle.writestr(INDEX, manifest)
        with ZipFile(candidate) as check:
            require(set(check.namelist()) == set(index["files"]) | {INDEX}
                    and check.read(INDEX) == manifest, "交接包索引异常")
            for path, sha in index["files"].items():
                with check.open(path) as f:
                    require(start.digest(f) == sha, "交接包回读异常 " + path)
        require(snapshot == {p: stamp(root / p) for p in start.files(source) if p not in skip},
                "打包期间原件或文件清单发生变化，请重新核对")
        require(not out.exists() and not out.is_symlink(), "不能覆盖已有交接包")
        candidate.rename(out)
    return {"status": "packed", "ready": len(index["ready"]), "pending": len(drafts),
            "originals": len(paths), "excluded": len(skip), "file": str(out),
            **assessment["counts"], "reviewed": assessment["reviewed"],
            "notice": "完整性按本批原件核对。已整理数只表示文件结构完成。"}


def restore(folder, out):
    """Verify an extracted transfer; recover originals without trusting stored paths."""
    check_output(out, folder)
    files = set(start.files(folder))
    require(INDEX in files, "缺交接索引")
    index = parse((folder / INDEX).read_bytes())
    require(index.get("version") == 1 and isinstance(index.get("files"), dict), "交接索引格式异常")
    checksum = index.pop("index_sha256", None)
    require(checksum == hashlib.sha256(start.encode(index)).hexdigest(), "交接索引发生变化")
    require(files == set(index["files"]) | {INDEX}, "解压文件与交接索引不一致")
    check_paths(files)
    for path, sha in index["files"].items():
        with (folder / path).open("rb") as f:
            require(start.digest(f) == sha, "交接文件摘要不符 " + path)
    rows = index["originals"]
    require(isinstance(rows, list) and rows, "没有原件目录")
    check_paths(row["path"] for row in rows)
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        stage = Path(tmp) / "originals"
        for row in rows:
            name, source = row["path"], row["file"]
            require(source in index["files"], "原件位置未登记")
            target = stage / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as dst:
                if "member" in row:
                    with ZipFile(folder / source) as z, z.open(row["member"]) as src:
                        sha = start.digest(src, dst)
                else:
                    with (folder / source).open("rb") as src:
                        sha = start.digest(src, dst)
            require(sha == row["sha256"] and target.stat().st_size == row["size"], "原件还原失败 " + name)
        require(not out.exists() and not out.is_symlink(), "不能覆盖已有还原目录")
        stage.rename(out)
    return {"status": "restored", "originals": len(rows), "folder": str(out)}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    modes = cli.add_subparsers(dest="mode", required=True)
    create = modes.add_parser("pack", help="打包本次授权的原件、成品与待补稿")
    create.add_argument("source", type=Path, help="仅含本次可交接资料的目录，或单个文件")
    create.add_argument("work", type=Path, help="内含已整理或待补子目录")
    create.add_argument("--exclude", type=Path, help="逐文件排除理由 JSON，留在本地")
    create.add_argument("--review", type=Path, help="本批完整性核对稿。无核对稿时不判定完整性")
    inspect = modes.add_parser("review", help="从同版记录生成完整性核对稿")
    inspect.add_argument("work", type=Path)
    recover = modes.add_parser("restore", help="核对解压后的交接目录并还原原件")
    recover.add_argument("folder", type=Path)
    lint_cmd = modes.add_parser("lint", help="交付前轻量自检：只提示最低完整标准相关问题，不改文件")
    lint_cmd.add_argument("work", type=Path)
    for op in (create, recover, inspect):
        op.add_argument("--out", type=Path, required=True)
    args = cli.parse_args()
    try:
        if args.mode == "pack":
            result = pack(args.source, args.work, args.out, exclude=args.exclude, review_file=args.review)
        elif args.mode == "review":
            result = review(args.work, args.out)
        elif args.mode == "lint":
            result = lint(args.work)
        else:
            result = restore(args.folder, args.out)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, BadZipFile, RuntimeError, EOFError, zlib.error) as exc:
        detail = str(exc)
        if "编号重复" in detail:
            detail = "同一份记录重复放入，请核对已整理和待补目录，保留对应版本。"
        elif detail.startswith(("记录编号", "包内正文位置或编号", "缺少 record_id", "缺少 provider")):
            detail = "单例包和清单不配套，请从原件重新生成并保持原名。"
        else:
            detail = re.sub(r"TMP-[A-Fa-f0-9]{16}", "", detail).strip()
        print(json.dumps({"status": "input_error", "detail": detail}, ensure_ascii=False))
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
