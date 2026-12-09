"""PII masking for tables sent to the browser. Logic copied 1:1 from app.py (mask_* / _masker / mask_df)."""
from __future__ import annotations

import re

import pandas as pd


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


def table_json(df: pd.DataFrame | None, limit: int | None = None) -> dict:
    """Masked table as {columns, rows, total, truncated} for the browser."""
    if df is None or not len(df):
        return {"columns": [], "rows": [], "total": 0, "truncated": False}
    total = len(df)
    part = df.head(limit) if limit else df
    m = mask_df(part.reset_index(drop=True))
    rows = [[_cell(v) for v in r] for r in m.itertuples(index=False, name=None)]
    return {"columns": [str(c) for c in m.columns], "rows": rows, "total": total,
            "truncated": bool(limit and total > limit)}


_BLANKS = {"nan", "None", "NaT", "<NA>"}


def _cell(v) -> str:
    """Plain text for the browser; blanks of any kind -> "" (pandas 3 keeps NaN after astype(str), which JSON rejects)."""
    if v is None or (not isinstance(v, str) and pd.isna(v)):
        return ""
    s = str(v)
    return "" if s in _BLANKS else s
