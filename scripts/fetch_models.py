"""Download the configured weights and verify their digests before use."""

import argparse
import hashlib
import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def digest(file: Path) -> str:
    with file.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", type=Path, default=ROOT / "models")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    manifest = json.loads((ROOT / "scripts" / "models.json").read_text(encoding="utf-8"))
    args.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    for entry in manifest:
        target = args.directory / entry["file"]
        if target.is_file() and digest(target) == entry["sha256"]:
            print(f"{target.name} OK")
            continue
        if args.check:
            raise SystemExit(f"权重缺失或校验失败 {target.name}")
        temporary = target.with_suffix(target.suffix + ".part")
        try:
            subprocess.run(["curl", "--http1.1", "-fLsS", "--retry", "3", "--retry-all-errors",
                            "--max-time", "180", "-o", str(temporary), entry["source"]], check=True)
            if digest(temporary) != entry["sha256"]:
                raise SystemExit(f"下载内容校验失败 {target.name}")
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)
        print(f"{target.name} OK")


if __name__ == "__main__":
    main()
