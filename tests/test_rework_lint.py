"""Regression tests for deterministic rework lint (synthetic packages only)."""
import io
import json
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

from scripts.rework_lint import inspect


def fake_docx(title="本次实验记录", body="本次实验完成样品的电泳与判读。"):
    buf = io.BytesIO()
    with ZipFile(buf, "w") as z:
        z.writestr("docProps/core.xml",
                   f'<cp:coreProperties xmlns:dc="http://purl.org/dc/elements/1.1/">'
                   f'<dc:title>{title}</dc:title></cp:coreProperties>')
        z.writestr("word/document.xml",
                   f'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                   f'<w:body><w:p><w:r><w:t>{body}</w:t></w:r></w:p></w:body></w:document>')
    return buf.getvalue()


def make_zip(path, meta, docx_title="本次实验记录", note=None):
    with ZipFile(path, "w") as z:
        z.writestr("REC/files/record.docx", fake_docx(docx_title))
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
                   "planned_steps": ["对应步骤1：处理样品。", "对应步骤2：处理样品。",
                                     "对应步骤3：处理样品。"],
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

    def test_blocks_tone_placeholder_stale_note_and_legacy_props(self):
        meta = clean_meta()
        meta["objective"] = "原记录显示完成三步。"
        meta["design"]["planned_steps"] = []
        meta["steps"][0]["result"] = "原件未记录。"
        path = self.dir / "bad.zip"
        make_zip(path, meta, docx_title="BsLA-WT 镍柱洗脱组分电泳检测",
                 note="原件保留原字节，未修改；planned_steps 为空列表。")
        result = inspect(path)
        joined = "\n".join(result["blockers"])
        self.assertIn("口吻残留", joined)
        self.assertIn("planned_steps", joined)
        self.assertIn("占位句", joined)
        self.assertIn("旧模板", joined)
