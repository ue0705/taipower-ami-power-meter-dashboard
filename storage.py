"""SQLite 儲存: 把台電 AMI JSON 塞進本機 DB (dedupe by PK)。"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterable

DATA_DIR = Path(os.getenv("AMI_DATA_DIR") or Path(__file__).parent)   # 容器裡 = /app/data
DB_PATH = DATA_DIR / "ami.db"

import meters

# 電號 → 位置名稱 (來自 .env 的 AMI_METERS, 見 meters.py)
METERS = meters.NAMES

SCHEMA = """
CREATE TABLE IF NOT EXISTS readings_15min (
    cust_no    TEXT NOT NULL,
    date       TEXT NOT NULL,    -- YYYY-MM-DD
    time       TEXT NOT NULL,    -- HH:MM
    power      REAL,             -- kWh (該 15 分鐘)
    line_color TEXT,             -- 紅=尖峰 綠=離峰
    is_missing INTEGER,
    PRIMARY KEY (cust_no, date, time)
);
CREATE INDEX IF NOT EXISTS idx_15min_cust_date ON readings_15min (cust_no, date);

CREATE TABLE IF NOT EXISTS readings_day (
    cust_no    TEXT NOT NULL,
    date       TEXT NOT NULL,    -- YYYY-MM-DD
    unit       TEXT,             -- '0時','1時'... (4 時段)
    col1       REAL, col2 REAL, col3 REAL, col4 REAL,
    PRIMARY KEY (cust_no, date, unit)
);

CREATE TABLE IF NOT EXISTS readings_month (
    cust_no    TEXT NOT NULL,
    yyymm      TEXT NOT NULL,    -- 民國年-月
    unit       TEXT,             -- 1日 2日 ...
    col1       REAL, col2 REAL, col3 REAL, col4 REAL,
    PRIMARY KEY (cust_no, yyymm, unit)
);

CREATE TABLE IF NOT EXISTS readings_year (
    cust_no    TEXT NOT NULL,
    yyy        TEXT NOT NULL,    -- 民國年
    unit       TEXT,             -- 1月 2月 ...
    col1       REAL, col2 REAL, col3 REAL, col4 REAL,
    PRIMARY KEY (cust_no, yyy, unit)
);

CREATE TABLE IF NOT EXISTS plug_readings (   -- Tapo 智慧插座 (tapo_logger.py 每 30 秒一筆)
    name       TEXT NOT NULL,    -- 插座名稱
    ts         TEXT NOT NULL,    -- ISO datetime (台灣時間)
    is_on      INTEGER,
    power_w    REAL,
    voltage_v  REAL,
    current_a  REAL,
    today_kwh  REAL,             -- 插座自己算的今日累計
    month_kwh  REAL,             -- 插座自己算的本月累計
    host       TEXT,             -- 插座 IP (多顆插座時用來對應開關; 舊資料是 NULL)
    PRIMARY KEY (name, ts)
);
CREATE INDEX IF NOT EXISTS idx_plug_ts ON plug_readings(ts);

CREATE TABLE IF NOT EXISTS plug_15min (     -- plug_readings 超過 48 小時就整理成 15 分鐘一筆 (compact_plugs)
    name       TEXT NOT NULL,
    ts         TEXT NOT NULL,    -- 15 分鐘區段的開始時間 (ISO, 台灣時間)
    host       TEXT,
    is_on      INTEGER,          -- 區段內最後一筆的狀態
    power_w    REAL,             -- 平均
    voltage_v  REAL,
    current_a  REAL,
    kwh        REAL,             -- 平均功率 x 0.25 小時
    n          INTEGER,          -- 由幾筆原始讀數算出
    PRIMARY KEY (name, ts)
);

CREATE TABLE IF NOT EXISTS sync_log (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    started   TEXT NOT NULL,     -- ISO datetime
    finished  TEXT,
    ok        INTEGER,           -- 0/1
    note      TEXT
);
"""


def connect() -> sqlite3.Connection:
    # timeout=30: 寫入衝突時等到 30 秒
    con = sqlite3.connect(DB_PATH, timeout=30.0)
    # WAL: 讀/寫可以同時, 多 writer 排隊但不會立刻 locked
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA busy_timeout=30000")
    con.executescript(SCHEMA)
    if "host" not in {r[1] for r in con.execute("PRAGMA table_info(plug_readings)")}:
        con.execute("ALTER TABLE plug_readings ADD COLUMN host TEXT")   # v1.0.34 前建的表
    con.execute("CREATE INDEX IF NOT EXISTS idx_plug_host ON plug_readings(host, ts)")
    con.row_factory = sqlite3.Row
    return con


def ingest_fifteen(con: sqlite3.Connection, date: str, body: dict) -> int:
    rows = body.get("listAMIBase15MinData") or []
    n = 0
    for r in rows:
        con.execute(
            "INSERT OR REPLACE INTO readings_15min (cust_no, date, time, power, line_color, is_missing)"
            " VALUES (?,?,?,?,?,?)",
            (r.get("custNo"), date, r.get("time"), r.get("power"), r.get("lineColor"), r.get("isMssingData", 0)),
        )
        n += 1
    return n


def ingest_day(con: sqlite3.Connection, date: str, body: dict) -> int:
    rows = body.get("listAMIBase4PeriodData") or []
    custNo = next((r.get("custNo") for r in rows if r.get("custNo")), None)
    n = 0
    for r in rows:
        con.execute(
            "INSERT OR REPLACE INTO readings_day (cust_no, date, unit, col1, col2, col3, col4)"
            " VALUES (?,?,?,?,?,?,?)",
            (r.get("custNo") or custNo, date, r.get("chartUnit"),
             r.get("chartCol1"), r.get("chartCol2"), r.get("chartCol3"), r.get("chartCol4")),
        )
        n += 1
    return n


def ingest_month(con: sqlite3.Connection, yyymm: str, body: dict) -> int:
    rows = body.get("listAMIBase4PeriodData") or []
    custNo = next((r.get("custNo") for r in rows if r.get("custNo")), None)
    n = 0
    for r in rows:
        con.execute(
            "INSERT OR REPLACE INTO readings_month (cust_no, yyymm, unit, col1, col2, col3, col4)"
            " VALUES (?,?,?,?,?,?,?)",
            (r.get("custNo") or custNo, yyymm, r.get("chartUnit"),
             r.get("chartCol1"), r.get("chartCol2"), r.get("chartCol3"), r.get("chartCol4")),
        )
        n += 1
    return n


def ingest_year(con: sqlite3.Connection, yyy: str, body: dict) -> int:
    rows = body.get("listAMIBase4PeriodData") or []
    custNo = next((r.get("custNo") for r in rows if r.get("custNo")), None)
    n = 0
    for r in rows:
        con.execute(
            "INSERT OR REPLACE INTO readings_year (cust_no, yyy, unit, col1, col2, col3, col4)"
            " VALUES (?,?,?,?,?,?,?)",
            (r.get("custNo") or custNo, yyy, r.get("chartUnit"),
             r.get("chartCol1"), r.get("chartCol2"), r.get("chartCol3"), r.get("chartCol4")),
        )
        n += 1
    return n


def log_sync(con: sqlite3.Connection, started: str, finished: str, ok: bool, note: str) -> None:
    con.execute(
        "INSERT INTO sync_log (started, finished, ok, note) VALUES (?,?,?,?)",
        (started, finished, 1 if ok else 0, note),
    )


PLUG_RAW_HOURS = 48     # 原始讀數 (每 30 秒) 只留這麼久, 讓「近 24 小時」圖任何時候都完整


def _slot15(ts: str) -> str:
    return f"{ts[:14]}{int(ts[14:16]) // 15 * 15:02d}:00"


def compact_plugs(con: sqlite3.Connection, now: datetime | None = None) -> int:
    """把超過 PLUG_RAW_HOURS 的原始插座讀數整理成 plug_15min, 再刪掉原始資料。回傳整理掉幾筆。"""
    cutoff = _slot15(((now or datetime.now()) - timedelta(hours=PLUG_RAW_HOURS)).isoformat(timespec="seconds"))
    rows = con.execute("SELECT name, ts, host, is_on, power_w, voltage_v, current_a FROM plug_readings"
                       " WHERE ts < ? ORDER BY name, ts", (cutoff,)).fetchall()
    if not rows:
        return 0
    agg: dict = {}
    for name, ts, host, is_on, p, v, a in rows:
        g = agg.setdefault((name, _slot15(ts)), {"host": None, "is_on": None, "n": 0,
                                                "p": 0.0, "np": 0, "v": 0.0, "nv": 0, "a": 0.0, "na": 0})
        g["n"] += 1
        g["host"] = host or g["host"]
        g["is_on"] = is_on
        if p is not None: g["p"] += p; g["np"] += 1
        if v is not None: g["v"] += v; g["nv"] += 1
        if a is not None: g["a"] += a; g["na"] += 1
    for (name, slot), g in agg.items():
        old = con.execute("SELECT power_w, voltage_v, current_a, n FROM plug_15min WHERE name=? AND ts=?",
                          (name, slot)).fetchone()
        if old and old[3]:   # 同一區段之前整理過 (很少見): 依筆數合併
            for k, i in (("p", 0), ("v", 1), ("a", 2)):
                if old[i] is not None:
                    g[k] += old[i] * old[3]; g["n" + k[0]] += old[3]
            g["n"] += old[3]
        avg = lambda k: g[k] / g["n" + k] if g["n" + k] else None   # noqa: E731
        p = avg("p")
        con.execute("INSERT OR REPLACE INTO plug_15min (name, ts, host, is_on, power_w, voltage_v, current_a, kwh, n)"
                    " VALUES (?,?,?,?,?,?,?,?,?)",
                    (name, slot, g["host"], g["is_on"], p, avg("v"), avg("a"),
                     None if p is None else p * 0.25 / 1000, g["n"]))
    con.execute("DELETE FROM plug_readings WHERE ts < ?", (cutoff,))
    return len(rows)


def insert_plug(con: sqlite3.Connection, r: dict) -> None:
    con.execute(
        "INSERT OR REPLACE INTO plug_readings (name, ts, is_on, power_w, voltage_v, current_a, today_kwh, month_kwh, host)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (r["name"], r["ts"], 1 if r["is_on"] else 0, r["power_w"], r["voltage_v"],
         r["current_a"], r["today_kwh"], r["month_kwh"], r.get("host")),
    )
