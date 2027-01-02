"""Inspect independent frozen archives once and index shared evidence for the reviewer."""
import argparse
from collections import defaultdict
import json
from pathlib import Path
import zlib
from zipfile import BadZipFile

if __package__:
    from . import review_focus, strict_qc
    from .start import encode, regular
    from .record_format import require
else:
    import review_focus, strict_qc
    from start import encode, regular
    from record_format import require


def reading_order(item, result, sheet):
    """Keep explicit feedback and heuristic suggestions distinguishable."""
    requirements = []
    for key, row in sheet["evidence_review"].items():
        if not key.startswith("feedback:"):
            continue
        prompt = row["prompt"]
        if review_focus.scope_question(prompt["quote"]):
            requirements.append(key)
    item["scope_feedback"] = requirements
    focus = result.get("review_focus", [])
    if focus:
        item["review_focus"] = focus
        if focus[0]["code"] == "specialist":
            item["scope_feedback"] = []
        start_at = review_focus.first_read(focus)
        if start_at:
            return start_at
    if item["source_requests"]:
        return "evidence_review"
    if requirements:
        return "scope_review"
    if item["feedback_sha256"] is not None or item["known_gaps"]:
        return "explicit_review"
    if any(f["code"] == "primary_source" for f in focus):
        return "evidence_review"
    if any(h["code"] in ("batch_boundary", "shared_scope", "outcome_only") for h in item["hints"]):
        return "scope_review"
    if any(f["code"] == "transcription" for f in focus):
        return "evidence_review"
    if any(f["code"] == "missing_result" for f in focus):
        return "body_review"
    return result.get("bio_profile", {}).get("priority", "standard_review")


def run(archives, out, *, profile=None, feedback=None, compare_pages=False, final_index=None):
    require(archives and not out.exists(), "请提供交接包和新的包外目录")
    require(feedback is None or len(archives) == 1, "有本例意见时须逐例绑定，不能在批内共用")
    out.mkdir(parents=True, mode=0o700)
    results, evidence, ids = [], defaultdict(list), defaultdict(list)
    page_inputs = []
    for i, archive in enumerate(archives, 1):
        slot = f"{i:03}"
        item = {"slot": slot, "file": archive.name}
        results.append(item)
        try:
            regular(archive)
            ledger = archive.parent / "handoff.json"
            if ledger.exists() or ledger.is_symlink():
                regular(ledger)
            else:
                ledger = None
            result, sheet = strict_qc.inspect(archive, handoff=ledger, feedback=feedback,
                                              profile=profile, intake=True, final_index=final_index)
            home = out / slot
            home.mkdir()
            (home / "review.json").write_bytes(encode(sheet))
            (home / "result.json").write_bytes(encode(result))
        except (ValueError, TypeError, KeyError, OSError, BadZipFile, RuntimeError, EOFError,
                zlib.error) as exc:
            item.update(status="check_error", detail=str(exc))
            continue
        for field in ("review_scope", "record_id", "zip_sha256", "status", "feedback_sha256", "source_requests"):
            item[field] = result[field]
        item["handoff_sha256"] = sheet.get("handoff_sha256")
        if result.get("pending_fields"):
            item["pending_fields"] = result["pending_fields"]
        item["hints"] = result["scope_hints"] + result["preflight"]["signals"]
        item["known_gaps"] = result.get("handoff", {}).get("known_gaps", 0)
        item["first_read"] = reading_order(item, result, sheet)
        if final_index is not None:
            report = result["final_check"]
            item["final_signals"] = sorted({s["kind"] for s in report["signals"]})
            if report["signals"] and item["first_read"] == "standard_review":
                item["first_read"] = "evidence_review"
        code = item["record_id"]
        ids[code.removeprefix("ISOPLEX_") or code].append(slot)
        if compare_pages:
            page_inputs.append((slot, archive, {k: v["zip_member_sha256"]
                                               for k, v in sheet["attachment_review"].items()}))
        for path, att in sheet["attachment_review"].items():
            evidence[att["zip_member_sha256"]].append({"slot": slot, "path": path})
    shared = [{"sha256": sha, "locations": locs}
              for sha, locs in sorted(evidence.items()) if len(locs) > 1]
    peers = {loc["slot"] for group in shared for loc in group["locations"]}
    peers.update(slot for slots in ids.values() if len(slots) > 1 for slot in slots)
    if compare_pages:
        if __package__:
            from . import page_index
        else:
            import page_index
        page_report = page_index.compare(page_inputs)
        peers.update(loc["slot"] for group in page_report["matches"] for loc in group["locations"])
    for item in results:
        if item["slot"] in peers and item["first_read"] in ("standard_review", "body_review"):
            item["first_read"] = "scope_review"
    queue = {
        "submitted": False, "items": results,
        "repeated_ids": {k: v for k, v in ids.items() if len(v) > 1},
        "shared_bytes": shared,
        "notice": "先判同号、同源和补件要求。相同字节不自动合并，不同字节不证明来源独立。未放行或提交。"
    }
    if compare_pages:
        queue["visible_pages"] = page_report
    (out / "queue.json").write_bytes(encode(queue))
    return queue


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archives", type=Path, nargs="+", help="各包单独一目录，有同级 handoff.json 时自动核对")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--profile", choices=["bio"])
    parser.add_argument("--final-index", type=Path, help="同版终检索引")
    parser.add_argument("--compare-pages", action="store_true", help="按需比对不同 PDF 的可见页，需 PyMuPDF")
    parser.add_argument("--feedback", type=Path, help="已核实的单例意见，仅适用单个 ZIP")
    args = parser.parse_args()
    try:
        queue = run(args.archives, args.out, profile=args.profile, feedback=args.feedback,
                    compare_pages=args.compare_pages, final_index=args.final_index)
    except (OSError, ValueError) as exc:
        print(json.dumps({"status": "check_error", "detail": str(exc)}, ensure_ascii=False))
        return 2
    counts = defaultdict(int)
    for row in queue["items"]:
        counts[row["status"]] += 1
    print(json.dumps({"counts": counts, "shared_groups": len(queue["shared_bytes"]),
                      "pages_skipped": len(queue.get("visible_pages", {}).get("skipped", [])),
                      "repeated_ids": len(queue["repeated_ids"]), "submitted": False}, ensure_ascii=False))
    return 2 if counts["check_error"] else 1 if counts["hold"] else 3


if __name__ == "__main__":
    raise SystemExit(main())
