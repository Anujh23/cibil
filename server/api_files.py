"""POST /api/files/inspect - read one file with the right loader and report what was found. Nothing is stored."""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path

import pandas as pd
from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from sqlalchemy.orm import Session

from cibil_core import inputs
from cibil_core.compile import compile_inputs
from cibil_core.profiles import detect_brand
from cibil_core.schema import ADDRESS_COLUMNS, COLLECTION_COLUMNS, DISBURSAL_COLUMNS, Issue, LoadResult

from .auth import audit, current_user
from .db import get_db
from .models import User
from .products import profile_for

router = APIRouter()

def _upload_mb() -> int:
    raw = (os.environ.get("MAX_UPLOAD_MB") or "500").strip()
    if not raw.isdigit() or not 1 <= int(raw) <= 2000:
        raise RuntimeError("MAX_UPLOAD_MB must be a whole number of MB between 1 and 2000 (default 500).")
    return int(raw)


MAX_UPLOAD_MB = _upload_mb()               # all files of ONE request together (the run sends every file at once)
MAX_UPLOAD = MAX_UPLOAD_MB * 1024 * 1024

LOADERS = {"disbursal": ("load_disbursal", DISBURSAL_COLUMNS, "disbursal_date"),
           "collections": ("load_collections", COLLECTION_COLUMNS, "collected_date"),
           "addresses": ("load_addresses", ADDRESS_COLUMNS, None)}
KINDS = ["previous", "disbursal", "collections", "addresses"]
KIND_TITLES = {"previous": "Last uploaded CIBIL file", "disbursal": "Disbursal export",
               "collections": "Collection export", "addresses": "CIBIL data / address report"}
MULTI = {"disbursal", "collections", "addresses"}
READ_FAIL = "We could not read this file. Check it is the right export and is not password protected."


class NamedBytes(io.BytesIO):
    def __init__(self, data: bytes, name: str):
        super().__init__(data)
        self.name = name


def clean_name(name: str | None) -> str:
    return Path(str(name or "file").replace("\\", "/")).name[:200] or "file"


def read_upload(up: UploadFile) -> tuple[bytes, str, str]:
    data = up.file.read()
    return data, hashlib.sha256(data).hexdigest(), clean_name(up.filename)


def load_one(kind: str, data: bytes, name: str, overrides: dict | None = None) -> LoadResult:
    """Never raises. Mirrors app.load_cached (without the cache)."""
    try:
        f = NamedBytes(data, name)
        if kind == "previous":
            return inputs.load_previous(f)
        return getattr(inputs, LOADERS[kind][0])(f, overrides or None)
    except Exception:  # noqa: BLE001 - details deliberately dropped (may hold customer values)
        return LoadResult(kind=kind, source_name=name, df=None, issues=[Issue("ERROR", kind, READ_FAIL)])


def issues_json(issues: list[Issue], loan_cap: int = 200) -> list[dict]:
    return [{"level": i.level, "file": i.file, "message": i.message, "loan_count": len(i.loans or []),
             "loans": [str(x) for x in (i.loans or [])[:loan_cap]]} for i in issues]


def missing_required(kind: str, res: LoadResult) -> list[str]:
    cols = LOADERS[kind][1] if kind in LOADERS else None
    if not cols or not any(i.level == "ERROR" for i in res.issues):
        return []
    return [c for c, req, _t, _a in cols if req and c not in (res.mapping or {})]


def date_range(df: pd.DataFrame | None, col: str | None) -> dict | None:
    if df is None or col is None or col not in df.columns:
        return None
    vals = [v for v in df[col].tolist() if hasattr(v, "year") and not pd.isna(v)]
    if not vals:
        return None
    return {"min": min(vals).isoformat(), "max": max(vals).isoformat()}


def parse_overrides(raw: str | None) -> dict:
    if not raw:
        return {}
    try:
        v = json.loads(raw)
    except ValueError:
        raise HTTPException(422, "Column overrides must be valid JSON.")
    if not isinstance(v, dict):
        raise HTTPException(422, "Column overrides must be a JSON object.")
    return v


def status_of(res: LoadResult) -> str:
    if res.df is None or any(i.level == "ERROR" for i in res.issues):
        return "errors"
    return "warnings" if any(i.level == "WARNING" for i in res.issues) else "ok"


def detected_brand_json(res: LoadResult) -> dict | None:
    if res.df is None or not len(res.df):
        return None
    d = detect_brand(res.df, res.meta or {}, res.source_name)
    return {"label": d["label"], "prefixes": d["prefixes"], "suffix": d["suffix"], "rows": d["rows"],
            "skipped": {p or "(no prefix)": {"rows": n, "account_type": t} for p, (n, t) in d["skipped"].items()},
            "known_brand": d["known_brand"]}


@router.post("/api/files/inspect")
def inspect(request: Request, kind: str = Form(...), brand: str = Form(""), overrides: str = Form(""),
            file: UploadFile = File(...), user: User = Depends(current_user), db: Session = Depends(get_db)):
    if kind not in KINDS:
        raise HTTPException(422, "Unknown file kind.")
    data, sha, name = read_upload(file)
    ov = parse_overrides(overrides)
    res = load_one(kind, data, name, ov if kind != "previous" else None)
    issues = list(res.issues)
    rows = 0 if res.df is None else len(res.df)
    bprof = profile_for(db, brand)
    if kind in MULTI and bprof and res.df is not None:
        # cross-product guard (compile_inputs does it for a single file too, as in the app)
        comb = compile_inputs(kind, [res], tuple(bprof["account_prefixes"]))
        issues += [i for i in comb.issues if str(i.file).endswith("(combined)")]
        rows = 0 if comb.df is None else len(comb.df)
        res_for_range = comb
    else:
        res_for_range = res
    out = {"kind": kind, "name": name, "size": len(data), "sha256": sha, "rows": rows,
           "status": "errors" if any(i.level == "ERROR" for i in issues) or res.df is None
           else ("warnings" if any(i.level == "WARNING" for i in issues) else "ok"),
           "issues": issues_json(issues), "mapping": res.mapping or {}, "header_row": res.header_row,
           "date_range": date_range(res_for_range.df, LOADERS[kind][2] if kind in LOADERS else None),
           "missing_required": missing_required(kind, res), "meta": None, "detected_brand": None,
           "source_columns": []}
    if out["missing_required"]:
        try:
            out["source_columns"] = list(inputs.source_columns(NamedBytes(data, name)))
        except Exception:  # noqa: BLE001
            out["source_columns"] = []
    if kind == "previous" and res.meta:
        m = res.meta
        d = m.get("date_reported")
        out["meta"] = {"member_id": m.get("member_id"), "short_name": m.get("short_name"), "cycle": m.get("cycle"),
                       "date_reported": d.isoformat() if hasattr(d, "isoformat") else None}
        out["detected_brand"] = detected_brand_json(res)
    audit(db, "inspect", request, user=user, file=name, sha256=sha, kind=kind, size=len(data))
    return out
