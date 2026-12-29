"""Build and run both skills without Git, project imports or third-party packages."""
import json
import shutil
import subprocess
import sys
from zipfile import ZipFile

from tests.test_schema import PackageFixture, record
from tools.build_skills import AUDIT, HANDOFF, ROOT, SHARED


BUILD = "tools/build_skills.py"
EXTERNAL_FILES = {
    "SKILL.md", "agents/openai.yaml", "references/schema.md", "references/meta.schema.json",
    "scripts/start.py", "scripts/finish.py", "scripts/record_format.py", "scripts/preflight.py", "scripts/delivery_fields.py",
}


class DistributionTests(PackageFixture):
    def cli(self, cwd, *args, code=0):
        result = subprocess.run([sys.executable, "-E", "-S", "-B", "-X", "utf8", *args],
                                cwd=cwd, encoding="utf-8", capture_output=True)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result.stdout

    def test_packages_stand_alone_and_match_folders(self):
        out = self.home / "delivery"
        self.cli(ROOT, BUILD, "--out", out)
        self.assertEqual({p.name for p in out.iterdir()}, {AUDIT, HANDOFF, AUDIT + ".zip", HANDOFF + ".zip"})
        for role in (HANDOFF, AUDIT):
            folder = out / role
            files = {p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()}
            if role == HANDOFF:
                self.assertEqual(files, EXTERNAL_FILES)
            self.assertIn(f"\nname: {role}\n", (folder / "SKILL.md").read_text(encoding="utf-8"))
            with ZipFile(out / (role + ".zip")) as z:
                self.assertEqual(z.namelist(), [f"{role}/{f}" for f in sorted(files)])
                for f in files:
                    data = (folder / f).read_bytes()
                    self.assertNotIn(b"\r\n", data)
                    self.assertEqual(z.read(f"{role}/{f}"), data)
                z.extractall(self.home / role)
        for f in SHARED:
            self.assertEqual((out / AUDIT / f).read_bytes(), (out / HANDOFF / f).read_bytes())

        self.form.write_text(json.dumps(record(3)), encoding="utf-8")
        supplier = self.home / HANDOFF / HANDOFF
        source = ("scripts/start.py", self.src, "--meta", self.form)
        self.assertEqual(json.loads(self.cli(supplier, *source, "--preview"))["status"], "preview")
        case = self.home / "case"
        self.cli(supplier, *source, "--out", case)
        archive = case / "DEMO_1.zip"
        review = self.home / "review"
        self.cli(self.home / AUDIT / AUDIT, "scripts/intake.py", archive, "--out", review, code=3)
        for f in ("queue.json", "001/review.json", "001/result.json"):
            self.assertTrue((review / f).is_file(), f)
        sheet = json.loads((review / "001/review.json").read_bytes())
        self.assertEqual(sheet["zip_sha256"], json.loads((case / "handoff.json").read_bytes())["sha256"])
        work = self.home / "selected"
        shutil.copytree(case, work / "已整理/case")
        batch = self.home / "交接.zip"
        packed = self.cli(supplier, "scripts/finish.py", "pack", self.src, work, "--out", batch)
        self.assertEqual(json.loads(packed)["ready"], 1)
        received, restored = self.home / "received", self.home / "restored"
        with ZipFile(batch) as z:
            z.extractall(received)
        self.cli(self.home / AUDIT / AUDIT, "scripts/finish.py", "restore", received, "--out", restored)
        self.assertEqual(self.raw.read_bytes(), (restored / self.raw.relative_to(self.src)).read_bytes())

    def test_reproducible_without_git_or_unlisted_files_and_sync_is_explicit(self):
        base = self.home / "base"
        self.cli(ROOT, BUILD, "--out", base)
        root = base / AUDIT
        supplier = root / "skills" / HANDOFF
        shutil.copytree(base / HANDOFF, supplier)
        (root / "tools").mkdir()
        shutil.copyfile(ROOT / BUILD, root / BUILD)
        for location in (root, supplier):
            for name in ("references/private.md", "scripts/extra.py"):
                (location / name).write_bytes(b"do not distribute")
        canonical = root / "scripts/start.py"
        canonical.write_bytes(canonical.read_bytes().replace(b"\n", b"\r\n"))
        out = self.home / "second"
        self.cli(root, BUILD, "--out", out)
        for role in (AUDIT, HANDOFF):
            archive = role + ".zip"
            self.assertEqual((base / archive).read_bytes(), (out / archive).read_bytes())
        self.cli(root, BUILD, "--out", out, code=2)
        copy = supplier / "scripts/start.py"
        copy.write_bytes(b"stale")
        self.cli(root, BUILD, "--out", self.home / "third", code=2)
        self.assertFalse((self.home / "third").exists())
        self.assertEqual(copy.read_bytes(), b"stale")
        self.cli(root, BUILD, "--sync")
        self.assertEqual(copy.read_bytes(), canonical.read_bytes())
        self.assertEqual((supplier / "SKILL.md").read_bytes(), (base / HANDOFF / "SKILL.md").read_bytes())
        self.assertEqual((supplier / "scripts/extra.py").read_bytes(), b"do not distribute")

    def test_public_notes_reject_receiving_rules_in_docs_or_scripts(self):
        from tools.build_skills import check_public_text
        check_public_text({"SKILL.md": "按原件核对实际过程和结果。".encode()})
        for note in ("wetlab-record-audit", "references/boundaries.md", "一个包可有多项独立实验",
                     "可拆成多份记录", "同包另一个问题", "收件方", "接收方", "内部编号", "返修回执",
                     "AI 质检", "审核底稿", "评分", "内部信息", "内部字段", "内部对照",
                     "pending_admin", "strict_qc", "待接收方补录"):
            with self.subTest(note=note), self.assertRaises(ValueError):
                check_public_text({"scripts/start.py": note.encode()})

    def test_reject_linked_output_and_sync_parent(self):
        root = self.home / "source"
        for f in (BUILD, *SHARED):
            (root / f).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / f, root / f)
        link = root / "skills" / HANDOFF
        link.parent.mkdir()
        if sys.platform == "win32":
            import _winapi
            _winapi.CreateJunction(str(self.src), str(link))
        else:
            link.symlink_to(self.src, target_is_directory=True)
        self.cli(ROOT, BUILD, "--out", link / "delivery", code=2)
        self.assertFalse((self.src / "delivery").exists())
        self.cli(root, BUILD, "--sync", code=2)
        self.assertFalse((self.src / "scripts").exists())
