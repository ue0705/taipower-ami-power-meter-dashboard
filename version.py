"""程式版本。每次修改程式時把 VERSION 往上加 (例 1.0.10 -> 1.0.11)。

BUILD_TIME = 專案原始碼 (*.py, templates/) 最後修改時間, 伺服器啟動時計算。
"""
from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path

VERSION = "1.0.38"

ROOT = Path(__file__).resolve().parent


def build_time() -> datetime:
    if os.getenv("AMI_BUILD_TIME"):                      # Docker build 時帶入
        return datetime.fromisoformat(os.getenv("AMI_BUILD_TIME"))
    files = list(ROOT.glob("*.py")) + list((ROOT / "templates").glob("*"))
    return datetime.fromtimestamp(max(f.stat().st_mtime for f in files if f.is_file()))
