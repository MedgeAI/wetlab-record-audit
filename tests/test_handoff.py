"""Read-only handoff checks on synthetic ruler records and temporary files."""
from copy import deepcopy
import hashlib
import json

from scripts import start, strict_qc
from tests import test_strict
from tests.test_schema import PackageFixture, record


class HandoffTests(PackageFixture):
    def with_gaps(self, text):
        notes = self.home / "gaps.txt"
        notes.write_text(text, encoding="utf-8-sig")
        out = self.home / "with_gaps"
        info = start.prepare(self.src, out, self.form, gaps=notes)
        return out / info["file"], out / "handoff.json"

    def review(self, archive, sheet, handoff=None):
        path = self.home / "decisions.json"
        path.write_bytes(start.encode(sheet))
        return strict_qc.inspect(archive, handoff=handoff, review=path)[0]

    def test_original_cannot_be_reused_as_gap_notes(self):
        for src in (self.raw, self.src):
            out = self.home / "no_ledger"
            with self.subTest(src=src), self.assertRaisesRegex(ValueError, "交接说明"):
                start.prepare(src, out, gaps=self.raw)
            self.assertFalse(out.exists())

    def test_optional_notes_change_only_the_external_ledger(self):
        original = self.package(record(3))
        before = original.read_bytes()
        self.assertNotIn("known_gaps", json.loads((original.parent / "handoff.json").read_bytes()))
        archive, handoff = self.with_gaps("  查第 2 行  \n\n查第 2 行\n核样条编号\n")
        ledger = json.loads(handoff.read_bytes())
        self.assertEqual(ledger["known_gaps"], ["查第 2 行", "核样条编号"])
        self.assertEqual(ledger["status"], "schema_ready")
        self.assertNotIn("strict_qc", ledger)
        self.assertNotIn("submitted", ledger)
        self.assertEqual(archive.read_bytes(), before)
        result, sheet = strict_qc.inspect(archive, handoff=handoff)
        self.assertFalse(result["submitted"])
        self.assertEqual(sheet["handoff_sha256"], hashlib.sha256(handoff.read_bytes()).hexdigest())
        self.assertEqual(result["handoff"]["known_gaps"], 2)
        self.assertEqual(sheet["evidence_review"]["handoff:2"]["prompt"]["quote"], "核样条编号")
        self.assertEqual(archive.read_bytes(), before)

    def test_legacy_review_and_source_hints(self):
        archive, legacy = test_strict.StrictTests.completed_fixture(self)
        self.assertEqual(self.review(archive, legacy)["status"], "review_complete")
        handoff = archive.parent / "handoff.json"
        _, bound = strict_qc.inspect(archive, handoff=handoff)
        path, = bound["attachment_review"]
        item = bound["attachment_review"][path]
        self.assertEqual(item["handoff_source"], "原件/登记.txt")
        self.assertEqual((item["source"], item["scope"], item["original_sha256"]), ("", "", ""))
        legacy["handoff_sha256"] = bound["handoff_sha256"]
        legacy["attachment_review"][path] = item
        self.assertEqual(self.review(archive, legacy, handoff)["status"], "hold")
        item["handoff_source"] = "另一份/登记.txt"
        with self.assertRaisesRegex(ValueError, "交接原路径"):
            self.review(archive, legacy, handoff)

    def test_same_name_different_archive_is_rejected(self):
        original = self.package(record(3))
        self.raw.write_bytes(b"4 mm\n5 mm\n6 mm\n")
        changed = self.package(record(3), dest="other")
        self.assertEqual(changed.name, original.name)
        with self.assertRaisesRegex(ValueError, "ZIP"):
            strict_qc.inspect(changed, handoff=original.parent / "handoff.json")

    def test_same_archive_does_not_excuse_inconsistent_ledger(self):
        archive = self.package(record())
        handoff = archive.parent / "handoff.json"
        ledger = json.loads(handoff.read_bytes())
        item, = ledger["attachments"]
        for edit in (dict(mode="strict"), dict(status="needs_fields"), dict(record_id="OTHER"),
                     dict(steps=True), dict(attachments=[]), dict(known_gaps="wrong type"),
                     dict(excluded={item["source"]: "excluded"}),
                     dict(attachments=[dict(item, sha256="0" * 64)]),
                     dict(attachments=[dict(item, path="files/other.txt")]),
                     dict(attachments=[dict(item, source="../elsewhere.txt")])):
            with self.subTest(edit=edit):
                handoff.write_bytes(start.encode(dict(ledger, **edit)))
                with self.assertRaises(ValueError):
                    strict_qc.inspect(archive, handoff=handoff)

    def test_same_count_cannot_mask_duplicate_sources_or_paths(self):
        form = record(3)
        form["steps"][0]["attachments"].append(
            {"path": "原件/另一张.txt", "description": "第二张登记表第 1 行"})
        (self.src / "原件" / "另一张.txt").write_bytes(self.raw.read_bytes())
        archive = self.package(form)
        handoff = archive.parent / "handoff.json"
        ledger = json.loads(handoff.read_bytes())
        self.assertEqual(strict_qc.inspect(archive, handoff=handoff)[0]["handoff"]["attachments"], 2)
        for field in ("path", "source"):
            edited = deepcopy(ledger)
            left, right = edited["attachments"]
            right[field] = left[field]
            handoff.write_bytes(start.encode(edited))
            with self.subTest(field=field), self.assertRaises(ValueError):
                strict_qc.inspect(archive, handoff=handoff)

    def test_unresolved_gap_blocks_an_otherwise_complete_review(self):
        original, completed = test_strict.StrictTests.completed_fixture(self)
        archive, handoff = self.with_gaps("第 2 行的单位待核")
        _, sheet = strict_qc.inspect(archive, handoff=handoff)
        self.assertEqual(completed["zip_sha256"], sheet["zip_sha256"])
        for key in ("reviewer", "scope_review", "decisions", "step_evidence", "effective_step_count"):
            sheet[key] = completed[key]
        for path, item in sheet["attachment_review"].items():
            item.update(completed["attachment_review"][path])
        pending = self.review(archive, sheet, handoff)
        self.assertEqual((pending["status"], pending["score"]), ("hold", None))
        self.assertIn("handoff:1 unknown", pending["issues"])
        edited = deepcopy(sheet)
        edited["evidence_review"]["handoff:1"]["prompt"]["quote"] = "changed"
        with self.assertRaisesRegex(ValueError, "提示"):
            self.review(archive, edited, handoff)
        sheet["evidence_review"]["handoff:1"].update(
            status="pass", source="登记表第 2 行", basis="第 2 行注明单位 mm")
        self.assertEqual(self.review(archive, sheet, handoff)["status"], "review_complete")
        for other in (None, original.parent / "handoff.json"):
            with self.subTest(other=other), self.assertRaisesRegex(ValueError, "交接清单"):
                self.review(archive, sheet, other)
        self.assertEqual(archive.read_bytes(), original.read_bytes())
