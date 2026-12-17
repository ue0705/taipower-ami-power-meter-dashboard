"""
台電 AMI 資料抓取 + 本機 SQLite 入庫

Session 來源 (依序):
  1. state.json  — login.py 登入後存下的 cookie (keeper.py 會持續續命)
  2. 日常 Chrome 的 cookie (browser_cookie3), 只在沒有 state.json 時使用

使用:
    python3 fetch_ami.py                       # 用預設日/月/年範圍
    python3 fetch_ami.py --days-15min 7 ...    # 自訂範圍
    python3 fetch_ami.py --quiet
"""
from __future__ import annotations

import argparse
import json
import os
import re
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import unquote

import requests

import storage

ROOT = Path(__file__).parent
STATE_FILE = Path(os.getenv("AMI_DATA_DIR") or ROOT) / "state.json"
BASE = "https://service.taipower.com.tw"
OVERVIEW_PATH = "/ebpps2/bill/myebill-overview"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, */*",
    "Accept-Language": "zh-TW,zh;q=0.9",
    "X-Requested-With": "XMLHttpRequest",
}


# 總覽頁 (約 75 KB) 常要 15～30 秒才回, 讀取逾時 30 秒會把慢但成功的回應切掉。
# (連線逾時, 讀取逾時) 秒; 續命、找電號、dashboard 貼 SESSION 都用這個。
# 注意: urllib3 的 TLS 握手用的是「連線逾時」, 台電握手有時要 10 秒以上, 所以維持舊版的 30 秒。
OVERVIEW_TIMEOUT = (30, 60)


class AuthError(RuntimeError):
    """台電 session 失效, 需要重新 login.py。"""


# ----------------------------------------------------------------------------
# Session
# ----------------------------------------------------------------------------

def mk_session_from_cookies(cookies: list[dict]) -> requests.Session:
    s = requests.Session()
    s.headers.update(HEADERS)
    for c in cookies:
        s.cookies.set(c["name"], c["value"],
                      domain=c.get("domain") or "service.taipower.com.tw",
                      path=c.get("path") or "/")
    return s


def save_state(cookies: list[dict]) -> None:
    """把 taipower 的 cookie 存到 state.json (權限 600)。"""
    keep = [
        {"name": c["name"], "value": c["value"],
         "domain": c.get("domain") or "service.taipower.com.tw",
         "path": c.get("path") or "/"}
        for c in cookies
        if "taipower.com.tw" in (c.get("domain") or "taipower.com.tw")
    ]
    payload = {"saved_at": datetime.now().isoformat(timespec="seconds"), "cookies": keep}
    tmp = STATE_FILE.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)


def save_state_session(sess: requests.Session) -> None:
    """把 session 目前的 cookie 寫回 state.json (伺服器若換發 SESSION 才不會丟)。"""
    save_state([
        {"name": c.name, "value": c.value, "domain": c.domain, "path": c.path}
        for c in sess.cookies
    ])


def load_state_session() -> requests.Session | None:
    if not STATE_FILE.exists():
        return None
    try:
        cookies = json.loads(STATE_FILE.read_text(encoding="utf-8")).get("cookies") or []
    except ValueError:
        return None
    if not any(c.get("name") == "SESSION" for c in cookies):
        return None
    return mk_session_from_cookies(cookies)


SESSION_RE = re.compile(r"^[A-Za-z0-9+/=_\-]{16,256}$")


def adopt_session_value(raw: str) -> int:
    """
    用別台電腦登入後複製來的 SESSION cookie 值建立 session:
    先打台電驗證 (找得到電號才算), 通過才寫入 state.json; 回傳電號數。
    raw 可以是純值, 也可以是 "SESSION=xxx" 或整串 cookie header。失敗丟 ValueError / AuthError。
    """
    v = (raw or "").strip().strip('"').strip("'")
    m = re.search(r"(?:^|[;\s])SESSION=([^;\s]+)", v)
    if m:
        v = m.group(1)
    if not SESSION_RE.match(v):
        raise ValueError("格式不對: 請貼 SESSION 這個 cookie 的 Value")
    sess = mk_session_from_cookies([{"name": "SESSION", "value": v,
                                     "domain": "service.taipower.com.tw", "path": "/ebpps2"}])
    tokens = discover_tokens(sess)          # 無效會丟 AuthError
    if not tokens:
        raise AuthError("登入有效但找不到任何電號")
    save_state_session(sess)
    return len(tokens)


def state_info() -> dict:
    """state.json 摘要 (不含 cookie 值): saved_at = keeper 最後一次確認 session 有效的時間。"""
    try:
        d = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {"has_session": False, "saved_at": None}
    return {"has_session": any(c.get("name") == "SESSION" for c in d.get("cookies") or []),
            "saved_at": d.get("saved_at")}


def mk_session_chrome() -> requests.Session:
    import browser_cookie3
    jar = browser_cookie3.chrome(domain_name="taipower.com.tw")
    if "SESSION" not in [c.name for c in jar]:
        raise AuthError("Chrome 裡沒有 taipower SESSION cookie")
    s = requests.Session()
    s.headers.update(HEADERS)
    s.cookies = jar
    return s


def mk_session_auto() -> tuple[requests.Session, bool]:
    """回傳 (session, 是否來自 state.json)。"""
    s = load_state_session()
    if s is not None:
        return s, True
    return mk_session_chrome(), False


# ----------------------------------------------------------------------------
# HTTP
# ----------------------------------------------------------------------------

def check_login(sess: requests.Session) -> str:
    """確認 session 有效, 回傳 overview HTML; 無效丟 AuthError。"""
    r = sess.get(BASE + OVERVIEW_PATH, timeout=OVERVIEW_TIMEOUT)
    if r.status_code != 200 or "/ebpps2/login" in r.url:
        raise AuthError(f"session 失效 (HTTP {r.status_code}) — 請執行 python3 login.py")
    return r.text


def discover_tokens(sess: requests.Session) -> list[str]:
    html = check_login(sess)
    return [unquote(t) for t in dict.fromkeys(re.findall(r"amidashball/([^\"'<>\s]+)", html))]


def get_json(sess: requests.Session, path: str, params: dict, referer: str) -> dict | None:
    """
    dict  → 成功 (台電對「該日無資料」回 200 空 body, 這裡回 {})
    None  → 網路/伺服器錯誤 (不代表沒資料)
    AuthError → session 失效
    """
    try:
        r = sess.get(BASE + path, params=params, headers={"Referer": referer}, timeout=30)
    except requests.RequestException as e:
        print(f"   ✗ {path}: {e}")
        return None
    if r.status_code in (401, 403) or "/ebpps2/login" in r.url:
        raise AuthError(f"session 失效 (HTTP {r.status_code}) — 請執行 python3 login.py")
    if r.status_code != 200:
        print(f"   ✗ {path}: HTTP {r.status_code}")
        return None
    if not r.content.strip():
        return {}
    try:
        return r.json()
    except ValueError:
        print(f"   ✗ {path}: 回應不是 JSON")
        return None


# ----------------------------------------------------------------------------
# Sync
# ----------------------------------------------------------------------------

def _harvest(sess: requests.Session, con, args) -> str:
    tokens = discover_tokens(sess)
    today = datetime.now().date()
    total = {"15min": 0, "day": 0, "month": 0, "year": 0}

    for idx, token in enumerate(tokens, 1):
        referer = f"{BASE}/ebpps2/amichart/amidashball/{token}"
        if not args.quiet:
            print(f"\n=== m{idx}: {token[:20]}... ===")

        for i in range(args.days_15min):
            day = (today - timedelta(days=i)).isoformat()
            data = get_json(sess, "/ebpps2/amichart/api/fifteenlist",
                            {"enkey": token, "day": day}, referer)
            if data:
                n = storage.ingest_fifteen(con, day, data)
                total["15min"] += n
                if not args.quiet: print(f"   15min {day}: {n} 筆")

        for i in range(args.days_daily):
            day = (today - timedelta(days=i)).isoformat()
            data = get_json(sess, "/ebpps2/amichart/api/daylist",
                            {"enkey": token, "day": day}, referer)
            if data:
                n = storage.ingest_day(con, day, data)
                total["day"] += n
                if not args.quiet: print(f"   day   {day}: {n} 筆")

        y, m = today.year - 1911, today.month
        for _ in range(args.months):
            yyymm = f"{y}-{m:02d}"
            data = get_json(sess, "/ebpps2/amichart/api/monthlist",
                            {"enkey": token, "yyymm": yyymm}, referer)
            if data:
                n = storage.ingest_month(con, yyymm, data)
                total["month"] += n
                if not args.quiet: print(f"   month {yyymm}: {n} 筆")
            m -= 1
            if m == 0:
                y, m = y - 1, 12

        for i in range(args.years):
            yyy = str(today.year - 1911 - i)
            data = get_json(sess, "/ebpps2/amichart/api/yearlist",
                            {"enkey": token, "year": yyy}, referer)
            if data:
                n = storage.ingest_year(con, yyy, data)
                total["year"] += n
                if not args.quiet: print(f"   year  {yyy}: {n} 筆")

        con.commit()

    return f"tokens={len(tokens)} {total}"


def sync_once(args, sess: requests.Session | None = None) -> tuple[bool, str]:
    """執行一次同步。回傳 (成功?, 說明); session 失效時說明以 'AUTH:' 開頭。"""
    started = datetime.now().isoformat(timespec="seconds")
    from_state = False
    ok, note = False, ""
    con = storage.connect()
    try:
        if sess is None:
            sess, from_state = mk_session_auto()
        note = _harvest(sess, con, args)
        ok = True
        if from_state:
            save_state_session(sess)
    except AuthError as e:
        note = f"AUTH: {e}"
    except Exception as e:
        note = f"ERROR: {e}"
    con.commit()
    storage.log_sync(con, started, datetime.now().isoformat(timespec="seconds"), ok, note)
    con.commit()
    con.close()
    return ok, note


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days-15min", type=int, default=7)
    ap.add_argument("--days-daily", type=int, default=30)
    ap.add_argument("--months",     type=int, default=12)
    ap.add_argument("--years",      type=int, default=3)
    ap.add_argument("--quiet",      action="store_true")
    args = ap.parse_args()

    ok, note = sync_once(args)
    print(f"\n{'✓' if ok else '✗'} {note}")


if __name__ == "__main__":
    main()
