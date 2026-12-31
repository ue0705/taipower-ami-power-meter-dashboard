"""台電全台即時供電資訊與供電燈號 (首頁頁首與「全台供電」圖表)。

資料來源是台電開放資料 (本日電力供需預測資訊), 不需登入, 跟使用者的台電帳號/session 無關。
台電每 10 分鐘更新一次。頁首: 有人開網頁才抓, 快取 10 分鐘 (status)。
圖表: keeper.py 開一個獨立執行緒, 每小時抓一筆存進 grid_readings (start);
連續 24 次沒有新資料就發一次通知 (台電改格式、網站掛掉或停止更新)。
"""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta

import requests

import storage

URL = "https://service.taipower.com.tw/data/opendata/apply/file/d006020/001.json"
TTL = 600          # 成功的結果快取秒數
RETRY = 60         # 抓失敗後多久才再試
CHECK_MINUTE = 8   # 每小時第幾分去抓 (整點那筆約晚 5 分鐘才上架)
ALERT_MISSES = 24  # 連續這麼多次沒有新資料就通知
FETCH_ERRORS = (requests.RequestException, ValueError, KeyError, IndexError, TypeError, AttributeError)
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
            except FETCH_ERRORS as e:
                print(f"grid: 抓不到台電供電資訊 ({type(e).__name__})", flush=True)
                _next_fetch = time.time() + RETRY
        data = _cache
    if data is None:
        return None
    age = ((now or datetime.now()) - datetime.fromisoformat(data["updated"])).total_seconds() / 60
    return {**data, "stale": age > STALE_MINUTES}


# ---------- 每小時紀錄 ----------
FIELDS = ("load", "util_rate", "peak_load", "max_supply", "reserve", "reserve_rate", "light")


def record() -> str | None:
    """抓一筆存進資料庫; 成功回傳 None, 沒有拿到新資料回傳原因。"""
    for attempt in (1, 2):
        try:
            data = _fetch()
            break
        except FETCH_ERRORS as e:
            why = f"抓取或解析失敗 ({type(e).__name__})"
            if attempt == 2:
                return why
            time.sleep(RETRY)
    missing = [k for k in ("load", "max_supply", "reserve_rate") if data[k] is None]
    if missing:
        return f"缺少欄位 {', '.join(missing)}, 可能改了格式"
    con = storage.connect()
    try:
        n = con.execute(f"INSERT OR IGNORE INTO grid_readings (ts, {', '.join(FIELDS)}) VALUES (?,?,?,?,?,?,?,?)",
                        (data["updated"], *(data[k] for k in FIELDS))).rowcount
        con.commit()
    finally:
        con.close()
    return None if n else f"台電沒有更新, 發布時間停在 {data['updated'].replace('T', ' ')}"


def history(con, days: int, now: datetime) -> dict:
    since = (now - timedelta(days=days)).isoformat(timespec="minutes")
    rows = con.execute("SELECT ts, load, max_supply, reserve_rate, light FROM grid_readings WHERE ts>=? ORDER BY ts",
                       (since,))
    return {"since": since, "until": now.isoformat(timespec="minutes"), "points": [
        {**dict(r), "light_name": LIGHTS.get(r["light"])} for r in rows]}


def _slot(now: datetime) -> datetime:
    """now 之前最近一次該抓的時間 (每小時的第 CHECK_MINUTE 分)。"""
    t = now.replace(minute=CHECK_MINUTE, second=0, microsecond=0)
    return t if t <= now else t - timedelta(hours=1)


def step(state: dict, now: datetime, notify) -> bool:
    """到時間就抓一次並更新 state (misses 連續沒資料次數, last_try); 回傳這次有沒有去抓。"""
    last = state.get("last_try")
    if last and datetime.fromisoformat(last) >= _slot(now):
        return False
    state["last_try"] = now.isoformat(timespec="seconds")     # 先記, 出錯也不會每分鐘重抓
    why = record()
    if why is None:
        state["misses"] = 0
        return True
    state["misses"] = state.get("misses", 0) + 1
    print(f"[{now:%m-%d %H:%M:%S}] 全台供電: 第 {state['misses']} 次沒有新資料: {why}", flush=True)
    if state["misses"] % ALERT_MISSES == 0:                   # 一直沒恢復的話每 24 次 (一天) 再提醒一次
        notify("⚠️ 台電全台供電資訊抓不到新資料",
               f"連續 {state['misses']} 次 (每小時一次) 沒有新資料。\n最後一次的原因: {why}\n"
               f"可能是台電改了格式或網站掛掉, 請確認: {URL}")
    return True


def _loop(notify) -> None:
    path = storage.DATA_DIR / "grid_state.json"               # 重啟後計數不歸零
    try:
        state = dict(json.loads(path.read_text()))
    except (OSError, ValueError, TypeError):
        state = {}
    while True:
        try:
            if step(state, datetime.now(), notify):
                path.write_text(json.dumps(state))
        except Exception as e:  # noqa: BLE001  這裡出錯不能影響 keeper
            print(f"[{datetime.now():%m-%d %H:%M:%S}] 全台供電紀錄失敗: {type(e).__name__}: {e}", flush=True)
        time.sleep(30)


def start(notify) -> None:
    threading.Thread(target=_loop, args=(notify,), name="grid", daemon=True).start()
