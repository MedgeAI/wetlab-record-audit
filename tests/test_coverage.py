"""Supplier review, frozen Schema 1.0 payload and counts in a single transfer."""
from copy import deepcopy
import json
from zipfile import ZipFile

from scripts import finish, start
from tests.test_schema import PackageFixture, record


class CoverageTests(PackageFixture):
    def setUp(self):
        super().setUp()
        self.work = self.home / "工作"
        self.sheet = self.home / "核对稿.json"
        self.number = 0
        self.raw.write_bytes(b"width 1 mm\nlength 2 mm\nheight 3 mm\n")

    def ready(self, name="A", repeat=False):
        body = record(3)
        body.update(record_id=name, title="样条尺寸 " + name, objective="记录样条的三项尺寸。")
        for step, item in zip(body["steps"], ("宽度", "长度", "高度")):
            step.update(name=item + "登记", procedure="读取" + item + "标尺", purpose="登记" + item)
        if repeat:
            first, last = body["steps"][0], body["steps"][-1]
            last.update(procedure=first["procedure"], result=first["result"])
        return self.package(body, self.work / "已整理" / name)

    def draft(self):
        folder = self.work / "待补" / "B"
        folder.mkdir(parents=True)
        form = dict(record(), record_id="B", title="样条宽度摘录")
        (folder / "meta.draft.json").write_bytes(start.encode(form))
        (folder / "待补.txt").write_text("登记表第一行摘录，能否单独成组待核。", encoding="utf-8")

    def review(self):
        finish.review(self.work, self.sheet)
        return json.loads(self.sheet.read_bytes())

    def confirmed(self):
        data = self.review()
        for row in data["records"]:
            row.update(scope="完整", unit="单独", conflict="无", basis="登记表前三行分别记录三项尺寸。")
            for step in row["steps"]:
                step["role"] = "实做"
        return data

    def pack(self, data=None):
        self.number += 1
        path = self.home / f"交接{self.number}.zip"
        if data is not None:
            self.sheet.write_bytes(start.encode(data))
        receipt = finish.pack(self.src, self.work, path,
                              review_file=self.sheet if data is not None else None)
        with ZipFile(path) as z:
            self.members = set(z.namelist())
            result = json.loads(z.read(finish.INDEX))["coverage"]
        for key, count in result["counts"].items():
            self.assertEqual(count, receipt[key])
        return result

    def test_schema_alone_and_unreviewed_template_never_count(self):
        self.ready()
        data = self.review()
        self.assertEqual(data["records"][0]["unit"], "待核")
        for report in (None, data):
            result = self.pack(report)
            self.assertFalse(result["reviewed"])
            self.assertEqual(result["counts"]["complete"], 0)
            self.assertEqual(result["counts"]["review"], 1)

    def test_complete_requires_scope_and_no_outstanding_conflict(self):
        self.ready()
        data = self.confirmed()
        for unit in ("单独", "全组"):
            data["records"][0]["unit"] = unit
            result = self.pack(data)
            self.assertTrue(result["reviewed"])
            self.assertEqual(result["counts"]["complete"], 1)
        for field, value in (("unit", "局部"), ("unit", "待核"), ("conflict", "有"),
                             ("conflict", "待核"), ("scope", "待核"), ("basis", "见附件")):
            with self.subTest(field=field, value=value):
                altered = deepcopy(data)
                altered["records"][0][field] = value
                self.assertEqual(self.pack(altered)["counts"]["complete"], 0)

    def test_notes_repeats_and_reused_source_positions_are_not_activities(self):
        self.ready()
        data = self.confirmed()
        first = data["records"][0]["steps"][0]
        for change in ({"role": "说明"}, {"role": "重复"}, {"role": "待核"},
                       {"location": first["location"]}, {"location": "见原件"}):
            with self.subTest(change=change):
                altered = deepcopy(data)
                altered["records"][0]["steps"][-1].update(change)
                self.assertEqual(self.pack(altered)["counts"]["review"], 1)

    def test_same_activity_relabelled_at_another_position_is_not_counted(self):
        self.ready(repeat=True)
        self.assertEqual(self.pack(self.confirmed())["counts"]["complete"], 0)

    def test_repackaging_same_original_positions_does_not_inflate_count(self):
        self.ready("A")
        self.ready("B")
        data = self.confirmed()
        self.assertNotEqual(*[r["sha256"] for r in data["records"]])
        counts = self.pack(data)["counts"]
        self.assertEqual((counts["complete"], counts["review"]), (0, 2))

    def test_related_and_missing_need_a_concrete_reason(self):
        self.ready()
        data = self.confirmed()
        for scope, key in (("关联", "related"), ("缺件", "missing")):
            data["records"][0].update(scope=scope, basis="")
            with self.assertRaises(ValueError):
                self.pack(data)
            data["records"][0]["basis"] = "仅有登记表，缺对应样条的独立登记页。"
            self.assertEqual(self.pack(data)["counts"][key], 1)

    def test_unknown_attachment_and_modified_template_fail_closed(self):
        self.ready()
        data = self.confirmed()
        for key, value in (("path", "files/other.txt"), ("name", "另一次登记"), ("choices", []),
                           ("sha256", "0" * 64), ("handoff_sha256", "f" * 64), ("title", "改名")):
            with self.subTest(key=key), self.assertRaises(ValueError):
                altered = deepcopy(data)
                row = altered["records"][0]
                target = row if key in row else row["steps"][0]
                target[key] = value
                self.pack(altered)

    def test_edited_ledger_invalidates_review_even_if_zip_is_unchanged(self):
        path = self.ready().parent / "handoff.json"
        data = self.confirmed()
        path.write_bytes(path.read_bytes() + b"\n")
        with self.assertRaises(ValueError):
            self.pack(data)

    def test_drafts_have_a_separate_decision_and_never_count_as_complete(self):
        self.ready()
        self.draft()
        data = self.confirmed()
        draft, = data["drafts"]
        self.assertEqual(draft["scope"], "待核")
        self.assertEqual(self.pack(data)["counts"]["review"], 1)
        self.assertNotIn("待补清单.txt", self.members)
        for scope, key in (("关联", "related"), ("缺件", "missing")):
            draft.update(scope=scope, basis="")
            with self.assertRaises(ValueError):
                self.pack(data)
            draft["basis"] = "第一行是登记表的摘录，缺独立整组记录。"
            counts = self.pack(data)["counts"]
            self.assertEqual((counts["complete"], counts[key]), (1, 1))
            self.assertEqual("待补清单.txt" in self.members, scope == "缺件")
            self.assertEqual("草稿说明.txt" in self.members, scope == "关联")
        draft["scope"] = "完整"
        with self.assertRaises(ValueError):
            self.pack(data)
        data["drafts"].clear()
        with self.assertRaises(ValueError):
            self.pack(data)

    def test_missing_note_is_shown_once_without_losing_extra_evidence(self):
        self.draft()
        data = self.review()
        note = (self.work / "待补/B/待补.txt").read_text(encoding="utf-8")
        for reason in (note, "缺来源页，无法核对样条。"):
            data["drafts"][0].update(scope="缺件", basis=reason)
            self.pack(data)
            with ZipFile(self.home / f"交接{self.number}.zip") as z:
                summary = z.read("待补清单.txt").decode("utf-8")
                self.assertEqual(summary.count(note), 1)
                self.assertIn(reason, summary)

    def test_changed_draft_or_note_cannot_reuse_review(self):
        self.draft()
        data = self.review()
        data["drafts"][0].update(scope="缺件", basis="登记表缺独立复核页。")
        for filename in ("meta.draft.json", "待补.txt"):
            path = self.work / "待补" / "B" / filename
            old = path.read_bytes()
            path.write_bytes(old + b"\n")
            with self.subTest(filename=filename), self.assertRaises(ValueError):
                self.pack(data)
            path.write_bytes(old)

    def test_unrelated_evidence_is_retained_but_not_borrowed(self):
        self.ready()
        data = self.confirmed()
        step = data["records"][0]["steps"][-1]
        for label in ("相关材料", "另项"):
            with self.subTest(label=label):
                step.update(role=label, path=step["choices"][0])
                result = self.pack(data)
                self.assertEqual(result["counts"]["complete"], 0)
                self.assertEqual(result["records"][0]["positions"][-1]["role"], "相关材料")
                step["path"] = "files/unknown.csv"
                with self.assertRaises(ValueError):
                    self.pack(data)

    def test_table_rows_alone_cannot_establish_independent_activities(self):
        self.package(record(3), self.work / "已整理" / "test")
        result = self.pack(self.confirmed())
        self.assertEqual(result["counts"]["complete"], 0)

    def test_ready_package_with_a_known_gap_is_in_missing_list(self):
        self.ready()
        data = self.confirmed()
        data["records"][0].update(scope="缺件", basis="同批样条来源页未见，无法对应样条。")
        self.assertEqual(self.pack(data)["counts"]["missing"], 1)
        self.assertIn("待补清单.txt", self.members)

    def test_word_media_is_a_hint_only(self):
        from scripts import preflight
        doc = self.home / "原册.docx"
        with ZipFile(doc, "w") as z:
            z.writestr("word/document.xml",
                       '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                       '<w:p><w:t>目的和结果</w:t></w:p></w:document>'.encode())
            z.writestr("word/media/a.png", b"demo")
        info = preflight.screen(None, {doc.name: doc}, lambda p: p.open("rb"))
        self.assertTrue(info["advisory_only"])
        self.assertIn("embedded_record", [x["code"] for x in info["signals"]])
