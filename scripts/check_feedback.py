"""Read-only linkage of an audited ZIP, a returned report and a version's review history.

All input metadata must come from trusted, separately saved receipts. This does
not authenticate the source, grade an experiment or give permission to submit.
"""
import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
from zipfile import BadZipFile, ZipFile

if __package__:
    from .record_format import parse, pending_fields
else:
    from record_format import parse, pending_fields


class NotLinked(ValueError):
    """Conflicting identifiers, content or review events."""


class Unconfirmed(ValueError):
    """Evidence is incomplete. Do not infer a data defect."""


def read_json(path):
    return parse(path.read_bytes())


def digest(path):
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def require(obj, key, kind=str):
    value = obj.get(key)
    if type(value) is not kind or (kind is str and not value.strip()) or (kind is int and value <= 0):
        raise Unconfirmed("缺少或无法识别 " + key)
    return value


def same(left, right, key):
    if type(left) is not type(right) or left != right:
        raise NotLinked(key + " 不一致")


def alias(row, key, alternate):
    """Two spellings on a single row must describe the same value and type."""
    if key in row and alternate in row:
        same(row[key], row[alternate], key + "/" + alternate)
    return row.get(key, row.get(alternate))


def identity(row, receipt, *, overview=False):
    """Check any repeated identifiers. A newer overview owns its own digest."""
    for key in ("taskId", "projectId", "case", "c"):
        if key in row:
            same(row[key], receipt["case" if key == "c" else key], key)
    version = alias(row, "versionId", "v")
    if "versionId" in row or "v" in row:
        if not overview:
            same(version, receipt["versionId"], "事件版本")
        elif type(version) is not int or version <= 0:
            raise Unconfirmed("无法识别总览版本")
    checksum = alias(row, "sha256", "zip_sha256")
    if (not overview or version == receipt["versionId"]) and ("sha256" in row or "zip_sha256" in row):
        same(checksum, receipt["sha256"], "被审 ZIP 摘要")
    return version


def review_events(data, receipt, reason):
    """A grouped snapshot may have a newer top-level v. Filter every nested row."""
    case, task, version = (receipt[k] for k in ("case", "taskId", "versionId"))
    grouped = "visibleVersionHistory" in data
    if grouped:
        identity(data, receipt, overview=True)
        rows = [r for r in data["visibleVersionHistory"] if r.get("id") == task]
        if len(rows) != 1:
            raise Unconfirmed("历史快照中无法唯一定位任务")
        row = rows[0]
        same(require(row, "id", int), task, "任务")
        same(require(row, "c"), case, "历史编号")
        observed = identity(row, receipt, overview=True)
        records = row["events"]
    else:
        row = data
        if "match" in row and row["match"] is not True:
            raise NotLinked("快照未确认同版一致")
        for key in ("case", "projectId", "taskId", "versionId", "sha256"):
            require(row, key, type(receipt[key]))
        observed = identity(row, receipt)
        records = row["qcRecords"]
    reasons = [r for r in row["reasons"] if r.get("id") == reason]
    if len(reasons) != 1 or type(reasons[0]["id"]) is not int:
        raise Unconfirmed("未找到唯一对应的退回意见 ID")
    alias(reasons[0], "id", "reasonId")
    if identity(reasons[0], receipt) is None and grouped:
        raise Unconfirmed("缺少退回意见所属版本")
    events = []
    for item in records:
        if grouped and item.get("v") != version and item.get("versionId") != version:
            continue
        identity(item, receipt)
        if "id" in item:
            require(item, "id", int)
        if "reasonId" in item and item["reasonId"] is not None:
            if require(item, "reasonId", int) != reason:
                continue
        events.append((alias(item, "kind", "k"), alias(item, "result", "r")))
    if not any(k in ("ai_qc", "manual_qc") and v == "reject" for k, v in events):
        raise Unconfirmed("该版无可核对的退回事件")
    return {"observed_version": observed,
            "ai": [r for k, r in events if k == "ai_qc"],
            "manual": [r for k, r in events if k == "manual_qc"]}


def check(archive, receipt, report, manifest, events):
    """Check the version that was actually reviewed, not a repaired candidate."""
    if receipt.get("status") != "verified":
        raise Unconfirmed("缺少已核实的签收记录")
    project = require(receipt, "projectId", int)
    for key, kind in (("case", str), ("taskId", int), ("versionId", int)):
        same(require(receipt, key, kind), require(manifest, key, kind), key)
    if "projectId" in manifest:
        same(manifest["projectId"], project, "projectId")
    reason = require(manifest, "reasonId", int)
    same(require(receipt, "size", int), archive.stat().st_size, "被审 ZIP 大小")
    same(require(receipt, "sha256"), digest(archive), "被审 ZIP 摘要")
    with ZipFile(archive) as package:
        names = [n for n in package.namelist() if PurePosixPath(n).name == "meta.json"]
        if len(names) != 1:
            raise Unconfirmed("需要恰含一份正文的单例 ZIP")
        meta = parse(package.read(names[0]))
    record = require(meta, "record_id")
    if pending_fields(meta) or meta.get("provider") == "待接收方补录":
        raise Unconfirmed("交接包待收件方补录管理信息，请使用对应的正式版本核对回执")
    if record not in (receipt["case"], "ISOPLEX_" + receipt["case"]):
        raise NotLinked("正文与签收编号不一致")
    for side in (receipt, manifest):
        if "record_id" in side:
            same(side["record_id"], record, "record_id")
    report_hash = digest(report)
    same(require(manifest["files"], report.name), report_hash, "报告摘要")
    review = review_events(events, receipt, reason)
    return {"status": "linked", "record_id": record, "projectId": project,
            "taskId": receipt["taskId"], "versionId": receipt["versionId"],
            "reasonId": reason, "zip_sha256": receipt["sha256"], "report_sha256": report_hash,
            **review, "notice": "只核对被审版本与退回材料的关联。须逐条读人工原话，不代表当前状态、质检通过或放行。"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path, help="当时被审的单例 ZIP")
    for arg in ("receipt", "report", "manifest", "events"):
        parser.add_argument("--" + arg, type=Path, required=True)
    args = parser.parse_args()
    try:
        result = check(args.archive, read_json(args.receipt), args.report,
                       read_json(args.manifest), read_json(args.events))
    except NotLinked as exc:
        result = {"status": "mismatch", "detail": str(exc)}
    except Unconfirmed as exc:
        result = {"status": "unconfirmed", "detail": str(exc)}
    except (OSError, ValueError, BadZipFile, TypeError, KeyError, AttributeError, RuntimeError) as exc:
        result = {"status": "input_error", "detail": str(exc)}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return {"linked": 0, "mismatch": 2, "unconfirmed": 3, "input_error": 1}[result["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
