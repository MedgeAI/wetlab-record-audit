"""Mixed deliveries and imperfect source files."""
import shutil
from unittest import mock
from zipfile import ZipFile

from scripts import intake, start, strict_qc
from tests.test_schema import PackageFixture, record


class IntakeTests(PackageFixture):
    def preview(self, body):
        self.form.write_bytes(start.encode(body))
        return start.prepare(self.src, None, self.form, preview=True)

    def test_word_preview_checks_body_not_captions(self):
        m = record(3)
        path = self.raw.with_suffix(".docx")
        self.raw.unlink()
        with ZipFile(path, "w") as z:
            z.writestr("word/document.xml",
                       '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                       '<w:p><w:r><w:t>吸光度 500 nm，方案要求，实际未设。09:00:00 与 09:30:00。'
                       '</w:t></w:r></w:p></w:document>')
        for step in m["steps"]:
            step["attachments"][0]["path"] = "原件/登记.docx"
        m["steps"][-1]["name"] = "结果汇总"
        m["steps"][-1]["attachments"][0]["description"] = "500 nm 读数"
        p = self.preview(m)
        self.assertFalse(list(self.home.rglob("*.zip")))
        self.assertNotIn("score", p)
        self.assertEqual({s["code"] for s in p["preflight"]["signals"]},
                         {"outcome_only", "multiple_times", "plan_deviation", "signal_scope"})
        m["design"]["summary"] = "500 nm终点读取，实际未设。"
        m["steps"][-1]["name"] = "第二次测定"
        self.assertEqual(self.preview(m)["preflight"]["signals"], [])
        path.write_bytes(b"not a docx")
        self.assertEqual(self.preview(m)["preflight"]["word_not_read"], ["原件/登记.docx"])
        with ZipFile(path, "w") as z:
            z.writestr("word/document.xml", '<!DOCTYPE x [<!ENTITY test "x">]><x>&test;</x>')
        self.assertEqual(self.preview(m)["preflight"]["word_text_read"], 0)
        with ZipFile(self.package(m)) as z:
            self.assertEqual(z.read("DEMO_1/files/source_001.docx"), path.read_bytes())

    def test_shared_byte_index_is_not_a_verdict(self):
        one = self.package(record(3))
        other = record(3)
        other["record_id"] = "SECOND"
        two = self.package(other, "second")
        with mock.patch.object(start, "prepare", side_effect=AssertionError("cannot repackage")):
            q = intake.run([one, two], self.home / "in")
        self.assertEqual(len(q["shared_bytes"]), 1)
        self.assertEqual(q["repeated_ids"], {})
        self.assertEqual([i["first_read"] for i in q["items"]], ["scope_review", "scope_review"])
        for item in q["items"]:
            self.assertEqual(item["status"], "needs_review")
        self.assertFalse(q["submitted"])
        self.assertNotIn("visible_pages", q)

    def test_administrative_fields_are_not_evidence_requests(self):
        one = self.package(dict(record(3), record_id="", provider=""))
        two = self.package(record(3), "formal")
        batch = intake.run([one, two], self.home / "queue")
        pending, known = batch["items"]
        self.assertEqual(pending["pending_fields"], ["record_id", "provider"])
        self.assertNotIn("pending_fields", known)
        self.assertEqual(pending["known_gaps"], 0)
        self.assertEqual(pending["source_requests"], [])
        self.assertEqual(pending["status"], "needs_review")
        self.assertEqual(len(batch["shared_bytes"]), 1)

    def test_mismatched_ledger_isolated_from_legacy_input(self):
        one = self.package(record(3))
        original = self.home / "old.zip"
        shutil.copyfile(one, original)
        (one.parent / "handoff.json").write_text("{}", encoding="utf-8")
        q = intake.run([one, original], self.home / "qc")
        self.assertEqual([x["status"] for x in q["items"]], ["check_error", "needs_review"])
        self.assertIsNone(q["items"][1]["handoff_sha256"])
        self.assertFalse((self.home / "qc/001").exists())
        self.assertTrue((self.home / "qc/002/review.json").exists())

    def test_same_record_two_versions_feedback_bound_separately(self):
        old = self.package(record(3))
        revised = record(3)
        revised["record_id"] = "ISOPLEX_DEMO_1"
        self.raw.write_bytes(b"new")
        revised = self.package(revised, "new")
        q = intake.run([old, revised], self.home / "list")
        self.assertEqual(q["repeated_ids"], {"DEMO_1": ["001", "002"]})
        self.assertEqual(q["items"][1]["first_read"], "scope_review")
        feedback = self.home / "feedback.txt"
        feedback.write_text("请核查完整实验范围，不应拆单。", encoding="utf-8")
        with self.assertRaises(ValueError):
            intake.run([old, revised], self.home / "all", feedback=feedback)
        item = intake.run([revised], self.home / "newqc", feedback=feedback)["items"][0]
        self.assertEqual(item["first_read"], "scope_review")
        self.assertEqual(item["scope_feedback"], ["feedback:1"])
        self.assertTrue(item["feedback_sha256"])
        sheet = self.home / "newqc/001/review.json"
        with self.assertRaises(ValueError):
            strict_qc.inspect(revised, review=sheet, handoff=revised.parent / "handoff.json")

    def test_visible_pages_optional(self):
        m = record(3)
        self.raw.unlink()
        for i, suffix in enumerate(("a", "b", "c")):
            p = self.raw.with_name(suffix + ".pdf")
            p.write_bytes(b"PDF placeholder " + suffix.encode())
            m["steps"][i]["attachments"][0]["path"] = "原件/" + p.name
        z = self.package(m)
        q = intake.run([z], self.home / "bad", compare_pages=True)
        self.assertEqual(len(q["visible_pages"]["skipped"]), 3)
        self.assertEqual(q["items"][0]["status"], "needs_review")
        try:
            import pymupdf as engine
        except ImportError:
            self.skipTest("optional PyMuPDF")
        for suffix in ("a", "b", "c"):
            with engine.open() as doc:
                page = doc.new_page()
                page.insert_text((30, 30), "control" if suffix == "c" else "sample")
                doc.set_metadata({"title": suffix})
                self.raw.with_name(suffix + ".pdf").write_bytes(doc.tobytes())
        q = intake.run([self.package(m, "valid")], self.home / "ok", compare_pages=True)
        self.assertEqual(len(q["visible_pages"]["matches"]), 1)
        self.assertEqual(q["items"][0]["status"], "needs_review")
        self.assertEqual(q["items"][0]["first_read"], "scope_review")

    def test_scope_and_handwriting_hints_have_no_score(self):
        m = record(3)
        m["objective"] = "检查同序列试样共用的结果。"
        m["steps"][0]["procedure"] = "超声处理，放冷后定容。"
        z = self.package(m)
        q = intake.run([z], self.home / "checked")
        row = q["items"][0]
        self.assertTrue({"batch_boundary", "page_amendment"} <= {s["code"] for s in row["hints"]})
        self.assertNotIn("score", row)
        self.assertEqual(row["first_read"], "scope_review")
