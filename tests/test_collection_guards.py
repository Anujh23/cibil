"""Collection-data guards (Anuj 2026-12-31) + written-off loans in the last file are carried forward.

Made-up loans only. Step 1 makes a real first-upload file (W3 23-11-2026), which is then the "last CIBIL file"
for the ME 30-11-2026 file in step 2, so carried loans have every field CIBIL needs.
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
PROF = profiles.new_brand_profile("Test (TST)", ["TST"], "TST")
W = "TST000000000000031"          # written off in the last file
X = "TST000000000000032"          # written off in the last file, customer paid 5,000 after it


def _csv(name, text):
    b = io.BytesIO(text.encode())
    b.name = name
    return b


def _inputs(disb_rows, coll_rows):
    disb = inputs.load_disbursal(_csv("disb.csv", DISB_HDR + "\n" + "\n".join(disb_rows) + "\n"))
    coll = inputs.load_collections(_csv("coll.csv", "Loan No,Collected Date,Collected Amount,Status\n"
                                        + "".join(r + "\n" for r in coll_rows)))
    loans = [r.split(",")[0] for r in disb_rows]
    addr = inputs.load_addresses(_csv("addr.csv", "Loan No.,Address,Pincode,State,Address Type\n" + "".join(
        f"{ln},Flat 12 Shanti Nagar Near Ram Mandir Baner Road Pune,411045,Maharashtra,Home\n" for ln in loans)))
    return disb, coll, addr


def _rows(res):
    out = pd.read_excel(io.BytesIO(res.template_xlsx), sheet_name="Data Submission Form", header=9, dtype=str)
    return out[out[ACCOUNT_COL].notna()].fillna("").set_index(ACCOUNT_COL)


def _group(res, g):
    c = res.checklist
    return c[c["Group"].str.startswith(g + ".")]


def test_written_off_in_last_file_is_carried_forward():
    # step 1: last file (W3 23-11) with two loans, then marked written off (02) like the team's file would show
    old = [f"{W},{PERSON},20000,30,1,26000,2026-05-01,2026-04-01,Disbursed",
           f"{X},{PERSON},20000,30,1,26000,2026-05-01,2026-04-01,Disbursed"]
    r1 = engine.build(PROF, inputs.first_upload_base("NB00000001", "TESTNBFC"), *_inputs(old, []),
                      date(2026, 11, 23), "W3")
    pf = io.BytesIO(r1.template_xlsx)
    pf.name = "Consumer_W3_23112026_NB00000001_TST.xlsx"
    prev = inputs.load_previous(pf)
    sel = prev.df[ACCOUNT_COL].isin([W, X])
    prev.df.loc[sel, "Credit Facility Status"] = "02"
    prev.df.loc[sel, "Written- off Amount (Total) "] = "40000"
    prev.df.loc[sel, "Written- off Principal Amount"] = "20000"
    # step 2: the disbursal export no longer says Write Off, collections have no write-off row
    disb, coll, addr = _inputs(old, [f"{X},2026-11-25,5000,Part Payment"])
    res = engine.build(PROF, prev, disb, coll, addr, date(2026, 11, 30), "ME")
    out = _rows(res)
    assert out.loc[W, "Credit Facility Status"] == "02" and out.loc[W, "Date Closed"] == ""
    assert out.loc[W, "Written- off Amount (Total) "] == "40000" and out.loc[W, "Written- off Principal Amount"] == "20000"
    assert out.loc[X, "Credit Facility Status"] == "02"
    assert out.loc[X, "Written- off Amount (Total) "] == "35000"          # 5,000 received since the last file
    assert res.spec_report["failed"] == 0 and res.summary["written_off"] == 2


def test_write_off_only_in_collections_is_not_reported():
    ln = "TST000000000000033"
    disb, coll, addr = _inputs([f"{ln},{PERSON},20000,30,1,26000,2026-10-01,2026-09-01,Disbursed"],
                               [f"{ln},2026-11-20,0,Write Off"])
    res = engine.build(PROF, inputs.first_upload_base("NB00000001", "TESTNBFC"), disb, coll, addr,
                       date(2026, 11, 30), "ME")
    out = _rows(res)
    assert out.loc[ln, "Credit Facility Status"] == ""                     # not 02: disbursal status wins
    assert out.loc[ln, "Amt Overdue"] != ""                                # still reported as overdue
    assert list(_group(res, "10")["Loan No"]) == [ln] and res.summary["writeoff_conflicts"] == 1


def test_disbursal_closed_but_no_closing_payment_is_flagged():
    ln = "TST000000000000034"
    disb, coll, addr = _inputs([f"{ln},{PERSON},20000,30,1,26000,2026-10-15,2026-09-15,Closed"], [])
    res = engine.build(PROF, inputs.first_upload_base("NB00000001", "TESTNBFC"), disb, coll, addr,
                       date(2026, 11, 30), "ME")
    out = _rows(res)
    assert out.loc[ln, "Date Closed"] == "" and int(out.loc[ln, "Amt Overdue"]) > 0
    g = _group(res, "11")
    assert list(g["Loan No"]) == [ln] and "missing from the collection export" in g["Note"].iloc[0]
    assert _group(res, "2").empty                                          # not the quiet 'shown open' note
    assert res.summary["check_payment"] == 1 and res.summary["check_payment_overdue"] == int(out.loc[ln, "Amt Overdue"])


def test_duplicate_and_suspicious_payments_are_flagged_and_still_counted():
    dup, early, big = "TST000000000000035", "TST000000000000036", "TST000000000000037"
    disb, coll, addr = _inputs(
        [f"{dup},{PERSON},20000,30,1,26000,2026-12-15,2026-11-15,Disbursed",
         f"{early},{PERSON},20000,30,1,26000,2026-12-15,2026-11-15,Disbursed",
         f"{big},{PERSON},20000,30,1,26000,2026-12-15,2026-11-15,Disbursed"],
        [f"{dup},2026-11-20,5000,Part Payment", f"{dup},2026-11-20,5000,Part Payment",
         f"{early},2026-11-01,5000,Part Payment",
         f"{big},2026-11-25,90000,Part Payment"])
    res = engine.build(PROF, inputs.first_upload_base("NB00000001", "TESTNBFC"), disb, coll, addr,
                       date(2026, 11, 30), "ME")
    assert list(_group(res, "12")["Loan No"]) == [dup] and res.summary["duplicate_payments"] == 1
    assert sorted(_group(res, "13")["Loan No"]) == [early, big] and res.summary["suspicious_payments"] == 2
    notes = " ".join(_group(res, "13")["Note"])
    assert "before the disbursal date" in notes and "more than 1.5x" in notes
    out = _rows(res)
    assert out.loc[dup, "Date of Last Payment"] == "20112026"              # flagged only, still reported as usual
