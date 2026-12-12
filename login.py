"""
互動登入 (session 失效時才需要跑):
  開 Chrome 視窗 → 你按登入通過 Cloudflare → 腳本把 cookie 存到 state.json
  之後 keeper.py 每 10 分鐘續命, 不必再登入。

執行:   python3 login.py
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

from playwright.sync_api import Error as PWError, sync_playwright

import fetch_ami

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).parent / ".env")
except ImportError:
    pass

ROOT = Path(__file__).parent
PROFILE_DIR = ROOT / "chrome_profile"
LOGIN_URL = fetch_ami.BASE + "/ebpps2/login"
OVERVIEW = fetch_ami.BASE + fetch_ami.OVERVIEW_PATH

UID = os.getenv("TAIPOWER_ID", "").strip()
PWD = os.getenv("TAIPOWER_PASSWORD", "").strip()


def logged_in(ctx) -> bool:
    """用瀏覽器自己的 cookie 打 overview, 沒被導回登入頁才算數。"""
    try:
        r = ctx.request.get(OVERVIEW)
    except PWError:
        return False
    return r.status == 200 and "/ebpps2/login" not in r.url


def main() -> None:
    PROFILE_DIR.mkdir(exist_ok=True)
    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE_DIR),
            channel="chrome",
            headless=False,
            viewport={"width": 1200, "height": 900},
            args=["--disable-blink-features=AutomationControlled"],
        )
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=30000)

            if UID and PWD:
                try:
                    page.fill("input#username", UID)
                    page.fill("input#password", PWD)
                    print("帳密已從 .env 填入。")
                except PWError as e:
                    print(f"(自動填入失敗, 請手動輸入: {e})")
            print(">>> 請在 Chrome 視窗按「登入」。偵測到登入成功會自動存檔並關閉 (最長 10 分鐘)。")

            deadline = time.time() + 600
            last_urls: list[str] = []
            ok = False
            while time.time() < deadline:
                # wait_for_timeout 會處理瀏覽器事件; time.sleep 不會, URL 會停在舊值
                page = ctx.pages[0] if ctx.pages else None
                if page is None:
                    sys.exit("✗ 視窗被關掉了, 請重跑 python3 login.py")
                page.wait_for_timeout(1000)
                urls = [p.url for p in ctx.pages]
                if urls != last_urls:
                    for u in urls:
                        print(f"   {u}")
                    last_urls = urls
                left_login = any("taipower.com.tw" in u and "/ebpps2/login" not in u for u in urls)
                if left_login and logged_in(ctx):
                    ok = True
                    break
            if not ok:
                sys.exit("✗ 逾時沒偵測到登入, 請重跑 python3 login.py")

            fetch_ami.save_state(ctx.cookies())
        except PWError as e:
            sys.exit(f"✗ 瀏覽器錯誤 (視窗可能被關掉): {e}")
        finally:
            try:
                ctx.close()
            except PWError:
                pass

    # 用存下來的 cookie 從瀏覽器外再驗一次, keeper 走的就是這條路
    sess = fetch_ami.load_state_session()
    if sess is None:
        sys.exit("✗ 登入後沒拿到 SESSION cookie, 請重跑 python3 login.py")
    try:
        tokens = fetch_ami.discover_tokens(sess)
    except fetch_ami.AuthError as e:
        sys.exit(f"✗ cookie 已存但驗證失敗: {e}")
    fetch_ami.save_state_session(sess)
    print(f"✓ 登入成功, 找到 {len(tokens)} 個電號, session 存到 {fetch_ami.STATE_FILE.name}")


if __name__ == "__main__":
    main()
