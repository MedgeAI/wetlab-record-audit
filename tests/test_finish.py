"""Round trips from synthetic supplier files to a recipient without the supplier tree."""
import json
from unittest.mock import patch
from zipfile import ZipFile

from scripts import finish, record_format, restore, start
from tests.test_schema import PackageFixture, record


def contents(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


class FinishTests(PackageFixture):
    def setUp(self):
        super().setUp()
        self.work = self.home / "工作"
        self.out = self.home / "交接.zip"
        self.received = self.home / "收件"
        self.restored = self.home / "还原"

    def ready(self):
        return self.package(record(3), self.work / "已整理/第一份")

    def draft(self):
        doc = self.src / "文稿.md"
        doc.write_text("第3章 表1\n样条 S 宽度 4 mm\n", encoding="utf-8")
        folder = self.work / "待补/另一份"
        start.prepare(doc, folder)
        draft = folder / "meta.draft.json"
        body = json.loads(draft.read_bytes())
        body.update(title="样条 S 宽度", objective="核对样条 S 的宽度。",
                    conclusion="文稿第3章表1报告宽度 4 mm，原始读数待核。")
        body["design"]["summary"] = "据文稿第3章按样条登记宽度。"
        body["steps"][0].update(name="登记宽度", purpose="登记样条 S 的宽度",
                                procedure="据文稿读取标尺。", result="文稿第3章表1列出 4 mm。",
                                attachments=[{"path": doc.name, "description": "文稿.md 第3章表1第2行"}])
        draft.write_bytes(start.encode(body))
        note = "文稿.md 第3章表1列出样条 S 宽度 4 mm，缺读数页，无法复核。"
        (folder / "待补.txt").write_text(note, encoding="utf-8")
        return draft, body

    def deliver(self, exclude=None):
        before = contents(self.src)
        finish.pack(self.src, self.work, self.out, exclude=exclude)
        self.assertEqual(contents(self.src), before)
        self.src.rename(self.home / "来源已移走")
        self.work.rename(self.home / "工作已移走")
        with ZipFile(self.out) as bundle:
            self.assertIn("交接索引.json", bundle.namelist())
            bundle.extractall(self.received)
        self.out.unlink()
        restore.restore(self.received, self.restored)
        return contents(self.received)

    def test_document_only_can_be_edited_at_recipient(self):
        self.raw.unlink()
        _, body = self.draft()
        expected = contents(self.src)
        files = self.deliver()
        self.assertEqual(contents(self.restored), expected)
        self.assertFalse(any(p.startswith("已整理/") for p in files))
        self.assertIn("读数页", files["待补清单.txt"].decode("utf-8-sig"))
        draft = json.loads(files[f"待补/{body['record_id']}/meta.draft.json"])
        self.assertEqual(draft, body)
        draft["steps"][0].update(analysis="仅能核对文稿转述。", next_action="记录止于该表。",
                                 next_reason="文稿未附后续记录。")
        self.form.write_bytes(start.encode(draft))
        info = start.prepare(self.restored, self.home / "续编", self.form)
        self.assertEqual(info["record_id"], body["record_id"])

    def test_ready_reuses_attachment_and_restores_old_meta_verbatim(self):
        (self.src / "meta.json").write_text(json.dumps(record(3)), encoding="utf-8-sig")
        case = self.ready()
        expected, frozen = contents(self.src), contents(case.parent)
        files = self.deliver()
        self.assertEqual(contents(self.restored), expected)
        for name, data in frozen.items():
            self.assertEqual(files["已整理/DEMO_1/" + name], data)
        self.assertNotIn(expected["原件/登记.txt"], files.values())
        self.assertNotIn("待补清单.txt", files)
        self.assertFalse(any(p.startswith("待补/") for p in files))

    def test_mixed_keeps_each_path_and_original_zip_except_explicit_exclusion(self):
        self.ready()
        _, body = self.draft()
        for folder, data in (("备份", self.raw.read_bytes()), ("另册", b"other")):
            (self.src / folder).mkdir()
            (self.src / folder / self.raw.name).write_bytes(data)
        with ZipFile(self.src / "原始归档.zip", "w") as original:
            original.comment = b"preserve container"
            original.writestr("内层/登记.txt", b"extra")
        expected = contents(self.src)
        (self.src / "无关.txt").write_bytes(b"PRIVATE_SENTINEL")
        exclude = self.home / "排除.json"
        exclude.write_bytes(start.encode({"无关.txt": "不在本次授权范围"}))
        files = self.deliver(exclude)
        self.assertEqual(contents(self.restored), expected)
        self.assertNotIn(b"PRIVATE_SENTINEL", files.values())
        self.assertIn(f"待补/{body['record_id']}/meta.draft.json", files)
        self.assertIn("已整理/DEMO_1/DEMO_1.zip", files)

    def test_empty_or_summary_only_draft_and_unsafe_identifier_are_rejected(self):
        draft, body = self.draft()
        blank = dict(record_format.draft(), record_id=body["record_id"], provider=body["provider"])
        summary = dict(blank, title="样条宽度", conclusion="报告宽度为 4 mm。")
        for i, invalid in enumerate((blank, summary, dict(body, record_id="../outside"))):
            with self.subTest(title=invalid["title"]):
                draft.write_bytes(start.encode(invalid))
                target = self.home / f"invalid-{i}.zip"
                with self.assertRaises(ValueError):
                    finish.pack(self.src, self.work, target)
                self.assertFalse(target.exists())

    def test_incomplete_or_altered_case_is_not_published(self):
        case = self.ready()
        case.write_bytes(case.read_bytes() + b"changed")
        with self.assertRaises(ValueError):
            finish.pack(self.src, self.work, self.out)
        self.assertFalse(self.out.exists())
        case.unlink()
        with self.assertRaises((ValueError, FileNotFoundError)):
            finish.pack(self.src, self.work, self.out)
        self.assertFalse(self.out.exists())

    def test_missing_or_changed_delivery_is_not_restored(self):
        self.ready()
        _, body = self.draft()
        files = self.deliver()
        original_doc, = [p for p in files if p.endswith("文稿.md")]
        for relative in ("已整理/DEMO_1/DEMO_1.zip", "已整理/DEMO_1/handoff.json",
                         f"待补/{body['record_id']}/meta.draft.json", "待补清单.txt", original_doc):
            item = self.received / relative
            original = item.read_bytes()
            for remove in (False, True):
                if remove:
                    item.unlink()
                else:
                    item.write_bytes(original + b" ")
                target = self.home / "不完整"
                with self.subTest(path=relative, remove=remove), self.assertRaises((ValueError, FileNotFoundError)):
                    restore.restore(self.received, target)
                self.assertFalse(target.exists())
            item.write_bytes(original)

    def test_no_excluded_stale_or_foreign_attachments(self):
        self.ready()
        (self.src / "其他.txt").write_bytes(b"allowed")
        exclude = self.home / "exclude.json"
        exclude.write_bytes(start.encode({"原件/登记.txt": "不属于这次交接"}))
        with self.assertRaisesRegex(ValueError, "排除项"):
            finish.pack(self.src, self.work, self.out, exclude=exclude)
        self.raw.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "原件不一致"):
            finish.pack(self.src, self.work, self.out)
        self.assertFalse(self.out.exists())

    def test_zip_input_is_a_file_and_its_member_can_be_verified(self):
        self.ready()
        source = self.home / "入库原件.zip"
        with ZipFile(source, "w") as z:
            z.writestr("原件/登记.txt", self.raw.read_bytes())
            z.comment = b"container metadata"
        before = source.read_bytes()
        finish.pack(source, self.work, self.out)
        with ZipFile(self.out) as z:
            z.extractall(self.received)
        source.unlink()
        restore.restore(self.received, self.restored)
        self.assertEqual(contents(self.restored), {source.name: before})

    def test_missing_draft_reference_or_duplicate_id_is_rejected(self):
        self.ready()
        draft, body = self.draft()
        draft.write_bytes(start.encode(dict(body, record_id="demo_1")))
        with self.assertRaisesRegex(ValueError, "编号重复"):
            finish.pack(self.src, self.work, self.out)
        body["steps"][0]["attachments"][0]["path"] = "未交回的材料.txt"
        draft.write_bytes(start.encode(body))
        with self.assertRaisesRegex(ValueError, "待补稿引用"):
            finish.pack(self.src, self.work, self.out)
        self.assertFalse(self.out.exists())

    def test_changed_index_or_file_set_is_detected(self):
        self.ready()
        self.deliver()
        index = self.received / "交接索引.json"
        raw = index.read_bytes()
        data = json.loads(raw)
        data["originals"][0]["path"] = "改名.txt"
        index.write_bytes(start.encode(data))
        with self.assertRaisesRegex(ValueError, "索引"):
            restore.restore(self.received, self.home / "renamed")
        index.write_bytes(raw)
        (self.received / "多出来的记录.txt").write_text("unknown", encoding="utf8")
        with self.assertRaisesRegex(ValueError, "索引"):
            restore.restore(self.received, self.home / "unknown")

    def test_change_while_packing_does_not_publish(self):
        self.ready()
        with patch.object(finish, "require_sources", side_effect=lambda *_: self.raw.write_bytes(b"later")):
            with self.assertRaisesRegex(ValueError, "发生变化"):
                finish.pack(self.src, self.work, self.out)
        self.assertFalse(self.out.exists())

    def test_unclassified_work_files_and_summary_only_are_not_packages(self):
        self.work.mkdir()
        extra = self.work / "摘要.pdf"
        extra.write_bytes(b"%PDF")
        with self.assertRaises(ValueError):
            finish.pack(self.src, self.work, self.out)
        self.ready()
        with self.assertRaises(ValueError):
            finish.pack(self.src, self.work, self.out)
        self.assertFalse(self.out.exists())

    def test_existing_outputs_and_output_inside_source_are_protected(self):
        self.ready()
        self.out.write_bytes(b"keep")
        for target in (self.out, self.src / self.out.name, self.work / self.out.name):
            with self.subTest(target=target), self.assertRaises((ValueError, FileExistsError)):
                finish.pack(self.src, self.work, target)
        self.assertEqual(self.out.read_bytes(), b"keep")
        self.out.unlink()
        self.deliver()
        before = contents(self.restored)
        with self.assertRaises((ValueError, FileExistsError)):
            restore.restore(self.received, self.restored)
        self.assertEqual(contents(self.restored), before)
