"""
常駐同步 daemon (不開瀏覽器, 只用 state.json 的 cookie):
  - 每 --interval 分鐘打一次台電, 讓 session 不會因閒置被踢
  - 逾時或網路錯誤時不等下一輪: 1～2 分鐘後就重試續命, 直到成功
    (從 log 看, 最後一次成功請求後約 30 分鐘就會收到 401; 連續兩次逾時就會掉線)
  - 每 --sync-minutes 分鐘做一次完整同步進 ami.db
  - 帳單: 依最新帳單的「下次抄表日」推算出帳日, 到期後才去抓 (每 12 小時一次直到抓到),
    平常完全不碰帳單頁; 抓到新帳單發 macOS 通知
  - 林口尖峰時段每小時用電 >= 門檻 (dashboard 設定) 的新事件 → 發通知 (抓尖峰充電的電動車)
  - session 失效時發 macOS 通知, 你跑一次 python3 login.py 後自動恢復

啟動:
    python3 keeper.py              # 常駐, Ctrl+C 停
    python3 keeper.py --once       # 同步一次就退出
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import requests

import alerts
import ebill
import fetch_ami
import grid
import outdoor
import storage
import tariff

RENOTIFY_SECONDS = 3 * 3600
# 逾時/網路錯誤後的重試間隔 (秒), 用完就一直用最後一個; 一次成功就回到正常的 --interval
RETRY_DELAYS = (60, 90, 120)
# 距上次成功超過這麼久就不再密集重試 (session 多半已經失效, 下一次會收到 401)
RETRY_WINDOW_SECONDS = 40 * 60
BILL_RETRY_SECONDS = 12 * 3600
_last_bill_check = 0.0


def _discord_url() -> str:
    try:
        from dotenv import load_dotenv
        load_dotenv(Path(__file__).resolve().parent / ".env")
    except ImportError:
        pass
    return os.environ.get("DISCORD_WEBHOOK_URL", "")


DASHBOARD_URL = os.getenv("DASHBOARD_URL", "http://localhost:8789/")


def notify(title: str, msg: str) -> None:
    """macOS 通知 + Discord webhook (.env 的 DISCORD_WEBHOOK_URL, 沒設就略過)。"""
    safe = msg.replace("\\", " ").replace('"', "'")[:200]
    try:
        if sys.platform == "darwin":          # 只有在 Mac 上跑時才發系統通知; NAS/Docker 只發 Discord
          subprocess.run(
            ["osascript", "-e",
             f'display notification "{safe}" with title "{title}" sound name "Glass"'],
            check=False, capture_output=True, timeout=5)
    except Exception:
        pass
    url = _discord_url()
    if url:
        try:
            r = requests.post(url, json={"username": "AMI keeper", "content": f"**{title}**\n{msg}"[:1900]},
                              timeout=10)
            if r.status_code >= 300:
                print(f"[discord] {r.status_code} {r.text[:120]}", flush=True)
        except requests.RequestException as e:
            print(f"[discord] 送出失敗: {e}", flush=True)


def _session_fingerprint() -> tuple[str | None, str | None]:
    """(SESSION cookie 的雜湊, state.json 的 saved_at); 用來判斷是不是新登入, 不印出 cookie 值。"""
    import hashlib
    import json
    try:
        d = json.loads(fetch_ami.STATE_FILE.read_text())
    except Exception:
        return None, None
    v = next((c["value"] for c in d.get("cookies", []) if c.get("name") == "SESSION"), None)
    return (hashlib.sha256(v.encode()).hexdigest()[:12] if v else None), d.get("saved_at")


def check_peak_alerts() -> str:
    """林口尖峰時段高用電: 新出現的事件發通知 (門檻在 dashboard 設定, settings.json)。"""
    try:
        fresh = alerts.new_events_to_notify()
    except Exception as e:  # noqa: BLE001  警示失敗不影響同步
        return f"尖峰警示: 檢查失敗 {e}"
    if not fresh:
        return "尖峰警示: 無新事件"
    th = alerts.load_settings()["peak_alert_kwh"]
    notify(f"⚠️ 林口尖峰時段用電 ≥ {th} kWh/h",
           "\n".join(alerts.describe(e) for e in fresh) + "\n→ 可能有電動車在尖峰充電, 請確認充電排程")
    return f"尖峰警示: 通知 {len(fresh)} 筆"


def check_holiday_table() -> str:
    """台電假日表快過期時發 Discord, 30 天最多一次。"""
    warn = tariff.holiday_warning()
    if not warn:
        return ""
    mark = storage.DATA_DIR / "holiday_notified"
    if not mark.exists() or time.time() - mark.stat().st_mtime > 30 * 86400:
        notify("⚠️ 台電假日表需要更新", warn)
        mark.touch()
    return " | 假日表: 需要更新"


def check_bills(sess) -> str:
    """到出帳時間才去台電抓新帳單。"""
    global _last_bill_check
    is_due, why = ebill.due()
    if not is_due:
        return f"帳單: 未到期 ({why})"
    if time.time() - _last_bill_check < BILL_RETRY_SECONDS:
        return "帳單: 12 小時內查過, 稍後再試"
    _last_bill_check = time.time()
    new = ebill.fetch_new(sess)
    if not new:
        return f"帳單: 還沒出 ({why})"
    con = storage.connect()
    lines = []
    for item in new:
        cust, period = item.split()
        r = con.execute("SELECT total, kwh_total FROM bills WHERE cust_no=? AND period=?", (cust, period)).fetchone()
        lines.append(f"{storage.METERS.get(cust, cust)} {period[:3]}/{period[3:]} "
                     f"{r['kwh_total']:.0f} 度 NT${r['total']:,.0f}")
    con.close()
    notify("台電新帳單", "；".join(lines))
    return "帳單: 新匯入 " + ", ".join(lines)


def tick(args, do_sync: bool) -> tuple[bool, str, bool]:
    """回傳 (session 有效?, 說明, 這次有沒有成功打到台電)。

    第三個值是 False (逾時、網路錯誤、sync 失敗) 時, 台電那邊的閒置計時沒有被重設, 要盡快重試。
    """
    loaded_fp = _session_fingerprint()[0]
    sess = fetch_ami.load_state_session()
    if sess is None:
        return False, "沒有 state.json, 請先執行 python3 login.py", False
    try:
        if do_sync:
            sync_args = SimpleNamespace(
                days_15min=args.days_15min, days_daily=args.days_daily,
                months=args.months, years=args.years, quiet=True)
            ok, note = fetch_ami.sync_once(sync_args, sess=sess)
            if not ok and note.startswith("AUTH"):
                return False, note, False
            touched = ok
            msg = f"sync {'✓' if ok else '✗'} {note}"
            msg += " | " + check_bills(sess)
            msg += " | " + check_peak_alerts()
            msg += check_holiday_table()
        else:
            fetch_ami.check_login(sess)
            touched = True
            msg = "keepalive ✓"
    except fetch_ami.AuthError as e:
        return False, str(e), False
    except requests.RequestException as e:
        return True, f"網路錯誤: {e}", False
    # tick 期間若有人從 dashboard / login.py 換了新 session, 就別用舊的蓋回去
    if _session_fingerprint()[0] == loaded_fp:
        fetch_ami.save_state_session(sess)
    return True, msg, touched


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="同步一次就退出")
    ap.add_argument("--interval", type=int, default=10, help="續命間隔 (分鐘)")
    ap.add_argument("--sync-minutes", type=int, default=60, help="完整同步間隔 (分鐘)")
    ap.add_argument("--days-15min", type=int, default=3)
    ap.add_argument("--days-daily", type=int, default=7)
    ap.add_argument("--months",     type=int, default=2)
    ap.add_argument("--years",      type=int, default=1)
    args = ap.parse_args()

    if args.once:
        alive, msg, _ = tick(args, do_sync=True)
        print(msg)
        sys.exit(0 if alive else 1)

    sync_every = max(1, round(args.sync_minutes / args.interval))
    print(f"keeper 啟動: 每 {args.interval} 分鐘續命, 每 {sync_every * args.interval} 分鐘同步")
    outdoor.start()                      # 戶外溫濕度 (氣象署), 獨立執行緒
    grid.start(notify)                   # 全台供電資訊 (台電開放資料) 每 10 分鐘一筆, 獨立執行緒

    n = 0
    sync_pending = False                 # 上一次完整同步失敗 (逾時等), 下一個正常 tick 補做
    retry = 0                            # 目前是第幾次重試 (0 = 正常排程)
    last_ok = time.time()                # 最後一次成功打到台電的時間
    last_notified = 0.0
    seen_fp, login_at, was_alive = None, None, False
    while True:
        fp, saved_at = _session_fingerprint()
        if fp and fp != seen_fp:          # 新的 session (login.py 剛存的): 記下登入時間
            seen_fp, login_at = fp, saved_at
            last_ok = time.time()         # 存檔前剛驗證過, 閒置計時從現在算
        if retry:                         # 重試只續命 (打總覽頁), 不做完整同步, 也不推進同步排程
            do_sync = False
            alive, msg, touched = tick(args, do_sync=False)
            msg = f"重試 {retry}: {msg}"
        else:
            do_sync = n % sync_every == 0 or sync_pending
            alive, msg, touched = tick(args, do_sync=do_sync)
            if do_sync and alive:
                sync_pending = not touched    # 同步沒成功 → 下一個正常 tick (約 10 分鐘後) 補做
                if sync_pending:
                    msg += " | 下一輪補做同步"
        if touched:
            last_ok = time.time()
        wait = args.interval * 60
        idle = time.time() - last_ok
        if alive and not touched and idle < RETRY_WINDOW_SECONDS:
            wait = RETRY_DELAYS[min(retry, len(RETRY_DELAYS) - 1)]
            msg += (f" → {wait} 秒後重試 "
                    f"(上次成功 {datetime.fromtimestamp(last_ok):%H:%M}, 已 {idle / 60:.0f} 分鐘)")
            was_retry, retry = bool(retry), retry + 1
        else:
            was_retry, retry = bool(retry), 0
        print(f"[{datetime.now():%m-%d %H:%M:%S}] {msg}", flush=True)
        if touched:
            # 只有真的打到台電才算「活著」; 失效期間遇到逾時不能算, 否則下一次 401
            # 會重印 session 壽命 (起點也錯), 還會把 3 小時的重發間隔歸零而重複通知
            last_notified = 0.0
            was_alive = True
        if alive:
            if not was_retry:
                n += 1
        else:
            sync_pending = False
            # 失效期間 n 不前進: 重新登入後的第一個 tick 就是完整同步
            n = 0
            life = ""
            if was_alive and login_at:
                mins = (datetime.now() - datetime.fromisoformat(login_at)).total_seconds() / 60
                life = f"這個 session 從 {login_at[11:16]} 登入, 撐了約 {mins:.0f} 分鐘。"
                print(f"   session 壽命: {life} 最後一次成功請求在 "
                      f"{datetime.fromtimestamp(last_ok):%H:%M}, 距今約 {idle / 60:.0f} 分鐘。", flush=True)
                was_alive = False
            if time.time() - last_notified > RENOTIFY_SECONDS:
                notify("AMI keeper: 需要重新登入",
                       f"台電 session 失效。{life}\n"
                       f"方法 1: 在任一台電腦登入台電後, 把 SESSION cookie 貼到 dashboard 的「台電 session」欄 {DASHBOARD_URL}\n"
                       f"方法 2: 在這台 Mac 執行 python3 login.py")
                last_notified = time.time()
        try:
            time.sleep(wait)
        except KeyboardInterrupt:
            print("\nbye")
            return


if __name__ == "__main__":
    main()
