"""Optional v11 ExecStart adapter. Bind APP_RELEASE_SHA to the actual process cwd."""

import os
from pathlib import Path
import re
import sys

ROOT = Path("/home/f202500309/class-vision-app")


def start(root, python):
    directory = Path.cwd()
    if (directory.parent != root / "releases" or not re.fullmatch("[0-9a-f]{40}", directory.name)
            or (root / "current").resolve(strict=True) != directory or not python.is_absolute()
            or python.resolve(strict=True).is_relative_to(root / "releases")):
        raise SystemExit("invalid v11 launch path")
    for key in ("APP_STORAGE_DIR", "APP_WORKSPACE_DIR", "APP_DB_PATH"):
        if key == "APP_DB_PATH" and not os.getenv(key):
            continue
        path = Path(os.getenv(key, ""))
        if not path.is_absolute() or path.resolve().is_relative_to(root / "releases"):
            raise SystemExit("invalid v11 persistent path")
    os.environ.update(APP_RELEASE_SHA=directory.name, APP_HOST="127.0.0.1", APP_PORT="18000",
                      WS_PORT="8001", APP_PUBLIC_MODE="1")
    os.execv(python, [str(python), "-E", "-s", "-B", "app.py"])


if __name__ == "__main__":
    start(ROOT, Path(sys.argv[1]))
