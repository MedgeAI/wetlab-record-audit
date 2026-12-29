"""Verify an extracted transfer and recover original bytes."""
import argparse
import hashlib
import json
from pathlib import Path
import tempfile
from zipfile import BadZipFile, ZipFile

if __package__:
    from . import start
    from .finish import INDEX, check_output, check_paths
else:
    import start
    from finish import INDEX, check_output, check_paths

parse, require, text = start.parse, start.require, start.text


def restore(folder, out):
    """Verify an extracted transfer and recover originals without trusting stored paths."""
    check_output(out, folder)
    files = set(start.files(folder))
    require(INDEX in files, "缺交接索引")
    index = parse((folder / INDEX).read_bytes())
    require(index.get("version") == 1 and isinstance(index.get("files"), dict), "交接索引格式异常")
    checksum = index.pop("index_sha256", None)
    require(checksum == hashlib.sha256(start.encode(index)).hexdigest(), "交接索引发生变化")
    require(files == set(index["files"]) | {INDEX}, "解压文件与交接索引不一致")
    check_paths(files)
    for path, sha in index["files"].items():
        with (folder / path).open("rb") as f:
            require(start.digest(f) == sha, "交接文件摘要不符 " + path)
    rows = index["originals"]
    require(isinstance(rows, list) and rows, "没有原件目录")
    check_paths(row["path"] for row in rows)
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        stage = Path(tmp) / "originals"
        for row in rows:
            name, source = row["path"], row["file"]
            require(source in index["files"], "原件位置未登记")
            target = stage / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as dst:
                if "member" in row:
                    with ZipFile(folder / source) as z, z.open(row["member"]) as src:
                        sha = start.digest(src, dst)
                else:
                    with (folder / source).open("rb") as src:
                        sha = start.digest(src, dst)
            require(sha == row["sha256"] and target.stat().st_size == row["size"], "原件还原失败 " + name)
        require(not out.exists() and not out.is_symlink(), "不能覆盖已有还原目录")
        stage.rename(out)
    return {"status": "restored", "originals": len(rows), "folder": str(out)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path, help="解压后的交接目录")
    parser.add_argument("--out", type=Path, required=True, help="新建的还原目录")
    args = parser.parse_args()
    try:
        result = restore(args.folder, args.out)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, BadZipFile, RuntimeError, EOFError) as exc:
        print(json.dumps({"status": "input_error", "detail": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
