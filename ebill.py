"""從台電 ebpps2「歷史帳單 → 明細」頁抓帳單資料 (度數/金額/公設分攤/抄表日), 存進 bills 表。

用 login.py 存下的 session (state.json), 跟 keeper 同一套; 不需要 Gmail、不需要 PDF。
網站保留約 2 年 (林口 25 期、陽明山 12 期)。

排程: 帳單在「下次抄表日」後幾天才出來, 所以 keeper 只在
      今天 >= 最新帳單的 next_read + BILL_LAG_DAYS 時才來抓 (之後每 12 小時一次直到抓到)。

用法:
  python3 ebill.py          # 抓資料庫裡還沒有的期別
  python3 ebill.py --all    # 每一期都重抓
"""
from __future__ import annotations

import argparse
import html as H
import re
import sys
from datetime import date, timedelta

import bills as bills_mod
import fetch_ami
import storage
import tariff

BILL_LAG_DAYS = 3        # 抄表後約 5~6 天出帳; 提早 3 天開始找

# 歷史帳單頁標題: 「電號 - 歷史帳單」, 有戶名的電號是「電號 (戶名) - 歷史帳單」
CUST_RE = re.compile(r"(\d{11})(?:\s*[（(][^<>]{0,60}?[）)])?\s*-\s*歷史帳單")

ROW_RE = re.compile(r'data-title="帳單月份"[^>]*>\s*(\d{3})年(\d{2})月.*?myebill-detail/([^\']+)\'', re.S)


def history_urls(overview_html: str) -> list[str]:
    return sorted({H.unescape(u) for u in re.findall(r"(/ebpps2/bill/myebill-history/[^\"']+)", overview_html)})


def _get(sess, path: str, referer: str) -> str:
    r = sess.get(fetch_ami.BASE + path, timeout=30, headers={"Referer": referer})
    if r.status_code in (401, 403) or "/ebpps2/login" in r.url:
        raise fetch_ami.AuthError(f"{path[:40]} {r.status_code}")
    r.raise_for_status()
    return r.text


def list_bills(sess, overview_html: str) -> list[tuple[str, str, str]]:
    """[(電號?, 期別 yyymm, 明細 path)]; 電號由明細頁確認。"""
    out = {}
    for path in history_urls(overview_html):
        page = _get(sess, path, fetch_ami.BASE + fetch_ami.OVERVIEW_PATH)
        cust = CUST_RE.search(" ".join(_text(page)))   # 去掉標籤再比對
        for y, m, detail in ROW_RE.findall(page):
            key = (cust.group(1) if cust else path, y + m)
            out[key] = ("/ebpps2/bill/myebill-detail/" + H.unescape(detail), fetch_ami.BASE + path)
    return [(k[0], k[1], v[0], v[1]) for k, v in sorted(out.items())]


def _text(page: str) -> list[str]:
    t = re.sub(r"<script.*?</script>|<style.*?</style>", "", page, flags=re.S)
    t = H.unescape(re.sub(r"<[^>]+>", "\n", t))
    return [ln.strip() for ln in t.splitlines() if ln.strip()]


def _after(lines: list[str], label: str, n: int = 1) -> str | None:
    for i, ln in enumerate(lines):
        if ln.rstrip("：:") == label.rstrip("：:") or ln == label:
            return lines[i + n] if i + n < len(lines) else None
    return None


def _num(s: str | None) -> float | None:
    if s is None:
        return None
    m = re.search(r"-?[\d,]+(?:\.\d+)?", s)
    return float(m.group(0).replace(",", "")) if m else None


def _roc(s: str) -> str:
    y, m, d = re.findall(r"\d+", s)[:3]
    return date(int(y) + 1911, int(m), int(d)).isoformat()


def parse_detail(page: str) -> dict:
    L = _text(page)
    cust = _after(L, "電號：")
    ym = re.findall(r"\d+", _after(L, "帳單月份") or "")
    period = f"{int(ym[0]):03d}{int(ym[1]):02d}"
    span = _after(L, "計費期間：")
    a, b = span.split("至")
    tou = "時間電價" in (_after(L, "時間種類:") or "") and "非" not in (_after(L, "時間種類:") or "")
    if tou:
        kwh_peak = _num(_after(L, "經常(尖峰)度數:"))
        kwh_off = _num(_after(L, "離峰度數:"))
        kwh_total = (kwh_peak or 0) + (kwh_off or 0)
    else:
        kwh_peak = kwh_off = None
        # 節電資訊「本期 天數 度數 日平均」
        i = L.index("本期")
        kwh_total = _num(L[i + 2])
    formula = _after(L, "流動電費：") if "流動電費計算式" in L else None
    return dict(
        cust_no=cust, period=period, start=_roc(a), end=_roc(b),
        read_date=_roc(_after(L, "本次抄表日：")), next_read=_roc(_after(L, "下次抄表日：")),
        tariff="tou2" if tou else "tiered",
        kwh_peak=kwh_peak, kwh_off=kwh_off, kwh_total=kwh_total,
        basic_fee=_num(_after(L, "基本電費(約定):")),
        energy_fee=_num(_after(L, "流動電費:")),
        public_fee=_num(_after(L, "公共設施電費:")),
        reward=_num(_after(L, "節電獎勵:")),
        ebill_disc=_num(_after(L, "電子帳單優惠減收金額:")),
        tax=_num(_after(L, "營業稅:")),
        total=_num(_after(L, "應繳總金額:")),
        formula=formula.replace(" ", "") if formula else None,
        file="web",
    )


def fetch_new(sess=None, refetch_all: bool = False) -> list[str]:
    """抓資料庫還沒有 (或沒有 next_read) 的期別, 回傳新匯入的 '電號 期別'。"""
    own = sess is None
    if own:
        sess = fetch_ami.load_state_session()
        if sess is None:
            raise fetch_ami.AuthError("沒有 state.json, 先執行 login.py")
    ov = fetch_ami.check_login(sess)
    con = storage.connect()
    bills_mod.ensure_schema(con)
    have = {(r[0], r[1]) for r in con.execute("SELECT cust_no, period FROM bills WHERE next_read IS NOT NULL")}
    new = []
    try:
        for cust, period, detail, referer in list_bills(sess, ov):
            if not refetch_all and (cust, period) in have:
                continue
            b = parse_detail(_get(sess, detail, referer))
            bills_mod.upsert(con, b)
            # 以明細頁的電號/期別為準: 資料庫已有的期別不算新帳單 (不重複通知)
            if (b["cust_no"], b["period"]) not in have:
                new.append(f"{b['cust_no']} {b['period']}")
        con.commit()
    finally:
        con.close()
    if own:
        fetch_ami.save_state_session(sess)
    return new


def due(today: date | None = None) -> tuple[bool, str]:
    """現在該不該去找新帳單: 任一電號 今天 >= 最新帳單 next_read + BILL_LAG_DAYS。"""
    today = today or date.today()
    con = storage.connect()
    bills_mod.ensure_schema(con)
    reasons, is_due = [], False
    for cust, name in storage.METERS.items():
        r = con.execute("SELECT period, next_read FROM bills WHERE cust_no=? ORDER BY period DESC LIMIT 1",
                        (cust,)).fetchone()
        if not r or not r["next_read"]:
            is_due = True
            reasons.append(f"{name} 無帳單")
            continue
        when = date.fromisoformat(r["next_read"]) + timedelta(days=BILL_LAG_DAYS)
        if today >= when:
            is_due = True
            reasons.append(f"{name} 等 {r['period']} 之後的新帳單 (抄表 {r['next_read']})")
        else:
            reasons.append(f"{name} 下次 {when}")
    con.close()
    return is_due, "; ".join(reasons)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--all", action="store_true", help="每一期都重抓")
    args = ap.parse_args()
    try:
        new = fetch_new(refetch_all=args.all)
    except fetch_ami.AuthError as e:
        sys.exit(f"✗ session 失效, 請執行 login.py ({e})")
    print(f"✓ 匯入 {len(new)} 期" + (f": {', '.join(new)}" if new else " (沒有新帳單)"))
    con = storage.connect()
    for cust, name in storage.METERS.items():
        r = con.execute("SELECT COUNT(*) n, MIN(period) a, MAX(period) b FROM bills WHERE cust_no=?",
                        (cust,)).fetchone()
        last = con.execute("SELECT period, total, next_read FROM bills WHERE cust_no=? ORDER BY period DESC LIMIT 1",
                           (cust,)).fetchone()
        print(f"  {name}: {r['n']} 期 ({r['a']} ~ {r['b']}), 最新 {last['period']} 應繳 {last['total']:.0f}, "
              f"下次抄表 {last['next_read']}")
    con.close()
    print("排程:", due()[1])


if __name__ == "__main__":
    main()
