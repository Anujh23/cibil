"""keep_prefixes: rows of other products are dropped while a file is read. The brand's rows, the combined
"another product" report and the per-file row counts / date ranges must be exactly what the unfiltered loader +
compile_inputs give. Synthetic data only."""
from __future__ import annotations

import io
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("DATABASE_URL", "sqlite://")
os.environ.setdefault("ENV", "dev")

import pandas as pd  # noqa: E402
import pytest  # noqa: E402

from cibil_core import inputs  # noqa: E402
from cibil_core.compile import compile_inputs  # noqa: E402

PFX = ("LDR",)


class Named(io.BytesIO):
    def __init__(self, data: bytes, name: str):
        super().__init__(data)
        self.name = name


def csv_bytes(df: pd.DataFrame) -> bytes:
    return df.to_csv(index=False).encode("utf-8")


def xlsx_bytes(df: pd.DataFrame) -> bytes:
    b = io.BytesIO()
    df.to_excel(b, index=False)
    return b.getvalue()


def disb_df(n_other=260) -> pd.DataFrame:
    rows = []
    for i in range(30):
        rows.append({"Loan No": f"LDR{1000 + i}", "Disbursal Date": f"2026-11-{1 + i % 28:02d}", "Loan Amount": 5000,
                     "Status": "Disbursed", "ROI": 1, "Tenure": 15, "Name": "Test Person"})
    rows.append({"Loan No": "  ldr2000 ", "Disbursal Date": "2026-10-05", "Loan Amount": 1, "Status": "Closed",
                 "ROI": 1, "Tenure": 15, "Name": "x"})                       # lower case + spaces: still the brand
    rows.append({"Loan No": "", "Disbursal Date": "2026-11-03", "Loan Amount": 1, "Status": "Disbursed",
                 "ROI": 1, "Tenure": 15, "Name": "x"})                       # blank loan number: loader reports it
    for i in range(n_other):
        p = ("DTD", "CPY", "QX")[i % 3]
        rows.append({"Loan No": f"{p}{9000 - i}", "Disbursal Date": "2025-01-%02d" % (1 + i % 28) if i % 7 else "bad date",
                     "Loan Amount": 100 + i, "Status": "Weird status" if i % 5 == 0 else "Closed", "ROI": 0.01,
                     "Tenure": 10, "Name": "Other"})
    rows.append({"Loan No": "DTD9000", "Disbursal Date": "2020-01-01", "Loan Amount": 1, "Status": "Closed",
                 "ROI": 1, "Tenure": 15, "Name": "dup"})                     # duplicate of another product's loan
    return pd.DataFrame(rows)


def coll_df() -> pd.DataFrame:
    rows = []
    for i in range(20):
        rows.append({"Loan No": f"LDR{1000 + i}", "Collected Date": "2026-11-20", "Collected Amount": 500, "Status": "success"})
    for i in range(300):
        p = ("DTD", "CPY")[i % 2]
        rows.append({"Loan No": f"{p}{i % 90}", "Collected Date": "" if i % 11 == 0 else "2024-03-%02d" % (1 + i % 28),
                     "Collected Amount": "" if i % 13 == 0 else 10 + i, "Status": "success"})
    rows.append({"Loan No": None, "Collected Date": "2026-11-21", "Collected Amount": 5, "Status": "success"})
    return pd.DataFrame(rows)


def addr_df() -> pd.DataFrame:
    rows = [{"Loan No": f"LDR{1000 + i}", "Address": "1 Test Road", "Pincode": "560001", "State": "Karnataka"} for i in range(10)]
    rows += [{"Loan No": f"CPY{i}", "Address": "" if i % 4 == 0 else "2 Other Road", "Pincode": "12", "State": "Goa"}
             for i in range(240)]
    return pd.DataFrame(rows)


LOAD = {"disbursal": inputs.load_disbursal, "collections": inputs.load_collections, "addresses": inputs.load_addresses}
DATE = {"disbursal": "disbursal_date", "collections": "collected_date", "addresses": None}


def _rows_and_range(kind, r):
    sk = r.prefix_skip or {}
    col = DATE[kind]
    vals = [v for v in r.df[col].tolist() if hasattr(v, "year")] if (r.df is not None and col) else []
    vals += [v for v in (sk.get("date_min"), sk.get("date_max")) if v is not None]
    return (0 if r.df is None else len(r.df)) + (sk.get("rows") or 0), (min(vals), max(vals)) if vals else None


def _combined(issues):
    return [(i.level, i.file, i.message, list(i.loans)) for i in issues if str(i.file).endswith("(combined)")]


def _same(kind, datas, pfx=PFX):
    """unfiltered loader + compile vs keep_prefixes loader + compile -> identical brand rows and combined report."""
    old = [LOAD[kind](Named(d, n)) for n, d in datas]
    new = [LOAD[kind](Named(d, n), keep_prefixes=pfx) for n, d in datas]
    co, cn = compile_inputs(kind, old, pfx), compile_inputs(kind, new, pfx)
    if co.df is None:
        assert cn.df is None
    else:
        assert list(co.df.columns) == list(cn.df.columns) and co.df.equals(cn.df)
        assert list(co.df.dtypes) == list(cn.df.dtypes) and co.df.index.equals(cn.df.index)
    assert _combined(co.issues) == _combined(cn.issues)
    for a, b in zip(old, new):
        assert a.prefix_skip is None
        assert _rows_and_range(kind, a) == _rows_and_range(kind, b)
    return co, cn, old, new


@pytest.mark.parametrize("fmt", ["csv", "xlsx"])
@pytest.mark.parametrize("kind,make", [("disbursal", disb_df), ("collections", coll_df), ("addresses", addr_df)])
def test_filter_while_reading_matches_compile(kind, make, fmt):
    df = make()
    data = csv_bytes(df) if fmt == "csv" else xlsx_bytes(df)
    co, cn, old, new = _same(kind, [(f"f.{fmt}", data)])
    warn = [m for _, _, m, _ in _combined(cn.issues) if "another product" in m]
    assert warn, "the mixed file must report the other product's rows"
    sk = new[0].prefix_skip
    assert sk["prefixes"] == PFX and sk["read"] > 0 and len(new[0].df) < len(old[0].df)
    assert len(sk["smallest"]) <= 200
    if kind == "disbursal":       # blank loan number still reported by the loader; lower-case brand loan kept
        assert any("no loan number" in i.message for i in new[0].issues)
        assert "ldr2000" in set(cn.df["loan_no"])


def test_file_of_only_another_product_gives_the_same_error():
    df = disb_df()
    only_other = df[~df["Loan No"].astype(str).str.strip().str.upper().str.startswith("LDR") & (df["Loan No"] != "")]
    co, cn, old, new = _same("disbursal", [("o.csv", csv_bytes(only_other))])
    errs = [m for lvl, _, m, _ in _combined(cn.issues) if lvl == "ERROR"]
    assert errs and "none of its" in errs[0]
    assert not any("No data rows" in i.message for i in new[0].issues)


def test_several_files_and_none_prefixes():
    d1, d2 = csv_bytes(disb_df(40)), xlsx_bytes(disb_df(300))
    _same("disbursal", [("a.csv", d1), ("b.xlsx", d2)])
    c1 = csv_bytes(coll_df())
    _same("collections", [("a.csv", c1), ("b.csv", c1)])           # same payments twice -> counted once
    _same("addresses", [("a.csv", csv_bytes(addr_df())), ("b.xlsx", xlsx_bytes(addr_df()))])
    r = inputs.load_disbursal(Named(d1, "a.csv"), keep_prefixes=None)
    assert r.prefix_skip is None and len(r.df) == len(inputs.load_disbursal(Named(d1, "a.csv")).df)


def test_brand_with_two_prefixes():
    df = disb_df()
    _same("disbursal", [("f.csv", csv_bytes(df))], pfx=("LDR", "CPY"))
