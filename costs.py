"""用 AMI 資料 + tariff.py 算每日電費、本期估算、帳單核對。給 app.py 用。"""
from __future__ import annotations

import calendar
from datetime import date, timedelta

import storage
import tariff
from tariff import OFF, PEAK


def _add_months(d: date, n: int) -> date:
    m = d.month - 1 + n
    y = d.year + m // 12
    m = m % 12 + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def _ensure_bills_table(con) -> None:
    import bills  # noqa: WPS433
    bills.ensure_schema(con)


def cycles(con, cust: str, upto: date) -> list[tuple[date, date, str | None]]:
    """計費週期 (start, end, 帳單期別或 None)。有帳單用帳單; 之後/之前依抄表週期外推。"""
    _ensure_bills_table(con)
    months = tariff.BILL_MONTHS[tariff.METER_TARIFF[cust]]
    rows = con.execute("SELECT start, end, period FROM bills WHERE cust_no=? ORDER BY start",
                       (cust,)).fetchall()
    out = [(date.fromisoformat(r[0]), date.fromisoformat(r[1]), r[2]) for r in rows]
    if not out:
        s = date(upto.year, upto.month, 1)
        out = [(s, _add_months(s, months) - timedelta(days=1), None)]
    # 本期: 帳單上有「下次抄表日」就用它 (計費到抄表日前一天)
    nr = con.execute("SELECT next_read FROM bills WHERE cust_no=? ORDER BY start DESC LIMIT 1", (cust,)).fetchone()
    if rows and nr and nr[0]:
        s = out[-1][1] + timedelta(days=1)
        out.append((s, date.fromisoformat(nr[0]) - timedelta(days=1), None))
    # 往後外推到 upto
    while out[-1][1] < upto:
        s = out[-1][1] + timedelta(days=1)
        out.append((s, _add_months(s, months) - timedelta(days=1), None))
    # 往前外推 5 年
    first = out[0][0]
    head = []
    s = first
    for _ in range(60 // months):
        ps = _add_months(s, -months)
        head.append((ps, s - timedelta(days=1), None))
        s = ps
    return list(reversed(head)) + out


def _cycle_of(cyc, d: date):
    for c in cyc:
        if c[0] <= d <= c[1]:
            return c
    return None


def _tiered_fee_cum(kwh: float, d: date, months: int) -> float:
    """單一季節/費率下, 整期累計 kwh 度的流動電費。"""
    rate = tariff._pick(tariff.TIERED_RATES, d)
    summer = tariff.is_summer(d)
    left, prev, fee = kwh, 0, 0.0
    for cap, s, w in rate.tiers:
        width = (cap * months - prev) if cap else left
        use = min(left, width)
        fee += use * (s if summer else w)
        left -= use
        if cap:
            prev = cap * months
        if left <= 0:
            break
    return fee


def daily(con, cust: str, since: date, until: date) -> list[dict]:
    kind = tariff.METER_TARIFF[cust]
    cyc = cycles(con, cust, until)
    start = since
    if kind == "tiered":                       # 累進要從週期起點累計
        c = _cycle_of(cyc, since)
        if c:
            start = c[0]
    rows = con.execute(
        "SELECT date, SUM(power), "
        " SUM(CASE WHEN line_color=? THEN power ELSE 0 END),"
        " SUM(CASE WHEN line_color=? THEN power ELSE 0 END), SUM(is_missing), COUNT(*)"
        " FROM readings_15min WHERE cust_no=? AND date BETWEEN ? AND ?"
        " GROUP BY date ORDER BY date",
        (PEAK, OFF, cust, start.isoformat(), until.isoformat())).fetchall()
    out = []
    cum, cur_cycle = 0.0, None
    for ds, kwh, pk, off, miss, n in rows:
        d = date.fromisoformat(ds)
        kwh, pk, off = kwh or 0.0, pk or 0.0, off or 0.0
        holiday = d in tariff.holidays(d.year)
        if kind == "tou2":
            if holiday:                         # 帳單: 國定假日整天離峰
                off, pk = off + pk, 0.0
            cost = pk * tariff.tou_rate(d, PEAK) + off * tariff.tou_rate(d, OFF)
        else:
            c = _cycle_of(cyc, d)
            if c != cur_cycle:
                cur_cycle, cum = c, 0.0
            months = tariff.BILL_MONTHS[kind]
            cost = _tiered_fee_cum(cum + kwh, d, months) - _tiered_fee_cum(cum, d, months)
            cum += kwh
            pk = off = None
        if d >= since:
            out.append({"date": ds, "kwh": kwh, "kwh_peak": pk, "kwh_off": off,
                        "cost": round(cost, 2), "holiday": holiday,
                        "missing": miss, "n": n})
    return out


def _period_ami(con, cust: str, s: date, e: date) -> dict:
    kind = tariff.METER_TARIFF[cust]
    if kind == "tou2":
        rows = con.execute(
            "SELECT date, time, power, line_color FROM readings_15min"
            " WHERE cust_no=? AND date BETWEEN ? AND ? ORDER BY date, time",
            (cust, s.isoformat(), (e + timedelta(days=1)).isoformat())).fetchall()
        r = tariff.tou_period(rows, s, e) if rows else None
    else:
        k = con.execute("SELECT SUM(power) FROM readings_15min WHERE cust_no=? AND date BETWEEN ? AND ?",
                        (cust, s.isoformat(), e.isoformat())).fetchone()[0]
        r = None if k is None else {"kwh_total": k, "kwh_peak": None, "kwh_off": None,
                                    "energy_fee": tariff.tiered_energy_fee(k, s, e)}
    got = con.execute("SELECT COUNT(*) - COALESCE(SUM(is_missing),0) FROM readings_15min"
                      " WHERE cust_no=? AND date BETWEEN ? AND ?",
                      (cust, s.isoformat(), e.isoformat())).fetchone()[0]
    expect = ((e - s).days + 1) * 96
    if r is not None:
        r["coverage"] = round(got / expect, 3)
    return r


def bill_check(con, cust: str) -> list[dict]:
    _ensure_bills_table(con)
    rows = con.execute("SELECT * FROM bills WHERE cust_no=? ORDER BY period DESC", (cust,)).fetchall()
    out = []
    for b in rows:
        b = dict(b)
        s, e = date.fromisoformat(b["start"]), date.fromisoformat(b["end"])
        if b["tariff"] == "tou2":
            b["rate_fee"] = round(tariff.tou_fee_from_bill_kwh(b["kwh_peak"], b["kwh_off"], s, e), 1)
        else:
            b["rate_fee"] = round(tariff.tiered_energy_fee(b["kwh_total"], s, e), 1)
        ami = _period_ami(con, cust, s, e)
        b["ami"] = None if ami is None else {k: (round(v, 1) if isinstance(v, float) and k != "coverage" else v)
                                            for k, v in ami.items()}
        out.append(b)
    return out


def current_cycle(con, cust: str, today: date) -> dict:
    kind = tariff.METER_TARIFF[cust]
    cyc = cycles(con, cust, today)
    s, e, _ = _cycle_of(cyc, today)
    days = daily(con, cust, s, today)
    kwh = sum(r["kwh"] for r in days)
    fee = sum(r["cost"] for r in days)
    full = [r for r in days if r["n"] - r["missing"] >= 92]       # 今天的資料通常不完整
    days = [r for r in days if date.fromisoformat(r["date"]) <= date.fromisoformat(full[-1]["date"])] if full else []
    last_day = date.fromisoformat(days[-1]["date"]) if days else s - timedelta(days=1)
    elapsed = (last_day - s).days + 1
    total_days = (e - s).days + 1
    months = tariff.BILL_MONTHS[kind]
    recent = con.execute("SELECT public_fee, ebill_disc FROM bills WHERE cust_no=? ORDER BY period DESC LIMIT 2",
                         (cust,)).fetchall()
    # 林口的公設分攤隔月 (雙數月帳單) 才收: 下一期與「上上期」同一節奏
    ref = recent[1] if (months == 1 and len(recent) == 2) else (recent[0] if recent else None)
    public = (ref["public_fee"] or 0.0) if ref else 0.0
    disc = (recent[0]["ebill_disc"] or 0.0) if recent else 0.0
    basic = tariff._pick(tariff.TOU_RATES, s).basic_per_month * months if kind == "tou2" else 0.0
    if elapsed > 0:
        proj_kwh = kwh / elapsed * total_days
        if kind == "tou2":
            proj_fee = fee / elapsed * total_days
            r = tariff._pick(tariff.TOU_RATES, e)
            proj_fee += max(0.0, proj_kwh - 2000 * months) * r.over2000
        else:
            proj_fee = tariff.tiered_energy_fee(proj_kwh, s, e)
    else:
        proj_kwh = proj_fee = 0.0
    return {
        "cust_no": cust, "name": storage.METERS.get(cust), "tariff": kind,
        "start": s.isoformat(), "end": e.isoformat(), "data_until": last_day.isoformat(),
        "elapsed_days": elapsed, "total_days": total_days,
        "kwh": round(kwh, 1), "kwh_peak": round(sum(r["kwh_peak"] or 0 for r in days), 1) if kind == "tou2" else None,
        "kwh_off": round(sum(r["kwh_off"] or 0 for r in days), 1) if kind == "tou2" else None,
        "energy_fee": round(fee, 1),
        "proj_kwh": round(proj_kwh, 1), "proj_energy_fee": round(proj_fee, 1),
        "basic_fee": basic, "public_fee_est": public, "ebill_disc": disc,
        "proj_total": round(proj_fee + basic + public + disc),
    }
