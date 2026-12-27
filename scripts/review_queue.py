"""Compare saved review receipts and ownership. No ZIP access, remote calls or task mutations."""
import argparse
from collections import Counter
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re

if __package__:
    from .check_feedback import alias, identity, read_json, require, same, review_events
    from .record_format import parse, require as ensure
else:
    from check_feedback import alias, identity, read_json, require, same, review_events
    from record_format import parse, require as ensure

FORMAT = "review-queue-v1"
RETURNS = ("manual_return", "ai_return")


def timestamp(value):
    ensure(isinstance(value, str), "缺少时间")
    # Some exports use seven or nine fractional digits. Python 3.9 needs three or six.
    raw = re.sub(r"\.(\d+)(?=Z|[+-]\d\d:\d\d$)",
                 lambda m: "." + m[1][:6].ljust(6, "0"), value)
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    ensure(dt.tzinfo is not None, "时间需要包含时区")
    return dt.astimezone(timezone.utc)


def scope_index(scope, project, releases):
    if "projectId" in scope:
        same(scope["projectId"], project, "归属项目")
    timestamp(scope["checkedAt"])
    items = scope["items"]
    ensure(type(scope["owned"]) is int and isinstance(items, list)
           and scope["owned"] == len(items), "仅接受本人归属清单，核对 owned")
    index = {}
    for row in items:
        name = require(row, "folder").removeprefix("ISOPLEX_")
        ensure(row.get("mine", True) is True and row["state"] in ("active", "blocked")
               and name and name not in index, "清单含非本人、已归还或重复项")
        index[name] = row["state"]
    for file in releases:
        with file.open("rb") as stream:
            for line in stream:
                if not line.strip():
                    continue
                event = parse(line)
                if "projectId" in event:
                    same(event["projectId"], project, "退回项目")
                ensure(event["action"] == "release" and re.fullmatch(r"2[0-9]{2}", str(event["http"])),
                       "需提供已确认成功的共享池退回记录")
                index.pop(require(event, "folder").removeprefix("ISOPLEX_"), None)
    return index


def identify(data, project, case, task, version):
    for k, v in (("projectId", project), ("case", case), ("taskId", task), ("versionId", version)):
        same(require(data, k, type(v)), v, k)
    ensure(re.fullmatch("[0-9a-f]{64}", require(data, "sha256")), "摘要格式错误")
    ensure(type(data["versionNo"]) is int and data["versionNo"] >= 0, "版本序号无效")


def receipt_chain(folder, project, row, old):
    """Resolve known local names only. Never open a path supplied by a platform row."""
    case, task = row["case"], row["taskId"]
    version = require(row, "versionId", int)
    number = row["versionNo"]
    ensure(type(number) is int and number >= 0, "版本序号无效")
    ensure(re.fullmatch(r"[\w-][\w.-]*", case) and not case.endswith(".")
           and not Path(case).is_reserved(), "编号格式无效")

    def load(path):
        path = (folder / path).resolve()
        ensure(path.is_relative_to(folder), "签收路径越界")
        return read_json(path)

    child = None
    lineage = {}
    while number >= 0:
        ensure(version not in lineage, "复提链成环")
        directory = Path("版本链") / case / str(version) if number else Path(case)
        receipt = load(directory / "回执.json" if number else case + ".json")
        identify(receipt, project, case, task, version)
        identity(receipt, receipt)
        ensure(receipt["status"] == "verified" and receipt["versionNo"] == number, "签收未核实")
        issued = timestamp(receipt["submittedAt"])
        lineage[version] = receipt["sha256"]
        if child is None:
            head = receipt
            for key in ("sha256", "size", "versionId", "baselineVersion", "baselineHash"):
                same(row.get(key), receipt.get(key), key)
            require(receipt, "size", int)
            ensure(timestamp(row["submittedAt"]) == issued, "签收时间不一致")
        else:
            same(child["baselineHash"], receipt["sha256"], "上版摘要")
            qc = load(directory / "质检.json")
            ensure(qc["match"] is True and qc["state"] == "pending_rework", "上版退回未核实")
            same(qc["versionNo"], number, "上版序号")
            review_events(qc, receipt, require(child, "reasonId", int))
            event_id = require(child, "returnEvent", int)
            matches = [e for e in qc["qcRecords"] if e.get("id") == event_id]
            ensure(len(matches) == 1, "无法唯一定位上版退回事件")
            event = matches[0]
            same(require(event, "id", int), event_id, "退回事件")
            if event.get("reasonId") is not None:
                same(event["reasonId"], child["reasonId"], "上版事件的意见编号")
            ensure(event["k"] == child["returnKind"] and event["k"] in ("manual_qc", "ai_qc")
                   and event["r"] == "reject" and issued <= timestamp(event["at"])
                   <= timestamp(child["submittedAt"]), "上版退回事件不匹配")
            if old and version == old["versionId"]:
                for key in ("ai", "manual"):
                    if old[key]:
                        records = [e for e in qc["qcRecords"] if e["k"] == key + "_qc"]
                        ensure(any(e["id"] == old[key]["id"] and e["r"] == old[key]["r"]
                                   and timestamp(e["at"]) == timestamp(old[key]["at"]) for e in records),
                               "上版裁决与上次核实记录不一致")
                if old["status"] in RETURNS:
                    kind = "manual" if old["status"] == "manual_return" else "ai"
                    same(child["returnKind"], kind + "_qc", "上版退回类型")
                    same(event_id, old[kind]["id"], "上版退回事件")
                    if old["reasons"]:
                        ensure(child["reasonId"] in dict(old["reasons"]), "退回意见与基线不符")
        if number:
            version = require(receipt, "baselineVersion", int)
        else:
            ensure(receipt.get("baselineVersion") is None and receipt.get("baselineHash") is None,
                   "首交存在上版指针")
        number -= 1
        child = receipt
    return head, lineage


def phase(row, receipt, key):
    events = row[key]
    ensure(isinstance(events, list), "裁决列表格式错误")
    unique = {}
    for event in events:
        identity(event, receipt)
        if "versionNo" in event:
            same(event["versionNo"], receipt["versionNo"], "事件版本序号")
        ensure(alias(event, "k", "kind") == key + "_qc", "裁决类型错配")
        eid = require(event, "id", int)
        at = timestamp(event["at"])
        ensure(timestamp(row["submittedAt"]) <= at <= timestamp(row["checkedAt"]), "事件时间倒序")
        value = {"id": eid, "r": alias(event, "r", "result"), "at": at.isoformat()}
        require(value, "r")
        ensure(eid not in unique or value == unique[eid], "同一事件内容冲突")
        unique[eid] = value
    ensure(len({e["r"] for e in unique.values()}) <= 1, "同版有矛盾裁决")
    return max(unique.values(), key=lambda e: (e["at"], e["id"]), default=None)


def verdict(state, ai, manual):
    if not ai and not manual and state in ("pending_ai_review", "ai_reviewing"):
        return "awaiting_ai"
    if ai and ai["r"] == "reject" and not manual and state == "pending_rework":
        return "ai_return"
    if ai and ai["r"] in ("pass", "to_manual"):
        if not manual and state in ("pending_review", "reviewing", "manual_reviewing"):
            return "awaiting_manual"
        if manual and ai["at"] <= manual["at"]:
            if manual["r"] == "reject" and state == "pending_rework":
                return "manual_return"
            if manual["r"] in ("pass", "approve", "approved") and state == "completed":
                return "completed"
    raise ValueError("状态与同版事件不一致或信息不足")


def decision(row, project, folder, old, end):
    case = row["case"]
    checked = timestamp(row["checkedAt"])
    ensure(timestamp(row["submittedAt"]) <= checked <= end, "回读时间异常")
    receipt, chain = receipt_chain(folder, project, row, old)
    identity(row, receipt)
    ai, manual = (phase(row, receipt, k) for k in ("ai", "manual"))
    status = verdict(row["state"], ai, manual)
    reasons = {}
    if status in RETURNS:
        for item in row.get("reasons", []):
            identity(item, receipt)
            if "versionNo" in item:
                same(item["versionNo"], receipt["versionNo"], "意见版本序号")
            alias(item, "id", "reasonId")
            key = require(item, "id", int)
            ensure(key not in reasons, "意见 ID 重复")
            reasons[key] = sha256(item.get("text", "").encode("utf-8")).hexdigest()
    result = dict(case=case, taskId=row["taskId"], versionId=row["versionId"],
                  sha256=receipt["sha256"], checkedAt=checked.isoformat(), status=status,
                  ai=ai, manual=manual, reasons=sorted([[k, h] for k, h in reasons.items()]))
    if old:
        same(old["case"], case, "原任务编号")
        ensure(timestamp(old["checkedAt"]) <= checked, "回执时间倒退")
        same(chain.get(old["versionId"]), old["sha256"], "上次签收版本或摘要")
        if old["versionId"] == result["versionId"]:
            for key in ("ai", "manual"):
                if old[key]:
                    same(result[key], old[key], "同版已知裁决 " + key)
            ensure(dict(old["reasons"]).keys() <= reasons.keys(), "同版历史意见缺失，先核对回执")
    return result


def index_by_task(rows):
    ensure(isinstance(rows, list), "缺少任务列表")
    index, cases = {}, set()
    for row in rows:
        task = require(row, "taskId", int)
        case = require(row, "case").removeprefix("ISOPLEX_")
        ensure(case not in cases, "同一编号关联多个任务，先确认归属")
        cases.add(case)
        ensure(task not in index, "同一任务重复出现，请先确认当前版本")
        index[task] = row
    return index


def summarize(snapshot, scope, folder, previous=None, releases=()):
    project = require(snapshot, "projectId", int)
    end = timestamp(snapshot["end"])
    current = index_by_task(snapshot["rows"])
    owned = scope_index(scope, project, releases)
    old, start = {}, None
    if previous is not None:
        same(previous["projectId"], project, "基线项目")
        ensure(previous["format"] == FORMAT and type(previous["confirmed"]) is bool, "基线格式不匹配")
        start = timestamp(previous["end"])
        ensure(start <= end and timestamp(previous["scopeAt"]) <= timestamp(scope["checkedAt"]),
               "归属或回执快照倒退")
        old = index_by_task(previous["rows"])
        ensure(old.keys() <= current.keys(), "快照漏掉已知任务，先核全量回执")
    folder = Path(folder).resolve(strict=True)
    rows, changes, completed, late, problems = [], [], [], [], []
    for task, item in current.items():
        prior = old.get(task)
        name = require(item, "case")
        if prior and prior["status"] == "unconfirmed":
            same(prior["case"], name, "上次待核任务编号")
            prior = prior["lastVerified"]
        # Match the complete case key, never a substring or similarly named file.
        assignment = owned.get(name.removeprefix("ISOPLEX_"), "outside")
        try:
            result = decision(item, project, folder, prior, end)
        except (KeyError, TypeError, AttributeError, ValueError, OSError, RuntimeError, OverflowError) as exc:
            # Quarantine a bad row, never emit paths, report text or missing identifiers as approvals.
            reason = str(exc) if isinstance(exc, ValueError) and not isinstance(exc, json.JSONDecodeError) else type(exc).__name__
            problems.append(dict(case=name, taskId=task, reason=reason))
            result = dict(case=name, taskId=task, status="unconfirmed", lastVerified=prior)
        result["assignment"] = assignment
        result["everCompleted"] = bool(prior and prior["everCompleted"]) or result["status"] == "completed"
        rows.append(result)
        if start is None or result["status"] == "unconfirmed":
            continue
        if not prior or any(prior[k] != result[k] for k in ("versionId", "ai", "manual", "reasons", "status")):
            changes.append(task)
        if result["status"] == "completed" and not (prior and prior["everCompleted"]):
            if start < timestamp(result["manual"]["at"]) <= end:
                completed.append(task)
            else:
                late.append(task)
    rows.sort(key=lambda r: r["taskId"])
    mine = [r for r in rows if r["assignment"] != "outside"]
    review = [r for r in mine if r["status"] in RETURNS]
    review.sort(key=lambda r: RETURNS.index(r["status"]))
    delta = set(changes)
    return dict(format=FORMAT, projectId=project, end=end.isoformat(), scopeAt=scope["checkedAt"],
                confirmed=not problems, problems=problems, initial=start is None,
                allCounts=dict(Counter(r["status"] for r in rows)),
                ownedCounts=dict(Counter(r["status"] for r in mine)),
                outside=len(rows)-len(mine), changedTasks=sorted(changes),
                newManualCompletions=sorted(completed) if start else None,
                lateManualCompletions=sorted(late) if start else None,
                fromExclusive=start.isoformat() if start else None,
                activeReturns=[r["taskId"] for r in review if r["assignment"] == "active"],
                heldReturns=[r["taskId"] for r in review if r["assignment"] == "blocked"],
                changedOwnedReturns=[r["taskId"] for r in review if r["taskId"] in delta],
                rows=rows)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("snapshot", type=Path, help="本项目同范围的最新平台状态 JSON")
    p.add_argument("--scope", type=Path, required=True, help="本人当前归属快照")
    p.add_argument("--receipts", type=Path, help="已核签收目录，默认与状态快照同目录")
    p.add_argument("--previous", type=Path, help="同范围上次输出，逐单比对最近已核实状态")
    p.add_argument("--released", type=Path, action="append", default=[], help="本轮已确认退回的 JSONL，可重复")
    p.add_argument("--out", required=True, type=Path, help="新的包外 JSON 文件，不覆盖")
    args = p.parse_args()
    try:
        report = summarize(read_json(args.snapshot), read_json(args.scope),
                           args.receipts or args.snapshot.parent,
                           read_json(args.previous) if args.previous else None, args.released)
        with args.out.open("x", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
            f.write("\n")
    except (OSError, ValueError, KeyError, AttributeError, TypeError, RuntimeError, OverflowError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps({k: v for k, v in report.items() if k != "rows"}, ensure_ascii=False))
    return 0 if report["confirmed"] else 3


if __name__ == "__main__":
    raise SystemExit(main())
