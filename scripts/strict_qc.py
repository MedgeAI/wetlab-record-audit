"""Opt-in local QC of a single ZIP. Never repacks, uploads or signs off."""
import argparse
import hashlib
import json
import re
import sqlite3
from pathlib import Path
from zipfile import BadZipFile

if __package__:
    from . import review_focus, final_acceptance
    from .record_format import parse, pending_fields, require, text, portable
    from .review_sheet import blank, reconcile, template
    from .start import digest, encode
    from .verify_case_zip import verify
else:
    import review_focus, final_acceptance
    from record_format import parse, pending_fields, require, text, portable
    from review_sheet import blank, reconcile, template
    from start import digest, encode
    from verify_case_zip import verify


LEGACY_PENDING_KEY = "pending_admin"
LEGACY_PROVIDER = "待接收方补录"


def missing_metadata(record):
    missing = pending_fields(record)
    if record.get("provider") == LEGACY_PROVIDER and "provider" not in missing:
        missing.append("provider")
    return missing


def ledger_pending(ledger):
    return ledger.get("pending_fields", ledger.get(LEGACY_PENDING_KEY, []))


def bind_handoff(ledger, raw, context, sheet=None):
    """Reuse the verifier's hashes, never open source paths or prefill review decisions."""
    meta, members = context["meta"], context["members"]
    require(ledger.get("record_id") == meta["record_id"], "交接编号不匹配")
    require(ledger_pending(ledger) == missing_metadata(meta), "待补管理字段与正文不符")
    require(type(ledger.get("steps")) is int and ledger["steps"] == len(meta["steps"]), "交接步数不匹配")
    rows = ledger.get("attachments")
    require(isinstance(rows, list) and len(rows) == len(members), "交接附件数量不符")
    paths, sources = set(), set()
    for item in rows:
        require(isinstance(item, dict) and text(item.get("path")) and text(item.get("source")),
                "交接路径无效")
        path, source = item["path"], item["source"]
        portable(source)
        require(path not in paths and source not in sources, "交接清单路径重复")
        require(path in members and item.get("sha256") == members[path], "交接附件路径或摘要不符")
        paths.add(path)
        sources.add(source)
        if sheet is not None:
            sheet["attachment_review"][path]["handoff_source"] = source
    excluded = ledger.get("excluded", {})
    require(isinstance(excluded, dict) and not (sources & excluded.keys())
            and all(text(v) for v in excluded.values()), "交接排除项异常")
    gaps = ledger.get("known_gaps", [])
    require(isinstance(gaps, list) and all(text(gap) for gap in gaps), "交接缺口格式无效")
    fingerprint = hashlib.sha256(raw).hexdigest()
    if sheet is not None:
        for i, gap in enumerate(gaps, 1):
            sheet["evidence_review"][f"handoff:{i}"] = blank(prompt={"quote": gap})
        sheet["handoff_sha256"] = fingerprint
    return {"sha256": fingerprint, "attachments": len(paths),
            "excluded": len(excluded), "known_gaps": len(gaps)}


def scope_hints(meta):
    """Read-order hints only. Do not promote a supplier's prose to a decision."""
    body = "\n".join([meta["title"], meta["objective"], meta["conclusion"], meta["design"]["summary"],
                      *(v for s in meta["steps"] for v in s.values() if isinstance(v, str))])
    hints = []
    if re.search(r"同(?:一)?序列[^。；\n]{0,16}共用|同一编号分别配制[^。；\n]{0,18}和"
                 r"|(?:两册|配套样品)[^。；\n]{0,32}对应第[0-9一二三四五六七八九十]+行"
                 r"|按单一样品行|本组供试液单独制备", body):
        hints.append({"code": "batch_boundary", "question": "是否只取同批的一行？核共用项、配对记录和完整结果范围。"})
    if re.search(r"超声(?:处理)?[，,、。 ]*(?:取出)?(?:放冷|自然冷却).{0,14}(稀释|刻度|定容)", body):
        hints.append({"code": "page_amendment", "question": "核对该行、手写改注和页末补记，确认是否沿用了划去的印刷内容。"})
    return hints


def inspect(archive, *, review=None, feedback=None, profile=None, handoff=None, intake=False, final_index=None):
    require(profile in (None, "bio"), "不支持的复核类型")
    context = {"intake": intake}
    before = archive.stat()
    with archive.open("rb") as stream:
        fingerprint = digest(stream)
        if handoff is not None:
            raw = handoff.read_bytes()
            ledger = parse(raw)
            require(isinstance(ledger, dict) and ledger.get("mode") == "schema"
                    and ledger.get("status") == "schema_ready", "请使用已标准化的交接清单")
            require(ledger.get("sha256") == fingerprint, "交接清单与 ZIP 摘要不符")
        stream.seek(0)
        checks = verify(stream, context=context)
    after = archive.stat()
    require((before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns),
            "核对期间输入发生变化")
    meta = context["meta"]
    sheet = template(meta, fingerprint, context["members"], checks,
                     feedback.read_bytes() if feedback is not None else None)
    requests = [key for key, item in sheet["evidence_review"].items()
                if key.startswith("feedback:") and item["prompt"]["check_source"]]
    result = {"mode": "strict", "review_scope": "unipat" if final_index is not None else "single_case",
              "record_id": meta["record_id"], "zip_sha256": fingerprint,
              "feedback_sha256": sheet["feedback_sha256"], "submitted": False,
              "checks": checks, "fields": len(sheet["decisions"]), "source_requests": requests,
              "notice": "本地复核，原件归属、完整性和独立性须据实判定。未放行、未提交。"}
    if final_index is None:
        result["notice"] += " 未提供终检索引，只核本题，不含全量终检。"
    focus = review_focus.build(sheet, checks)
    if focus:
        result["review_focus"] = focus
    if handoff is not None:
        result["handoff"] = bind_handoff(ledger, raw, context, sheet)
    if final_index is not None:
        report = final_acceptance.match(archive, final_index)
        require(report["code"] == meta["record_id"], "版本编号变化")
        with archive.open("rb") as stream:
            require(final_acceptance.hash_stream(stream) == fingerprint, "核对期间文件已变更")
        for key, value in final_acceptance.prompts(report).items():
            sheet["evidence_review"][key] = blank(prompt=value)
        result["final_check"] = report
    if intake:
        result["preflight"] = context["preflight"]
        result["scope_hints"] = scope_hints(meta)
    issues = []
    if checks["步骤数"] < 3:
        issues.append("列出的步骤不足三步，先核实际执行，不拆步凑数")
    if not checks["被引用文件数"]:
        issues.append("缺少引用附件")
    if checks["未引用附件"]:
        issues.append("包内有未引用附件，先核范围")
    if final_index is not None:
        issues.extend(report["blocks"])
    reviewed = None
    if review is not None:
        reviewed = parse(review.read_bytes())
        result.update(reconcile(reviewed, sheet, meta, context["notes"]))
        if "bio_review" in reviewed:
            profile = "bio"
        issues.extend(result["issues"])
        if final_index is not None:
            issues.extend(final_acceptance.evidence_errors(reviewed["evidence_review"],
                          [Path(n).name for n in context["members"]]))
    else:
        result.update(status="needs_evidence_review" if requests else "needs_review", score=None)
    if issues:
        result.update(status="hold", issues=issues)
        if review is None or checks["步骤数"] < 3 or checks["未引用附件"] or not checks["被引用文件数"]:
            result["score"] = None
    if profile == "bio":
        if __package__:
            from . import bio_profile
        else:
            import bio_profile
        bio_profile.apply(meta, sheet, result, reviewed)
    pending = missing_metadata(meta)
    if pending:
        result["pending_fields"] = pending
        result["notice"] = "内容可继续核对。由收件人补全管理信息后，再核对正式版本。"
        if result["status"] == "review_complete":
            result["status"] = "needs_admin"
    return result, sheet


def run(archive, out, *, review=None, feedback=None, profile=None, handoff=None, final_index=None):
    require(not out.exists(), "请使用新的包外目录")
    result, sheet = inspect(archive, review=review, feedback=feedback, profile=profile, handoff=handoff, final_index=final_index)
    out.mkdir(parents=True, mode=0o700)
    if review is None:
        (out / "review.json").write_bytes(encode(sheet))
    (out / "result.json").write_bytes(encode(result))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path, help="要审查的单例 ZIP")
    parser.add_argument("--out", type=Path, required=True, help="新建包外目录")
    parser.add_argument("--feedback", type=Path, help="本例已核实的意见原文，UTF-8，每个问题一行")
    parser.add_argument("--review", type=Path, help="据原件填写好的同版独立复核底稿")
    parser.add_argument("--profile", choices=["bio"], help="可选 BIO 专项，先审独立事件，再核正文覆盖")
    parser.add_argument("--handoff", type=Path, help="可选，同版包外交接清单 handoff.json")
    parser.add_argument("--final-index", type=Path, help="UniPat 终检的历史和本批索引")
    args = parser.parse_args()
    try:
        result = run(args.archive, args.out, review=args.review, feedback=args.feedback,
                     profile=args.profile, handoff=args.handoff, final_index=args.final_index)
    except (ValueError, TypeError, OSError, BadZipFile, RuntimeError, KeyError, sqlite3.Error) as exc:
        print(json.dumps({"status": "check_error", "score": None, "detail": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps({k: v for k, v in result.items() if k != "checks"}, ensure_ascii=False))
    return {"review_complete": 0, "hold": 1, "needs_review": 3, "needs_evidence_review": 3,
            "needs_admin": 3}[result["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
