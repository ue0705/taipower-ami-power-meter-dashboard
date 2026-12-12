"""
往回灌歷史資料, 直到台電連續 N 天 / 月 / 年沒資料為止。
已完整入庫的日子 (96 筆) 會跳過不重抓, 所以可以隨時中斷再跑。

執行:
    python3 backfill.py                # 15 分鐘 + 月 + 年
    python3 backfill.py --only-15min
    python3 backfill.py --refetch      # 連已入庫的日子也重抓
    python3 backfill.py --gaps         # 只補中間整天缺漏的日子
"""
from __future__ import annotations

import argparse
import sys
import time
from datetime import date, timedelta

import fetch_ami
import storage

MAX_YEARS_BACK = 10
MAX_ERRORS = 5          # 連續這麼多次網路/伺服器錯誤就中止 (錯誤不算「沒資料」)


class TooManyErrors(RuntimeError):
    pass


def _fetch(sess, path, params, referer, errors: list[int]) -> dict:
    body = fetch_ami.get_json(sess, path, params, referer)
    if body is None:
        errors[0] += 1
        if errors[0] >= MAX_ERRORS:
            raise TooManyErrors(f"連續 {MAX_ERRORS} 次請求失敗 ({path})")
        return {}
    errors[0] = 0
    return body


def cust_no_of(sess, token: str, referer: str) -> str | None:
    """從年資料取得這個 token 對應的電號。"""
    yyy = str(date.today().year - 1911)
    body = fetch_ami.get_json(sess, "/ebpps2/amichart/api/yearlist",
                              {"enkey": token, "year": yyy}, referer) or {}
    rows = body.get("listAMIBase4PeriodData") or []
    return body.get("custNo") or next((r.get("custNo") for r in rows if r.get("custNo")), None)


def backfill_15min(sess, con, token, referer, label, cust, start: date,
                   stop_after_empty: int, sleep: float, refetch: bool) -> None:
    done = set()
    if cust and not refetch:
        done = {r["date"] for r in con.execute(
            "SELECT date FROM readings_15min WHERE cust_no=? GROUP BY date HAVING COUNT(*)>=96",
            (cust,))}
    errors = [0]
    empty = 0
    total = 0
    skipped = 0
    d = start
    floor = start - timedelta(days=366 * MAX_YEARS_BACK)
    while empty < stop_after_empty and d > floor:
        iso = d.isoformat()
        if iso in done:
            skipped += 1
            empty = 0
            d -= timedelta(days=1)
            continue
        body = _fetch(sess, "/ebpps2/amichart/api/fifteenlist",
                      {"enkey": token, "day": iso}, referer, errors)
        if errors[0]:
            time.sleep(2)       # 同一天重試
            continue
        if body.get("listAMIBase15MinData"):
            n = storage.ingest_fifteen(con, iso, body)
            con.commit()
            total += n
            empty = 0
            print(f"   [{label} 15min] {iso}: {n} 筆 (累計 {total})", flush=True)
        else:
            empty += 1
            print(f"   [{label} 15min] {iso}: 無資料 ({empty}/{stop_after_empty})", flush=True)
        d -= timedelta(days=1)
        time.sleep(sleep)
    print(f"   [{label} 15min] 完成: 新增 {total} 筆, 跳過已入庫 {skipped} 天")


def fill_gaps(sess, con, token, referer, label, cust, sleep: float, tries: int = 3) -> None:
    """只重抓「最早~最晚日期之間完全沒有資料」的日子, 每天最多試 tries 次。"""
    have = {r["date"] for r in con.execute(
        "SELECT DISTINCT date FROM readings_15min WHERE cust_no=?", (cust,))}
    if not have:
        print(f"   [{label} gaps] 沒有任何資料, 先跑一般 backfill")
        return
    d, last = date.fromisoformat(min(have)), date.fromisoformat(max(have))
    gaps = []
    while d <= last:
        if d.isoformat() not in have:
            gaps.append(d)
        d += timedelta(days=1)
    print(f"   [{label} gaps] 缺 {len(gaps)} 天")
    got, still = 0, []
    errors = [0]
    for d in gaps:
        iso = d.isoformat()
        ok = False
        for k in range(tries):
            body = _fetch(sess, "/ebpps2/amichart/api/fifteenlist",
                          {"enkey": token, "day": iso}, referer, errors)
            if body.get("listAMIBase15MinData"):
                n = storage.ingest_fifteen(con, iso, body)
                con.commit()
                print(f"   [{label} gaps] {iso}: 補到 {n} 筆", flush=True)
                got += 1
                ok = True
                break
            time.sleep(1 + k)
        if not ok:
            still.append(iso)
            print(f"   [{label} gaps] {iso}: 試 {tries} 次仍無資料", flush=True)
        time.sleep(sleep)
    print(f"   [{label} gaps] 完成: 補到 {got} 天, 仍缺 {len(still)} 天"
          + (f" ({', '.join(still)})" if still else ""))


def backfill_month(sess, con, token, referer, label, stop_after_empty, sleep) -> None:
    today = date.today()
    y, m = today.year - 1911, today.month
    floor = y - MAX_YEARS_BACK
    errors = [0]
    empty = 0
    while empty < stop_after_empty and y > floor:
        yyymm = f"{y}-{m:02d}"
        body = _fetch(sess, "/ebpps2/amichart/api/monthlist",
                      {"enkey": token, "yyymm": yyymm}, referer, errors)
        if errors[0]:
            time.sleep(2)
            continue
        if body.get("listAMIBase4PeriodData"):
            n = storage.ingest_month(con, yyymm, body)
            con.commit()
            empty = 0
            print(f"   [{label} month] {yyymm}: {n} 筆", flush=True)
        else:
            empty += 1
            print(f"   [{label} month] {yyymm}: 無資料 ({empty}/{stop_after_empty})", flush=True)
        m -= 1
        if m == 0:
            y, m = y - 1, 12
        time.sleep(sleep)


def backfill_year(sess, con, token, referer, label, stop_after_empty, sleep) -> None:
    y = date.today().year - 1911
    floor = y - MAX_YEARS_BACK
    errors = [0]
    empty = 0
    while empty < stop_after_empty and y > floor:
        body = _fetch(sess, "/ebpps2/amichart/api/yearlist",
                      {"enkey": token, "year": str(y)}, referer, errors)
        if errors[0]:
            time.sleep(2)
            continue
        if body.get("listAMIBase4PeriodData"):
            n = storage.ingest_year(con, str(y), body)
            con.commit()
            empty = 0
            print(f"   [{label} year ] {y}: {n} 筆", flush=True)
        else:
            empty += 1
            print(f"   [{label} year ] {y}: 無資料 ({empty}/{stop_after_empty})", flush=True)
        y -= 1
        time.sleep(sleep)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--stop-after-empty", type=int, default=10)
    ap.add_argument("--sleep", type=float, default=0.3)
    ap.add_argument("--only-15min", action="store_true")
    ap.add_argument("--refetch", action="store_true")
    ap.add_argument("--start", type=str, default=None, help="15 分鐘起算日 YYYY-MM-DD, 預設昨天")
    ap.add_argument("--meter", type=str, default=None, help="只抓這個電號 (電號或名稱, 例: 陽明山)")
    ap.add_argument("--gaps", action="store_true", help="只補最早~最晚之間整天缺漏的日子")
    args = ap.parse_args()

    start =date.fromisoformat(args.start) if args.start else date.today() - timedelta(days=1)
    con = storage.connect()
    try:
        sess, from_state = fetch_ami.mk_session_auto()
        tokens = fetch_ami.discover_tokens(sess)
        for idx, token in enumerate(tokens, 1):
            referer = f"{fetch_ami.BASE}/ebpps2/amichart/amidashball/{token}"
            cust = cust_no_of(sess, token, referer)
            label = storage.METERS.get(cust, f"m{idx}")
            if args.meter and args.meter not in (cust, label):
                continue
            print(f"\n=== {label} ({cust}) ===")
            if args.gaps:
                fill_gaps(sess, con, token, referer, label, cust, args.sleep)
                continue
            if not args.only_15min:
                backfill_year(sess, con, token, referer, label, args.stop_after_empty, args.sleep)
                backfill_month(sess, con, token, referer, label, args.stop_after_empty, args.sleep)
            backfill_15min(sess, con, token, referer, label, cust, start,
                           args.stop_after_empty, args.sleep, args.refetch)
        if from_state:
            fetch_ami.save_state_session(sess)
    except fetch_ami.AuthError as e:
        con.commit()
        sys.exit(f"\n✗ 中止 (不是沒資料): {e}")
    except TooManyErrors as e:
        con.commit()
        sys.exit(f"\n✗ 中止 (不是沒資料): {e}")
    finally:
        con.commit()
        con.close()
    print("\n✓ backfill 完成")


if __name__ == "__main__":
    main()
