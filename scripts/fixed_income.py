"""
scripts/fixed_income.py
Valuation, cash-flow schedule and XIRR for Fixed Deposits and Bonds.
Pure functions: no database or Flask imports. Instruments and cash flows are plain dicts
(rows of public.fixed_income_instruments / public.fixed_income_cashflows).

Valuation (no daily price exists, so the value is derived from the terms):
  CUMULATIVE   : principal compounded per full period, simple interest for the part period.
  PAYOUT       : carrying value + interest accrued since the last payout (payouts are cash flows).
  ZERO_COUPON  : purchase value accreted at the constant yield that reaches face value at maturity.
  Bonds        : carrying value drifts straight-line from purchase value to face value, plus accrued coupon.
  manual_price : if set (bonds), value = manual clean price x units + accrued coupon.
Banks and issuers differ in day-count details, so the figures are estimates.
"""
from __future__ import annotations

import calendar
from datetime import date, datetime

FREQ_N = {"MONTHLY": 12, "QUARTERLY": 4, "HALF_YEARLY": 2, "ANNUAL": 1}
INFLOW_TYPES = {"INTEREST", "MATURITY", "PREMATURE_WITHDRAWAL", "SALE"}
EXIT_TYPES = {"MATURITY", "PREMATURE_WITHDRAWAL", "SALE"}


# ---------- small helpers ----------
def _d(x):
    if x is None or x == "":
        return None
    if isinstance(x, datetime):
        return x.date()
    if isinstance(x, date):
        return x
    return datetime.strptime(str(x)[:10], "%Y-%m-%d").date()


def _f(x, default=0.0):
    try:
        return default if x is None else float(x)
    except (TypeError, ValueError):
        return default


def add_months(d: date, months: int) -> date:
    m = d.month - 1 + months
    y, m = d.year + m // 12, m % 12 + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def year_frac(d0: date, d1: date, day_count: str = "ACT/365") -> float:
    if d1 <= d0:
        return 0.0
    if day_count == "30/360":
        days = (d1.year - d0.year) * 360 + (d1.month - d0.month) * 30 + (min(d1.day, 30) - min(d0.day, 30))
        return days / 360.0
    return (d1 - d0).days / 365.0


def _start(inst) -> date:
    return _d(inst.get("interest_start_date")) or _d(inst["purchase_date"])


def _principal_base(inst) -> float:
    """Amount interest is calculated on: FD = money placed, bond = total face value."""
    if inst["asset_type"] == "BOND":
        return _f(inst["face_value"]) * _f(inst["units"], 1)
    return _f(inst["purchase_value"]) or _f(inst["units"], 1) * _f(inst["purchase_price"])


def _cost(inst) -> float:
    return _f(inst.get("purchase_value")) or _f(inst["units"], 1) * _f(inst["purchase_price"])


# ---------- units still held ----------
def units_held(inst, flows, as_of: date) -> float:
    sold = sum(_f(c.get("units")) for c in flows
               if c["flow_type"] in ("SALE", "PREMATURE_WITHDRAWAL") and _d(c["flow_date"]) <= as_of)
    return max(_f(inst["units"], 1) - sold, 0.0)


def is_closed(inst, flows, as_of: date) -> bool:
    if inst.get("status") in ("CLOSED", "MATURED") and not flows:
        return True
    if as_of >= _d(inst["maturity_date"]):
        return True
    if units_held(inst, flows, as_of) <= 1e-9:
        return True
    return any(c["flow_type"] in EXIT_TYPES and _d(c["flow_date"]) <= as_of
               and (c.get("units") is None) for c in flows)


# ---------- payout schedule ----------
def payout_dates(inst) -> list[date]:
    """Dates interest/coupon is paid: every 12/n months from the start, last one on maturity."""
    n = FREQ_N.get(inst.get("payout_frequency") or "")
    mat = _d(inst["maturity_date"])
    if not n or inst.get("interest_type") != "PAYOUT":
        return []
    step, anchor = 12 // n, _start(inst)
    out, k = [], 1
    while True:
        dt = add_months(anchor, step * k)
        if dt >= mat:
            break
        out.append(dt)
        k += 1
    out.append(mat)
    return out


def _last_payout(inst, as_of: date) -> date:
    prev = _start(inst)
    for dt in payout_dates(inst):
        if dt > as_of:
            break
        prev = dt
    return prev


def next_payout(inst, as_of: date):
    for dt in payout_dates(inst):
        if dt > as_of:
            return dt
    return None


# ---------- value pieces ----------
def _cumulative_value(inst, as_of: date) -> float:
    p, r = _principal_base(inst), _f(inst["interest_rate"]) / 100.0
    n = FREQ_N.get(inst.get("compounding_frequency") or "QUARTERLY", 4)
    step, start = 12 // n, _start(inst)
    as_of = min(as_of, _d(inst["maturity_date"]))
    k = 0
    while add_months(start, step * (k + 1)) <= as_of:
        k += 1
    base = p * (1 + r / n) ** k
    stub = year_frac(add_months(start, step * k), as_of, inst.get("day_count", "ACT/365"))
    return base * (1 + r * stub)


def accrued_interest(inst, as_of: date) -> float:
    """Interest earned but not yet paid (payout FDs and coupon bonds)."""
    if inst.get("interest_type") != "PAYOUT":
        return 0.0
    as_of = min(as_of, _d(inst["maturity_date"]))
    frac = year_frac(_last_payout(inst, as_of), as_of, inst.get("day_count", "ACT/365"))
    return _principal_base(inst) * _f(inst["interest_rate"]) / 100.0 * frac


def _carrying(inst, as_of: date) -> float:
    """Carrying value of the principal for bonds / payout instruments (no accrued interest)."""
    cost, face = _cost(inst), _f(inst["face_value"]) * _f(inst["units"], 1)
    start, mat = _d(inst["purchase_date"]), _d(inst["maturity_date"])
    total = max((mat - start).days, 1)
    el = min(max((as_of - start).days, 0), total)
    if inst.get("interest_type") == "ZERO_COUPON":
        yrs = max(total / 365.0, 1e-9)
        y = (face / cost) ** (1 / yrs) - 1 if cost > 0 else 0.0
        return cost * (1 + y) ** (el / 365.0)
    if inst["asset_type"] == "BOND":
        return cost + (face - cost) * el / total            # straight-line to par
    return cost                                              # payout FD: principal stays constant


def maturity_value(inst) -> float:
    """Total amount received at maturity (principal + interest still due at that date)."""
    mat, t = _d(inst["maturity_date"]), inst.get("interest_type")
    if t == "CUMULATIVE":
        return _cumulative_value(inst, mat)
    if t == "ZERO_COUPON":
        return _f(inst["face_value"]) * _f(inst["units"], 1)
    redemption = _f(inst["face_value"]) * _f(inst["units"], 1) if inst["asset_type"] == "BOND" else _principal_base(inst)
    return redemption + accrued_interest(inst, mat)


# ---------- valuation ----------
def valuation(inst, flows, as_of) -> dict:
    as_of, flows = _d(as_of), flows or []
    cost_all = _cost(inst)
    held = units_held(inst, flows, as_of)
    share = held / _f(inst["units"], 1)
    cost = cost_all * share
    if as_of < _d(inst["purchase_date"]):
        return dict(status="NOT_STARTED", value=0.0, accrued=0.0, cost=0.0, gain=0.0, units_held=0.0,
                    next_payout=None, days_to_maturity=None)
    if is_closed(inst, flows, as_of):
        return dict(status="MATURED" if as_of >= _d(inst["maturity_date"]) else "CLOSED", value=0.0,
                    accrued=0.0, cost=0.0, gain=0.0, units_held=0.0, next_payout=None, days_to_maturity=0)
    t = inst.get("interest_type")
    accr = accrued_interest(inst, as_of)
    mp, mpd = inst.get("manual_price"), _d(inst.get("manual_price_date"))
    if inst["asset_type"] == "BOND" and mp is not None and (mpd is None or mpd <= as_of):
        value = (_f(mp) * _f(inst["units"], 1) + accr) * share
    elif t == "CUMULATIVE":
        value = _cumulative_value(inst, as_of) * share
    else:
        value = (_carrying(inst, as_of) + accr) * share
    return dict(status="ACTIVE", value=round(value, 2), accrued=round(accr * share, 2), cost=round(cost, 2),
                gain=round(value - cost, 2), units_held=held, next_payout=next_payout(inst, as_of),
                days_to_maturity=(_d(inst["maturity_date"]) - as_of).days)


# ---------- projected schedule ----------
def schedule(inst) -> list[tuple]:
    """Projected cash flows: (date, type, amount). Purchase is an outflow (negative)."""
    out = [(_d(inst["purchase_date"]), "PURCHASE", -_cost(inst))]
    mat, t = _d(inst["maturity_date"]), inst.get("interest_type")
    if t == "PAYOUT":
        prev, base, r = _start(inst), _principal_base(inst), _f(inst["interest_rate"]) / 100.0
        for dt in payout_dates(inst):
            out.append((dt, "INTEREST", round(base * r * year_frac(prev, dt, inst.get("day_count", "ACT/365")), 2)))
            prev = dt
        redemption = _f(inst["face_value"]) * _f(inst["units"], 1) if inst["asset_type"] == "BOND" else base
        out.append((mat, "MATURITY", round(redemption, 2)))
    else:
        out.append((mat, "MATURITY", round(maturity_value(inst), 2)))
    return out


def projected_xirr(inst):
    """Yield if held to maturity on the stated terms (uses the projected schedule)."""
    return xirr([(d, a) for d, _t, a in schedule(inst)])


# ---------- XIRR ----------
def xirr(cashflows, guess=0.1):
    """cashflows: list of (date, amount). Returns rate as a fraction, or None if undefined."""
    cfs = sorted((_d(d), a) for d, a in cashflows if a)
    if len(cfs) < 2 or not (any(a < 0 for _, a in cfs) and any(a > 0 for _, a in cfs)):
        return None
    t0 = cfs[0][0]
    f = lambda r: sum(a / (1 + r) ** ((d - t0).days / 365.0) for d, a in cfs)
    lo, hi = -0.99, 10.0
    flo, fhi = f(lo), f(hi)
    if flo * fhi > 0:
        return None
    for _ in range(200):
        mid = (lo + hi) / 2
        fm = f(mid)
        if abs(fm) < 1e-7:
            return mid
        if flo * fm < 0:
            hi, fhi = mid, fm
        else:
            lo, flo = mid, fm
    return (lo + hi) / 2


def actual_cashflows(inst, flows, as_of) -> list[tuple]:
    """Recorded flows (+ synthetic purchase if missing) and the current value as the last inflow."""
    as_of, flows = _d(as_of), flows or []
    out, has_purchase = [], False
    for c in flows:
        dt, a = _d(c["flow_date"]), _f(c["amount"])
        if dt > as_of:
            continue
        if c["flow_type"] == "PURCHASE":
            out.append((dt, -a)); has_purchase = True
        elif c["flow_type"] in INFLOW_TYPES:
            out.append((dt, a))
    if not has_purchase:
        out.append((_d(inst["purchase_date"]), -_cost(inst)))
    # payout instruments with no recorded INTEREST flows: assume the scheduled payouts were received
    if inst.get("interest_type") == "PAYOUT" and not any(c["flow_type"] == "INTEREST" for c in flows):
        out += [(dt, a) for dt, ty, a in schedule(inst) if ty == "INTEREST" and dt <= as_of]
    v = valuation(inst, flows, as_of)
    if v["value"] > 0:
        out.append((as_of, v["value"]))
    return out


# ---------- holdings rows for the accounting merge ----------
def holdings_rows(instruments, flows_by_instrument, as_of) -> list[dict]:
    """One dict per active holding, shaped like a mutual-fund holdings row plus asset_type."""
    rows, as_of = [], _d(as_of)
    for inst in instruments:
        flows = flows_by_instrument.get(inst["id"], [])
        v = valuation(inst, flows, as_of)
        if v["status"] != "ACTIVE":
            continue
        x = xirr(actual_cashflows(inst, flows, as_of))
        rows.append(dict(
            asset_type=inst["asset_type"], instrument_key=inst["instrument_key"], isin=inst.get("isin"),
            fund_label=inst["instrument_name"], issuer=inst["issuer"], pan=inst["pan"], can=inst.get("can"),
            global_broad_category_group=inst["global_broad_category_group"],
            morningstar_category=inst["morningstar_category"],
            units=v["units_held"], invested=v["cost"], value=v["value"], accrued=v["accrued"], gain=v["gain"],
            ret=(v["value"] / v["cost"] - 1) * 100 if v["cost"] else None,
            xirr=x, maturity_date=_d(inst["maturity_date"]), next_payout=v["next_payout"],
            days_to_maturity=v["days_to_maturity"], interest_rate=_f(inst["interest_rate"])))
    return rows


def interest_received_by_fy(flows) -> dict:
    """Total INTEREST cash received per financial year (Apr-Mar), e.g. {'FY2025-26': 12345.0}."""
    out = {}
    for c in flows:
        if c["flow_type"] != "INTEREST":
            continue
        d = _d(c["flow_date"])
        y = d.year if d.month >= 4 else d.year - 1
        key = f"FY{y}-{str(y + 1)[2:]}"
        out[key] = round(out.get(key, 0.0) + _f(c["amount"]), 2)
    return out