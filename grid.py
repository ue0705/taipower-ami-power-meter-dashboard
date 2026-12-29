"""台電全台即時供電資訊與供電燈號 (首頁頁首用)。

資料來源是台電開放資料 (本日電力供需預測資訊), 不需登入, 跟使用者的台電帳號/session 無關。
只在有人開網頁時才抓, 結果快取 10 分鐘 (台電每 10 分鐘更新一次); 沒有背景輪詢。
"""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime

import requests

URL = "https://service.taipower.com.tw/data/opendata/apply/file/d006020/001.json"
TTL = 600          # 成功的結果快取秒數
RETRY = 60         # 抓失敗後多久才再試
STALE_MINUTES = 40  # 台電的發布時間落後這麼久就標示「資料未更新」

# 燈號: 台電「今日預估尖峰備轉容量率」頁的定義
LIGHTS = {
    "G": "供電充裕", "Y": "供電吃緊", "O": "供電警戒", "R": "限電警戒", "B": "限電準備",
}

_lock = threading.Lock()
_cache: dict | None = None
_next_fetch = 0.0


def _num(v) -> float | None:
    try:
        return float(str(v).replace(",", "").strip())
    except ValueError:
        return None


def parse(payload: dict) -> dict:
    rec: dict = {}
    for r in payload["records"]:
        rec.update(r)
    y, m, d, hm = _split_time(rec["publish_time"])
    code = str(rec.get("fore_peak_resv_indicator", "")).strip().upper()
    return {
        "updated": datetime(y, m, d, *hm).isoformat(timespec="minutes"),
        "light": code if code in LIGHTS else None,
        "light_name": LIGHTS.get(code),
        "load": _num(rec.get("curr_load")),                       # 萬瓩
        "util_rate": _num(rec.get("curr_util_rate")),             # %
        "peak_load": _num(rec.get("fore_peak_dema_load")),
        "max_supply": _num(rec.get("fore_maxi_sply_capacity")),
        "reserve": _num(rec.get("fore_peak_resv_capacity")),
        "reserve_rate": _num(rec.get("fore_peak_resv_rate")),
        "peak_range": str(rec.get("fore_peak_hour_range", "")).strip(),
    }


def _split_time(s: str):
    """'115.12.29(二)15:50' → (2026, 12, 29, (15, 50))"""
    day, rest = s.split("(", 1)
    y, m, d = (int(x) for x in day.split("."))
    hh, mm = rest.split(")", 1)[1].strip().split(":")[:2]
    return y + 1911, m, d, (int(hh), int(mm))


def _fetch() -> dict:
    r = requests.get(URL, timeout=10)
    r.raise_for_status()
    return parse(json.loads(r.content.decode("utf-8-sig")))


def status(now: datetime | None = None) -> dict | None:
    """回傳最新資料; 抓不到時沿用上一次的, 從沒成功過則是 None。"""
    global _cache, _next_fetch
    with _lock:
        if time.time() >= _next_fetch:
            try:
                _cache, _next_fetch = _fetch(), time.time() + TTL
            except (requests.RequestException, ValueError, KeyError, IndexError) as e:
                print(f"grid: 抓不到台電供電資訊 ({type(e).__name__})", flush=True)
                _next_fetch = time.time() + RETRY
        data = _cache
    if data is None:
        return None
    age = ((now or datetime.now()) - datetime.fromisoformat(data["updated"])).total_seconds() / 60
    return {**data, "stale": age > STALE_MINUTES}
