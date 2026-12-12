"""
登入流程 debug: 全程不關閉 Chrome, 印出 URL / navigation / network / page 事件,
由腳本填帳密並代按登入, 你只需要觀察。結束請自己 Ctrl+C。
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

from dotenv import load_dotenv
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).parent
PROFILE_DIR = ROOT / "chrome_profile"
load_dotenv(ROOT / ".env")

UID = os.getenv("TAIPOWER_ID", "").strip()
PWD = os.getenv("TAIPOWER_PASSWORD", "").strip()
if not UID or not PWD:
    sys.exit("請先設定 .env")

BASE = "https://service.taipower.com.tw"


def main() -> None:
    PROFILE_DIR.mkdir(exist_ok=True)
    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE_DIR),
            channel="chrome",
            headless=False,
            viewport={"width": 1280, "height": 900},
            args=["--disable-blink-features=AutomationControlled"],
        )

        def on_page(p):
            print(f"[page+] {p.url}")
            p.on("close", lambda: print(f"[page-] (closed)"))
            p.on("framenavigated", lambda f: print(f"[nav]   {f.url}"))
            p.on("response", lambda r: print(f"[resp]  {r.status} {r.request.method} {r.url[:120]}"))
            p.on("dialog", lambda d: print(f"[dlg]   {d.type}: {d.message}"))

        ctx.on("page", on_page)

        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        on_page(page)

        print("→ goto /ebpps2/login")
        page.goto(f"{BASE}/ebpps2/login", wait_until="domcontentloaded")
        time.sleep(1)

        print("→ 填入帳密")
        page.fill("input#username", UID)
        page.fill("input#password", PWD)
        time.sleep(1)

        print("→ 等 Cloudflare Turnstile token 自動產生 (最多 10 秒)")
        for i in range(10):
            try:
                tok = page.locator("input[name='cf-turnstile-response']").input_value()
            except Exception:
                tok = ""
            print(f"   turnstile token ({i+1}s): {'有 ('+str(len(tok))+' chars)' if tok else '無'}")
            if tok:
                break
            time.sleep(1)

        print("→ 點擊登入鈕")
        try:
            page.locator("form button[type='submit']").click()
        except Exception as e:
            print(f"   click err: {e}")

        print("→ 之後 90 秒, 腳本持續輪詢所有分頁 URL / cookie 數量, 你自己觀察...")
        for i in range(90):
            try:
                urls = [p.url for p in ctx.pages]
                cookies = ctx.cookies()
                tp = [c["name"] for c in cookies if "taipower" in c.get("domain", "")]
                print(f"[{i+1:02d}s] pages={urls}  cookies={len(tp)} ({tp[:5]}...)")
            except Exception as e:
                print(f"[{i+1:02d}s] err: {e}")
            time.sleep(1)

        print("→ 90 秒結束, Chrome 保持開著, 按 Ctrl+C 才會關。")
        try:
            while True:
                time.sleep(5)
        except KeyboardInterrupt:
            pass
        ctx.close()


if __name__ == "__main__":
    main()
