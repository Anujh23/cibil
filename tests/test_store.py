"""Big-file mode (cibil_core.store.RunStore): rows are kept in a temp SQLite file instead of RAM. Every loader,
compile_inputs and engine.build must give EXACTLY what the in-memory path gives - same rows (values and types),
same findings (texts, counts, listed loans), same output file. Synthetic data only."""
from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import zipfile
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("DATABASE_URL", "sqlite://")
os.environ.setdefault("ENV", "dev")

import pandas as pd  # noqa: E402
import pytest  # noqa: E402

from cibil_core import engine, inputs, profiles  # noqa: E402
from cibil_core.compile import compile_inputs  # noqa: E402
from cibil_core.store import RunStore  # noqa: E402

from test_product_filter import Named, addr_df, coll_df, csv_bytes, disb_df, xlsx_bytes  # noqa: E402

PFX = ("LDR",)
LOAD = {"disbursal": inputs.load_disbursal, "collections": inputs.load_collections, "addresses": inputs.load_addresses}


# ------------------------------------------------------------------ helpers
def rows_of(r):
    """(columns, rows as (type, repr) tuples) of a LoadResult, rows in RAM or on disk."""
    if r.stored is not None:
        cols, rows = list(r.stored.columns), list(r.stored.rows())
        assert len(rows) == len(r.stored) == r.n_rows
    elif r.df is not None:
        cols, rows = [str(c) for c in r.df.columns], list(r.df.itertuples(index=False, name=None))
    else:
        return None
    return cols, [tuple((type(v).__name__, repr(v)) for v in x) for x in rows]


def issues_of(r):
    return [(i.level, i.file, i.message, list(i.loans or [])) for i in r.issues]


def same_result(a, b):
    assert issues_of(a) == issues_of(b)
    assert (a.kind, a.source_name, a.mapping, a.header_row, a.prefix_skip) == \
           (b.kind, b.source_name, b.mapping, b.header_row, b.prefix_skip)
    assert rows_of(a) == rows_of(b)
    assert a.ok == b.ok


def zip_content(b: bytes):
    z = zipfile.ZipFile(io.BytesIO(b))
    return sorted((i.filename, hashlib.sha256(z.read(i)).hexdigest()) for i in z.infolist()
                  if not i.filename.startswith("docProps/"))


def edge_disb() -> pd.DataFrame:
    """brand duplicates, fraction ROI, bad numbers, blank required values, unknown statuses, no repayment column."""
    rows = []
    for i in range(40):
        rows.append({"Loan No": f"LDR{5000 + i % 33}", "Disbursal Date": "bad" if i == 3 else f"2026-11-{1 + i % 28:02d}",
                     "Loan Amount": "abc" if i == 5 else 4000 + i, "Status": ("Disbursed", "Closed", "Odd one", "")[i % 4],
                     "ROI": "" if i == 7 else 0.01, "Tenure": 10 + i % 3, "Name": "" if i == 9 else "Test Person",
                     "Mobile": f"98765{i:05d}.0", "Pancard": f"abcps{1000 + i}k"})
    rows.append({"Loan No": "nan", "Disbursal Date": "2026-11-02", "Loan Amount": 1, "Status": "Disbursed", "ROI": 0,
                 "Tenure": 5, "Name": "x", "Mobile": "1", "Pancard": "x"})
    return pd.DataFrame(rows)


def edge_coll() -> pd.DataFrame:
    rows = [{"Loan No": f"LDR{5000 + i % 7}", "Collected Date": "" if i % 9 == 0 else f"2026-11-{1 + i % 28:02d}",
             "Collected Amount": "" if i % 6 == 0 else ("x" if i == 4 else 100 + i), "Status": "  CLOSED " if i % 5 == 0 else "Success",
             "Wave Off": "" if i % 2 else 10} for i in range(45)]
    rows.append({"Loan No": "", "Collected Date": "", "Collected Amount": "", "Status": "success", "Wave Off": ""})
    rows.append({"Loan No": "LDR5001", "Collected Date": "", "Collected Amount": "", "Status": "success", "Wave Off": ""})
    return pd.DataFrame(rows)


def edge_addr() -> pd.DataFrame:
    rows = [{"Loan No": f"LDR{5000 + i % 9}" if i % 10 else "", "Address": "" if i % 7 == 0 else f"{i} Long Test Road",
             "Pincode": ("560001", "5600", "560 001.0", "")[i % 4], "State": "Karnataka"} for i in range(40)]
    return pd.DataFrame(rows)


VARIANTS = {
    "disbursal": [disb_df, edge_disb, lambda: disb_df().drop(columns=["Tenure"]),
                  lambda: disb_df(0).iloc[:0], lambda: edge_disb().drop(columns=["Loan No"])],
    "collections": [coll_df, edge_coll, lambda: coll_df().drop(columns=["Collected Date"]), lambda: coll_df().iloc[:0]],
    "addresses": [addr_df, edge_addr, lambda: addr_df().drop(columns=["Pincode"]), lambda: addr_df().iloc[:0]],
}
CASES = [(k, i, fmt, keep) for k, fs in VARIANTS.items() for i in range(len(fs)) for fmt in ("csv", "xlsx")
         for keep in (None, PFX)]


# ------------------------------------------------------------------ loaders
@pytest.mark.parametrize("kind,variant,fmt,keep", CASES)
def test_loader_same_in_store(kind, variant, fmt, keep):
    df = VARIANTS[kind][variant]()
    data = csv_bytes(df) if fmt == "csv" else xlsx_bytes(df)
    mem = LOAD[kind](Named(data, f"f.{fmt}"), None, keep_prefixes=keep)
    with RunStore() as st:
        sto = LOAD[kind](Named(data, f"f.{fmt}"), None, keep_prefixes=keep, store=st)
        same_result(mem, sto)
        if mem.df is not None and len(mem.df):
            assert sto.df is None and sto.stored is not None


@pytest.mark.parametrize("kind", list(LOAD))
def test_loader_errors_same_in_store(kind):
    for data, name in ((b"\x00\x01 not a spreadsheet", "x.xlsx"), (b"", "empty.csv"), (b"Foo,Bar\n1,2\n", "odd.csv"),
                       (csv_bytes(pd.DataFrame({"Loan No": ["DTD1", "CPY2"], "Status": ["Closed"] * 2})), "other.csv")):
        mem = LOAD[kind](Named(data, name), None, keep_prefixes=PFX)
        with RunStore() as st:
            same_result(mem, LOAD[kind](Named(data, name), None, keep_prefixes=PFX, store=st))


# ------------------------------------------------------------------ compile_inputs
COMBOS = {
    "disbursal": [[disb_df(), edge_disb()], [edge_disb(), edge_disb().assign(Status="Closed", Pancard="zzzzz9999z")],
                  [disb_df(60)], [disb_df(0).iloc[:0], disb_df(30)], [disb_df(90).query("`Loan No`.str.startswith('DTD')")]],
    "collections": [[coll_df(), coll_df(), edge_coll()], [edge_coll()], [coll_df().iloc[:0], edge_coll()]],
    "addresses": [[addr_df(), addr_df(), edge_addr()], [edge_addr(), edge_addr().iloc[::-1]], [addr_df()]],
}


@pytest.mark.parametrize("kind,combo,keep", [(k, i, keep) for k, cs in COMBOS.items() for i in range(len(cs))
                                             for keep in (None, PFX)])
def test_compile_same_in_store(kind, combo, keep):
    files = [(csv_bytes(d), f"f{i}.csv") for i, d in enumerate(COMBOS[kind][combo])]
    files.append((b"\x00 broken", "broken.xlsx")) if combo == 0 else None
    mem = compile_inputs(kind, [LOAD[kind](Named(b, n), None, keep_prefixes=keep) for b, n in files], PFX)
    with RunStore() as st:
        res = [LOAD[kind](Named(b, n), None, keep_prefixes=keep, store=st) for b, n in files]
        sto = compile_inputs(kind, res, PFX, store=st)
        assert issues_of(mem) == issues_of(sto)
        assert (mem.source_name, mem.mapping, mem.meta) == (sto.source_name, sto.mapping, sto.meta)
        assert rows_of(mem) == rows_of(sto)
        # also without a product check
        assert rows_of(compile_inputs(kind, [LOAD[kind](Named(b, n), None) for b, n in files], None)) == \
               rows_of(compile_inputs(kind, [LOAD[kind](Named(b, n), None, store=st) for b, n in files], None, store=st))


# ------------------------------------------------------------------ engine
HDR = ("Loan No,Customer Name,Gender,DOB,Email,Mobile,Pancard,Loan Amount Approved,Tenure,ROI,Repay Amount,"
       "Repay Date,Disbursal Date,Status")


def person(i: int, pan: str | None = None) -> str:
    return (f"Ravi Kumar Sharma,Male,1990-01-{1 + i % 28:02d},ravi{i}@example.com,98765{i:05d},"
            f"{pan or 'ABCPS%04dK' % (1000 + i)}")


def disb_csv(rows: list[str]) -> bytes:
    return (HDR + "\n" + "\n".join(rows) + "\n").encode()


def addr_csv(loans, extra="") -> bytes:
    return ("Loan No.,Address,Pincode,State,Address Type\n" + "".join(
        f"{ln},Flat {n} Shanti Nagar Near Ram Mandir Baner Road Pune Maharashtra 411045,411045,Maharashtra,Home\n"
        for n, ln in enumerate(loans)) + extra).encode()


def first_file() -> bytes:
    """A real 'last CIBIL file' (W3 23-11-2026) made by the engine itself (first upload)."""
    rows = [f"TST{i:015d},{person(i)},{30000 + i * 100},{10 + i % 20},1,{33000 + i * 110},2026-11-{10 + i % 19:02d},"
            f"2026-10-{1 + i % 28:02d},{('Disbursed', 'Part Payment', 'Closed', 'Settlement')[i % 4]}" for i in range(1, 41)]
    coll = "Loan No,Collected Date,Collected Amount,Status\n" + "".join(
        f"TST{i:015d},2026-11-{1 + i % 20:02d},{33000 + i * 110},closed\n" for i in range(1, 41) if i % 4 in (2, 3))
    prev = inputs.first_upload_base("NB00000001", "TESTNBFC")
    d = inputs.load_disbursal(Named(disb_csv(rows), "d.csv"))
    c = inputs.load_collections(Named(coll.encode(), "c.csv"))
    a = inputs.load_addresses(Named(addr_csv([f"TST{i:015d}" for i in range(1, 41)]), "a.csv"))
    br = engine.build(profiles.new_brand_profile("Test (TST)", ["TST"], "TST"), prev, d, c, a, date(2026, 11, 23), "W3")
    return br.template_xlsx


def month_files():
    rows = [f"TST{i:015d},{person(i, 'ZZZPS9999K' if i == 5 else None)},{30000 + i * 100},{10 + i % 20},1,"
            f"{33000 + i * 110},2026-11-{10 + i % 19:02d},2026-10-{1 + i % 28:02d},"
            f"{('Closed', 'Part Payment', 'Closed', 'Settlement', 'Write Off')[i % 5]}" for i in range(1, 30)]
    rows += [f"TST{i:015d},{person(i)},{20000 + i},{7 + i % 9},1,{22000 + i},2026-12-{1 + i % 20:02d},"
             f"2026-11-{1 + i % 29:02d},{('Disbursed', 'Closed', 'Payday Preclose')[i % 3]}" for i in range(41, 60)]
    rows += [f"XYZ{i:015d},{person(i)},5000,7,1,5500,2026-12-01,2026-11-20,Disbursed" for i in range(3)]   # other product
    coll = "Loan No,Collected Date,Collected Amount,Status,Wave Off\n" + "".join(
        f"TST{i:015d},2026-11-{24 + i % 6:02d},{33000 + i * 110},{('closed', 'success')[i % 2]},{i % 3}\n"
        for i in range(1, 60)) + "".join(
        f"TST{i:015d},2026-11-25,1000,success,0\n" for i in range(90, 95)) + "TST000000000000091,2026-12-02,5,closed,0\n"
    addr1 = addr_csv([f"TST{i:015d}" for i in range(41, 60)])
    addr2 = addr_csv([f"TST{i:015d}" for i in range(50, 60)],
                     extra="TST000000000000045,Short,411045,Maharashtra,Home\n")
    return {"disbursal": [(disb_csv(rows), "d.csv")], "collections": [(coll.encode(), "c1.csv"), (coll.encode(), "c2.csv")],
            "addresses": [(addr1, "a1.csv"), (addr2, "a2.csv")]}


def build_both(prev_bytes: bytes, files: dict, sample=None):
    prof = profiles.new_brand_profile("Test (TST)", ["TST"], "TST")
    pfx = tuple(prof["account_prefixes"])
    prev = inputs.load_previous(Named(prev_bytes, "Consumer_W3_23112026_NB00000001_TST.xlsx"))
    mem = {k: compile_inputs(k, [LOAD[k](Named(b, n), None, keep_prefixes=pfx) for b, n in fs], pfx)
           for k, fs in files.items()}
    a = engine.build(prof, prev, mem["disbursal"], mem["collections"], mem["addresses"], date(2026, 11, 30), "ME", sample)
    st = RunStore()
    prev_s = inputs.load_previous(Named(prev_bytes, "Consumer_W3_23112026_NB00000001_TST.xlsx"), store=st)
    assert prev_s.stored is not None and len(prev_s.df) == len(prev.df) == prev_s.n_rows
    assert issues_of(prev) == issues_of(prev_s)
    assert {k: v for k, v in prev.meta.items() if k != "template_bytes"} == \
           {k: v for k, v in prev_s.meta.items() if k != "template_path"}
    assert Path(prev_s.meta["template_path"]).read_bytes() == prev.meta["template_bytes"]
    sto = {k: compile_inputs(k, [LOAD[k](Named(b, n), None, keep_prefixes=pfx, store=st) for b, n in fs], pfx, store=st)
           for k, fs in files.items()}
    b = engine.build(prof, prev_s, sto["disbursal"], sto["collections"], sto["addresses"], date(2026, 11, 30), "ME", sample)
    return a, b, st


def same_build(a, b):
    ra, rb = list(a.rows), list(b.rows)
    assert json.dumps(ra, sort_keys=True, default=str) == json.dumps(rb, sort_keys=True, default=str)
    assert [[type(v).__name__ for v in r.values()] for r in ra] == [[type(v).__name__ for v in r.values()] for r in rb]
    assert len(a.rows) == len(b.rows) and (a.rows[:20] == b.rows[:20])
    assert a.summary == b.summary and a.header == b.header and a.output_name == b.output_name
    assert [(i.level, i.file, i.message, list(i.loans)) for i in a.issues] == \
           [(i.level, i.file, i.message, list(i.loans)) for i in b.issues]
    for f in ("checklist", "queries", "missed", "not_in_disbursal", "ignored_closed"):
        x, y = getattr(a, f), getattr(b, f)
        assert list(x.columns) == list(y.columns) and x.equals(y) and x.index.equals(y.index), f
    assert {k: v for k, v in a.spec_report.items() if k != "failures"} == \
           {k: v for k, v in b.spec_report.items() if k != "failures"}
    assert a.spec_report["failures"].equals(b.spec_report["failures"])
    assert zip_content(a.template_xlsx) == zip_content(b.template_xlsx)
    assert zip_content(a.checklist_xlsx) == zip_content(b.checklist_xlsx)
    assert bool(a.queries_xlsx) == bool(b.queries_xlsx)


@pytest.fixture(scope="module")
def prev_bytes():
    return first_file()


def test_engine_same_in_store(prev_bytes):
    a, b, st = build_both(prev_bytes, month_files())
    try:
        same_build(a, b)
        assert a.summary["rows"] > 30 and a.summary["carried_forward"] and a.summary["new_loans"]
        assert len(a.queries) and a.summary["pan_conflicts"] and a.summary["closed"]     # the data covers these cases
        assert type(b.rows).__name__ == "OutRows"
    finally:
        st.close()


def test_engine_sample_same_in_store(prev_bytes):
    a, b, st = build_both(prev_bytes, month_files(), sample=["TST000000000000005", "TST000000000000045", "NOPE1"])
    try:
        same_build(a, b)
        assert 0 < len(a.rows) <= 2
    finally:
        st.close()


def test_engine_first_upload_same_in_store():
    files = month_files()
    prof = profiles.new_brand_profile("Test (TST)", ["TST"], "TST")
    mem = {k: compile_inputs(k, [LOAD[k](Named(b, n)) for b, n in fs], ("TST",)) for k, fs in files.items()}
    a = engine.build(prof, inputs.first_upload_base("NB00000001", "TESTNBFC"), mem["disbursal"], mem["collections"],
                     mem["addresses"], date(2026, 11, 30), "ME")
    with RunStore() as st:
        sto = {k: compile_inputs(k, [LOAD[k](Named(b, n), store=st) for b, n in fs], ("TST",), store=st)
               for k, fs in files.items()}
        b = engine.build(prof, inputs.first_upload_base("NB00000001", "TESTNBFC"), sto["disbursal"],
                         sto["collections"], sto["addresses"], date(2026, 11, 30), "ME")
        same_build(a, b)


# ------------------------------------------------------------------ the temp store itself
def test_store_folder_deleted_even_on_error():
    with pytest.raises(RuntimeError):
        with RunStore() as st:
            d = Path(st.dir)
            inputs.load_collections(Named(csv_bytes(coll_df()), "c.csv"), store=st)
            assert d.exists() and any(d.iterdir())
            raise RuntimeError("boom")
    assert not d.exists()


def test_server_dependency_closes_store():
    from server import api_files
    gen = api_files.run_store()
    st = next(gen)
    d = Path(st.dir)
    assert d.exists()
    with pytest.raises(StopIteration):
        next(gen)
    assert not d.exists() and st.closed


def test_stale_run_folders_removed(tmp_path):
    import time
    from cibil_core.store import remove_stale
    old, new, other = tmp_path / "cibil_run_old", tmp_path / "cibil_run_new", tmp_path / "keep_me"
    for d in (old, new, other):
        d.mkdir()
        (d / "run.sqlite").write_bytes(b"x")
    t = time.time() - 7 * 3600
    for d in (old, other):
        os.utime(d, (t, t))
    assert remove_stale(base_dir=str(tmp_path)) == 1
    assert not old.exists() and new.exists() and other.exists()
