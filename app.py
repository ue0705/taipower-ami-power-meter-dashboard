"""
台電 AMI 本機 dashboard

啟動後:
  - 背景執行緒每 SYNC_MINUTES 分鐘跑一次 fetch_ami.sync_once()
  - http://127.0.0.1:5173/ 看 dashboard
  - /api/15min?meter=林口&date=2026-12-10 ← 單日 15 分鐘
  - /api/daily?meter=林口&days=30         ← 近 N 天每日總用電
  - /api/status                            ← 最新同步狀態
  - /api/sync (POST)                       ← 手動觸發同步
"""
from __future__ import annotations

import argparse
import threading
import time
import traceback
from datetime import datetime, timedelta
from types import SimpleNamespace
from urllib.parse import urlparse

from flask import Flask, jsonify, render_template, request

import storage
import version
import fetch_ami
import alerts
import costs
import env
import grid
import health
import outdoor
import tariff
import tapo

app = Flask(__name__)


@app.before_request
def _block_cross_site_posts():
    """CSRF 防護: 改資料的 POST 只接受同一個網站發出的請求。
    別的網頁 (例如你在家裡瀏覽到的惡意網站) 無法偷偷改門檻、換 session 或觸發同步。"""
    if request.method != "POST":
        return None
    if request.headers.get("Sec-Fetch-Site") in ("cross-site", "same-site"):
        return jsonify({"error": "cross-site request blocked"}), 403
    origin = request.headers.get("Origin")
    if origin and urlparse(origin).netloc != request.host:
        return jsonify({"error": "cross-origin request blocked"}), 403
    if request.content_length and not request.is_json:
        return jsonify({"error": "Content-Type must be application/json"}), 415
    return None

SYNC_MINUTES = 60                    # 多久同步一次
SYNC_ARGS = SimpleNamespace(         # 背景同步抓的範圍 (每次都刷新)
    days_15min=3,                    # 15 分鐘資料往前 3 天 (API 本來就有 ~2 天延遲)
    days_daily=7,
    months=2,
    years=1,
    quiet=True,
)

_sync_state = {
    "last_started": None,
    "last_finished": None,
    "last_ok": None,
    "last_note": "",
    "last_error": "",
    "running": False,
}
_sync_lock = threading.Lock()


def _meter_to_cust(name: str) -> str | None:
    """位置名稱 ('林口') 或電號 → custNo"""
    if name in storage.METERS:
        return name
    for cust, loc in storage.METERS.items():
        if loc == name:
            return cust
    return None


def run_sync() -> dict:
    with _sync_lock:
        if _sync_state["running"]:
            return {"skipped": "already running"}
        _sync_state["running"] = True
    try:
        _sync_state["last_started"] = datetime.now().isoformat(timespec="seconds")
        ok, note = fetch_ami.sync_once(SYNC_ARGS)
        _sync_state["last_finished"] = datetime.now().isoformat(timespec="seconds")
        _sync_state["last_ok"] = ok
        _sync_state["last_note"] = note
        _sync_state["last_error"] = "" if ok else note
        return {"ok": ok, "note": note}
    except Exception as e:
        _sync_state["last_finished"] = datetime.now().isoformat(timespec="seconds")
        _sync_state["last_ok"] = False
        _sync_state["last_error"] = str(e)
        traceback.print_exc()
        return {"ok": False, "error": str(e)}
    finally:
        with _sync_lock:
            _sync_state["running"] = False


def sync_loop() -> None:
    while True:
        try:
            print(f"[sync] {datetime.now():%H:%M:%S} starting…")
            r = run_sync()
            print(f"[sync] done: {r}")
        except Exception as e:
            print(f"[sync] error: {e}")
        time.sleep(SYNC_MINUTES * 60)


# -----------------------------------------------------------------------------
# Routes
# -----------------------------------------------------------------------------

@app.route("/")
def index():
    return render_template("index.html", meters=list(storage.METERS.values()),
                           version=version.VERSION,
                           build_time=version.build_time().strftime("%Y-%m-%d %H:%M"),
                           sync_minutes=SYNC_MINUTES)


@app.route("/api/peak_alerts")
def api_peak_alerts():
    """林口尖峰時段高用電事件。threshold 省略 = 用設定值; days=0 = 全部 (從 peak_alert_since 起)。"""
    st = alerts.load_settings()
    th = float(request.args.get("threshold") or st["peak_alert_kwh"])
    days = int(request.args.get("days", 365))
    since = datetime.fromisoformat(st["peak_alert_since"]).date()
    if days > 0:
        since = max(since, datetime.now().date() - timedelta(days=days - 1))
    con = storage.connect()
    evts = alerts.events(con, th, since)
    con.close()
    return jsonify({"threshold": th, "since": since.isoformat(), "settings": st,
                    "summary": alerts.summary(evts), "events": list(reversed(evts))})


@app.route("/api/settings", methods=["GET", "POST"])
def api_settings():
    if request.method == "POST":
        try:
            return jsonify(alerts.save_settings(request.get_json(silent=True) or {}))
        except (ValueError, TypeError) as e:
            return jsonify({"error": str(e)}), 400
    return jsonify(alerts.load_settings())


@app.route("/api/session", methods=["GET", "POST"])
def api_session():
    """GET: session 狀態 (不回傳 cookie 值)。POST {session}: 驗證後替換 state.json, keeper 下次 tick 自動接手。"""
    if request.method == "POST":
        raw = (request.get_json(silent=True) or {}).get("session", "")
        try:
            n = fetch_ami.adopt_session_value(raw)
        except ValueError as e:
            return jsonify({"ok": False, "error": str(e)}), 400
        except fetch_ami.AuthError:
            return jsonify({"ok": False, "error": "台電不接受這個 SESSION (可能已失效或已登出), 原本的 session 沒有被更動"}), 400
        except Exception as e:  # noqa: BLE001  網路錯誤等
            return jsonify({"ok": False, "error": f"連不到台電: {type(e).__name__}"}), 502
        print(f"[{datetime.now():%m-%d %H:%M:%S}] 從 dashboard ({request.remote_addr}) 換上新的台電 session, 電號 {n} 個", flush=True)
        return jsonify({"ok": True, "tokens": n, **fetch_ami.state_info()})
    return jsonify(fetch_ami.state_info())


@app.route("/api/plug", methods=["GET", "POST"])
def api_plug():
    """Tapo 插座。
    GET ?view=day|month|year: 每顆插座的最新讀數 + 用電長條 (插座自己記的歷史: 最近 24 小時/30 天/12 個月)。
    POST {host, on, confirm}: 開關插座。host 只能是 TAPO_HOST 裡的; TAPO_GUARD 的插座要關掉時 confirm 必須是 GUARD_PHRASE。"""
    if not tapo.enabled():
        return jsonify({"enabled": False})
    hosts, guard = tapo.hosts(), tapo.guarded()
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        on, host = body.get("on"), body.get("host") or (hosts[0] if len(hosts) == 1 else None)
        if not isinstance(on, bool):
            return jsonify({"ok": False, "error": "on 要是 true 或 false"}), 400
        if host not in hosts:
            return jsonify({"ok": False, "error": "沒有這顆插座"}), 400
        if not on and host in guard and body.get("confirm") != tapo.GUARD_PHRASE:
            return jsonify({"ok": False, "error": f"這顆必須常開; 要關掉請輸入「{tapo.GUARD_PHRASE}」"}), 403
        try:
            r = tapo.set_state(host, on)
        except Exception as e:  # noqa: BLE001  連不到插座、握手失敗等
            return jsonify({"ok": False, "error": f"連不到插座: {type(e).__name__}"}), 502
        con = storage.connect()
        with con:
            storage.insert_plug(con, r)
        con.close()
        print(f"[{datetime.now():%m-%d %H:%M:%S}] 從 dashboard ({request.remote_addr}) 把插座 {r['name']} {'打開' if on else '關掉'}", flush=True)
        return jsonify({"ok": True, "latest": r})

    view = request.args.get("view", "day")
    now = datetime.now()
    # 範圍一律從現在往回推: 天 = 最近 24 小時、月 = 最近 30 天、年 = 最近 12 個月 (含目前這一格)
    if view == "year":
        unit = "month"
        keys = []
        y, m = now.year, now.month
        for _ in range(12):
            keys.append(f"{y}-{m:02d}")
            y, m = (y, m - 1) if m > 1 else (y - 1, 12)
        keys.reverse()
    elif view == "month":
        unit, keys = "day", [(now - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(29, -1, -1)]
    else:
        view, unit = "day", "hour"
        keys = [(now - timedelta(hours=i)).strftime("%Y-%m-%dT%H") for i in range(23, -1, -1)]
    con = storage.connect()
    out = []
    for h in hosts:
        lat = con.execute("SELECT * FROM plug_readings WHERE host = ? ORDER BY ts DESC LIMIT 1", (h,)).fetchone()
        lat = dict(lat) if lat else None
        p = {"host": h, "name": lat["name"] if lat else h, "guard": h in guard,
             "energy": bool(lat and lat["power_w"] is not None), "latest": lat, "series": [], "total_kwh": None}
        if lat:
            lat["is_on"] = bool(lat["is_on"])
            lat["age_sec"] = int((now - datetime.fromisoformat(lat["ts"])).total_seconds())
        if p["energy"]:
            got = dict(con.execute("SELECT ts, wh FROM plug_energy WHERE name = ? AND unit = ? AND ts >= ?",
                                   (p["name"], unit, keys[0])).fetchall())
            p["series"] = [[k, None if got.get(k) is None else round(got[k] / 1000, 3)] for k in keys]
            vals = [v for _, v in p["series"] if v is not None]
            p["total_kwh"] = round(sum(vals), 3) if vals else None
        out.append(p)
    con.close()
    return jsonify({"enabled": True, "view": view, "guard_phrase": tapo.GUARD_PHRASE, "plugs": out})


@app.route("/api/version")
def api_version():
    return jsonify({"version": version.VERSION,
                    "build_time": version.build_time().isoformat(timespec="seconds")})


@app.route("/api/health")
def api_health():
    """每種同步資料正不正常 (首頁太陽的表情)。"""
    con = storage.connect()
    try:
        return jsonify(health.check(con, datetime.now(), tapo.hosts() if tapo.enabled() else []))
    finally:
        con.close()


@app.route("/api/grid")
def api_grid():
    data = grid.status()
    return (jsonify(data), 200) if data else (jsonify({"error": "台電供電資訊暫時無法取得"}), 503)


@app.route("/api/grid/history")
def api_grid_history():
    """全台用電與供電能力。?view=day|week 每 10 分鐘一筆, month 每小時一筆; year|all 每日尖峰。"""
    view, now = request.args.get("view", "day"), datetime.now()
    con = storage.connect()
    try:
        if view in ("year", "all"):
            return jsonify(grid.daily_history(con, 365 if view == "year" else None, now))
        return jsonify(grid.history(con, ENV_DAYS.get(view, 1), now))
    finally:
        con.close()


ENV_DAYS = {"day": 1, "week": 7, "month": 30}


@app.route("/api/env", methods=["GET", "POST"])
def api_env():
    """室內溫濕度。POST {readings: [{home, room, temp, humidity}]}; GET ?view=day|week|month。"""
    con = storage.connect()
    try:
        if request.method == "POST":
            rows = env.parse((request.get_json(silent=True) or {}).get("readings"))
            if not rows:
                return jsonify({"ok": False, "error": "沒有可用的讀數"}), 400
            env.save(con, rows, datetime.now())
            return jsonify({"ok": True, "saved": len(rows)})
        view = request.args.get("view", "day")
        data = env.query(con, ENV_DAYS.get(view, 1), datetime.now())
        src = outdoor.info()
        for r in data["rooms"]:
            if r["outdoor"]:
                r.update(src.get(r["room"], {}))
        return jsonify(data)
    finally:
        con.close()


@app.route("/api/meters")
def api_meters():
    return jsonify([{"custNo": c, "name": n} for c, n in storage.METERS.items()])


@app.route("/api/15min")
def api_15min():
    meter = request.args.get("meter", "")
    date = request.args.get("date") or datetime.now().date().isoformat()
    cust = _meter_to_cust(meter)
    if not cust:
        return jsonify({"error": f"unknown meter {meter!r}"}), 400
    con = storage.connect()
    rows = con.execute(
        "SELECT time, power, line_color, is_missing FROM readings_15min"
        " WHERE cust_no=? AND date=? ORDER BY time",
        (cust, date),
    ).fetchall()
    con.close()
    return jsonify({
        "cust_no": cust, "name": storage.METERS.get(cust), "date": date,
        "points": [dict(r) for r in rows],
    })


@app.route("/api/daily")
def api_daily():
    """最近 N 天每日 kWh / 尖離峰 (帳單規則, 國定假日算離峰) / 估算流動電費。"""
    meter = request.args.get("meter", "")
    days = int(request.args.get("days", 30))
    cust = _meter_to_cust(meter)
    if not cust:
        return jsonify({"error": f"unknown meter {meter!r}"}), 400
    today = datetime.now().date()
    con = storage.connect()
    rows = costs.daily(con, cust, today - timedelta(days=days - 1), today)
    con.close()
    return jsonify({"cust_no": cust, "name": storage.METERS.get(cust),
                    "tariff": tariff.METER_TARIFF[cust], "days": rows})


@app.route("/api/cycle")
def api_cycle():
    """本期 (尚未出帳) 累計與預估。"""
    today = datetime.now().date()
    con = storage.connect()
    out = [costs.current_cycle(con, cust, today) for cust in storage.METERS]
    con.close()
    return jsonify(out)


@app.route("/api/bills")
def api_bills():
    """帳單 vs 反推費率 vs AMI 估算。"""
    con = storage.connect()
    out = {storage.METERS[c]: costs.bill_check(con, c) for c in storage.METERS}
    con.close()
    return jsonify(out)


@app.route("/api/compare")
def api_compare():
    """同一天, 兩個電號對比 15 分鐘序列。"""
    date = request.args.get("date") or datetime.now().date().isoformat()
    out = {"date": date, "meters": []}
    con = storage.connect()
    for cust, name in storage.METERS.items():
        rows = con.execute(
            "SELECT time, power, line_color FROM readings_15min"
            " WHERE cust_no=? AND date=? ORDER BY time",
            (cust, date),
        ).fetchall()
        d = datetime.fromisoformat(date).date()
        kind = tariff.METER_TARIFF[cust]
        pts = []
        for r in rows:
            c = tariff.billing_color(d, r["line_color"]) if kind == "tou2" else None
            price = tariff.tou_rate(d, c) if c else None
            pts.append({"time": r["time"], "power": r["power"], "bill_color": c, "price": price})
        out["meters"].append({"cust_no": cust, "name": name, "tariff": kind,
                              "holiday": d in tariff.holidays(d.year), "points": pts})
    con.close()
    return jsonify(out)


@app.route("/api/status")
def api_status():
    con = storage.connect()
    counts = {}
    for t in ("readings_15min", "readings_day", "readings_month", "readings_year"):
        counts[t] = con.execute(f"SELECT COUNT(*) AS n FROM {t}").fetchone()["n"]
    recent = con.execute(
        "SELECT started, finished, ok, note FROM sync_log"
        " ORDER BY id DESC LIMIT 10"
    ).fetchall()
    # 各電號的資料範圍
    ranges = []
    for cust, name in storage.METERS.items():
        row = con.execute(
            "SELECT MIN(date) AS first_date, MAX(date) AS last_date, COUNT(DISTINCT date) AS days"
            " FROM readings_15min WHERE cust_no=?", (cust,)
        ).fetchone()
        ranges.append({"cust_no": cust, "name": name, **dict(row)})
    con.close()
    return jsonify({
        "state": _sync_state,
        "sync_minutes": SYNC_MINUTES,
        "counts": counts,
        "sync_log": [dict(r) for r in recent],
        "ranges": ranges,
        "holiday_warning": tariff.holiday_warning(),
    })


@app.route("/api/sync", methods=["POST"])
def api_sync():
    r = run_sync()
    return jsonify(r)


# -----------------------------------------------------------------------------

def _lan_ip() -> str:
    import socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8789)
    ap.add_argument("--host", default="0.0.0.0", help="0.0.0.0=對外開放; 127.0.0.1=只本機")
    ap.add_argument("--no-sync", action="store_true",
                    help="不跑背景同步 (keeper.py 自己跑時用這個)")
    args = ap.parse_args()

    if not args.no_sync:
        t = threading.Thread(target=sync_loop, daemon=True)
        t.start()

    ip = _lan_ip()
    print(f"台電 AMI Dashboard v{version.VERSION} (build {version.build_time():%Y-%m-%d %H:%M})")
    print(f"→ 本機:    http://127.0.0.1:{args.port}/")
    print(f"→ 區網:    http://{ip}:{args.port}/   (其他裝置用這個)")
    print(f"→ 背景同步: {'關閉 (由 keeper.py 負責)' if args.no_sync else f'每 {SYNC_MINUTES} 分鐘'}")
    app.run(host=args.host, port=args.port, debug=False, use_reloader=False)


if __name__ == "__main__":
    main()
