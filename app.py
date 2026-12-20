"""海关缉私嫌疑人筛查综合系统唯一入口程序。"""
from __future__ import annotations

import asyncio

from app.application import run_servers


def main() -> None:
    asyncio.run(run_servers())


if __name__ == "__main__":
    main()
