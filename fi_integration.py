import os
import sys
import re

import pandas as pd

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(BASE_DIR, "scripts"))
import fixed_income as fi  # noqa: E402


def _client():
    from supabase import create_client
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
    if not url or not key:
        raise RuntimeError("SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY must be set.")
    return create_client(url, key)


def _fetch_all(client, table, page=1000):
    out, offset = [], 0
    while True:
        data = client.table(table).select("*").range(offset, offset + page - 1).execute().data or []
        out.extend(data)
        if len(data) < page:
            return out
        offset += page


def inject_fixed_income(results, valuation_date, user_configs=None):
    """Append FDs/bonds: ACTIVE -> holdings + cashflows; MATURED/CLOSED -> cashflows only (since-inception XIRR)."""
    client = _client()
    inst_rows = _fetch_all(client, "fixed_income_instruments")
    flows_by = {}
    for f in _fetch_all(client, "fixed_income_cashflows"):
        flows_by.setdefault(f["instrument_id"], []).append(f)

    val_ts = pd.Timestamp(valuation_date)
    as_of = val_ts.date()
    rta = results["rta_enr"]

    # Client name lookup: MF transaction name, then dashboard_users name, then the PAN itself
    name_by_pan = (rta.dropna(subset=["pan"]).drop_duplicates("pan")
                   .set_index("pan")["inv_name"].to_dict()) if "inv_name" in rta.columns else {}
    name_by_pan = {str(k).strip().upper(): v for k, v in name_by_pan.items()}

    cfg_name = {}
    for row in _fetch_all(client, "dashboard_users"):
        pans = [p.upper() for p in re.split(r"[,\s;|]+", row.get("pans") or "") if p]
        nm = (row.get("name") or "").strip()
        if len(pans) == 1 and nm:               # individual or firm login only
            cfg_name[pans[0]] = nm

    next_id = int(rta["txn_id"].max()) + 1 if len(rta) else 0

    hold, meta, txns, skipped, n_closed = [], [], [], 0, 0
    for inst in inst_rows:
        try:
            inst = dict(inst)
            if inst.get("purchase_value") is None:
                inst["purchase_value"] = float(inst["units"]) * float(inst["purchase_price"])
            flows = flows_by.get(inst["id"], [])
            v = fi.valuation(inst, flows, as_of)
            status = v["status"]
            if status == "NOT_STARTED":
                continue
            active = status == "ACTIVE"
            cfs = fi.actual_cashflows(inst, flows, as_of)

            if active:
                if v["value"] > 0 and cfs:
                    cfs = cfs[:-1]      # drop the terminal value; the XIRR code adds current value itself
            else:
                # matured: add the projected maturity payout if none is recorded
                recorded_exit = any(c["flow_type"] in fi.EXIT_TYPES for c in flows)
                if status == "MATURED" and not recorded_exit:
                    cfs = cfs + [(dt, a) for dt, ty, a in fi.schedule(inst) if ty == "MATURITY"]
                # a lone outflow with no money back would drag XIRR; skip those
                if not any(a > 0 for _, a in cfs):
                    print(f"  FI {inst.get('instrument_key')}: {status} with no inflow recorded; left out")
                    skipped += 1
                    continue
        except Exception as e:  # noqa: BLE001
            skipped += 1
            print(f"  FI skipped {inst.get('instrument_key')}: {e}")
            continue

        pan = str(inst["pan"]).strip().upper()
        key = inst["instrument_key"]
        isin = f"FI:{key}"
        if active:
            units, cost, value = float(v["units_held"]), float(v["cost"]), float(v["value"])
        else:
            units, cost, value = float(inst["units"]), float(inst["purchase_value"]), 0.0
            n_closed += 1
        buy = pd.Timestamp(inst["purchase_date"])
        cat = inst.get("morningstar_category") or ("Fixed Deposits" if inst["asset_type"] == "FD" else "Bonds")
        disp = f'{inst["instrument_name"]} ({"FD" if inst["asset_type"] == "FD" else "Bond"} {key})'
        inv_name = name_by_pan.get(pan) or cfg_name.get(pan) or pan

        meta.append({"isin": isin, "global_broad_category_group": "Fixed Income",
                     "morningstar_category": cat, "fund_display": disp,
                     "asset_alloc_equity": 0.0, "asset_alloc_bond": 100.0,
                     "asset_alloc_cash": 0.0, "asset_alloc_other": 0.0,
                     "large_cap": 0.0, "mid_cap": 0.0, "small_cap": 0.0, "micro_cap": 0.0})

        if active:
            payouts = [(pd.Timestamp(dt), float(a)) for dt, a in cfs if a > 0]
            hold.append({"pan": pan, "folio_no": key, "isin": isin, "buy_date": buy,
                         "buy_nav": cost / units, "buy_amount": cost, "units_remaining": units,
                         "original_units": units, "buy_txn_id": next_id,
                         "current_nav": value / units, "nav_as_of": val_ts,
                         "cost_value": cost, "current_value": value,
                         "unrealised_gl": value - cost,
                         "unrealised_gl_pct": (value - cost) / cost * 100 if cost else None,
                         "holding_days": (val_ts - buy).days,
                         "fi_payouts": payouts})
            next_id += 1

        for dt, amt in cfs:
            outflow = amt < 0
            txns.append({"pan": pan, "folio_no": key, "isin": isin, "traddate": pd.Timestamp(dt),
                         "units": units if outflow else 0.0,
                         "purprice": cost / units if outflow else 0.0,
                         "amount": abs(amt), "txn_code": "P" if outflow else "INT",
                         "transaction_type": "Purchase" if outflow else "Interest",
                         "trxnstat": "Processed", "cf_sign": -1 if outflow else 1,
                         "cashflow": amt, "txn_id": next_id, "inv_name": inv_name,
                         "global_broad_category_group": "Fixed Income", "morningstar_category": cat})
            next_id += 1

    for p in sorted({t["pan"] for t in txns}):
        if not (name_by_pan.get(p) or cfg_name.get(p)):
            print(f"  FI: no client name found for PAN {p}")

    if txns:
        meta_df = pd.DataFrame(meta)
        if hold:
            hold_df = pd.DataFrame(hold).merge(meta_df, on="isin", how="left")
            results["holdings"] = pd.concat([results["holdings"], hold_df], ignore_index=True)
        results["rta_enr"] = pd.concat([rta, pd.DataFrame(txns)], ignore_index=True)
        results["isin_meta"] = pd.concat([results["isin_meta"], meta_df], ignore_index=True)
    print(f"Fixed income injected: {len(hold)} active, {n_closed} matured/closed (cashflows only), {skipped} skipped")
    return results