import logging
import os
import re
from datetime import datetime
from functools import wraps
from typing import Dict, List, Optional

from dotenv import load_dotenv
from flask import Blueprint, jsonify, request
from supabase import Client, create_client

load_dotenv()

client_admin_bp = Blueprint("client_admin_bp", __name__)
logger = logging.getLogger("client_admin")

TABLE = "dashboard_users"
USER_TYPES = ("individual", "firm", "family", "dummy")
PAN_RE = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")
EMAIL_RE = re.compile(r"^[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+$")
MOBILE_RE = re.compile(r"^\+?\d{10,15}$")
PUBLIC_COLS = "id,name,family_name,login_id,user_type,pans,mfu_can,dob,mobile,email_connect,arn"
LIST_COLS = "id,name,family_name,login_id,user_type,pans,mfu_can,mobile,email_connect"


def get_supabase_client() -> Client:
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or os.environ.get("SUPABASE_KEY")
    if not url or not key:
        raise RuntimeError("SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY must be set.")
    return create_client(url, key)


def admin_required(fn):
    """TEMPORARY pass-through. Replace with the portal's real admin check before going live:
    these routes can read, change and delete client records."""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        return fn(*args, **kwargs)
    return wrapper


def _s(v) -> Optional[str]:
    if v is None:
        return None
    v = str(v).strip()
    return v or None


def fetch_all(client: Client, cols: str) -> List[Dict]:
    rows, offset = [], 0
    while True:
        batch = (client.table(TABLE).select(cols).order("id")
                 .range(offset, offset + 999).execute().data or [])
        rows.extend(batch)
        if len(batch) < 1000:
            return rows
        offset += 1000


def split_pans(raw: str) -> List[str]:
    out: List[str] = []
    for p in re.split(r"[,;\s]+", (raw or "").upper()):
        if p and p not in out:
            out.append(p)
    return out


def clean_payload(data: dict) -> dict:
    errs: List[str] = []
    g = lambda k: _s(data.get(k))

    name = g("name")
    user_type = (g("user_type") or "").lower()
    family_name = g("family_name")
    email = g("email_connect")
    pans = split_pans(g("pans") or "")

    if not name:
        errs.append("name is required")
    if not user_type:
        errs.append("user_type is required")
    elif user_type not in USER_TYPES:
        errs.append(f"user_type must be one of {', '.join(USER_TYPES)}")
    if user_type == "family" and not family_name:
        errs.append("family_name is required when user_type is family")

    if not pans:
        errs.append("pans is required")
    else:
        bad = [p for p in pans if not PAN_RE.match(p)]
        if bad:
            errs.append("invalid PAN: " + ", ".join(bad))
        if user_type and user_type != "family" and len(pans) > 1:
            errs.append("only one PAN is allowed unless user_type is family")

    if not email:
        errs.append("email_connect is required")
    elif not all(EMAIL_RE.match(e.strip()) for e in re.split(r"[,;]", email) if e.strip()):
        errs.append("email_connect is not a valid email address")

    mobile = g("mobile")
    if mobile:
        mobile = re.sub(r"[\s\-]", "", mobile)
        if not MOBILE_RE.match(mobile):
            errs.append("mobile must be 10 to 15 digits")

    dob = g("dob")
    if dob:
        try:
            datetime.strptime(dob, "%Y-%m-%d")
        except ValueError:
            errs.append("dob must be a valid date (YYYY-MM-DD)")

    if errs:
        raise ValueError("; ".join(errs))

    clean = {
        "name": name, "family_name": family_name, "login_id": g("login_id"),
        "user_type": user_type, "pans": ",".join(pans), "mfu_can": g("mfu_can"),
        "dob": dob, "mobile": mobile, "email_connect": email, "arn": g("arn"),
    }
    pw = data.get("password")
    if pw:                      # blank password = unchanged (edit) / not set (add)
        clean["password"] = str(pw)
    return clean


def find_pan_conflicts(client: Client, pans: List[str], user_type: str,
                       exclude_id: Optional[int] = None) -> List[str]:
    is_family = (user_type or "").lower() == "family"
    new_set = frozenset(pans)

    single_owner: Dict[str, Dict] = {}      # PAN -> non-family row that owns it
    family_sets: Dict[frozenset, Dict] = {}  # PAN set -> family row

    for r in fetch_all(client, "id,name,user_type,pans"):
        if exclude_id is not None and r["id"] == exclude_id:
            continue
        row_pans = split_pans(r.get("pans") or "")
        if (r.get("user_type") or "").lower() == "family":
            family_sets.setdefault(frozenset(row_pans), r)
        else:
            for p in row_pans:
                single_owner.setdefault(p, r)

    if is_family:
        r = family_sets.get(new_set)
        if r:
            return [f"A family with the same PANs ({', '.join(sorted(new_set))}) already exists: "
                    f"{r.get('name') or 'another family'} (id {r['id']}). "
                    f"PAN order does not matter."]
        return []

    return [f"PAN {p} already belongs to {single_owner[p].get('name') or 'another client'} "
            f"(id {single_owner[p]['id']})"
            for p in pans if p in single_owner]


def next_free_id(client: Client) -> int:
    n = 1
    for i in sorted(r["id"] for r in fetch_all(client, "id")):
        if i == n:
            n += 1
        elif i > n:
            break
    return n


def insert_row(client: Client, row: dict) -> dict:
    for attempt in range(2):
        row = {**row, "id": next_free_id(client)}
        try:
            return client.table(TABLE).insert(row).execute().data[0]
        except Exception as e:
            if attempt == 0 and ("23505" in str(e) or "duplicate key" in str(e).lower()):
                continue   # another admin took that id a moment ago; recompute once
            raise


def public(row: dict) -> dict:
    return {k: v for k, v in row.items() if k != "password"}


def _fail(e: Exception, what: str):
    if isinstance(e, ValueError):
        return jsonify({"error": str(e)}), 422
    logger.exception(what)
    return jsonify({"error": f"{what}: {e}"}), 500


@client_admin_bp.route("/client-admin/search", methods=["GET"])
@admin_required
def search_clients():
    try:
        q = (request.args.get("q") or "").strip().lower()
        rows = fetch_all(get_supabase_client(), LIST_COLS)
        if q:
            keys = ("name", "family_name", "login_id", "pans", "mfu_can", "mobile", "email_connect")
            rows = [r for r in rows if any(q in str(r.get(k) or "").lower() for k in keys)]
        rows.sort(key=lambda r: (r.get("name") or "").lower())
        return jsonify({"total": len(rows), "clients": rows[:100]})
    except Exception as e:
        return _fail(e, "Search failed")


@client_admin_bp.route("/client-admin/<int:client_id>", methods=["GET"])
@admin_required
def get_client(client_id: int):
    try:
        data = (get_supabase_client().table(TABLE).select(PUBLIC_COLS)
                .eq("id", client_id).limit(1).execute().data)
        if not data:
            return jsonify({"error": "Client not found."}), 404
        return jsonify({"client": data[0]})
    except Exception as e:
        return _fail(e, "Load failed")


@client_admin_bp.route("/client-admin", methods=["POST"])
@admin_required
def add_client():
    try:
        clean = clean_payload(request.get_json(silent=True) or {})
        client = get_supabase_client()
        conflicts = find_pan_conflicts(client, clean["pans"].split(","), clean["user_type"])
        if conflicts:
            return jsonify({"error": "; ".join(conflicts)}), 409
        row = dict(clean)
        if not row.get("arn"):
            row.pop("arn", None)          # let the table default (108842) apply
        return jsonify({"status": "success", "client": public(insert_row(client, row))}), 201
    except Exception as e:
        return _fail(e, "Add failed")


@client_admin_bp.route("/client-admin/<int:client_id>", methods=["PUT"])
@admin_required
def update_client(client_id: int):
    try:
        clean = clean_payload(request.get_json(silent=True) or {})
        client = get_supabase_client()
        if not client.table(TABLE).select("id").eq("id", client_id).limit(1).execute().data:
            return jsonify({"error": "Client not found."}), 404
        conflicts = find_pan_conflicts(client, clean["pans"].split(","), clean["user_type"],
                    exclude_id=client_id)
        if conflicts:
            return jsonify({"error": "; ".join(conflicts)}), 409
        res = client.table(TABLE).update(clean).eq("id", client_id).execute()
        return jsonify({"status": "success", "client": public(res.data[0])})
    except Exception as e:
        return _fail(e, "Update failed")


@client_admin_bp.route("/client-admin/<int:client_id>", methods=["DELETE"])
@admin_required
def delete_client(client_id: int):
    try:
        client = get_supabase_client()
        if not client.table(TABLE).select("id").eq("id", client_id).limit(1).execute().data:
            return jsonify({"error": "Client not found."}), 404
        client.table(TABLE).delete().eq("id", client_id).execute()
        return jsonify({"status": "success", "deleted_id": client_id})
    except Exception as e:
        return _fail(e, "Delete failed")