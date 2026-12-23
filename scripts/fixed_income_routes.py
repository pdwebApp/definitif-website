"""
fixed_income_routes.py
Flask blueprint: save / edit / delete / list Fixed Deposits and Bonds, plus a live valuation preview.
Keep this file in the SAME folder as fixed_income.py.

Tables used (created by the earlier migration):
    public.fixed_income_instruments, public.fixed_income_cashflows
isin_mapper and rta_transactions are never touched.

Register it the same way as your other blueprints, e.g.
    from fixed_income_routes import fi_bp
    app.register_blueprint(fi_bp)
"""
import os
import re
import sys
from datetime import date, datetime
from functools import wraps
from flask import Blueprint, jsonify, request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fixed_income as fi  # noqa: E402

from supabase import create_client

_sb = None

_FILTER_UNSAFE = re.compile(r"[,()%*\\\"'`;:&|<>=\[\]{}]")

def _client():
    global _sb
    if _sb is None:
        url = os.environ.get("SUPABASE_URL")
        key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or os.environ.get("SUPABASE_KEY")
        if not url or not key:
            raise RuntimeError("SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY must be set.")
        _sb = create_client(url, key)
    return _sb


class _LazySupabase:
    def table(self, name):
        return _client().table(name)


sb = _LazySupabase()


def admin_required(fn):
    """TEMPORARY pass-through. Replace with the portal's real admin check."""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        return fn(*args, **kwargs)
    return wrapper
# ----------------------------------------------------------------------------------------

fi_bp = Blueprint("fixed_income", __name__, url_prefix="/admin/fixed-income")

import logging
from werkzeug.exceptions import HTTPException
log = logging.getLogger(__name__)

@fi_bp.errorhandler(Exception)
def _fi_error(e):
    if isinstance(e, HTTPException):
        return e
    log.exception("Fixed income error")
    return jsonify({"error": f"{type(e).__name__}: {e}"}), 500

T_INST, T_CF = "fixed_income_instruments", "fixed_income_cashflows"

ASSET_CATEGORY = {"FD": "Fixed Deposits", "BOND": "Bonds"}
INTEREST_TYPES = {"CUMULATIVE", "PAYOUT", "ZERO_COUPON"}
PAYOUT_FREQ = {"MONTHLY", "QUARTERLY", "HALF_YEARLY", "ANNUAL", "AT_MATURITY"}
COMPOUND_FREQ = {"MONTHLY", "QUARTERLY", "HALF_YEARLY", "ANNUAL"}
DAY_COUNTS = {"ACT/365", "30/360"}
STATUSES = {"ACTIVE", "MATURED", "CLOSED"}
PAN_RE = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")
ISIN_RE = re.compile(r"^IN[A-Z0-9]{10}$")


# ---------- helpers ----------
def _jsonable(o):
    if isinstance(o, dict):
        return {k: _jsonable(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_jsonable(v) for v in o]
    if isinstance(o, (date, datetime)):
        return o.isoformat()[:10]
    return o


def _num(body, key, errs, label, required=True, minimum=None, strict_positive=False):
    raw = body.get(key)
    if raw in (None, ""):
        if required:
            errs.append(f"{label} is required")
        return None
    try:
        v = float(str(raw).replace(",", ""))
    except ValueError:
        errs.append(f"{label} must be a number")
        return None
    if strict_positive and v <= 0:
        errs.append(f"{label} must be greater than 0")
    elif minimum is not None and v < minimum:
        errs.append(f"{label} cannot be below {minimum}")
    return v


def _dt(body, key, errs, label, required=True):
    raw = body.get(key)
    if raw in (None, ""):
        if required:
            errs.append(f"{label} is required")
        return None
    try:
        return datetime.strptime(str(raw)[:10], "%Y-%m-%d").date()
    except ValueError:
        errs.append(f"{label} must be a valid date")
        return None


def _txt(body, key):
    v = body.get(key)
    v = "" if v is None else str(v).strip()
    return v or None


def clean(body):
    """Validate a form payload. Returns (row_dict, errors)."""
    errs = []
    t = (_txt(body, "asset_type") or "").upper()
    if t not in ASSET_CATEGORY:
        errs.append("Type must be FD or BOND")
    key = _txt(body, "instrument_key")
    name = _txt(body, "instrument_name")
    issuer = _txt(body, "issuer")
    pan = (_txt(body, "pan") or "").upper()
    for v, lab in ((key, "FD number / ISIN"), (name, "Instrument name"), (issuer, "Issuer")):
        if not v:
            errs.append(f"{lab} is required")
    if not PAN_RE.match(pan):
        errs.append("PAN must look like ABCDE1234F")

    price = _num(body, "purchase_price", errs, "Purchase price per unit", strict_positive=True)
    units = _num(body, "units", errs, "Units", required=(t == "BOND"), strict_positive=True)
    if units is None and t == "FD":
        units = 1.0
    face = _num(body, "face_value", errs, "Face value per unit", required=(t == "BOND"), strict_positive=True)
    if face is None and t == "FD":
        face = price
    rate = _num(body, "interest_rate", errs, "Interest rate", minimum=0)
    pdate = _dt(body, "purchase_date", errs, "Purchase date")
    mdate = _dt(body, "maturity_date", errs, "Maturity date")
    sdate = _dt(body, "interest_start_date", errs, "Interest start date", required=False)
    if pdate and mdate and mdate <= pdate:
        errs.append("Maturity date must be after the purchase date")
    if sdate and mdate and sdate >= mdate:
        errs.append("Interest start date must be before maturity")

    itype = (_txt(body, "interest_type") or "").upper()
    if itype not in INTEREST_TYPES:
        errs.append("Interest type is required")
    pf = (_txt(body, "payout_frequency") or "").upper() or None
    cf = (_txt(body, "compounding_frequency") or "").upper() or None
    if itype == "PAYOUT":
        if pf not in PAYOUT_FREQ:
            errs.append("Payout frequency is required for payout instruments")
        cf = None
    elif itype == "CUMULATIVE":
        if cf not in COMPOUND_FREQ:
            errs.append("Compounding frequency is required for cumulative instruments")
        pf = None
    else:
        pf = cf = None
        if itype == "ZERO_COUPON":
            rate = 0.0 if rate is None else rate

    day_count = (_txt(body, "day_count") or "ACT/365").upper()
    if day_count not in DAY_COUNTS:
        errs.append("Day count must be ACT/365 or 30/360")
    status = (_txt(body, "status") or "ACTIVE").upper()
    if status not in STATUSES:
        errs.append("Status is not valid")

    mprice = _num(body, "manual_price", errs, "Manual price", required=False, strict_positive=True)
    mpdate = _dt(body, "manual_price_date", errs, "Manual price date", required=False)
    if t != "BOND":
        mprice = mpdate = None

    isin = _txt(body, "isin")
    isin = isin.upper() if isin else None
    if t == "BOND" and not isin and key and ISIN_RE.match(key.upper()):
        isin = key.upper()
    if isin and not ISIN_RE.match(isin):
        errs.append("ISIN must be 12 characters starting with IN")

    row = {
        "asset_type": t, "instrument_key": (key or "").upper() if t == "BOND" else key,
        "isin": isin, "instrument_name": name, "issuer": issuer, "pan": pan,
        "can": (_txt(body, "can") or "").upper() or None,
        "global_broad_category_group": "Fixed Income",
        "morningstar_category": ASSET_CATEGORY.get(t),
        "face_value": face, "units": units, "purchase_price": price,
        "purchase_date": pdate.isoformat() if pdate else None,
        "interest_start_date": sdate.isoformat() if sdate else None,
        "maturity_date": mdate.isoformat() if mdate else None,
        "interest_rate": rate, "interest_type": itype or None,
        "payout_frequency": pf, "compounding_frequency": cf, "day_count": day_count, "status": status,
        "manual_price": mprice, "manual_price_date": mpdate.isoformat() if mpdate else None,
        "remarks": _txt(body, "remarks"),
    }
    return row, errs


def _with_pv(row):
    out = dict(row)
    out["purchase_value"] = round(float(row["units"]) * float(row["purchase_price"]), 2)
    return out


def _valuation_block(inst, flows):
    today = date.today()
    v = fi.valuation(inst, flows, today)
    return {
        "status_calc": v["status"], "value": v["value"], "accrued": v["accrued"], "cost": v["cost"],
        "gain": v["gain"], "next_payout": v["next_payout"], "days_to_maturity": v["days_to_maturity"],
    }


def _flows_for(ids):
    if not ids:
        return {}
    res = sb.table(T_CF).select("*").in_("instrument_id", ids).execute().data or []
    out = {}
    for c in res:
        out.setdefault(c["instrument_id"], []).append(c)
    return out


def _error(msg, code):
    return jsonify({"error": msg}), code


def _write_error(e):
    text = str(e)
    if "duplicate key" in text or "fi_unique_holding" in text:
        return _error("This FD number / ISIN already exists for this PAN.", 409)
    return _error(f"Database error: {text[:300]}", 500)


def _replace_purchase_flow(inst_id, row):
    sb.table(T_CF).delete().eq("instrument_id", inst_id).eq("flow_type", "PURCHASE").execute()
    sb.table(T_CF).insert({
        "instrument_id": inst_id, "flow_date": row["purchase_date"], "flow_type": "PURCHASE",
        "amount": round(float(row["units"]) * float(row["purchase_price"]), 2), "units": row["units"],
        "remarks": "Auto-created from data entry",
    }).execute()

def _to_date(d):
    if isinstance(d, str):
        return date.fromisoformat(d[:10])
    return d.date() if isinstance(d, datetime) else d


def _xirr(cfs):
    cfs = [(_to_date(d), float(a)) for d, a in cfs]
    if len(cfs) < 2 or not any(a > 0 for _, a in cfs) or not any(a < 0 for _, a in cfs):
        return None
    t0 = min(d for d, _ in cfs)

    def f(r):
        return sum(a / (1 + r) ** ((d - t0).days / 365.0) for d, a in cfs)

    lo, hi = -0.99, 10.0
    flo, fhi = f(lo), f(hi)
    if flo * fhi > 0:
        return None
    for _ in range(200):
        mid = (lo + hi) / 2
        fm = f(mid)
        if flo * fm <= 0:
            hi = mid
        else:
            lo, flo = mid, fm
    return (lo + hi) / 2


def fixed_income_for_pans(pans, as_of=None):
    """Rows for the Client 360 'Fixed deposits and bonds' section (active and matured)."""
    as_of = as_of or date.today()
    pans = [str(p).strip().upper() for p in (pans or []) if p]
    if not pans:
        return []
    rows = sb.table(T_INST).select("*").in_("pan", pans).order("maturity_date").execute().data or []
    flows = _flows_for([r["id"] for r in rows])
    out = []
    for r in rows:
        r = dict(r)
        if r.get("purchase_value") is None:
            r["purchase_value"] = float(r["units"]) * float(r["purchase_price"])
        fl = flows.get(r["id"], [])
        try:
            v = fi.valuation(r, fl, as_of)
            if v["status"] == "NOT_STARTED":
                continue
            cfs = list(fi.actual_cashflows(r, fl, as_of))
            active = v["status"] == "ACTIVE"
            if not active and v["status"] == "MATURED" and not any(c["flow_type"] in fi.EXIT_TYPES for c in fl):
                cfs += [(d, a) for d, t, a in fi.schedule(r) if t == "MATURITY"]
        except Exception:  # noqa: BLE001
            log.exception("Client 360 fixed income skipped %s", r.get("instrument_key"))
            continue
        out.append({
            "name": r["instrument_name"], "issuer": r.get("issuer"), "type": r["asset_type"],
            "invested": float(r["purchase_value"]), "rate": r.get("interest_rate"),
            "purchase_date": r["purchase_date"], "maturity_date": r["maturity_date"],
            "value": float(v["value"]) if active else 0.0, "accrued": float(v["accrued"]) if active else 0.0,
            "status": v["status"], "xirr": _xirr(cfs),
        })
    return _jsonable(out)


# ---------- routes ----------
@fi_bp.get("/list")
@admin_required
def list_items():
    q = _FILTER_UNSAFE.sub(" ", (request.args.get("q") or "")).strip()
    pan = (request.args.get("pan") or "").strip().upper()
    if not pan and len(q) < 2:
        return jsonify({"items": [], "total": 0})        # search only, never the full list

    query = sb.table(T_INST).select("*")
    if pan:
        query = query.eq("pan", pan)
    if q:
        like = f"%{q}%"
        query = query.or_(f"instrument_name.ilike.{like},issuer.ilike.{like},instrument_key.ilike.{like},pan.ilike.{like}")
    rows = query.order("created_at", desc=True).limit(100).execute().data or []
    flows = _flows_for([r["id"] for r in rows])
    out = []
    for r in rows:
        r = dict(r)
        r.update(_valuation_block(r, flows.get(r["id"], [])))
        out.append(r)
    return jsonify(_jsonable({"items": out, "total": len(out)}))


@fi_bp.get("/<item_id>")
@admin_required
def get_item(item_id):
    rows = sb.table(T_INST).select("*").eq("id", item_id).execute().data or []
    if not rows:
        return _error("Not found", 404)
    return jsonify(_jsonable({"item": rows[0]}))


@fi_bp.post("/preview")
@admin_required
def preview():
    row, errs = clean(request.get_json(silent=True) or {})
    if errs:
        return _error("; ".join(errs), 422)
    inst = _with_pv(row)
    inst["id"] = "preview"
    sched = fi.schedule(inst)
    out = {
        "valuation": _valuation_block(inst, []),
        "maturity_value": round(fi.maturity_value(inst), 2),
        "projected_xirr": fi.projected_xirr(inst),
        "purchase_value": inst["purchase_value"],
        "schedule": [{"date": d, "type": t, "amount": a} for d, t, a in sched[:14]],
        "schedule_total": len(sched),
    }
    return jsonify(_jsonable(out))


@fi_bp.post("")
@admin_required
def create_item():
    row, errs = clean(request.get_json(silent=True) or {})
    if errs:
        return _error("; ".join(errs), 422)
    try:
        saved = sb.table(T_INST).insert(row).execute().data[0]
    except Exception as e:  # noqa: BLE001
        return _write_error(e)
    try:
        _replace_purchase_flow(saved["id"], row)
    except Exception as e:  # noqa: BLE001
        sb.table(T_INST).delete().eq("id", saved["id"]).execute()      # roll back
        return _write_error(e)
    return jsonify(_jsonable({"item": saved})), 201


@fi_bp.put("/<item_id>")
@admin_required
def update_item(item_id):
    found = sb.table(T_INST).select("id").eq("id", item_id).execute().data or []
    if not found:
        return _error("Not found", 404)
    row, errs = clean(request.get_json(silent=True) or {})
    if errs:
        return _error("; ".join(errs), 422)
    try:
        saved = sb.table(T_INST).update(row).eq("id", item_id).execute().data[0]
        _replace_purchase_flow(item_id, row)
    except Exception as e:  # noqa: BLE001
        return _write_error(e)
    return jsonify(_jsonable({"item": saved}))


@fi_bp.delete("/<item_id>")
@admin_required
def delete_item(item_id):
    found = sb.table(T_INST).select("id").eq("id", item_id).execute().data or []
    if not found:
        return _error("Not found", 404)
    sb.table(T_INST).delete().eq("id", item_id).execute()               # cash flows go with it (ON DELETE CASCADE)
    return jsonify({"deleted": item_id})
