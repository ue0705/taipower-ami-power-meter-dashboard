"""各種同步資料現在正不正常 (首頁太陽的笑臉/哭臉, /api/health)。

只看資料庫裡「最後一筆是什麼時候」, 不連外網; 所以程式掛掉、網路斷、對方停更都看得出來。
門檻都比正常間隔寬, 偶爾逾時一次 (台電常有) 不會變哭臉。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

import bills
import env
import outdoor
import storage

SYNC_LATE = timedelta(hours=2)        # 每小時同步一次; 失敗約 10 分鐘後會補做
METER_LATE = timedelta(hours=12)      # 台電 AMI 平常晚 2~3 小時
BILL_LATE = timedelta(days=10)        # 抄表後約 5~6 天出帳
GRID_LATE = timedelta(minutes=60)     # 每 10 分鐘一筆
DAILY_LATE = timedelta(days=3)        # 每天早上更新到昨天
OUTDOOR_LATE = timedelta(minutes=150)  # 每小時一筆, 約晚 10~40 分鐘發布
ENV_LATE = timedelta(minutes=30)      # 每 10 分鐘一筆
PLUG_LATE = timedelta(minutes=10)     # 每 30 秒一筆; 連不上時最長隔 5 分鐘重試
ENERGY_LATE = timedelta(hours=3)      # 插座用電歷史, 每 15 分鐘讀一次, 最小單位是小時
FORGET = timedelta(days=30)           # HomePod 這麼久沒資料就當作已移除


def _ago(d: timedelta) -> str:
    m = int(d.total_seconds() // 60)
    return f"{m} 分鐘前" if m < 120 else f"{m // 60} 小時前" if m < 2880 else f"{m // 1440} 天前"


def _item(name: str, last: str | None, late: timedelta, now: datetime, hint: str = "") -> dict:
    """last 是最後一筆的時間; 太久以前或從沒有就算有問題。"""
    if not last:
        return {"name": name, "ok": False, "why": "還沒有任何資料"}
    t = datetime.fromisoformat(last)
    if now - t <= late:
        return {"name": name, "ok": True, "why": ""}
    when = f"{t:%m/%d}" if len(last) == 10 else f"{t:%m/%d %H:%M}"
    return {"name": name, "ok": False, "why": f"停在 {when}（{_ago(now - t)}）" + hint}


def _one(con, sql: str, *args) -> str | None:
    return con.execute(sql, args).fetchone()[0]


def check(con, now: datetime, plug_hosts: list[str]) -> dict:
    out = []
    # 台電登入與用電
    last = con.execute("SELECT ok, note FROM sync_log ORDER BY id DESC LIMIT 1").fetchone()
    if last and not last["ok"] and (last["note"] or "").startswith("AUTH"):
        out.append({"name": "台電用電同步", "ok": False, "why": "台電登入失效，需要重新登入"})
    else:
        out.append(_item("台電用電同步", _one(con, "SELECT MAX(finished) FROM sync_log WHERE ok=1"), SYNC_LATE, now))
    if out[0]["ok"]:                   # 同步本身壞了就不重複列每個電號
        for cust, name in storage.METERS.items():
            out.append(_item(f"{name}電表資料", _one(
                con, "SELECT MAX(date || 'T' || time) FROM readings_15min WHERE cust_no=? AND date>=? AND date<=?"
                " AND power IS NOT NULL AND COALESCE(is_missing, 0)=0 AND COALESCE(line_color, '')<>'#ffffff'",
                cust, (now - FORGET).date().isoformat(), now.date().isoformat()),
                METER_LATE, now, "，同步正常但台電沒有新讀數"))
    bills.ensure_schema(con)
    for cust, name in storage.METERS.items():
        nxt = con.execute("SELECT next_read FROM bills WHERE cust_no=? ORDER BY period DESC LIMIT 1", (cust,)).fetchone()
        if nxt and nxt[0]:
            late = now.date() - date.fromisoformat(nxt[0]) > BILL_LATE
            out.append({"name": f"{name}帳單", "ok": not late,
                        "why": f"{nxt[0][5:].replace('-', '/')} 抄表後還沒抓到新帳單" if late else ""})
    # 公開資料
    out.append(_item("全台供電", _one(con, "SELECT MAX(ts) FROM grid_readings"), GRID_LATE, now))
    out.append(_item("全台每日尖峰", _one(con, "SELECT MAX(date) FROM grid_daily"), DAILY_LATE + timedelta(days=1), now))
    sts = [_item(st["station"], _one(con, "SELECT MAX(ts) FROM env_readings WHERE home=? AND room=?", env.OUTDOOR, name),
                 OUTDOOR_LATE, now) for name, st in outdoor.info().items()]
    if any(s["ok"] for s in sts):      # 同一份檔案, 別站有資料 = 抓取正常, 是這一站缺測
        for s in sts:
            s["why"] += "" if s["ok"] else "，其他測站正常，是這個氣象站沒有資料"
    out += sts
    # 家裡的裝置
    for home, room, ts in con.execute(
            "SELECT home, room, MAX(ts) FROM env_readings WHERE home<>? GROUP BY home, room HAVING MAX(ts)>=? ORDER BY MIN(rowid)",
            (env.OUTDOOR, (now - FORGET).isoformat())).fetchall():
        out.append(_item(f"{room} HomePod", ts, ENV_LATE, now))
    for h in plug_hosts:
        r = con.execute("SELECT name, ts FROM plug_readings WHERE host=? ORDER BY ts DESC LIMIT 1", (h,)).fetchone()
        it = _item(f"插座 {r['name'] if r else h}", r["ts"] if r else None, PLUG_LATE, now)
        hist = _one(con, "SELECT MAX(ts) FROM plug_energy WHERE host=? AND unit='hour'", h)
        if it["ok"] and hist:
            e = _item(it["name"], hist + ":00", ENERGY_LATE, now)
            it = e if e["ok"] else {**e, "why": "用電度數" + e["why"]}
        out.append(it)
    bad = [x for x in out if not x["ok"]]
    return {"ok": not bad, "checked": now.isoformat(timespec="seconds"), "total": len(out),
            "problems": [{"name": x["name"], "why": x["why"]} for x in bad]}
