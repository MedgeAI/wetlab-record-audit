"""Administrative completion of synthetic ruler packages only."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from zipfile import ZipFile

from scripts import start, strict_qc
from scripts.complete_admin import complete
from tests.test_schema import PackageFixture, record


class CompleteAdminTests(PackageFixture):
    def test_cli_preserves_sources_and_requires_a_fresh_review(self):
        self.form.write_bytes(start.encode(dict(record(3), record_id="", provider="")))
        gaps = self.home / "gaps.txt"
        gaps.write_text("核对第二行单位", encoding="utf-8")
        (self.src / "索引.txt").write_bytes(b"index")
        exclude = self.home / "exclude.json"
        exclude.write_bytes(start.encode({"索引.txt": "目录索引"}))
        old, out = self.home / "old", self.home / "new"
        prior = start.prepare(self.src, old, self.form, exclude, gaps=gaps)
        archive, ledger = old / prior["file"], old / "handoff.json"
        before = archive.read_bytes(), ledger.read_bytes()
        _, sheet = strict_qc.inspect(archive, handoff=ledger)
        review = self.home / "old-review.json"
        review.write_bytes(start.encode(sheet))
        self.raw.unlink()  # The original relative path is a label, never a local input.
        run = subprocess.run([sys.executable, "-E", "-S", "-B", "-X", "utf8",
                              "scripts/complete_admin.py", archive, "--record-id", "REAL1",
                              "--provider", "示例组", "--out", out],
                             cwd=Path(__file__).resolve().parents[1], capture_output=True)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        new, handoff = out / "REAL1.zip", out / "handoff.json"
        info = json.loads(handoff.read_bytes())
        self.assertEqual((archive.read_bytes(), ledger.read_bytes()), before)
        self.assertNotIn("pending_fields", info)
        self.assertEqual(info["completed_from"], {
            "record_id": prior["record_id"], "pending_fields": ["record_id", "provider"],
            "zip_sha256": prior["sha256"], "handoff_sha256": hashlib.sha256(before[1]).hexdigest()})
        for key in ("attachments", "excluded", "known_gaps"):
            self.assertEqual(info[key], prior[key])
        with ZipFile(archive) as src, ZipFile(new) as dst:
            prefix = prior["record_id"] + "/"
            meta = json.loads(src.read(prefix + "meta.json"))
            self.assertEqual(json.loads(dst.read("REAL1/meta.json")),
                             dict(meta, record_id="REAL1", provider="示例组"))
            for item in prior["attachments"]:
                self.assertEqual(dst.read("REAL1/" + item["path"]), src.read(prefix + item["path"]))
        result, _ = strict_qc.inspect(new, handoff=handoff)
        self.assertEqual(result["status"], "needs_review")
        with self.assertRaises(ValueError):
            strict_qc.inspect(new, handoff=handoff, review=review)

    def test_only_deferred_fields_may_change(self):
        for field, fixed in (("record_id", "provider"), ("provider", "record_id")):
            body = record()
            expected = {k: body[k] for k in (field, fixed)}
            body.pop(field)
            archive = self.package(body, field)
            with self.assertRaisesRegex(ValueError, fixed):
                complete(archive, self.home / "invalid", **{**expected, fixed: "OTHER"})
            self.assertFalse((self.home / "invalid").exists())
            one = complete(archive, self.home / (field + "-one"), **{field: expected[field]})
            both = complete(archive, self.home / (field + "-both"), **expected)
            self.assertEqual(one["sha256"], both["sha256"])
        with self.assertRaises(ValueError):
            complete(self.package(record()), self.home / "already", **expected)

    def test_incomplete_unsafe_and_mismatched_input_never_publishes(self):
        archive = self.package(dict(record(3), record_id="", provider=""))
        out = self.home / "new"
        with self.assertRaises(ValueError):
            complete(archive, archive.parent, record_id="REAL1", provider="示例组")
        for code, name in (("REAL1", None), (None, "组名"), ("../A", "组名"), ("CON", "组名"),
                           ("TMP-0123456789ABCDEF", "组名"), ("REAL1", " 待补充 ")):
            with self.subTest(code=code, name=name), self.assertRaises(ValueError):
                complete(archive, out, record_id=code, provider=name)
            self.assertFalse(out.exists())
        ledger = archive.with_name("handoff.json")
        data = json.loads(ledger.read_bytes())
        item, = data["attachments"]
        for edit in (dict(sha256="0" * 64), dict(pending_fields=[]),
                     dict(attachments=[dict(item, sha256="0" * 64)]),
                     dict(attachments=[dict(item, source="../other")])):
            ledger.write_bytes(start.encode(dict(data, **edit)))
            with self.subTest(edit=edit), self.assertRaises(ValueError):
                complete(archive, out, record_id="REAL1", provider="示例组")
            self.assertFalse(out.exists())
        ledger.unlink()
        with self.assertRaisesRegex(ValueError, "handoff.json"):
            complete(archive, out, record_id="REAL1", provider="示例组")
        self.assertFalse(out.exists())
