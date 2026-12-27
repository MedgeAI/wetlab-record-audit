"""Opt-in local QC of a single ZIP. Never repacks, uploads or signs off."""
import argparse
import json
from pathlib import Path
from zipfile import BadZipFile

if __package__:
    from .record_format import parse, require
    from .review_sheet import reconcile, template
    from .start import digest, encode
    from .verify_case_zip import verify
else:
    from record_format import parse, require
    from review_sheet import reconcile, template
    from start import digest, encode
    from verify_case_zip import verify


def inspect(archive, *, review=None, feedback=None):
    context = {}
    before = archive.stat()
    with archive.open("rb") as stream:
        fingerprint = digest(stream)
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
    result = {"mode": "strict", "record_id": meta["record_id"], "zip_sha256": fingerprint,
              "feedback_sha256": sheet["feedback_sha256"], "submitted": False,
              "checks": checks, "fields": len(sheet["decisions"]), "source_requests": requests,
              "notice": "本地复核，原件归属、完整性和独立性须据实判定。未放行、未提交。"}
    issues = []
    if checks["步骤数"] < 3:
        issues.append("列出的步骤不足三步，先核实际执行，不拆步凑数")
    if not checks["被引用文件数"]:
        issues.append("缺少引用附件")
    if checks["未引用附件"]:
        issues.append("包内有未引用附件，先核范围")
    if review is not None:
        result.update(reconcile(parse(review.read_bytes()), sheet, meta, context["notes"]))
        issues.extend(result["issues"])
    else:
        result.update(status="needs_evidence_review" if requests else "needs_review", score=None)
    if issues:
        result.update(status="hold", issues=issues)
        if review is None or checks["步骤数"] < 3 or checks["未引用附件"] or not checks["被引用文件数"]:
            result["score"] = None
    return result, sheet


def run(archive, out, *, review=None, feedback=None):
    require(not out.exists(), "请使用新的包外目录")
    result, sheet = inspect(archive, review=review, feedback=feedback)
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
    args = parser.parse_args()
    try:
        result = run(args.archive, args.out, review=args.review, feedback=args.feedback)
    except (ValueError, TypeError, OSError, BadZipFile, RuntimeError, KeyError) as exc:
        print(json.dumps({"status": "check_error", "score": None, "detail": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps({k: v for k, v in result.items() if k != "checks"}, ensure_ascii=False))
    return {"review_complete": 0, "hold": 1, "needs_review": 3, "needs_evidence_review": 3}[result["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
