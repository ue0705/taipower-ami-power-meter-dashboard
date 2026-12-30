"""溫濕度紀錄: 驗證上傳的讀數、存進 env_readings、查詢曲線。

讀數來自 Mac 上的 env_push.py (HomeKit 只有 Apple 裝置讀得到), NAS 只負責收和顯示。
戶外 (home=OUTDOOR) 則由 outdoor.py 抓中央氣象署的資料。
"""
from __future__ import annotations

from datetime import datetime, timedelta

OUTDOOR = "戶外"
MAX_ROOMS = 20
MAX_POINTS = 1500      # 每個房間回傳給圖表的點數上限, 超過就取區間平均


def _num(v, lo: float, hi: float) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return float(v) if lo <= v <= hi else None


def parse(readings) -> list[tuple]:
    """[(home, room, temp, humidity)]; 名稱不合或兩個值都不合理的丟掉。"""
    if not isinstance(readings, list) or len(readings) > MAX_ROOMS:
        return []
    out = []
    for r in readings:
        if not isinstance(r, dict):
            continue
        home, room = str(r.get("home", "")).strip(), str(r.get("room", "")).strip()
        temp, hum = _num(r.get("temp"), -20, 60), _num(r.get("humidity"), 0, 100)
        if home and room and len(home) <= 20 and len(room) <= 20 and (temp is not None or hum is not None):
            out.append((home, room, temp, hum))
    return out


def save(con, rows: list[tuple], now: datetime) -> None:
    ts = now.isoformat(timespec="seconds")
    con.executemany("INSERT OR REPLACE INTO env_readings (home, room, ts, temp, humidity) VALUES (?,?,?,?,?)",
                    [(h, r, ts, t, u) for h, r, t, u in rows])
    con.commit()


def _thin(points: list[list]) -> list[list]:
    if len(points) <= MAX_POINTS:
        return points
    step = -(-len(points) // MAX_POINTS)
    out = []
    for i in range(0, len(points), step):
        chunk = points[i:i + step]
        avg = lambda k: round(sum(v) / len(v), 1) if (v := [p[k] for p in chunk if p[k] is not None]) else None
        out.append([chunk[len(chunk) // 2][0], avg(1), avg(2)])
    return out


def query(con, days: int, now: datetime) -> dict:
    """每個房間的最新值與最近 days 天的曲線; 房間照第一次出現的順序排, 戶外放最後。"""
    since = (now - timedelta(days=days)).isoformat(timespec="seconds")
    rooms = []
    for home, room in con.execute(
            "SELECT home, room FROM env_readings GROUP BY home, room ORDER BY home=?, MIN(rowid)", (OUTDOOR,)).fetchall():
        last = con.execute("SELECT ts, temp, humidity FROM env_readings WHERE home=? AND room=?"
                           " ORDER BY ts DESC LIMIT 1", (home, room)).fetchone()
        points = [list(r) for r in con.execute(
            "SELECT ts, temp, humidity FROM env_readings WHERE home=? AND room=? AND ts>=? ORDER BY ts",
            (home, room, since))]
        rooms.append({"home": home, "room": room, "outdoor": home == OUTDOOR, "ts": last[0], "temp": last[1], "humidity": last[2],
                      "age_min": int((now - datetime.fromisoformat(last[0])).total_seconds() // 60),
                      "points": _thin(points)})
    return {"since": since, "until": now.isoformat(timespec="seconds"), "rooms": rooms}
