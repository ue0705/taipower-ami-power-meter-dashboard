"""戶外溫濕度: 中央氣象署開放資料「自動氣象站觀測」, 每站每小時一筆。

公開檔案, 不需帳號或金鑰。檔案含全台測站 (約 1.4 MB), 所有測站一次抓完; 上一筆觀測滿 65 分鐘才去抓,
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
STATIONS = {                   # 測站代碼: (資料庫裡的名稱, 顯示名稱, 位置, 緯度,經度)
    "C0AH50": ("林口", "林口測站(林口高中)", "新北市林口區，海拔 275 公尺", "25.072181,121.380839"),
    # 文化大學站 2026-12-31 23:00 後缺測, 暫時用天母站, 接在同一條「陽明山」紀錄後面。恢復後換回這行:
    # "A0A460": ("陽明山", "陽明山測站(文化大學)", "臺北市士林區，海拔 424 公尺", "25.136050,121.539870"),
    "C0A9C0": ("陽明山", "天母測站(三玉國小)", "臺北市士林區，海拔 35 公尺（暫代缺測的文化大學站；2026/12/31 以前的紀錄是文化大學站，海拔 424 公尺）",
               "25.117494,121.537169"),
    "C0A9F0": ("內湖", "內湖測站(內湖高工)", "臺北市內湖區，海拔 35 公尺", "25.079422,121.575450"),
}
CHECK_SECONDS = 600
MIN_AGE = timedelta(minutes=65)  # 觀測每小時一筆, 發布約晚 10～40 分鐘
DOWN_AGE = timedelta(hours=4)    # 某站停這麼久就不再為了等它而每 10 分鐘抓, 改為每小時一次
TW = timedelta(hours=8)

_etag: str | None = None
_last_try: datetime | None = None


def _value(v, lo: float, hi: float) -> float | None:
    """氣象署用 -99 之類的值代表缺測, 超出合理範圍一律當成沒有資料。"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if lo <= f <= hi else None


def info() -> dict[str, dict]:
    """名稱 → 測站名稱、位置與連結, 給 dashboard 顯示。座標 (WGS84) 來自觀測檔; 氣象署網頁的 ID 是前 5 碼。"""
    return {name: {"station": station, "place": place,
                   "map": f"https://www.google.com/maps/search/?api=1&query={gps}",
                   "url": f"https://www.cwa.gov.tw/V8/C/W/OBS_Station.html?ID={sid[:5]}"}
            for sid, (name, station, place, gps) in STATIONS.items()}


def parse(payload: dict) -> dict[str, tuple[datetime, float | None, float | None]]:
    """→ {名稱: (觀測時間 (台灣時間, 不帶時區), 溫度, 濕度)}; 檔案裡沒有的測站就略過。"""
    out = {}
    for s in payload["cwaopendata"]["dataset"]["Station"]:
        if s["StationId"] in STATIONS:
            t = datetime.fromisoformat(s["ObsTime"]["DateTime"])
            if t.tzinfo:
                t = (t - t.utcoffset() + TW).replace(tzinfo=None)
            w = s["WeatherElement"]
            out[STATIONS[s["StationId"]][0]] = (
                t, _value(w.get("AirTemperature"), -20, 60), _value(w.get("RelativeHumidity"), 0, 100))
    return out


def _due(last: dict[str, datetime], now: datetime) -> bool:
    if _last_try is None or now - _last_try >= MIN_AGE:
        return True
    return any(MIN_AGE <= now - t < DOWN_AGE for t in last.values())


def update(now: datetime | None = None) -> str | None:
    """需要時抓一次; 有存新的觀測就回傳說明文字。"""
    global _etag, _last_try
    now = now or datetime.now()
    con = storage.connect()
    try:
        last = {room: datetime.fromisoformat(ts) for room, ts in con.execute(
            "SELECT room, MAX(ts) FROM env_readings WHERE home=? GROUP BY room", (env.OUTDOOR,))}
        if not _due(last, now):
            return None
        r = requests.get(URL, timeout=(15, 60), headers={"If-None-Match": _etag} if _etag else {})
        if r.status_code == 304:
            _last_try = now
            return None
        r.raise_for_status()
        obs = parse(r.json())
        if not obs:
            raise KeyError("檔案裡沒有設定的測站")
        _etag, _last_try = r.headers.get("ETag"), now
        saved = []
        for name, *_ in STATIONS.values():
            ts, temp, hum = obs.get(name, (None, None, None))
            if ts is None or (temp is None and hum is None) or (name in last and ts <= last[name]):
                continue
            env.save(con, [(env.OUTDOOR, name, temp, hum)], ts)
            saved.append(f"{name} {ts:%H:%M} {temp}°C {hum}%")
        return "戶外 " + "; ".join(saved) if saved else None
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
