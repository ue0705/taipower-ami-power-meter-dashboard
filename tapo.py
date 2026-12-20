"""Tapo 智慧插座 (P110M 等): 區網本地讀取電壓/電流/功率, 以及開關。

用 python-kasa 走插座的本地協定 (KLAP), 不經過雲端。
插座要在 Tapo App 打開「第三方相容性」, 新韌體預設的 TPAP 加密 python-kasa 不支援。

設定 (.env, 不進 git):
  TAPO_HOST       插座 IP, 多顆用逗號分隔 (例 192.168.1.20,192.168.1.21; 建議在路由器設 DHCP 保留)
  TAPO_USERNAME   Tapo 帳號 (email)
  TAPO_PASSWORD   Tapo 密碼
  TAPO_NAME       顯示名稱 (選填, 只在單顆插座時有效; 預設用 Tapo App 裡的名稱)
  多顆插座共用同一組 Tapo 帳密。
  TAPO_GUARD      必須常開的插座 IP (逗號分隔; 例如冰箱、NAS)。關掉時要輸入 GUARD_PHRASE 才會執行
                  (前端和 API 都會檢查)。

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
GUARD_PHRASE = "yes pls off"


def hosts() -> list[str]:
    return [h.strip() for h in os.getenv("TAPO_HOST", "").split(",") if h.strip()]


def guarded() -> set[str]:
    return {h.strip() for h in os.getenv("TAPO_GUARD", "").split(",") if h.strip()}


def enabled() -> bool:
    return bool(hosts() and os.getenv("TAPO_USERNAME") and os.getenv("TAPO_PASSWORD"))


def _credentials():
    from kasa import Credentials
    return Credentials(os.environ["TAPO_USERNAME"], os.environ["TAPO_PASSWORD"])


async def connect(host: str):
    """找到插座並完成握手; 回傳 kasa Device (呼叫端負責 disconnect)。"""
    from kasa import Discover
    dev = await Discover.discover_single(host, credentials=_credentials(), timeout=TIMEOUT)
    await asyncio.wait_for(dev.update(), TIMEOUT)
    return dev


def snapshot(dev, host: str) -> dict:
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
        "host": host,
        "name": (len(hosts()) == 1 and os.getenv("TAPO_NAME")) or dev.alias or host,
        "is_on": bool(dev.is_on),
        "power_w": val("current_consumption"),
        "voltage_v": val("voltage"),
        "current_a": val("current"),
        "today_kwh": val("consumption_today"),
        "month_kwh": val("consumption_this_month"),
    }


async def _read_once(host: str) -> dict:
    dev = await connect(host)
    try:
        return snapshot(dev, host)
    finally:
        await dev.disconnect()


async def _set_once(host: str, on: bool) -> dict:
    dev = await connect(host)
    try:
        await asyncio.wait_for(dev.turn_on() if on else dev.turn_off(), TIMEOUT)
        await asyncio.sleep(1)                 # 讓功率讀數跟上
        await asyncio.wait_for(dev.update(), TIMEOUT)
        return snapshot(dev, host)
    finally:
        await dev.disconnect()


async def _energy_data(dev, start: datetime, end: datetime, interval: int) -> list:
    """插座自己記的用電 (Wh)。interval 60: 從 start 那天 00:00 起 24 小時; 1440: 從 start 那個月 1 號起約 3 個月;
    43200: 從 start 那年 1 月起 12 個月。end 不可超出該段 (例如跨年) 也不可超過現在, 否則插座回 PARAMS_ERROR。
    查不到 (太舊、參數不合) 就回空的。"""
    end = min(end, datetime.now())
    try:
        r = await asyncio.wait_for(dev.protocol.query({"get_energy_data": {
            "start_timestamp": int(start.timestamp()), "end_timestamp": int(end.timestamp()), "interval": interval}}), TIMEOUT)
    except Exception:  # noqa: BLE001
        return []
    return (r.get("get_energy_data") or {}).get("data") or []


async def energy_history(dev, backfill: bool = False) -> dict:
    """回傳 {'hour': {YYYY-MM-DDTHH: wh}, 'day': {YYYY-MM-DD: wh}, 'month': {YYYY-MM: wh}}, 只含到現在為止的。
    平常抓昨天/今天的每小時、上個月起的每日、今年與去年的每月; backfill=True 時每日從去年 1 月補起。"""
    from datetime import timedelta
    now = datetime.now()
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    out = {"hour": {}, "day": {}, "month": {}}
    for day in (today - timedelta(days=1), today):
        for i, wh in enumerate(await _energy_data(dev, day, day + timedelta(hours=23, minutes=59), 60)):
            t = day + timedelta(hours=i)
            if t <= now:
                out["hour"][t.strftime("%Y-%m-%dT%H")] = wh
    # 每日: 一次查一個月 (從 1 號到月底), 避免跨段
    y, m = (now.year - 1, 1) if backfill else ((now.year, now.month - 1) if now.month > 1 else (now.year - 1, 12))
    while (y, m) <= (now.year, now.month):
        first = datetime(y, m, 1)
        nxt = datetime(y + (m == 12), m % 12 + 1, 1)
        for i, wh in enumerate(await _energy_data(dev, first, nxt - timedelta(seconds=1), 1440)):
            d = first + timedelta(days=i)
            if d < nxt and d <= now:
                out["day"][d.strftime("%Y-%m-%d")] = wh
        y, m = nxt.year, nxt.month
    for year in (now.year - 1, now.year):
        data = await _energy_data(dev, datetime(year, 1, 1), datetime(year, 12, 31, 23, 59), 43200)
        for i, wh in enumerate(data[:12]):
            if (year, i + 1) <= (now.year, now.month):
                out["month"][f"{year}-{i + 1:02d}"] = wh
    for unit in ("day", "month"):          # 插座開始記錄之前的 0 不存 (每日約只保留 90 天, 每月較久)
        for k in sorted(out[unit]):
            if out[unit][k]:
                break
            del out[unit][k]
    return out


def read(host: str) -> dict:
    """同步版: 讀一次 (給網頁用)。"""
    return asyncio.run(_read_once(host))


def set_state(host: str, on: bool) -> dict:
    """同步版: 開或關, 回傳切換後的讀數。"""
    return asyncio.run(_set_once(host, on))
