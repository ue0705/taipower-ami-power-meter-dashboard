#!/usr/bin/env python3
"""(只在 Mac 上跑) 用「捷徑」讀 HomeKit 的溫濕度, 上傳到 NAS 的 /api/env。

設定檔 env_sensors.json (不進 git), 值是捷徑的 UUID (shortcuts list --show-identifiers):
  [{"home": "我家", "room": "客廳", "temp": "<UUID>", "humidity": "<UUID>"}]
NAS 網址讀 deploy.env 的 NAS_URL。每個捷徑只放一個「取得狀態」動作。

  python3 env_push.py              # 讀一次並上傳
  python3 env_push.py --dry-run    # 只讀、印出, 不上傳
  python3 env_push.py --install    # 用 launchd 在每小時 00、10、20、30、40、50 分執行
  python3 env_push.py --uninstall
"""
from __future__ import annotations

import argparse
import json
import os
import plistlib
import re
import subprocess
import sys
import tempfile
import urllib.request
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
LABEL = "local.ami-env-push"
PLIST = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
LOG = Path.home() / "Library" / "Logs" / "ami-env-push.log"
EVERY_MIN = 10      # 切齊整點: 00、10、20…分


def log(msg: str) -> None:
    print(f"[{datetime.now():%m-%d %H:%M:%S}] {msg}", flush=True)


def read_shortcut(uuid: str) -> float | None:
    """執行捷徑, 回傳數值 ('19.3°C' → 19.3); 失敗回 None。"""
    with tempfile.TemporaryDirectory() as d:
        out = Path(d) / "out"
        try:
            subprocess.run(["/usr/bin/shortcuts", "run", uuid, "--output-path", str(out),
                            "--output-type", "public.plain-text"],
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=90, check=True)
            m = re.search(r"-?\d+(?:\.\d+)?", out.read_text(encoding="utf-8"))
            return float(m.group(0)) if m else None
        except (subprocess.SubprocessError, OSError, UnicodeDecodeError) as e:
            log(f"捷徑 {uuid[:8]} 失敗 ({type(e).__name__})")
            return None


def nas_url() -> str:
    url = os.environ.get("NAS_URL")
    if not url:
        for line in (HERE / "deploy.env").read_text(encoding="utf-8").splitlines():
            if line.strip().startswith("NAS_URL="):
                url = line.split("=", 1)[1].strip().strip("\"'")
    if not url:
        sys.exit("✗ deploy.env 沒有 NAS_URL")
    return url.rstrip("/")


def push(dry_run: bool) -> None:
    sensors = json.loads((HERE / "env_sensors.json").read_text(encoding="utf-8"))
    readings = [{"home": s["home"], "room": s["room"],
                 "temp": read_shortcut(s["temp"]), "humidity": read_shortcut(s["humidity"])} for s in sensors]
    summary = "; ".join(f"{r['home']}/{r['room']} {r['temp']} {r['humidity']}" for r in readings)
    if dry_run:
        log(summary)
        return
    req = urllib.request.Request(nas_url() + "/api/env", data=json.dumps({"readings": readings}).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            log(f"上傳 {json.load(r).get('saved')} 筆 | {summary}")
    except (OSError, ValueError) as e:
        log(f"上傳失敗 ({e}) | {summary}")
        sys.exit(1)


def install() -> None:
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    PLIST.write_bytes(plistlib.dumps({
        "Label": LABEL, "ProgramArguments": ["/usr/bin/python3", str(HERE / "env_push.py")],
        "StartCalendarInterval": [{"Minute": m} for m in range(0, 60, EVERY_MIN)],
        "StandardOutPath": str(LOG), "StandardErrorPath": str(LOG)}))
    domain = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", f"{domain}/{LABEL}"], capture_output=True)
    subprocess.run(["launchctl", "bootstrap", domain, str(PLIST)], check=True)
    print(f"✓ 已排程每 {EVERY_MIN} 分鐘執行 (切齊整點); log: {LOG}")


def uninstall() -> None:
    subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"], capture_output=True)
    PLIST.unlink(missing_ok=True)
    print("✓ 已移除排程")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--install", action="store_true")
    ap.add_argument("--uninstall", action="store_true")
    args = ap.parse_args()
    if args.install:
        install()
    elif args.uninstall:
        uninstall()
    else:
        push(args.dry_run)


if __name__ == "__main__":
    main()
