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


def test_customer_under_18_at_disbursal_is_left_out_no_upper_limit():
    """No loan to a customer under 18: such a DOB is wrong (CWL old book had 2025 dates saved as DOB). The loan is
    left out and listed for CRM like a missing DOB. A DOB after the loan date (which would also fail CIBIL's
    DOB <= loan dates check and block the whole file) is the same case. Turning 18 ON the disbursal day is fine."""
    loans = {  # loan -> DOB; all disbursed 2026-11-25
        "TST000000000000007": "1990-01-15",   # adult -> in the file
        "TST000000000000008": "2026-12-01",   # DOB after the loan date -> left out
        "TST000000000000009": "2026-06-23",   # age 0 -> left out
        "TST000000000000010": "2008-11-25",   # 18th birthday on the disbursal day -> in the file
        "TST000000000000011": "2008-11-26",   # one day short of 18 -> left out
        "TST000000000000012": "1962-11-25",   # 64 - NO upper age limit -> in the file
    }
    disb = inputs.load_disbursal(_csv("disb.csv", DISB_HDR + "\n" + "".join(
        f"{ln},{PERSON.replace('1990-01-15', dob)},30000,20,1,36000,2026-12-15,2026-11-25,Disbursed\n"
        for ln, dob in loans.items())))
    coll = inputs.load_collections(_csv("coll.csv", "Loan No,Collected Date,Collected Amount,Status\n"))
    addr = inputs.load_addresses(_csv("addr.csv", "Loan No.,Address,Pincode,State,Address Type\n" + "".join(
        f"{ln},Flat 12 Shanti Nagar Near Ram Mandir Baner Road Pune,411045,Maharashtra,Home\n" for ln in loans)))
    res = engine.build(profiles.new_brand_profile("Test (TST)", ["TST"], "TST"),
                       inputs.first_upload_base("NB00000001", "TESTNBFC"), disb, coll, addr, date(2026, 11, 30), "ME")
    out = pd.read_excel(io.BytesIO(res.template_xlsx), sheet_name="Data Submission Form", header=9, dtype=str)
    assert set(out[ACCOUNT_COL].dropna()) == {"TST000000000000007", "TST000000000000010", "TST000000000000012"}
    assert res.spec_report["failed"] == 0
    assert res.summary["left_out"] == 3
    left = res.checklist[res.checklist["Group"].str.startswith("1.")]
    assert sorted(left["Loan No"]) == ["TST000000000000008", "TST000000000000009", "TST000000000000011"]
    assert "age under 18 at disbursal" in " ".join(left.astype(str).values.ravel())


def test_under_age_helper():
    assert engine.under_age(date(2008, 11, 25), date(2026, 11, 25)) is False
    assert engine.under_age(date(2008, 11, 26), date(2026, 11, 25)) is True
    assert engine.under_age(date(2025, 8, 31), date(2025, 4, 22)) is True      # DOB after the loan date
    assert engine.under_age(None, date(2026, 1, 1)) is False                    # missing DOB is its own rule
    assert engine.under_age(date(2004, 2, 29), date(2022, 2, 28)) is True       # leap-day birthday: 18 on 1 March
    assert engine.under_age(date(2004, 2, 29), date(2022, 3, 1)) is False
    assert engine.under_age(date(1940, 1, 1), date(2026, 11, 25)) is False     # no upper limit


def test_loans_failing_the_format_check_are_left_out_and_the_rest_is_downloadable():
    """A loan carried from the last file with bad data fails CIBIL's format check. It must not block the file
    (Anuj 2026-12-31): the loan is taken out and listed, the file is written again and passes every check."""
    good, broken = "TST000000000000021", "TST000000000000022"
    disb = inputs.load_disbursal(_csv("disb.csv", DISB_HDR + "\n"
                                      + f"{good},{PERSON},30000,20,1,36000,2026-12-15,2026-11-25,Disbursed\n"
                                      + f"{broken},{PERSON},30000,30,1,39000,2026-12-10,2026-11-10,Disbursed\n"))
    coll = inputs.load_collections(_csv("coll.csv", "Loan No,Collected Date,Collected Amount,Status\n"))
    addr = inputs.load_addresses(_csv("addr.csv", "Loan No.,Address,Pincode,State,Address Type\n" + "".join(
        f"{ln},Flat 12 Shanti Nagar Near Ram Mandir Baner Road Pune,411045,Maharashtra,Home\n" for ln in (good, broken))))
    prev = inputs.first_upload_base("NB00000001", "TESTNBFC")
    prev.meta.update({"first_upload": False, "date_reported": date(2026, 11, 23)})
    row = {c: None for c in prev.df.columns}
    row.update({ACCOUNT_COL: broken, "Date Opened/Disbursed": "10112026", "Date of Birth": "01122026"})  # DOB > opened
    prev.df = pd.DataFrame([row])
    res = engine.build(profiles.new_brand_profile("Test (TST)", ["TST"], "TST"), prev, disb, coll, addr,
                       date(2026, 11, 30), "ME")
    out = pd.read_excel(io.BytesIO(res.template_xlsx), sheet_name="Data Submission Form", header=9, dtype=str)
    assert set(out[ACCOUNT_COL].dropna()) == {good}
    assert res.spec_report["failed"] == 0 and res.spec_report["removed_loans"] == 1
    f = res.spec_report["failures"]                                      # the reasons stay downloadable
    assert set(f[f["Result"].isin(["FAIL", "FIELD-REJECT"])]["Loan"]) == {broken}
    assert res.summary["rows"] == 1 and res.summary["format_left_out"] == 1 and res.summary["left_out"] == 1
    left = res.checklist[res.checklist["Group"].str.startswith("1.")]
    assert list(left["Loan No"]) == [broken]
    assert "format check failed" in left["Note"].iloc[0] and "DOB" in left["Note"].iloc[0]
    assert all(r["Curr/New Account No"] == good for r in res.rows)
