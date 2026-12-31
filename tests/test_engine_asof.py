"""Engine rule: a loan NOT in the last CIBIL file is reported with its status AS OF the reporting date.

Made-up loans only (no customer data). Last file = W3 23-11-2026, this file = ME 30-11-2026.
"""
from __future__ import annotations

import io
from datetime import date

import pandas as pd

from cibil_core import engine, inputs, profiles
from cibil_core.schema import ACCOUNT_COL

DISB_HDR = ("Loan No,Customer Name,Gender,DOB,Email,Mobile,Pancard,Loan Amount Approved,Tenure,ROI,Repay Amount,"
            "Repay Date,Disbursal Date,Status")
PERSON = "Ravi Kumar Sharma,Male,1990-01-15,ravi.k@example.com,9876543210,ABCPS1234K"


def _csv(name: str, text: str) -> io.BytesIO:
    b = io.BytesIO(text.encode())
    b.name = name
    return b


def _build(disb_rows: list[str], coll_rows: list[str]):
    disb = inputs.load_disbursal(_csv("disb.csv", DISB_HDR + "\n" + "\n".join(disb_rows) + "\n"))
    coll = inputs.load_collections(_csv("coll.csv", "Loan No,Collected Date,Collected Amount,Status\n"
                                        + "\n".join(coll_rows) + "\n"))
    loans = [r.split(",")[0] for r in disb_rows]
    addr = inputs.load_addresses(_csv("addr.csv", "Loan No.,Address,Pincode,State,Address Type\n" + "".join(
        f"{ln},Flat 12 Shanti Nagar Near Ram Mandir Baner Road Pune,411045,Maharashtra,Home\n" for ln in loans)))
    prev = inputs.first_upload_base("NB00000001", "TESTNBFC")
    prev.meta.update({"first_upload": False, "date_reported": date(2026, 11, 23)})
    row = {c: None for c in prev.df.columns}
    row.update({ACCOUNT_COL: "TST000000000000001", "Date Closed": "10112026"})   # closed in the last file -> dropped
    prev.df = pd.DataFrame([row])
    res = engine.build(profiles.new_brand_profile("Test (TST)", ["TST"], "TST"), prev, disb, coll, addr,
                       date(2026, 11, 30), "ME")
    out = pd.read_excel(io.BytesIO(res.template_xlsx), sheet_name="Data Submission Form", header=9, dtype=str)
    out = out[out[ACCOUNT_COL].notna()].fillna("").set_index(ACCOUNT_COL)
    ignored = set(res.ignored_closed.iloc[:, 0]) if res.ignored_closed is not None and len(res.ignored_closed) else set()
    missed = set(res.missed.iloc[:, 0]) if res.missed is not None and len(res.missed) else set()
    return out, ignored, missed


def test_status_as_of_reporting_date():
    out, ignored, missed = _build(
        [
            # disbursed ON the last file's date (its cut-off is the day before) and closed in December -> new, OPEN
            f"TST000000000000002,{PERSON},40000,8,1,43200,2026-12-01,2026-11-23,Closed",
            # missed earlier, not due by 30-11, sheet says closed (closed in Dec) -> added OPEN, no overdue
            f"TST000000000000003,{PERSON},45000,21,1,54450,2026-12-05,2026-11-14,PAYDAY PRECLOSE",
            # missed earlier, closing payment 26-11 (after the last file, before this one) -> ignored
            f"TST000000000000004,{PERSON},20000,10,1,22000,2026-11-27,2026-11-17,Closed",
            # missed earlier, long overdue, sheet closed but no closing payment anywhere -> cannot prove -> ignored
            f"TST000000000000005,{PERSON},35000,30,1,45500,2026-05-30,2026-04-30,Closed",
            # missed earlier, still running -> added open
            f"TST000000000000006,{PERSON},30000,20,1,36000,2026-12-08,2026-11-18,Disbursed",
        ],
        ["TST000000000000004,2026-11-26,22000,closed"])
    assert "TST000000000000002" in out.index and out.loc["TST000000000000002", "Date Closed"] == ""
    assert out.loc["TST000000000000002", "Current  Balance"] == "40000"
    assert "TST000000000000002" not in missed and "TST000000000000002" not in ignored        # new, not missed
    assert "TST000000000000003" in out.index and out.loc["TST000000000000003", "Date Closed"] == ""
    assert out.loc["TST000000000000003", "Amt Overdue"] in ("", "0")
    assert "TST000000000000003" in missed
    assert "TST000000000000004" not in out.index and "TST000000000000004" in ignored
    assert "TST000000000000005" not in out.index and "TST000000000000005" in ignored
    assert "TST000000000000006" in out.index and "TST000000000000006" in missed
    assert "TST000000000000001" not in out.index


def test_dob_after_loan_date_is_left_out_not_a_format_failure():
    """A DOB after the disbursal date fails CIBIL's DOB <= loan dates rule and would block the whole file ->
    the loan is left out and listed for CRM, like a missing DOB; the rest of the file stays uploadable."""
    bad = PERSON.replace("1990-01-15", "2026-12-01")
    disb = inputs.load_disbursal(_csv("disb.csv", DISB_HDR + "\n"
                                      + f"TST000000000000007,{PERSON},30000,20,1,36000,2026-12-15,2026-11-25,Disbursed\n"
                                      + f"TST000000000000008,{bad},30000,20,1,36000,2026-12-15,2026-11-25,Disbursed\n"))
    coll = inputs.load_collections(_csv("coll.csv", "Loan No,Collected Date,Collected Amount,Status\n"))
    addr = inputs.load_addresses(_csv("addr.csv", "Loan No.,Address,Pincode,State,Address Type\n" + "".join(
        f"{ln},Flat 12 Shanti Nagar Near Ram Mandir Baner Road Pune,411045,Maharashtra,Home\n"
        for ln in ("TST000000000000007", "TST000000000000008"))))
    prev = inputs.first_upload_base("NB00000001", "TESTNBFC")
    res = engine.build(profiles.new_brand_profile("Test (TST)", ["TST"], "TST"), prev, disb, coll, addr,
                       date(2026, 11, 30), "ME")
    out = pd.read_excel(io.BytesIO(res.template_xlsx), sheet_name="Data Submission Form", header=9, dtype=str)
    accs = set(out[ACCOUNT_COL].dropna())
    assert "TST000000000000007" in accs and "TST000000000000008" not in accs
    assert res.spec_report["failed"] == 0
    assert res.summary["left_out"] == 1
    left = res.checklist[res.checklist["Group"].str.startswith("1.")]
    assert list(left["Loan No"]) == ["TST000000000000008"]
    assert "after the loan date" in " ".join(left.astype(str).values.ravel())
