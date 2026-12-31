"""Regression tests for deterministic rework lint (synthetic packages only)."""
import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

from scripts.rework_lint import inspect


def fake_docx(title="本次实验记录", body="本次实验完成样品的电泳与判读。",
              docpr_name="", core_date=""):
    buf = io.BytesIO()
    with ZipFile(buf, "w") as z:
        z.writestr("docProps/core.xml",
                   f'<cp:coreProperties xmlns:dc="http://purl.org/dc/elements/1.1/">'
                   f'<dc:title>{title}</dc:title>{core_date}</cp:coreProperties>')
        pic = ""
        if docpr_name:
            pic = (f'<w:p><w:r><w:drawing><wp:docPr name="{docpr_name}" descr=""/>'
                   f'</w:drawing></w:r></w:p>')
        z.writestr("word/document.xml",
                   f'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
                   f'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing">'
                   f'<w:body><w:p><w:r><w:t>{body}</w:t></w:r></w:p>{pic}</w:body></w:document>')
    return buf.getvalue()


def make_zip(path, meta, docx_title="本次实验记录", note=None,
             docpr_name="", core_date=""):
    with ZipFile(path, "w") as z:
        z.writestr("REC/files/record.docx",
                   fake_docx(docx_title, docpr_name=docpr_name, core_date=core_date))
        if note is not None:
            z.writestr("REC/files/source_note.txt", note)
        z.writestr("REC/meta.json", json.dumps(meta, ensure_ascii=False))


def clean_meta():
    steps = []
    for i in range(1, 4):
        steps.append({
            "name": f"步骤{i}", "purpose": f"完成步骤{i}的处理",
            "procedure": f"按记录完成步骤{i}的处理并留样。",
            "result": f"获得步骤{i}样品并记录读数 {i}。",
            "analysis": f"步骤{i}结果支持样品可用于后续判读。",
            "next_action": "进入下一步或留样保存。",
            "next_reason": "按记录流程完成该步。",
        })
    return {
        "title": "REC", "objective": "完成三步样品处理。",
        "design": {"summary": "本次完成三步样品处理。",
                   "planned_steps": ["处理样品并留样。", "处理样品并留样。",
                                     "处理样品并留样。"],
                   "attachments": [{"path": "files/record.docx", "description": "记录页。"}]},
        "steps": steps, "conclusion": "完成三步处理。",
    }


class ReworkLintTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_clean_package_passes(self):
        path = self.dir / "clean.zip"
        make_zip(path, clean_meta(), note="来源说明：记录页编号 S6-001。")
        result = inspect(path)
        self.assertEqual(result["blockers"], [])

    def test_blocks_hard_meta_language_placeholder_and_empty_plan(self):
        meta = clean_meta()
        meta["objective"] = "已按质检意见更正正文。"
        meta["design"]["planned_steps"] = []
        meta["steps"][0]["result"] = "原件未记录。"
        path = self.dir / "bad.zip"
        make_zip(path, meta,
                 note="planned_steps 为空列表。")
        result = inspect(path)
        joined = "\n".join(result["blockers"])
        self.assertIn("审核/返修元语言", joined)
        self.assertIn("planned_steps", joined)
        self.assertIn("占位句", joined)

    def test_soft_tone_words_are_warnings_not_blockers(self):
        meta = clean_meta()
        meta["objective"] = "记录页保留原件；原件未随包留存。"
        path = self.dir / "tone.zip"
        make_zip(path, meta, note="来源说明：原件未随包留存，读数见记录页。")
        result = inspect(path)
        self.assertEqual(result["blockers"], [])
        joined = "\n".join(result["warnings"])
        self.assertIn("疑似整理/转述口吻", joined)
        self.assertIn("同义替换", joined)

    def test_project_specific_identifiers_require_external_profile(self):
        meta = clean_meta()
        path = self.dir / "profile.zip"
        make_zip(path, meta, docx_title="某项目旧模板标题",
                 docpr_name="OldToken_1", core_date="<dcterms:created>2013-12-23</dcterms:created>")
        baseline = inspect(path)
        self.assertEqual(baseline["blockers"], [])
        profile = {
            "legacy_titles": ["某项目旧模板标题"],
            "suspect_docpr_tokens": ["OldToken"],
            "template_dates": ["2013-12-23"],
        }
        result = inspect(path, profile=profile)
        joined = "\n".join(result["blockers"])
        self.assertIn("旧模板", joined)
        self.assertIn("OldToken", joined)
        self.assertIn("模板日期", "\n".join(result["warnings"]))

    def test_hashes_checked_against_current_members(self):
        meta = clean_meta()
        docx = fake_docx()
        current = hashlib.sha256(docx).hexdigest()
        old = "0" * 64

        wrong = self.dir / "wrong_hash.zip"
        with ZipFile(wrong, "w") as z:
            z.writestr("REC/files/record.docx", docx)
            z.writestr("REC/files/source_note.txt", f"当前摘要 {old}")
            z.writestr("REC/meta.json", json.dumps(meta, ensure_ascii=False))
        self.assertTrue(any("SHA-256" in b for b in inspect(wrong)["blockers"]))

        mixed = self.dir / "mixed_hash.zip"
        with ZipFile(mixed, "w") as z:
            z.writestr("REC/files/record.docx", docx)
            z.writestr("REC/files/source_note.txt", f"当前摘要 {current}；旧版 {old}")
            z.writestr("REC/meta.json", json.dumps(meta, ensure_ascii=False))
        mixed_result = inspect(mixed)
        self.assertEqual(mixed_result["blockers"], [])
        self.assertTrue(any("不符的 SHA-256" in w for w in mixed_result["warnings"]))

    def test_plan_count_mismatch_is_warning_not_formula_requirement(self):
        meta = clean_meta()
        meta["design"]["planned_steps"] = ["处理样品并留样。", "完成检测。"]
        path = self.dir / "plans.zip"
        make_zip(path, meta)
        result = inspect(path)
        self.assertEqual(result["blockers"], [])
        self.assertTrue(any("planned_steps 条数" in w for w in result["warnings"]))
