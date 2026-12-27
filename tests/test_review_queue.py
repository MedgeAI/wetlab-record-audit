"""Administrative receipts only. No real archives, accounts or projects."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import subprocess
import sys
import unittest

from scripts import review_queue as q


def at(minutes):
    return (datetime(2025, 1, 1, tzinfo=timezone.utc) + timedelta(minutes=minutes)).isoformat()


def event(n, outcome, minute, kind="ai_qc"):
    return dict(id=n, k=kind, r=outcome, at=at(minute))


class QueueTests(unittest.TestCase):
    def save(self, name, value):
        path = self.home / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(json.dumps(value), encoding="utf-8")
        return path

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.scope = dict(
            projectId=1,
            checkedAt=at(10),
            owned=2,
            items=[dict(folder="ISOPLEX_A", state="active"), dict(folder="B", state="blocked")],
        )
        self.snapshot = dict(projectId=1, end=at(12), rows=[])
        for task, case in enumerate(("A", "B", "C"), 1):
            receipt = dict(
                case=case,
                projectId=1,
                taskId=task,
                versionId=task + 10,
                versionNo=0,
                submittedAt=at(0),
                size=30,
                sha256=str(task) * 64,
                status="verified",
            )
            self.save(case + ".json", receipt)
            self.snapshot["rows"].append(
                dict(
                    receipt,
                    checkedAt=at(10),
                    state="pending_rework",
                    ai=[event(task, "reject", 2)],
                    manual=[],
                    reasons=[dict(id=task, versionId=task + 10, text="private note")],
                )
            )
        self.a, self.b, self.c = self.snapshot["rows"]
        self.a.update(ai=[event(1, "to_manual", 2)], state="pending_review", reasons=[])

    def run_queue(self, prev=None):
        return q.summarize(self.snapshot, self.scope, self.home, prev)

    def test_separate_ownership_from_platform_and_do_not_repeat(self):
        base = self.run_queue()
        self.assertIsNone(base["newManualCompletions"])
        self.assertEqual(base["allCounts"], {"ai_return": 2, "awaiting_manual": 1})
        self.assertEqual(base["ownedCounts"], {"ai_return": 1, "awaiting_manual": 1})
        self.assertEqual(base["activeReturns"], [])
        self.assertEqual(base["heldReturns"], [2])
        self.assertNotIn("private note", json.dumps(base))
        self.scope.update(items=self.scope["items"][:1], owned=1)
        self.snapshot["end"] = at(20)
        self.a["checkedAt"] = at(18)
        new = self.run_queue(base)
        self.assertEqual((new["outside"], new["changedTasks"], new["heldReturns"]), (2, [], []))
        self.assertEqual(new["newManualCompletions"], [])

    def test_manual_done_late_and_on_time(self):
        base = self.run_queue()
        self.snapshot["end"] = at(20)
        for minute, expected, late in [(11, [], [1]), (12, [], [1]), (16, [1], [])]:
            self.a.update(
                checkedAt=at(20), manual=[event(8, "approve", minute, "manual_qc")], state="completed"
            )
            new = self.run_queue(base)
            self.assertEqual(new["newManualCompletions"], expected)
            self.assertEqual(new["lateManualCompletions"], late)
            self.assertEqual(new["changedTasks"], [1])
            again = self.run_queue(new)
            self.assertEqual((again["newManualCompletions"], again["lateManualCompletions"]), ([], []))

    def test_manual_return_and_changed_reason(self):
        base = self.run_queue()
        self.snapshot["end"] = at(20)
        self.a.update(
            checkedAt=at(20),
            manual=[event(8, "reject", 15, "manual_qc")],
            state="pending_rework",
            reasons=[dict(id=5, text="original")],
        )
        new = self.run_queue(base)
        self.assertEqual(new["ownedCounts"]["manual_return"], 1)
        self.assertEqual(new["changedOwnedReturns"], [1])
        self.assertEqual(new["activeReturns"], [1])
        self.a["reasons"][0]["text"] = "updated"
        self.assertEqual(self.run_queue(new)["changedOwnedReturns"], [1])
        self.a["reasons"] = []
        partial = self.run_queue(new)
        self.assertFalse(partial["confirmed"])
        self.assertEqual(partial["changedOwnedReturns"], [])

    def test_closed_without_matching_receipt_is_not_a_success(self):
        self.a["state"] = "completed"
        for version in (11, None):
            self.a["versionId"] = version
            partial = self.run_queue()
            self.assertFalse(partial["confirmed"])
            self.assertNotIn("completed", partial["allCounts"])
            self.assertEqual(partial["heldReturns"], [2])
            again = self.run_queue(partial)
            self.assertFalse(again["confirmed"])
            self.assertEqual(again["changedOwnedReturns"], [])

    def test_one_missing_receipt_does_not_requeue_its_neighbors(self):
        base = self.run_queue()
        self.snapshot["end"] = at(20)
        self.a.update(checkedAt=at(20), manual=[event(8, "approve", 15, "manual_qc")], state="completed")
        self.b["sha256"] = "0" * 64
        partial = self.run_queue(base)
        self.assertFalse(partial["confirmed"])
        self.assertEqual(partial["newManualCompletions"], [1])
        again = self.run_queue(partial)
        self.assertEqual(again["newManualCompletions"], [])
        self.assertEqual(again["rows"][1]["lastVerified"], base["rows"][1])
        self.b["sha256"] = "2" * 64
        restored = self.run_queue(again)
        self.assertTrue(restored["confirmed"])
        self.assertEqual(restored["changedOwnedReturns"], [])
        self.assertEqual(restored["newManualCompletions"], [])

    def test_mismatch_only_quarantines_affected_task(self):
        original = deepcopy(self.b)
        for patch in (
            dict(sha256="0" * 64),
            dict(versionId=19),
            dict(size=True),
            dict(taskId=20),
            dict(projectId=True),
            dict(ai=[dict(event(2, "reject", 2), v=12, versionId=13)]),
            dict(ai=[dict(event(2, "reject", 2), taskId=1)]),
            dict(reasons=[dict(id=2, versionNo=1)]),
            dict(ai=[event(2, "reject", 2), event(3, "pass", 5)]),
            dict(checkedAt=at(1)),
        ):
            with self.subTest(patch=patch):
                self.snapshot["rows"][1] = dict(original, **patch)
                result = self.run_queue()
                self.assertEqual(
                    result["allCounts"], {"awaiting_manual": 1, "unconfirmed": 1, "ai_return": 1}
                )
                self.assertFalse(result["heldReturns"])

    def test_stale_incomplete_duplicate_or_wrong_scope(self):
        base = self.run_queue()
        for partial in (
            dict(projectId=4),
            dict(end=at(11)),
            dict(rows=[self.a, self.b]),
            dict(rows=[self.a, self.b, self.c, self.b]),
        ):
            with self.assertRaises(ValueError):
                q.summarize(dict(self.snapshot, **partial), self.scope, self.home, base)
        for wrong in (
            dict(owned=3),
            dict(checkedAt=at(5)),
            dict(projectId=5),
            dict(owned=1, items=[dict(folder="B", state="active", mine=False)]),
        ):
            with self.assertRaises(ValueError):
                q.summarize(self.snapshot, dict(self.scope, **wrong), self.home, base)
        self.a["checkedAt"] = at(5)
        self.assertFalse(self.run_queue(base)["confirmed"])

    def retry(self):
        self.old_qc = dict(self.b, match=True, qcRecords=self.b["ai"])
        self.save("B/质检.json", self.old_qc)
        self.child = dict(
            case="B",
            projectId=1,
            taskId=2,
            versionId=25,
            versionNo=1,
            size=40,
            sha256="a" * 64,
            status="verified",
            submittedAt=at(14),
            baselineVersion=12,
            baselineHash=self.b["sha256"],
            reasonId=2,
            returnKind="ai_qc",
            returnEvent=2,
        )
        self.save("版本链/B/25/回执.json", self.child)
        self.b.update(
            self.child, state="pending_review", checkedAt=at(20), ai=[event(9, "to_manual", 17)], reasons=[]
        )
        self.snapshot["end"] = at(20)

    def test_retry_is_a_new_version_of_one_task(self):
        base = self.run_queue()
        self.retry()
        updated = self.run_queue(base)
        self.assertEqual((updated["changedTasks"], updated["changedOwnedReturns"]), ([2], []))
        self.assertEqual(updated["ownedCounts"], {"awaiting_manual": 2})
        self.assertEqual(len(updated["rows"]), 3)
        for patch in (
            dict(returnEvent=66),
            dict(reasonId=88),
            dict(returnKind="manual_qc"),
            dict(baselineHash="b" * 64),
            dict(baselineVersion=25),
        ):
            self.save("版本链/B/25/回执.json", dict(self.child, **patch))
            self.assertFalse(self.run_queue(base)["confirmed"])

    def test_retry_cannot_replace_prior_verified_event(self):
        self.b.update(ai=[event(9, "to_manual", 2)], manual=[event(10, "reject", 5, "manual_qc")])
        base = self.run_queue()
        self.b.update(ai=[event(2, "reject", 2)], manual=[])
        self.retry()
        self.assertFalse(self.run_queue(base)["confirmed"])

    def test_release_supersedes_stale_board_without_erasing_history(self):
        release = self.save("released.jsonl", dict(folder="ISOPLEX_B", action="release", http="200"))
        out = q.summarize(self.snapshot, self.scope, self.home, releases=[release])
        self.assertEqual(out["heldReturns"], [])
        self.assertEqual(out["outside"], 2)
        self.assertEqual(out["allCounts"]["ai_return"], 2)
        self.save("released.jsonl", dict(folder="B", action="release", http=500))
        with self.assertRaises(ValueError):
            q.summarize(self.snapshot, self.scope, self.home, releases=[release])

    def test_cli_never_overwrites(self):
        scope = self.save("scope.json", self.scope)
        snap = self.save("current.json", self.snapshot)
        out = self.home / "review-queue.json"
        cmd = [sys.executable, "-B", "-X", "utf8", q.__file__, snap, "--scope", scope, "--out", out]
        self.assertEqual(subprocess.run(cmd, capture_output=True).returncode, 0)
        saved = out.read_bytes()
        self.assertEqual(subprocess.run(cmd, capture_output=True).returncode, 2)
        self.assertEqual(out.read_bytes(), saved)
