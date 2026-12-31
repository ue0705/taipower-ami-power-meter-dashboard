"""台電全台即時供電資訊與供電燈號 (首頁頁首與「全台供電」圖表)。

資料來源是台電開放資料 (本日電力供需預測資訊), 不需登入, 跟使用者的台電帳號/session 無關。
台電每 10 分鐘更新一次。頁首: 有人開網頁才抓, 快取 10 分鐘 (status)。
圖表: keeper.py 開一個獨立執行緒, 每 10 分鐘抓一筆存進 grid_readings (start);
連續 24 小時沒有新資料就發一次通知 (台電改格式、網站掛掉或停止更新)。
此刻備轉率 (由目前使用率換算) 低於 10% 時通知, 每小時最多一次 (low_reserve)。
一年/全部的圖用每日尖峰 (grid_daily): 每天早上 9 點後抓一次台電的歷史檔 (update_daily)。
"""
from __future__ import annotations

import csv
import io
import json
import threading
import time
from datetime import datetime, timedelta

import requests

import storage

URL = "https://service.taipower.com.tw/data/opendata/apply/file/d006020/001.json"
DAILY_URL = "https://service.taipower.com.tw/data/opendata/apply/file/{}/001.csv"
DAILY_FULL = "d006005"                # 過去電力供需資訊: 有負載與供電能力, 但約晚一個月
DAILY_RESERVE = ("d006004", "d006002")  # 前三年、今年的每日備轉容量: 只有備轉, 今年那份每天更新到昨天
DAILY_HOUR = 9     # 每天幾點後抓每日資料 (今年那份約早上 8:45 更新)
DAILY_LATE = 3     # 最新一天落後超過這麼多天才算沒有新資料
TTL = 600          # 成功的結果快取秒數
RETRY = 60         # 抓失敗後多久才再試
EVERY_MIN = 10     # 每幾分鐘抓一筆 (台電的更新頻率; 檔案裡只有最新一筆)
CHECK_MINUTE = 8   # 每 10 分鐘裡的第幾分去抓 (每筆約晚 5 分鐘才上架)
LOW_GAP = timedelta(minutes=55)  # 低備轉通知至少隔這麼久 (抓取時間有幾十秒誤差, 所以略小於 1 小時)
LOW_RESERVE = 10   # 此刻備轉率低於這個 % 就通知 (約等於使用率 91% 以上)
ALERT_MISSES = 144        # 連續這麼多次沒有新資料就通知 (10 分鐘一次 = 24 小時)
DAILY_ALERT_MISSES = 24   # 每日資料是每小時試一次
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


# ---------- 每 10 分鐘紀錄 ----------
FIELDS = ("load", "util_rate", "peak_load", "max_supply", "reserve", "reserve_rate", "light")


def record() -> tuple[str | None, dict | None]:
    """抓一筆存進資料庫; 回傳 (沒有拿到新資料的原因, 新資料), 其中一個是 None。"""
    for attempt in (1, 2):
        try:
            data = _fetch()
            break
        except FETCH_ERRORS as e:
            why = f"抓取或解析失敗 ({type(e).__name__})"
            if attempt == 2:
                return why, None
            time.sleep(RETRY)
    missing = [k for k in ("load", "util_rate", "max_supply", "reserve_rate") if data[k] is None]
    if missing:
        return f"缺少欄位 {', '.join(missing)}, 可能改了格式", None
    con = storage.connect()
    try:
        n = con.execute(f"INSERT OR IGNORE INTO grid_readings (ts, {', '.join(FIELDS)}) VALUES (?,?,?,?,?,?,?,?)",
                        (data["updated"], *(data[k] for k in FIELDS))).rowcount
        con.commit()
    finally:
        con.close()
    if not n:
        return f"台電沒有更新, 發布時間停在 {data['updated'].replace('T', ' ')}", None
    return None, data


def now_rate(util: float | None) -> float | None:
    """由「目前使用率」換算此刻備轉率 (%)。

    假設使用率 = 目前用電 / 此刻供電能力 (台電沒附定義); 使用率只給整數, 誤差約 1 個百分點。
    """
    return 100 / util * 100 - 100 if util and util > 0 else None


def low_reserve(state: dict, data: dict, now: datetime, notify) -> None:
    """看此刻備轉率; 不用 reserve_rate, 那是今日尖峰的預估值, 整天幾乎不變。"""
    rate = now_rate(data["util_rate"])
    if rate is None or rate >= LOW_RESERVE:
        return
    last = state.get("low_last")
    if last and now - datetime.fromisoformat(last) < LOW_GAP:
        return
    state["low_last"] = now.isoformat(timespec="seconds")
    notify(f"⚡ 全台此刻備轉率約 {rate:.1f}%（低於 {LOW_RESERVE}%）",
           f"目前使用率: {data['util_rate']:g}%, 目前用電 {data['load']:,.0f} 萬瓩 ({data['updated'].replace('T', ' ')})\n"
           f"台電預估今日尖峰備轉容量率: {data['reserve_rate']:.2f}% ({data['light_name'] or '燈號未提供'})")


def _round(v: float | None) -> float | None:
    return None if v is None else round(v, 1)


def history(con, days: int, now: datetime) -> dict:
    since = (now - timedelta(days=days)).isoformat(timespec="minutes")
    # 30 天的圖每小時取第一筆就夠, 不然有四千多點
    thin = " GROUP BY substr(ts, 1, 13)" if days > 7 else " GROUP BY ts"
    rows = con.execute("SELECT MIN(ts) AS ts, load, util_rate, max_supply, reserve_rate, light FROM grid_readings"
                       f" WHERE ts>=?{thin} ORDER BY ts", (since,))
    return {"since": since, "until": now.isoformat(timespec="minutes"), "low": LOW_RESERVE, "points": [
        {**dict(r), "rate": _round(now_rate(r["util_rate"])), "light_name": LIGHTS.get(r["light"])} for r in rows]}


def daily_light(reserve: float, rate: float) -> str:
    """由每日實績換算燈號 (台電定義: 率 10% / 6%, 備轉 90 / 50 萬瓩)。"""
    if reserve <= 50:
        return "B"
    if reserve <= 90:
        return "R"
    return "G" if rate >= 10 else "Y" if rate >= 6 else "O"


def _daily_rows(name: str) -> list[tuple]:
    """→ [(date, peak_load, supply, reserve, reserve_rate, derived)]; 用欄位名稱找, 格式變了會丟 KeyError。"""
    r = requests.get(DAILY_URL.format(name), timeout=(10, 40))
    r.raise_for_status()
    out = []
    for x in csv.DictReader(io.StringIO(r.content.decode("utf-8-sig"))):
        reserve, rate = _num(x["備轉容量(萬瓩)"]), _num(x["備轉容量率(%)"])
        if name == DAILY_FULL:
            load, supply = _num(x["尖峰負載(萬瓩)"]), _num(x["淨尖峰供電能力(萬瓩)"])
        elif reserve and rate:
            load = round(reserve / rate * 100, 1)      # 備轉容量率 = 備轉容量 / 尖峰負載; 實測誤差 < 0.1%
            supply = round(load + reserve, 1)
        else:
            continue
        if None in (load, supply, reserve, rate):
            continue
        day = datetime.strptime(x["日期"].strip(), "%Y%m%d").date().isoformat()
        out.append((day, load, supply, reserve, rate, int(name != DAILY_FULL)))
    if not out:
        raise ValueError(f"{name} 沒有資料")
    return out


def update_daily(now: datetime) -> tuple[str | None, str | None]:
    """抓三份歷史檔存進 grid_daily; 回傳 (失敗原因, 最新日期)。反推的值不會蓋掉實際值。"""
    why = None
    con = storage.connect()
    try:
        for name in (*DAILY_RESERVE, DAILY_FULL):
            try:
                rows = _daily_rows(name)
            except FETCH_ERRORS as e:
                why = f"{name} 抓取或解析失敗 ({type(e).__name__})"
                continue
            con.executemany(
                "INSERT INTO grid_daily VALUES (?,?,?,?,?,?) ON CONFLICT(date) DO UPDATE SET peak_load=excluded.peak_load,"
                " supply=excluded.supply, reserve=excluded.reserve, reserve_rate=excluded.reserve_rate,"
                " derived=excluded.derived WHERE excluded.derived <= grid_daily.derived", rows)
            con.commit()
        last = con.execute("SELECT MAX(date) FROM grid_daily").fetchone()[0]
    finally:
        con.close()
    if why is None and last < (now - timedelta(days=DAILY_LATE)).date().isoformat():
        why = f"每日資料停在 {last}"
    return why, last


def daily_history(con, days: int | None, now: datetime) -> dict:
    """每日尖峰; days=None 是全部。格式跟 history() 一樣。"""
    first = con.execute("SELECT MIN(date) FROM grid_daily").fetchone()[0] or now.date().isoformat()
    since = first if days is None else max(first, (now - timedelta(days=days)).date().isoformat())
    points = []
    for r in con.execute("SELECT * FROM grid_daily WHERE date>=? ORDER BY date", (since,)):
        light = daily_light(r["reserve"], r["reserve_rate"])
        points.append({"ts": r["date"] + "T00:00", "load": r["peak_load"], "max_supply": r["supply"],
                       "reserve_rate": r["reserve_rate"], "rate": r["reserve_rate"], "light": light, "light_name": LIGHTS[light]})
    return {"since": since + "T00:00", "until": now.isoformat(timespec="minutes"), "low": LOW_RESERVE, "points": points}


def _slot(now: datetime) -> datetime:
    """now 之前最近一次該抓的時間 (每小時的第 8、18、28… 分)。"""
    return (now - timedelta(minutes=(now.minute - CHECK_MINUTE) % EVERY_MIN)).replace(second=0, microsecond=0)


def step(state: dict, now: datetime, notify) -> bool:
    """到時間就抓一次並更新 state (misses 連續沒資料次數, last_try); 回傳這次有沒有去抓。"""
    last = state.get("last_try")
    if last and datetime.fromisoformat(last) >= _slot(now):
        return False
    state["last_try"] = now.isoformat(timespec="seconds")     # 先記, 出錯也不會每分鐘重抓
    why, data = record()
    _count(state, "misses", "全台供電資訊", why, URL, now, notify, ALERT_MISSES, "每 10 分鐘")
    if data:
        low_reserve(state, data, now, notify)
    today = now.date().isoformat()
    hour = now.isoformat(timespec="hours")
    if "daily_last" not in state or (now.hour >= DAILY_HOUR and state.get("daily_done") != today
                                     and state.get("daily_try") != hour):
        state["daily_try"] = hour
        why, last = update_daily(now)                         # 沒抓到昨天的資料就下個小時再試
        state["daily_last"] = last
        if why is None and last >= (now - timedelta(days=1)).date().isoformat():
            state["daily_done"] = today
        _count(state, "daily_misses", "全台每日尖峰資料", why, DAILY_URL.format(DAILY_RESERVE[-1]), now, notify,
               DAILY_ALERT_MISSES, "每小時")
    return True


def _count(state: dict, key: str, what: str, why: str | None, url: str, now: datetime, notify,
           limit: int, every: str) -> None:
    """累計連續失敗次數, 每滿 limit 次通知一次 (一直沒恢復會再提醒); 成功歸零。"""
    if why is None:
        state[key] = 0
        return
    state[key] = state.get(key, 0) + 1
    if state[key] == 1 or state[key] % 6 == 0:                # 不要每 10 分鐘都洗 log
        print(f"[{now:%m-%d %H:%M:%S}] {what}: 第 {state[key]} 次沒有新資料: {why}", flush=True)
    if state[key] % limit == 0:
        notify(f"⚠️ 台電{what}抓不到新資料",
               f"連續 {state[key]} 次 ({every}一次) 沒有新資料。\n最後一次的原因: {why}\n"
               f"可能是台電改了格式或網站掛掉, 請確認: {url}")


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
