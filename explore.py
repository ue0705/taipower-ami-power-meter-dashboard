"""探查 AMI 頁面的實際 JS / API 端點"""
import re
import sys
from pathlib import Path
import browser_cookie3
import requests

BASE = "https://service.taipower.com.tw"
OUT = Path(__file__).parent / "raw"
OUT.mkdir(exist_ok=True)

jar = browser_cookie3.chrome(domain_name="taipower.com.tw")
sess = requests.Session()
sess.cookies = jar
sess.headers.update({
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept-Language": "zh-TW,zh;q=0.9",
    "Referer": f"{BASE}/ebpps2/bill/myebill-overview",
})

# 從 overview 取出所有 amidashball 連結
overview_html = (OUT / "overview_20261211_225234.html").read_text(encoding="utf-8", errors="ignore")
tokens = re.findall(r"amidashball/([^\"'<> ]+)", overview_html)
tokens = list(dict.fromkeys(tokens))
print(f"找到 {len(tokens)} 個 amidashball token:")
for t in tokens:
    print(f"  {t}")

# 抓第一個 AMI dashboard 頁
if tokens:
    tok = tokens[0]
    url = f"{BASE}/ebpps2/amichart/amidashball/{tok}"
    print(f"\n→ GET {url}")
    r = sess.get(url, timeout=30, allow_redirects=True)
    print(f"  status={r.status_code}  final={r.url}  size={len(r.content)}")
    out = OUT / "amidashball_page.html"
    out.write_bytes(r.content)
    print(f"  saved {out}")

    # 在 HTML / inline JS 裡找 API / ajax url
    print("\n→ 從頁面搜 API 路徑:")
    patterns = [
        r"url\s*[:=]\s*['\"]([^'\"]+)['\"]",
        r"\$\.(?:get|post|ajax)\(\s*['\"]([^'\"]+)['\"]",
        r"fetch\(\s*['\"]([^'\"]+)['\"]",
        r"/ebpps2/[A-Za-z0-9/_-]+",
    ]
    hits = set()
    for p in patterns:
        for m in re.findall(p, r.text):
            if "/ebpps2/" in m and "assets" not in m and "images" not in m:
                hits.add(m)
    for h in sorted(hits):
        print(f"  {h}")

    # 找 inline JS variable (可能有 AJAX 端點名稱)
    print("\n→ 找 .do / .json / query 相關路徑:")
    for m in re.findall(r"['\"]([^'\"]*(?:\.do|\.json|query[A-Za-z]*|getAmi[A-Za-z]*|amiData)[^'\"]*)['\"]", r.text):
        if "/" in m and len(m) < 200:
            print(f"  {m}")
