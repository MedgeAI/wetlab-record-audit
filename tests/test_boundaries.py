"""Synthetic archive inventory. No experimental records, remote calls or release actions."""
from copy import deepcopy
from io import BytesIO
import json
from pathlib import Path
import shutil
import subprocess
import sys
from zipfile import ZipFile

from scripts import boundaries as b
from tests.test_schema import PackageFixture, record


def proposal(source, label="甲"):
    return dict(unit="单独", question=label + "批纸条宽度是否符合订单", start=label + "批来料",
                output=label + "批实测宽度", basis="按订单分开核对，原表各有独立签收栏",
                conflicts="clear", result=dict(source=source, location=label + "表 D6"),
                events=[dict(action=name, source=source, location=label + loc, output=value)
                        for name, loc, value in [("核样", "A1", "签收单"), ("复尺", "B4", "校验表"),
                                                 ("量宽", "D6", "宽度表")]])


def separate():
    return dict(relation="distinct", basis="不同来源、对象、活动与产出，分区对应两套订单")


def word(properties):
    out = BytesIO()
    with ZipFile(out, "w") as file:
        file.writestr("docProps/core.xml", properties)
        file.writestr("word/document.xml", b"<document/>")
        file.writestr("word/media/sheet.png", b"example")
    return out.getvalue()


class ArchiveScopeTests(PackageFixture):
    def setUp(self):
        super().setUp()
        self.sheet = b.scan(self.src)
        self.name = self.raw.relative_to(self.src).as_posix()
        self.history = self.home / "previous"

    def result(self, *rows):
        form = dict(self.sheet, candidates=list(rows), history_scope="已核相关订单的签收包")
        return b.check(self.sheet, form)

    def test_separate_outputs_from_one_source_and_unknown_history(self):
        a, c = proposal(self.name), proposal(self.name, "乙")
        self.assertEqual(self.result(a, c)["counts"]["independent"], 0)
        a["peers"], c["peers"] = {"2": separate()}, {"1": separate()}
        counts = self.result(a, c)["counts"]
        self.assertEqual((counts["independent"], counts["history_unverified"], counts["new"]), (2, 2, 0))
        c["peers"] = {}
        self.assertEqual(self.result(a, c)["counts"]["pending"], 2)

    def test_partial_group_is_not_an_independent_case_even_with_three_locations(self):
        item = proposal(self.name)
        for unit in ("局部", "待核", None):
            item["unit"] = unit
            self.assertEqual(self.result(item)["counts"]["independent"], 0)
        item["unit"] = "全组"
        self.assertEqual(self.result(item)["counts"]["independent"], 1)

    def test_repeated_action_same_output_and_unknowns_are_not_events(self):
        for field in ("location", "action", "output", "source", "role", "conflicts", "question"):
            with self.subTest(field=field):
                row = proposal(self.name)
                if field in ("question", "conflicts"):
                    row[field] = "unknown"
                elif field == "source":
                    row["events"][1]["source"] = "../other.txt"
                elif field == "role":
                    row["events"][1]["role"] = "interpretation"
                else:
                    row["events"][1][field] = row["events"][0][field] + " 。"
                self.assertEqual(self.result(row)["counts"]["pending"], 1)

    def test_rewording_result_or_reusing_activity_group_cannot_create_another_case(self):
        self.raw.with_name("副本.txt").write_bytes(self.raw.read_bytes())
        self.sheet = b.scan(self.src)
        a, c = proposal(self.name), proposal("原件/副本.txt", "乙")
        a["peers"], c["peers"] = {"2": separate()}, {"1": separate()}
        c["result"]["location"] = "甲表Ｄ６"
        self.assertEqual(self.result(a, c)["counts"]["independent"], 0)
        c["result"]["location"] = "乙表D6"
        for one, two in zip(a["events"], c["events"]):
            two.update(location=one["location"], action="另称" + one["action"])
        self.assertEqual(self.result(a, c)["counts"]["independent"], 0)

    def test_several_sources_and_history_are_pinned(self):
        old = self.package(record(3), self.history)
        self.raw.with_name("订单.txt").write_bytes(b"another source")
        self.sheet = b.scan(self.src, self.history)
        candidate = proposal(self.name)
        candidate["events"][0]["source"] = "原件/订单.txt"
        candidate["other_history"] = "逐份已核其余历史材料"
        self.assertEqual(self.result(candidate)["counts"]["new"], 0)
        candidate["history"] = {old.name: separate()}
        checked = self.result(candidate)
        self.assertEqual(checked["counts"]["new"], 1)
        self.assertFalse(checked["unassigned"])
        for key in ("history", "matches", "inventory"):
            changed = dict(self.sheet, candidates=[candidate])
            changed[key] = []
            with self.assertRaises(ValueError):
                b.check(self.sheet, changed)
        with self.assertRaises(ValueError):
            b.check(b.scan(self.src), dict(self.sheet, candidates=[candidate]))
        self.raw.write_bytes(b"new version")
        with self.assertRaises(ValueError):
            b.check(b.scan(self.src, self.history), dict(self.sheet, candidates=[candidate]))

    def test_signed_record_cannot_count_as_new_by_renaming_container(self):
        old = self.package(record(3), self.history)
        copied = self.src / "重命名.zip"
        shutil.copyfile(old, copied)
        self.sheet = b.scan(self.src, self.history)
        row = proposal(next(x for x in self.sheet["inventory"] if x["path"] == copied.name)["entries"][0]["source"])
        row["history"] = {old.name: separate()}
        self.assertEqual(self.result(row)["counts"]["new"], 0)

    def test_same_task_in_a_repacked_archive_is_not_new(self):
        old = self.package(record(3), self.history)
        copied = self.src / "repacked.zip"
        shutil.copyfile(old, copied)
        with ZipFile(copied, "a") as z:
            z.comment = b"revision"
        self.sheet = b.scan(self.src, self.history)
        data = next(x for x in self.sheet["inventory"] if x["path"] == copied.name)
        self.assertNotEqual(data["sha256"], self.sheet["history"][0]["sha256"])
        row = proposal(data["entries"][0]["source"])
        row["history"] = {old.name: separate()}
        self.assertEqual(self.result(row)["counts"]["new"], 0)

    def test_word_properties_keep_match_and_covered_fragment_needs_no_fake_steps(self):
        self.raw.write_bytes(word("旧题"))
        self.raw = self.raw.rename(self.raw.with_suffix(".docx"))
        old_meta = record(3)
        for step in old_meta["steps"]:
            step["attachments"][0]["path"] = "原件/登记.docx"
        old = self.package(old_meta, self.history)
        self.raw.write_bytes(word("新题"))
        self.sheet = b.scan(self.src, self.history)
        hit, = self.sheet["matches"]
        self.assertEqual(hit["match"], "docx_content")
        covered = dict(result=dict(source=hit["source"], location="原登记表第 3 行"),
                       basis="登记表已在原订单存档", history={old.name: dict(relation="covered", basis="同一行")})
        counts = self.result(covered)["counts"]
        self.assertEqual((counts["covered"], counts["independent"], counts["new"]), (1, 0, 0))

    def test_no_unsafe_members_or_empty_history(self):
        self.history.mkdir()
        with self.assertRaises(ValueError):
            b.scan(self.src, self.history)
        with ZipFile(self.src / "unexpected.zip", "w") as file:
            file.writestr("../outside.txt", "bad")
        with self.assertRaises(ValueError):
            b.scan(self.src)

    def test_cli_round_trip_and_stale_history_stop_before_writing(self):
        def run(*args, code=0):
            result = subprocess.run([sys.executable, "-B", "-E", "-S", "-X", "utf8", str(Path(b.__file__)), *args],
                                    cwd=self.home, capture_output=True, encoding="utf-8")
            self.assertEqual(result.returncode, code, result.stderr + result.stdout)
        old = self.package(record(3), self.history)
        run("scan", self.src, "--history", self.history, "--out", "out")
        path = self.home / "out/review.json"
        review = json.loads(path.read_bytes())
        review["candidates"].append(proposal(self.name))
        path.write_text(json.dumps(review), encoding="utf-8")
        args = ("check", self.src, "--review", path, "--history", self.history)
        run(*args, "--out", "result")
        self.assertFalse(json.loads((self.home / "result/result.json").read_bytes())["submitted"])
        run(*args, "--out", "result", code=2)
        old.rename(old.with_name("another.zip"))
        run(*args, "--out", "stale", code=2)
        self.assertFalse((self.home / "stale").exists())
        run("scan", self.src, "--out", self.src / "dest", code=2)
