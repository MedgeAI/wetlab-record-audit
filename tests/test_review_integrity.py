"""Synthetic paper records and mocked worksheet values only."""
from copy import deepcopy
import unittest

from scripts import audit_controls, review_sheet
from tests import test_strict
from tests.test_schema import PackageFixture, record


class ReviewIntegrityTests(PackageFixture):
    def test_excerpt_required_even_for_empty_list(self):
        package, original = test_strict.StrictTests.completed_fixture(self)
        for key in ("steps[0].result", "design.planned_steps"):
            for edit in ("delete", "replace"):
                with self.subTest(key=key, edit=edit):
                    sheet = deepcopy(original)
                    row = sheet["decisions"][key]
                    if edit == "delete":
                        del row["excerpt"]
                    else:
                        row["excerpt"] = "edited"
                    with self.assertRaisesRegex(ValueError, "摘录"):
                        test_strict.StrictTests.check(self, package, sheet)

    def test_all_prompts_bound_to_the_audit(self):
        _, original = test_strict.StrictTests.completed_fixture(self)
        meta = record(3)
        checks = {"附件断言": [{"address": "A1", "state": "manual"}],
                  "准入及扣分待查": {"plan:1": "Check the note", "gap:1": ["result"]}}
        members = {k: v["zip_member_sha256"] for k, v in original["attachment_review"].items()}
        expected = review_sheet.template(meta, original["zip_sha256"], members, checks)
        original["evidence_review"] = deepcopy(expected["evidence_review"])
        for key, row in original["evidence_review"].items():
            row.update(status="pass", source="page 1", basis="Synthetic note " + key)
        self.assertEqual(review_sheet.reconcile(original, expected, meta, {})["status"],
                         "review_complete")
        for key in ("claim:1", "admission:plan:1", "deduction:fields"):
            for edit in ("delete", "replace"):
                with self.subTest(key=key, edit=edit):
                    sheet = deepcopy(original)
                    row = sheet["evidence_review"][key]
                    if edit == "delete":
                        del row["prompt"]
                    else:
                        row["prompt"] = {"address": "B2"}
                    with self.assertRaisesRegex(ValueError, "提示"):
                        review_sheet.reconcile(sheet, expected, meta, {})


class CellAssertionTests(unittest.TestCase):
    def inspect(self, description):
        meta = record()
        path = "tables/a.xlsx"
        meta["steps"][0]["attachments"][0].update(path=path, description=description)
        cells = {path: [("One!A1", "1234.56"), ("One!B1", "2"), ("One!C1", "3")]}
        return audit_controls.inspect_claims(meta, None, "", cells=cells)

    def test_grouping_never_compares_only_the_leading_digit(self):
        for literal in ("1,234.56", "1，234.56", "1 234.56", "1\u202f234.56", "-1,200,000"):
            with self.subTest(literal=literal):
                items = self.inspect("One!A1=" + literal + "，B1=8，C1=3")
                self.assertEqual([i["state"] for i in items], ["manual", "mismatch", "match"])
                self.assertEqual(items[0]["claim"], literal)
                self.assertEqual(items[0]["sheet"], "One")

    def test_units_require_context_and_plain_numbers_still_compare(self):
        for suffix in ("毫米", " 毫米", "（毫米）", " cm", "(cm)", " 万", " 千", "％", " ± 0.1"):
            with self.subTest(suffix=suffix):
                items = self.inspect("A1=1" + suffix + "，B1=8。")
                self.assertEqual([i["state"] for i in items], ["manual", "mismatch"])
        for desc in ("A1=1, B1=8，C1=3e0", "A1=1 B1=8 C1=3"):
            items = self.inspect(desc)
            self.assertEqual([i["state"] for i in items], ["mismatch", "mismatch", "match"])

    def test_grouped_range_is_not_a_point_reading(self):
        items = self.inspect("A1=1,000–1,500，B1=7")
        self.assertEqual([i["state"] for i in items], ["manual", "mismatch"])
        self.assertEqual(items[0]["range_text"], "A1=1,000–1,500")
