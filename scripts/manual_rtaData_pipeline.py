import hashlib
import io
import json
import logging
import os
import re
import time
from collections import Counter
from functools import wraps
from typing import Dict, List, Tuple


import pandas as pd
from dotenv import load_dotenv
from flask import Blueprint, jsonify, request, send_file
from supabase import Client, create_client


try:
    from scripts.casData_pipeline import refresh_isin_mapper, fetch_all_rows
except ImportError:
    from casData_pipeline import refresh_isin_mapper, fetch_all_rows


load_dotenv()


manual_rta_bp = Blueprint("manual_rta_bp", __name__)


# -------------------------------
# CONFIG
# -------------------------------
TABLE_NAME = "rta_transactions"
PRIMARY_KEY = "txn_id"
INSERT_CHUNK = 200
MAX_RETRIES = 3
SLEEP_BETWEEN_RETRIES = 2
MAX_BYTES = 20 * 1024 * 1024
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


TEMPLATE_PATH = os.environ.get(
    "RTA_TEMPLATE_PATH",
    "/workspaces/definitif-website/data/manual_rtaData/trData_template.xlsx",
)


TXN_CAT_MAP = {
    "Initial Allotment": "P", "Purchase": "P", "Redemption": "R",
    "Systematic Investment": "P", "Systematic Withdrawal": "R",
    "Dividend Reinvestment": "P", "Dividend Payout": "R",
    "Switch Over In": "P", "Switch Over Out": "R",
    "Transfer In": "P", "Transfer Out": "R",
}
TXN_TYPE_LOOKUP = {k.lower(): k for k in TXN_CAT_MAP}
MODE_MAP = {"direct": "Direct", "regular": "Regular"}
OPTION_MAP = {"growth": "Growth", "idcw": "IDCW"}


ALLOWED_COLS = [
    "pan", "inv_name", "folio_no", "isin", "prodcode", "fund_name",
    "purchase_mode", "option", "trxnno", "transaction_type", "txn_code",
    "trxnstat", "traddate", "postdate", "purprice", "units", "amount",
    "brokcode", "rev_remark", "txn_id",
]
REQUIRED_COLS = ["pan", "folio_no", "isin", "transaction_type",
                 "traddate", "purprice", "units", "amount"]


PAN_RE = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")
ISIN_RE = re.compile(r"^INF[A-Z0-9]{9}$")


logger = logging.getLogger("manual_rta")
logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")

logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

# -------------------------------
# SUPABASE
# -------------------------------
def get_supabase_client() -> Client:
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or os.environ.get("SUPABASE_KEY")
    if not url or not key:
        raise RuntimeError("SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY must be set.")
    return create_client(url, key)



# -------------------------------
# READ / CLEAN
# -------------------------------
def read_xlsx(data: bytes) -> pd.DataFrame:
    return pd.read_excel(io.BytesIO(data), engine="openpyxl", dtype=object)



def clean_dataframe(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df.columns = df.columns.astype(str).str.strip()
    df = df.drop(columns=["created_at"], errors="ignore")
    return df.dropna(how="all")



def _blank_to_none(s: pd.Series) -> pd.Series:
    s = s.astype("object").where(s.notna(), None)
    return s.map(lambda v: None if v is None or str(v).strip() in ("", "nan", "None") else str(v).strip())



def to_records(df: pd.DataFrame) -> List[dict]:
    return json.loads(df.to_json(orient="records", date_format="iso"))



# -------------------------------
# PREPARE + VALIDATE
# -------------------------------
def prepare_manual_df(df: pd.DataFrame) -> pd.DataFrame:
    df = clean_dataframe(df)
    df.columns = df.columns.str.strip().str.lower()


    missing = [c for c in REQUIRED_COLS if c not in df.columns]
    if missing:
        raise ValueError(f"Missing required columns: {missing}")


    df = df[[c for c in df.columns if c in ALLOWED_COLS]].copy()
    for c in ALLOWED_COLS:
        if c not in df.columns:
            df[c] = None


    for c in ["pan", "inv_name", "folio_no", "isin", "prodcode", "fund_name",
              "purchase_mode", "option", "transaction_type", "brokcode", "rev_remark"]:
        df[c] = _blank_to_none(df[c])


    df["pan"] = df["pan"].map(lambda v: v.upper() if v else v)
    df["isin"] = df["isin"].map(lambda v: v.upper() if v else v)
    df["purchase_mode"] = df["purchase_mode"].map(
        lambda v: MODE_MAP.get(v.lower(), "INVALID") if v else None)
    df["option"] = df["option"].map(
        lambda v: OPTION_MAP.get(v.lower(), "INVALID") if v else None)
    df["transaction_type"] = df["transaction_type"].map(
        lambda v: TXN_TYPE_LOOKUP.get(v.lower(), "INVALID") if v else None)


    df["txn_code"] = df["transaction_type"].map(TXN_CAT_MAP)   # always derived
    df["trxnstat"] = "Y"                                        # always successful
    df["rev_remark"] = df["rev_remark"].fillna("Remark: Source-Manual")


    df["traddate"] = pd.to_datetime(df["traddate"], errors="coerce", dayfirst=True)
    df["postdate"] = pd.to_datetime(df["postdate"], errors="coerce", dayfirst=True)
    df["postdate"] = df["postdate"].fillna(df["traddate"])
    for c in ("units", "amount", "purprice"):
        df[c] = pd.to_numeric(df[c], errors="coerce").abs()


    problems = []
    for idx, r in df.iterrows():
        xl = idx + 2  # Excel row (header = row 1)
        if not r["pan"] or not PAN_RE.match(r["pan"]):
            problems.append(f"Row {xl}: invalid PAN")
        if not r["folio_no"]:
            problems.append(f"Row {xl}: folio_no empty")
        if not r["isin"] or not ISIN_RE.match(r["isin"]):
            problems.append(f"Row {xl}: invalid ISIN")
        if r["purchase_mode"] == "INVALID":
            problems.append(f"Row {xl}: purchase_mode must be Direct or Regular")
        if r["option"] == "INVALID":
            problems.append(f"Row {xl}: option must be Growth or IDCW")
        if r["transaction_type"] in (None, "INVALID"):
            problems.append(f"Row {xl}: transaction_type must be one of {list(TXN_CAT_MAP)}")
        if pd.isna(r["traddate"]):
            problems.append(f"Row {xl}: invalid traddate")
        for c in ("units", "amount", "purprice"):
            if pd.isna(r[c]):
                problems.append(f"Row {xl}: invalid {c}")
    if problems:
        extra = f" ...(+{len(problems) - 20} more)" if len(problems) > 20 else ""
        raise ValueError("; ".join(problems[:20]) + extra)


    for c in ("traddate", "postdate"):
        df[c] = df[c].dt.strftime("%Y-%m-%d")
    df["purprice"] = df["purprice"].round(4)
    df = df.drop(columns=["trxnno", "txn_id"])
    return df.reset_index(drop=True)



# -------------------------------
# ID GENERATION
# -------------------------------
def make_logical_fingerprint(folio, isin, traddate, txn_code, units, amount) -> str:
    return (f"{str(folio).strip()}|{str(isin).strip().upper()}|{str(traddate)[:10]}|"
            f"{txn_code}|{round(float(units), 3)}|{round(float(amount), 2)}")



def assign_ids(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    seen: Counter = Counter()
    trxnnos, txn_ids, seqs, fps = [], [], [], []
    for r in df.itertuples():
        base = f"{r.folio_no}|{r.isin}|{r.traddate}|{r.txn_code}|{r.amount:.2f}|{r.units:.4f}"
        seen[base] += 1
        seq = seen[base]
        trxnno = "MAN" + hashlib.sha256(f"{base}|{seq}".encode()).hexdigest()[:10].upper()
        trxnnos.append(trxnno)
        txn_ids.append(f"{r.folio_no}-{trxnno}-{r.purprice:.4f}")
        seqs.append(seq)
        fps.append(make_logical_fingerprint(r.folio_no, r.isin, r.traddate,
                                            r.txn_code, r.units, r.amount))
    df["trxnno"], df["txn_id"], df["_seq"], df["_fp"] = trxnnos, txn_ids, seqs, fps
    return df



# -------------------------------
# DUPLICATE CHECK AGAINST DB
# -------------------------------
def fetch_existing(client: Client, folios: List[str]) -> Tuple[set, Counter]:
    txn_ids: set = set()
    fp_counts: Counter = Counter()
    for i in range(0, len(folios), 50):
        chunk, offset = folios[i:i + 50], 0
        while True:
            rows = (client.table(TABLE_NAME)
                    .select("txn_id,folio_no,isin,traddate,txn_code,units,amount")
                    .in_("folio_no", chunk)
                    .range(offset, offset + 999)
                    .execute().data or [])
            if not rows:
                break
            for row in rows:
                txn_ids.add(row["txn_id"])
                if all(row.get(k) is not None for k in
                       ("folio_no", "isin", "traddate", "txn_code", "units", "amount")):
                    fp_counts[make_logical_fingerprint(
                        row["folio_no"], row["isin"], row["traddate"],
                        row["txn_code"], row["units"], row["amount"])] += 1
            offset += 1000
    return txn_ids, fp_counts



# -------------------------------
# PRODCODE FILLING
# -------------------------------
def fill_prodcodes(df: pd.DataFrame, client: Client) -> pd.DataFrame:
    """Fill blank prodcodes by ISIN: prodcode_isin_mapper first, then fund_details.rta_code."""
    lookup: Dict[str, str] = {}
    sources = (
        ("prodcode_isin_mapper", "prodcode"),
        ("fund_details", "rta_code"),
    )
    for table, code_col in sources:
        t = fetch_all_rows(client, table)
        if t.empty or not {"isin", code_col}.issubset(t.columns):
            continue
        for p, i in zip(t[code_col], t["isin"]):
            if pd.notna(p) and pd.notna(i) and str(p).strip() and str(i).strip():
                lookup.setdefault(str(i).strip().upper(), str(p).strip())

    df = df.copy()
    blank = df["prodcode"].isna()
    df.loc[blank, "prodcode"] = df.loc[blank, "isin"].map(lookup)
    return df



# -------------------------------
# MAIN UPLOAD
# -------------------------------
def upload_manual(df_raw: pd.DataFrame, dry_run: bool = False) -> Dict:
    df = assign_ids(prepare_manual_df(df_raw))
    client = get_supabase_client()
    df = fill_prodcodes(df, client)
    no_code = df["prodcode"].isna().tolist()


    existing_ids, db_fp_counts = fetch_existing(client, df["folio_no"].unique().tolist())


    keep = [
        (seq > db_fp_counts.get(fp, 0)) and (tid not in existing_ids) and not nc
        for seq, fp, tid, nc in zip(df["_seq"], df["_fp"], df["txn_id"], no_code)
    ]
    new_df = df[keep]
    skipped_df = df[[not k for k in keep]]
    no_code_n = sum(no_code)
    no_code_isins = sorted(df.loc[df["prodcode"].isna(), "isin"].unique().tolist())


    preview_rows = []
    if dry_run:
        preview = df.drop(columns=["_seq", "_fp"]).copy()
        preview["status"] = [
            "No prodcode" if nc else ("New" if k else "Duplicate")
            for k, nc in zip(keep, no_code)
        ]
        preview_rows = to_records(preview)


    result = {
        "parsed": len(df),
        "to_insert": len(new_df),
        "duplicates_skipped": len(skipped_df) - no_code_n,
        "no_prodcode_skipped": no_code_n,
        "no_prodcode_isins": no_code_isins,
        "dry_run": dry_run,
        "rows": preview_rows,
        "skipped_sample": skipped_df[["folio_no", "isin", "traddate", "units", "amount"]]
                          .head(10).to_dict("records"),
        "inserted": 0,
        "failed": 0,
        "errors": [],
    }
    if dry_run or new_df.empty:
        return result


    records = to_records(new_df.drop(columns=["_seq", "_fp"]))
    for i in range(0, len(records), INSERT_CHUNK):
        chunk = records[i:i + INSERT_CHUNK]
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                client.table(TABLE_NAME).upsert(
                    chunk, on_conflict=PRIMARY_KEY, ignore_duplicates=True
                ).execute()
                result["inserted"] += len(chunk)
                break
            except Exception as e:
                logger.error(f"Chunk {i} attempt {attempt} failed: {e}")
                if attempt < MAX_RETRIES:
                    time.sleep(SLEEP_BETWEEN_RETRIES)
                else:
                    result["failed"] += len(chunk)
                    result["errors"].append(f"Rows {i}-{i + len(chunk)}: {e}")


    # Merge any new ISINs into isin_mapper (same refresh the CAS flow uses)
    if result["inserted"] > 0:
        try:
            result["isin_mapper_stats"] = refresh_isin_mapper(client)
        except Exception as e:
            logger.exception("isin_mapper refresh failed")
            result["isin_mapper_stats"] = {"error": str(e)}


    return result



# -------------------------------
# FLASK ROUTES
# -------------------------------
def admin_required(fn):
    """Temporary pass-through (same as CAS routes). Replace with the portal's admin check."""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        return fn(*args, **kwargs)
    return wrapper



def _run(dry_run: bool):
    f = request.files.get("file")
    if f is None:
        return jsonify({"error": "No file uploaded."}), 400
    if not (f.filename or "").lower().endswith(".xlsx"):
        return jsonify({"error": "Only .xlsx files are allowed."}), 400
    data = f.read()
    if not data:
        return jsonify({"error": "Empty file."}), 400
    if len(data) > MAX_BYTES:
        return jsonify({"error": "File too large (max 20 MB)."}), 413
    if data[:2] != b"PK":
        return jsonify({"error": "Not a valid .xlsx file."}), 400
    try:
        result = upload_manual(read_xlsx(data), dry_run=dry_run)
        return jsonify({"filename": f.filename, **result})
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 422
    except Exception as e:
        logger.exception("RTA upload failed")
        return jsonify({"error": f"Upload failed: {e}"}), 500



@manual_rta_bp.route("/rta-upload/template", methods=["GET"])
@admin_required
def rta_template():
    if not os.path.exists(TEMPLATE_PATH):
        return jsonify({"error": "Template not found."}), 404
    return send_file(TEMPLATE_PATH, mimetype=XLSX_MIME,
                     as_attachment=True, download_name="trData_template.xlsx")



@manual_rta_bp.route("/rta-upload/preview", methods=["POST"])
@admin_required
def rta_preview():
    return _run(dry_run=True)



@manual_rta_bp.route("/rta-upload/commit", methods=["POST"])
@admin_required
def rta_commit():
    return _run(dry_run=False)