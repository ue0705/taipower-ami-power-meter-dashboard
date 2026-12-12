"""逐期比對: 帳單 vs (1) 用帳單度數套反推費率 (2) 用 AMI 15 分鐘資料算度數與流動電費。"""
from __future__ import annotations

import sys
from datetime import date

import storage
import tariff


def main(read_hour: int = 8) -> None:
    con = storage.connect()
    bills = con.execute("select cust_no, period, start, end, tariff, kwh_peak, kwh_off, kwh_total, "
                        "energy_fee, total from bills order by cust_no, period").fetchall()
    print(f"抄表時刻假設 {read_hour:02d}:00\n")
    for cust, period, s, e, kind, bpk, boff, btot, bfee, total in bills:
        sd, ed = date.fromisoformat(s), date.fromisoformat(e)
        name = storage.METERS.get(cust, cust)
        if kind == "tou2":
            rate_fee = tariff.tou_fee_from_bill_kwh(bpk, boff, sd, ed)
            rows = con.execute("select date,time,power,line_color from readings_15min "
                               "where cust_no=? and date between ? and date(?, '+1 day') order by date,time",
                               (cust, s, e)).fetchall()
            n_days = len({r[0] for r in rows})
            ami = tariff.tou_period(rows, sd, ed, read_hour) if rows else None
            line = (f"{name} {period} {s}~{e} 帳單 峰{bpk:.0f}/離{boff:.0f} 流動{bfee:8.1f} | "
                    f"費率×帳單度數 {rate_fee:8.1f} ({rate_fee - bfee:+.1f})")
            if ami and n_days >= (ed - sd).days + 2:
                line += (f" | AMI 峰{ami['kwh_peak']:.1f}/離{ami['kwh_off']:.1f} "
                         f"流動{ami['energy_fee']:8.1f} ({ami['energy_fee'] - bfee:+.1f})")
            else:
                line += " | AMI 資料不足"
        else:
            rate_fee = tariff.tiered_energy_fee(btot, sd, ed)
            amik = con.execute("select sum(power), count(distinct date) from readings_15min "
                               "where cust_no=? and date between ? and ?", (cust, s, e)).fetchone()
            line = (f"{name} {period} {s}~{e} 帳單 {btot:.0f}度 流動{bfee:7.1f} | "
                    f"費率×帳單度數 {rate_fee:7.1f} ({rate_fee - bfee:+.1f})")
            if amik[0] and amik[1] >= (ed - sd).days + 1:
                line += f" | AMI {amik[0]:.1f}度"
            else:
                line += " | AMI 資料不足"
        print(line)


if __name__ == "__main__":
    main(int(sys.argv[1]) if len(sys.argv) > 1 else 8)
