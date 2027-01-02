"""从固定清单生成两份独立技能。仅 --sync 会刷新供方目录的共享副本。"""
import argparse
import hashlib
import re
from pathlib import Path
import stat
import tempfile
from zipfile import ZipFile, ZipInfo


ROOT = Path(__file__).absolute().parents[1]
AUDIT = "wetlab-record-audit"
HANDOFF = "wetlab-record-handoff"
SUPPLIER = ROOT / "skills" / HANDOFF

# Never discover payloads via directory walks or Git. These two files differ by role.
ENTRY = ("SKILL.md", "agents/openai.yaml")
SHARED = (
    "scripts/start.py",
    "scripts/finish.py",
    "scripts/record_format.py",
    "scripts/delivery_fields.py",
    "scripts/preflight.py",
    "references/schema.md",
    "references/meta.schema.json",
)
INTERNAL = (
    "scripts/audit_controls.py",
    "scripts/boundaries.py",
    "scripts/final_acceptance.py",
    "scripts/final_documents.py",
    "scripts/final_tables.py",
    "scripts/final_signals.py",
    "scripts/final_evidence.py",
    "references/final-acceptance.md",
    "scripts/bio_profile.py",
    "scripts/check_feedback.py",
    "scripts/check_meta_evidence.py",
    "scripts/complete_admin.py",
    "scripts/fact_review.py",
    "scripts/intake.py",
    "scripts/page_index.py",
    "scripts/rework_lint.py",
    "scripts/review_checks.py",
    "scripts/review_focus.py",
    "scripts/review_queue.py",
    "scripts/restore.py",
    "scripts/review_sheet.py",
    "scripts/strict_qc.py",
    "scripts/verify_case_zip.py",
    "references/bio-profile.md",
    "references/boundaries.md",
    "references/field-decisions.md",
    "references/flow-cytometry.md",
    "references/gel-lanes.md",
    "references/intake.md",
    "references/photometry.md",
    "references/review-queue.md",
    "references/sanger-returns.md",
    "references/strict-qc.md",
    "references/strict-review.md",
    "references/submission-checklist.md",
)


def checked(path):
    """Reject links, junctions and special files before reading or creating paths."""
    path = path.absolute()
    for item in (*reversed(path.parents), path):
        try:
            info = item.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(f"不允许链接或重解析点 {item}")
        if item == path and not stat.S_ISREG(info.st_mode):
            raise ValueError(f"目标已存在或不是普通文件 {path}")
    return path


def normalized(data):
    # All allowlisted files are UTF-8 text. Git may check them out with CRLF.
    return data.decode("utf-8").replace("\r\n", "\n").encode("utf-8")


def read_files(base, names):
    return {name: normalized(checked(base / name).read_bytes()) for name in names}


def shared_files(sync):
    originals = {name: checked(ROOT / name).read_bytes() for name in SHARED}
    files = {name: normalized(data) for name, data in originals.items()}
    targets = {name: checked(SUPPLIER / name) for name in SHARED}
    for name, target in targets.items():
        current = target.read_bytes() if target.exists() else None
        if sync and current != originals[name]:
            target.parent.mkdir(parents=True, exist_ok=True)
            # Replace the copy, never edit another file via a hard link.
            with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
                copy = Path(tmp) / target.name
                copy.write_bytes(originals[name])
                copy.replace(target)
            current = target.read_bytes()
        if current is None or normalized(current) != files[name]:
            raise ValueError(f"共享副本缺失或过期 {name}，请运行 python tools/build_skills.py --sync")
    return files


def check_public_text(files):
    """Keep the public entry point focused on a complete and verifiable handoff."""
    terms = re.compile(
        r"wetlab-record-audit|boundaries\.(?:py|md)|同包另一个问题|属于其他问题|同包中回答其他问题|独立实验数|"
        r"一包多交|一拆多|(?:单包|一包|一个包|每包).{0,18}(?:多项|多份|多条)|"
        r"拆(?:分|成|出|为).{0,12}(?:多份|多条|多项|独立实验)|可新增份数|"
        r"收件方|收件团队|接收方|接收团队|内部编号|平台运营|返修|回执|质检|验收数|计交|审核底稿|评分|内部信息|内部字段|内部对照|内部审稿|pending_admin|strict_qc|submitted|待接收方",
        re.IGNORECASE)
    for name, data in files.items():
        if terms.search(data.decode("utf-8")):
            raise ValueError("供方材料含收件端内容，请核对 " + name)


def write_skill(out, skill, files):
    archive = out / (skill + ".zip")
    with ZipFile(archive, "x") as package:
        for name, data in sorted(files.items()):
            path = out / skill / name
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as f:
                f.write(data)
            # ZipInfo defaults to 1980-01-01 and ZIP_STORED, independent of zlib.
            entry = ZipInfo(f"{skill}/{name}")
            entry.create_system = 3
            entry.external_attr = (stat.S_IFREG | 0o644) << 16
            package.writestr(entry, data)
    print(hashlib.sha256(archive.read_bytes()).hexdigest(), archive.name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sync", action="store_true", help="从根目录更新共享副本")
    parser.add_argument("--out", type=Path, help="新建的交付目录，省略时只检查或同步共享副本")
    args = parser.parse_args()
    try:
        if args.out is not None:
            out = checked(args.out)
            if out.exists():
                raise ValueError(f"请使用新的交付目录 {out}")
            audit = read_files(ROOT, ENTRY + INTERNAL)
        supplier = read_files(SUPPLIER, ENTRY)
        shared = shared_files(args.sync)
        check_public_text({**supplier, **shared})
        if args.out is not None:
            out.mkdir(parents=True, mode=0o700)
            write_skill(out, AUDIT, {**audit, **shared})
            write_skill(out, HANDOFF, {**supplier, **shared})
    except (ValueError, OSError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
