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

CREATE TABLE IF NOT EXISTS plug_energy (     -- 插座自己記的用電歷史 (Wh), 跟 Tapo App 同一份數字 (tapo.energy_history)
    name       TEXT NOT NULL,
    unit       TEXT NOT NULL,    -- 'hour' (ts=YYYY-MM-DDTHH, 只留幾天) / 'day' (YYYY-MM-DD) / 'month' (YYYY-MM)
    ts         TEXT NOT NULL,
    host       TEXT,
    wh         REAL,
    PRIMARY KEY (name, unit, ts)
);

CREATE TABLE IF NOT EXISTS env_readings (    -- 室內溫濕度 (Mac 上的 env_push.py 每 10 分鐘上傳)
    home       TEXT NOT NULL,    -- 哪個家
    room       TEXT NOT NULL,    -- 房間
    ts         TEXT NOT NULL,    -- ISO datetime (台灣時間, NAS 收到的時間)
    temp       REAL,             -- °C
    humidity   REAL,             -- %
    PRIMARY KEY (home, room, ts)
);

CREATE TABLE IF NOT EXISTS grid_readings (   -- 全台供電資訊 (grid.py 每 10 分鐘一筆), 單位萬瓩
    ts           TEXT PRIMARY KEY,  -- 台電的發布時間
    load         REAL NOT NULL,     -- 目前用電
    util_rate    REAL,              -- 使用率 %
    peak_load    REAL,              -- 今日預估尖峰
    max_supply   REAL NOT NULL,     -- 今日預估最大供電能力
    reserve      REAL,              -- 預估備轉容量
    reserve_rate REAL,              -- 預估備轉容量率 %
    light        TEXT               -- 燈號 G/Y/O/R/B
);

CREATE TABLE IF NOT EXISTS grid_daily (      -- 全台每日尖峰 (台電開放資料, 2023 年起), 單位萬瓩
    date         TEXT PRIMARY KEY,
    peak_load    REAL NOT NULL,     -- 尖峰負載
    supply       REAL NOT NULL,     -- 淨尖峰供電能力
    reserve      REAL NOT NULL,     -- 備轉容量
    reserve_rate REAL NOT NULL,     -- 備轉容量率 %
    derived      INTEGER NOT NULL   -- 1 = 負載與供電能力由備轉容量和備轉容量率反推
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
    con.execute("DROP TABLE IF EXISTS plug_15min")   # v1.0.35 的 15 分鐘整理, 改用插座自己的用電歷史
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


PLUG_RAW_HOURS = 48     # 原始讀數 (每 30 秒) 只留這麼久: 給即時功率/電壓/電流用
PLUG_HOUR_DAYS = 3      # plug_energy 的每小時資料只留這麼久 (「天」只看最近 24 小時)


def prune_plugs(con: sqlite3.Connection, now: datetime | None = None) -> int:
    """刪掉過期的插座原始讀數與每小時用電。用電歷史以插座自己記的為準 (plug_energy), 不從原始讀數推算。"""
    now = now or datetime.now()
    n = con.execute("DELETE FROM plug_readings WHERE ts < ?",
                    ((now - timedelta(hours=PLUG_RAW_HOURS)).isoformat(timespec="seconds"),)).rowcount
    con.execute("DELETE FROM plug_energy WHERE unit = 'hour' AND ts < ?",
                ((now - timedelta(days=PLUG_HOUR_DAYS)).strftime("%Y-%m-%dT%H"),))
    return n


def upsert_plug_energy(con: sqlite3.Connection, name: str, host: str, unit: str, rows: dict) -> None:
    con.executemany("INSERT OR REPLACE INTO plug_energy (name, unit, ts, host, wh) VALUES (?,?,?,?,?)",
                    [(name, unit, ts, host, wh) for ts, wh in rows.items()])


def insert_plug(con: sqlite3.Connection, r: dict) -> None:
    con.execute(
        "INSERT OR REPLACE INTO plug_readings (name, ts, is_on, power_w, voltage_v, current_a, today_kwh, month_kwh, host)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (r["name"], r["ts"], 1 if r["is_on"] else 0, r["power_w"], r["voltage_v"],
         r["current_a"], r["today_kwh"], r["month_kwh"], r.get("host")),
    )
