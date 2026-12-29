"""Exercise supplier-facing commands and verify the legacy 1.0 receiver independently."""
import hashlib
from io import BytesIO
import json
from pathlib import Path
import shutil
import subprocess
import sys
from zipfile import ZIP_DEFLATED, ZipFile

from scripts import finish, restore, verify_case_zip
from tests.test_schema import PackageFixture, record


SUPPLIER = Path(__file__).resolve().parents[1] / "skills/wetlab-record-handoff"


def body_only():
    return {k: v for k, v in record(3).items() if k not in ("record_id", "provider")}


class SupplierCompatibilityTests(PackageFixture):
    def setUp(self):
        super().setUp()
        self.work = self.home / "工作"
        self.ready = self.work / "已整理/宽度记录"
        self.batch = self.home / "交接.zip"

    def cli(self, script, *args, code=0):
        run = subprocess.run([sys.executable, "-E", "-S", "-B", "-X", "utf8", "scripts/" + script, *args],
                             cwd=SUPPLIER, capture_output=True, encoding="utf-8")
        self.assertEqual(run.returncode, code, run.stdout + run.stderr)
        result = json.loads(run.stdout)
        if code == 2:
            self.assertEqual(result["status"], "input_error")
        self.assertNotRegex(json.dumps(result, ensure_ascii=False), r"record_id|provider|pending_fields|TMP-|编号")
        return result

    def pack(self, source, code=0):
        info = self.cli("finish.py", "pack", source, self.work, "--out", self.batch, code=code)
        self.assertEqual(self.batch.exists(), code == 0)
        return info

    def receive(self):
        received, restored = self.home / "收件", self.home / "还原"
        with ZipFile(self.batch) as z:
            z.extractall(received)
        self.assertEqual(restore.restore(received, restored)["status"], "restored")
        return received, restored

    def test_draft_preview_and_ready_need_no_admin_input(self):
        draft = self.home / "底稿"
        result = self.cli("start.py", self.src, "--out", draft, code=3)
        self.assertEqual(result["status"], "needs_fields")
        path = draft / "meta.draft.json"
        form = json.loads(path.read_bytes())
        self.assertNotIn("record_id", form)
        self.assertNotIn("provider", form)
        form.update(body_only())
        path.write_text(json.dumps(form), encoding="utf-8")
        before = path.read_bytes()
        args = (self.src, "--meta", path)
        self.assertEqual(self.cli("start.py", *args, "--preview")["status"], "preview")
        self.assertEqual(self.cli("start.py", *args, "--out", self.ready)["status"], "schema_ready")
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.pack(self.src)["ready"], 1)
        received, restored = self.receive()
        self.assertEqual((restored / self.raw.relative_to(self.src)).read_bytes(), self.raw.read_bytes())
        package, = (received / "已整理").glob("*/*.zip")
        self.assertEqual(verify_case_zip.verify(package)["步骤数"], 3)
        with ZipFile(package) as z:
            body = json.loads(z.read(package.stem + "/meta.json"))
            self.assertEqual(body["schema_version"], "1.0")
            self.assertEqual(body["record_id"], package.stem)
            self.assertTrue(body["provider"].strip())
            self.assertEqual(body["conclusion"], form["conclusion"])

    def test_lint_is_lightweight_advisory_and_flags_only_floor_notes(self):
        meta = record(3)
        meta["title"] = "宽度记录 R"
        for i, step in enumerate(meta["steps"], 1):
            step["procedure"] = f"第 {i} 次读取标尺并记录宽度"
        self.form.write_text(json.dumps(meta), encoding="utf-8")
        self.cli("start.py", self.src, "--meta", self.form, "--out", self.ready)
        clean = self.cli("finish.py", "lint", self.work)
        self.assertEqual((clean["status"], clean["items"], clean["flagged"]), ("lint_ok", 1, 0))
        folder = self.work / "待补/宽度记录"
        folder.mkdir(parents=True)
        draft = body_only()
        draft["steps"] = []
        draft["title"] = "宽度记录草稿"
        draft["objective"] = "核对宽度。"
        draft["conclusion"] = "首行列出 1 mm。"
        draft["design"]["summary"] = "逐行读数。"
        draft["design"]["attachments"] = [
            {"path": self.raw.relative_to(self.src).as_posix(), "description": "宽度记录首行读数"}]
        (folder / "meta.draft.json").write_text(json.dumps(draft), encoding="utf-8")
        (folder / "待补.txt").write_text("缺样品登记表，无法核对归属。", encoding="utf-8")
        with_draft = self.cli("finish.py", "lint", self.work)
        self.assertEqual((with_draft["status"], with_draft["items"], with_draft["flagged"]),
                         ("lint_ok", 2, 0))
        (folder / "待补.txt").write_text("待核", encoding="utf-8")
        flagged = self.cli("finish.py", "lint", self.work)
        self.assertEqual((flagged["status"], flagged["items"], flagged["flagged"]),
                         ("lint_notes", 2, 1))
        self.assertTrue(any("待补.txt" in note for row in flagged["results"] for note in row["notes"]))

    def test_nested_zip_members_can_be_staged_outside_originals(self):
        raw = self.home / "本批原件"
        (raw / "导出").mkdir(parents=True)
        (raw / "实验记录.txt").write_text("记录\n", encoding="utf-8")
        with ZipFile(raw / "导出/原始导出.zip", "w") as z:
            z.writestr("读数.csv", "well,od\nA1,1.2\n")
        view = self.home / "整理视图"
        (view / "导出/原始导出.zip").mkdir(parents=True)
        (view / "导出/原始导出.zip/读数.csv").write_bytes(b"well,od\nA1,1.2\n")
        meta = record(3)
        meta.update(title="读数记录 R", objective="读取导出记录。", conclusion="导出表记录 A1 读数。")
        for i, step in enumerate(meta["steps"], 1):
            step.update(procedure=f"第 {i} 次读取导出读数", result=f"导出表记录读数 {i}",
                        attachments=[{"path": "导出/原始导出.zip/读数.csv", "description": f"读数表第 {i} 行"}])
        self.form.write_text(json.dumps(meta), encoding="utf-8")
        self.cli("start.py", view, "--meta", self.form, "--out", self.ready)
        self.cli("finish.py", "pack", raw, self.work, "--out", self.batch)
        with ZipFile(self.batch) as z:
            self.assertIn("原件/导出/原始导出.zip", z.namelist())
            with ZipFile(BytesIO(z.read("已整理/DEMO_1/DEMO_1.zip"))) as inner:
                self.assertIn("DEMO_1/tables/source_001.csv", inner.namelist())

    def test_pending_accepts_located_facts_and_rejects_broken_sources(self):
        folder = self.work / "待补/宽度记录"
        folder.mkdir(parents=True)
        path = folder / "meta.draft.json"
        facts = body_only()
        facts["steps"] = []
        facts["conclusion"] = "宽度记录首行列出 1 mm。"
        (folder / "待补.txt").write_text("首行列出 1 mm，缺样品登记表，无法核对归属。", encoding="utf-8")
        ref = {"path": self.raw.relative_to(self.src).as_posix(), "description": "宽度记录首行读数"}
        for refs in ([], [dict(ref, description="")], [dict(ref, path="未交回.txt")]):
            with self.subTest(refs=refs):
                facts["design"]["attachments"] = refs
                path.write_text(json.dumps(facts), encoding="utf-8")
                self.pack(self.src, code=2)
        facts["design"]["attachments"] = [ref]
        path.write_text(json.dumps(facts), encoding="utf-8")
        before = path.read_bytes()
        info = self.pack(self.src)
        self.assertEqual((info["ready"], info["pending"]), (0, 1))
        self.assertEqual(path.read_bytes(), before)
        received, restored = self.receive()
        pending, = (received / "待补").glob("*/meta.draft.json")
        summary = (received / "待补清单.txt").read_text(encoding="utf-8")
        self.assertIn(ref["path"], summary)
        self.assertIn(facts["title"], summary)
        self.assertNotIn("TMP-", summary)
        delivered = json.loads(pending.read_bytes())
        self.assertEqual(delivered["conclusion"], facts["conclusion"])
        self.assertEqual(delivered["design"]["attachments"], [ref])
        self.assertEqual((restored / ref["path"]).read_bytes(), self.raw.read_bytes())

    def test_same_unlabelled_draft_cannot_count_twice_after_folder_rename(self):
        facts = body_only()
        folder = self.work / "待补/原文"
        folder.mkdir(parents=True)
        (folder / "meta.draft.json").write_text(json.dumps(facts), encoding="utf-8")
        (folder / "待补.txt").write_text("登记表未附对照，无法确认。", encoding="utf-8")
        shutil.copytree(folder, folder.with_name("副本"))
        self.pack(self.src, code=2)

    def legacy(self, *, with_attachment=True):
        archive = self.home / "原归档.zip"
        data = record(3)
        member = "files/readings.txt"
        for step in data["steps"]:
            step["attachments"][0]["path"] = member
        with ZipFile(archive, "x", compression=ZIP_DEFLATED, compresslevel=1) as z:
            z.comment = b"legacy archive: keep this exact container"
            z.writestr("DEMO_1/", b"")
            z.writestr("DEMO_1/files/", b"")
            z.writestr("DEMO_1/meta.json", json.dumps(data, ensure_ascii=False, separators=(",", ":")))
            if with_attachment:
                z.writestr("DEMO_1/" + member, self.raw.read_bytes(), compresslevel=9)
        return archive

    def test_valid_legacy_zip_is_reused_and_stored_only_once(self):
        original = self.legacy()
        before = original.read_bytes()
        self.assertEqual(verify_case_zip.verify(original)["步骤数"], 3)
        self.cli("start.py", original, "--out", self.ready)
        self.assertEqual((self.ready / "DEMO_1.zip").read_bytes(), before)
        ledger = json.loads((self.ready / "handoff.json").read_bytes())
        self.assertEqual(ledger["sha256"], hashlib.sha256(before).hexdigest())
        self.assertEqual(self.pack(original)["originals"], 1)
        self.assertEqual(original.read_bytes(), before)
        with ZipFile(self.batch) as z:
            self.assertEqual([p for p in z.namelist() if p.lower().endswith(".zip")],
                             ["已整理/DEMO_1/DEMO_1.zip"])
            self.assertEqual(z.read("已整理/DEMO_1/DEMO_1.zip"), before)
        received, restored = self.receive()
        self.assertEqual((restored / original.name).read_bytes(), before)
        self.assertEqual((received / "已整理/DEMO_1/DEMO_1.zip").read_bytes(), before)

    def test_reused_original_must_still_match_even_when_attachments_are_unchanged(self):
        original = self.legacy()
        self.cli("start.py", original, "--out", self.ready)
        with ZipFile(original, "a") as z:
            z.comment = b"another version"
        self.pack(original, code=2)

    def test_explicit_edit_creates_a_new_case_and_keeps_the_old_zip(self):
        original = self.legacy()
        before = original.read_bytes()
        with ZipFile(original) as z:
            body = json.loads(z.read("DEMO_1/meta.json"))
        body["conclusion"] = "这三行只支持该样条的读数。"
        self.form.write_text(json.dumps(body), encoding="utf-8")
        self.cli("start.py", original, "--meta", self.form, "--out", self.ready)
        self.pack(original)
        received, restored = self.receive()
        self.assertEqual((restored / original.name).read_bytes(), before)
        with ZipFile(received / "已整理/DEMO_1/DEMO_1.zip") as case:
            self.assertEqual(json.loads(case.read("DEMO_1/meta.json")), body)
            self.assertEqual(case.read("DEMO_1/files/readings.txt"), self.raw.read_bytes())

    def test_legacy_reuse_still_checks_every_attachment_reference(self):
        incomplete = self.legacy(with_attachment=False)
        self.cli("start.py", incomplete, "--out", self.ready, code=2)
        self.assertFalse((self.ready / "handoff.json").exists())

    def test_duplicate_ready_record_is_rejected_even_in_different_folders(self):
        original = self.legacy()
        self.cli("start.py", original, "--out", self.ready)
        shutil.copytree(self.ready, self.ready.with_name("重复"))
        self.pack(original, code=2)
