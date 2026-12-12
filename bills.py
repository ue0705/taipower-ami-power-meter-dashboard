"""解析台電電子帳單 PDF -> SQLite bills 表。

PDF 放在 bills/ (從 Gmail 下載; 檔名 = 電號 + 民國年月 + 日 + C/P .pdf)。
密碼 = 會員帳號, 讀自 .env 的 TAIPOWER_ID。

用法:
  python3 bills.py            # 解析 bills/*.pdf 存進資料庫, 印出摘要
"""
from __future__ import annotations

import os
import re
import sys
from datetime import date
from pathlib import Path

import storage

ROOT = Path(__file__).resolve().parent
BILL_DIR = Path(os.getenv("AMI_DATA_DIR") or ROOT) / "bills"

SCHEMA = """
CREATE TABLE IF NOT EXISTS bills (
    cust_no     TEXT NOT NULL,
    period      TEXT NOT NULL,      -- 帳單月份 民國 yyymm, 例 11512
    start       TEXT NOT NULL,      -- 計費期間起 YYYY-MM-DD
    end         TEXT NOT NULL,      -- 計費期間迄 (含)
    read_date   TEXT,               -- 本次抄表日
    next_read   TEXT,               -- 下次抄表日 (排程抓下一期帳單用)
    tariff      TEXT,               -- tou2 / tiered
    kwh_peak    REAL,
    kwh_off     REAL,
    kwh_total   REAL,
    basic_fee   REAL,
    energy_fee  REAL,               -- 流動電費
    public_fee  REAL,               -- 公共設施電費
    reward      REAL,               -- 節電獎勵 (負數)
    ebill_disc  REAL,               -- 電子帳單優惠 (負數)
    tax         REAL,               -- 營業稅 (只有開統編發票的帳單才分列)
    total       REAL,               -- 應繳總金額
    formula     TEXT,               -- 帳單上的流動電費計算式 (累進電價才有)
    file        TEXT,
    PRIMARY KEY (cust_no, period)
);
"""

MONEY = r"(-?[\d,]+(?:\.\d+)?)\s*元"


def roc_to_iso(s: str) -> str:
    y, m, d = s.split("/")
    return date(int(y) + 1911, int(m), int(d)).isoformat()


def _amount(label: str, labels: list[str], values: list[str]) -> float | None:
    if label not in labels:
        return None
    return float(values[labels.index(label)].replace(",", ""))


def parse(text: str, filename: str) -> dict:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    m = re.search(r"電號：(\d{11})\s+期別：(\d{5})", text)
    if not m:
        raise ValueError("找不到電號/期別")
    cust, period = m.group(1), m.group(2)

    m = re.search(r"(\d{3}/\d{2}/\d{2})至(\d{3}/\d{2}/\d{2})", text)
    start, end = roc_to_iso(m.group(1)), roc_to_iso(m.group(2))
    # 計費期間下一個日期是 本次抄表日 (TOU 帳單是扣款日在前, 抄表日在 「；」那行)
    m = re.search(r"\d{3}/\d{2}/\d{2}至\d{3}/\d{2}/\d{2}\s+(?:\d{3}/\d{2}/\d{2}\s+){1,2}(\d{3}/\d{2}/\d{2})；", text)
    read_date = roc_to_iso(m.group(1)) if m else None

    # 金額區塊: 一串 label 之後接同樣數量的 "xxx 元"
    amount_labels = ["基本電費(約定)", "流動電費", "公共設施電費", "節電獎勵",
                     "電子帳單優惠減收金額", "稅前應繳總金額", "營業稅", "應繳總金額"]
    i = next(k for k, ln in enumerate(lines) if ln in amount_labels)
    labels = []
    while lines[i] in amount_labels:
        labels.append(lines[i]); i += 1
    values = []
    while len(values) < len(labels):
        mm = re.fullmatch(MONEY, lines[i])
        if mm:
            values.append(mm.group(1))
        i += 1

    tou = "時間電價" in text and "二段式" in text
    if tou:
        k = lines.index("　尖峰度數".strip()) if "尖峰度數" in lines else None
        # 數值在 "二段式時間電價" 與代繳帳號之後: 尖峰, 離峰, 分攤戶數
        nums = []
        j = next(k for k, ln in enumerate(lines) if ln.startswith("二段式時間電價"))
        for ln in lines[j + 1:]:
            if re.fullmatch(r"\d+", ln):
                nums.append(float(ln))
                if len(nums) == 2:
                    break
        kwh_peak, kwh_off = nums
        kwh_total = kwh_peak + kwh_off
    else:
        # 「比較項目」表: 本期 用電日數 度數 日平均度數
        mm = re.search(r"本期\s+(\d+)\s+(\d+)\s+[\d.]+", text)
        kwh_total = float(mm.group(2))
        kwh_peak = kwh_off = None

    fm = re.search(r"流動電費計算式：\s*(.+?)(?:本公司|註：)", text, re.S)
    formula = re.sub(r"\s+", "", fm.group(1)) if fm else None

    return dict(
        cust_no=cust, period=period, start=start, end=end, read_date=read_date,
        tariff="tou2" if tou else "tiered",
        kwh_peak=kwh_peak, kwh_off=kwh_off, kwh_total=kwh_total,
        basic_fee=_amount("基本電費(約定)", labels, values),
        energy_fee=_amount("流動電費", labels, values),
        public_fee=_amount("公共設施電費", labels, values),
        reward=_amount("節電獎勵", labels, values),
        ebill_disc=_amount("電子帳單優惠減收金額", labels, values),
        tax=_amount("營業稅", labels, values),
        total=_amount("應繳總金額", labels, values),
        formula=formula, file=filename,
    )


def ensure_schema(con) -> None:
    con.executescript(SCHEMA)
    cols = {r[1] for r in con.execute("PRAGMA table_info(bills)")}
    if "next_read" not in cols:
        con.execute("ALTER TABLE bills ADD COLUMN next_read TEXT")


def upsert(con, b: dict) -> None:
    cols = ",".join(b)
    con.execute(f"INSERT OR REPLACE INTO bills ({cols}) VALUES ({','.join('?' * len(b))})", list(b.values()))


def ingest_all() -> list[dict]:
    from bill_text import _password, pdf_text   # 只有解析 PDF 時才需要 pypdf (容器裡不裝)
    pw = _password()
    con = storage.connect()
    ensure_schema(con)
    out = []
    for f in sorted(BILL_DIR.glob("*.pdf")):
        try:
            b = parse(pdf_text(f, pw), f.name)
        except Exception as e:  # noqa: BLE001
            print(f"✗ {f.name}: {e}", file=sys.stderr)
            continue
        # 網站明細已匯入的期別以網站為準 (多了 next_read), PDF 只補缺的
        if con.execute("SELECT 1 FROM bills WHERE cust_no=? AND period=? AND next_read IS NOT NULL",
                       (b["cust_no"], b["period"])).fetchone():
            continue
        upsert(con, b)
        out.append(b)
    con.commit()
    con.close()
    return out


if __name__ == "__main__":
    for b in ingest_all():
        print(f"{b['cust_no']} {b['period']} {b['start']}~{b['end']} 抄表 {b['read_date']} "
              f"峰 {b['kwh_peak']} 離 {b['kwh_off']} 計 {b['kwh_total']} "
              f"流動 {b['energy_fee']} 總 {b['total']}  {b['formula'] or ''}")
