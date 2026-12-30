"""戶外溫濕度: 中央氣象署開放資料「自動氣象站觀測」的林口站, 每小時一筆。

公開檔案, 不需帳號或金鑰。檔案含全台測站 (約 1.4 MB), 所以上一筆觀測滿 65 分鐘才去抓,
並用 ETag 避免重複下載。存進 env_readings (home=戶外), ts 是測站的觀測時間。
由 keeper.py 開一個獨立執行緒執行, 跟台電 session 無關。
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta

import requests

import env
import storage

URL = "https://cwaopendata.s3.ap-northeast-1.amazonaws.com/Observation/O-A0001-001.json"
STATION_ID = "C0AH50"          # 林口 (新北市林口區, 海拔 275 m)
ROOM = "林口"
CHECK_SECONDS = 600
MIN_AGE = timedelta(minutes=65)  # 觀測每小時一筆, 發布約晚 10～40 分鐘
TW = timedelta(hours=8)

_etag: str | None = None


def _value(v, lo: float, hi: float) -> float | None:
    """氣象署用 -99 之類的值代表缺測, 超出合理範圍一律當成沒有資料。"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if lo <= f <= hi else None


def parse(payload: dict) -> tuple[datetime, float | None, float | None]:
    """→ (觀測時間 (台灣時間, 不帶時區), 溫度, 濕度)"""
    for s in payload["cwaopendata"]["dataset"]["Station"]:
        if s["StationId"] == STATION_ID:
            t = datetime.fromisoformat(s["ObsTime"]["DateTime"])
            if t.tzinfo:
                t = (t - t.utcoffset() + TW).replace(tzinfo=None)
            w = s["WeatherElement"]
            return t, _value(w.get("AirTemperature"), -20, 60), _value(w.get("RelativeHumidity"), 0, 100)
    raise KeyError(f"找不到測站 {STATION_ID}")


def update(now: datetime | None = None) -> str | None:
    """需要時抓一次; 存了新的一筆就回傳說明文字。"""
    global _etag
    con = storage.connect()
    try:
        last = con.execute("SELECT MAX(ts) FROM env_readings WHERE home=? AND room=?",
                           (env.OUTDOOR, ROOM)).fetchone()[0]
        if last and (now or datetime.now()) - datetime.fromisoformat(last) < MIN_AGE:
            return None
        r = requests.get(URL, timeout=(15, 60), headers={"If-None-Match": _etag} if _etag else {})
        if r.status_code == 304:
            return None
        r.raise_for_status()
        ts, temp, hum = parse(r.json())
        _etag = r.headers.get("ETag")
        if (temp is None and hum is None) or (last and ts <= datetime.fromisoformat(last)):
            return None
        env.save(con, [(env.OUTDOOR, ROOM, temp, hum)], ts)
        return f"戶外 {ROOM} {ts:%m-%d %H:%M} {temp}°C {hum}%"
    finally:
        con.close()


def _loop() -> None:
    failing = False
    while True:
        try:
            msg = update()
            if msg:
                print(f"[{datetime.now():%m-%d %H:%M:%S}] {msg}", flush=True)
            failing = False
        except Exception as e:  # noqa: BLE001  氣象資料抓不到不能影響 keeper
            if not failing:
                print(f"[{datetime.now():%m-%d %H:%M:%S}] 戶外溫濕度抓取失敗: {type(e).__name__}: {e}", flush=True)
            failing = True
        time.sleep(CHECK_SECONDS)


def start() -> None:
    threading.Thread(target=_loop, name="outdoor", daemon=True).start()
