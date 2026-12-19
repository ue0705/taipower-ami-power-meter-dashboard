"""常駐: 每 TAPO_INTERVAL 秒 (預設 30) 讀一次 Tapo 插座, 存進 ami.db 的 plug_readings。
TAPO_HOST 有多顆時, 每顆各跑一個迴圈, 一顆離線不影響其他顆。

容器 ami-tapo 執行這支。沒設定 TAPO_HOST/帳密時只印一行就待命, 不會一直重啟。
連線斷掉就重新握手; 連續失敗時拉長間隔 (最長 5 分鐘), 避免狂打插座。
"""
from __future__ import annotations

import asyncio
import os
import time
from datetime import datetime

import storage
import tapo

INTERVAL = max(10, int(os.getenv("TAPO_INTERVAL", "30")))
MAX_BACKOFF = 300


def log(msg: str) -> None:
    print(f"[{datetime.now():%m-%d %H:%M:%S}] {msg}", flush=True)


async def run(host: str) -> None:
    dev = None
    fails = 0
    last_state = None
    while True:
        started = time.monotonic()
        try:
            if dev is None:
                dev = await tapo.connect(host)
                log(f"已連上插座 {dev.model} ({host})")
            else:
                await asyncio.wait_for(dev.update(), tapo.TIMEOUT)
            r = tapo.snapshot(dev, host)
            con = storage.connect()
            with con:
                storage.insert_plug(con, r)
            con.close()
            if fails:
                log(f"{host} 恢復 (之前連續失敗 {fails} 次)")
            if r["is_on"] != last_state:
                log(f"{r['name']}: {'開' if r['is_on'] else '關'}  {r['power_w']} W  {r['voltage_v']} V")
                last_state = r["is_on"]
            fails = 0
        except Exception as e:  # noqa: BLE001
            fails += 1
            if fails in (1, 5) or fails % 60 == 0:
                log(f"{host} 讀取失敗 ({fails}): {type(e).__name__}: {e}")
            if dev is not None:
                try:
                    await dev.disconnect()
                except Exception:  # noqa: BLE001
                    pass
                dev = None
        wait = INTERVAL if not fails else min(MAX_BACKOFF, INTERVAL * 2 ** min(fails - 1, 4))
        await asyncio.sleep(max(1.0, wait - (time.monotonic() - started)))


def main() -> None:
    if not tapo.enabled():
        log("沒有設定 TAPO_HOST / TAPO_USERNAME / TAPO_PASSWORD, 插座紀錄停用")
        while True:
            time.sleep(3600)
    hs = tapo.hosts()
    log(f"Tapo 插座紀錄啟動, {len(hs)} 顆, 每 {INTERVAL} 秒一筆")

    async def all_plugs():
        await asyncio.gather(*(run(h) for h in hs))
    asyncio.run(all_plugs())


if __name__ == "__main__":
    main()
