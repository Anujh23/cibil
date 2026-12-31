"""
Payday CIBIL engine: previous upload + disbursal + collections + addresses -> official CIBIL template.

Business rules (agreed with Anuj, Dec 2026; reproduce the team's uploads for CWL and LR):
  * Carry forward: every loan OPEN in the previous upload is reported again, rolled forward to the reporting date.
    Loans CLOSED in the previous upload are not repeated (already reported).
  * New loans: disbursed after the previous upload's date (or missed earlier and still open / closed after it).
  * Status ALWAYS from the disbursal export; Date Closed from collections (latest payment on/before the reporting
    date for a loan with a closing row). Sheet says closed but no closing payment by the reporting date -> OPEN.
  * Loans not in the previous upload: status AS OF the reporting date. Disbursed on the previous upload's date -> new
    (its cut-off is the day before). Missed + closed by the reporting date -> ignored; missed + sheet closed later
    (export pulled after the reporting date) -> reported open, closed in the next file.
  * Overdue = Repayment - paid + Loan x 1.25% x DPD (penalty); Current Balance = loan amount while open;
    Asset Classification 01 only when not overdue; ROI per day "1.00"; tenure in days; Excel half-up rounding.
  * Settlement (sheet 'Settlement'): status 03, WO total = repayment (interest only to settlement day if settled
    before due) + penalty to close - paid, WO principal = max(loan - paid, 0), settlement amount = paid.
  * Full repayment paid by the reporting date and only a penalty left: waived (Wave Off booked) -> closed;
    DPD <= 3 -> closed on the day the full repayment came in; else open.
"""
from __future__ import annotations

import calendar
import io
import re
import shutil
import tempfile
from collections import Counter
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pandas as pd

from cibil import (GENDER, PIN_PREFIX, clean_name, ddmmyyyy, half_up, norm_state, printable, valid_email,
                   valid_mobile, valid_pan)
from cibil_template import write_cibil_template

from .address import clean_address
from .schema import ACCOUNT_COL, CLOSING_STATUSES, WRITE_OFF_STATUSES, BuildResult, Issue, LoadResult
from .store import Lookup, OutRows, RunStore, StoredRows, Writer, skey

D0 = Decimal(0)


# ------------------------------------------------------------------ small helpers
def suggest_cycle(asof: date) -> str:
    """W1 = 9th, W2 = 16th, W3 = 23rd, ME = last day of month, otherwise AH (ad hoc)."""
    if asof.day == calendar.monthrange(asof.year, asof.month)[1]:
        return "ME"
    return {9: "W1", 16: "W2", 23: "W3"}.get(asof.day, "AH")


def _blank(v) -> bool:
    return v is None or (isinstance(v, float) and pd.isna(v)) or (isinstance(v, str) and not v.strip()) or v is pd.NaT


def _s(v) -> str:
    return "" if _blank(v) else str(v).strip()


def _d(v) -> Decimal:
    """Decimal from Decimal/int/float/str; blank -> 0."""
    if _blank(v):
        return D0
    if isinstance(v, Decimal):
        return v
    try:
        return Decimal(str(round(float(str(v).replace(",", "")), 4)))
    except ValueError:
        return D0


def _i(v) -> int:
    return half_up(_d(v)) if not _blank(v) else 0


# No loan to a customer under 18 on the disbursal date (Anuj 2026-12-31). NO upper age limit (Anuj 2026-12-31:
# verified LR/CPY/CWL files have genuine customers aged 59-62 - they must be reported).
MIN_AGE = 18


def age_years(dob: date, on: date) -> int:
    """Full years on `on` (negative when the DOB is after `on`)."""
    return on.year - dob.year - ((on.month, on.day) < (dob.month, dob.day))


def under_age(dob: date | None, on: date | None) -> bool:
    """True when the customer was younger than MIN_AGE on `on` (full years; a DOB after `on` counts too)."""
    return bool(dob and on) and age_years(dob, on) < MIN_AGE


def _date(v) -> date | None:
    if _blank(v):
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v).strip().split(".")[0]
    for fmt in ("%d%m%Y", "%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(s.zfill(8) if fmt == "%d%m%Y" else s[:10], fmt).date()
        except ValueError:
            pass
    return None


class _Row:
    """One input row, read-only: its values in a tuple + the column index shared by every row of the table.
    Does what the engine does with a row dict (get, [k], in, len/bool, iteration, keys, items) at a fraction of a
    dict's memory (a dict per row was most of a big run's RAM)."""
    __slots__ = ("_ix", "_v")

    def __init__(self, ix: dict, v: tuple):
        self._ix, self._v = ix, v

    def get(self, k, default=None):
        i = self._ix.get(k)
        return default if i is None else self._v[i]

    def __getitem__(self, k):
        return self._v[self._ix[k]]

    def __contains__(self, k) -> bool:
        return k in self._ix

    def __len__(self) -> int:
        return len(self._ix)

    def __iter__(self):
        return iter(self._ix)

    def keys(self):
        return self._ix.keys()

    def values(self):
        return iter(self._v)

    def items(self):
        return zip(self._ix, self._v)


_CHUNK = 20_000


def _records(df: pd.DataFrame, pos: list[int]):
    """df.to_dict("records") of the rows at positions `pos`, in order - same values and types - built a chunk at a
    time instead of one dict per row of the whole table at once."""
    for s in range(0, len(pos), _CHUNK):
        yield from df.iloc[pos[s:s + _CHUNK]].to_dict("records")


def _stored_of(store: RunStore, lr: LoadResult, key_col: str) -> StoredRows:
    """The input's rows on disk: its stored rows, or its DataFrame copied into the store (small / empty inputs)."""
    if lr.stored is not None:
        return lr.stored
    df = lr.df
    t = store.new_table("df")
    w = Writer(store, t)
    cols = None
    with store.tx():
        for rec in _records(df, range(len(df))):
            if cols is None:
                cols = list(rec.keys())
            w.add(skey(rec.get(key_col)), None, tuple(rec.values()))
        w.flush()
    return StoredRows(store, t, cols if cols is not None else list(df.columns), w.n)


class _Out:
    """The rows of the file, as they are made. The test-run filter and the address cleaning are done when a row is
    added (same result as after all rows: nothing reads a row in between), and the summary counts are kept.
    Rows are kept in a list, or on disk (store.OutRows) for big runs."""
    ACC = "Curr/New Account No"

    def __init__(self, keep: set | None, clean: bool, store: RunStore | None):
        self.keep, self.clean, self.mem = keep, clean, store is None
        self.rows = [] if store is None else OutRows(store, self.ACC)
        self.addr_cleaned = self.closed = self.settled = self.written_off = self.overdue = 0

    def append(self, r: dict) -> None:
        if self.keep is not None and r[self.ACC] not in self.keep:
            return
        if self.clean:            # address text without state / PIN / junk (Anuj 2026-12-09)
            a = r.get("Address Line 1")
            if a:
                c = clean_address(a, r.get("State Code 1"), r.get("PIN Code 1"))
                if c != a:
                    r["Address Line 1"] = c
                    self.addr_cleaned += 1
        if r.get("Date Closed"):
            self.closed += 1
        cfs = r.get("Credit Facility Status")
        self.settled += cfs == "03"
        self.written_off += cfs == "02"
        if r.get("No of Days Past Due"):
            self.overdue += 1
        if self.mem:
            self.rows.append(r)
        else:
            self.rows.append(r, _s(r.get("Income Tax ID Number")).upper())

    def __len__(self) -> int:
        return len(self.rows)

    def __iter__(self):
        return iter(self.rows)

    def accounts(self) -> set:
        return {r[self.ACC] for r in self.rows} if self.mem else self.rows.accounts()

    def dup_accounts(self) -> list:
        if self.mem:
            acc_n = Counter(r[self.ACC] for r in self.rows)
            return sorted(a for a, n in acc_n.items() if n > 1)
        return sorted(self.rows.dup_accounts())

    def repeat_pans(self) -> int:
        if self.mem:
            pan_n = Counter(_s(r.get("Income Tax ID Number")).upper() for r in self.rows
                            if _s(r.get("Income Tax ID Number")))
            return sum(1 for n in pan_n.values() if n > 1)
        return self.rows.repeat_pans()

    def by_acc(self):
        """{account: its last row} (only read)."""
        if self.mem:
            return {r[self.ACC]: r for r in self.rows}
        return _ByAcc(self.rows)


class _ByAcc:
    """{account: last row} of on-disk rows; remembers the last answer (the tables ask for one loan several times)."""

    def __init__(self, rows: OutRows):
        self.rows, self._k, self._v = rows, _ByAcc, None

    def get(self, k, default=None):
        if k != self._k:
            self._k, self._v = k, self.rows.last_of(k)
        return default if self._v is None else self._v

    def __getitem__(self, k):
        v = self.get(k)
        if v is None:
            raise KeyError(k)
        return v


def _rows_of(df: pd.DataFrame, pos: list[int], conv=None):
    """(position, _Row) for the rows at `pos`; conv(value) is applied to every value if given."""
    ix = None
    for i, rec in zip(pos, _records(df, pos)):
        if ix is None:
            ix = {k: n for n, k in enumerate(rec)}
        yield i, _Row(ix, tuple(rec.values()) if conv is None else tuple(conv(v) for v in rec.values()))


def valid_ckyc(v) -> str:
    """CKYC = 14 digits; masked values like XXXXXXXXXX0901 are not reportable."""
    s = _s(v)
    d = re.sub(r"\D", "", s)
    return d if len(d) == 14 and "X" not in s.upper() else ""


def team_name(raw) -> str:
    """Team style: title case, single-letter initials dropped (RAVI K S -> Ravi)."""
    return " ".join(t for t in clean_name(_s(raw), upper=False).title().split() if len(t) > 1)


# ------------------------------------------------------------------ per-loan state
def _prev_num(p_row, name: str):
    """A number from the last CIBIL file's row by column name (spaces/case ignored: the template has
    'Written- off Amount (Total) ' with a trailing space). None when blank."""
    want = re.sub(r"\s+", " ", name).strip().lower()
    for k, v in p_row.items():
        if re.sub(r"\s+", " ", str(k)).strip().lower() == want:
            return None if _blank(v) else _d(v)
    return None


def _written_off_in(p_row) -> bool:
    """The last CIBIL file reported this loan as written off (Credit Facility Status 02)."""
    if p_row is None:
        return False
    return _s(p_row.get("Credit Facility Status")).split(".")[0].lstrip("0") == "2"


def economics(d_row, c_rows, p_row):
    """(loan amount, ROI % per day, tenure days, repay date, exact repayment, source) with fallbacks:
    disbursal export -> collection rows -> previous upload."""
    if d_row is not None:
        P = _i(d_row.get("loan_amount"))
        roi = _d(d_row.get("roi_pct_day"))
        tenure = _i(d_row.get("tenure_days"))
        repay = _date(d_row.get("repay_date"))
        R = _d(d_row.get("repayment_amount")) or P * (1 + roi / 100 * tenure)
        return P, roi, tenure, repay, R, "disbursal"
    c0 = next((r for r in c_rows if not _blank(r.get("approval_amount")) and not _blank(r.get("repayment_amount"))
               and _date(r.get("repay_date"))), None)
    if c0 is not None:
        roi = _d(p_row.get("Rate of Interest")) if p_row is not None else D0
        tenure = _i(p_row.get("RepaymentTenure")) if p_row is not None else 0
        return _i(c0["approval_amount"]), roi, tenure, _date(c0["repay_date"]), _d(c0["repayment_amount"]), "collections"
    if p_row is None:
        return None
    P = _i(p_row.get("High Credit/Sanctioned Amt"))
    roi = _d(p_row.get("Rate of Interest"))
    tenure = _i(p_row.get("RepaymentTenure"))
    opened = _date(p_row.get("Date Opened/Disbursed"))
    repay = opened + timedelta(days=tenure) if opened else None
    return P, roi, tenure, repay, P * (1 + roi / 100 * tenure), "previous upload"


def roll_forward(prof, d_row, c_rows, p_row, asof, prev_date):
    """State of one loan on the reporting date (see module docstring for the rules)."""
    eco = economics(d_row, c_rows, p_row)
    if eco is None:
        return None
    P, roi, tenure, repay, R_x, src = eco
    rate = Decimal(str(prof["penal_rate_per_day"])) / 100

    def penal_until(dd):
        return P * rate * max((dd - repay).days, 0) if repay and dd else D0

    if src == "previous upload" and p_row is not None and not _blank(p_row.get("Amt Overdue")) and prev_date and repay:
        # exact R = HC x (1 + ROI x tenure) when it reproduces the previous overdue, else rebuild it from that value
        pen_prev = penal_until(prev_date)
        if half_up(R_x + pen_prev) != half_up(_d(p_row["Amt Overdue"])):
            R_x = Decimal(int(_d(p_row["Amt Overdue"]) - pen_prev))

    c = sorted([(_date(r["collected_date"]), _d(r["amount"]), _s(r.get("status")).lower()) for r in c_rows
                if _date(r.get("collected_date")) and _date(r["collected_date"]) <= asof], key=lambda x: x[0])
    paid_x = sum((a for _, a, _ in c), D0)
    closing = [x for x in c if x[2] in CLOSING_STATUSES]
    notes = []
    # Collection-data guards (Anuj 2026-12-31): flag, never change the numbers silently.
    dup = [(k, n) for k, n in Counter(c).items() if n > 1]
    if dup:                    # same loan + date + amount + status more than once (across files it is counted once)
        (d0, a0, s0), n0 = dup[0]
        notes.append(f"Same payment entered {n0} times in collections: {d0:%d-%m-%Y} Rs {half_up(a0):,} "
                     f"({s0 or 'no status'})" + (f" and {len(dup) - 1} more" if len(dup) > 1 else "")
                     + " - all counted; check it is not a double entry")
    opened = (_date(d_row.get("disbursal_date")) if d_row is not None else
              _date(p_row.get("Date Opened/Disbursed")) if p_row is not None else None)
    early = [x[0] for x in c if opened and x[0] < opened]
    if early:
        notes.append(f"Check date: payment on {min(early):%d-%m-%Y} is before the disbursal date {opened:%d-%m-%Y}"
                     f" - wrong date or wrong loan number")
    if c:
        max_due = R_x + penal_until(c[-1][0])
        if max_due > 0 and paid_x > max_due * Decimal("1.5"):
            notes.append(f"Check amount: paid Rs {half_up(paid_x):,} is more than 1.5x what was due "
                         f"(Rs {half_up(max_due):,}) - wrong amount or a double entry")
    sheet = _s(d_row.get("status")) if d_row is not None else ""
    if not sheet and closing:
        kind = "SETTLED (03)" if any(x[2] == "settlement" for x in closing) else "closed"
        notes.append(f"Not in disbursal export - {kind} taken from collections; confirm in CRM")
    if sheet:
        if sheet.lower() in CLOSING_STATUSES and not closing:
            notes.append(f"Disbursal says '{sheet}' but no closing payment by the reporting date - reported open")
        if sheet.lower() not in CLOSING_STATUSES and closing:
            notes.append(f"Collections show closure on {max(x[0] for x in closing)} but disbursal says '{sheet}'"
                         f" - reported open (disbursal status wins)")
            closing = []
    # full repayment in, only the late penalty left
    if not closing and repay and asof > repay and c and paid_x >= R_x:
        waived = sum((_d(r.get("wave_off")) for r in c_rows), D0)
        left = half_up(R_x + penal_until(asof) - paid_x)
        dpd_now = (asof - repay).days
        run, full_day = D0, c[-1][0]
        for d_, a_, _ in c:
            run += a_
            if run >= R_x:
                full_day = d_
                break
        if waived > 0:
            closing = [(c[-1][0], D0, "closed")]
            notes.append(f"Full repayment paid, penalty {left} waived off - reported closed")
        elif dpd_now <= prof["small_penalty_close_dpd"]:
            closing = [(full_day, D0, "closed")]
            c = [x for x in c if x[0] <= full_day]
            notes.append(f"Full repayment paid {full_day:%d-%m-%Y}, only small penalty {left} left (DPD {dpd_now})"
                         f" - reported closed")
        else:
            notes.append(f"Full repayment paid, penalty {left} still due (DPD {dpd_now}), no waiver booked"
                         f" - reported open")

    st = {"P": P, "R": half_up(R_x), "roi": roi, "tenure": tenure, "repay": repay, "src": src, "sheet": sheet,
          "paid": half_up(paid_x), "last_pay": c[-1][0] if c else None, "closed": None, "settled": False,
          "written_off": False, "wo_date": None,
          # Date of Last Payment = last row with money in it (a Rs 0 'Write Off' booking is not a payment)
          "last_money": max((x[0] for x in c if x[1] > 0), default=None),
          "balance": P, "overdue": 0, "dpd": 0, "wo_total": 0, "wo_principal": 0, "settle_amt": 0, "notes": notes}

    # WRITTEN-OFF (Anuj 2026-12-04): status 02, account stays OPEN and is reported every cycle.
    # Write-off date = the 'Write Off' collection row on/before the reporting date (booked later -> not yet
    # written off on this date). Amounts frozen at the write-off date.
    if not closing:
        wo_rows = [x[0] for x in c if x[2] in WRITE_OFF_STATUSES]
        later_wo = [_date(r.get("collected_date")) for r in c_rows if _s(r.get("status")).lower() in WRITE_OFF_STATUSES
                    and _date(r.get("collected_date")) and _date(r["collected_date"]) > asof]
        sheet_wo = sheet.lower() in WRITE_OFF_STATUSES
        prev_wo = _written_off_in(p_row)
        if wo_rows and sheet and not sheet_wo and not prev_wo:
            # a write-off only in the collections, disbursal says otherwise -> disbursal status wins (like closures)
            notes.append(f"Write-off conflict: collections show a write-off on {max(wo_rows):%d-%m-%Y} but disbursal "
                         f"says '{sheet}' - NOT reported as written off; confirm in CRM")
            wo_rows = []
        if prev_wo and not wo_rows:
            # written off (02) in the last CIBIL file -> carried forward as it was (Anuj 2026-12-31); money received
            # since the last file reduces the written-off amount
            prev_total = _prev_num(p_row, "Written- off Amount (Total)")
            prev_prin = _prev_num(p_row, "Written- off Principal Amount")
            after = sum((a for d_, a, _ in c if prev_date and d_ > prev_date), D0)
            if prev_total is None:            # blank in the last file -> rebuild it as of that file's date
                upto = sum((a for d_, a, _ in c if not prev_date or d_ <= prev_date), D0)
                prev_total = Decimal(max(half_up(R_x + penal_until(prev_date or asof) - upto), 0))
            wo_total = max(half_up(prev_total - after), 0)
            wo_principal = min(half_up(prev_prin) if prev_prin is not None else max(P - half_up(paid_x), 0), wo_total)
            st.update({"written_off": True, "wo_date": None, "wo_total": wo_total, "wo_principal": wo_principal,
                       "overdue": wo_total,
                       "dpd": min((asof - repay).days, 900) if (repay and asof > repay and wo_total > 0) else 0})
            notes.append(f"Written off in the last CIBIL file - carried forward as 02 (Written-off), written-off "
                         f"{wo_total:,} (principal {wo_principal:,})"
                         + (f"; Rs {half_up(after):,} received since the last file" if after > 0 else "")
                         + (f"; disbursal says '{sheet}'" if sheet and not sheet_wo else ""))
            return st
        if wo_rows or (sheet_wo and not later_wo):
            wo_date = max(wo_rows) if wo_rows else asof
            if not wo_rows:
                notes.append("Disbursal says 'Write Off' but no write-off entry in collections - written off as of "
                             "the reporting date")
            if not sheet and wo_rows:
                notes.append("Not in disbursal export - write-off taken from collections; confirm in CRM")
            pen_wo = penal_until(wo_date) if prof.get("writeoff_include_penalty", True) else D0
            wo_total = max(half_up(R_x + pen_wo - paid_x), 0)
            st.update({"written_off": True, "wo_date": wo_date, "wo_total": wo_total,
                       "wo_principal": min(max(P - half_up(paid_x), 0), wo_total), "overdue": wo_total,
                       "dpd": min((asof - repay).days, 900) if (repay and asof > repay and wo_total > 0) else 0})
            notes.append(f"Written off on {wo_date:%d-%m-%Y} - reported as 02 (Written-off), written-off "
                         f"{wo_total:,} (principal {st['wo_principal']:,})")
            return st
        if sheet_wo and later_wo:
            notes.append(f"Disbursal says 'Write Off' but the write-off was booked on {min(later_wo):%d-%m-%Y}, after "
                         f"the reporting date - reported as normal overdue")
    if closing:
        st["closed"] = max([x[0] for x in closing] + ([st["last_pay"]] if st["last_pay"] else []))
        st["settled"] = (sheet.lower() == "settlement") if sheet else any(x[2] == "settlement" for x in closing)
        st["balance"] = 0
        if st["settled"]:
            close_d = st["closed"]
            R_close = R_x
            if repay and tenure and close_d < repay:
                R_close = P * (1 + roi / 100 * max(tenure - (repay - close_d).days, 0))
            st["wo_total"] = max(half_up(R_close + penal_until(close_d) - paid_x), 0)
            st["wo_principal"] = min(max(P - half_up(paid_x), 0), st["wo_total"])
            st["settle_amt"] = half_up(paid_x)
            if st["wo_total"] <= 0 or st["settle_amt"] <= 0:
                st["settled"] = False
                notes.append("Settlement with nothing written off - reported as plain closed")
        return st
    if repay and asof > repay:
        out = max(half_up(R_x + penal_until(asof) - paid_x), 0)
        st["overdue"], st["dpd"] = out, (min((asof - repay).days, 900) if out > 0 else 0)
    if sheet.lower() in CLOSING_STATUSES and st["overdue"] > 0:
        # disbursal says closed, collections have no closing payment, and it is past due -> it goes to CIBIL as a
        # defaulter. Usually a payment missing from the collection export -> its own warning, not a quiet note.
        notes[:] = [n for n in notes if "no closing payment by the reporting date" not in n]
        notes.append(f"Check payment: disbursal says '{sheet}' but the collections have no closing payment - "
                     f"reported OPEN with overdue {st['overdue']:,} (DPD {st['dpd']}); if the customer paid, the "
                     f"payment is missing from the collection export")
    return st


# ------------------------------------------------------------------ rows
def new_row(prof, d_row, addr_rows, member, short):
    """Static columns for a loan not in the previous upload. Returns (row, problems)."""
    r, problems = {}, []
    dob = _date(d_row.get("dob"))
    g = GENDER.get(_s(d_row.get("gender")).lower())
    pan = _s(d_row.get("pan")).upper()
    mob = valid_mobile(d_row.get("mobile"))
    email = _s(d_row.get("email"))
    r.update({"Consumer Name": team_name(d_row.get("name")), "Date of Birth": ddmmyyyy(dob) if dob else None,
              "Gender": int(g) if g else None, "Income Tax ID Number": pan if valid_pan(pan) else None,
              "Telephone No.Mobile": int(mob) if mob else None,
              "Email ID 1": email if email and valid_email(email) else None})
    if not r["Consumer Name"]:
        problems.append("name missing/invalid")
    if not dob:
        problems.append("date of birth missing/invalid")
    elif under_age(dob, _date(d_row.get("disbursal_date"))):
        # Under 18 on the disbursal date = wrong DOB (CWL old book: 2025 dates saved as DOB). Also covers a DOB after
        # the loan date, which fails CIBIL's DOB <= loan dates rule and would block the whole file.
        problems.append(f"age under {MIN_AGE} at disbursal - wrong DOB")
    if not g:
        problems.append("gender missing")
    if not (valid_pan(pan) or mob):
        problems.append("no valid PAN or mobile")
    cands = []
    for i, a in enumerate(addr_rows):
        raw = _s(a.get("address"))
        if not raw:
            continue
        text = re.sub(r"^\s*(HOME|OFFICE|CURRENT|PERMANENT|RESIDENCE)(\s+ADDRESS)?\s*[:\-]+\s*", "", printable(raw),
                      flags=re.I)
        text = re.sub(r"\s+", " ", re.sub(r"[^A-Za-z0-9 ]", " ", text)).strip()
        stc = norm_state(_s(a.get("state"))) or norm_state(_s(d_row.get("state")))
        pin = re.sub(r"\D", "", _s(a.get("pincode")).split(".")[0])
        if stc and stc in PIN_PREFIX and len(pin) == 6 and PIN_PREFIX[stc][0] <= int(pin[:2]) <= PIN_PREFIX[stc][1] \
                and len(text) >= 3:
            verified = _s(a.get("address_status")).lower() == "verified"
            real = bool(re.search(r"[A-Za-z]{2,}", text)) and len(text) >= 10
            cands.append(((verified, real, -i), (text, stc, pin)))
    addr = max(cands, key=lambda c: c[0])[1] if cands else None
    if addr:
        r.update({"Address Line 1": addr[0], "State Code 1": addr[1], "PIN Code 1": int(addr[2]),
                  "Address Category 1": prof["address_category"]})
    else:
        problems.append("no valid address (address report)")
    ck = valid_ckyc(d_row.get("ckyc"))
    if ck and prof["report_ckyc"]:
        r["CKYC"] = ck
    r.update({"Current/New Member Code": member, "Current/New Member Short Name": short,
              "Curr/New Account No": _s(d_row["loan_no"]), "Account Type": prof["account_type"],
              "Ownership Indicator": prof["ownership"]})
    return r, problems


def apply_state(prof, r, st, d_row, asof):
    over = st["dpd"] > 0
    disb_date = _date(d_row.get("disbursal_date")) if d_row is not None else None
    if disb_date:
        r["Date Opened/Disbursed"] = ddmmyyyy(disb_date)
    r.update({
        "Date of Last Payment": ddmmyyyy(st.get("last_money", st["last_pay"]))
        if (st.get("last_money", st["last_pay"]) and prof["fill_last_payment_date"]) else None,
        "Date Closed": ddmmyyyy(st["closed"]) if st["closed"] else None,
        "Date Reported": ddmmyyyy(asof),
        "High Credit/Sanctioned Amt": st["P"], "Current  Balance": st["balance"],
        "Amt Overdue": st["overdue"] if over else None, "No of Days Past Due": st["dpd"] if over else None,
        "Asset Classification": None if over else "01",
        "Credit Facility Status": "03" if st["settled"] else ("02" if st.get("written_off") else None),
        "Written- off Amount (Total) ": st["wo_total"] if (st["settled"] or st.get("written_off")) else None,
        "Written- off Principal Amount": st["wo_principal"] if (st["settled"] or st.get("written_off")) else None,
        "Settlement Amt": st["settle_amt"] if st["settled"] else None,
        "Rate of Interest": f"{st['roi']:.2f}", "RepaymentTenure": st["tenure"],
    })
    return r


# ------------------------------------------------------------------ spec check
def _spec_check(xlsx, member: str) -> dict:
    """Spec checks on the file made (xlsx: its path - or the bytes). The TUDF text is written to a temp file piece
    by piece and checked from there: neither the workbook nor the text is held in memory."""
    import validate_ucrf as vu
    src = io.BytesIO(xlsx) if isinstance(xlsx, (bytes, bytearray)) else xlsx
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        now = datetime.now()
        t = Path(td) / f"{member}-{now:%d%m%Y}-{now:%H%M%S}.txt"
        vu.write_tudf(src, t)                 # closes the workbook (Windows keeps open files locked)
        C = vu.Checker(keep_pass=False)       # only non-passed rows are kept (memory)
        vu.validate_txt(t, C)
    bad = pd.DataFrame(C.rows, columns=["Loan", "Segment", "Tag", "Field", "Value", "Rule", "Spec page", "Result"])
    return {"checks": C.n_checks, "passed": C.n_passed,
            "failed": int(bad["Result"].isin(["FAIL", "FIELD-REJECT"]).sum()) if len(bad) else 0,
            "warnings": int((bad["Result"] == "WARN").sum()) if len(bad) else 0, "failures": bad}


def _loan_failures(spec: dict, accounts: set) -> dict:
    """{loan: 'Field: rule; ...'} for loans of the file with a FAIL / FIELD-REJECT (file-level rows are skipped)."""
    f = spec.get("failures")
    if not spec.get("failed") or f is None or not len(f):
        return {}
    hard = f[f["Result"].isin(["FAIL", "FIELD-REJECT"]) & f["Loan"].isin(accounts)]
    out: dict = {}
    for ln, field, rule in zip(hard["Loan"], hard["Field"], hard["Rule"]):
        txt = f"{field}: {rule}"
        if txt not in out.get(ln, ""):
            out[ln] = f"{out[ln]}; {txt}" if ln in out else txt
    return out


# ------------------------------------------------------------------ main entry
def _group(note: str) -> str:
    n = note.lower()
    # collection-data guards first (their texts also contain words of older groups)
    if n.startswith("write-off conflict"):
        return "10. Write-off only in collections -> NOT reported as written off"
    if n.startswith("check payment"):
        return "11. Disbursal says closed, no closing payment -> reported OPEN with overdue"
    if n.startswith("same payment"):
        return "12. Same payment entered more than once in collections"
    if n.startswith("check amount") or n.startswith("check date"):
        return "13. Suspicious payment - check amount / date"
    if n.startswith("query"):
        return "0. QUERY - payment received, customer not in disbursal export / last file"
    if n.startswith("ignored:"):
        return "5b. Closed by the reporting date, not in last CIBIL file -> ignored"
    if "left out" in n:
        return "1. Left out of the file - fix in CRM and rerun"
    if "no closing payment by the reporting date" in n:
        return "2. Disbursal says closed, payment after reporting date -> shown OPEN"
    if "taken from collections" in n:
        return "3. Not in disbursal export -> status from collections"
    if "written off" in n or "write-off" in n or "write off" in n:
        return "8. Written-off (02)"
    if "penalty" in n:
        return "4. Penalty-only cases"
    if "missing from the previous upload" in n:
        return "5. Missing from previous upload -> added now"
    if "disbursal status wins" in n:
        return "6. Collections closed but disbursal says open -> shown OPEN"
    if "pan in the last" in n:
        return "9. PAN differs between last file and disbursal export"
    return "7. Other"


def build(profile: dict, prev: LoadResult, disb: LoadResult, coll: LoadResult, addr: LoadResult,
          asof: date, cycle: str, sample_loans: list[str] | None = None, store: RunStore | None = None) -> BuildResult:
    """Build the CIBIL file for one brand.

    profile      : profiles.get_profile(key) / new_brand_profile(...)
    prev         : inputs.load_previous(...)  - last uploaded official template (carry-forward base + template)
    disb/coll/addr: inputs.load_disbursal / load_collections / load_addresses (canonical columns, schema.py)
    asof         : reporting date (Date Reported); must be before today
    cycle        : W1/W2/W3/ME/AH/DL/DC/RR
    sample_loans : optional list of loan numbers -> only those rows, file name gets _SAMPLE
    store        : the run's RunStore (big files) - lookups and output rows on disk, same result. Used anyway when
                   an input's rows are on disk (LoadResult.stored); BuildResult.rows is then a store.OutRows.

    BuildResult.summary keys: rows, open, closed, settled, carried_forward, new_loans, missed_added,
    overdue_rows, dropped_closed_in_previous, previous_rows, left_out, spec_checks, spec_failed.
    """
    issues: list[Issue] = []
    for lr in (prev, disb, coll, addr):
        if lr is None or (lr.df is None and getattr(lr, "stored", None) is None):
            raise ValueError(f"{getattr(lr, 'kind', 'input')} file is missing or could not be read")
    if store is None:
        store = next((lr.stored.store for lr in (prev, disb, coll, addr) if lr.stored is not None), None)
    meta = prev.meta
    member, short = _s(meta.get("member_id")), _s(meta.get("short_name"))
    prev_date = meta.get("date_reported")
    prev_date = _date(prev_date) if not isinstance(prev_date, date) else prev_date
    if asof >= date.today():
        raise ValueError("Reporting date must be before today (CIBIL rejects a future/today date).")
    if prev_date and asof <= prev_date:
        raise ValueError(f"Reporting date {asof:%d-%m-%Y} must be after the previous upload's date "
                         f"{prev_date:%d-%m-%Y}.")
    prefixes = tuple(p.upper() for p in profile["account_prefixes"])
    first_upload = bool(meta.get("first_upload"))
    if first_upload:
        issues.append(Issue("INFO", "previous", "First upload for this brand: every loan in the disbursal export up to "
                                                "the reporting date is reported (open and closed), because none were "
                                                "reported to CIBIL before. Mark this file as uploaded - it becomes the "
                                                "base for the next cycle."))

    # previous upload rows of this brand
    # (no copy of the whole table: the account numbers are mapped on their own and only this brand's rows are kept)
    if store is not None:          # rows on disk: lookups read them back one loan at a time
        P = _stored_of(store, prev, ACCOUNT_COL)
        all_prev = len(P)
        mine_any, dups = False, []
        for ln, n in store.x(f"SELECT loan, COUNT(*) FROM {P.table} WHERE loan != '' GROUP BY loan"):
            if ln.upper().startswith(prefixes):
                mine_any = True
                if n > 1:
                    dups.append(ln)
        if not mine_any and not first_upload:
            raise ValueError(f"No loans starting with {', '.join(prefixes)} in the previous upload - wrong brand or file?")
        prev_dups = sorted(dups)
        del dups
    else:
        acc = prev.df[ACCOUNT_COL].map(_s)
        all_prev = len(acc)
        mine = acc.str.upper().str.startswith(prefixes)
        pdf = prev.df[mine]
        if pdf.empty and not first_upload:
            raise ValueError(f"No loans starting with {', '.join(prefixes)} in the previous upload - wrong brand or file?")
        acc = acc[mine]
        prev_dups = sorted(acc[acc.duplicated(keep=False)].unique())
    if prev_dups:
        issues.append(Issue("WARNING", "previous", f"The last CIBIL file has {len(prev_dups)} loan number(s) more than "
                                                   f"once - only the first row of each was carried forward.", prev_dups))
    def by_loan(df, multi):
        out = {}
        if "loan_no" not in df.columns:
            return out
        lns = [_s(v) for v in df["loan_no"]]
        pos = [i for i, ln in enumerate(lns) if ln and ln.upper().startswith(prefixes)]
        for i, r in _rows_of(df, pos):
            ln = lns[i]
            if multi:
                out.setdefault(ln, []).append(r)
            else:
                out.setdefault(ln, r)
        return out

    if store is not None:
        p_by = Lookup(P, prefixes, False, conv=_s, row_cls=_Row)          # every value as text (_s), like below
        d_by = Lookup(_stored_of(store, disb, "loan_no"), prefixes, False, row_cls=_Row)
        c_by = Lookup(_stored_of(store, coll, "loan_no"), prefixes, True, row_cls=_Row)
        a_by = Lookup(_stored_of(store, addr, "loan_no"), prefixes, True, row_cls=_Row)
        del P
    else:
        p_by = {}
        p_keys = acc.tolist()
        for i, r in _rows_of(pdf, range(len(pdf)), _s):        # every value as text (_s), like before
            p_by.setdefault(p_keys[i], r)
        del acc, mine, pdf, p_keys
        d_by, c_by, a_by = by_loan(disb.df, False), by_loan(coll.df, True), by_loan(addr.df, True)
    keep = {s.strip() for s in sample_loans if s.strip()} if sample_loans else None
    rows = _Out(keep, bool(profile.get("address_strip_state_pin", True)), store)
    log, missed_loans, no_sheet, ignored = [], [], [], []
    carried = dropped = new = missed = left_out = closed_earlier = 0

    # 1) carry forward the previous upload's open loans
    for ln, p in p_by.items():
        if p.get("Date Closed"):
            dropped += 1
            continue
        st = roll_forward(profile, d_by.get(ln), c_by.get(ln, []), p, asof, prev_date)
        if st is None:
            log.append((ln, "Left out - no loan data found anywhere"))
            left_out += 1
            continue
        r = {k: (v if v != "" else None) for k, v in p.items() if not str(k).startswith("Unnamed")}
        if not r.get("CKYC") and ln in d_by and profile["report_ckyc"]:
            r["CKYC"] = valid_ckyc(d_by[ln].get("ckyc")) or None
        r["Current/New Member Code"], r["Current/New Member Short Name"] = member, short
        rows.append(apply_state(profile, r, st, d_by.get(ln), asof))
        carried += 1
        if under_age(_date(p.get("Date of Birth")), _date(p.get("Date Opened/Disbursed"))):
            # already with CIBIL -> keep reporting it (dropping it would leave a stale open account), but flag it
            log.append((ln, f"Wrong DOB: age under {MIN_AGE} at disbursal in the last CIBIL file - still reported "
                            f"because CIBIL already has this loan; fix the DOB in CRM"))
        if ln not in d_by:
            no_sheet.append(ln)
        log += [(ln, n) for n in st["notes"]]

    # 2) loans not in the previous upload
    for ln, d in d_by.items():
        dd = _date(d.get("disbursal_date"))
        if ln in p_by or not dd or dd > asof:
            continue
        st = roll_forward(profile, d, c_by.get(ln, []), None, asof, prev_date)
        if st is None:
            continue
        # The last file's cut-off is the day BEFORE its reporting date (team's D2D W3 23-11 has loans up to 21-11),
        # so a loan disbursed ON that date is a new loan for this file, not a missed one (Anuj 2026-12-09).
        if prev_date and dd < prev_date:
            if st["closed"] and st["closed"] <= prev_date:
                closed_earlier += 1            # closed & reported in an earlier file (e.g. W2) -> not shown again
                continue
            # Not in the last file: status AS OF THIS REPORTING DATE decides (Anuj 2026-12-08/09).
            #  * closed by the reporting date (closing payment in collections)      -> ignore
            #  * sheet says closed today, but no closing payment by the reporting date -> it was still OPEN on that
            #    date (export pulled later) -> add it open, the next file closes it. Only when that is certain: the
            #    repayment was not due yet on the reporting date (no overdue can be invented), or the collections show
            #    the closing payment after the reporting date. Otherwise a missing collection row could turn a closed
            #    loan into a fake default -> ignore and list it.
            if st["closed"]:
                ignored.append((ln, st))
                log.append((ln, f"Ignored: closed on {st['closed']:%d-%m-%Y} and not in the last CIBIL file"))
                continue
            if _s(d.get("status")).lower() in CLOSING_STATUSES:
                c_rows = c_by.get(ln, [])
                closes_later = any(_s(r.get("status")).lower() in CLOSING_STATUSES and _date(r.get("collected_date"))
                                   and _date(r["collected_date"]) > asof for r in c_rows)
                not_due_yet = bool(st["repay"] and st["repay"] > asof)
                if not (closes_later or not_due_yet):
                    ignored.append((ln, st))
                    log.append((ln, "Ignored: closed in the disbursal sheet, not in the last CIBIL file, and the "
                                    "collections do not show when it closed"))
                    continue
            st["notes"].append(f"Disbursed {dd:%d-%m-%Y} but missing from the previous upload - added now")
            is_missed = True
        else:
            is_missed = False
        r, problems = new_row(profile, d, a_by.get(ln, []), member, short)
        if problems:
            log.append((ln, f"Left out of the file: {'; '.join(problems)}"))
            left_out += 1
            if is_missed:
                missed_loans.append((ln, st, f"NOT in file: {'; '.join(problems)}"))
            continue
        if is_missed:
            missed_loans.append((ln, st, ""))
        if r.get("Address Line 1") and len(r["Address Line 1"]) < 10:
            st["notes"].append(f"Address only {len(r['Address Line 1'])} characters - get the full address")
        rows.append(apply_state(profile, r, st, d, asof))
        missed += is_missed
        new += not is_missed
        log += [(ln, n) for n in st["notes"]]

    # 3) QUERIES: payment received in this period, but the customer is in neither the disbursal export nor the
    #    previous upload -> we cannot report the loan; ask CRM for the customer's disbursal data (Anuj 2026-12-04)
    q_from = prev_date or asof.replace(day=1) - timedelta(days=1)
    qrows = []
    for ln, pays in c_by.items():
        if ln in d_by or ln in p_by:
            continue
        for r in pays:
            pdt = _date(r.get("collected_date"))
            if pdt and q_from < pdt <= asof:
                qrows.append({"Loan No": ln, "Customer Name": _s(r.get("name")), "Mobile": _s(r.get("mobile")),
                              "Payment Date": pdt.strftime("%d-%m-%Y"), "Amount": float(_d(r.get("amount"))),
                              "Payment Status": _s(r.get("status")).title(), "Remark": _s(r.get("remark")),
                              "Query": "Payment received but customer not in the disbursal export or the last CIBIL "
                                       "file - please provide this customer's data in the disbursal sheet"})
    queries = pd.DataFrame(qrows, columns=["Loan No", "Customer Name", "Mobile", "Payment Date", "Amount",
                                           "Payment Status", "Remark", "Query"])
    if len(queries):
        q_loans = sorted(queries["Loan No"].unique())
        issues.append(Issue("WARNING", "collections",
                            f"QUERY: {len(queries)} payment(s) from {len(q_loans)} customer(s) received between "
                            f"{q_from + timedelta(days=1):%d-%m-%Y} and {asof:%d-%m-%Y}, but these customers are not in "
                            f"the disbursal export or the last CIBIL file. Please provide their data in the "
                            f"disbursal sheet and run again.", q_loans))
        for ln in q_loans:
            log.append((ln, "QUERY: payment received but customer not in disbursal export or last CIBIL file - "
                            "provide disbursal data"))

    if sample_loans:          # (rows: only these loans were kept, see _Out)
        missed_loans = [x for x in missed_loans if x[0] in keep]
        no_sheet = [ln for ln in no_sheet if ln in keep]
        ignored = [x for x in ignored if x[0] in keep]
        log = [x for x in log if x[0] in keep]
        missing = sorted(keep - rows.accounts() - {x[0] for x in log})
        if missing:
            issues.append(Issue("WARNING", "output", f"{len(missing)} test loan(s) not in this month's file (wrong "
                                                     f"number, other brand, or closed in an earlier file)", missing))

    # address text without state / PIN / junk (Anuj 2026-12-09) - for every row, carried forward or new: done as
    # each row was added (_Out.append)
    addr_cleaned = rows.addr_cleaned

    # 4) DUPLICATE CHECKS on the final file (Anuj 2026-12-04)
    #    - a loan number must appear only once
    #    - a loan number must belong to ONE PAN (last file vs disbursal export must agree)
    #    - the same PAN on several loans is fine (repeat customer) -> info only
    dup_loans = rows.dup_accounts()
    if dup_loans:
        issues.append(Issue("ERROR", "output", f"{len(dup_loans)} loan number(s) appear more than once in the file - "
                                               f"do not upload; tell the analyst.", dup_loans))
    pan_conflicts = []
    for r in rows:
        ln, pan_row = r["Curr/New Account No"], _s(r.get("Income Tax ID Number")).upper()
        d = d_by.get(ln)
        pan_d = _s(d.get("pan")).upper() if d is not None else ""
        if pan_row and pan_d and pan_row != pan_d:
            pan_conflicts.append(ln)
            diff = [f"char {i + 1}: {a} vs {b}" for i, (a, b) in enumerate(zip(pan_row, pan_d)) if a != b][:3]
            if len(pan_row) != len(pan_d):
                diff.append("different length")
            log.append((ln, f"PAN in the last CIBIL file differs from the disbursal export ({', '.join(diff)}; last "
                            f"file PAN kept) - check in CRM"))
    if pan_conflicts:
        issues.append(Issue("WARNING", "output", f"{len(pan_conflicts)} loan number(s) have a different PAN in the last "
                                                 f"CIBIL file and in the disbursal export - check in CRM.", pan_conflicts))
    repeat_pans = rows.repeat_pans()
    if repeat_pans:
        issues.append(Issue("INFO", "output", f"{repeat_pans:,} customer(s) (same PAN) have more than one loan in the "
                                              f"file - this is allowed (repeat customers).", []))

    # checklist
    row_by = rows.by_acc()
    ck = []
    for ln, note in log:
        r, d = row_by.get(ln), d_by.get(ln)
        ck.append({"Group": _group(note), "Loan No": ln,
                   "Mobile": _s(d.get("mobile")) if d else _s((p_by.get(ln) or {}).get("Telephone No.Mobile")),
                   "Disbursal Status": _s(d.get("status")) if d else "(not in disbursal export)",
                   "In file as": ("not in file" if r is None else
                                  f"closed {r.get('Date Closed')}" if r.get("Date Closed") else "open"),
                   "Overdue": (r or {}).get("Amt Overdue"), "DPD": (r or {}).get("No of Days Past Due"),
                   "Note": note})
    checklist = pd.DataFrame(ck, columns=["Group", "Loan No", "Mobile", "Disbursal Status", "In file as",
                                          "Overdue", "DPD", "Note"]).sort_values(["Group", "Loan No"])
    del ck
    # collection-data guards: loans per group (a loan can have two notes in one group) + overdue at risk
    _gn = checklist["Group"].str.split(".").str[0]
    guards = {k: int(checklist.loc[_gn == g, "Loan No"].nunique()) for k, g in
              (("writeoff_conflicts", "10"), ("check_payment", "11"), ("duplicate_payments", "12"),
               ("suspicious_payments", "13"))}
    guards["check_payment_overdue"] = int(pd.to_numeric(checklist.loc[_gn == "11", "Overdue"], errors="coerce")
                                          .fillna(0).sum())
    lost = checklist[checklist["Group"].str.startswith("1.")]["Loan No"].tolist() if left_out else None
    # cases to show by name (Anuj 2026-12-08): not closed in the disbursal export but never in the last CIBIL file,
    # and in the last CIBIL file, not in the disbursal export, and closed/written off from the collections
    # (still open -> no warning, just carried forward: Anuj 2026-12-09)
    def reported_as(r):
        if r.get("Credit Facility Status") == "02":
            return "Written off (02)"
        if r.get("Credit Facility Status") == "03":
            return f"Settled {r.get('Date Closed')}"
        return f"Closed {r.get('Date Closed')}" if r.get("Date Closed") else "Open"

    def day(v):
        return _date(v).strftime("%d-%m-%Y") if _date(v) else ""

    missed_df = pd.DataFrame([{
        "Loan No": ln, "Customer Name": _s(d_by[ln].get("name")), "Mobile": _s(d_by[ln].get("mobile")),
        "Disbursed On": day(d_by[ln].get("disbursal_date")), "Due Date": day(d_by[ln].get("repay_date")),
        "Loan Amount": m_st["P"], "Paid": m_st["paid"], "Disbursal Status": _s(d_by[ln].get("status")),
        "Reported As": why or reported_as(row_by.get(ln, {})),
        "Overdue": (row_by.get(ln) or {}).get("Amt Overdue") or 0, "DPD": (row_by.get(ln) or {}).get("No of Days Past Due") or 0,
    } for ln, m_st, why in missed_loans], columns=["Loan No", "Customer Name", "Mobile", "Disbursed On", "Due Date",
                                                   "Loan Amount", "Paid", "Disbursal Status", "Reported As", "Overdue",
                                                   "DPD"])
    no_sheet_df = pd.DataFrame([{
        "Loan No": ln, "Customer Name": _s(row_by[ln].get("Consumer Name")),
        "Mobile": _s(row_by[ln].get("Telephone No.Mobile")), "Date Opened": _s(row_by[ln].get("Date Opened/Disbursed")),
        "Loan Amount": row_by[ln].get("High Credit/Sanctioned Amt"), "Reported As": reported_as(row_by[ln]),
        "Overdue": row_by[ln].get("Amt Overdue") or 0, "DPD": row_by[ln].get("No of Days Past Due") or 0,
        "In Collections": "Yes" if c_by.get(ln) else "No",
    } for ln in no_sheet if reported_as(row_by[ln]) != "Open"],   # still open -> just carried forward, not listed
        columns=["Loan No", "Customer Name", "Mobile", "Date Opened", "Loan Amount", "Reported As",
                 "Overdue", "DPD", "In Collections"])
    ignored_df = pd.DataFrame([{
        "Loan No": ln, "Customer Name": _s(d_by[ln].get("name")), "Mobile": _s(d_by[ln].get("mobile")),
        "Disbursed On": day(d_by[ln].get("disbursal_date")), "Due Date": day(d_by[ln].get("repay_date")),
        "Loan Amount": i_st["P"], "Paid": i_st["paid"], "Disbursal Status": _s(d_by[ln].get("status")),
        "Closing Payment": day(i_st["closed"]) or "none by the reporting date",
    } for ln, i_st in ignored], columns=["Loan No", "Customer Name", "Mobile", "Disbursed On", "Due Date",
                                         "Loan Amount", "Paid", "Disbursal Status", "Closing Payment"])
    # The tables above are the last use of the per-loan lookups: free them before the template is written and
    # spec-checked (the two biggest steps of a run), so those reuse that memory instead of adding to it.
    brand_previous_rows = len(p_by)
    del row_by, d_by, c_by, a_by, p_by

    header = {"member_id": member, "short_name": short, "cycle": cycle, "date_reported": ddmmyyyy(asof)}
    sfx = "_SAMPLE" if sample_loans else ""
    out_name = f"Consumer_{cycle}_{asof:%d%m%Y}_{member}_{profile['brand_suffix']}{sfx}.xlsx"
    tdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
    try:
        tpl = Path(tdir.name) / "template.xlsx"
        if meta.get("template_path"):        # store mode: the previous file was copied to the run's temp folder
            shutil.copyfile(meta["template_path"], tpl)
        else:
            tpl.write_bytes(meta["template_bytes"])
        out = Path(tdir.name) / out_name
        write_cibil_template(tpl, out, header, rows.rows)
        spec = _spec_check(out, member)       # checked from the file on disk

        # A loan that fails CIBIL's format check must not block the whole file (Anuj 2026-12-31: the correct data
        # must always be downloadable) -> take those loans out, list them for CRM, write and check the file again.
        # File-level failures (header, file name...) cannot be fixed that way and still block the download.
        removed, removed_rows, removed_fails = {}, {}, []
        for _ in range(3):
            bad = _loan_failures(spec, rows.accounts())
            if not bad:
                break
            removed.update(bad)
            f = spec["failures"]
            removed_fails.append(f[f["Loan"].isin(bad)])
            kept = _Out(None, False, store)   # rows are final already (address cleaned) -> no second clean
            for r in rows.rows:
                if r[_Out.ACC] in bad:
                    removed_rows[r[_Out.ACC]] = r
                else:
                    kept.append(r)
            kept.addr_cleaned = rows.addr_cleaned
            rows = kept
            write_cibil_template(tpl, out, header, rows.rows)
            spec = _spec_check(out, member)
        if removed:
            f = spec["failures"]
            spec["failures"] = pd.concat(removed_fails + [f], ignore_index=True)
            spec["removed_loans"] = len(removed)
            left_out += len(removed)
            checklist.loc[checklist["Loan No"].isin(removed), "In file as"] = "not in file"
            extra = pd.DataFrame([{
                "Group": _group("left out"), "Loan No": ln,
                "Mobile": _s((removed_rows.get(ln) or {}).get("Telephone No.Mobile")), "Disbursal Status": "",
                "In file as": "not in file", "Overdue": (removed_rows.get(ln) or {}).get("Amt Overdue"),
                "DPD": (removed_rows.get(ln) or {}).get("No of Days Past Due"),
                "Note": f"Left out of the file: format check failed - {why}"} for ln, why in removed.items()],
                columns=checklist.columns).fillna("")
            checklist = pd.concat([checklist, extra], ignore_index=True).sort_values(["Group", "Loan No"])
            lost = checklist[checklist["Group"].str.startswith("1.")]["Loan No"].tolist()
            for df in (missed_df, no_sheet_df):
                if len(df):
                    df.loc[df["Loan No"].isin(removed), "Reported As"] = "NOT in file: format check failed"
            issues.append(Issue("WARNING", "output", f"{len(removed)} loan(s) failed CIBIL's format check and were "
                                                     f"left out of the file - see the checklist and the format "
                                                     f"failures, fix in CRM and rerun", sorted(removed)))
        try:
            tpl.unlink()
        except OSError:
            pass

        if spec["failed"]:
            issues.append(Issue("WARNING", "output", f"{spec['failed']} spec check(s) failed - see the spec report "
                                                     f"before uploading", []))

        if left_out:
            issues.append(Issue("WARNING", "output", f"{len(lost)} loan(s) left out of the file (missing address/DOB/"
                                                     f"PAN etc.) - fix in CRM and rerun", lost))
        buf = io.BytesIO()
        with pd.ExcelWriter(buf) as w:
            checklist.to_excel(w, sheet_name="Checklist", index=False)
            if len(missed_df):
                missed_df.to_excel(w, sheet_name="Not in last CIBIL file", index=False)
            if len(no_sheet_df):
                no_sheet_df.to_excel(w, sheet_name="Closed, not in disbursal", index=False)
            if len(queries):
                queries.to_excel(w, sheet_name="Queries for CRM", index=False)
            if len(spec["failures"]):
                spec["failures"].to_excel(w, sheet_name="Spec check - not passed", index=False)
        qbuf = io.BytesIO()
        if len(queries):
            with pd.ExcelWriter(qbuf) as w:
                queries.to_excel(w, sheet_name="Queries for CRM", index=False)
        n_closed = rows.closed
        summary = {"rows": len(rows), "open": len(rows) - n_closed, "closed": n_closed,
                   "settled": rows.settled,
                   "written_off": rows.written_off,
                   "carried_forward": carried, "new_loans": new, "missed_added": missed,
                   "ignored_closed": len(ignored_df), "first_upload": first_upload,
                   "addresses_cleaned": addr_cleaned,
                   "overdue_rows": rows.overdue,
                   "dropped_closed_in_previous": dropped, "previous_rows": all_prev, "brand_previous_rows": brand_previous_rows,
                   "left_out": left_out, "format_left_out": len(removed), **guards, "spec_checks": spec["checks"],
                   "spec_failed": spec["failed"],
                   "previous_date": prev_date.strftime("%d-%m-%Y") if prev_date else "",
                   "queries": int(queries["Loan No"].nunique()) if len(queries) else 0,
                   "closed_earlier_not_shown": closed_earlier, "duplicate_loans": len(dup_loans),
                   "pan_conflicts": len(pan_conflicts), "repeat_pan_customers": repeat_pans}
        xlsx_bytes = out.read_bytes()             # the file's bytes, read last (only the result needs them)
        return BuildResult(header=header, rows=rows.rows, summary=summary, checklist=checklist, issues=issues,
                           template_xlsx=xlsx_bytes, checklist_xlsx=buf.getvalue(), spec_report=spec,
                           output_name=out_name, queries=queries, queries_xlsx=qbuf.getvalue(), missed=missed_df,
                           not_in_disbursal=no_sheet_df, ignored_closed=ignored_df)
    finally:
        tdir.cleanup()
