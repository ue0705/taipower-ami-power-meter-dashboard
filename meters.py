"""電號設定: 從環境變數 / .env 的 AMI_METERS 讀取, 不寫死在程式裡 (電號屬於個資)。

格式 (逗號分隔, 每筆 電號:名稱:電價):
    AMI_METERS=01234567890:林口:tou2,09876543210:陽明山:tiered
電價: tou2 = 表燈簡易型二段式時間電價 (每月抄表); tiered = 累進電價 (雙月抄表)
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

try:  # Mac 開發時從 .env 讀; 容器裡由 compose 的 env_file 帶入
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent / ".env")
except ImportError:
    pass

TARIFFS = ("tou2", "tiered")


def _parse(raw: str) -> list[tuple[str, str, str]]:
    out = []
    for item in filter(None, (x.strip() for x in raw.split(","))):
        parts = [p.strip() for p in item.split(":")]
        if len(parts) != 3 or not parts[0].isdigit() or parts[2] not in TARIFFS:
            raise ValueError(f"AMI_METERS 格式錯誤: {item!r} (應為 電號:名稱:tou2|tiered)")
        out.append(tuple(parts))
    return out


_ENTRIES = _parse(os.getenv("AMI_METERS", ""))
if not _ENTRIES:
    print("⚠️  沒有設定 AMI_METERS (見 .env.example), 目前沒有任何電號", file=sys.stderr)

NAMES: dict[str, str] = {c: n for c, n, _ in _ENTRIES}      # 電號 → 名稱
TARIFF: dict[str, str] = {c: t for c, _, t in _ENTRIES}     # 電號 → tou2 / tiered
TOU_CUST: str | None = next((c for c, _, t in _ENTRIES if t == "tou2"), None)   # 尖峰警示用
