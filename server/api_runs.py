"""Runs: compile + build in one request (stateless), blockers/warnings, mark-uploaded, listing."""
from __future__ import annotations

import base64
import calendar
import hashlib
import re
from datetime import date, datetime, timezone

import pandas as pd
from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from cibil_core import engine
from cibil_core.inputs import first_upload_base
from cibil_core.compile import compile_inputs
from cibil_core.profiles import detect_brand, new_brand_profile
from cibil_core.schema import ACCOUNT_COL, LoadResult

from cibil_core.store import RunStore

from .api_files import (KIND_TITLES, KINDS, LOADERS, MULTI, Upload, date_range, dates_of, file_rows, issues_json,
                        load_one, parse_overrides, read_upload, run_store)
from .auth import audit, current_user
from .db import get_db
from .masking import table_json, mask_df
from .products import add_product, all_profiles, check_new, profile_for
from .models import Run, User, utcnow

router = APIRouter()

OTHER = "_other"
APP_CYCLES = ["W1", "W2", "W3", "ME"]
CYCLE_NAMES = {"W1": "Weekly, as of 9th", "W2": "Weekly, as of 16th", "W3": "Weekly, as of 23rd", "ME": "Month end"}
MAX_FILES_PER_KIND = 20
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def today() -> date:
    return date.today()


def last_cycle_date(t: date) -> date:
    """Latest reporting day (9th / 16th / 23rd / month end) strictly before t (same as app.py)."""
    prev = (t.year, t.month - 1) if t.month > 1 else (t.year - 1, 12)
    cands = [date(y, m, d) for y, m in ((t.year, t.month), prev)
             for d in (9, 16, 23, calendar.monthrange(y, m)[1])]
    return max(c for c in cands if c < t)


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def _fmt(d: date) -> str:
    return d.strftime("%d-%m-%Y")


def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode("ascii")


# ------------------------------------------------------------------ serialisation
def run_json(db: Session, r: Run) -> dict:
    names = {u.id: u.name for u in db.scalars(select(User).where(User.id.in_([x for x in (r.created_by, r.uploaded_by) if x])))}
    return {"id": r.id, "brand_key": r.brand_key, "brand_label": r.brand_label, "cycle": r.cycle,
            "report_date": r.report_date.isoformat(), "status": r.status, "is_test": r.is_test,
            "created_by": {"id": r.created_by, "name": names.get(r.created_by)}, "created_at": _iso(r.created_at),
            "output_name": r.output_name, "output_sha256": r.output_sha256,
            "base": {"name": r.base_name, "sha256": r.base_sha256, "member_id": r.base_member,
                     "date": r.base_date.isoformat() if r.base_date else None},
            "summary": r.summary, "spec": r.spec, "inputs": r.inputs, "blockers": r.blockers, "warnings": r.warnings,
            "uploaded_by": {"id": r.uploaded_by, "name": names.get(r.uploaded_by)} if r.uploaded_by else None,
            "uploaded_at": _iso(r.uploaded_at)}


def latest_uploaded(db: Session, brand_key: str) -> Run | None:
    return db.scalars(select(Run).where(Run.brand_key == brand_key, Run.status == "uploaded")
                      .order_by(Run.uploaded_at.desc(), Run.id.desc())).first()


def hash_warning(db: Session, brand_key: str, base_sha: str) -> dict | None:
    """Base file should be the file marked as uploaded for this brand."""
    lu = latest_uploaded(db, brand_key)
    if lu is None:
        return {"level": "INFO", "code": "no_uploaded_run",
                "message": "No run is marked as uploaded for this brand yet, so the base file could not be checked."}
    if lu.output_sha256 == base_sha:
        return None
    who = db.get(User, lu.uploaded_by)
    when = lu.uploaded_at.strftime("%d-%m-%Y") if lu.uploaded_at else "?"
    return {"level": "WARNING", "code": "base_not_uploaded_file",
            "message": f"This is not the file marked as uploaded on {when} by {who.name if who else '?'}. "
                       f"The base file you used may not be what was sent to CIBIL."}


def _closing_rows(rows: list[dict], status: str) -> pd.DataFrame | None:
    """Settled (03) / written-off (02) loans in the output, as a small table (masked later by table_json)."""
    out = [{"Loan No": r.get("Curr/New Account No"), "Date Closed": r.get("Date Closed") or "",
            "Total written off": r.get("Written- off Amount (Total) ") or 0,
            "Principal written off": r.get("Written- off Principal Amount") or 0,
            "Settlement amount": r.get("Settlement Amt") or 0}
           for r in rows if r.get("Credit Facility Status") == status]
    return pd.DataFrame(out) if out else None


# ------------------------------------------------------------------ create run
def _parse_sample(txt: str) -> list[str] | None:
    return [x for x in re.split(r"[,\s;]+", (txt or "").strip()) if x] or None


def _chk(level: str, text: str, code: str = "") -> dict:
    return {"level": level, "code": code, "text": text}


@router.post("/api/runs")
def create_run(request: Request,
               brand: str = Form(...), prefixes: str = Form(""), report_date: str = Form(...), cycle: str = Form(...),
               sample_loans: str = Form(""), overrides: str = Form(""),
               first_upload: bool = Form(False), member_id: str = Form(""), short_name: str = Form(""),
               brand_name: str = Form(""), suffix: str = Form(""),
               previous: UploadFile | None = File(None),
               disbursal: list[UploadFile] = File(...), collections: list[UploadFile] = File(...),
               addresses: list[UploadFile] = File(...),
               user: User = Depends(current_user), db: Session = Depends(get_db),
               store: RunStore | None = Depends(run_store)):
    try:
        asof = date.fromisoformat(report_date)
    except ValueError:
        raise HTTPException(422, "Reporting date must be YYYY-MM-DD.")
    ov_all = parse_overrides(overrides)
    if not first_upload and previous is None:
        raise HTTPException(422, "Upload the last CIBIL file, or tick 'First upload' if this brand was never reported.")
    uploads = {"previous": [] if first_upload else [previous], "disbursal": disbursal, "collections": collections,
               "addresses": addresses}
    for k, lst in uploads.items():
        if k == "previous" and first_upload:
            continue
        if not lst or len(lst) > MAX_FILES_PER_KIND:
            raise HTTPException(422, f"{KIND_TITLES[k]}: upload between 1 and {MAX_FILES_PER_KIND} files.")

    # ---- hash every file (read from the request's temp files on disk, never copied into RAM)
    raw: dict[str, list[Upload]] = {k: [read_upload(f) for f in lst] for k, lst in uploads.items()}
    inputs_meta = [{"kind": k, "name": u.name, "size": u.size, "sha256": u.sha256} for k in KINDS for u in raw[k]]

    # ---- load
    if first_upload:      # brand never reported: blank official template, every loan in the disbursal export goes in
        prev, prev_sha, prev_name = first_upload_base(member_id, short_name), None, "(first upload)"
    else:
        pu = raw["previous"][0]
        prev_sha, prev_name = pu.sha256, pu.name
        prev = load_one("previous", pu, store=store)

    # ---- brand / profile
    # A brand that is not in the product list is added to it automatically once its file is made without blockers
    # (Anuj 2026-12-09: no tick box). new_product = (name, prefixes, code) to save after the build.
    profile, profile_err, new_product, brand_note = None, None, None, None
    if brand == OTHER and first_upload:
        try:      # same rules as "Add product": prefix must not overlap an existing product, code must be free
            nb_name = brand_name or short_name or prefixes.split(",")[0]
            nb_label, want, nb_code = check_new(db, nb_name, prefixes, suffix)
            profile = new_brand_profile(nb_label, want, nb_code)
            new_product = (nb_name, want, nb_code)
        except ValueError as e:
            profile_err = f"New brand: {e}"
    elif brand == OTHER:
        if prev.df is not None and len(prev.df):
            det = detect_brand(prev.df, prev.meta or {}, prev.source_name)
            if det["prefixes"]:
                want = [p.strip().upper() for p in prefixes.split(",") if p.strip()] or det["prefixes"]
                bad = [p for p in want if p not in det["prefixes"]]
                listed = next((p for p in all_profiles(db).values()
                               if sorted(x.upper() for x in p["account_prefixes"]) == sorted(want)), None)
                if bad:
                    profile_err = f"Prefix not found in the last CIBIL file: {', '.join(bad)}."
                elif listed:      # already a product -> run it as that product so Home tracks it
                    profile = listed
                    brand_note = f"This file is {listed['label']}, which is already in the product list - next time pick it there."
                else:             # name + code from the last CIBIL file's name (..._D2D.xlsx -> D2D), else the prefix
                    code = det["suffix"] if re.fullmatch(r"[A-Z0-9]{1,10}", det["suffix"] or "") else want[0]
                    try:
                        try:
                            nb_label, want, nb_code = check_new(db, code, want, code)
                        except ValueError as e:
                            if "already used" not in str(e):
                                raise
                            nb_label, want, nb_code = check_new(db, want[0], want, want[0])
                        profile = new_brand_profile(nb_label, want, nb_code)
                        new_product = (nb_code, want, nb_code)
                    except ValueError as e:
                        profile_err = str(e)
            else:
                profile_err = "The last CIBIL file has no payday loans (account type 69)."
        else:
            profile_err = "Upload the last CIBIL file first - brand details are read from it."
    elif profile_for(db, brand):
        profile = profile_for(db, brand)
    else:
        raise HTTPException(422, "Unknown brand.")
    pfx = tuple(profile["account_prefixes"]) if profile else None

    loaded: dict[str, LoadResult | None] = {"previous": prev}
    for kind in ("disbursal", "collections", "addresses"):
        # pfx: rows of other products are dropped while reading (memory follows the brand, not the whole export)
        results = [load_one(kind, u, (ov_all.get(kind) or {}).get(u.name), keep_prefixes=pfx, store=store)
                   for u in raw[kind]]
        for i, res in enumerate(results):          # per-file rows + date range (no customer data) for the run history
            im = next(x for x in inputs_meta if x["kind"] == kind and x["sha256"] == raw[kind][i].sha256 and "rows" not in x)
            im["rows"] = file_rows(res)
            dr = date_range(res, LOADERS[kind][2], res.prefix_skip)
            im["date_min"], im["date_max"] = (dr["min"], dr["max"]) if dr else (None, None)
        loaded[kind] = compile_inputs(kind, results, pfx, store=store)
    raw.clear()

    # ---- pre-generate checks (port of app.py Step 2); ERROR = cannot build
    checks: list[dict] = []
    if profile is None:
        checks.append(_chk("ERROR", profile_err or "Brand details are incomplete.", "brand"))
    if brand_note:
        checks.append(_chk("INFO", brand_note))
    sug = engine.suggest_cycle(asof)
    cyc = cycle if cycle in APP_CYCLES else None
    if cyc is None:
        checks.append(_chk("ERROR", "Cycle must be one of W1, W2, W3, ME.", "cycle"))
    elif sug not in APP_CYCLES:
        checks.append(_chk("ERROR", "Reporting date must be the 9th, 16th, 23rd or the last day of the month.", "cycle"))
    elif cyc != sug:
        checks.append(_chk("WARNING", f"The date {_fmt(asof)} normally means cycle {sug}. Are you sure about {cyc}?", "cycle_mismatch"))
    for kind in KINDS:
        r = loaded[kind]
        title = KIND_TITLES[kind]
        if not r.ok:
            checks.append(_chk("ERROR", f"{title}: has errors", f"file_{kind}"))
        else:
            checks.append(_chk("OK", f"{title}: OK ({r.n_rows:,} rows)"))
    if asof >= today():
        checks.append(_chk("ERROR", "Reporting date must be before today.", "date_future"))
    m = prev.meta or {}
    base_date = m.get("date_reported") if isinstance(m.get("date_reported"), date) else None
    if prev.df is not None:
        checks.append(_chk("INFO", f"Previous file belongs to member {m.get('member_id', '?')} / {m.get('short_name', '?')}. "
                                   "Make sure this is the right brand."))
    if base_date and base_date >= asof:
        checks.append(_chk("ERROR", f"Previous file date ({_fmt(base_date)}) is on or after the reporting date "
                                    f"({_fmt(asof)}). Is this the right file?", "base_date"))
    if profile is not None and prev.df is not None and ACCOUNT_COL in prev.df.columns and len(prev.df):
        acc = prev.df[ACCOUNT_COL].astype(str).str.strip().str.upper()
        if not acc.str.startswith(tuple(p.upper() for p in profile["account_prefixes"])).any():
            checks.append(_chk("ERROR", f"No account in the previous file starts with {', '.join(profile['account_prefixes'])}. "
                                        "Wrong brand or wrong file.", "base_prefix"))
    errs = [c for c in checks if c["level"] == "ERROR"]
    if errs:
        raise HTTPException(422, detail={"message": "Fix the errors below before generating.", "checks": checks,
                                         "blockers": [{"code": c["code"], "message": c["text"]} for c in errs],
                                         "files": {k: issues_json(loaded[k].issues) for k in KINDS}})

    # ---- build
    sample = _parse_sample(sample_loans)
    try:
        br = engine.build(profile, loaded["previous"], loaded["disbursal"], loaded["collections"], loaded["addresses"],
                          asof, cyc, sample)
    except ValueError as e:      # engine's own plain-English refusals
        raise HTTPException(422, detail={"message": str(e), "checks": checks, "blockers": [], "files": {}})
    s = br.summary or {}
    sp = br.spec_report or {}
    failed = int(sp.get("failed", s.get("spec_failed", 0)) or 0)

    # ---- blockers / warnings
    blockers: list[dict] = []
    if failed > 0:
        blockers.append({"code": "format_checks_failed", "message": f"{failed} format check(s) FAILED. Do not upload this file to CIBIL."})
    dl = int(s.get("duplicate_loans", 0) or 0)
    if dl:
        blockers.append({"code": "duplicate_loans", "message": f"{dl} loan number(s) appear more than once - do not upload."})
    if sample:
        blockers.append({"code": "test_mode", "message": f"Test run ({len(sample)} loan(s)): can never be marked as uploaded."})
    warnings: list[dict] = [{"level": c["level"], "code": c["code"], "message": c["text"]} for c in checks
                            if c["level"] == "WARNING"]
    for kind, col, label in (("disbursal", "disbursal_date", "Disbursal export"),
                             ("collections", "collected_date", "Collection export")):
        vals = [v for v in (dates_of(loaded[kind], col) or []) if isinstance(v, date)]
        if vals and max(vals) < asof:
            short = (asof - max(vals)).days
            warnings.append({"level": "WARNING", "code": f"stale_{kind}",
                             "message": f"{label} looks stale: latest date in it is {_fmt(max(vals))}, "
                                        f"{short} day(s) short of the reporting date {_fmt(asof)}."})
    if first_upload:
        lu = latest_uploaded(db, profile["key"])
        if lu is not None:
            warnings.append({"level": "WARNING", "code": "first_upload_but_uploaded",
                             "message": f"'First upload' was ticked, but this brand already has a file marked as uploaded "
                                        f"({lu.output_name}). Normally use that file as the base instead."})
    else:
        hw = hash_warning(db, profile["key"], prev_sha)
        if hw:
            warnings.append(hw)
    last_run = db.scalars(select(Run).where(Run.brand_key == profile["key"], Run.is_test.is_(False))
                          .order_by(Run.id.desc())).first()
    if last_run and last_run.base_member and m.get("member_id") and last_run.base_member != m.get("member_id"):
        warnings.append({"level": "WARNING", "code": "member_changed",
                         "message": f"Previous file member ID is {m.get('member_id')}, earlier runs for this brand used "
                                    f"{last_run.base_member}."})
    pc = int(s.get("pan_conflicts", 0) or 0)
    if pc:
        warnings.append({"level": "WARNING", "code": "pan_conflicts",
                         "message": f"{pc} loan number(s) have a different PAN in the last CIBIL file and the disbursal export - check the checklist."})
    if int(s.get("left_out", 0) or 0):
        warnings.append({"level": "WARNING", "code": "left_out",
                         "message": f"{int(s['left_out']):,} loan(s) were left out of the file - see the Notes."})
    # Loans carried from the last file but not in the disbursal export: no warning (Anuj 2026-12-09) - the export
    # normally covers only the current month; their status comes from the collections. Still listed in the checklist.

    out_sha = hashlib.sha256(br.template_xlsx).hexdigest()
    spec_counts = {k: int(sp.get(k, 0) or 0) for k in ("checks", "passed", "failed", "warnings", "removed_loans")}
    counts = {k: v for k, v in s.items() if isinstance(v, (int, float, str)) and not isinstance(v, bool)}
    run = Run(brand_key=profile["key"], brand_label=profile["label"], cycle=cyc, report_date=asof, status="draft",
              is_test=bool(sample), created_by=user.id, output_name=br.output_name, output_sha256=out_sha,
              base_name=prev_name, base_sha256=prev_sha, base_member=m.get("member_id"), base_date=base_date,
              summary=counts, spec=spec_counts, inputs=inputs_meta, blockers=blockers, warnings=warnings)
    db.add(run)
    db.commit()
    product_added = None
    if new_product and not blockers:      # made without blockers (a test run always has one) -> add to the list
        try:
            product_added = add_product(db, *new_product, user).key
            audit(db, "product_added", request, user=user, key=product_added, prefixes=",".join(new_product[1]))
        except ValueError as e:
            warnings.append({"level": "WARNING", "code": "product_not_saved", "message": f"Product not added to the list: {e}"})
    audit(db, "run_created", request, user=user, run_id=run.id, brand=run.brand_key, cycle=cyc,
          report_date=asof.isoformat(), test=bool(sample), blockers=[b["code"] for b in blockers],
          output_sha256=out_sha, rows=counts.get("rows"))

    # ---- response: masked tables + output files (held by the browser as Blobs)
    cl = br.checklist
    groups = sorted(cl["Group"].dropna().astype(str).unique()) if cl is not None and len(cl) and "Group" in cl.columns else []
    q = br.queries
    files = {"cibil": {"name": br.output_name, "mime": XLSX_MIME, "sha256": out_sha, "size": len(br.template_xlsx),
                       "b64": _b64(br.template_xlsx)},
             "checklist": {"name": f"Checklist_{br.output_name}", "mime": XLSX_MIME, "size": len(br.checklist_xlsx),
                           "b64": _b64(br.checklist_xlsx)}}
    if br.queries_xlsx:
        files["queries"] = {"name": f"Queries_{br.output_name}", "mime": XLSX_MIME, "size": len(br.queries_xlsx),
                            "b64": _b64(br.queries_xlsx)}
    fails = sp.get("failures")
    if isinstance(fails, pd.DataFrame) and len(fails):
        csv = fails.to_csv(index=False).encode("utf-8")
        files["spec_failures"] = {"name": f"SpecFailures_{br.output_name.rsplit('.', 1)[0]}.csv", "mime": "text/csv",
                                  "size": len(csv), "b64": _b64(csv)}
    return {
        "run": run_json(db, run), "product_added": product_added, "blockers": blockers, "warnings": warnings, "checks": checks,
        "summary": s, "spec": spec_counts, "issues": issues_json(br.issues),
        "input_issues": {k: issues_json(loaded[k].issues) for k in KINDS},
        "tables": {
            "missed": table_json(br.missed),
            "ignored_closed": table_json(br.ignored_closed),
            "not_in_disbursal": table_json(br.not_in_disbursal, 500),
            "settled": table_json(_closing_rows(br.rows, "03")),
            "written_off": table_json(_closing_rows(br.rows, "02")),
            "queries": table_json(q.drop(columns=["Query"], errors="ignore") if isinstance(q, pd.DataFrame) else None),
            "checklist": table_json(cl, 2000), "checklist_groups": groups,
            "preview": table_json(pd.DataFrame(br.rows[:20]) if br.rows else None),
        },
        "files": files,
    }


# ------------------------------------------------------------------ mark uploaded
@router.post("/api/runs/{run_id}/mark-uploaded")
def mark_uploaded(run_id: int, request: Request, file: UploadFile | None = File(None),
                  user: User = Depends(current_user), db: Session = Depends(get_db)):
    """One click marks it (Anuj 2026-12-09: no file drop). If a file is sent it must be the one this run made."""
    run = db.scalars(select(Run).where(Run.id == run_id).with_for_update()).first()
    if run is None:
        raise HTTPException(404, "Run not found.")
    up = read_upload(file) if file is not None else None
    sha, name = (up.sha256, up.name) if up is not None else (None, None)
    if run.status != "draft":
        raise HTTPException(409, f"This run is already {run.status}.")
    if run.is_test:
        raise HTTPException(400, "A test run can never be marked as uploaded.")
    if run.blockers:
        raise HTTPException(400, "This run has blockers and cannot be marked as uploaded.")
    if sha is not None and sha != run.output_sha256:
        audit(db, "mark_uploaded_rejected", request, user=user, run_id=run.id, file=name, sha256=sha)
        raise HTTPException(400, "This is not the file generated by this run (checksum differs). Upload the exact "
                                 "CIBIL file you sent to CIBIL.")
    db.execute(update(Run).where(Run.brand_key == run.brand_key, Run.cycle == run.cycle,
                                 Run.report_date == run.report_date, Run.status == "uploaded", Run.id != run.id)
               .values(status="superseded"))
    run.status, run.uploaded_by, run.uploaded_at = "uploaded", user.id, utcnow()
    db.commit()
    audit(db, "mark_uploaded", request, user=user, run_id=run.id, file=name or run.output_name,
          sha256=sha or run.output_sha256, file_checked=sha is not None)
    return run_json(db, run)


# ------------------------------------------------------------------ listing
@router.get("/api/runs")
def list_runs(brand: str | None = None, status: str | None = None, month: str | None = None, limit: int = 200,
              user: User = Depends(current_user), db: Session = Depends(get_db)):
    q = select(Run)
    if brand:
        q = q.where(Run.brand_key == brand)
    if status:
        q = q.where(Run.status == status)
    if month:
        try:
            y, mo = (int(x) for x in month.split("-"))
            q = q.where(Run.report_date >= date(y, mo, 1), Run.report_date <= date(y, mo, calendar.monthrange(y, mo)[1]))
        except (ValueError, calendar.IllegalMonthError):
            raise HTTPException(422, "month must be YYYY-MM.")
    rows = db.scalars(q.order_by(Run.id.desc()).limit(max(1, min(limit, 500)))).all()
    return {"runs": [run_json(db, r) for r in rows]}


@router.get("/api/runs/{run_id}")
def get_run(run_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    run = db.get(Run, run_id)
    if run is None:
        raise HTTPException(404, "Run not found.")
    return run_json(db, run)
