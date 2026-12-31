"""POST /api/files/inspect - read one file with the right loader and report what was found. Nothing is stored."""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
from pathlib import Path

import pandas as pd
from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from sqlalchemy.orm import Session

from cibil_core import inputs
from cibil_core.compile import compile_inputs
from cibil_core.profiles import detect_brand
from cibil_core.schema import ADDRESS_COLUMNS, COLLECTION_COLUMNS, DISBURSAL_COLUMNS, Issue, LoadResult
from cibil_core.store import RunStore, remove_stale

from .auth import audit, current_user
from .db import get_db
from .models import User
from .products import profile_for

router = APIRouter()

def _upload_mb() -> int:
    raw = (os.environ.get("MAX_UPLOAD_MB") or "0").strip()
    if not raw.isdigit() or int(raw) > 1_000_000:
        raise RuntimeError("MAX_UPLOAD_MB must be a whole number of MB (0 = no limit, the default).")
    return int(raw)


# All files of ONE request together (the run sends every file at once). Uploads are kept on disk, not in RAM, so the
# limit only protects the server's disk. 0 = no limit (default, Anuj 2026-12-31).
MAX_UPLOAD_MB = _upload_mb()
MAX_UPLOAD: int | None = MAX_UPLOAD_MB * 1024 * 1024 if MAX_UPLOAD_MB else None
HASH_CHUNK = 1024 * 1024

# Rows of the uploaded files are kept in a temp SQLite file per request (deleted when the request ends), not in RAM,
# so memory stays about the same however big the files are. RUN_STORE=0 = keep them in RAM (old way).
USE_STORE = (os.environ.get("RUN_STORE") or "1").strip() != "0"


_swept = False


def run_store():
    """FastAPI dependency: one RunStore per request; its temp folder is deleted when the request ends (also on
    errors). None when RUN_STORE=0. The first request of a process also deletes folders a killed process left."""
    global _swept
    if USE_STORE and not _swept:
        _swept = True
        remove_stale()
    st = RunStore() if USE_STORE else None
    try:
        yield st
    finally:
        if st is not None:
            st.close()

LOADERS = {"disbursal": ("load_disbursal", DISBURSAL_COLUMNS, "disbursal_date"),
           "collections": ("load_collections", COLLECTION_COLUMNS, "collected_date"),
           "addresses": ("load_addresses", ADDRESS_COLUMNS, None)}
KINDS = ["previous", "disbursal", "collections", "addresses"]
KIND_TITLES = {"previous": "Last uploaded CIBIL file", "disbursal": "Disbursal export",
               "collections": "Collection export", "addresses": "CIBIL data / address report"}
MULTI = {"disbursal", "collections", "addresses"}
READ_FAIL = "We could not read this file. Check it is the right export and is not password protected."


class Upload(io.RawIOBase):
    """Read-only, seekable view of one uploaded file. Starlette keeps an upload in a temp file on disk (past 1 MB), so
    the loaders read it from there instead of from a copy in RAM. sha256/size are computed in 1 MB chunks.
    close() is a no-op: the request owns the file, and the same view is read more than once (load, source columns)."""

    def __init__(self, fh, name: str):
        super().__init__()
        self._fh, self.name = fh, name
        h, size = hashlib.sha256(), 0
        fh.seek(0)
        while chunk := fh.read(HASH_CHUNK):
            h.update(chunk)
            size += len(chunk)
        fh.seek(0)
        self.sha256, self.size = h.hexdigest(), size

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def read(self, size: int | None = -1) -> bytes:
        return self._fh.read(-1 if size is None else size)

    def readall(self) -> bytes:
        return self._fh.read()

    def readinto(self, b) -> int:
        data = self._fh.read(len(b))
        b[: len(data)] = data
        return len(data)

    def seek(self, pos: int, whence: int = io.SEEK_SET) -> int:
        return self._fh.seek(pos, whence)

    def tell(self) -> int:
        return self._fh.tell()

    def close(self) -> None:      # see class doc
        pass


def clean_name(name: str | None) -> str:
    return Path(str(name or "file").replace("\\", "/")).name[:200] or "file"


def read_upload(up: UploadFile) -> Upload:
    return Upload(up.file, clean_name(up.filename))


def load_one(kind: str, f: Upload, overrides: dict | None = None, keep_prefixes=None,
             store: RunStore | None = None) -> LoadResult:
    """Never raises. Mirrors app.load_cached (without the cache). keep_prefixes (brand loan-number prefixes): rows of
    other products are dropped while the file is read, so memory follows the brand's rows, not the whole export.
    store: the rows go to the request's temp store (result.stored) instead of RAM."""
    name = f.name
    try:
        f.seek(0)
        extra = {"store": store} if store is not None else {}
        if kind == "previous":
            return inputs.load_previous(f, **extra)
        return getattr(inputs, LOADERS[kind][0])(f, overrides or None, keep_prefixes=keep_prefixes or None, **extra)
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


def dates_of(src, col: str | None) -> list | None:
    """The dates of a column (None = no such column): a DataFrame, or a LoadResult (rows in RAM or on disk -
    for stored rows only the min and max, which is all the callers use)."""
    if isinstance(src, LoadResult):
        if src.stored is not None:
            st = src.stored
            if col is None or col not in st.columns:
                return None
            if col == st.date_col:
                return [v for v in st.date_minmax() if v is not None]
            return [v for v in st.column(col) if hasattr(v, "year") and not pd.isna(v)]
        src = src.df
    if src is None or col is None or col not in src.columns:
        return None
    return [v for v in src[col].tolist() if hasattr(v, "year") and not pd.isna(v)]


def date_range(df, col: str | None, skipped: dict | None = None) -> dict | None:
    """min/max of a date column (df: DataFrame or LoadResult); `skipped` (LoadResult.prefix_skip) adds the rows of
    other products dropped while reading, so a file's range is the same as before the product filter."""
    vals = dates_of(df, col)
    if vals is None:
        return None
    if skipped:
        vals += [v for v in (skipped.get("date_min"), skipped.get("date_max")) if v is not None]
    if not vals:
        return None
    return {"min": min(vals).isoformat(), "max": max(vals).isoformat()}


def file_rows(res: LoadResult) -> int:
    """Rows the loader kept, counting rows of other products dropped while reading (as before the filter)."""
    return res.n_rows + ((res.prefix_skip or {}).get("rows") or 0)


def form_prefixes(raw: str | None) -> tuple[str, ...]:
    """'LDR, lp' -> ('LDR', 'LP'); only letters/digits, at most 6 prefixes."""
    out = []
    for p in re.split(r"[,\s]+", raw or ""):
        p = p.strip().upper()
        if p and re.fullmatch(r"[A-Z0-9]{1,10}", p) and p not in out:
            out.append(p)
    return tuple(out[:6])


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
    if (res.df is None and res.stored is None) or any(i.level == "ERROR" for i in res.issues):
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
            prefixes: str = Form(""),
            file: UploadFile = File(...), user: User = Depends(current_user), db: Session = Depends(get_db),
            store: RunStore | None = Depends(run_store)):
    if kind not in KINDS:
        raise HTTPException(422, "Unknown file kind.")
    up = read_upload(file)
    sha, name = up.sha256, up.name
    ov = parse_overrides(overrides)
    bprof = profile_for(db, brand)
    # brand prefixes: the listed product's, else the ones the browser sent (Other brand / new brand); none = unfiltered
    pfx = tuple(bprof["account_prefixes"]) if bprof else form_prefixes(prefixes)
    res = load_one(kind, up, ov if kind != "previous" else None, keep_prefixes=pfx if kind in MULTI else None,
                   store=store)
    issues = list(res.issues)
    rows = file_rows(res)
    no_rows = res.df is None and res.stored is None
    if kind in MULTI and pfx and not no_rows:
        # cross-product guard (compile_inputs does it for a single file too, as in the app)
        comb = compile_inputs(kind, [res], pfx, store=store)
        issues += [i for i in comb.issues if str(i.file).endswith("(combined)")]
        rows = comb.n_rows
        res_for_range = comb
    else:
        res_for_range = res
    out = {"kind": kind, "name": name, "size": up.size, "sha256": sha, "rows": rows,
           "status": "errors" if any(i.level == "ERROR" for i in issues) or no_rows
           else ("warnings" if any(i.level == "WARNING" for i in issues) else "ok"),
           "issues": issues_json(issues), "mapping": res.mapping or {}, "header_row": res.header_row,
           "date_range": date_range(res_for_range, LOADERS[kind][2] if kind in LOADERS else None),
           "missing_required": missing_required(kind, res), "meta": None, "detected_brand": None,
           "source_columns": []}
    if out["missing_required"]:
        try:
            up.seek(0)
            out["source_columns"] = list(inputs.source_columns(up))
        except Exception:  # noqa: BLE001
            out["source_columns"] = []
    if kind == "previous" and res.meta:
        m = res.meta
        d = m.get("date_reported")
        out["meta"] = {"member_id": m.get("member_id"), "short_name": m.get("short_name"), "cycle": m.get("cycle"),
                       "date_reported": d.isoformat() if hasattr(d, "isoformat") else None}
        out["detected_brand"] = detected_brand_json(res)
    audit(db, "inspect", request, user=user, file=name, sha256=sha, kind=kind, size=up.size)
    return out
