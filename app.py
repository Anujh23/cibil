"""CIBIL file generator - web UI (Streamlit). Files hold customer PII: login required, in-memory only, masked previews."""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import time
import traceback
from datetime import date, timedelta

import pandas as pd
import streamlit as st

from cibil_core import engine, inputs
from cibil_core.compile import compile_inputs
from cibil_core.profiles import PROFILES, detect_brand, get_profile, new_brand_profile
from cibil_core.schema import (ACCOUNT_COL, ADDRESS_COLUMNS, COLLECTION_COLUMNS, DISBURSAL_COLUMNS,
                               Issue, LoadResult)

st.set_page_config(page_title="CIBIL File Generator", page_icon="📄", layout="wide")

IDLE_TIMEOUT_S = 30 * 60
OTHER = "Other payday brand"
APP_CYCLES = ["W1", "W2", "W3", "ME"]   # Anuj 2026-12-04: only the routine cycles (DL/AH/DC/RR removed)
CYCLE_NAMES = {  # UCRF v3.74 p.14 - Reporting Cycle
    "W1": "Weekly, as of 9th", "W2": "Weekly, as of 16th", "W3": "Weekly, as of 23rd", "ME": "Month end",
}


def last_cycle_date(today: date) -> date:
    """Latest reporting day (9th / 16th / 23rd / month end) strictly before today."""
    import calendar
    prev = (today.year, today.month - 1) if today.month > 1 else (today.year - 1, 12)
    cands = [date(y, m, d) for y, m in ((today.year, today.month), prev)
             for d in (9, 16, 23, calendar.monthrange(y, m)[1])]
    return max(c for c in cands if c < today)
KINDS = {  # kind -> (title, help, loader, canonical columns)
    "previous": ("Last uploaded CIBIL file", "The last CIBIL file you sent (week or month). We carry its accounts forward.",
                 None, None),
    "disbursal": ("Disbursal export", "Full loan book export with Status (every loan, not just this month).",
                  "load_disbursal", DISBURSAL_COLUMNS),
    "collections": ("Collection export", "All payments received (the full collection export).",
                    "load_collections", COLLECTION_COLUMNS),
    "addresses": ("CIBIL data / address report", "The CIBIL data report with customer address, pincode and state.",
                  "load_addresses", ADDRESS_COLUMNS),
}
ORDER = ["previous", "disbursal", "collections", "addresses"]
LABELS = {"a": "previous", "b": "disbursal", "c": "collections", "d": "addresses"}


# ------------------------------------------------------------------ helpers
def _secrets_get(key, default=None):
    try:
        return st.secrets[key]
    except Exception:
        return default


def _configured_auth():
    pw = _secrets_get("APP_PASSWORD") or os.environ.get("CIBIL_APP_PASSWORD")
    users = _secrets_get("users")
    try:
        users = dict(users) if users else {}
    except Exception:
        users = {}
    return (str(pw) if pw else None), {str(k): str(v) for k, v in users.items()}


def _eq(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def _wipe():
    """Drop everything except nothing - used by logout / timeout / new run."""
    for k in list(st.session_state.keys()):
        del st.session_state[k]


def login_gate() -> None:
    pw, users = _configured_auth()
    if not pw and not users:
        st.error("No password set - do not host like this. (Fine for local testing only.)")
        st.session_state["auth_ok"] = True
        st.session_state["last_active"] = time.time()
        return
    now = time.time()
    if st.session_state.get("auth_ok"):
        if now - st.session_state.get("last_active", now) > IDLE_TIMEOUT_S:
            _wipe()
            st.session_state["timed_out"] = True
        else:
            st.session_state["last_active"] = now
            return
    st.title("CIBIL File Generator")
    if st.session_state.pop("timed_out", False):
        st.warning("You were logged out after 30 minutes of inactivity. Please log in again.")
    with st.form("login"):
        user = st.text_input("Username") if users else ""
        pwd = st.text_input("Password", type="password")
        go = st.form_submit_button("Log in")
    if go:
        ok = False
        if users:
            for u, p in users.items():
                if _eq(user, u) and _eq(pwd, p):
                    ok = True
            if pw and _eq(pwd, pw) and not user:
                ok = True
        elif pw:
            ok = _eq(pwd, pw)
        if ok:
            st.session_state["auth_ok"] = True
            st.session_state["last_active"] = time.time()
            st.session_state["user"] = user
            st.rerun()
        else:
            time.sleep(1)  # slow down guessing
            st.error("Wrong username or password.")
    st.stop()


# ---- PII masking
def mask_mobile(v) -> str:
    s = re.sub(r"\D", "", str(v or ""))
    return s[:2] + "x" * max(len(s) - 4, 0) + s[-2:] if len(s) > 4 else "xxxx" if s else ""


def mask_pan(v) -> str:
    s = str(v or "").strip()
    return s[:3] + "x" * (len(s) - 6) + s[-3:] if len(s) > 6 else "xxxx" if s else ""


def mask_email(v) -> str:
    s = str(v or "").strip()
    if "@" not in s:
        return "xx" if s else ""
    a, d = s.split("@", 1)
    return a[:2] + "xxx@" + d


def mask_text(v, keep: int = 1) -> str:
    s = str(v or "").strip()
    return s[:keep] + "xxx" if s else ""


def _masker(col: str):
    c = col.lower()
    if "email" in c:
        return mask_email
    if "mobile" in c or "telephone" in c or "phone" in c:
        return mask_mobile
    if re.search(r"\bpan\b|income tax|passport|voter|driving|ration|universal id|aadh?aa?r|ckyc|\bid number", c):
        return mask_pan
    if "address" in c or c in ("city", "pincode", "pin code"):
        return lambda v: mask_text(v, 4)
    if "name" in c and "account" not in c and "short" not in c:
        return mask_text
    if "birth" in c or c == "dob":
        return lambda v: "xx/xx/xxxx" if str(v or "").strip() else ""
    return None


def mask_df(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    for col in out.columns:
        m = _masker(str(col))
        if m is not None:
            out[col] = out[col].map(lambda v, m=m: "" if v is None or (isinstance(v, float) and pd.isna(v)) else m(v))
    return out.astype(str)


# ---- issues
def show_issues(issues: list[Issue], prefix: str = "") -> None:
    for i in issues:
        txt = f"{prefix}{i.message}"
        if i.loans:
            txt += f"  ({len(i.loans)} loan(s))"
        if i.level == "ERROR":
            st.error(txt, icon="❌")
        elif i.level == "WARNING":
            st.warning(txt, icon="⚠️")
        else:
            st.caption(f"ℹ️ {txt}")
        if i.loans:
            with st.expander(f"Show loan numbers - {i.message[:60]}", expanded=False):
                st.write(", ".join(map(str, i.loans[:200])) + (" ..." if len(i.loans) > 200 else ""))


# ---- loading with cache
def _fid(f) -> str:
    fid = getattr(f, "file_id", None)
    if fid:
        return f"{fid}:{f.name}:{f.size}"
    return f"{f.name}:{f.size}:{hashlib.sha1(f.getvalue()).hexdigest()}"


def _err_result(kind, name, msg, tb=None) -> LoadResult:
    r = LoadResult(kind=kind, source_name=name, df=None, issues=[Issue("ERROR", kind, msg)])
    r.meta["trace"] = tb
    return r


def _ov_key(brand_key: str, kind: str, f):
    """Column overrides are remembered per brand, file kind and file name (multi-file uploads differ)."""
    return (brand_key, kind) if kind == "previous" else (brand_key, kind, f.name)


def load_cached(kind: str, f, brand_key: str) -> LoadResult:
    ov = st.session_state.setdefault("overrides", {}).get(_ov_key(brand_key, kind, f)) or None
    sig = (_fid(f), tuple(sorted(ov.items())) if ov else ())
    cache = st.session_state.setdefault("loads", {})
    ckey = kind if kind == "previous" else (kind, _fid(f))
    hit = cache.get(ckey)
    if hit and hit[0] == sig:
        return hit[1]
    try:
        f.seek(0)
        if kind == "previous":
            res = inputs.load_previous(f)
        else:
            res = getattr(inputs, KINDS[kind][2])(f, ov)
    except Exception as e:  # noqa: BLE001
        res = _err_result(kind, f.name, "We could not read this file. Check it is the right export and is not password protected.",
                          traceback.format_exc())
    cache[ckey] = (sig, res)
    return res


def missing_required(kind: str, res: LoadResult) -> list[str]:
    cols = KINDS[kind][3]
    if not cols or not any(i.level == "ERROR" for i in res.issues):
        return []
    return [c for c, req, _t, _a in cols if req and c not in (res.mapping or {})]


MULTI = {"disbursal", "collections", "addresses"}   # several files allowed -> combined (compile_inputs)


def file_block(kind: str, brand_key: str, run_id: int, prefixes):
    """Uploader for one kind. Returns (signature, LoadResult) or None. Multi-file kinds are combined and checked
    against the brand's account prefix so no other product's loans get mixed in."""
    title, helptxt, _l, cols = KINDS[kind]
    letter = {v: k for k, v in LABELS.items()}[kind]
    multi = kind in MULTI
    up = st.file_uploader(f"({letter}) {title}", type=["xlsx", "xls", "csv"], help=helptxt, key=f"up_{kind}_{run_id}",
                          accept_multiple_files=multi)
    st.caption(helptxt + (" You can add several files - they are combined." if multi else ""))
    files = list(up or []) if multi else ([up] if up is not None else [])
    cache = st.session_state.setdefault("loads", {})
    if multi:   # forget files that were removed from the uploader
        keep = {(kind, _fid(f)) for f in files}
        for k in [k for k in cache if isinstance(k, tuple) and k[0] == kind and k not in keep]:
            cache.pop(k, None)
    if not files:
        if kind == "previous":
            cache.pop("previous", None)
        return None
    results = []
    for f in files:
        results.append(_file_result(kind, f, brand_key, run_id, multi))
    ovs = st.session_state.get("overrides", {})
    sig = tuple((_fid(f), tuple(sorted((ovs.get(_ov_key(brand_key, kind, f)) or {}).items()))) for f in files)
    if not multi:
        return sig, results[0]
    combined = compile_inputs(kind, results, prefixes)
    own = [i for i in combined.issues if str(i.file).endswith("(combined)")]
    if own:
        show_issues(own)
    if combined.df is not None and len(files) > 1:
        st.caption(f"Using {len(combined.df):,} rows from {len(files)} files.")
    return sig, combined


def _file_result(kind: str, f, brand_key: str, run_id: int, multi: bool) -> LoadResult:
    """Read one file and show its status, detected columns, findings and column fixing."""
    with st.spinner(f"Reading {f.name} ..."):
        res = load_cached(kind, f, brand_key)
    n = 0 if res.df is None else len(res.df)
    has_err = any(i.level == "ERROR" for i in res.issues)
    has_warn = any(i.level == "WARNING" for i in res.issues)
    if has_err or res.df is None:
        st.error(f"{f.name}: problem found - {n:,} rows read", icon="❌")
    elif has_warn:
        st.warning(f"{f.name}: {n:,} rows found, with warnings", icon="⚠️")
    else:
        st.success(f"{f.name}: {n:,} rows found", icon="✅")
    if kind == "previous" and res.meta:
        m = res.meta
        d = m.get("date_reported")
        st.info(f"Member ID **{m.get('member_id', '?')}** | Short name **{m.get('short_name', '?')}** | "
                f"Cycle **{m.get('cycle', '?')}** | Date **{d.strftime('%d-%m-%Y') if hasattr(d, 'strftime') else d}**")
    if res.mapping:
        with st.expander("Columns we detected"):
            st.table(pd.DataFrame({"We need": list(res.mapping.keys()), "Found in your file": list(res.mapping.values())}))
    show_issues(res.issues)
    if res.meta.get("trace"):
        with st.expander("Technical details"):
            st.code(res.meta["trace"])
    miss = missing_required(kind, res)
    if miss:
        st.markdown("**Some columns were not found. Pick the right column from your file:**")
        try:
            f.seek(0)
            src = list(inputs.source_columns(f))
        except Exception:  # noqa: BLE001
            src = []
        choice = {}
        wid = hashlib.sha1(_fid(f).encode()).hexdigest()[:8]      # unique widget keys per uploaded file
        for c in miss:
            choice[c] = st.selectbox(f"{f.name}: which column is '{c}'?", ["(select)"] + src,
                                     key=f"ov_{kind}_{c}_{wid}_{run_id}")
        if st.button("Re-read with these columns", key=f"reread_{kind}_{wid}_{run_id}"):
            chosen = {c: v for c, v in choice.items() if v != "(select)"}
            if chosen:
                store = st.session_state.setdefault("overrides", {})
                okey = _ov_key(brand_key, kind, f)
                cur = dict(store.get(okey) or {})
                cur.update(chosen)
                store[okey] = cur
                st.rerun()
            else:
                st.warning("Select at least one column first.")
    return res


# ------------------------------------------------------------------ main
login_gate()

with st.sidebar:
    st.header("Run settings")
    product_types = sorted({get_profile(k)["product_type"] for k in PROFILES})
    product = st.selectbox("Product type", product_types,
                           help="Only payday (single repayment / bullet) loans are supported. EMI products such as "
                                "Cashpey need separate rules and are not in this tool.")
    brand_opts = [p["label"] for k, p in PROFILES.items() if get_profile(k)["product_type"] == product] + [OTHER]
    brand_label = st.selectbox("Brand", brand_opts)
    profile, profile_err, detected = None, None, None
    if brand_label == OTHER:
        # brand details come from the last uploaded CIBIL file (Step 1 (a)) - nothing to type
        hit = st.session_state.get("loads", {}).get("previous")
        prev_res = hit[1] if hit else None
        if prev_res is not None and prev_res.df is not None and len(prev_res.df):
            detected = detect_brand(prev_res.df, prev_res.meta or {}, prev_res.source_name)
            if detected["prefixes"]:
                chosen = detected["prefixes"]
                if len(chosen) > 1:
                    chosen = st.multiselect("Payday brands found in the last file", detected["prefixes"],
                                            default=detected["prefixes"],
                                            help="Account-number prefixes of the payday loans in the last CIBIL file.")
                if chosen:
                    profile = new_brand_profile(detected["label"], chosen, detected["suffix"])
                    st.success(f"From the last CIBIL file:  \n**Brand:** {detected['label']}  \n"
                               f"**Account numbers starting:** {', '.join(chosen)} "
                               f"({sum(detected['rows'][p] for p in chosen):,} payday loans)  \n"
                               f"**File suffix:** {detected['suffix']}", icon="📄")
                    if detected["skipped"]:
                        st.caption("Skipped (not payday): " + ", ".join(
                            f"{p or '(no prefix)'} - {n:,} loans (type {t})" for p, (n, t) in detected["skipped"].items()))
                    if detected["known_brand"]:
                        st.caption(f"Tip: this looks like **{detected['known_brand']}** - you can also pick it "
                                   "in Brand.")
                else:
                    profile_err = "Pick at least one payday brand from the last file."
            else:
                profile_err = "The last CIBIL file has no payday loans (account type 69)."
        else:
            st.info("Upload the last CIBIL file in Step 1 (a). Brand name, account prefix and file suffix are read "
                    "from it.")
            profile_err = "Upload the last CIBIL file first - brand details are read from it."
        brand_key = "_other"
    else:
        key = next(k for k, p in PROFILES.items() if p["label"] == brand_label)
        profile = get_profile(key)
        brand_key = profile["key"]

    yday = date.today() - timedelta(days=1)
    asof = st.date_input("Reporting date", value=last_cycle_date(date.today()), max_value=yday, format="DD/MM/YYYY",
                         help="Must be a reporting day: the 9th (W1), 16th (W2), 23rd (W3) or the last day of the "
                              "month (ME). The latest one is filled in for you.")
    sug = engine.suggest_cycle(asof)
    if sug in APP_CYCLES:
        cycle = st.selectbox("Cycle", APP_CYCLES, index=APP_CYCLES.index(sug), key=f"cycle_{asof}",
                             format_func=lambda c: f"{c} - {CYCLE_NAMES[c]}",
                             help="Picked automatically from the reporting date.")
        if cycle != sug:
            st.warning(f"The date {asof:%d-%m-%Y} normally means cycle {sug}. Are you sure about {cycle}?")
    else:
        cycle = None
        st.error(f"{asof:%d-%m-%Y} is not a reporting day. Pick the 9th, 16th, 23rd or the last day of the month.")
    sample_txt = st.text_area("Test with a few loans (optional)", height=90,
                              help="Paste loan numbers (one per line or comma separated) to build a small test file only.")
    sample_loans = [x for x in re.split(r"[,\s;]+", sample_txt.strip()) if x] or None
    st.divider()
    if st.session_state.get("user"):
        st.caption(f"Logged in as {st.session_state['user']}")
    if st.button("Log out"):
        _wipe()
        st.rerun()
    if st.button("Start new run"):
        rid = st.session_state.get("run_id", 0) + 1
        auth = {k: st.session_state[k] for k in ("auth_ok", "last_active", "user") if k in st.session_state}
        _wipe()
        st.session_state.update(auth)
        st.session_state["run_id"] = rid
        st.rerun()

run_id = st.session_state.setdefault("run_id", 0)
st.title("CIBIL File Generator")
if profile_err:
    st.warning(profile_err)

# ---- Step 1
st.header("Step 1 - Upload files")
st.caption("Files are processed in memory only and are never saved on the server.")
loaded: dict[str, LoadResult | None] = {}
names: dict[str, tuple] = {}
cols2 = st.columns(2)
for idx, kind in enumerate(ORDER):
    with cols2[idx % 2]:
        with st.container(border=True):
            out = file_block(kind, brand_key, run_id,
                             tuple(profile["account_prefixes"]) if profile else None)
            loaded[kind] = out[1] if out else None
            names[kind] = out[0] if out else None

# "Other payday brand": details are read from the previous file in the sidebar, which renders before Step 1.
# If the previous file was just uploaded/replaced, rerun once so the sidebar shows the detected brand.
if brand_label == OTHER:
    pr = loaded.get("previous")
    now_det = detect_brand(pr.df, pr.meta or {}, pr.source_name)["prefixes"] if (pr is not None and pr.df is not None
                                                                              and len(pr.df)) else None
    shown = detected["prefixes"] if detected else None
    if now_det != shown:
        st.rerun()

# ---- Step 2
st.header("Step 2 - Check")
blockers = 0
checks: list[tuple[str, str]] = []  # (level, text)
if profile is None:
    checks.append(("ERROR", "Brand details are incomplete (see sidebar)."))
if cycle is None:
    checks.append(("ERROR", "Reporting date must be the 9th, 16th, 23rd or the last day of the month (see sidebar)."))
for kind in ORDER:
    r = loaded[kind]
    title = KINDS[kind][0]
    if r is None:
        checks.append(("ERROR", f"{title}: not uploaded yet"))
    elif not r.ok:
        checks.append(("ERROR", f"{title}: has errors - fix above"))
    else:
        checks.append(("OK", f"{title}: OK ({len(r.df):,} rows)"))
if asof >= date.today():
    checks.append(("ERROR", "Reporting date must be before today."))
prev = loaded["previous"]
if prev is not None and prev.df is not None:
    m = prev.meta or {}
    checks.append(("INFO", f"Previous file belongs to member {m.get('member_id', '?')} / {m.get('short_name', '?')}. "
                           "Make sure this is the right brand."))
    d = m.get("date_reported")
    if isinstance(d, date) and d >= asof:
        checks.append(("WARNING", f"Previous file date ({d:%d-%m-%Y}) is on or after the reporting date ({asof:%d-%m-%Y}). Is this the right file?"))
    if profile is not None and ACCOUNT_COL in prev.df.columns and len(prev.df):
        pf = tuple(profile["account_prefixes"])
        acc = prev.df[ACCOUNT_COL].astype(str).str.strip().str.upper()
        if not acc.str.startswith(pf).any():
            checks.append(("WARNING", f"No account in the previous file starts with {', '.join(pf)}. You may have picked the wrong brand."))
for lvl, txt in checks:
    {"OK": lambda t: st.success(t, icon="✅"), "ERROR": lambda t: st.error(t, icon="❌"),
     "WARNING": lambda t: st.warning(t, icon="⚠️"), "INFO": lambda t: st.info(t)}[lvl](txt)
blockers = sum(1 for l, _ in checks if l == "ERROR")

# ---- Step 3
st.header("Step 3 - Generate")
cur_sig = (brand_key, str(asof), cycle, tuple(sample_loans or ()), tuple(names[k] for k in ORDER),
           tuple(profile["account_prefixes"]) if profile else ())
if st.session_state.get("result_sig") != cur_sig and "result" in st.session_state:
    st.session_state.pop("result", None)
    st.session_state["stale"] = True
if sample_loans:
    st.info(f"Test mode: only {len(sample_loans)} loan(s) will be built; file name will carry _SAMPLE.")
if st.button("Generate CIBIL file", type="primary", disabled=blockers > 0):
    st.session_state.pop("stale", None)
    try:
        with st.spinner("Building the file - this can take a minute for a large book ..."):
            br = engine.build(profile, loaded["previous"], loaded["disbursal"], loaded["collections"],
                              loaded["addresses"], asof, cycle, sample_loans)
        st.session_state["result"] = br
        st.session_state["result_sig"] = cur_sig
    except Exception:  # noqa: BLE001
        st.session_state.pop("result", None)
        st.error("Something went wrong while building the file. Nothing was produced. "
                 "Please check the files and settings, or share the technical details with the analyst.")
        with st.expander("Technical details"):
            st.code(traceback.format_exc())
if blockers:
    st.caption("Generate is disabled until all errors above are fixed.")
elif st.session_state.get("stale"):
    st.info("Inputs changed since the last run. Click Generate again.")

br = st.session_state.get("result")
if br is not None:
    s = br.summary or {}
    q = getattr(br, "queries", None)
    if isinstance(q, pd.DataFrame) and len(q):
        n_cust = q["Loan No"].nunique()
        st.error(f"**Query raised: {n_cust} customer(s) paid us this period but are missing from the disbursal export "
                 f"and the last CIBIL file.** Their loans cannot be reported. Please send this list to the CRM team, "
                 f"ask them to provide these customers' data in the disbursal sheet, then upload the new disbursal "
                 f"export and click Generate again.", icon="❓")
        st.dataframe(mask_df(q.drop(columns=["Query"], errors="ignore")), width="stretch", hide_index=True)
        st.download_button("Download query list for CRM", getattr(br, "queries_xlsx", b"") or
                           q.to_csv(index=False).encode("utf-8"),
                           file_name=f"Queries_{br.output_name}" if getattr(br, "queries_xlsx", b"")
                           else f"Queries_{br.output_name.rsplit('.', 1)[0]}.csv")
    ms = getattr(br, "missed", None)
    if isinstance(ms, pd.DataFrame) and len(ms):
        st.warning(f"**{len(ms)} loan(s) are not closed in the disbursal sheet, but were NOT in the last CIBIL file.** "
                   f"Check these loans. 'Reported As' shows how each one goes in this file. "
                   f"A line that says 'NOT in file' needs its missing data fixed first.", icon="🔎")
        st.dataframe(mask_df(ms), width="stretch", hide_index=True)
    ig = getattr(br, "ignored_closed", None)
    if isinstance(ig, pd.DataFrame) and len(ig):
        with st.expander(f"{len(ig)} loan(s) ignored: not in the last CIBIL file and closed by the reporting date"):
            st.dataframe(mask_df(ig), width="stretch", hide_index=True)
    st.subheader("Summary")
    keys = [("rows", "Rows"), ("open", "Open"), ("closed", "Closed"), ("settled", "Settled"), ("written_off", "Written off"),
            ("carried_forward", "Carried forward"), ("new_loans", "New loans"), ("overdue_rows", "Overdue rows")]
    mc = st.columns(len(keys))
    for c, (k, lab) in zip(mc, keys):
        c.metric(lab, f"{s[k]:,}" if isinstance(s.get(k), (int, float)) else str(s.get(k, "-")))
    sp = br.spec_report or {}
    failed = int(sp.get("failed", s.get("spec_failed", 0)) or 0)
    passed = sp.get("passed")
    m1, m2 = st.columns(2)
    m1.metric("Format checks passed", f"{passed:,}" if isinstance(passed, int) else str(s.get("spec_checks", "-")))
    m2.metric("Format checks failed", f"{failed:,}")
    st.subheader("Data checks")
    dl, pc = int(s.get("duplicate_loans", 0) or 0), int(s.get("pan_conflicts", 0) or 0)
    (st.success if dl == 0 else st.error)(
        "No duplicate loan numbers in the file." if dl == 0 else f"{dl} loan number(s) appear more than once - do not "
                                                                 f"upload.", icon="✅" if dl == 0 else "❌")
    (st.success if pc == 0 else st.warning)(
        "Every loan number has one PAN." if pc == 0 else f"{pc} loan number(s) have a different PAN in the last CIBIL "
                                                         f"file and the disbursal export - check the checklist.",
        icon="✅" if pc == 0 else "⚠️")
    if s.get("repeat_pan_customers"):
        st.caption(f"ℹ️ {s['repeat_pan_customers']:,} customer(s) have more than one loan (same PAN) - allowed, repeat "
                   f"customers.")
    st.caption(f"ℹ️ Taken from the last CIBIL file (dated {s.get('previous_date', '?')}): "
               f"{s.get('carried_forward', 0):,} open loans carried forward; {s.get('dropped_closed_in_previous', 0):,} "
               f"closed in that file and {s.get('closed_earlier_not_shown', 0):,} closed in earlier files are not "
               f"shown again.")
    if br.issues:
        st.subheader("Notes from the build")
        show_issues(br.issues)
    st.subheader("Checklist (internal review)")
    cl = br.checklist
    if cl is not None and len(cl):
        if "Group" in cl.columns:
            groups = sorted(cl["Group"].dropna().astype(str).unique())
            pick = st.multiselect("Group", groups, default=groups)
            cl_view = cl[cl["Group"].astype(str).isin(pick)]
        else:
            cl_view = cl
        st.dataframe(mask_df(cl_view.head(5000)), width="stretch", hide_index=True)
        if len(cl_view) > 5000:
            st.caption(f"Showing first 5,000 of {len(cl_view):,} rows. Download the checklist for everything.")
    with st.expander("Preview first 20 rows of the CIBIL file (personal data hidden)"):
        if br.rows:
            st.dataframe(mask_df(pd.DataFrame(br.rows[:20])), width="stretch", hide_index=True)

    # ---- Step 4
    st.header("Step 4 - Download")
    if failed > 0:
        st.error(f"{failed} format check(s) FAILED. Do not upload this file to CIBIL until the analyst has looked at "
                 "the failure list below.", icon="🚫")
    if int(s.get("duplicate_loans", 0) or 0):
        st.error("The file has duplicate loan numbers. Do not upload it - tell the analyst.", icon="🚫")
    st.warning("Upload ONLY the CIBIL file to CIBIL. The checklist is for internal review - never send it outside.", icon="⚠️")
    d1, d2, d3 = st.columns(3)
    xl = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    d1.download_button("Download CIBIL file", br.template_xlsx, file_name=br.output_name, mime=xl, type="primary")
    d2.download_button("Download checklist (internal)", br.checklist_xlsx,
                       file_name=f"Checklist_{br.output_name}", mime=xl)
    fails = sp.get("failures")
    if isinstance(fails, pd.DataFrame) and len(fails):
        d3.download_button("Download failed checks (CSV)", fails.to_csv(index=False).encode("utf-8"),
                           file_name=f"SpecFailures_{br.output_name.rsplit('.', 1)[0]}.csv", mime="text/csv")
