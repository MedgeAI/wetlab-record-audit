"""Regression tests use invented records and simulated receipts only."""
from copy import deepcopy
import hashlib
from zipfile import ZipFile

from scripts import audit_controls, check_feedback, start, strict_qc, verify_case_zip
from tests.test_schema import PackageFixture, record


class StrictTests(PackageFixture):
    def completed_fixture(self, **fields):
        # Synthetic arithmetic input, not an assessment of a real record.
        archive = self.package(dict(record(3), **fields))
        _, sheet = strict_qc.inspect(archive)
        sheet.update(reviewer="Synthetic fixture", effective_step_count=3,
                     scope_review={"scope": "样条 R", "status": "pass", "source": "第1页",
                                   "basis": "三条独立登记（仅作程序测试）"})
        for k, row in sheet["step_evidence"].items():
            row.update(status="pass", source="第" + k + "行", basis="样条 R" + k,
                       output="宽度读数" + k)
        for name, row in sheet["decisions"].items():
            row.update(status="pass", source="测试表第1页", basis="测试裁决 " + name)
        sheet["decisions"]["design.planned_steps"].update(
            status="fail", noncritical=True, impact="计划无法核实，只保留读数",
            disclosure="未提供独立事前方案")
        for key, value in sheet["attachment_review"].items():
            value.update(source=key, original_sha256=value["zip_member_sha256"], scope="整表")
        return archive, sheet

    def check(self, archive, sheet, feedback=None):
        path = self.home / "decisions.json"
        path.write_bytes(start.encode(sheet))
        return strict_qc.inspect(archive, review=path, feedback=feedback)[0]

    def test_one_step_is_not_three(self):
        archive = self.package(record())
        before = archive.read_bytes()
        result = strict_qc.run(archive, self.home / "qc")
        self.assertEqual(result["status"], "hold")
        self.assertIsNone(result["score"])
        self.assertEqual(before, archive.read_bytes())

    def test_pending_fields_survives_without_ledger_and_does_not_change_content_score(self):
        archive, sheet = self.completed_fixture(provider="")
        result = self.check(archive, sheet)
        self.assertEqual(result["pending_fields"], ["provider"])
        self.assertEqual(result["status"], "needs_admin")
        self.assertEqual(result["score"], 96.0)
        row, _ = strict_qc.inspect(archive, profile="bio", intake=True)
        self.assertEqual(row["pending_fields"], ["provider"])
        self.assertEqual(row["status"], "needs_review")

    def test_strict_is_independent_and_rebuilds_prompts(self):
        archive, sheet = self.completed_fixture()
        result, blank = strict_qc.inspect(archive)
        self.assertEqual(result["status"], "needs_review")
        self.assertIsNone(result["score"])
        self.assertEqual(self.check(archive, blank)["status"], "hold")
        result = self.check(archive, sheet)
        self.assertEqual(result["score"], 96.0)
        self.assertEqual(result["status"], "review_complete")
        self.assertEqual(result["deductions"], ["design.planned_steps"])
        self.assertFalse(result["submitted"])
        changed = deepcopy(sheet)
        changed["zip_sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "zip_sha256"):
            self.check(archive, changed)
        changed = deepcopy(sheet)
        del changed["decisions"]["objective"]
        with self.assertRaisesRegex(ValueError, "decisions"):
            self.check(archive, changed)
        for name, edit in (("objective", {"status": "conflict"}),
                           ("design.planned_steps", {"status": "pass"}),
                           ("design.planned_steps", {"disclosure": "此段话并不在原文中"}),
                           ("conclusion", {"basis": ""})):
            changed = deepcopy(sheet)
            changed["decisions"][name].update(edit)
            result = self.check(archive, changed)
            self.assertEqual(result["status"], "hold")
            self.assertIsNone(result["score"])
        sheet["step_evidence"]["2"]["output"] = "见附件"
        self.assertEqual(self.check(archive, sheet)["status"], "hold")

    def test_feedback_is_bound_and_needs_original_evidence(self):
        archive, sheet = self.completed_fixture()
        feedback = self.home / "request.md"
        feedback.write_bytes("# 单据\n## 本版人工退回原文\n请补充第二份独立原件。\n## 版本说明\n背景".encode())
        result, draft = strict_qc.inspect(archive, feedback=feedback)
        self.assertEqual(result["status"], "needs_evidence_review")
        self.assertEqual(result["source_requests"], ["feedback:1"])
        with self.assertRaisesRegex(ValueError, "feedback_sha256"):
            self.check(archive, sheet, feedback)
        sheet.update(feedback_sha256=draft["feedback_sha256"], evidence_review=draft["evidence_review"])
        item = sheet["evidence_review"]["feedback:1"]
        item.update(status="pass", source="第1行", basis="同一张表的重复引用")
        self.assertEqual(self.check(archive, sheet, feedback)["status"], "hold")
        item["prompt"]["quote"] = "changed"
        with self.assertRaisesRegex(ValueError, "原文"):
            self.check(archive, sheet, feedback)
        with self.assertRaisesRegex(ValueError, "feedback_sha256"):
            self.check(archive, sheet)

    def test_range_ambiguity_and_true_mismatch(self):
        meta = record()
        ref = meta["steps"][0]["attachments"][0]
        ref.update(path="tables/a.xlsx", description="C3–I3 为 5–320，A1 为 7，B1 为 9。")
        cells = {ref["path"]: [("One!I3", "320"), ("One!A1", "6"),
                               ("One!B1", "9"), ("Other!B1", "9")]}
        found = audit_controls.inspect_claims(meta, None, "", cells=cells)
        self.assertEqual({item["address"]: item["state"] for item in found},
                         {"C3–I3": "manual", "A1": "mismatch", "B1": "manual"})

    def test_source_scope_checked_even_when_unreferenced(self):
        archive = self.package(record(3))
        with ZipFile(archive, "a") as z:
            z.writestr("DEMO_1/files/source_scope.md", "仅依据公开数据复算")
        qc = verify_case_zip.verify(archive)
        self.assertIn("source", qc["准入及扣分待查"])
        self.assertEqual(qc["未引用附件"], ["files/source_scope.md"])
        self.assertEqual(strict_qc.inspect(archive)[0]["status"], "hold")


class LinkTests(PackageFixture):
    def test_deferred_supplier_is_not_a_formal_receipt(self):
        archive = self.package(dict(record(), provider=""))
        receipt = dict(status="verified", case="DEMO_1", taskId=10, projectId=1, versionId=20,
                       size=archive.stat().st_size, sha256=hashlib.sha256(archive.read_bytes()).hexdigest())
        manifest = dict(case="DEMO_1", taskId=10, versionId=20, reasonId=4, files={})
        with self.assertRaisesRegex(check_feedback.Unconfirmed, "补录"):
            check_feedback.check(archive, receipt, self.home / "unused.txt", manifest, {})

    def test_version_and_report_must_match(self):
        archive = self.package(record())
        report = self.home / "report.md"
        report.write_bytes(b"please supply the original")
        receipt = dict(status="verified", case="DEMO_1", taskId=10, projectId=1, versionId=20,
                       size=archive.stat().st_size, sha256=hashlib.sha256(archive.read_bytes()).hexdigest())
        manifest = dict(case="DEMO_1", taskId=10, versionId=20, reasonId=4,
                        files={report.name: hashlib.sha256(report.read_bytes()).hexdigest()})
        events = dict(receipt, reasons=[{"id": 4}], qcRecords=[{"k": "ai_qc", "r": "reject"}])
        history = {"visibleVersionHistory": [{"id": 10, "c": "DEMO_1", "v": 21,
                    "reasons": [{"id": 4, "v": 20}],
                    "events": [{"v": 20, "kind": "manual_qc", "result": "reject"},
                               {"v": 21, "kind": "ai_qc", "result": "pass"}]}]}

        def link(data):
            return check_feedback.check(archive, receipt, report, manifest, data)

        self.assertEqual(link(events)["status"], "linked")
        linked = link(history)
        self.assertEqual(linked["observed_version"], 21)
        self.assertEqual(linked["manual"], ["reject"])
        self.assertEqual(linked["ai"], [])
        history["visibleVersionHistory"][0]["reasons"][0]["v"] = 21
        with self.assertRaises(check_feedback.NotLinked):
            link(history)
        with self.assertRaises(check_feedback.Unconfirmed):
            link(dict(events, qcRecords=[]))
        with self.assertRaises(check_feedback.NotLinked):
            link(dict(events, projectId=2))
        report.write_bytes(b"same file name, different return")
        with self.assertRaises(check_feedback.NotLinked):
            link(events)
