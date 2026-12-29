"""Synthetic single-record fixtures. Run from the repository root with unittest."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from zipfile import ZipFile

from scripts import record_format, start, verify_case_zip


def record(count=1):
    meta = record_format.draft()
    meta.update(record_id="DEMO_1", provider="示例组", title="编号 R 的宽度记录",
                objective="记录样条 R 的宽度。", conclusion="仅记录读数，不判定批次。")
    meta["conditions"] = {"equipment": ["直尺"], "materials": ["样条 R"], "consumables": ["标签"]}
    meta["design"]["summary"] = "按样条编号登记宽度，未提供独立事前方案。"
    meta["steps"] = [
        {"step_no": i, "name": f"样条 R{i} 登记", "purpose": "登记宽度", "procedure": "读取标尺",
         "result": f"读数 {i} mm", "analysis": "只对应这一件", "next_action": "登记完成",
         "next_reason": "只要求单次登记",
         "attachments": [{"path": "原件/登记.txt", "description": f"读数表第 {i} 行，单位 mm"}]}
        for i in range(1, count + 1)]
    return meta


class PackageFixture(unittest.TestCase):
    def setUp(self):
        location = tempfile.TemporaryDirectory()
        self.addCleanup(location.cleanup)
        self.home = Path(location.name)
        self.src = self.home / "input"
        self.raw = self.src / "原件/登记.txt"
        self.raw.parent.mkdir(parents=True)
        self.raw.write_bytes(b"1 mm\n2 mm\n3 mm\n")
        self.form = self.home / "work.json"

    def package(self, meta, dest="handoff"):
        self.form.write_bytes(start.encode(meta))
        info = start.prepare(self.src, self.home / dest, self.form)
        return self.home / dest / info["file"]


class SchemaTests(PackageFixture):
    def test_new_drafts_keep_distinct_temporary_ids_until_reused(self):
        one = self.home / "first"
        draft_info = start.prepare(self.src, one)
        second = start.prepare(self.src, self.home / "second")
        body = json.loads((one / "meta.draft.json").read_bytes())
        self.assertRegex(body["record_id"], r"^TMP-[0-9A-F]{16}$")
        self.assertNotEqual(body["record_id"], second["record_id"])
        self.assertEqual(body["provider"], record_format.PENDING_PROVIDER)
        self.assertEqual(draft_info["record_id"], body["record_id"])
        body.update({k: v for k, v in record().items() if k not in ("record_id", "provider")})
        archive = self.package(body)
        ledger = json.loads((archive.parent / "handoff.json").read_bytes())
        self.assertEqual(ledger["pending_fields"], ["record_id", "provider"])
        self.assertNotIn("known_gaps", ledger)
        self.assertEqual(archive.stem, draft_info["record_id"])
        self.assertEqual(start.prepare(archive, self.home / "retry")["sha256"], ledger["sha256"])

    def test_existing_form_can_defer_only_admin_fields(self):
        body = dict(record(), record_id=None, provider="  ")
        original = self.src / "meta.json"
        original.write_bytes(start.encode(body))
        before = original.read_bytes()
        preview = start.prepare(self.src, None, preview=True)
        built = start.prepare(self.src, self.home / "out")
        self.assertEqual(built["pending_fields"], ["record_id", "provider"])
        self.assertEqual(preview["record_id"], built["record_id"])
        self.assertEqual(before, original.read_bytes())
        for field in ("conclusion", "objective"):
            with self.assertRaisesRegex(ValueError, field):
                self.package(dict(body, **{field: ""}), "invalid-" + field)
        self.raw.unlink()
        with self.assertRaisesRegex(ValueError, "引用未找到"):
            start.prepare(self.src, self.home / "no-attachment")

    def test_overlay_omissions_preserve_known_identity(self):
        (self.src / "meta.json").write_bytes(start.encode(record()))
        archive = self.package(dict(record(), provider=None, record_id=""))
        self.assertEqual(archive.stem, "DEMO_1")
        self.assertNotIn("pending_fields", json.loads((archive.parent / "handoff.json").read_bytes()))
        with ZipFile(archive) as z:
            self.assertEqual(json.loads(z.read("DEMO_1/meta.json"))["provider"], "示例组")

    def test_raw_draft_never_ships_and_no_strict_import(self):
        out = self.home / "draft"
        code = ("import sys, runpy\n"
                "try: runpy.run_module('scripts.start', run_name='__main__')\n"
                "except SystemExit as ex:\n"
                " assert not set(sys.modules).intersection({'scripts.audit_controls',"
                "'scripts.strict_qc','scripts.verify_case_zip','scripts.review_sheet','openpyxl','PIL'})\n"
                " raise ex\n")
        process = subprocess.run([sys.executable, "-S", "-B", "-c", code, str(self.src),
                                  "--out", str(out)], cwd=Path(__file__).resolve().parents[1],
                                 capture_output=True)
        self.assertEqual(process.returncode, 3, process.stderr)
        self.assertEqual({p.name for p in out.iterdir()}, {"meta.draft.json", "handoff.json"})
        ledger = json.loads((out / "handoff.json").read_bytes())
        self.assertEqual(ledger["status"], "needs_fields")
        self.assertEqual(ledger["sources"], ["原件/登记.txt"])
        with self.assertRaises(ValueError):
            start.prepare(self.src, self.home / "empty", out / "meta.draft.json")

    def test_one_step_no_plan_and_exact_bytes(self):
        original = self.raw.read_bytes()
        archive = self.package(record())
        ledger = json.loads((archive.parent / "handoff.json").read_bytes())
        self.assertEqual(ledger["status"], "schema_ready")
        self.assertNotIn("strict_qc", ledger)
        self.assertNotIn("submitted", ledger)
        self.assertNotIn("score", ledger)
        self.assertEqual(ledger["sha256"], hashlib.sha256(archive.read_bytes()).hexdigest())
        with ZipFile(archive) as z:
            item = ledger["attachments"][0]
            self.assertEqual(z.namelist(), ["DEMO_1/meta.json", "DEMO_1/files/source_001.txt"])
            self.assertEqual(z.read("DEMO_1/" + item["path"]), original)
            meta = json.loads(z.read("DEMO_1/meta.json"))
            self.assertEqual(meta["steps"][0]["attachments"][0]["path"], item["path"])
            self.assertEqual(meta["design"]["planned_steps"], [])
        self.assertEqual(self.raw.read_bytes(), original)
        self.assertEqual(verify_case_zip.verify(archive)["步骤数"], 1)
        second = self.home / "again"
        self.assertEqual(start.prepare(archive, second)["sha256"], ledger["sha256"])
        with self.assertRaises(ValueError):
            start.prepare(archive, second)
        with self.assertRaises(ValueError):
            start.prepare(self.src, self.src / "nested", self.form)
        for key in ("provider", "record_id"):
            changed = deepcopy(meta)
            changed[key] += "_changed"
            self.form.write_bytes(start.encode(changed))
            with self.assertRaisesRegex(ValueError, key):
                start.prepare(archive, self.home / "changed", self.form)

    def test_references_are_complete_or_explicitly_excluded(self):
        (self.src / "extra.txt").write_text("other", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "未分配"):
            self.package(record(3))
        exclusions = self.home / "excluded.json"
        exclusions.write_bytes(start.encode({"extra.txt": "另一个样例的目录索引"}))
        result = start.prepare(self.src, self.home / "ok", self.form, exclusions)
        self.assertEqual(len(result["attachments"]), 1)
        self.assertIn("extra.txt", result["excluded"])
        exclusions.write_bytes(start.encode({"原件/登记.txt": "错误排除"}))
        with self.assertRaisesRegex(ValueError, "同时排除"):
            start.prepare(self.src, self.home / "bad", self.form, exclusions)
        self.raw.unlink()
        with self.assertRaisesRegex(ValueError, "引用未找到"):
            self.package(record(3))

    def test_unsafe_or_ambiguous_archives(self):
        for i, names in enumerate((["../a"], ["aux.txt"], ["a\\b"], ["A", "a"],
                                   ["one/meta.json", "two/meta.json"], ["one/meta.json", "outside"])):
            archive = self.home / f"in{i}.zip"
            with ZipFile(archive, "w") as z:
                for name in names:
                    z.writestr(name, b"{}")
            if names == ["a\\b"]:
                # ZipFile on Windows writes "a/b" even for a backslash input.
                archive.write_bytes(archive.read_bytes().replace(b"a/b", b"a\\b"))
            with self.assertRaises(ValueError, msg=str(names)):
                start.prepare(archive, self.home / "work")
        with self.assertRaises(ValueError):
            start.prepare(self.src, self.home / "nope", self.raw)

    def test_fields_and_private_data(self):
        for key, value in (("procedure", ""), ("analysis", "未记录"), ("next_reason", None),
                           ("step_no", True), ("step_no", 2), ("x_field", "unsupported")):
            meta = record()
            meta["steps"][0][key] = value
            with self.assertRaises(ValueError, msg=key):
                record_format.validate(meta)
        meta = record()
        meta["x_review_note"] = "DO_NOT_LEAK"
        with self.assertRaises(ValueError) as error:
            record_format.validate(meta)
        self.assertNotIn("DO_NOT_LEAK", str(error.exception))
        for data in (b'{"case":"one","case":"two"}', b'{"x":NaN}'):
            with self.assertRaises(ValueError):
                record_format.parse(data)


if __name__ == "__main__":
    unittest.main()
