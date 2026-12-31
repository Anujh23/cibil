"""
Shared contract for the CIBIL tool (payday brands). Every module and the UI build against this file.

Pipeline per run:
    previous upload  ─┐
    disbursal export ─┼─ inputs.load_*()  ->  LoadResult (canonical columns)  ->  engine.build()  ->  BuildResult
    collection export ┤                                                          (official CIBIL template bytes,
    address report  ──┘                                                           checklist, spec-check report)

Canonical column names are snake_case and fixed; source files may use any alias below (brands differ a bit).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

import pandas as pd

# ------------------------------------------------------------------ canonical columns
# (canonical name, required?, type, aliases seen in real exports - matching is case/space/punctuation-insensitive)
# types: str | date | int | decimal | roi  (roi = percent PER DAY after loading, e.g. 1.0 for 1%/day;
#        exports give it either as a fraction 0.01 (LR) or as percent 1.00 (CWL) - loader detects per file)
DISBURSAL_COLUMNS: list[tuple[str, bool, str, list[str]]] = [
    ("loan_no",          True,  "str",     ["Loan No", "Loan No.", "Loan Number", "LoanNo", "Loan Id", "Loan ID"]),
    ("disbursal_date",   True,  "date",    ["Disbursal Date", "Disbursed Date", "Disbursement Date", "Date of Disbursal"]),
    ("loan_amount",      True,  "int",     ["Loan Amount", "Sanction Amount", "Sanctioned Amount", "Loan Amt"]),
    ("repay_date",       True,  "date",    ["Repay Date", "Repayment Date", "Due Date"]),
    ("status",           True,  "str",     ["Status", "Loan Status"]),
    ("roi_pct_day",      True,  "roi",     ["ROI", "Rate of Interest", "Interest Rate"]),
    ("tenure_days",      True,  "int",     ["Tenure", "Tenure (Days)", "Loan Tenure"]),
    ("name",             True,  "str",     ["Name", "Customer Name", "Consumer Name", "Borrower Name"]),
    ("dob",              True,  "date",    ["DOB", "Date of Birth", "Birth Date"]),
    ("gender",           True,  "str",     ["Gender"]),
    ("mobile",           True,  "str",     ["Mobile", "Mobile No.", "Mobile No", "Mobile Number", "Phone"]),
    ("pan",              True,  "str",     ["Pancard", "PAN", "Pan Card", "PAN No", "PAN Number", "Pan No"]),
    ("repayment_amount", False, "decimal", ["Repayment Amount", "Repay Amount", "Total Repayment"]),
    ("email",            False, "str",     ["Email", "Email Id", "Email ID", "E-mail", "Email Address"]),
    ("state",            False, "str",     ["State"]),
    ("ckyc",             False, "str",     ["Ckyc Number", "CKYC", "CKYC No", "Ckyc No"]),
    ("aadhaar",          False, "str",     ["Aadhar No", "Aadhaar", "Aadhar", "Aadhaar No", "Aadhar Number"]),
    ("employment",       False, "str",     ["Employed", "Employment Type", "Occupation"]),
    ("monthly_income",   False, "decimal", ["Monthly Income", "Income", "Salary"]),
]

COLLECTION_COLUMNS: list[tuple[str, bool, str, list[str]]] = [
    ("loan_no",           True,  "str",     ["Loan No", "Loan No.", "Loan Number", "LoanNo", "Loan Id", "Loan ID"]),
    ("collected_date",    True,  "date",    ["Collected Date", "Collection Date", "Payment Date", "Paid Date"]),
    ("amount",            True,  "decimal", ["Collected Amount", "Amount Collected", "Paid Amount", "Amount"]),
    ("status",            True,  "str",     ["Status"]),            # loader lower-cases + strips this one
    ("remark",            False, "str",     ["Remark", "Remarks"]),
    ("wave_off",          False, "decimal", ["Wave Off", "Waive Off", "Waiver", "Waived Amount", "Discount Amount"]),
    ("penalty",           False, "decimal", ["Penalty"]),
    ("settlement_amount", False, "decimal", ["Settlement Amount", "Settlemen Amount"]),
    ("approval_amount",   False, "int",     ["Approval Amount", "Loan Amount"]),
    ("repayment_amount",  False, "decimal", ["Repayment Amount"]),
    ("repay_date",        False, "date",    ["Repay Date", "Repayment Date"]),
    ("name",              False, "str",     ["Name", "Customer Name"]),
    ("mobile",            False, "str",     ["Mobile", "Mobile No.", "Mobile Number"]),
]

ADDRESS_COLUMNS: list[tuple[str, bool, str, list[str]]] = [
    ("loan_no",        True,  "str", ["Loan No", "Loan No.", "Loan Number", "LoanNo", "Loan Id", "Loan ID"]),
    ("address",        True,  "str", ["Address", "Address Line 1", "Full Address", "Residential Address"]),
    ("pincode",        True,  "str", ["Pincode", "Pin Code", "PIN", "Pin", "PIN Code"]),
    ("state",          True,  "str", ["State"]),
    ("city",           False, "str", ["City"]),
    ("address_type",   False, "str", ["Address Type", "Address Category"]),
    ("address_status", False, "str", ["Address Status", "Verification Status"]),
]

# Loan status labels (lower-case). Closing labels close a loan only if a closing collection exists on/before
# the reporting date (business rules in engine.py). Unknown labels -> WARNING in the loader.
CLOSING_STATUSES = {"closed", "payday preclose", "settlement", "settled to closed"}
OPEN_STATUSES = {"disbursed", "part payment", "active", "active/part payment"}
# Written-off (Anuj 2026-12-04): Credit Facility Status 02, account stays OPEN and is reported every cycle
WRITE_OFF_STATUSES = {"write off", "written off", "write-off", "writeoff"}

# Official TransUnion CIBIL "Data Submission Form": header block rows 4-6 (row 6 = A member id, B short name,
# C cycle, D date reported DDMMYYYY), column headers on row 10, data from row 11.
TEMPLATE_SHEET = "Data Submission Form"
TEMPLATE_HEADER_ROW = 10
ACCOUNT_COL = "Curr/New Account No"
CYCLES = ["W1", "W2", "W3", "ME", "DL", "AH", "DC", "RR"]


# ------------------------------------------------------------------ results
Level = Literal["ERROR", "WARNING", "INFO"]


@dataclass
class Issue:
    level: Level                 # ERROR blocks generation; WARNING/INFO are shown to the user
    file: str                    # "disbursal" | "collections" | "addresses" | "previous" | "output"
    message: str                 # plain English for a non-technical user, e.g. "Column 'Collected Date' not found"
    loans: list[str] = field(default_factory=list)   # affected loan numbers (may be empty)


@dataclass
class LoadResult:
    kind: str                                 # "disbursal" | "collections" | "addresses" | "previous"
    source_name: str                          # original file name
    df: pd.DataFrame | None                   # canonical columns (previous: the template's row-10 headers as-is)
    issues: list[Issue] = field(default_factory=list)
    mapping: dict[str, str] = field(default_factory=dict)   # canonical -> source column actually used
    header_row: int = 0                       # 0-based row index where the header was found
    meta: dict[str, Any] = field(default_factory=dict)      # previous: {"member_id","short_name","cycle",
                                                            #  "date_reported": date, "template_bytes": bytes}
    prefix_skip: dict[str, Any] | None = None   # rows of other products dropped while reading (keep_prefixes):
                                                # {"prefixes","read","rows","by_prefix","smallest","date_min","date_max"}
    stored: Any = None                          # store.StoredRows: the rows kept on disk in the run's RunStore
                                                # (big files; df is then None - previous: df = account columns only)

    @property
    def ok(self) -> bool:
        return (self.df is not None or self.stored is not None) and not any(i.level == "ERROR" for i in self.issues)

    @property
    def n_rows(self) -> int:
        """Rows kept (stored rows or the DataFrame's rows; 0 when the file could not be read)."""
        if self.stored is not None:
            return len(self.stored)
        return 0 if self.df is None else len(self.df)


@dataclass
class BuildResult:
    header: dict[str, str]                    # member_id, short_name, cycle, date_reported (DDMMYYYY)
    rows: list[dict]                          # template rows keyed by row-10 headers
    summary: dict[str, Any]                   # counts for the UI (see engine.build docstring)
    checklist: pd.DataFrame                   # Group, Loan No, Mobile, Sheet Status, Reported As, Note ...
    issues: list[Issue]                       # engine + spec-check findings
    template_xlsx: bytes                      # the file to upload to CIBIL
    checklist_xlsx: bytes
    spec_report: dict[str, Any]               # {"checks": int, "passed": int, "failed": int, "warnings": int,
                                              #  "failures": DataFrame}
    output_name: str                          # e.g. Consumer_ME_30112026_NB37940001_LR.xlsx
    # QUERIES for the CRM team: payments received in this period (after the previous upload's date, up to the
    # reporting date) for customers that are in neither the disbursal export nor the previous upload
    queries: pd.DataFrame | None = None       # Loan No, Customer Name, Mobile, Payment Date, Amount, ... , Query
    queries_xlsx: bytes = b""
    # in the disbursal export, disbursed on/before the previous upload's date, not closed by then, but not in that upload
    missed: pd.DataFrame | None = None
    # open in the previous upload, not in the disbursal export -> status could not be checked with the sheet
    not_in_disbursal: pd.DataFrame | None = None
    # closed in the disbursal export, not in the previous upload, no closing payment on/before its date -> ignored
    ignored_closed: pd.DataFrame | None = None
