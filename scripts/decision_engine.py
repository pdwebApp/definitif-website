"""
scripts/decision_engine.py

Backend for the admin "Decision" tab: fund-exit (redemption) list.

Routes
  GET /decision/fund-search?q=<text>
  GET /decision/redemption-list?isins=<ISIN1,ISIN2,...>
  GET /decision/sip-details
  GET /decision/tax-harvest?fy=<end year>
  GET /decision/concentration
  GET /decision/overlap
  GET /decision/plan-broker
  GET /decision/dormant
  GET /decision/client360/index
  GET /decision/client360?pans=P1,P2
  GET /decision/switch-plan?src=ISIN,ISIN&dst=ISIN
  GET /decision/overview-history, /decision/overview-business
  POST /decision/export-xlsx

Register once in the Flask app:
    from scripts.decision_engine import decision_bp
    app.register_blueprint(decision_bp)

Data sources
  rta_transactions  -> FIFO lots via portfolio_analytics.run_fifo
  amfi_nav          -> latest NAV per ISIN (row with newest nav_date)
  fund_details      -> fund name, plan, option, AMC, exit_load text
  admin_clients     -> client name, family name, mfu_can (matched on PAN,
                       family rows are ignored)
"""
import io
import logging
import os
import re
import time
from collections import Counter, defaultdict
from datetime import datetime, date
from functools import wraps
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from flask import Blueprint, jsonify, request, send_file
from scripts.fixed_income_routes import fixed_income_for_pans

try:
    from scripts.portfolio_analytics import run_fifo, _classify
except ImportError:  # running from inside scripts/
    from portfolio_analytics import run_fifo, _classify

log = logging.getLogger(__name__)
decision_bp = Blueprint("decision_bp", __name__)

IST = ZoneInfo("Asia/Kolkata")
ISIN_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")
MAX_ISINS = 20
PAGE = 1000
IN_CHUNK = 150
UNIT_EPS = 1e-3
TXN_COLS = "pan,folio_no,isin,txn_code,transaction_type,traddate,purprice,units,amount,txn_id"


# ---------------------------------------------------------------- plumbing
_sb = None


def get_supabase():
    global _sb
    if _sb is None:
        from supabase import create_client
        url = os.environ.get("SUPABASE_URL")
        key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or os.environ.get("SUPABASE_KEY")
        if not url or not key:
            raise RuntimeError("SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY must be set.")
        _sb = create_client(url, key)
    return _sb


def admin_required(fn):
    """TEMPORARY pass-through. Replace with the portal's real admin check."""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        return fn(*args, **kwargs)
    return wrapper


def _pr_only(df):
    """Keep only purchases (txn_code P) and redemptions (R); every other code is ignored."""
    code = df["txn_code"].astype(str).str.strip().str.upper()
    out = df[code.isin(["P", "R"])].copy()
    out["txn_code"] = code[out.index]
    return out


def _fetch_all(make_query):
    out, start = [], 0
    while True:
        data = make_query().range(start, start + PAGE - 1).execute().data or []
        out.extend(data)
        if len(data) < PAGE:
            return out
        start += PAGE


def _num(x, nd=4):
    try:
        if x is None:
            return None
        f = float(x)
    except (TypeError, ValueError):
        return None
    if f != f or f in (float("inf"), float("-inf")):
        return None
    return round(f, nd)


def _chunks(items, n):
    for i in range(0, len(items), n):
        yield items[i:i + n]


# ---------------------------------------------------------------- loaders
def _load_funds(sb, isins):
    return sb.table("fund_details").select(
        "isin,fund_name,purchase_mode,option,amc,exit_load,status"
    ).in_("isin", isins).execute().data or []


def _load_latest_nav(sb, isins):
    navs = {}
    for isin in isins:
        res = (sb.table("amfi_nav").select("nav,nav_date").eq("isin", isin)
               .order("nav_date", desc=True).limit(1).execute().data or [])
        if res and res[0].get("nav") is not None:
            navs[isin] = {"nav": float(res[0]["nav"]), "nav_date": res[0]["nav_date"]}
    return navs


_CLIENT_COLS = "name,family_name,user_type,pan,mfu_can"


def _load_clients(sb, pans):
    """PAN -> admin_clients row (non-family rows only)."""
    out = {}
    for chunk in _chunks(pans, IN_CHUNK):
        rows = sb.table("admin_clients").select(_CLIENT_COLS).in_("pan", chunk).execute().data or []
        for r in rows:
            if (r.get("user_type") or "").strip().lower() == "family":
                continue
            for p in (r.get("pan") or "").split(","):
                p = p.strip().upper()
                if p:
                    out.setdefault(p, r)
    return out


def _fund_label(f):
    return " \u00b7 ".join(x for x in (f.get("fund_name"), f.get("purchase_mode"), f.get("option")) if x)


# ---------------------------------------------------------------- engine
def _bucket(frame, has_nav):
    return {
        "units": _num(frame["units_remaining"].sum()) or 0.0,
        "principal": _num(frame["cost"].sum(), 2) or 0.0,
        "value": (_num(frame["value"].sum(), 2) or 0.0) if has_nav else None,
    }


def _redemption_meta(sb, ids, navs):
    funds = {}
    for chunk in _chunks(ids, IN_CHUNK):
        for f in _load_funds(sb, chunk):
            funds[f["isin"]] = f
    meta = []
    for isin in ids:
        f = funds.get(isin, {})
        n = navs.get(isin)
        meta.append({
            "isin": isin,
            "label": _fund_label(f) or isin,
            "amc": f.get("amc"),
            "exit_load": f.get("exit_load"),
            "nav": _num(n["nav"], 4) if n else None,
            "nav_date": n["nav_date"] if n else None,
        })
    return meta


def build_redemption_rows(sb, isins=None, pans=None):
    """Open lots with value and gain, one row per PAN + folio + fund.
    Pass isins for the fund view, or pans for the client view (every fund those PANs hold)."""
    today = datetime.now(IST).date()
    cutoff = pd.Timestamp(today) - pd.DateOffset(years=1)
    by_pan = bool(pans)

    if by_pan:
        navs, fund_meta = {}, []
        txns = _fetch_all(lambda: sb.table("rta_transactions").select(TXN_COLS)
                          .in_("pan", pans).order("txn_id"))
    else:
        navs = _load_latest_nav(sb, isins)
        fund_meta = _redemption_meta(sb, isins, navs)
        txns = _fetch_all(lambda: sb.table("rta_transactions").select(TXN_COLS)
                          .in_("isin", isins).order("txn_id"))
    if not txns:
        return fund_meta, [], today

    df = pd.DataFrame(txns)
    for col in ("units", "amount", "purprice"):
        df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0)
    df = _pr_only(df)
    if df.empty:
        return fund_meta, [], today

    open_lots, _realized = run_fifo(df)
    if open_lots.empty:
        return fund_meta, [], today

    if by_pan:
        ids = sorted(open_lots["isin"].dropna().unique().tolist())
        navs = _load_latest_nav_bulk(sb, ids) if ids else {}
        fund_meta = _redemption_meta(sb, ids, navs)

    chk = df.copy()
    chk["direction"] = chk.apply(_classify, axis=1)
    chk["u"] = chk["units"].abs()
    chk["signed"] = np.where(chk["direction"] == "BUY", chk["u"], -chk["u"])
    net = chk.groupby(["pan", "folio_no", "isin"])["signed"].sum().to_dict()

    open_lots = open_lots.copy()
    open_lots["buy_date"] = pd.to_datetime(open_lots["buy_date"])
    open_lots["nav_now"] = pd.to_numeric(
        open_lots["isin"].map(lambda i: navs.get(i, {}).get("nav")), errors="coerce")
    open_lots["cost"] = open_lots["units_remaining"] * open_lots["buy_nav"]
    open_lots["value"] = open_lots["units_remaining"] * open_lots["nav_now"]
    open_lots["is_1y"] = open_lots["buy_date"] <= cutoff

    pan_list = sorted({str(p).strip().upper() for p in open_lots["pan"].dropna().unique()})
    clients = _load_clients(sb, pan_list)
    labels = {m["isin"]: m["label"] for m in fund_meta}

    rows = []
    for (pan, folio, isin), g in open_lots.groupby(["pan", "folio_no", "isin"], sort=False):
        g = g.sort_values("buy_date")
        has_nav = isin in navs
        y1 = g[g["is_1y"]]
        client = clients.get(str(pan).strip().upper())
        lots = [{
            "buy_date": r.buy_date.strftime("%Y-%m-%d"),
            "units": _num(r.units_remaining),
            "buy_nav": _num(r.buy_nav),
            "cost": _num(r.cost, 2),
            "value": _num(r.value, 2) if has_nav else None,
            "age_days": int((pd.Timestamp(today) - r.buy_date).days),
            "y1": bool(r.is_1y),
        } for r in g.itertuples()]
        lot_units = float(g["units_remaining"].sum())
        rows.append({
            "pan": pan,
            "folio_no": folio,
            "isin": isin,
            "fund_label": labels.get(isin, isin),
            "client_name": (client or {}).get("name") or f"Not in admin_clients ({pan})",
            "family_name": (client or {}).get("family_name"),
            "can": (client or {}).get("mfu_can"),
            "mapped": client is not None,
            "all": _bucket(g, has_nav),
            "y1": _bucket(y1, has_nav),
            "gap": abs(lot_units - float(net.get((pan, folio, isin), 0.0))) > UNIT_EPS,
            "lots": lots,
        })
    return fund_meta, rows, today


# ---------------------------------------------------------------- routes
@decision_bp.get("/decision/fund-search")
@admin_required
def fund_search():
    q = (request.args.get("q") or "").strip()
    if len(q) < 2:
        return jsonify([])
    tokens = [t for t in re.sub(r"[%_\\,()*]", " ", q).split() if t]
    if not tokens:
        return jsonify([])
    pattern = "%" + "%".join(tokens) + "%"
    try:
        res = (get_supabase().table("fund_details")
               .select("isin,fund_name,purchase_mode,option,amc,status")
               .ilike("fund_name", pattern).order("fund_name").limit(25).execute())
        return jsonify(res.data or [])
    except Exception:
        log.exception("fund_search failed")
        return jsonify({"error": "Fund search failed"}), 500


@decision_bp.get("/decision/redemption-list")
@admin_required
def redemption_list():
    raw = (request.args.get("isins") or "").split(",")
    isins = []
    for x in raw:
        x = x.strip().upper()
        if x and x not in isins:
            isins.append(x)
    if not isins:
        return jsonify({"error": "Select at least one fund"}), 400
    if len(isins) > MAX_ISINS:
        return jsonify({"error": f"Select at most {MAX_ISINS} funds"}), 400
    if any(not ISIN_RE.match(i) for i in isins):
        return jsonify({"error": "Invalid ISIN"}), 400
    try:
        funds, rows, today = build_redemption_rows(get_supabase(), isins)
        return jsonify({"as_of": today.isoformat(), "funds": funds, "rows": rows})
    except Exception:
        log.exception("redemption_list failed")
        return jsonify({"error": "Could not build the redemption list"}), 500

MAX_REDEMPTION_PANS = 60


@decision_bp.get("/decision/redemption-holdings")
@admin_required
def redemption_holdings():
    pans = sorted({p.strip().upper() for p in (request.args.get("pans") or "").split(",") if p.strip()})
    if not pans:
        return jsonify({"error": "Select at least one client, family or folio"}), 400
    if len(pans) > MAX_REDEMPTION_PANS:
        return jsonify({"error": f"Select at most {MAX_REDEMPTION_PANS} clients at a time"}), 400
    if not all(_PAN_RE.match(p) for p in pans):
        return jsonify({"error": "Invalid PAN"}), 400
    try:
        funds, rows, today = build_redemption_rows(get_supabase(), pans=pans)
        return jsonify({"as_of": today.isoformat(), "funds": funds, "rows": rows})
    except Exception:
        log.exception("redemption_holdings failed")
        return jsonify({"error": "Could not build the holdings list"}), 500


@decision_bp.get("/decision/folio-search")
@admin_required
def folio_search():
    q = re.sub(r"[%_\\,()*\s]", "", request.args.get("q") or "")
    if len(q) < 3:
        return jsonify([])
    try:
        sb = get_supabase()
        data = (sb.table("rta_transactions").select("pan,folio_no")
                .ilike("folio_no", f"%{q}%").limit(300).execute().data or [])
        seen, hits = set(), []
        for r in data:
            key = (str(r.get("pan") or "").strip().upper(), str(r.get("folio_no") or "").strip())
            if not key[0] or not key[1] or key in seen:
                continue
            seen.add(key)
            hits.append(key)
            if len(hits) >= 20:
                break
        clients = _load_clients(sb, sorted({h[0] for h in hits})) if hits else {}
        return jsonify([{
            "pan": p, "folio_no": f,
            "client_name": (clients.get(p) or {}).get("name") or p,
            "family_name": (clients.get(p) or {}).get("family_name"),
            "can": (clients.get(p) or {}).get("mfu_can"),
        } for p, f in hits])
    except Exception:
        log.exception("folio_search failed")
        return jsonify({"error": "Folio search failed"}), 500

# ---------------------------------------------------------------- SIP details
# SIPs are detected from purchase PATTERNS (same-ish amount, regular cadence), not from
# transaction_type labels. Only clearly non-SIP purchase types are ignored.
SIP_MIN_INSTALMENTS = 3        # weekly / fortnightly / quarterly patterns, and monthly runs after a break
SIP_MIN_ANY = 2                # a monthly pair can already be a SIP (see _regular_enough)
SIP_DAY_TOLERANCE = 5          # "around the same day" of month
SIP_LAPSE_CYCLES = 3           # this many consecutive missed cycles = lapsed
SIP_MAX_GAP_RATIO = SIP_LAPSE_CYCLES + 0.5   # bigger gap than this starts a new SIP
SIP_HISTORY_LIMIT = 24
SIP_CACHE_SECONDS = 300
NON_SIP_KEYWORDS = ("SWITCH", "TRANSFER", "STP", "REINVEST", "DIVIDEND", "IDCW", "BONUS")

# (label, cycle days, step to next due date, grace days)
_CADENCES = [
    ("Monthly", 30.4375, pd.DateOffset(months=1), 7),
    ("Weekly", 7.0, pd.DateOffset(days=7), 3),
    ("Fortnightly", 14.0, pd.DateOffset(days=14), 3),
    ("Quarterly", 91.3125, pd.DateOffset(months=3), 7),
]


def _day_gap(a, b):
    d = abs(a - b)
    return min(d, 31 - d)


def _cluster_amounts(amts):
    """Group positions whose amounts are within 1% (min Rs 10) of the group's first amount."""
    order = sorted(range(len(amts)), key=lambda i: amts[i])
    clusters, ref = [], None
    for i in order:
        a = amts[i]
        if ref is not None and abs(a - ref) <= max(10.0, 0.01 * ref):
            clusters[-1].append(i)
        else:
            clusters.append([i])
            ref = a
    return clusters


def _build_chains(cdates, cycle):
    """Chains of dates that follow one cadence. Returns lists of positions into cdates."""
    chains, cur = [], []
    for p, d in enumerate(cdates):
        if not cur:
            cur = [p]
            continue
        ratio = (d - cdates[cur[-1]]).days / cycle
        if ratio < 0.7:            # extra purchase close to an instalment: ignore it
            continue
        if ratio <= SIP_MAX_GAP_RATIO:   # on time, or up to two instalments missed
            cur.append(p)
        else:
            chains.append(cur)
            cur = [p]
    if cur:
        chains.append(cur)
    return chains


def _regular_enough(cdates, chain, cycle, label):
    if len(chain) == 2:
        # two purchases of the same amount in consecutive calendar months, around the same day
        if label != "Monthly":
            return False
        a, b = cdates[chain[0]], cdates[chain[1]]
        return ((b.year * 12 + b.month) - (a.year * 12 + a.month) == 1
                and _day_gap(a.day, b.day) <= SIP_DAY_TOLERANCE)
    if len(chain) < SIP_MIN_INSTALMENTS:
        return False
    ratios = [(cdates[b] - cdates[a]).days / cycle for a, b in zip(chain, chain[1:])]
    return sum(1 for r in ratios if 0.7 <= r <= 1.35) / len(ratios) >= 0.6


def _detect_series(dates, amts):
    """dates ascending (one entry per day). Returns [{'ci': cadence index, 'idx': [positions]}]."""
    n = len(dates)
    if n < SIP_MIN_ANY:
        return []

    chains = []
    for cluster in _cluster_amounts(amts):
        cluster = sorted(cluster)
        if len(cluster) < SIP_MIN_ANY:
            continue
        cdates = [dates[i] for i in cluster]
        best = None
        for ci, (label, cycle, _step, _grace) in enumerate(_CADENCES):
            found = [[cluster[p] for p in ch] for ch in _build_chains(cdates, cycle)
                     if _regular_enough(cdates, ch, cycle, label)]
            cover = sum(len(c) for c in found)
            if found and (best is None or cover > best[0]):
                best = (cover, ci, found)
        if best:
            chains.extend({"ci": best[1], "idx": ch} for ch in best[2])

    # join chains of the same cadence that follow each other (SIP amount changed)
    chains.sort(key=lambda c: dates[c["idx"][0]])
    series = []
    for ch in chains:
        cycle = _CADENCES[ch["ci"]][1]
        start = dates[ch["idx"][0]]
        target, best_gap = None, None
        for s in series:
            if s["ci"] != ch["ci"]:
                continue
            end = dates[s["idx"][-1]]
            if end >= start:
                continue
            gap = (start - end).days
            if 0.5 * cycle <= gap <= SIP_MAX_GAP_RATIO * cycle and (best_gap is None or gap < best_gap):
                target, best_gap = s, gap
        if target is not None:
            target["idx"] = target["idx"] + ch["idx"]
        else:
            series.append({"ci": ch["ci"], "idx": list(ch["idx"])})

    # pick up the first instalments after an amount change (too few to form their own chain)
    used = {i for s in series for i in s["idx"]}
    for s in series:
        label, cycle, _step, _grace = _CADENCES[s["ci"]]
        while True:
            last_i = s["idx"][-1]
            last = dates[last_i]
            nxt = None
            for j in range(last_i + 1, n):
                if j in used:
                    continue
                ratio = (dates[j] - last).days / cycle
                if ratio > 1.25:
                    break
                if ratio < 0.8:
                    continue
                if amts[last_i] <= 0 or not (0.5 <= amts[j] / amts[last_i] <= 2.5):
                    continue
                if label in ("Monthly", "Quarterly") and _day_gap(dates[j].day, last.day) > 5:
                    continue
                nxt = j
                break
            if nxt is None:
                break
            s["idx"].append(nxt)
            used.add(nxt)
    return series


def _ordinal(n):
    if 10 <= n % 100 <= 20:
        return f"{n}th"
    return f"{n}{ {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th') }"


def _schedule_label(label, sd):
    if label in ("Monthly", "Quarterly"):
        days = Counter(d.day for d in sd[-6:])
        return _ordinal(sorted(days.items(), key=lambda kv: (-kv[1], kv[0]))[0][0])
    return sd[-1].strftime("%a")


def _iso(ts):
    return ts.strftime("%Y-%m-%d") if ts is not None else None


def _series_row(pan, folio, isin, sid, s, dates, amts, units, today_ts):
    label, cycle, step, grace = _CADENCES[s["ci"]]
    idx = s["idx"]
    sd = [dates[i] for i in idx]
    first, last = sd[0], sd[-1]
    last_amount = float(amts[idx[-1]])

    nxt = last + step
    overdue = int((today_ts - nxt).days)
    missed_now = 0 if overdue <= grace else int((overdue - grace) // cycle) + 1
    if missed_now == 0:
        status = "Active"
    elif missed_now < SIP_LAPSE_CYCLES:
        status = "Missed"
    else:
        status = "Lapsed"

    window = today_ts - pd.Timedelta(days=365)
    past = 0
    for a, b in zip(sd, sd[1:]):
        gap = (b - a).days
        if b >= window and gap > 1.5 * cycle:
            past += max(int(round(gap / cycle)) - 1, 0)
    missed = past + (missed_now if status == "Missed" else 0)

    history = []
    for i in idx[::-1][:SIP_HISTORY_LIMIT]:
        u = float(units[i])
        history.append({
            "date": _iso(dates[i]),
            "amount": _num(amts[i], 2),
            "units": _num(u),
            "nav": _num(float(amts[i]) / u, 4) if u > 0 else None,
        })

    return {
        "pan": pan, "folio_no": folio, "isin": isin, "sid": sid,
        "cadence": label, "schedule": _schedule_label(label, sd), "status": status,
        "instalments": len(idx),
        "first_date": _iso(first), "last_date": _iso(last),
        "next_due": _iso(nxt) if status != "Lapsed" else None,
        "lapsed_since": _iso(nxt) if status == "Lapsed" else None,
        "overdue_days": overdue,
        "last_amount": _num(last_amount, 2),
        "monthly_equiv": _num(last_amount * 30.4375 / cycle, 2),
        "total_invested": _num(sum(float(amts[i]) for i in idx), 2),
        "missed_12m": missed,
        "history": history,
    }


_SIP_CACHE = {"ts": 0.0, "payload": None}


def build_sip_rows(sb, pans=None):
    today = datetime.now(IST).date()
    today_ts = pd.Timestamp(today)

    def _sip_query():
        q = (sb.table("rta_transactions")
             .select("pan,folio_no,isin,traddate,units,amount,transaction_type,purchase_mode,txn_id")
             .eq("txn_code", "P"))
        if pans:
            q = q.in_("pan", pans)
        return q.order("txn_id")

    txns = _fetch_all(_sip_query)
    if not txns:
        return [], today

    df = pd.DataFrame(txns)
    df["traddate"] = pd.to_datetime(df["traddate"], errors="coerce").dt.normalize()
    for col in ("units", "amount"):
        df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0).abs()
    df = df.dropna(subset=["traddate", "pan", "folio_no", "isin"])
    df = df[df["amount"] > 0]

    tag = (df["transaction_type"].fillna("") + " " + df["purchase_mode"].fillna("")).str.upper()
    df = df[~tag.str.contains("|".join(NON_SIP_KEYWORDS), regex=True)]
    if df.empty:
        return [], today

    found = []
    for (pan, folio, isin), g in df.groupby(["pan", "folio_no", "isin"], sort=False):
        if len(g) < SIP_MIN_ANY:
            continue
        g = (g.groupby("traddate", as_index=False)
               .agg(amount=("amount", "sum"), units=("units", "sum"))
               .sort_values("traddate"))
        dates = list(g["traddate"])
        amts = g["amount"].astype(float).tolist()
        units = g["units"].astype(float).tolist()
        for sid, s in enumerate(_detect_series(dates, amts)):
            found.append(_series_row(pan, folio, isin, sid, s, dates, amts, units, today_ts))
    if not found:
        return [], today

    funds = {}
    for chunk in _chunks(sorted({r["isin"] for r in found}), IN_CHUNK):
        for f in _load_funds(sb, chunk):
            funds[f["isin"]] = f
    clients = _load_clients(sb, sorted({str(r["pan"]).strip().upper() for r in found}))

    for row in found:
        client = clients.get(str(row["pan"]).strip().upper())
        row.update({
            "fund_label": _fund_label(funds.get(row["isin"], {})) or row["isin"],
            "client_name": (client or {}).get("name") or f"Not in admin_clients ({row['pan']})",
            "family_name": (client or {}).get("family_name"),
            "can": (client or {}).get("mfu_can"),
            "mapped": client is not None,
        })
    return found, today


@decision_bp.get("/decision/sip-details")
@admin_required
def sip_details():
    try:
        fresh = request.args.get("refresh") == "1"
        age = time.time() - _SIP_CACHE["ts"]
        if fresh or _SIP_CACHE["payload"] is None or age > SIP_CACHE_SECONDS:
            rows, today = build_sip_rows(get_supabase())
            _SIP_CACHE["payload"] = {"as_of": today.isoformat(), "rows": rows}
            _SIP_CACHE["ts"] = time.time()
        return jsonify(_SIP_CACHE["payload"])
    except Exception:
        log.exception("sip_details failed")
        return jsonify({"error": "Could not build SIP details"}), 500

# ---------------------------------------------------------------- Tax-gain harvesting
LTCG_EXEMPTION = 125000.0          # tax-free long-term gain per PAN per financial year
TAX_CACHE_SECONDS = 300
_EQUITY_LIKE = {"equity", "alternative strategies"}
_EQUITY_ALLOCATION = {"india fund balanced allocation", "india fund aggressive allocation"}


def _lt_months(group, category):
    """Months a unit must be held (strictly beyond) to be long term. None = not covered."""
    g = str(group or "").strip().lower()
    c = str(category or "").strip().lower()
    if g in _EQUITY_LIKE:
        return 12
    if g == "allocation":
        return 12 if c in _EQUITY_ALLOCATION else 24
    if g == "real assets":
        return 24
    return None


def _fy_end_year(ts):
    return ts.year + 1 if ts.month > 3 else ts.year


def _allocate(holdings, capacity):
    """Fill `capacity` of long-term gain, selling FIFO (oldest units first) within each holding."""
    for h in holdings:
        h["sg_units"] = h["sg_value"] = h["sg_gain"] = 0.0
    remaining = capacity
    ranked = sorted(
        (h for h in holdings if h["lt_gain"] > 0 and h["lt_value"] > 0),
        key=lambda h: h["lt_gain"] / h["lt_value"], reverse=True)
    for h in ranked:
        if remaining <= 1e-6:
            break
        cum_gain = units = value = 0.0
        for u, buy_nav in h["_lots"]:
            per_unit = h["nav"] - buy_nav
            lot_gain = u * per_unit
            if cum_gain + lot_gain <= remaining + 1e-9:
                cum_gain += lot_gain
                units += u
                value += u * h["nav"]
            else:
                if per_unit > 0:
                    x = max(0.0, min((remaining - cum_gain) / per_unit, u))
                    cum_gain += x * per_unit
                    units += x
                    value += x * h["nav"]
                break
        if units > 0 and cum_gain > 0:
            h["sg_units"], h["sg_value"], h["sg_gain"] = units, value, cum_gain
            remaining -= cum_gain
    return capacity - remaining


def build_tax_rows(base, fy_end, today):
    today_ts = pd.Timestamp(today)
    funds, navs, clients = base["funds"], base["navs"], base["clients"]
    months_of = {isin: _lt_months(f.get("global_broad_category_group"), f.get("morningstar_category"))
                 for isin, f in funds.items()}

    def label(isin):
        return _fund_label(funds.get(isin, {})) or isin

    per = {}

    def slot(pan):
        return per.setdefault(pan, {"st": 0.0, "lt": 0.0, "realized": [], "holdings": []})

    rz = base["realized"]
    if rz is not None and not rz.empty:
        start = pd.Timestamp(year=fy_end - 1, month=4, day=1)
        stop = pd.Timestamp(year=fy_end, month=3, day=31)
        for r in rz[(rz["sell_date"] >= start) & (rz["sell_date"] <= stop)].itertuples():
            m = months_of.get(r.isin)
            if m is None:
                continue
            is_lt = r.sell_date > r.buy_date + pd.DateOffset(months=m)
            gl = float(r.gain_loss)
            s = slot(r.pan)
            s["lt" if is_lt else "st"] += gl
            s["realized"].append({
                "sell_date": r.sell_date.strftime("%Y-%m-%d"),
                "buy_date": r.buy_date.strftime("%Y-%m-%d"),
                "fund": label(r.isin), "folio_no": r.folio_no,
                "units": _num(r.units), "term": "LT" if is_lt else "ST",
                "cost": _num(r.cost, 2), "proceeds": _num(r.proceeds, 2), "gain": _num(gl, 2),
            })

    ol = base["open"]
    if ol is not None and not ol.empty:
        for (pan, folio, isin), g in ol.groupby(["pan", "folio_no", "isin"], sort=False):
            m = months_of.get(isin)
            nav = navs.get(isin)
            if m is None or nav is None:
                continue
            n = nav["nav"]
            lots, lt_u, lt_c, lt_v, st_u, st_c, st_v = [], 0.0, 0.0, 0.0, 0.0, 0.0, 0.0
            for r in g.sort_values("buy_date").itertuples():
                u, bn = float(r.units_remaining), float(r.buy_nav)
                if today_ts > r.buy_date + pd.DateOffset(months=m):
                    lots.append((u, bn))
                    lt_u += u; lt_c += u * bn; lt_v += u * n
                else:
                    st_u += u; st_c += u * bn; st_v += u * n
            if lt_u <= 0:
                continue
            slot(pan)["holdings"].append({
                "folio_no": folio, "isin": isin, "fund": label(isin),
                "exit_load": funds.get(isin, {}).get("exit_load"),
                "nav": n, "nav_date": nav["nav_date"], "term_months": m,
                "lt_units": lt_u, "lt_value": lt_v, "lt_gain": lt_v - lt_c,
                "st_units": st_u, "st_gain": st_v - st_c, "_lots": lots,
            })

    rows = []
    for pan, s in per.items():
        if not s["realized"] and not s["holdings"]:
            continue
        st, lt = s["st"], s["lt"]
        st_after, lt_after, setoff = st, lt, 0.0
        if st < 0 and lt > 0:                       # short-term loss against long-term gain
            setoff = min(-st, lt)
            lt_after, st_after = lt - setoff, st + setoff
        taxable_before = max(lt_after, 0.0)
        ex_used = min(LTCG_EXEMPTION, taxable_before)
        taxable_lt = taxable_before - ex_used
        taxable_st = max(st_after, 0.0)
        effective = lt_after + min(st_after, 0.0)   # losses still available to absorb new LT gains
        room = max(0.0, LTCG_EXEMPTION - effective)

        holdings = s["holdings"]
        _allocate(holdings, room)
        lt_avail = sum(h["lt_gain"] for h in holdings if h["lt_gain"] > 0)
        sugg_value = sum(h["sg_value"] for h in holdings)
        sugg_gain = sum(h["sg_gain"] for h in holdings)

        client = clients.get(str(pan).strip().upper())
        rows.append({
            "pan": pan,
            "client_name": (client or {}).get("name") or f"Not in admin_clients ({pan})",
            "family_name": (client or {}).get("family_name"),
            "can": (client or {}).get("mfu_can"),
            "mapped": client is not None,
            "st_net": _num(st, 2), "lt_net": _num(lt, 2), "setoff": _num(setoff, 2),
            "lt_after": _num(lt_after, 2), "ex_used": _num(ex_used, 2),
            "taxable_lt": _num(taxable_lt, 2), "taxable_st": _num(taxable_st, 2),
            "room": _num(room, 2), "lt_avail": _num(lt_avail, 2),
            "sugg_value": _num(sugg_value, 2), "sugg_gain": _num(sugg_gain, 2),
            "holdings": [{
                "fund": h["fund"], "folio_no": h["folio_no"], "isin": h["isin"],
                "exit_load": h["exit_load"], "nav": _num(h["nav"]), "term_months": h["term_months"],
                "lt_units": _num(h["lt_units"]), "lt_value": _num(h["lt_value"], 2), "lt_gain": _num(h["lt_gain"], 2),
                "sg_units": _num(h["sg_units"]), "sg_value": _num(h["sg_value"], 2), "sg_gain": _num(h["sg_gain"], 2),
            } for h in sorted(holdings, key=lambda x: -x["lt_gain"])],
            "realized": sorted(s["realized"], key=lambda x: x["sell_date"], reverse=True)[:300],
        })
    rows.sort(key=lambda r: (r["client_name"] or "").lower())
    return rows


_TAX_CACHE = {"ts": 0.0, "base": None}


def _load_tax_funds(sb, isins):
    out = {}
    for chunk in _chunks(isins, IN_CHUNK):
        rows = sb.table("fund_details").select(
            "isin,fund_name,purchase_mode,option,global_broad_category_group,morningstar_category,exit_load"
        ).in_("isin", chunk).execute().data or []
        for f in rows:
            out[f["isin"]] = f
    return out


def _load_latest_nav_bulk(sb, isins):
    """Latest NAV per ISIN, fetched in bulk from the most recent days of amfi_nav."""
    top = (sb.table("amfi_nav").select("nav_date").order("nav_date", desc=True).limit(1).execute().data or [])
    if not top:
        return {}
    since = (pd.Timestamp(top[0]["nav_date"]) - pd.Timedelta(days=10)).strftime("%Y-%m-%d")
    navs = {}
    for chunk in _chunks(isins, 100):
        rows = _fetch_all(lambda c=chunk: sb.table("amfi_nav").select("isin,nav,nav_date")
                          .in_("isin", c).gte("nav_date", since).order("isin").order("nav_date"))
        for r in rows:
            if r.get("nav") is None:
                continue
            cur = navs.get(r["isin"])
            if cur is None or r["nav_date"] > cur["nav_date"]:
                navs[r["isin"]] = {"nav": float(r["nav"]), "nav_date": r["nav_date"]}
    return navs


def _norm_arn(v):
    """'ARN-108842' / ' 108842 ' -> '108842'; blanks -> None; 'DIRECT' stays 'DIRECT'."""
    if v is None:
        return None
    s = str(v).strip().upper()
    if s in ("", "NAN", "NONE", "NULL", "-", "NA", "N/A"):
        return None
    s = re.sub(r"^ARN[\s\-_:]*", "", s)
    return s or None


_BROKER_COL_RE = re.compile(r"brok|distributor|(^|_)(arn|euin)(_|$)", re.I)
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_BROKER_COL = {"probed": False, "col": None}


def _detect_broker_column(sb):
    """Broker-code column on rta_transactions: RTA_BROKER_COLUMN, else 'brokcode', else a name that looks like one."""
    if _BROKER_COL["probed"]:
        return _BROKER_COL["col"]
    forced = (os.environ.get("RTA_BROKER_COLUMN") or "").strip()
    if forced:
        _BROKER_COL.update(probed=True, col=forced if _IDENT_RE.match(forced) else None)
        return _BROKER_COL["col"]
    try:
        rows = sb.table("rta_transactions").select("*").limit(1).execute().data or []
    except Exception:
        return None
    if not rows:
        return None
    keys = [k for k in rows[0].keys() if _IDENT_RE.match(k)]
    col = "brokcode" if "brokcode" in keys else next((k for k in keys if _BROKER_COL_RE.search(k)), None)
    _BROKER_COL.update(probed=True, col=col)
    return col


def _latest_broker_by(df, bcol, keys):
    """Broker code of the most recent purchase, per `keys` (list of column names)."""
    d = df[df["txn_code"].astype(str).str.strip().str.upper() == "P"].copy()
    d["_b"] = d[bcol].map(_norm_arn).fillna("NONE")     # a purchase with no code is itself a signal
    d["_t"] = pd.to_datetime(d["traddate"], errors="coerce")
    return d.sort_values("_t").groupby(keys)["_b"].last()


def _txn_activity(df):
    """Per-PAN activity from purchases (txn_code P) and redemptions (R); every other code is ignored."""
    t = df.copy()
    t["_pan"] = t["pan"].astype(str).str.strip().str.upper()
    t["_t"] = pd.to_datetime(t["traddate"], errors="coerce")
    code = t["txn_code"].astype(str).str.strip().str.upper()
    v = t[code.isin(["P", "R"]) & t["_t"].notna()].copy()
    if v.empty:
        return {}, {}
    buy = code[v.index] == "P"
    sell = code[v.index] == "R"
    g = v.groupby("_pan")["_t"]
    first, last, cnt = g.min(), g.max(), g.size()
    last_buy = v[buy].groupby("_pan")["_t"].max()
    last_sell = v[sell].groupby("_pan")["_t"].max()
    stats = {}
    for pan in last.index:
        stats[pan] = {
            "first": first[pan], "last": last[pan], "count": int(cnt[pan]),
            "last_buy": last_buy.get(pan), "last_sell": last_sell.get(pan),
        }
    v["_ym"] = v["_t"].dt.strftime("%Y-%m")
    v["_a"] = v["amount"].abs()
    flows = {}
    for (pan, ym), a in v[buy].groupby(["_pan", "_ym"])["_a"].sum().items():
        flows.setdefault(pan, {}).setdefault(ym, [0.0, 0.0])[0] += float(a)
    for (pan, ym), a in v[sell].groupby(["_pan", "_ym"])["_a"].sum().items():
        flows.setdefault(pan, {}).setdefault(ym, [0.0, 0.0])[1] += float(a)
    return stats, flows


def _load_tax_base(sb):
    base = {"open": pd.DataFrame(), "realized": pd.DataFrame(), "funds": {}, "navs": {},
            "clients": {}, "fy_list": [], "brokers": {}, "broker_col": None,
            "activity": {}, "flows": {}}
    bcol = _detect_broker_column(sb)
    if bcol in TXN_COLS.split(","):
        bcol = None
    cols = TXN_COLS + (f",{bcol}" if bcol else "")
    txns = _fetch_all(lambda: sb.table("rta_transactions").select(cols).order("txn_id"))
    if not txns:
        return base
    df = pd.DataFrame(txns)
    for col in ("units", "amount", "purprice"):
        df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0)
    df = _pr_only(df)
    if df.empty:
        return base
    if bcol and bcol in df.columns:
        base["broker_col"] = bcol
        try:
            last = _latest_broker_by(df, bcol, ["pan", "isin"])
            base["brokers"] = {k: v for k, v in last.items()}
        except Exception:
            log.exception("broker map failed")
    try:
        base["activity"], base["flows"] = _txn_activity(df)
    except Exception:
        log.exception("activity stats failed")
    open_lots, realized = run_fifo(df[TXN_COLS.split(",")])

    isins, pans = set(), set()
    for frame in (open_lots, realized):
        if not frame.empty:
            isins.update(frame["isin"].dropna().unique())
            pans.update(str(p).strip().upper() for p in frame["pan"].dropna().unique())
    isins = sorted(isins)
    base["funds"] = _load_tax_funds(sb, isins)
    if not open_lots.empty:
        open_lots = open_lots.copy()
        open_lots["buy_date"] = pd.to_datetime(open_lots["buy_date"])
        base["navs"] = _load_latest_nav_bulk(sb, sorted(open_lots["isin"].dropna().unique().tolist()))
    if not realized.empty:
        realized = realized.copy()
        realized["buy_date"] = pd.to_datetime(realized["buy_date"])
        realized["sell_date"] = pd.to_datetime(realized["sell_date"])
        base["fy_list"] = sorted({_fy_end_year(d) for d in realized["sell_date"].dropna()})
    base["open"], base["realized"] = open_lots, realized
    base["clients"] = _load_clients(sb, sorted(pans))
    return base


def _get_tax_base(fresh=False):
    """FIFO lots, realized gains, NAVs, fund meta and clients; shared by several tools."""
    if fresh or _TAX_CACHE["base"] is None or time.time() - _TAX_CACHE["ts"] > TAX_CACHE_SECONDS:
        _TAX_CACHE["base"] = _load_tax_base(get_supabase())
        _TAX_CACHE["ts"] = time.time()
    return _TAX_CACHE["base"]


@decision_bp.get("/decision/tax-harvest")
@admin_required
def tax_harvest():
    try:
        today = datetime.now(IST).date()
        current_fy = _fy_end_year(pd.Timestamp(today))
        try:
            fy = int(request.args.get("fy") or current_fy)
        except ValueError:
            return jsonify({"error": "Invalid financial year"}), 400
        if not 2000 <= fy <= 2100:
            return jsonify({"error": "Invalid financial year"}), 400

        base = _get_tax_base(request.args.get("refresh") == "1")

        years = sorted(set(base["fy_list"]) | {current_fy}, reverse=True)
        return jsonify({
            "as_of": today.isoformat(),
            "fy": fy,
            "exemption": LTCG_EXEMPTION,
            "fys": [{"value": y, "label": f"FY{y % 100:02d} (Apr {y - 1} \u2013 Mar {y})"} for y in years],
            "rows": build_tax_rows(base, fy, today),
        })
    except Exception:
        log.exception("tax_harvest failed")
        return jsonify({"error": "Could not build the tax-harvesting view"}), 500


# ---------------------------------------------------------------- Concentration alerts
MAPPER_COLS = (
    "isin,fund_name,purchase_mode,option,global_broad_category_group,morningstar_category,benchmark,amc,manager_name,"
    "risk_level,fund_size_cr,fund_size_date,asset_alloc_equity,asset_alloc_bond,asset_alloc_cash,"
    "asset_alloc_commodity,asset_alloc_other,large_cap,mid_cap,small_cap,micro_cap,cq_aaa,cq_aa,cq_a,"
    "cq_bbb,cq_bb,cq_b"
)


def _load_mapper(sb, isins):
    """isin_mapper rows keyed by ISIN (newest fund_size_date wins when an ISIN has several rows)."""
    out = {}
    for chunk in _chunks(isins, IN_CHUNK):
        rows = sb.table("isin_mapper").select(MAPPER_COLS).in_("isin", chunk).execute().data or []
        for r in rows:
            cur = out.get(r["isin"])
            if cur is None or str(r.get("fund_size_date") or "") > str(cur.get("fund_size_date") or ""):
                out[r["isin"]] = r
    return out


def _flt(x):
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    return None if f != f else round(f, 4)



_PLAN_WORDS = re.compile(
    r"\b(direct|regular|plan|growth|idcw|dividend|payout|reinvestment|reinvest|option|bonus|weekly|"
    r"monthly|daily|quarterly|fortnightly|institutional|retail)\b", re.I)


def _scheme_key(amc, name):
    """Same scheme across plans/options: AMC + fund name with plan and option words removed."""
    if not name:
        return None
    s = re.sub(r"[^a-z0-9]+", " ", _PLAN_WORDS.sub(" ", str(name)).lower()).strip()
    return f"{str(amc or '').strip().lower()}|{s}" if s else None


def _fund_meta(isin, m, fd):
    src_row = m or fd or {}
    low = [_flt((m or {}).get(k)) for k in ("cq_bbb", "cq_bb", "cq_b")]
    has_cq = any(v is not None for v in low)
    return {
        "fund": _fund_label(src_row) or isin,
        "amc": (m or {}).get("amc"),
        "grp": (m or {}).get("global_broad_category_group") or (fd or {}).get("global_broad_category_group"),
        "cat": (m or {}).get("morningstar_category") or (fd or {}).get("morningstar_category"),
        "risk": (m or {}).get("risk_level"),
        "size": _flt((m or {}).get("fund_size_cr")),
        "eq": _flt((m or {}).get("asset_alloc_equity")), "bd": _flt((m or {}).get("asset_alloc_bond")),
        "cash": _flt((m or {}).get("asset_alloc_cash")), "comm": _flt((m or {}).get("asset_alloc_commodity")),
        "oth": _flt((m or {}).get("asset_alloc_other")),
        "lc": _flt((m or {}).get("large_cap")), "mc": _flt((m or {}).get("mid_cap")),
        "sc": _flt((m or {}).get("small_cap")), "mi": _flt((m or {}).get("micro_cap")),
        "cq_low": round(sum(v for v in low if v is not None), 4) if has_cq else None,
        "mapped": m is not None,
        "bench": (m or {}).get("benchmark"), "mgr": (m or {}).get("manager_name"),
        "mode": (src_row or {}).get("purchase_mode"), "opt": (src_row or {}).get("option"),
        "sname": (src_row or {}).get("fund_name"),
        "scheme": _scheme_key((m or {}).get("amc"), (src_row or {}).get("fund_name")),
    }


def _holdings_payload(fresh=False):
    """Per-client current holdings (value and folio count per fund) plus fund metadata."""
    base = _get_tax_base(fresh)
    ol, navs, fd_all, clients = base["open"], base["navs"], base["funds"], base["clients"]
    brokers = base.get("brokers") or {}
    if ol is None or ol.empty:
        return {"as_of": None, "clients": [], "funds": {}, "unmapped": 0, "unpriced": 0,
                "default_arn": "", "broker_col": None}

    agg = ol.groupby(["pan", "isin"], sort=False).agg(
        units=("units_remaining", "sum"), folios=("folio_no", "nunique"))
    by_pan, unpriced, used = {}, 0, set()
    for (pan, isin), u, fo in zip(agg.index, agg["units"], agg["folios"]):
        nav = navs.get(isin)
        if nav is None:
            unpriced += 1
            continue
        v = float(u) * nav["nav"]
        if v > 0:
            by_pan.setdefault(pan, []).append([isin, round(v, 2), int(fo), brokers.get((pan, isin))])
            used.add(isin)

    mapper = _load_mapper(get_supabase(), sorted(used))
    funds = {i: _fund_meta(i, mapper.get(i), fd_all.get(i)) for i in used}
    out = []
    for pan, hold in by_pan.items():
        c = clients.get(str(pan).strip().upper()) or {}
        out.append({
            "pan": pan,
            "client_name": c.get("name") or f"Not in admin_clients ({pan})",
            "family_name": c.get("family_name"),
            "can": c.get("mfu_can"),
            "holdings": hold,
        })
    out.sort(key=lambda r: r["client_name"].lower())
    env_arn = ",".join(a for a in (_norm_arn(x) for x in (os.environ.get("FIRM_ARN") or "").split(",")) if a)
    if env_arn:
        default_arn = env_arn
    else:
        cnt = Counter()
        for hold in by_pan.values():
            for row in hold:
                if row[3] and row[3] not in ("DIRECT", "NONE"):
                    cnt[row[3]] += row[1]
        default_arn = cnt.most_common(1)[0][0] if cnt else ""
    nav_dates = [navs[i]["nav_date"] for i in used if i in navs]
    return {
        "as_of": max(nav_dates) if nav_dates else None,
        "clients": out, "funds": funds,
        "unmapped": sum(1 for f in funds.values() if not f["mapped"]),
        "unpriced": unpriced,
        "default_arn": default_arn, "broker_col": base.get("broker_col"),
    }


@decision_bp.get("/decision/concentration")
@admin_required
def concentration():
    try:
        return jsonify(_holdings_payload(request.args.get("refresh") == "1"))
    except Exception:
        log.exception("concentration failed")
        return jsonify({"error": "Could not build the concentration view"}), 500


@decision_bp.get("/decision/plan-broker")
@admin_required
def plan_broker():
    try:
        return jsonify(_holdings_payload(request.args.get("refresh") == "1"))
    except Exception:
        log.exception("plan_broker failed")
        return jsonify({"error": "Could not build the plan and broker view"}), 500


@decision_bp.get("/decision/overlap")
@admin_required
def overlap():
    try:
        return jsonify(_holdings_payload(request.args.get("refresh") == "1"))
    except Exception:
        log.exception("overlap failed")
        return jsonify({"error": "Could not build the overlap view"}), 500


# ---------------------------------------------------------------- Dormant clients
def _iso(ts):
    return None if ts is None or pd.isna(ts) else pd.Timestamp(ts).strftime("%Y-%m-%d")


def _dormant_payload(fresh=False):
    base = _get_tax_base(fresh)
    sb = get_supabase()
    today = datetime.now(IST).date()
    act, flows = base.get("activity") or {}, base.get("flows") or {}
    ol, navs, funds = base["open"], base["navs"], base["funds"]

    hold, open_isins, unpriced = {}, {}, 0
    if ol is not None and not ol.empty:
        for pan, isin, u, bn in zip(ol["pan"], ol["isin"], ol["units_remaining"], ol["buy_nav"]):
            p = str(pan).strip().upper()
            open_isins.setdefault(p, set()).add(isin)
            nav = navs.get(isin)
            if nav is None:
                unpriced += 1
                continue
            slot = hold.setdefault(p, {}).setdefault(isin, [0.0, 0.0])
            slot[0] += float(u) * nav["nav"]
            slot[1] += float(u) * float(bn)

    rows = _fetch_all(lambda: sb.table("admin_clients").select(
        "name,family_name,user_type,pan,mfu_can").order("pan"))
    entities, seen = [], set()
    for r in rows:
        if (r.get("user_type") or "").strip().lower() in ("family", "dummy"):
            continue
        pans = [p.strip().upper() for p in (r.get("pan") or "").split(",") if p.strip()]
        if not pans:
            continue
        seen.update(pans)
        entities.append({"name": r.get("name") or pans[0], "family_name": r.get("family_name"),
                         "can": r.get("mfu_can"), "pans": pans})
    for p in sorted((set(hold) | set(act) | set(open_isins)) - seen):
        entities.append({"name": f"Not in admin_clients ({p})", "family_name": None, "can": None, "pans": [p]})

    cutoff = (pd.Timestamp(today) - pd.DateOffset(months=60)).strftime("%Y-%m")
    out, names = [], {}
    for e in entities:
        stats = [act[p] for p in e["pans"] if p in act]

        def latest(key):
            vals = [s[key] for s in stats if s.get(key) is not None and not pd.isna(s[key])]
            return max(vals) if vals else None
        first_vals = [s["first"] for s in stats]
        h = {}
        for p in e["pans"]:
            for isin, (val, cost) in (hold.get(p) or {}).items():
                slot = h.setdefault(isin, [0.0, 0.0])
                slot[0] += val
                slot[1] += cost
        n_open = len(set().union(*[open_isins.get(p, set()) for p in e["pans"]]))
        fl = {}
        for p in e["pans"]:
            for ym, (b, s) in (flows.get(p) or {}).items():
                if ym >= cutoff:
                    slot = fl.setdefault(ym, [0.0, 0.0])
                    slot[0] += b
                    slot[1] += s
        for isin in h:
            names.setdefault(isin, _fund_label(funds.get(isin, {})) or isin)
        out.append({
            "pan": e["pans"][0], "pans": e["pans"], "client_name": e["name"],
            "family_name": e["family_name"], "can": e["can"],
            "first_txn": _iso(min(first_vals)) if first_vals else None,
            "last_txn": _iso(latest("last")), "last_buy": _iso(latest("last_buy")),
            "last_sell": _iso(latest("last_sell")),
            "txn_count": sum(s["count"] for s in stats),
            "n_open": n_open,
            "value": round(sum(v[0] for v in h.values()), 2),
            "invested": round(sum(v[1] for v in h.values()), 2),
            "holdings": [[i, round(v[0], 2), round(v[1], 2)] for i, v in h.items()],
            "flows": [[ym] + [round(x, 2) for x in fl[ym]] for ym in sorted(fl)],
        })
    out.sort(key=lambda r: r["client_name"].lower())
    return {"as_of": today.isoformat(), "clients": out, "names": names, "unpriced": unpriced}


@decision_bp.get("/decision/dormant")
@admin_required
def dormant():
    try:
        return jsonify(_dormant_payload(request.args.get("refresh") == "1"))
    except Exception:
        log.exception("dormant failed")
        return jsonify({"error": "Could not build the dormant clients view"}), 500


# ---------------------------------------------------------------- Client 360
_PAN_RE = re.compile(r"^[A-Za-z0-9]{6,15}$")


def _xirr(cfs):
    cfs = [(pd.Timestamp(d), float(a)) for d, a in cfs if a]
    if len(cfs) < 2 or not (any(a > 0 for _, a in cfs) and any(a < 0 for _, a in cfs)):
        return None
    t0 = min(d for d, _ in cfs)
    if (max(d for d, _ in cfs) - t0).days < 90:
        return None

    def f(r):
        return sum(a / (1 + r) ** ((d - t0).days / 365.0) for d, a in cfs)

    lo, hi = -0.99, 10.0
    flo, fhi = f(lo), f(hi)
    if flo * fhi > 0:
        return None
    for _ in range(100):
        mid = (lo + hi) / 2
        fm = f(mid)
        if flo * fm <= 0:
            hi = mid
        else:
            lo, flo = mid, fm
    return (lo + hi) / 2


def _lot_pieces(open_lots, realized):
    """Every lot the FIFO engine knows: isin, buy date, sell date (NaT while held), units, cost, proceeds."""
    rows = []
    if open_lots is not None and not open_lots.empty:
        for r in open_lots.itertuples():
            u, bn = float(r.units_remaining), float(r.buy_nav)
            rows.append((r.isin, r.buy_date, pd.NaT, u, u * bn, 0.0))
    if realized is not None and not realized.empty:
        for r in realized.itertuples():
            rows.append((r.isin, r.buy_date, r.sell_date, float(r.units), float(r.cost), float(r.proceeds)))
    return pd.DataFrame(rows, columns=["isin", "buy", "sell", "units", "cost", "proceeds"])


def _piece_flows(p):
    """Cash flows of lots: cost out on the buy date, proceeds in on the sell date."""
    cfs = list(zip(p["buy"], -p["cost"]))
    s = p[p["sell"].notna()]
    return cfs + list(zip(s["sell"], s["proceeds"]))


def _value_timeline(sb, pieces, today_ts):
    """Month-end value of the lots held then (units x NAV) against the cost of those lots.

    Units and cost come from the FIFO lots, so the last point matches the holdings table. NAV comes from
    amfi_nav (within 10 days of the month end); where it is missing the latest price seen on a lot's buy or
    sell is used instead and the month is flagged as estimated."""
    import bisect
    if pieces.empty:
        return [], {}
    months = pd.period_range(pieces["buy"].min().to_period("M"), today_ts.to_period("M"), freq="M")[-121:]
    ends = [min(p.to_timestamp(how="end").normalize(), today_ts) for p in months]
    isins = sorted(pieces["isin"].unique())

    dates = sorted({(e - pd.Timedelta(days=k)).strftime("%Y-%m-%d") for e in ends[:-1] for k in range(8)})
    hist = {}
    for ichunk in _chunks(isins, 20):
        for dchunk in _chunks(dates, 100):
            rows = _fetch_all(lambda ic=ichunk, dc=dchunk: sb.table("amfi_nav").select("isin,nav,nav_date")
                              .in_("isin", ic).in_("nav_date", dc).order("isin").order("nav_date"))
            for r in rows:
                if r.get("nav") is not None:
                    hist.setdefault(r["isin"], []).append((str(r["nav_date"])[:10], float(r["nav"])))
    for k in hist:
        hist[k].sort()

    per = {}
    for isin, g in pieces.groupby("isin"):
        g = g[g["units"] > 0]
        px = [(b, c / u) for b, u, c in zip(g["buy"], g["units"], g["cost"])]
        px += [(s, p / u) for s, u, p in zip(g["sell"], g["units"], g["proceeds"]) if pd.notna(s)]
        px.sort(key=lambda x: x[0])
        per[isin] = (g["buy"].values.astype("datetime64[ns]"), g["sell"].values.astype("datetime64[ns]"),
                     g["units"].values.astype(float), g["cost"].values.astype(float),
                     np.array([x[0] for x in px], dtype="datetime64[ns]"), [x[1] for x in px])

    out, est_months = [], 0
    for e in ends:
        e64 = np.datetime64(e)
        val = cost = est_val = 0.0
        for isin, (buy, sell, units, costs, px_d, px_v) in per.items():
            held = (buy <= e64) & (np.isnat(sell) | (sell > e64))
            u = float(units[held].sum())
            if u <= 1e-6:
                continue
            cost += float(costs[held].sum())
            nav, used_est = None, False
            if isin in hist:
                ds = [d for d, _ in hist[isin]]
                j = bisect.bisect_right(ds, e.strftime("%Y-%m-%d")) - 1
                if j >= 0 and (e - pd.Timestamp(ds[j])).days <= 10:
                    nav = hist[isin][j][1]
            if nav is None:
                k = int(np.searchsorted(px_d, e64, side="right")) - 1
                nav = px_v[k] if k >= 0 else None
                used_est = nav is not None
            if nav is None:
                continue
            val += u * nav
            if used_est:
                est_val += u * nav
        share = est_val / val if val > 0 else 0.0
        est_months += 1 if share > 0.5 else 0
        out.append({"m": e.strftime("%Y-%m"), "value": round(val, 2), "invested": round(cost, 2), "est": round(share, 2)})
    return out, {"months": len(out), "estimated_months": est_months, "funds_with_nav_history": len(hist), "funds": len(per)}


def _client360_payload(pans):
    sb = get_supabase()
    today = datetime.now(IST).date()
    today_ts = pd.Timestamp(today)
    bcol = _detect_broker_column(sb)
    if bcol in TXN_COLS.split(","):
        bcol = None
    cols = TXN_COLS + (f",{bcol}" if bcol else "")
    txns = _fetch_all(lambda: sb.table("rta_transactions").select(cols).in_("pan", pans).order("txn_id"))
    if not txns:
        return {"as_of": today.isoformat(), "empty": True}

    df = pd.DataFrame(txns)
    for col in ("units", "amount", "purprice"):
        df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0)
    df = _pr_only(df)
    if df.empty:
        return {"as_of": today.isoformat(), "empty": True}
    open_lots, realized = run_fifo(df[TXN_COLS.split(",")])
    if not open_lots.empty:
        open_lots = open_lots.copy()
        open_lots["buy_date"] = pd.to_datetime(open_lots["buy_date"])
    if not realized.empty:
        realized = realized.copy()
        realized["buy_date"] = pd.to_datetime(realized["buy_date"])
        realized["sell_date"] = pd.to_datetime(realized["sell_date"])

    isins = sorted(set(df["isin"].dropna()))
    fd = _load_tax_funds(sb, isins)
    mapper = _load_mapper(sb, isins)
    meta = {i: _fund_meta(i, mapper.get(i), fd.get(i)) for i in isins}
    open_isins = sorted(open_lots["isin"].dropna().unique().tolist()) if not open_lots.empty else []
    navs = _load_latest_nav_bulk(sb, open_isins) if open_isins else {}
    months_of = {i: _lt_months(m["grp"], m["cat"]) for i, m in meta.items()}
    pieces = _lot_pieces(open_lots, realized)
    bmap = {}
    if bcol and bcol in df.columns:
        try:
            bmap = {k: v for k, v in _latest_broker_by(df, bcol, ["isin"]).items()}
        except Exception:
            log.exception("client360 broker map failed")

    holdings, unpriced = [], set()
    for isin, g in (open_lots.groupby("isin") if not open_lots.empty else []):
        nav = navs.get(isin)
        months = months_of.get(isin)
        lots, units, cost = [], 0.0, 0.0
        for r in g.sort_values("buy_date").itertuples():
            u, bn = float(r.units_remaining), float(r.buy_nav)
            term = None if months is None else ("LT" if today_ts > r.buy_date + pd.DateOffset(months=months) else "ST")
            lots.append([r.buy_date.strftime("%Y-%m-%d"), round(u, 4), round(bn, 4), term])
            units += u
            cost += u * bn
        value = units * nav["nav"] if nav else None
        if value is None:
            unpriced.add(isin)
        x = x_all = None
        if value is not None:
            mine = pieces[pieces["isin"] == isin]
            held = mine[mine["sell"].isna()]
            x = _xirr(list(zip(held["buy"], -held["cost"])) + [(today_ts, value)])
            x_all = _xirr(_piece_flows(mine) + [(today_ts, value)])
        holdings.append({
            "isin": isin, "folios": int(g["folio_no"].nunique()), "units": round(units, 4), "cost": round(cost, 2),
            "value": _num(value, 2), "nav": _num(nav["nav"]) if nav else None,
            "nav_date": nav["nav_date"] if nav else None, "xirr": _num(x, 4), "xirr_all": _num(x_all, 4), "lots": lots,
            "broker": bmap.get(isin),
        })
    priced = [h for h in holdings if h["value"] is not None]
    value = sum(h["value"] for h in priced)
    invested = sum(h["cost"] for h in priced)
    live = pieces[~(pieces["isin"].isin(unpriced) & pieces["sell"].isna())]
    held_px = pieces[pieces["sell"].isna() & ~pieces["isin"].isin(unpriced)]
    port_x_all = _xirr(_piece_flows(live) + ([(today_ts, value)] if value > 0 else []))
    port_x_hold = _xirr(list(zip(held_px["buy"], -held_px["cost"])) + ([(today_ts, value)] if value > 0 else []))

    timeline, timeline_diag = [], {}
    try:
        timeline, timeline_diag = _value_timeline(sb, pieces, today_ts)
        if timeline:
            timeline[-1].update(value=round(value, 2), invested=round(invested, 2), est=0.0)
    except Exception:
        log.exception("client360 timeline failed")

    mb = pieces.assign(_ym=pieces["buy"].dt.strftime("%Y-%m")).groupby("_ym")["cost"].sum()
    sold = pieces[pieces["sell"].notna()]
    ms = sold.assign(_ym=sold["sell"].dt.strftime("%Y-%m")).groupby("_ym")["proceeds"].sum()
    flows = [[ym, round(float(mb.get(ym, 0.0)), 2), round(float(ms.get(ym, 0.0)), 2)] for ym in sorted(set(mb.index) | set(ms.index))]

    fy_sum = {}
    if not realized.empty:
        for r in realized.itertuples():
            m = months_of.get(r.isin)
            key = f"FY{_fy_end_year(r.sell_date) % 100:02d}"
            slot = fy_sum.setdefault(key, {"fy": key, "lt": 0.0, "st": 0.0, "other": 0.0})
            if m is None:
                slot["other"] += float(r.gain_loss)
            elif r.sell_date > r.buy_date + pd.DateOffset(months=m):
                slot["lt"] += float(r.gain_loss)
            else:
                slot["st"] += float(r.gain_loss)
    realized_fy = [{k: (round(v, 2) if k != "fy" else v) for k, v in fy_sum[k].items()} for k in sorted(fy_sum)]

    tax = []
    try:
        mini = {"open": open_lots, "realized": realized, "funds": fd, "navs": navs, "clients": {}, "fy_list": []}
        tax = build_tax_rows(mini, _fy_end_year(today_ts), today)
    except Exception:
        log.exception("client360 tax failed")

    sips = []
    try:
        rows, _ = build_sip_rows(sb, pans)
        keep = ("isin", "folio_no", "fund_label", "cadence", "schedule", "last_amount", "instalments",
                "last_date", "next_due", "lapsed_since", "status", "monthly_equiv")
        sips = [{k: r.get(k) for k in keep} for r in rows]
    except Exception:
        log.exception("client360 sips failed")

    t = df.copy()
    t["tdate"] = pd.to_datetime(t["traddate"], errors="coerce")
    t = t.sort_values(["tdate", "txn_id"], ascending=False).head(500)
    tx = [{
        "date": r.tdate.strftime("%Y-%m-%d") if pd.notna(r.tdate) else None, "isin": r.isin,
        "fund": (meta.get(r.isin) or {}).get("fund") or r.isin, "folio_no": r.folio_no,
        "type": "Purchase" if r.txn_code == "P" else "Redemption", "code": r.txn_code, "units": _num(r.units), "price": _num(r.purprice),
        "amount": _num(r.amount, 2), "pan": r.pan,
        "broker": _norm_arn(getattr(r, bcol, None)) if bcol else None,
    } for r in t.itertuples()]

    act = _txn_activity(df)[0]
    firsts = [s["first"] for s in act.values()]
    lasts = [s["last"] for s in act.values()]
    lbs = [s["last_buy"] for s in act.values() if s.get("last_buy") is not None and not pd.isna(s["last_buy"])]
    lss = [s["last_sell"] for s in act.values() if s.get("last_sell") is not None and not pd.isna(s["last_sell"])]
    return {
        "as_of": today.isoformat(), "empty": False, "pans": pans, "broker_col": bcol,
        "kpi": {"value": round(value, 2), "invested": round(invested, 2), "gain": round(value - invested, 2),
                "ret": _num((value / invested - 1) * 100, 2) if invested > 0 else None,
                "xirr": _num(port_x_hold, 4), "xirr_all": _num(port_x_all, 4), "funds": len(priced),
                "unpriced": len(unpriced)},
        "dates": {"first": _iso(min(firsts)) if firsts else None, "last": _iso(max(lasts)) if lasts else None,
                  "last_buy": _iso(max(lbs)) if lbs else None, "last_sell": _iso(max(lss)) if lss else None},
        "holdings": holdings, "funds": meta, "timeline": timeline, "timeline_diag": timeline_diag, "flows": flows,
        "realized_fy": realized_fy, "tax": tax, "sips": sips, "txns": tx,
    }


@decision_bp.get("/decision/client360/index")
@admin_required
def client360_index():
    try:
        sb = get_supabase()
        rows = _fetch_all(lambda: sb.table("admin_clients").select(_CLIENT_COLS).order("pan"))
        out = []
        for r in rows:
            if (r.get("user_type") or "").strip().lower() in ("family", "dummy"):
                continue
            pans = [p.strip().upper() for p in (r.get("pan") or "").split(",") if p.strip()]
            if pans:
                out.append({"pan": pans[0], "pans": pans, "client_name": r.get("name") or pans[0],
                            "family_name": r.get("family_name"), "can": r.get("mfu_can")})
        out.sort(key=lambda r: r["client_name"].lower())
        return jsonify({"clients": out})
    except Exception:
        log.exception("client360_index failed")
        return jsonify({"error": "Could not load the client list"}), 500


@decision_bp.get("/decision/client360")
@admin_required
def client360():
    pans = [p.strip().upper() for p in (request.args.get("pans") or "").split(",") if p.strip()]
    if not pans or len(pans) > 12 or not all(_PAN_RE.match(p) for p in pans):
        return jsonify({"error": "Provide 1 to 12 valid PANs"}), 400
    try:
        payload = _client360_payload(pans)
    except Exception:
        log.exception("client360 failed")
        return jsonify({"error": "Could not build the client view"}), 500

    try:
        fixed = fixed_income_for_pans(pans)
    except Exception:
        log.exception("client360 fixed income failed")
        fixed = []

    payload["fixed_income"] = fixed
    payload["empty"] = bool(payload.get("empty", True)) and not fixed

    if fixed and not payload.get("holdings"):          # FD/bond-only client: give the page the keys it reads
        for k, v in {
            "holdings": [], "funds": {}, "txns": [], "flows": [], "sips": [], "tax": [],
            "realized_fy": [], "timeline": [], "timeline_diag": {}, "broker_col": False,
            "as_of": date.today().isoformat(),
            "kpi": {"value": 0, "invested": 0, "gain": 0, "ret": None, "xirr": None, "xirr_all": None,
                    "funds": 0, "unpriced": 0},
            "dates": {"first": None, "last": None, "last_buy": None},
        }.items():
            payload.setdefault(k, v)

    return jsonify(payload)

def _to_days(n, unit):
    unit = unit.lower()
    if unit.startswith("day"):
        return float(n)
    if unit.startswith("month"):
        return float(n) * 30.4375
    return float(n) * 365.25

_WORD_NUM = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "eleven": 11, "twelve": 12, "fifteen": 15, "eighteen": 18,
    "twenty": 20, "thirty": 30, "forty-five": 45, "ninety": 90,
}

_DUR_UNIT = r"(day|days|week|weeks|month|months|year|years|yr|yrs)"

# Number + unit after a keyword, e.g. "within 1 year", "before 90 days", "up to 6 months"
_DUR_KEYED = re.compile(
    r"(?:within|before|upto|up\s+to|less\s+than|prior\s+to|for|from\s+the\s+date\s+of\s+allotment\s+(?:upto|up\s+to))\s*"
    r"(\d+(?:\.\d+)?)\s*[- ]?\s*" + _DUR_UNIT + r"\b",
    re.I,
)

# Fallback: any number + unit, e.g. "365 days", "1 year"
_DUR_ANY = re.compile(r"(\d+(?:\.\d+)?)\s*[- ]?\s*" + _DUR_UNIT + r"\b", re.I)

def _parse_exit_load(text):
    """Best-effort reading of free-text exit load into [[days, pct], ...]: pct applies when held fewer than `days`."""
    t = str(text or "").strip()
    out = {"tiers": [], "parsed": True, "note": None}
    if not t:
        return out
    low = t.lower()
    for w, n in _WORD_NUM.items():
        low = re.sub(rf"\b{w}\b", str(n), low)
    if not re.search(r"\d\s*%", low):
        out["parsed"] = bool(re.search(r"\bnil\b|no exit load|not applicable|\bn\.?a\.?\b|none|zero|^-+$|^0$", low))
        return out
    tiers = {}
    for clause in re.split(r"[;\n]|\.\s+|,\s*(?=\d)", low):
        if re.search(r"\d(?:\.\d+)?\s*%\s*(?:of\s*(?:the\s*)?)?units", clause) and re.search(r"without|free|exempt|no exit", clause):
            out["note"] = "Part of the units may be exempt from the load; this is not modelled."
            continue
        clause = re.sub(r"\bnil\b.*$", "", clause)
        pct = re.search(r"(\d+(?:\.\d+)?)\s*%", clause)
        dur = _DUR_KEYED.search(clause) or _DUR_ANY.search(clause)
        if pct and dur:
            p, days = float(pct.group(1)), _to_days(dur.group(1), dur.group(2))
            if p > 0:
                tiers[round(days, 2)] = max(p, tiers.get(round(days, 2), 0.0))
    out["tiers"] = [[d, tiers[d]] for d in sorted(tiers)]
    out["parsed"] = bool(out["tiers"])
    return out


def _switch_fund_info(i, meta, fm, fd):
    m, f = meta[i], fm.get(i, {})
    text = f.get("exit_load") or (fd.get(i) or {}).get("exit_load")
    return {
        "isin": i, "label": f.get("label") or m["fund"], "amc": m["amc"], "grp": m["grp"], "cat": m["cat"], "plan": m["mode"],
        "nav": f.get("nav"), "nav_date": f.get("nav_date"), "exit_text": text, "exit": _parse_exit_load(text),
        "lt_months": _lt_months(m["grp"], m["cat"]), "mapped": m["mapped"],
    }


@decision_bp.get("/decision/switch-plan")
@admin_required
def switch_plan():
    srcs = []
    for x in (request.args.get("src") or "").split(","):
        x = x.strip().upper()
        if x and x not in srcs:
            srcs.append(x)
    dst = (request.args.get("dst") or "").strip().upper()
    if not srcs or not dst:
        return jsonify({"error": "Choose at least one source fund and a destination fund"}), 400
    if len(srcs) > 5:
        return jsonify({"error": "Choose at most 5 source funds"}), 400
    if dst in srcs:
        return jsonify({"error": "The destination fund must differ from the source funds"}), 400
    if any(not ISIN_RE.match(i) for i in srcs + [dst]):
        return jsonify({"error": "Invalid ISIN"}), 400
    try:
        sb = get_supabase()
        isins = srcs + [dst]
        fund_meta, rows, today = build_redemption_rows(sb, isins)
        fd = _load_tax_funds(sb, isins)
        mp = _load_mapper(sb, isins)
        meta = {i: _fund_meta(i, mp.get(i), fd.get(i)) for i in isins}
        fm = {m["isin"]: m for m in fund_meta}

        fy = _fy_end_year(pd.Timestamp(today))
        ytd, ytd_ok = {}, True
        try:
            for r in build_tax_rows(_get_tax_base(False), fy, today):
                ytd[str(r["pan"]).strip().upper()] = {"st": r["st_net"], "lt": r["lt_net"]}
        except Exception:
            ytd_ok = False
            log.exception("switch_plan ytd failed")

        clients = {}
        for r in rows:
            c = clients.setdefault(r["pan"], {
                "pan": r["pan"], "client_name": r["client_name"], "family_name": r["family_name"], "can": r["can"],
                "holdings": [], "dst_value": 0.0, "dst_units": 0.0,
                "ytd": ytd.get(str(r["pan"]).strip().upper(), {"st": 0.0, "lt": 0.0}),
            })
            if r["isin"] == dst:
                c["dst_value"] += (r["all"]["value"] or 0.0)
                c["dst_units"] += (r["all"]["units"] or 0.0)
            else:
                c["holdings"].append({"isin": r["isin"], "folio_no": r["folio_no"],
                                      "lots": [[l["buy_date"], l["units"], l["buy_nav"]] for l in r["lots"]]})
        out = [c for c in clients.values() if c["holdings"]]
        for c in out:
            c["dst_value"], c["dst_units"] = round(c["dst_value"], 2), round(c["dst_units"], 4)
        out.sort(key=lambda c: (c["client_name"] or "").lower())
        return jsonify({
            "as_of": today.isoformat(), "fy": fy, "exemption": LTCG_EXEMPTION, "ytd_ok": ytd_ok,
            "src": [_switch_fund_info(i, meta, fm, fd) for i in srcs],
            "dst": _switch_fund_info(dst, meta, fm, fd), "clients": out,
        })
    except Exception:
        log.exception("switch_plan failed")
        return jsonify({"error": "Could not build the switch plan"}), 500


# ---------------------------------------------------------------- Admin overview
_SIZE_BUCKETS = [("Under \u20B91L", 1e5), ("\u20B91\u20135L", 5e5), ("\u20B95\u201310L", 1e6), ("\u20B910\u201325L", 2.5e6),
                 ("\u20B925\u201350L", 5e6), ("\u20B950L\u20131Cr", 1e7), ("\u20B91\u20135Cr", 5e7), ("Over \u20B95Cr", float("inf"))]


def _top_with_others(d, n):
    items = sorted(d.items(), key=lambda kv: -kv[1])
    out = [[k, round(v, 2)] for k, v in items[:n]]
    rest = sum(v for _, v in items[n:])
    if rest > 0:
        out.append(["Others", round(rest, 2)])
    return out


def _plan_of(m):
    s = str(m.get("mode") or m.get("sname") or "").lower()
    return "Direct" if "direct" in s else ("Regular" if "regular" in s else "Unknown")


def _business_payload(fresh=False):
    """Firm-wide composition of current holdings (value = units x latest NAV), aggregated on the server."""
    d = _holdings_payload(fresh)
    funds, clients = d.get("funds") or {}, d.get("clients") or []
    strat, cat, amc, plan, risk = (defaultdict(float) for _ in range(5))
    asset, cap = defaultdict(float), defaultdict(float)
    fund_tot, fund_clients, ent = defaultdict(float), defaultdict(set), {}
    total, folios, unmapped = 0.0, 0, 0.0

    for c in clients:
        key = c.get("family_name") or c["pan"]
        e = ent.setdefault(key, {"name": c.get("family_name") or c["client_name"], "v": 0.0})
        for isin, v, fo, _brk in c["holdings"]:
            m = funds.get(isin) or {}
            total += v
            folios += fo
            e["v"] += v
            fund_tot[isin] += v
            fund_clients[isin].add(key)
            strat[m.get("grp") or "Other"] += v
            cat[m.get("cat") or "Unmapped"] += v
            amc[m.get("amc") or "Unmapped"] += v
            plan[_plan_of(m)] += v
            risk[m.get("risk") or "Not rated"] += v
            if not m.get("mapped"):
                unmapped += v
            parts = {k: (m.get(k) or 0.0) for k in ("eq", "bd", "cash", "comm", "oth")}
            s = sum(parts.values())
            if s > 0:
                for k, lab in (("eq", "Equity"), ("bd", "Bond"), ("cash", "Cash"), ("comm", "Commodity"), ("oth", "Other")):
                    asset[lab] += v * parts[k] / s
                eqv = v * parts["eq"] / s
                cs = sum((m.get(k) or 0.0) for k in ("lc", "mc", "sc", "mi"))
                if cs > 0 and eqv > 0:
                    for k, lab in (("lc", "Large"), ("mc", "Mid"), ("sc", "Small"), ("mi", "Micro")):
                        cap[lab] += eqv * (m.get(k) or 0.0) / cs
                elif eqv > 0:
                    cap["Not classified"] += eqv
            else:
                asset["No data"] += v

    ents = sorted(ent.values(), key=lambda x: -x["v"])
    n = len(ents)
    size = [[lab, 0, 0.0] for lab, _ in _SIZE_BUCKETS]
    for e in ents:
        for i, (_lab, hi) in enumerate(_SIZE_BUCKETS):
            if e["v"] < hi:
                size[i][1] += 1
                size[i][2] += e["v"]
                break
    pareto = [[0, 0]]
    asc = sorted((e["v"] for e in ents))
    cum = [0.0]
    for v in asc:
        cum.append(cum[-1] + v)
    for p in range(5, 101, 5):
        k = int(round(n * p / 100.0))
        pareto.append([p, round(cum[k] / total * 100, 2) if total else 0])
    top10 = sum(e["v"] for e in ents[:10])

    tree = [["ROOT", "Book", "", round(total, 2)]]
    amc_nodes = defaultdict(lambda: {"v": 0.0, "listed": 0.0})
    for isin, v in fund_tot.items():
        a = (funds.get(isin) or {}).get("amc") or "Unmapped"
        amc_nodes[a]["v"] += v
        if v >= total * 0.005:
            tree.append(["f:" + isin, (funds.get(isin) or {}).get("fund") or isin, "a:" + a, round(v, 2)])
            amc_nodes[a]["listed"] += v
    for a, x in amc_nodes.items():
        tree.append(["a:" + a, a, "ROOT", round(x["v"], 2)])
        if x["v"] - x["listed"] > 0.5:
            tree.append(["o:" + a, "Other funds", "a:" + a, round(x["v"] - x["listed"], 2)])

    top_funds = [[(funds.get(i) or {}).get("fund") or i, round(v, 2), len(fund_clients[i])]
                 for i, v in sorted(fund_tot.items(), key=lambda kv: -kv[1])[:10]]
    return {
        "as_of": d.get("as_of"), "aum": round(total, 2), "entities": n, "folios": folios, "funds": len(fund_tot),
        "unmapped_value": round(unmapped, 2), "unpriced": d.get("unpriced", 0),
        "strategy": _top_with_others(strat, 8), "category": _top_with_others(cat, 12), "amc": _top_with_others(amc, 12),
        "plan": [[k, round(v, 2)] for k, v in plan.items() if v > 0], "risk": _top_with_others(risk, 8),
        "asset": [[k, round(v, 2)] for k, v in sorted(asset.items(), key=lambda kv: -kv[1]) if v > 0],
        "cap": [[k, round(v, 2)] for k, v in cap.items() if v > 0],
        "size": [[a, b, round(c, 2)] for a, b, c in size],
        "pareto": pareto, "top_clients": [[e["name"], round(e["v"], 2)] for e in ents[:10]],
        "top_funds": top_funds, "tree": tree,
        "conc": {"top10": round(top10 / total * 100, 2) if total else 0,
                 "top_decile": round(sum(e["v"] for e in ents[:max(1, n // 10)]) / total * 100, 2) if total else 0},
    }


@decision_bp.get("/decision/overview-business")
@admin_required
def overview_business():
    try:
        return jsonify(_business_payload(request.args.get("refresh") == "1"))
    except Exception:
        log.exception("overview_business failed")
        return jsonify({"error": "Could not build the business composition"}), 500


_OV_COLS = ("valuation_date,total_clients,individual_clients,corporate_clients,family_logins,entity_logins,dummy_logins,"
            "total_aum,total_invested,total_unrealised,total_realised,updated_at")


@decision_bp.get("/decision/overview-history")
@admin_required
def overview_history():
    try:
        sb = get_supabase()
        rows = _fetch_all(lambda: sb.table("admin_dashboard").select(_OV_COLS).order("valuation_date"))
        out = []
        for r in rows:
            out.append({
                "d": str(r["valuation_date"])[:10],
                "clients": r.get("total_clients"), "individual": r.get("individual_clients"), "corporate": r.get("corporate_clients"),
                "family": r.get("family_logins"), "entity": r.get("entity_logins"), "dummy": r.get("dummy_logins"),
                "aum": _flt(r.get("total_aum")), "invested": _flt(r.get("total_invested")),
                "unrealised": _flt(r.get("total_unrealised")), "realised": _flt(r.get("total_realised")),
                "u": str(r.get("updated_at") or ""),
            })
        return jsonify({"rows": out})
    except Exception:
        log.exception("overview_history failed")
        return jsonify({"error": "Could not load the history"}), 500


# ---------------------------------------------------------------- Excel export
XLSX_MAX_ROWS = 50000
XLSX_MAX_COLS = 40
XLSX_MAX_SHEETS = 5
_XLSX_FORMATS = {"money": "#,##0.00", "units": "#,##0.000", "int": "#,##0", "pct": "0.00", "date": "DD-MMM-YYYY"}


def _xlsx_value(kind, v):
    if v is None or v == "":
        return None
    if kind == "date":
        try:
            return datetime.strptime(str(v)[:10], "%Y-%m-%d").date()
        except ValueError:
            return str(v)
    if kind in ("money", "units", "int", "pct"):
        try:
            f = float(v)
        except (TypeError, ValueError):
            return None
        if f != f:
            return None
        return int(f) if kind == "int" else f
    return str(v)


def _build_xlsx(sheets):
    """sheets: [{'name': str, 'columns': [{'label', 'type'}], 'rows': [[...]]}]"""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    wb = Workbook()
    wb.remove(wb.active)
    head_fill = PatternFill("solid", fgColor="E8EDF7")
    used_names = set()

    for sh in sheets:
        columns, rows = sh["columns"], sh["rows"]
        name = re.sub(r"[\[\]*?/\\:]", " ", str(sh.get("name") or "Sheet"))[:31].strip() or "Sheet"
        base_name, k = name, 2
        while name in used_names:
            name = f"{base_name[:28]} {k}"
            k += 1
        used_names.add(name)
        ws = wb.create_sheet(name)

        kinds = [str(c.get("type") or "text") for c in columns]
        labels = [str(c.get("label") or "")[:100] for c in columns]
        ws.append(labels)
        for cell in ws[1]:
            cell.font = Font(bold=True)
            cell.fill = head_fill
            cell.alignment = Alignment(vertical="center")

        widths = [len(x) for x in labels]
        for r_i, row in enumerate(rows, start=2):
            for c_i, kind in enumerate(kinds):
                raw = row[c_i] if c_i < len(row) else None
                val = _xlsx_value(kind, raw)
                cell = ws.cell(row=r_i, column=c_i + 1, value=val)
                if isinstance(val, str):
                    cell.data_type = "s"          # never let text be read as a formula
                fmt = _XLSX_FORMATS.get(kind)
                if fmt and val is not None:
                    cell.number_format = fmt
                if r_i <= 202 and val is not None:
                    shown = 11 if kind == "date" else len(str(val)) + (3 if kind == "money" else 0)
                    widths[c_i] = max(widths[c_i], shown)
        for i, w in enumerate(widths, start=1):
            ws.column_dimensions[ws.cell(row=1, column=i).column_letter].width = min(max(w + 2, 8), 60)
        ws.freeze_panes = "A2"
        if rows:
            ws.auto_filter.ref = ws.dimensions

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


@decision_bp.post("/decision/export-xlsx")
@admin_required
def export_xlsx():
    body = request.get_json(silent=True) or {}
    sheets = body.get("sheets")
    if not sheets:  # single-sheet payload: {columns, rows, sheet}
        sheets = [{"name": body.get("sheet") or "Sheet1",
                   "columns": body.get("columns") or [], "rows": body.get("rows") or []}]
    if not isinstance(sheets, list) or not sheets or len(sheets) > XLSX_MAX_SHEETS:
        return jsonify({"error": "Nothing to export"}), 400
    for sh in sheets:
        if (not isinstance(sh, dict) or not isinstance(sh.get("columns"), list)
                or not isinstance(sh.get("rows"), list) or not sh["columns"]):
            return jsonify({"error": "Nothing to export"}), 400
        if len(sh["columns"]) > XLSX_MAX_COLS or len(sh["rows"]) > XLSX_MAX_ROWS:
            return jsonify({"error": "Export is too large"}), 400
    name = re.sub(r"[^A-Za-z0-9_-]", "_", str(body.get("filename") or "export"))[:60] or "export"
    try:
        buf = _build_xlsx(sheets)
    except ImportError:
        return jsonify({"error": "openpyxl is not installed on the server"}), 500
    except Exception:
        log.exception("export_xlsx failed")
        return jsonify({"error": "Could not build the Excel file"}), 500
    return send_file(
        buf, as_attachment=True, download_name=f"{name}.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
