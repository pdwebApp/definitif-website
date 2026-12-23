import os
from datetime import date

from supabase import create_client


SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_SERVICE_ROLE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY")


supabase = create_client(
    SUPABASE_URL,
    SUPABASE_SERVICE_ROLE_KEY
)


# ----------------------------------------------------------
# HELPERS
# ----------------------------------------------------------


def _g(r, *keys):
    for k in keys:
        if r.get(k) is not None:
            return r[k]
    return None


def _chunks(seq, n):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


# ----------------------------------------------------------
# ROW MAPPERS
# ----------------------------------------------------------


def to_admin_row(r):
    pans = _g(r, "pan", "pans")
    if isinstance(pans, (list, tuple)):
        pans = pans[0] if pans else None
    if isinstance(pans, str):
        pans = pans.replace(";", ",").split(",")[0].strip() or None
    return {
        "login_id": str(_g(r, "login_id", "loginid") or "").strip(),
        "name": _g(r, "name"),
        "family_name": _g(r, "family_name", "familyname"),
        "user_type": _g(r, "user_type", "usertype"),
        "pan": pans,
        "mfu_can": _g(r, "mfu_can", "mfucan"),
        "mobile": _g(r, "mobile"),
        "email_connect": _g(r, "email_connect", "emailconnect"),
        "dob": _g(r, "dob"),
        "portfolio_value": _g(r, "portfolio_value", "portfoliovalue"),
        "invested_value": _g(r, "invested_value", "investedvalue"),
        "unrealised_gl": _g(r, "unrealised_gl", "unrealisedgl"),
        "realised_gl": _g(r, "realised_gl", "realisedgl"),
        "abs_return": _g(r, "abs_return", "absreturn"),
        "annualised_return": _g(r, "annualised_return", "annualisedreturn"),
        "valuation_date": _g(r, "valuation_date", "valuationdate"),
        "updated_at": _g(r, "updated_at", "updatedat"),
    }


def to_dashboard_row(s):
    return {
        "valuation_date": _g(s, "valuation_date", "valuationdate") or date.today().isoformat(),
        "total_clients": _g(s, "total_clients", "totalclients"),
        "family_logins": _g(s, "family_logins", "familylogins"),
        "individual_clients": _g(s, "individual_clients", "individualclients"),
        "corporate_clients": _g(s, "corporate_clients", "corporateclients"),
        "dummy_logins": _g(s, "dummy_logins", "dummylogins"),
        "entity_logins": _g(s, "entity_logins", "entitylogins"),
        "total_aum": _g(s, "total_aum", "totalaum"),
        "total_invested": _g(s, "total_invested", "totalinvested"),
        "total_unrealised": _g(s, "total_unrealised", "totalunrealised"),
        "total_realised": _g(s, "total_realised", "totalrealised"),
        "updated_at": _g(s, "updated_at", "updatedat"),
    }


# ----------------------------------------------------------
# ADMIN CLIENTS
# ----------------------------------------------------------


def sync_admin_clients(admin_clients):

    print("\nSyncing admin_clients...")
    if not admin_clients:
        print("No admin clients to sync.")
        return

    # Map to table columns; keep one row per login_id (last one wins)
    mapped = [to_admin_row(r) for r in admin_clients]
    dupes = len(mapped) - len({r["login_id"] for r in mapped})
    if dupes:
        print(f"Warning: {dupes} duplicate login_id row(s) in the payload; keeping the last of each.")
    rows = list({r["login_id"]: r for r in mapped if r["login_id"]}.values())

    # UPSERT latest clients
    for batch in _chunks(rows, 500):
        (
            supabase
            .table("admin_clients")
            .upsert(batch, on_conflict="login_id")
            .execute()
        )
    print(f"Upserted {len(rows)} clients.")

    # FETCH existing login_ids (paged, since one request returns at most 1000 rows)
    existing, offset, page = set(), 0, 1000
    while True:
        data = (
            supabase
            .table("admin_clients")
            .select("login_id")
            .range(offset, offset + page - 1)
            .execute()
            .data
        ) or []
        existing.update(r["login_id"] for r in data if r["login_id"])
        if len(data) < page:
            break
        offset += page
    print(f"Admin table now contains {len(existing)} clients.")

    current = {r["login_id"] for r in rows}
    stale = sorted(existing - current)

    # DELETE removed users
    if stale:
        print(f"Removing {len(stale)} stale clients...")
        for batch in _chunks(stale, 200):
            (
                supabase
                .table("admin_clients")
                .delete()
                .in_("login_id", batch)
                .execute()
            )
    else:
        print("No stale clients found.")
    print("admin_clients sync completed.")


# ----------------------------------------------------------
# DASHBOARD SUMMARY
# ----------------------------------------------------------


def sync_dashboard_summary(dashboard_summary):
    """
    Upsert dashboard summary.
    One row per valuation_date.
    """

    print("\nSyncing admin_dashboard...")

    if not dashboard_summary:
        print("No dashboard summary to sync.")
        return

    response = (
        supabase
        .table("admin_dashboard")
        .upsert(to_dashboard_row(dashboard_summary), on_conflict="valuation_date")
        .execute()
    )

    print("Dashboard summary updated.")
    return response


# ----------------------------------------------------------
# WRAPPER
# ----------------------------------------------------------


def sync_admin_portal(admin_clients, dashboard_summary):
    sync_admin_clients(admin_clients)
    sync_dashboard_summary(dashboard_summary)
    print("\nAdmin Portal Sync Complete.")