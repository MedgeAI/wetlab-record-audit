"""Synthetic packaging and grading checks. No supplier data in the repository."""

from copy import deepcopy
from scripts import bio_profile, fact_review, strict_qc, start
from tests import test_strict
from tests.test_schema import PackageFixture, record


class BioProfileTests(PackageFixture):
    def case(self):
        pack, signed = test_strict.StrictTests.completed_fixture(self)
        _, sheet = strict_qc.inspect(pack, profile="bio")
        extension = sheet["bio_review"]
        signed["bio_review"] = extension
        extension["standalone"].update(status="pass", source="测试页", basis="独立样条记录")
        for k, v in extension["events"].items():
            v.update(role="event", group="E" + k)
        for key, item in signed["decisions"].items():
            extension["body"][key] = "reported" if item["status"] == "pass" else "base_fail"
        data = extension["facts"]
        data.update(complete=True, coverage="合成样本，只测试登记值")
        data["items"][0].update(
            field="steps[0].result",
            quote="读数 1 mm",
            subject="R1",
            source_file=next(iter(signed["attachment_review"])),
            location="第一行",
            kind="number",
            claimed="1",
            observed="1.00",
            unit="mm",
            source_unit="mm",
            status="match",
            basis="测试原件",
        )
        return pack, signed

    def grade(self, package, sheet, profile="bio"):
        path = self.home / "new_review.json"
        path.write_bytes(start.encode(sheet))
        return strict_qc.inspect(package, review=path, profile=profile)[0]

    def test_independent_positive(self):
        pack, sheet = self.case()
        res = self.grade(pack, sheet)
        self.assertEqual((res["status"], res["score"]), ("review_complete", 96.0))
        self.assertFalse(res["submitted"])
        self.assertEqual(res["bio_profile"]["facts"]["status"], "checked")

    def test_conflict_overrides_score_with_or_without_cli_switch(self):
        pack, sheet = self.case()
        sheet["bio_review"]["facts"]["items"][0]["observed"] = "2"
        for mode in (None, "bio"):
            res = self.grade(pack, sheet, mode)
            self.assertEqual(res["bio_profile"]["base_score"], 96)
            self.assertEqual(res["bio_profile"]["facts"]["status"], "conflict")
            self.assertEqual((res["status"], res["score"]), ("hold", None))

    def test_flagged_identity_mismatch_with_matching_digits(self):
        pack, sheet = self.case()
        sheet["bio_review"]["facts"]["items"][0].update(status="conflict", basis="读数属于另一样条")
        self.assertEqual(self.grade(pack, sheet)["bio_profile"]["facts"]["status"], "conflict")

    def test_matching_review_units_cannot_override_quoted_unit(self):
        pack, sheet = self.case()
        item = sheet["bio_review"]["facts"]["items"][0]
        for quote in ("读数 1 mm", "读数 1", "1"):
            with self.subTest(quote=quote):
                item.update(unit="cm", source_unit="cm", quote=quote)
                result = self.grade(pack, sheet)
                self.assertEqual(result["bio_profile"]["facts"]["status"], "conflict")
                self.assertEqual((result["status"], result["score"]), ("hold", None))

    def test_explicit_unit_and_ambiguous_number(self):
        _, sheet = self.case()
        facts = sheet["bio_review"]["facts"]
        item = facts["items"][0]
        meta = record(3)
        for excerpt, unit, expected in (
            ("宽度 1 毫米", "mm", "checked"),
            ("宽度 １ ㎜", "mm", "checked"),
            ("读数 1％", "%", "checked"),
            ("读数 1,234", "1", "unknown"),
            ("读数 1 234 mm", "mm", "unknown"),
            ("读数 1e3 mm", "mm", "unknown"),
            ("读数 1%", "1", "conflict"),
            ("宽度 1 cm，另一条 1 mm", "mm", "unknown"),
            ("读数 1 mm/s", "mm", "unknown"),
            ("读数 1 mm/s", "mm/s", "checked"),
            ("宽度 1 mm²", "mm", "unknown"),
            ("面积 1 mm²", "mm²", "checked"),
            ("面积 1 平方毫米", "1", "unknown"),
            ("读数 1", "1", "checked"),
        ):
            with self.subTest(excerpt=excerpt):
                meta["steps"][0]["result"] = excerpt
                item.update(quote=excerpt, unit=unit, source_unit=unit)
                result = fact_review.review(meta, facts, sheet["attachment_review"])
                self.assertEqual(result["status"], expected)

    def test_truncated_quote_does_not_create_a_number(self):
        _, sheet = self.case()
        facts = sheet["bio_review"]["facts"]
        meta = record(3)
        meta["steps"][0]["result"] = "读数 10 mm"
        facts["items"][0].update(quote="读数 1")
        with self.assertRaisesRegex(ValueError, "主张数字"):
            fact_review.review(meta, facts, sheet["attachment_review"])

    def test_unit_or_source_is_unresolved_not_a_false_correction(self):
        pack, sheet = self.case()
        for update in ({"source_unit": "cm"}, {"observed": ""}, {"status": "unknown"}, {"location": ""}):
            candidate = deepcopy(sheet)
            candidate["bio_review"]["facts"]["items"][0].update(update)
            r = self.grade(pack, candidate)
            self.assertEqual(r["bio_profile"]["facts"]["status"], "unknown")
            self.assertIsNone(r["score"])

    def test_unbound_comparison_rejected(self):
        pack, sheet = self.case()
        for update in (
            {"quote": "不存在"},
            {"claimed": "11"},
            {"field": "arbitrary"},
            {"source_file": "a-different-document"},
        ):
            candidate = deepcopy(sheet)
            candidate["bio_review"]["facts"]["items"][0].update(update)
            with self.assertRaises(ValueError):
                self.grade(pack, candidate)

    def test_false_completeness_empty_inventory(self):
        pack, sheet = self.case()
        sheet["bio_review"]["facts"].update(items=[], complete=True)
        self.assertEqual(self.grade(pack, sheet)["status"], "hold")

    def test_repeat_group_counted_once(self):
        pack, sheet = self.case()
        e = sheet["bio_review"]["events"]
        e["3"].update(group=" E1 ", role="repeat")
        r = self.grade(pack, sheet)
        self.assertEqual((r["bio_profile"]["independent_events"], r["score"]), (2, None))
        e["3"].update(role="interpretation", group="")
        self.assertIsNone(self.grade(pack, sheet)["score"])
        e["3"].update(role="event", group="e1")
        self.assertIsNone(self.grade(pack, sheet)["score"])

    def test_body_omission_counted_once(self):
        pack, sheet = self.case()
        x = sheet["bio_review"]["body"]
        x["steps[0].result"] = "omitted"
        x["design.planned_steps"] = "omitted"
        r = self.grade(pack, sheet)
        self.assertEqual(r["score"], 89.3)
        self.assertEqual(r["status"], "hold")
        self.assertEqual(len(r["deductions"]), 2)
        x["steps[0].result"] = "disputed"
        self.assertIsNone(self.grade(pack, sheet)["score"])

    def test_omitted_field_can_already_have_been_deducted(self):
        pack, sheet = self.case()
        field = "design.planned_steps"
        body = sheet["bio_review"]["body"]
        self.assertEqual(body[field], "base_fail")
        self.assertEqual(self.grade(pack, sheet)["status"], "review_complete")
        body[field] = "omitted"
        result = self.grade(pack, sheet)
        self.assertEqual((result["status"], result["score"]), ("hold", 96))
        self.assertEqual(result["bio_profile"]["omitted"], [field])
        self.assertEqual(result["deductions"], [field])
        self.assertIn("核实正文缺项 " + field, result["issues"])

    def test_scope_is_independent(self):
        pack, sheet = self.case()
        sheet["bio_review"]["standalone"]["status"] = "unknown"
        self.assertIsNone(self.grade(pack, sheet)["score"])
        sheet["bio_review"]["standalone"]["status"] = "fail"
        self.assertIsNone(self.grade(pack, sheet)["score"])

    def test_old_sheet_remains_valid_only_in_plain_mode(self):
        pack, sheet = self.case()
        del sheet["bio_review"]
        self.assertEqual(self.grade(pack, sheet, None)["score"], 96)
        self.assertEqual(self.grade(pack, sheet)["status"], "hold")

    def test_tampering_cannot_skip_judgment(self):
        pack, sheet = self.case()
        for key in ("body", "events", "facts", "rule", "signals"):
            broken = deepcopy(sheet)
            del broken["bio_review"][key]
            with self.assertRaises(ValueError):
                self.grade(pack, broken)

    def test_screen_ignores_locations_and_preserves_limits(self):
        m = record(3)
        for n, step in enumerate(m["steps"]):
            step["procedure"] = f"记录样条 {n} 的宽度"
            step["attachments"][0]["description"] = "原文记载在表一"
        m["conclusion"] = "原文未记载独立结果，不能推算。"
        self.assertEqual(bio_profile.screen(m)["priority"], "standard_review")
        m["conclusion"] = "结果段记载三项数据。"
        self.assertEqual(bio_profile.screen(m)["priority"], "body_review")
        for step in m["steps"]:
            step["name"] = "留样"
        self.assertEqual(bio_profile.screen(m)["priority"], "scope_review")
        self.assertEqual(bio_profile.screen(record(2))["priority"], "scope_review")
