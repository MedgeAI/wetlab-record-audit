"""Synthetic receipt linkage only. An integer ID of 1 catches True == 1."""
import unittest

from scripts import check_feedback as feedback


class FeedbackIdentityTests(unittest.TestCase):
    receipt = dict(case="DEMO_1", taskId=1, projectId=1, versionId=1, sha256="a" * 64)

    def snapshot(self, grouped, *, reason=None, event=None):
        reason = dict({"id": 1, "v": 1}, **(reason or {}))
        if grouped:
            event = dict({"v": 1, "kind": "manual_qc", "result": "reject"}, **(event or {}))
            row = dict(id=1, c="DEMO_1", v=2, sha256="b" * 64, reasons=[reason], events=[event])
            return {"visibleVersionHistory": [row]}
        event = dict({"v": 1, "k": "manual_qc", "r": "reject"}, **(event or {}))
        return dict(self.receipt, reasons=[reason], qcRecords=[event])

    def link(self, data):
        return feedback.review_events(data, self.receipt, 1)

    def test_repeated_identifiers_must_match(self):
        for grouped in (False, True):
            good = self.snapshot(grouped, reason=self.receipt, event=self.receipt)
            self.assertEqual(self.link(good)["manual"], ["reject"])
            for target in ("reason", "event"):
                for name, wrong in (("taskId", 2), ("projectId", 2), ("case", "OTHER"),
                                    ("c", "OTHER"), ("sha256", "b" * 64), ("sha256", None),
                                    ("zip_sha256", "b" * 64), ("versionId", 2)):
                    with self.subTest(grouped=grouped, target=target, name=name, wrong=wrong):
                        data = self.snapshot(grouped, **{target: {name: wrong}})
                        with self.assertRaises(feedback.NotLinked):
                            self.link(data)

    def test_ids_reject_boolean_float_and_string_lookalikes(self):
        for grouped in (False, True):
            for target in ("reason", "event"):
                for key in ("taskId", "projectId", "versionId", "v", "id"):
                    for value in (True, 1.0, "1"):
                        with self.subTest(grouped=grouped, target=target, key=key, value=value):
                            data = self.snapshot(grouped, **{target: {key: value}})
                            with self.assertRaises((feedback.NotLinked, feedback.Unconfirmed)):
                                self.link(data)

    def test_other_versions_cannot_veto_or_supply_a_rejection(self):
        data = self.snapshot(True)
        data.update(versionId=2, sha256="b" * 64)
        row = data["visibleVersionHistory"][0]
        row["events"].append(dict(v=2, sha256="b" * 64, kind="ai_qc", result="reject"))
        row["reasons"].append(dict(id=2, v=2, sha256="b" * 64))
        linked = self.link(data)
        self.assertEqual(linked, dict(observed_version=2, ai=[], manual=["reject"]))
        row["events"].pop(0)
        with self.assertRaises(feedback.Unconfirmed):
            self.link(data)

    def test_conflicting_aliases_cannot_hide_target_version(self):
        data = self.snapshot(True)
        row = data["visibleVersionHistory"][0]
        row["events"].append(dict(v=2, versionId=1, kind="ai_qc", result="pass"))
        with self.assertRaises(feedback.NotLinked):
            self.link(data)
        for extra in (dict(taskId=True), dict(case="OTHER"), dict(versionId=3), dict(v=1)):
            data = self.snapshot(True)
            data["visibleVersionHistory"][0].update(extra)
            with self.subTest(extra=extra), self.assertRaises(feedback.NotLinked):
                self.link(data)
        with self.assertRaises(feedback.NotLinked):
            self.link(dict(self.snapshot(False), v=2))

    def test_negative_match_or_different_explicit_reason(self):
        with self.assertRaises(feedback.NotLinked):
            self.link(dict(self.snapshot(False), match=False))
        for grouped in (True, False):
            with self.assertRaises(feedback.Unconfirmed):
                self.link(self.snapshot(grouped, event={"reasonId": 44}))

    def test_history_needs_nested_version_evidence(self):
        for collection in ("events", "reasons"):
            data = self.snapshot(True)
            del data["visibleVersionHistory"][0][collection][0]["v"]
            with self.subTest(collection=collection), self.assertRaises(feedback.Unconfirmed):
                self.link(data)

    def test_reason_and_verdict_aliases_cannot_conflict(self):
        for grouped in (False, True):
            with self.assertRaises(feedback.NotLinked):
                self.link(self.snapshot(grouped, reason=dict(reasonId=2)))
            alternate = {"r" if grouped else "result": "pass"}
            with self.assertRaises(feedback.NotLinked):
                self.link(self.snapshot(grouped, event=alternate))
