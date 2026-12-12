"""尖峰時段高用電警示 (只對二段式時間電價的林口有意義): 抓出「在尖峰時段充電」的電動車。

規則: 以「每小時 kWh」看, 計費尖峰小時 (國定假日算離峰) 用電 >= 門檻 → 警示小時;
      同一天連續的警示小時合併成一筆事件。
只用完整的小時 (4 筆 15 分鐘都有值)。

門檻等設定存在 settings.json (dashboard 可改), keeper 用同一份設定發 Discord。
"""
from __future__ import annotations

import json
import os
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

import meters
import storage
import tariff
from tariff import OFF, PEAK

ROOT = Path(__file__).resolve().parent
SETTINGS_FILE = Path(os.getenv("AMI_DATA_DIR") or ROOT) / "settings.json"
CUST = meters.TOU_CUST         # 二段式電價的電號 (來自 .env 的 AMI_METERS)

DEFAULTS = {
    "peak_alert_kwh": 2.5,      # 尖峰小時用電門檻 (kWh/小時)
    # AMI 網站用「現行」時段規則替舊資料著色; 2024 年中以前台電時段不同 (當時 23:00 算離峰),
    # 舊資料會誤報。從帳單驗證過現行規則的第一期開始算。
    "peak_alert_since": "2024-10-29",
    "peak_alert_notify": True,
}
WEEKDAY = "一二三四五六日"


def load_settings() -> dict:
    s = dict(DEFAULTS)
    try:
        s.update(json.loads(SETTINGS_FILE.read_text()))
    except (FileNotFoundError, ValueError):
        pass
    return s


def save_settings(new: dict) -> dict:
    s = load_settings()
    if "peak_alert_kwh" in new:
        v = float(new["peak_alert_kwh"])
        if not 0.1 <= v <= 50:
            raise ValueError("門檻需介於 0.1 ~ 50 kWh/小時")
        s["peak_alert_kwh"] = round(v, 2)
    if "peak_alert_since" in new:
        s["peak_alert_since"] = date.fromisoformat(new["peak_alert_since"]).isoformat()
    if "peak_alert_notify" in new:
        s["peak_alert_notify"] = bool(new["peak_alert_notify"])
    tmp = SETTINGS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(s, ensure_ascii=False, indent=2))
    tmp.replace(SETTINGS_FILE)
    return s


def peak_hours(con, since: date, until: date | None = None) -> dict[tuple[str, int], float]:
    """{(date, hour): kWh} 只含「整小時都是計費尖峰」且資料完整的小時。"""
    q = ("SELECT date, time, power, line_color, is_missing FROM readings_15min "
         "WHERE cust_no=? AND date>=?" + (" AND date<=?" if until else "") + " ORDER BY date, time")
    args = [CUST, since.isoformat()] + ([until.isoformat()] if until else [])
    acc: dict[tuple[str, int], list] = defaultdict(lambda: [0.0, 0, 0])
    for ds, ts, p, c, miss in con.execute(q, args):
        if miss or p is None:
            continue
        d = date.fromisoformat(ds)
        a = acc[(ds, int(ts[:2]))]
        a[0] += p
        a[1] += 1
        a[2] += tariff.billing_color(d, c) == PEAK
    return {k: v[0] for k, v in acc.items() if v[1] == 4 and v[2] == 4}


def events(con, threshold: float, since: date, until: date | None = None) -> list[dict]:
    hours = peak_hours(con, since, until)
    hits = sorted(k for k, v in hours.items() if v >= threshold)
    out: list[dict] = []
    for ds, h in hits:
        kwh = hours[(ds, h)]
        if out and out[-1]["date"] == ds and out[-1]["end_hour"] == h:
            e = out[-1]
            e["end_hour"] = h + 1
            e["kwh"] += kwh
            e["max_kwh_h"] = max(e["max_kwh_h"], kwh)
        else:
            out.append({"date": ds, "start_hour": h, "end_hour": h + 1, "kwh": kwh, "max_kwh_h": kwh})
    for e in out:
        d = date.fromisoformat(e["date"])
        diff = tariff.tou_rate(d, PEAK) - tariff.tou_rate(d, OFF)
        e["weekday"] = WEEKDAY[d.weekday()]
        e["hours"] = e["end_hour"] - e["start_hour"]
        e["kwh"] = round(e["kwh"], 2)
        e["max_kwh_h"] = round(e["max_kwh_h"], 2)
        e["extra_cost"] = round(e["kwh"] * diff, 1)     # 這些度數若改在離峰用, 可省的錢
        e["key"] = f"{e['date']}T{e['start_hour']:02d}"
    return out


def summary(evts: list[dict]) -> dict:
    return {"count": len(evts), "kwh": round(sum(e["kwh"] for e in evts), 1),
            "extra_cost": round(sum(e["extra_cost"] for e in evts)),
            "days": len({e["date"] for e in evts})}


def describe(e: dict) -> str:
    return (f"{e['date'][5:].replace('-', '/')}({e['weekday']}) {e['start_hour']:02d}:00–{e['end_hour']:02d}:00 "
            f"尖峰用電 {e['kwh']:.1f} 度 (最高 {e['max_kwh_h']:.1f} kWh/h), 若改離峰約可省 NT${e['extra_cost']:.0f}")


# ---- 給 keeper: 只通知新出現的事件 ----
SENT_SCHEMA = "CREATE TABLE IF NOT EXISTS alerts_sent (key TEXT PRIMARY KEY, sent_at TEXT, text TEXT)"


def new_events_to_notify(lookback_days: int = 3) -> list[dict]:
    """最近 lookback_days 天內、還沒通知過的事件。第一次執行時把現有事件標成已通知 (不補發舊的)。"""
    s = load_settings()
    con = storage.connect()
    con.execute(SENT_SCHEMA)
    first_run = con.execute("SELECT COUNT(*) FROM alerts_sent").fetchone()[0] == 0
    since = max(date.fromisoformat(s["peak_alert_since"]), date.today() - timedelta(days=lookback_days))
    evts = events(con, s["peak_alert_kwh"], since)
    sent = {r[0] for r in con.execute("SELECT key FROM alerts_sent")}
    fresh = [e for e in evts if e["key"] not in sent]
    now = datetime.now().isoformat(timespec="seconds")
    for e in fresh:
        con.execute("INSERT OR IGNORE INTO alerts_sent VALUES (?,?,?)", (e["key"], now, describe(e)))
    if first_run:   # 也把歷史事件標掉, 避免之後調低門檻時補發一堆舊的
        for e in events(con, s["peak_alert_kwh"], date.fromisoformat(s["peak_alert_since"])):
            con.execute("INSERT OR IGNORE INTO alerts_sent VALUES (?,?,?)", (e["key"], now, "seed"))
    con.commit()
    con.close()
    if first_run or not s["peak_alert_notify"]:
        return []
    return fresh
