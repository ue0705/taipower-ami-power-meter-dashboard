"""印出 Chrome 裡 taipower 的 cookie 現狀"""
import browser_cookie3
from datetime import datetime

jar = browser_cookie3.chrome(domain_name="taipower.com.tw")
for c in jar:
    exp = datetime.fromtimestamp(c.expires) if c.expires else "session"
    print(f"{c.name:20s} = {c.value[:40]:40s}  domain={c.domain}  expires={exp}")
