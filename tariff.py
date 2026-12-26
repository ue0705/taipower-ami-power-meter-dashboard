"""台電住宅電價 (含稅) 與用 AMI 15 分鐘資料估算電費。

費率來源: 從使用者自己的電子帳單反推/核對 (見 bills.py), 2025-10-01 有調價。
  * 陽明山帳單印有「流動電費計算式」, 直接給出累進費率與夏月/非夏月天數分攤。
  * 林口(簡易型二段式)由多期帳單的尖/離峰度數與流動電費解出費率。
未經帳單驗證的數字標 # unverified。

尖/離峰判定直接用台電 AMI 給的 line_color, 不自己套時段規則。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta

import meters

PEAK = "#FF3333"
OFF = "#63D5B2"
MISSING = "#ffffff"


def is_summer(d: date) -> bool:
    return 6 <= d.month <= 9          # 住宅夏月 6/1 ~ 9/30


# ---- 離峰日 (國定假日) ----
# AMI 網站的 line_color 只依星期幾著色, 國定假日仍標尖峰; 但帳單把這些日子整天算離峰。
# 由帳單驗證過: 2025 清明/兒童節(4/4), 2025 中秋 10/6 + 國慶 10/10, 2025 行憲 12/25 +
# 2026 元旦, 2026 春節 2/16~2/20, 2026 中秋 9/25 + 教師節 9/28。
# 補假日 (例 2025/4/3、2026/10/9、2026/10/26) 帳單仍算尖峰, 所以只列「當天」。
_LUNAR = {  # 除夕, 端午, 中秋, 清明
    2021: (date(2021, 2, 11), date(2021, 6, 14), date(2021, 9, 21), date(2021, 4, 4)),
    2022: (date(2022, 1, 31), date(2022, 6, 3), date(2022, 9, 10), date(2022, 4, 5)),
    2023: (date(2023, 1, 21), date(2023, 6, 22), date(2023, 9, 29), date(2023, 4, 5)),
    2024: (date(2024, 2, 9), date(2024, 6, 10), date(2024, 9, 17), date(2024, 4, 4)),
    2025: (date(2025, 1, 28), date(2025, 5, 31), date(2025, 10, 6), date(2025, 4, 4)),
    2026: (date(2026, 2, 16), date(2026, 6, 19), date(2026, 9, 25), date(2026, 4, 5)),
    2027: (date(2027, 2, 5), date(2027, 6, 9), date(2027, 9, 15), date(2027, 4, 5)),
    2028: (date(2028, 1, 25), date(2028, 5, 28), date(2028, 10, 3), date(2028, 4, 4)),
}
# 台電公告的「時間電價日曆表」離峰日 (週日本來就離峰, 只列國定假日)。有公告的年份一律以這張表為準。
# 來源: 台電115及116年時間電價日曆表 (115 年版 114/8/26 製, 116 年版 115/7/2 製)。
# 台電出新年度的表 (約每年 7~9 月) 後, 照下面格式加一年 (月, 日)。
_TAIPOWER_OFF = {
    2026: [(1, 1), (2, 16), (2, 17), (2, 18), (2, 19), (2, 20), (2, 21), (2, 28), (4, 4), (4, 5),
           (5, 1), (6, 19), (9, 25), (9, 28), (10, 10), (10, 25), (12, 25)],
    2027: [(1, 1), (2, 4), (2, 5), (2, 6), (2, 7), (2, 8), (2, 9), (2, 10), (2, 28), (4, 4), (4, 5),
           (5, 1), (6, 9), (9, 15), (9, 28), (10, 10), (10, 25), (12, 25)],
}
_HOLIDAY_CACHE: dict[int, set] = {}


def holiday_warning(today: date | None = None) -> str | None:
    """台電假日表快用完 / 已用完時回傳提醒文字, 否則 None。"""
    today = today or date.today()
    last = max(_TAIPOWER_OFF)
    if today.year > last:
        return (f"{today.year} 年沒有台電公告的假日表 (只到 {last} 年), 假日與尖離峰電費是程式推算的, 可能不準。"
                f"請把台電最新的時間電價日曆表加進 tariff.py。")
    if today.year == last and today.month >= 10:
        return f"台電假日表只到 {last} 年底。請在年底前把 {last + 1} 年的時間電價日曆表加進 tariff.py。"
    return None


def holidays(year: int) -> set:
    if year in _TAIPOWER_OFF:
        return {date(year, m, d) for m, d in _TAIPOWER_OFF[year]}
    if year not in _HOLIDAY_CACHE:      # 沒有公告表的年份: 依規則推算
        s = {date(year, 1, 1), date(year, 2, 28), date(year, 4, 4), date(year, 5, 1), date(year, 10, 10)}
        if year in _LUNAR:
            eve, dragon, moon, qingming = _LUNAR[year]
            s |= {eve + timedelta(days=i) for i in range(6)}     # 除夕 ~ 初五
            s |= {dragon, moon, qingming}
            if year >= 2026:
                s.add(eve - timedelta(days=1))                   # 小年夜
        if year >= 2025:                                         # 2025 新增國定假日
            s |= {date(year, 9, 28), date(year, 10, 25), date(year, 12, 25)}
        _HOLIDAY_CACHE[year] = s
    return _HOLIDAY_CACHE[year]


def billing_color(d: date, color: str) -> str:
    """把 AMI 顏色換成計費用的尖/離峰 (國定假日整天離峰)。"""
    if color == PEAK and d in holidays(d.year):
        return OFF
    return color


@dataclass(frozen=True)
class TouRate:                       # 表燈簡易型二段式時間電價
    since: date
    summer_peak: float
    summer_off: float
    winter_peak: float
    winter_off: float
    basic_per_month: float = 75.0     # 按戶計
    over2000: float = 1.04            # 每月總度數超過 2000 度部分每度加計


@dataclass(frozen=True)
class TieredRate:                    # 表燈非時間電價 (累進), 級距為「每月」度數
    since: date
    # (每月上限度數, 夏月, 非夏月); None = 無上限
    tiers: tuple


TOU_RATES = [
    TouRate(date(2024, 10, 1), 5.01, 1.96, 4.78, 1.89, over2000=1.02),   # 由 114 年帳單反推
    TouRate(date(2025, 10, 1), 5.16, 2.06, 4.93, 1.99, over2000=1.04),   # 由 114/115 年帳單反推
]

TIERED_RATES = [
    TieredRate(date(2024, 10, 1), (
        (120, 1.68, 1.68), (330, 2.45, 2.16),               # 帳單計算式驗證
        (500, 3.70, 3.03), (700, 5.04, 4.14),               # unverified
        (1000, 6.24, 5.07), (None, 8.46, 6.63),             # unverified
    )),
    TieredRate(date(2025, 10, 1), (
        (120, 1.78, 1.78), (330, 2.55, 2.26),               # 帳單計算式驗證
        (500, 3.80, 3.13), (700, 5.14, 4.24),               # unverified (舊價 +0.10 推估)
        (1000, 6.34, 5.17), (None, 8.86, 6.73),             # unverified
    )),
]

METER_TARIFF = meters.TARIFF          # 電號 → tou2 / tiered (來自 .env 的 AMI_METERS)
BILL_MONTHS = {"tou2": 1, "tiered": 2}      # 林口每月抄表, 陽明山雙月


def _pick(rates, d: date):
    cur = rates[0]
    for r in rates:
        if d >= r.since:
            cur = r
    return cur


def tou_rate(d: date, color: str) -> float:
    r = _pick(TOU_RATES, d)
    if color == PEAK:
        return r.summer_peak if is_summer(d) else r.winter_peak
    if color == OFF:
        return r.summer_off if is_summer(d) else r.winter_off
    return 0.0


def tiered_energy_fee(kwh: float, start: date, end: date) -> float:
    """台電累進計算法: 依「費率×季節」把計費期間天數分段, 每段都用整期度數套級距,
    再乘以該段天數比例 (帳單計算式即如此)。級距按計費月數放大。"""
    days = (end - start).days + 1
    months = max(1, round(days / 30.4))
    segs: dict[tuple, int] = {}
    d = start
    while d <= end:
        key = (_pick(TIERED_RATES, d).since, is_summer(d))
        segs[key] = segs.get(key, 0) + 1
        d += timedelta(days=1)
    total = 0.0
    for (since, summer), n in segs.items():
        rate = next(r for r in TIERED_RATES if r.since == since)
        left, prev, fee = kwh, 0, 0.0
        for cap, s, w in rate.tiers:
            width = (cap * months - prev) if cap else left
            use = min(left, width)
            fee += use * (s if summer else w)
            left -= use
            prev = cap * months if cap else prev
            if left <= 0:
                break
        total += fee * n / days
    return total


def tiered_marginal_rate(cum_kwh: float, d: date, months: int) -> float:
    """累進電價下, 該期已累計 cum_kwh 度時下一度的單價 (用來把電費攤到每一天)。"""
    rate = _pick(TIERED_RATES, d)
    for cap, s, w in rate.tiers:
        if cap is None or cum_kwh < cap * months:
            return s if is_summer(d) else w
    return rate.tiers[-1][1 if is_summer(d) else 2]


def read_boundary(d: date, hour: int = 8) -> datetime:
    return datetime(d.year, d.month, d.day, hour)


def tou_period(rows, start: date, end: date, read_hour: int = 8) -> dict:
    """rows: (date 'YYYY-MM-DD', time 'HH:MM', power, color) 已排序。
    計費期間 = start 抄表時刻 ~ (end+1) 抄表時刻。"""
    t0 = read_boundary(start, read_hour)
    t1 = read_boundary(end + timedelta(days=1), read_hour)
    pk = off = fee = 0.0
    for ds, ts, p, c in rows:
        t = datetime.fromisoformat(f"{ds}T{ts}")
        if not (t0 <= t < t1):
            continue
        d = t.date()
        c = billing_color(d, c)
        if c == PEAK:
            pk += p
        elif c == OFF:
            off += p
        fee += p * tou_rate(d, c)
    total = pk + off
    r = _pick(TOU_RATES, end)
    over = max(0.0, total - 2000)
    fee += over * r.over2000
    return dict(kwh_peak=pk, kwh_off=off, kwh_total=total, energy_fee=fee)


def tou_fee_from_bill_kwh(peak: float, off: float, start: date, end: date) -> float:
    """只用帳單上的尖/離峰度數, 依天數分攤季節/費率 (驗證反推費率用)。"""
    days = (end - start).days + 1
    fee = 0.0
    d = start
    while d <= end:
        fee += (peak * tou_rate(d, PEAK) + off * tou_rate(d, OFF)) / days
        d += timedelta(days=1)
    r = _pick(TOU_RATES, end)
    fee += max(0.0, peak + off - 2000) * r.over2000
    return fee
