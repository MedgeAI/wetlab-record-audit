"""Offline numeric localization checks with synthetic text only."""
import unittest

from scripts import fact_review
from tests.test_schema import record


class UnitSpanTests(unittest.TestCase):
    def status(self, field, claimed, unit, **changes):
        meta = record()
        if isinstance(field, list):
            meta["conditions"]["equipment"] = field
            key = "conditions.equipment"
        else:
            meta["steps"][0]["result"] = field
            key = "steps[0].result"
        facts = fact_review.blank()
        facts.update(complete=True, coverage="合成文本")
        item = facts["items"][0]
        item.update(field=key, quote=field, subject="A", source_file="a.txt", location="L1",
                    kind="number", claimed=claimed, observed=claimed, unit=unit,
                    source_unit=unit, status="match", basis="合成读数")
        item.update(changes)
        return fact_review.review(meta, facts, {"a.txt"})["status"]

    def test_decimal_and_following_value_are_separate(self):
        for separator in ("，", ",", " "):
            for number in ("20", "200", "20.5"):
                with self.subTest(separator=separator, number=number):
                    field = "A=0.45678" + separator + number + " μM"
                    self.assertEqual(self.status(field, number, "μM", quote=number), "checked")
                    self.assertEqual(self.status(field, "0.45678", "1"), "checked")
        self.assertEqual(self.status("A=5，20 mm", "20", "mm"), "checked")

    def test_grouped_fragments_remain_unresolved_on_both_sides(self):
        for sep in (",", "，", " ", "\u202f", "\u00a0"):
            for number in ("1", "234"):
                with self.subTest(sep=sep, number=number):
                    field = "1" + sep + "234 mm"
                    self.assertEqual(self.status(field, number, "mm", quote=number), "unknown")
                    self.assertEqual(self.status(field, number, "mm", field_offset=field.index(number)),
                                     "unknown")
        for number in ("-1", "234", "567.89"):
            with self.subTest(number=number):
                self.assertEqual(self.status("-1,234,567.89 mm", number, "mm"), "unknown")
        self.assertEqual(self.status("1:12,345 mm", "345", "mm"), "unknown")
        self.assertEqual(self.status("A1:20 mm", "20", "mm"), "checked")

    def test_same_number_requires_context_if_units_differ(self):
        for field in ("09:20，宽 20 mm", "长 20 cm，宽 20 mm", "20 min 20 mm"):
            with self.subTest(field=field):
                self.assertEqual(self.status(field, "20", "mm"), "unknown")
                self.assertEqual(self.status(field, "20", "mm", quote="20 mm"), "checked")
                self.assertEqual(self.status(field, "20", "mm", quote="20",
                                             field_offset=field.rindex("20")), "checked")
        self.assertEqual(self.status("20 mm，20 mm", "20", "mm"), "checked")
        self.assertEqual(self.status(["20 mm", "20 cm"], "20", "mm", quote="20"), "unknown")

    def test_clock_fragment_cannot_stand_in_for_a_unitless_value(self):
        field = "09：20，值 20"
        self.assertEqual(self.status(field, "20", "1"), "unknown")
        self.assertEqual(self.status(field, "20", "1", field_offset=field.index("20")), "unknown")
        self.assertEqual(self.status(field, "20", "1", field_offset=field.rindex("20")), "checked")
        self.assertEqual(self.status(field, "20", "1", quote="值 20"), "checked")

    def test_offsets_use_original_characters_and_keep_visible_unit(self):
        field = "  ㎝，２０ cm，２０ mm"
        first, last = field.index("２０"), field.rindex("２０")
        self.assertEqual(self.status(field, "20", "mm", field_offset=last), "checked")
        self.assertEqual(self.status(field, "20", "mm", field_offset=first), "conflict")
        self.assertEqual(self.status("２０ cm，20 mm", "20", "mm", quote="20"), "checked")
        self.assertEqual(self.status("−20 cm，−20 mm", "-20", "cm", field_offset=0), "checked")

    def test_invalid_offsets_cannot_fall_back_to_another_number(self):
        field = "20 cm，20 mm"
        for offset in (-1, False, 6.0, "6", 0, 7, len(field)):
            with self.subTest(offset=offset), self.assertRaises(ValueError):
                self.status(field, "20", "mm", quote="20 mm", field_offset=offset)
        with self.assertRaises(ValueError):
            self.status(["20 mm"], "20", "mm", quote="20 mm", field_offset=0)

    def test_offset_never_relaxes_numeric_or_unit_checks(self):
        for field in ("20e3 mm", "20 mm/s", "20 mm²", "20 mm/"):
            with self.subTest(field=field):
                self.assertEqual(self.status(field, "20", "mm", quote="20", field_offset=0),
                                 "unknown")
        self.assertEqual(self.status("5e-20 mm", "-20", "mm", field_offset=2), "unknown")
        self.assertEqual(self.status("20 mm", "20", "mm", observed="20.0", field_offset=0),
                         "checked")
        self.assertEqual(self.status("20 mm", "20", "mm", observed="20.1", field_offset=0),
                         "conflict")
        self.assertEqual(self.status("20 mm", "20", "mm", source_unit="cm", field_offset=0),
                         "unknown")
        with self.assertRaisesRegex(ValueError, "主张数字"):
            self.status("200 mm", "20", "mm", quote="20", field_offset=0)
        with self.assertRaisesRegex(ValueError, "主张数字"):
            self.status("A\u030a2 mm", "2", "mm", quote="\u030a")
