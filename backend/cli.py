import argparse
import getpass
import json
import os
import sys
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import select

from .accounts import AccountCreate
from .db import Account, cleanup, engine, log, prepare_storage, remove_files, write
from .security import password_hash, presets
from .settings import ROOT


def migrate() -> None:
    prepare_storage()
    configuration = Config(str(ROOT / "alembic.ini"))
    command.upgrade(configuration, "head")
    with write() as db:
        presets(db)


def bootstrap(username: str, use_stdin: bool) -> None:
    password = sys.stdin.readline().rstrip("\r\n") if use_stdin else getpass.getpass("管理员密码：")
    if not use_stdin and getpass.getpass("确认密码：") != password:
        raise SystemExit("两次密码输入不一致")
    try:
        data = AccountCreate(username=username, password=password, role_id="administrator")
    except ValueError:
        raise SystemExit("用户名需为 2–48 位英数字或 ._-，密码需为 10–128 位") from None
    hashed = password_hash(data.password)
    with write() as db:
        if db.scalar(select(Account.id).where(Account.username == username)):
            raise SystemExit("账号已存在")
        account = Account(username=data.username, password=hashed, role_id=data.role_id)
        db.add(account)
        db.flush()
        log(db, "cli", "account.bootstrap", account.id)
    print(f"已创建管理员 {username}")


def calibrate(manifest: Path) -> None:
    from .runtime import gallery
    from .vision import MARGIN, Vision, decode, scores

    rows = json.loads(manifest.read_text(encoding="utf-8"))
    templates = gallery()
    model = Vision()
    if not templates or not rows or not any(row["code"] is None for row in rows):
        raise SystemExit("需要生效模板及包含未建档样本的标定清单")
    observations = []
    for row in rows:
        faces = model.process(decode((manifest.parent / row["file"]).read_bytes()))
        expected = row["code"]
        if expected is not None and expected not in {entry.code for entry in templates}:
            raise SystemExit(f"标定清单包含无效档案编号 {expected}")
        if len(faces) != 1 or faces[0].vector is None:
            observations.append((expected, None, None))
            continue
        ranked = scores(faces[0].vector, templates)
        best, entry = ranked[0]
        margin = best - ranked[1][0] if len(ranked) > 1 else 2
        observations.append((expected, entry.code if margin >= MARGIN else None, best))
    if not any(expected is not None for expected, _, _ in observations):
        raise SystemExit("标定清单还需要已建档样本")
    trials = []
    for step in range(350, 851, 5):
        threshold = step / 1000
        pairs = [(expected, code if score is not None and score >= threshold else None)
                 for expected, code, score in observations]
        false_matches = sum(actual is not None and actual != expected for expected, actual in pairs)
        misses = sum(expected is not None and expected != actual for expected, actual in pairs)
        trials.append((false_matches, misses, abs(threshold - 0.363), threshold))
    false_matches, misses, _, threshold = min(trials)
    print(json.dumps({"FACE_THRESHOLD": threshold, "samples": len(rows),
                      "false_matches": false_matches, "misses": misses}, ensure_ascii=False))


def main() -> None:
    parser = argparse.ArgumentParser(description="临澜港视觉分析管理命令")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("migrate")
    admin = commands.add_parser("bootstrap-admin")
    admin.add_argument("username")
    admin.add_argument("--password-stdin", action="store_true")
    clean = commands.add_parser("purge-demo")
    clean.add_argument("--confirm", action="store_true", required=True)
    calibration = commands.add_parser("calibrate")
    calibration.add_argument("manifest", type=Path)
    if os.name != "nt":
        os.umask(0o077)
    args = parser.parse_args()
    if args.command == "migrate":
        migrate()
    elif args.command == "bootstrap-admin":
        migrate()
        bootstrap(args.username, args.password_stdin)
    elif args.command == "purge-demo":
        with write() as db:
            files = cleanup(db, demo=True)
        remove_files(files)
        with engine.connect() as connection:
            busy, _, _ = connection.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)").one()
        if busy:
            raise SystemExit("已清理演示记录。请停止仍在使用数据库的服务后再次运行以清理事务日志。")
        print(f"已清理演示记录和 {len(files)} 个关联文件")
    elif args.command == "calibrate":
        calibrate(args.manifest)


if __name__ == "__main__":
    main()
