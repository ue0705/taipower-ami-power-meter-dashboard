"""Tapo 智慧插座 (P110M 等): 區網本地讀取電壓/電流/功率, 以及開關。

用 python-kasa 走插座的本地協定 (KLAP), 不經過雲端。
插座要在 Tapo App 打開「第三方相容性」, 新韌體預設的 TPAP 加密 python-kasa 不支援。

設定 (.env, 不進 git):
  TAPO_HOST       插座 IP (建議在路由器設 DHCP 保留)
  TAPO_USERNAME   Tapo 帳號 (email)
  TAPO_PASSWORD   Tapo 密碼
  TAPO_NAME       顯示名稱 (選填, 預設用 Tapo App 裡的名稱)

注意: 插座回傳的資料裡有 Matter 配對碼, 這裡只挑需要的欄位, 不會寫進 log 或資料庫。
"""
from __future__ import annotations

import asyncio
import os
from datetime import datetime
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent / ".env")
except ImportError:
    pass

TIMEOUT = 10          # 秒; 連線 + 握手 + 查詢


def enabled() -> bool:
    return bool(os.getenv("TAPO_HOST") and os.getenv("TAPO_USERNAME") and os.getenv("TAPO_PASSWORD"))


def host() -> str:
    return os.getenv("TAPO_HOST", "")


def _credentials():
    from kasa import Credentials
    return Credentials(os.environ["TAPO_USERNAME"], os.environ["TAPO_PASSWORD"])


async def connect():
    """找到插座並完成握手; 回傳 kasa Device (呼叫端負責 disconnect)。"""
    from kasa import Discover
    dev = await Discover.discover_single(host(), credentials=_credentials(), timeout=TIMEOUT)
    await asyncio.wait_for(dev.update(), TIMEOUT)
    return dev


def snapshot(dev) -> dict:
    """從已 update() 的 Device 挑出要存的欄位。"""
    from kasa import Module
    e = dev.modules.get(Module.Energy)

    def val(attr):
        try:
            v = getattr(e, attr) if e else None
            return None if v is None else float(v)
        except Exception:  # noqa: BLE001  韌體不支援某欄位時
            return None

    return {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "name": os.getenv("TAPO_NAME") or dev.alias or "Tapo",
        "is_on": bool(dev.is_on),
        "power_w": val("current_consumption"),
        "voltage_v": val("voltage"),
        "current_a": val("current"),
        "today_kwh": val("consumption_today"),
        "month_kwh": val("consumption_this_month"),
    }


async def _read_once() -> dict:
    dev = await connect()
    try:
        return snapshot(dev)
    finally:
        await dev.disconnect()


async def _set_once(on: bool) -> dict:
    dev = await connect()
    try:
        await asyncio.wait_for(dev.turn_on() if on else dev.turn_off(), TIMEOUT)
        await asyncio.sleep(1)                 # 讓功率讀數跟上
        await asyncio.wait_for(dev.update(), TIMEOUT)
        return snapshot(dev)
    finally:
        await dev.disconnect()


def read() -> dict:
    """同步版: 讀一次 (給網頁用)。"""
    return asyncio.run(_read_once())


def set_state(on: bool) -> dict:
    """同步版: 開或關, 回傳切換後的讀數。"""
    return asyncio.run(_set_once(on))
