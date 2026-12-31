"""
Input loaders for the CIBIL tool: turn each brand's raw exports into the canonical schema (see schema.py).

Nothing here raises on a messy file - problems come back as Issue objects in plain English.
"""
from __future__ import annotations

import bisect
import codecs
import shutil
from array import array
import csv
import io
import itertools
import re
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from .schema import (
    ACCOUNT_COL, ADDRESS_COLUMNS, CLOSING_STATUSES, COLLECTION_COLUMNS, CYCLES, DISBURSAL_COLUMNS,
    OPEN_STATUSES, TEMPLATE_HEADER_ROW, TEMPLATE_SHEET, WRITE_OFF_STATUSES, Issue, LoadResult,
)
from .store import RunStore, SeenSet, StoredRows, Writer, dord, skey

# Standard row-10 headers of the official CIBIL upload template (exact text, incl. odd spacing).
STANDARD_TEMPLATE_HEADERS = [
    'Consumer Name', 'Date of Birth', 'Gender', 'Income Tax ID Number', 'Passport Number', 'Passport Issue Date',
    'Passport Expiry Date', 'Voter ID Number', 'Driving License Number', 'Driving License Issue Date',
    'Driving License Expiry Date', 'Ration Card Number', 'Universal ID Number', 'Additional ID #1',
    'Additional ID #2', 'Telephone No.Mobile', 'Telephone No.Residence', 'Telephone No.Office',
    'Extension Office', 'Telephone No.Other ', 'Extension Other', 'Email ID 1', 'Email ID 2', 'Address Line 1',
    'State Code 1', 'PIN Code 1', 'Address Category 1', 'Residence Code 1', 'Address Line 2', 'State Code 2',
    'PIN Code 2', 'Address Category 2', 'Residence Code 2', 'Current/New Member Code',
    'Current/New Member Short Name', 'Curr/New Account No', 'Account Type', 'Ownership Indicator',
    'Date Opened/Disbursed', 'Date of Last Payment', 'Date Closed', 'Date Reported',
    'High Credit/Sanctioned Amt', 'Current  Balance', 'Amt Overdue', 'No of Days Past Due', 'Old Mbr Code',
    'Old Mbr Short Name', 'Old Acc No', 'Old Acc Type', 'Old Ownership Indicator',
    'Suit Filed / Wilful Default', 'Credit Facility Status', 'Asset Classification', 'Value of Collateral',
    'Type of Collateral', 'Credit Limit', 'Cash Limit', 'Rate of Interest', 'RepaymentTenure', 'EMI Amount',
    'Written- off Amount (Total) ', 'Written- off Principal Amount', 'Settlement Amt', 'Payment Frequency',
    'Actual Payment Amt', 'Occupation Code', 'Income', 'Net/Gross Income Indicator',
    'Monthly/Annual Income Indicator', 'CKYC', 'G RAM G',
]

FRIENDLY = {
    "loan_no": "Loan Number", "disbursal_date": "Disbursal Date", "loan_amount": "Loan Amount",
    "repay_date": "Repayment (Due) Date", "status": "Loan Status", "roi_pct_day": "Interest Rate (ROI)",
    "tenure_days": "Tenure (days)", "name": "Customer Name", "dob": "Date of Birth", "gender": "Gender",
    "mobile": "Mobile Number", "pan": "PAN", "repayment_amount": "Repayment Amount", "email": "Email",
    "state": "State", "ckyc": "CKYC Number", "aadhaar": "Aadhaar", "employment": "Employment",
    "monthly_income": "Monthly Income", "collected_date": "Collected Date", "amount": "Collected Amount",
    "remark": "Remark", "wave_off": "Wave Off / Discount", "penalty": "Penalty",
    "settlement_amount": "Settlement Amount", "approval_amount": "Approval Amount", "address": "Address",
    "pincode": "Pincode", "city": "City", "address_type": "Address Type", "address_status": "Address Status",
}

_BLOCK_WORDS = {"account", "acc", "bank", "ifsc", "cheque", "reference", "ref", "fee", "lead"}
_MAX_LOANS_SHOWN = 10


# ------------------------------------------------------------------ small helpers
def _spaced(s: Any) -> str:
    s = "" if s is None else str(s)
    s = re.sub(r"[._\-/\\()]+", " ", s.lower())
    s = re.sub(r"[^a-z0-9 ]+", "", s)
    return re.sub(r"\s+", " ", s).strip()


def _key(s: Any) -> str:
    return _spaced(s).replace(" ", "")


def _blank(v: Any) -> bool:
    if v is None:
        return True
    if isinstance(v, float) and np.isnan(v):
        return True
    s = str(v).strip()
    return s == "" or s.lower() in ("nan", "none", "nat", "null", "<na>")


def _clean(v: Any) -> str | None:
    return None if _blank(v) else str(v).strip()


def _sample(loans: list[str]) -> list[str]:
    seen, out = set(), []
    for x in loans:
        if x and x not in seen:
            seen.add(x)
            out.append(x)
        if len(out) >= _MAX_LOANS_SHOWN:
            break
    return out


def _issue(level, kind, msg, loans=None) -> Issue:
    return Issue(level, kind, msg, _sample(list(loans or [])))


# ------------------------------------------------------------------ file reading
# Files are STREAMED: rows are read one at a time and only the matched columns are kept, so memory follows the
# columns we use, not the size of the export. Cell values are exactly what the old whole-file reading gave
# (pd.read_excel(header=None, dtype=str) for .xlsx/.xls, the csv module for text files) - checked file by file.
_READ_FAIL = ("We couldn't read '{}'. It may be damaged or not a real Excel/CSV file. "
              "Try opening it in Excel and saving it again as .xlsx.")
_PD_NA = frozenset(['', '#N/A', '#N/A N/A', '#NA', '-1.#IND', '-1.#QNAN', '-NaN', '-nan', '1.#IND', '1.#QNAN',
                    '<NA>', 'N/A', 'NA', 'NULL', 'NaN', 'None', 'n/a', 'nan', 'null'])   # pandas' default NA strings
_INTERN_MAX = 200_000          # share repeated cell texts (dates, statuses) per column, up to this many distinct


class _NoCloseRaw(io.RawIOBase):
    """Binary view of a file for TextIOWrapper that never closes the file underneath."""

    def __init__(self, fh):
        super().__init__()
        self._fh = fh

    def readable(self):
        return True

    def seekable(self):
        return True

    def seek(self, pos, whence=0):
        return self._fh.seek(pos, whence)

    def tell(self):
        return self._fh.tell()

    def readinto(self, b):
        d = self._fh.read(len(b))
        n = len(d)
        b[:n] = d
        return n


class _Src:
    """One input file, opened for streaming. Only in-memory uploads (objects with getvalue) are held as bytes."""

    def __init__(self, file: Any):
        self.name = "file"
        self.error: str | None = None
        self.size = 0
        self._fh = None
        self._own = False
        self._head = b""
        try:
            if isinstance(file, (str, Path)):
                p = Path(file)
                self.name = p.name
                self._fh, self._own = open(p, "rb"), True
            else:
                nm = getattr(file, "name", None)
                self.name = Path(str(nm)).name if nm else "uploaded file"
                if hasattr(file, "getvalue"):
                    d = file.getvalue()
                    self._fh, self._own = io.BytesIO(d.encode("utf-8") if isinstance(d, str) else bytes(d)), True
                else:
                    seek_ok = False
                    try:
                        seek_ok = bool(file.seekable()) if hasattr(file, "seekable") else hasattr(file, "seek")
                        if seek_ok:
                            file.seek(0)
                    except Exception:
                        seek_ok = False
                    if seek_ok and isinstance(file.read(0), (bytes, bytearray)):
                        self._fh = file                       # stream the caller's file (e.g. an upload on disk)
                    else:                                     # text-mode or not seekable: read it, as before
                        d = file.read()
                        self._fh, self._own = io.BytesIO(d.encode("utf-8") if isinstance(d, str) else bytes(d)), True
            self._fh.seek(0, 2)
            self.size = self._fh.tell()
            self._fh.seek(0)
            self._head = self._fh.read(8) or b""
            self._fh.seek(0)
        except Exception:
            self.error = f"We couldn't open '{self.name}'. Please check the file is not open in another program and upload it again."
        if self.error is None and self.size == 0:
            self.error = f"'{self.name}' is empty."

    @property
    def kind(self) -> str:
        d = self._head
        if d[:2] == b"PK":
            return "xlsx"
        if d[:4] == b"\xd0\xcf\x11\xe0":
            return "xls"
        return "csv"

    def stream(self):
        self._fh.seek(0)
        return self._fh

    def read_all(self) -> bytes:
        self._fh.seek(0)
        return self._fh.read()

    def close(self) -> None:
        if self._own and self._fh is not None:
            try:
                self._fh.close()
            except Exception:
                pass


def _pd_cell(cell) -> Any:
    """pandas' OpenpyxlReader._convert_cell (pandas 2.3)."""
    v = cell.value
    if v is None:
        return ""
    t = cell.data_type
    if t == "e":
        return np.nan
    if t == "n":
        iv = int(v)
        return iv if iv == v else float(v)
    return v


def _pd_bom(row: list) -> list:
    """pandas PythonParser._check_for_bom: a BOM at the start of the sheet's first cell is dropped."""
    if not row or not isinstance(row[0], str) or not row[0] or row[0][0] != "\ufeff":
        return row
    f = row[0]
    if len(f) > 1 and f[1] == '"':
        end = f[2:].index('"') + 2
        new = f[2:end]
        if len(f) > end + 1:
            new += f[end + 1:]
    else:
        new = f[1:]
    return [new] + row[1:]


def _pd_text(v: Any) -> str | None:
    """dtype=str + pandas' default NA strings + .where(notna, None) + _clean, as the old reading did."""
    if isinstance(v, str):
        return None if v in _PD_NA else _clean(v)
    if isinstance(v, float) and v != v:
        return None
    return _clean(str(v))


class _Rows:
    """Rows of a file as lists of cleaned text (None for blank). Iterate once.
    After project(width, keep), rows come back as only the `keep` cells, or None when the row is blank in its first
    `width` cells. .error is set (and iteration stops) if the file can't be read; .has_data is False for a file with
    no data at all. Both are final only once the rows have been read to the end."""

    def __init__(self, src: _Src):
        self.src = src
        self.error: Issue | None = None
        self.has_data = False
        self._width: int | None = None
        self._keep: list[int] = []

    def project(self, width: int, keep: list[int]) -> None:
        self._width, self._keep = width, keep

    def _out(self, row: list) -> list | None:
        if self._width is None:
            return row
        if not any(c is not None for c in row[: self._width]):
            return None
        n = len(row)
        return [row[i] if i < n else None for i in self._keep]

    def __iter__(self):
        try:
            k = self.src.kind
            if k == "xlsx":
                yield from self._xlsx()
            elif k == "xls":
                yield from self._xls()
            else:
                yield from self._csv()
        except Exception:
            self.error = Issue("ERROR", "", _READ_FAIL.format(self.src.name))

    # .xlsx: openpyxl read-only, row by row - what pandas does, without holding the whole sheet
    def _xlsx(self):
        import openpyxl
        wb = openpyxl.load_workbook(self.src.stream(), read_only=True, data_only=True, keep_links=False)
        try:
            sheet = wb.worksheets[0]
            if wb.read_only:
                sheet.reset_dimensions()
            memo: dict[int, dict[int, Any]] = {}     # pandas sanitize_objects: 1/True and 0/False share one form
            first = True
            for cells in sheet.rows:
                vals = [_pd_cell(c) for c in cells]
                if not self.has_data and any(v != "" for v in vals):
                    self.has_data = True
                if first:
                    vals = _pd_bom(vals)
                    first = False
                n = len(vals)
                for i in (range(n) if self._width is None else [i for i in self._keep if i < n]):
                    v = vals[i]
                    if (v is True or v is False or type(v) is int) and v in (0, 1):
                        m = memo.setdefault(i, {})
                        key = int(v)
                        if key in m:
                            vals[i] = m[key]
                        else:
                            m[key] = v
                if self._width is None:
                    yield [_pd_text(v) for v in vals]
                    continue
                w = min(self._width, n)
                if not any(_pd_text(vals[i]) is not None for i in range(w)):
                    yield None
                    continue
                yield [_pd_text(vals[i]) if i < n else None for i in self._keep]
        finally:
            wb.close()

    # .xls: xlrd reads the whole workbook (these files stop at 65,536 rows), exactly as before
    def _xls(self):
        try:
            import xlrd  # noqa: F401
        except ImportError:
            self.error = Issue("ERROR", "", f"'{self.src.name}' is an old-style Excel (.xls) file that we can't read here. "
                               "Please open it in Excel, choose File > Save As > Excel Workbook (.xlsx), and upload that.")
            return
        df = pd.read_excel(io.BytesIO(self.src.read_all()), header=None, dtype=str, engine="xlrd")
        if df.shape[0] == 0 or df.shape[1] == 0:
            return
        self.has_data = True
        df = df.astype(object).where(df.notna(), None)
        for row in df.itertuples(index=False, name=None):
            yield self._out([_clean(v) for v in row])

    # text: same encoding order and delimiter rule as before, decoded and split as a stream
    def _csv(self):
        fh = self.src.stream()
        enc, errors = None, "strict"
        for e in ("utf-8", "utf-8-sig", "cp1252"):
            dec = codecs.getincrementaldecoder(e)()
            fh.seek(0)
            try:
                while True:
                    chunk = fh.read(1 << 20)
                    if not chunk:
                        dec.decode(b"", final=True)
                        break
                    dec.decode(chunk)
            except UnicodeDecodeError:
                continue
            enc = e
            break
        if enc is None:
            enc, errors = "latin-1", "replace"
        delim = self._delimiter(enc, errors)
        fh.seek(0)
        tw = io.TextIOWrapper(io.BufferedReader(_NoCloseRaw(fh), 1 << 20), encoding=enc, errors=errors, newline="")
        try:
            def lines():
                first = True
                for line in tw:
                    if first:
                        first = False
                        line = line.lstrip("\ufeff")
                        if not line:
                            continue
                    yield line
            for r in csv.reader(lines(), delimiter=delim):
                if r:
                    self.has_data = True
                if self._width is None:
                    yield [_clean(c) for c in r]
                    continue
                w = min(self._width, len(r))
                if not any(_clean(r[i]) is not None for i in range(w)):
                    yield None
                    continue
                n = len(r)
                yield [_clean(r[i]) if i < n else None for i in self._keep]
        finally:
            tw.close()

    def _delimiter(self, enc: str, errors: str) -> str:
        """First line of the first 5000 characters (after any leading BOM); the most frequent of , TAB ; |"""
        fh = self.src.stream()
        tw = io.TextIOWrapper(io.BufferedReader(_NoCloseRaw(fh), 1 << 16), encoding=enc, errors=errors, newline="")
        try:
            buf = tw.read(5000)
            while True:
                s = buf.lstrip("\ufeff")
                need = 5000 - len(s)
                if need <= 0:
                    break
                more = tw.read(need)
                if not more:
                    break
                buf += more
        finally:
            tw.close()
        first = s[:5000].split("\n", 1)[0]
        return max([",", "\t", ";", "|"], key=lambda c: first.count(c))


def _read_table(src: _Src, alias_keys: set[str], select=None, header_only: bool = False, make_filter=None,
                make_sink=None):
    """Header = the best of the first 10 rows (_find_header), trailing blank heading cells dropped. Body = the rows
    below it, cut/padded to the header width, fully blank rows dropped - and only the columns `select(header)`
    returns are kept. -> (error Issue | None, header, header row index, {position: values}, n rows, select extra).
    make_sink(keep, extra) -> sink(row): every kept row goes to the sink instead of being kept (big files: the
    loader converts and stores rows as they come; {position: values} is then empty)."""
    rows = _Rows(src)
    it = iter(rows)
    top = list(itertools.islice(it, 10))
    hdr = _find_header(top, alias_keys) if top else 0
    header = list(top[hdr]) if top else []
    while header and header[-1] is None:
        header.pop()
    width = len(header)
    keep, extra = select(header) if select else ([], None)
    if header and not keep:
        keep = [0]                     # keeps the row count when no column matched
    flt = make_filter(keep, extra) if make_filter else None     # False = row not stored (another product)
    sink = make_sink(keep, extra) if (make_sink and not header_only) else None
    cols: list[list] = [[] for _ in keep] if sink is None else []
    caches: list[dict | None] = [{} for _ in keep]
    n = 0

    def add(r):
        nonlocal n
        if sink is not None:
            sink(r)
            n += 1
            return
        for k, v in enumerate(r):
            c = caches[k]
            if v is not None and c is not None:
                v = c.setdefault(v, v)
                if len(c) > _INTERN_MAX:
                    caches[k] = None
            cols[k].append(v)
        n += 1

    if header_only:
        for _ in it:                   # read to the end: a damaged file gives the same answer as before
            pass
    else:
        for r in top[hdr + 1:]:
            r = r[:width]
            if any(c is not None for c in r):
                r = [r[i] if i < len(r) else None for i in keep]
                if flt is None or flt(r):
                    add(r)
        del top
        rows.project(width, keep)
        for r in it:
            if r is not None and (flt is None or flt(r)):
                add(r)
    if rows.error:
        return rows.error, header, hdr, {}, 0, extra
    if not rows.has_data:
        return Issue("ERROR", "", f"'{src.name}' has no data in it."), header, hdr, {}, 0, extra
    return None, header, hdr, ({k: cols[k] for k in range(len(keep))} if sink is None else {}), n, extra


def _alias_keys(columns: list[tuple]) -> set[str]:
    return {_key(a) for _, _, _, al in columns for a in al}


_ALL_ALIAS_KEYS = _alias_keys(DISBURSAL_COLUMNS) | _alias_keys(COLLECTION_COLUMNS) | _alias_keys(ADDRESS_COLUMNS)


def _find_header(grid: list[list[str | None]], alias_keys: set[str]) -> int:
    best, best_n = 0, 0
    for i, row in enumerate(grid[:10]):
        n = len({_key(c) for c in row if c and _key(c) in alias_keys})
        if n > best_n:
            best, best_n = i, n
    return best


# ------------------------------------------------------------------ column matching
def _match_columns(header: list[str | None], columns: list[tuple], overrides: dict[str, str] | None,
                   kind: str) -> tuple[dict[str, int], list[Issue]]:
    """canonical -> column index."""
    issues: list[Issue] = []
    names = [h or "" for h in header]
    used: set[int] = set()
    found: dict[str, int] = {}
    # 1. user overrides win
    for canon, src_name in (overrides or {}).items():
        if not src_name or canon not in {c[0] for c in columns}:
            continue
        idx = next((i for i, n in enumerate(names) if n == src_name), None)
        if idx is None:
            idx = next((i for i, n in enumerate(names) if n and _key(n) == _key(src_name)), None)
        if idx is None:
            issues.append(_issue("WARNING", kind, f"The column '{src_name}' you picked for {FRIENDLY.get(canon, canon)} "
                                 "is not in this file, so we tried to find it automatically."))
            continue
        found[canon] = idx
        used.add(idx)
    # 2. exact normalised alias match
    all_alias_keys = {_key(a) for _, _, _, al in columns for a in al}
    for canon, _req, _t, aliases in columns:
        if canon in found:
            continue
        for a in aliases:
            ak = _key(a)
            idx = next((i for i, n in enumerate(names) if i not in used and n and _key(n) == ak), None)
            if idx is not None:
                found[canon] = idx
                used.add(idx)
                break
    # 3. careful fallback (word-boundary startswith / contained multi-word alias), never on bank/account columns
    for canon, req, _t, aliases in columns:
        if canon in found:
            continue
        for a in aliases:
            sa = _spaced(a)
            multi = " " in sa
            if len(sa) < 5 or (not req and not multi):
                continue
            for i, n in enumerate(names):
                if i in used or not n:
                    continue
                sn = _spaced(n)
                if _key(n) in all_alias_keys:      # that column is some other field's exact alias
                    continue
                if set(sn.split()) & _BLOCK_WORDS:
                    continue
                hit = sn.startswith(sa + " ") or (multi and (" " + sa + " ") in (" " + sn + " "))
                if hit:
                    found[canon] = i
                    used.add(i)
                    break
            if canon in found:
                break
    return found, issues


def _missing_required_issues(found, columns, header, kind) -> list[Issue]:
    cols = ", ".join(h for h in header if h)
    out = []
    for canon, req, _t, _a in columns:
        if req and canon not in found:
            out.append(_issue("ERROR", kind, f"Column for {FRIENDLY.get(canon, canon)} not found. "
                              f"Columns in this file: {cols}"))
    return out


# ------------------------------------------------------------------ converters
_EXCEL_EPOCH = date(1899, 12, 30)


def _mk(y, m, d) -> date | None:
    try:
        r = date(int(y), int(m), int(d))
    except (ValueError, TypeError):
        return None
    return r if 1900 <= r.year <= 2100 else None


_MONTHS = ("%d %b %Y", "%d-%b-%Y", "%d %B %Y", "%d-%b-%y", "%d/%m/%y", "%d-%m-%y", "%b %d, %Y")


def _parse_date(s: str | None) -> tuple[date | None, bool]:
    """-> (date or None, was_unreadable). Blank / zero dates are not 'unreadable'."""
    if _blank(s):
        return None, False
    s = str(s).strip()
    if re.fullmatch(r"0{1,4}[-/.]?0{1,2}[-/.]?0{1,4}([ T].*)?", s) or s in ("0", "00000000"):
        return None, False
    m = re.match(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?:[ T].*)?$", s)
    if m:
        r = _mk(*m.groups())
        return r, r is None
    m = re.match(r"^(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})(?:[ T].*)?$", s)
    if m:
        r = _mk(m.group(3), m.group(2), m.group(1))
        return r, r is None
    sd = re.sub(r"\.0+$", "", s)
    if re.fullmatch(r"\d{7,8}", sd):
        sd = sd.zfill(8)
        r = _mk(sd[4:], sd[2:4], sd[:2]) or _mk(sd[:4], sd[4:6], sd[6:])
        return r, r is None
    if re.fullmatch(r"\d+(\.\d+)?", s):
        v = float(s)
        if 20000 <= v <= 80000:
            return _EXCEL_EPOCH + timedelta(days=int(v)), False
        return None, True
    for f in _MONTHS:
        try:
            return datetime.strptime(s, f).date(), False
        except ValueError:
            pass
    return None, True


def _parse_dec(s: str | None) -> tuple[Decimal | None, bool]:
    if _blank(s):
        return None, False
    t = re.sub(r"(?i)(₹|rs\.?|inr)", "", str(s))
    t = re.sub(r"[,\s ]", "", t)
    if t in ("", "-", "--"):
        return None, False
    try:
        d = Decimal(t)
    except InvalidOperation:
        return None, True
    if not d.is_finite():
        return None, True
    if d.as_tuple().exponent < -6:
        d = d.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    if d == d.to_integral_value():
        d = Decimal(int(d))
    else:
        d = d.normalize()
    return d, False


def _parse_int(s: str | None) -> tuple[int | None, bool]:
    d, bad = _parse_dec(s)
    if d is None:
        return None, bad
    return int(d.quantize(Decimal(1), rounding=ROUND_HALF_UP)), False


def _conv_str(canon: str, v: str | None) -> str | None:
    if _blank(v):
        return None
    s = str(v).strip()
    if canon in ("mobile", "pincode", "aadhaar", "ckyc"):
        s = re.sub(r"\.0+$", "", s)
    if canon == "mobile":
        digits = re.sub(r"\D", "", s)
        return digits[-10:] if digits else None
    if canon == "pincode":
        digits = re.sub(r"\D", "", s)
        return digits or None
    if canon == "pan":
        return s.upper()
    return s


def _convert_columns(df_raw: pd.DataFrame, columns: list[tuple], found: dict[str, int], header: list,
                     kind: str, issues: list[Issue], loan_ids: list[str],
                     quiet_blank: tuple = ()) -> pd.DataFrame:
    out: dict[str, list] = {}
    n = len(df_raw)
    roi_decimals: list[Decimal | None] | None = None
    for canon, req, typ, _aliases in columns:
        if canon not in found:
            out[canon] = [None] * n
            continue
        raw = df_raw.iloc[:, found[canon]].tolist()
        cache: dict[Any, Any] = {}
        vals, bad_loans, blank_loans = [], [], []
        for v, lid in zip(raw, loan_ids):
            if v in cache:
                val, bad = cache[v]
            else:
                if typ == "date":
                    val, bad = _parse_date(v)
                elif typ == "int":
                    val, bad = _parse_int(v)
                elif typ in ("decimal", "roi"):
                    val, bad = _parse_dec(v)
                else:
                    val, bad = _conv_str(canon, v), False
                cache[v] = (val, bad)
            vals.append(val)
            if bad:
                bad_loans.append(lid)
            elif val is None and req:
                blank_loans.append(lid)
        if canon == "status" and kind == "collections":
            vals = [None if x is None else x.lower() for x in vals]
        if typ == "roi":
            roi_decimals = vals
            vals = _roi_to_percent(vals, kind, issues)
        label = FRIENDLY.get(canon, canon)
        if bad_loans:
            issues.append(_issue("WARNING", kind, f"{len(bad_loans)} value(s) in '{label}' could not be read and were left "
                                 f"empty (affected loans are listed).", bad_loans))
        if blank_loans and canon != "loan_no" and canon not in quiet_blank:
            issues.append(_issue("WARNING", kind, f"{len(blank_loans)} row(s) have no {label}.", blank_loans))
        out[canon] = vals
    df = pd.DataFrame(out, columns=[c[0] for c in columns], dtype=object)
    return df


def _roi_to_percent(vals: list, kind: str, issues: list[Issue]) -> list:
    nums = sorted(float(v) for v in vals if v is not None and v > 0)
    if not nums:
        return vals
    p95 = nums[min(len(nums) - 1, int(round(0.95 * (len(nums) - 1))))]
    if p95 <= 0.05:
        issues.append(_issue("INFO", kind, "Interest rate (ROI) in this file looks like a fraction (e.g. 0.01), so it was "
                             "read as percent per day (0.01 = 1.00% per day)."))
        return [None if v is None else (v * 100).normalize() if v != 0 else Decimal(0) for v in vals]
    issues.append(_issue("INFO", kind, "Interest rate (ROI) in this file looks like percent per day (e.g. 1.00 = 1% per day), "
                         "so it was used as it is."))
    return vals


# ------------------------------------------------------------------ streaming conversion (big files, RunStore)
class _Samp:
    """_sample() fed one loan at a time: the first 10 different non-empty loan numbers."""
    __slots__ = ("out", "_seen")

    def __init__(self):
        self.out: list = []
        self._seen: set = set()

    def add(self, x) -> None:
        if x and len(self.out) < _MAX_LOANS_SHOWN and x not in self._seen:
            self._seen.add(x)
            self.out.append(x)


_NOHIT = object()
_CONV_CACHE_MAX = 4_096          # per column: dates/statuses/amounts repeat, names/mobiles do not


class _ConvStream:
    """_convert_columns one row at a time: same values, and the same findings (counts + first loans) at the end.
    Per-column parse caches are bounded, so memory does not grow with the file."""

    def __init__(self, columns: list[tuple], found: dict[str, int], kind: str, quiet_blank: tuple = ()):
        self.kind, self.quiet = kind, quiet_blank
        self.cols = [(canon, req, typ, found.get(canon)) for canon, req, typ, _a in columns]
        n = len(self.cols)
        self.cache = [{} for _ in range(n)]
        self.bad_n, self.blank_n = [0] * n, [0] * n
        self.bad_s, self.blank_s = [_Samp() for _ in range(n)], [_Samp() for _ in range(n)]
        self.roi = [j for j, c in enumerate(self.cols) if c[2] == "roi" and c[3] is not None]
        self.roi_pos = {j: array("d") for j in self.roi}
        st = [j for j, c in enumerate(self.cols) if c[0] == "status" and c[3] is not None]
        self.lower = st[0] if (kind == "collections" and st) else None

    def row(self, r: list, lid: str) -> list:
        out = [None] * len(self.cols)
        for j, (canon, req, typ, p) in enumerate(self.cols):
            if p is None:
                continue
            v = r[p]
            c = self.cache[j]
            hit = c.get(v, _NOHIT)
            if hit is _NOHIT:
                if typ == "date":
                    hit = _parse_date(v)
                elif typ == "int":
                    hit = _parse_int(v)
                elif typ in ("decimal", "roi"):
                    hit = _parse_dec(v)
                else:
                    hit = (_conv_str(canon, v), False)
                if len(c) >= _CONV_CACHE_MAX:
                    c.clear()
                c[v] = hit
            val, bad = hit
            if bad:
                self.bad_n[j] += 1
                self.bad_s[j].add(lid)
            elif val is None and req:
                self.blank_n[j] += 1
                self.blank_s[j].add(lid)
            out[j] = val
        if self.lower is not None and out[self.lower] is not None:
            out[self.lower] = out[self.lower].lower()
        for j in self.roi:
            v = out[j]
            if v is not None and v > 0:
                self.roi_pos[j].append(float(v))
        return out

    def roi_fraction(self) -> dict[int, bool]:
        """_roi_to_percent's decision per ROI column with any value > 0: True = fraction (x 100)."""
        out = {}
        for j, a in self.roi_pos.items():
            if len(a):
                nums = np.sort(np.frombuffer(a, dtype=np.float64))
                p95 = nums[min(len(nums) - 1, int(round(0.95 * (len(nums) - 1))))]
                out[j] = bool(p95 <= 0.05)
        return out

    def issues(self, roi_dec: dict[int, bool]) -> list[Issue]:
        kind, out = self.kind, []
        for j, (canon, req, typ, p) in enumerate(self.cols):
            if p is None:
                continue
            if j in roi_dec:
                out.append(Issue("INFO", kind, "Interest rate (ROI) in this file looks like a fraction (e.g. 0.01), so it "
                                 "was read as percent per day (0.01 = 1.00% per day)." if roi_dec[j] else
                                 "Interest rate (ROI) in this file looks like percent per day (e.g. 1.00 = 1% per day), "
                                 "so it was used as it is.", []))
            label = FRIENDLY.get(canon, canon)
            if self.bad_n[j]:
                out.append(Issue("WARNING", kind, f"{self.bad_n[j]} value(s) in '{label}' could not be read and were "
                                 f"left empty (affected loans are listed).", self.bad_s[j].out))
            if self.blank_n[j] and canon != "loan_no" and canon not in self.quiet:
                out.append(Issue("WARNING", kind, f"{self.blank_n[j]} row(s) have no {label}.", self.blank_s[j].out))
        return out


def _roi_fix(v):
    return None if v is None else (v * 100).normalize() if v != 0 else Decimal(0)


# ------------------------------------------------------------------ common pipeline
class _Skipped:
    """Rows of another product, dropped while reading (keep_prefixes). Keeps only what compile_inputs needs to report
    them exactly as before: how many rows the loader would have kept (disbursal: first row per loan; collections: rows
    with a date and an amount; addresses: rows with an address), per-prefix counts in first-seen order, the 200
    smallest loan numbers, and the date range of the kind's date column."""

    _DATE = {"disbursal": "disbursal_date", "collections": "collected_date"}

    def __init__(self, kind: str, prefixes: tuple[str, ...], pos: dict[str, int], seen=None):
        from .compile import _prefix_of
        self._prefix_of = _prefix_of
        self.kind, self.prefixes = kind, prefixes
        self.read = 0                  # all rows of other products
        self.rows = 0                  # ... that the loader would have kept
        self.by_prefix: dict[str, int] = {}
        self.smallest: list[str] = []
        self._small: set[str] = set()
        self._seen: set[str] | None = set() if kind == "disbursal" else None
        self._seen_db = seen if kind == "disbursal" else None      # big runs: the set is on disk (store.SeenSet)
        self.date_min = self.date_max = None
        self._d = pos.get(self._DATE.get(kind, ""))
        self._amt = pos.get("amount") if kind == "collections" else None
        self._addr = pos.get("address") if kind == "addresses" else None
        self._dcache: dict = {}

    def _date(self, v):
        c = self._dcache
        if v not in c:
            if len(c) > 50_000:
                c.clear()
            c[v] = _parse_date(v)[0]
        return c[v]

    def add(self, ln: str, row: list) -> None:
        self.read += 1
        if self._seen_db is not None:  # disbursal keeps the first row of a loan number
            if not self._seen_db.add(ln):
                return
        elif self._seen is not None:
            if ln in self._seen:
                return
            self._seen.add(ln)
        d = self._date(row[self._d]) if self._d is not None else None
        if self.kind == "collections":
            if (self._d is not None and d is None) or (self._amt is not None and _parse_dec(row[self._amt])[0] is None):
                return
        elif self.kind == "addresses" and self._addr is not None and _conv_str("address", row[self._addr]) is None:
            return
        self.rows += 1
        p = self._prefix_of(ln)
        self.by_prefix[p] = self.by_prefix.get(p, 0) + 1
        if d is not None and hasattr(d, "year"):
            if self.date_min is None or d < self.date_min:
                self.date_min = d
            if self.date_max is None or d > self.date_max:
                self.date_max = d
        sm = self.smallest
        if ln not in self._small and (len(sm) < 200 or ln < sm[-1]):
            bisect.insort(sm, ln)
            self._small.add(ln)
            if len(sm) > 200:
                self._small.discard(sm.pop())

    def export(self) -> dict:
        return {"prefixes": self.prefixes, "read": self.read, "rows": self.rows, "by_prefix": dict(self.by_prefix),
                "smallest": list(self.smallest), "date_min": self.date_min, "date_max": self.date_max}


def _common(file, kind: str, columns: list[tuple], overrides, keep_prefixes=None, make_sink=None,
            seen=None) -> tuple[LoadResult, pd.DataFrame | None, list, dict, int | None]:
    """-> (result, raw table of ONLY the matched columns, header, {canonical: position in raw}, rows).
    rows = None when the file could not be read (result has the ERROR), 0 when there are no data rows.
    keep_prefixes: only rows whose loan number starts with one of these are stored (blank loan numbers are kept, so
    the loader still reports them); other products are summarised in result.prefix_skip for compile_inputs.
    make_sink(found) -> sink(row): rows go to the sink one at a time (found = {canonical: position in the row})
    and no raw table is built (raw is None); seen: store.SeenSet for the other-product summary (disbursal)."""
    src = _Src(file)
    try:
        res = LoadResult(kind=kind, source_name=src.name, df=None)
        if src.error:
            res.issues.append(Issue("ERROR", kind, src.error))
            return res, None, [], {}, None

        def select(header):
            found, iss = _match_columns(header, columns, overrides, kind)
            return sorted(set(found.values())), (found, iss)

        skip: _Skipped | None = None
        pfx = tuple(str(x).strip().upper() for x in keep_prefixes if str(x).strip()) if keep_prefixes else ()

        def make_filter(keep, extra):
            nonlocal skip
            found = extra[0]
            if not pfx or "loan_no" not in found:
                return None
            at = {i: k for k, i in enumerate(keep)}
            li = at[found["loan_no"]]
            skip = _Skipped(kind, pfx, {c: at[i] for c, i in found.items()}, seen=seen)

            def flt(row):            # same loan-number text as the loader (_conv_str) and compile_inputs (.strip())
                ln = _conv_str("loan_no", row[li])
                if ln is None:
                    return True
                ln = str(ln).strip()
                if not ln or ln.upper().startswith(pfx):
                    return True
                skip.add(ln, row)
                return False
            return flt

        def sink_of(keep, extra):
            at = {i: k for k, i in enumerate(keep)}
            return make_sink({c: at[i] for c, i in extra[0].items()})
        err, header, hdr, cols, n, extra = _read_table(src, _alias_keys(columns), select,
                                                       make_filter=make_filter if pfx else None,
                                                       make_sink=sink_of if make_sink is not None else None)
        if err:
            err.file = kind
            res.issues.append(err)
            return res, None, [], {}, None
        found, iss = extra
        res.header_row = hdr
        res.issues.extend(iss)
        res.mapping = {c: header[i] for c, i in found.items()}
        res.issues.extend(_missing_required_issues(found, columns, header, kind))
        keep = sorted(set(found.values())) or ([0] if header else [])
        pos = {i: k for k, i in enumerate(keep)}
        found = {c: pos[i] for c, i in found.items()}
        if make_sink is None:
            raw = pd.DataFrame(cols, dtype=object) if n else pd.DataFrame(columns=range(len(keep)), dtype=object)
            empty = raw.empty
        else:
            raw, empty = None, not (n and keep)        # = the raw table's .empty
        del cols
        if skip is not None:
            res.prefix_skip = skip.export()
        if empty and not (skip is not None and skip.read):    # only other products: compile_inputs says so
            res.issues.append(Issue("ERROR", kind, f"No data rows found in '{src.name}' below the column headings."))
        return res, raw, header, found, 0 if empty else n
    finally:
        src.close()


def _loan_ids(raw: pd.DataFrame, found: dict) -> list[str]:
    if "loan_no" in found:
        return [("" if _blank(v) else str(v).strip()) for v in raw.iloc[:, found["loan_no"]].tolist()]
    return [""] * len(raw)


def _finish_empty(res: LoadResult, columns: list[tuple]) -> LoadResult:
    res.df = pd.DataFrame(columns=[c[0] for c in columns], dtype=object)
    return res


def _safe(kind: str, name: str, fn):
    try:
        return fn()
    except Exception as e:  # never crash the web app
        return LoadResult(kind=kind, source_name=name, df=None, issues=[Issue(
            "ERROR", kind, f"Something unexpected went wrong while reading this file ({type(e).__name__}). "
            "Please check it is the right report and try again.")])


def _name_of(file) -> str:
    if isinstance(file, (str, Path)):
        return Path(file).name
    nm = getattr(file, "name", None)
    return Path(str(nm)).name if nm else "uploaded file"


# ------------------------------------------------------------------ public API
def source_columns(file) -> list[str]:
    src = None
    try:
        src = _Src(file)
        if src.error:
            return []
        err, header, *_ = _read_table(src, _ALL_ALIAS_KEYS, header_only=True)
        if err:
            return []
        seen, out = set(), []
        for h in header:
            if h and h not in seen:
                seen.add(h)
                out.append(h)
        return out
    except Exception:
        return []
    finally:
        if src is not None:
            src.close()


def load_disbursal(file, overrides: dict[str, str] | None = None, keep_prefixes=None,
              store: RunStore | None = None) -> LoadResult:
    """keep_prefixes: brand loan-number prefixes - rows of other products are dropped while reading (see _common).
    store: keep the rows on disk in this run's RunStore (result.stored, df None) - same rows and findings."""
    if store is not None:
        return _safe("disbursal", _name_of(file), lambda: _load_disbursal_store(file, overrides, keep_prefixes, store))
    return _safe("disbursal", _name_of(file), lambda: _load_disbursal(file, overrides, keep_prefixes))


def _load_disbursal(file, overrides, keep_prefixes=None) -> LoadResult:
    kind = "disbursal"
    res, raw, header, found, _body = _common(file, kind, DISBURSAL_COLUMNS, overrides, keep_prefixes)
    if raw is None:
        return res
    if raw.empty:
        return _finish_empty(res, DISBURSAL_COLUMNS)
    ids = _loan_ids(raw, found)
    # drop rows without a loan number
    keep = [bool(x) for x in ids]
    if "loan_no" in found and not all(keep):
        res.issues.append(_issue("WARNING", kind, f"{keep.count(False)} row(s) have no loan number and were ignored."))
        raw = raw[keep].reset_index(drop=True)
        ids = [x for x in ids if x]
    df = _convert_columns(raw, DISBURSAL_COLUMNS, found, header, kind, res.issues, ids)
    # duplicates
    if "loan_no" in found:
        dup = df["loan_no"].duplicated(keep="first")
        if dup.any():
            res.issues.append(_issue("WARNING", kind, f"{int(dup.sum())} loan number(s) appear more than once; only the first "
                                     "row of each was kept.", df.loc[dup, "loan_no"].tolist()))
            df = df[~dup].reset_index(drop=True)
    # status labels
    if "status" in found:
        known = CLOSING_STATUSES | OPEN_STATUSES | WRITE_OFF_STATUSES
        unk = df["status"].map(lambda s: s is not None and s.strip().lower() not in known)
        if unk.any():
            labels = sorted({s for s in df.loc[unk, "status"]})
            res.issues.append(_issue("WARNING", kind, "Some loan status labels are not recognised: "
                                     + ", ".join(f"'{x}'" for x in labels[:10])
                                     + ". Please check these are spelled as expected.",
                                     df.loc[unk, "loan_no"].tolist()))
    # repayment amount
    can_calc = all(c in found for c in ("loan_amount", "roi_pct_day", "tenure_days"))
    have_col = "repayment_amount" in found
    calc_loans = []
    new_rep = []
    for _, r in df.iterrows():
        cur = r["repayment_amount"]
        if cur is None and can_calc and r["loan_amount"] is not None and r["roi_pct_day"] is not None \
                and r["tenure_days"] is not None:
            cur = Decimal(r["loan_amount"]) * (1 + r["roi_pct_day"] / 100 * Decimal(r["tenure_days"]))
            cur = Decimal(int(cur)) if cur == cur.to_integral_value() else cur.normalize()
            calc_loans.append(r["loan_no"])
        new_rep.append(cur)
    df["repayment_amount"] = pd.Series(new_rep, dtype=object)
    if calc_loans:
        res.issues.append(_issue("INFO", kind, ("Repayment Amount was not filled for " if have_col else
                                 "There is no Repayment Amount column, so it was calculated (loan amount + interest) for ")
                                 + f"{len(calc_loans)} loan(s).", calc_loans))
    elif not have_col and not can_calc:
        res.issues.append(_issue("WARNING", kind, "No Repayment Amount column and not enough information (amount, ROI, tenure) "
                                 "to calculate it."))
    res.df = df
    return res


def load_collections(file, overrides: dict[str, str] | None = None, keep_prefixes=None,
              store: RunStore | None = None) -> LoadResult:
    """keep_prefixes: brand loan-number prefixes - rows of other products are dropped while reading (see _common).
    store: keep the rows on disk in this run's RunStore (result.stored, df None) - same rows and findings."""
    if store is not None:
        return _safe("collections", _name_of(file), lambda: _load_collections_store(file, overrides, keep_prefixes, store))
    return _safe("collections", _name_of(file), lambda: _load_collections(file, overrides, keep_prefixes))


def _load_collections(file, overrides, keep_prefixes=None) -> LoadResult:
    kind = "collections"
    res, raw, header, found, _body = _common(file, kind, COLLECTION_COLUMNS, overrides, keep_prefixes)
    if raw is None:
        return res
    if raw.empty:
        return _finish_empty(res, COLLECTION_COLUMNS)
    ids = _loan_ids(raw, found)
    df = _convert_columns(raw, COLLECTION_COLUMNS, found, header, kind, res.issues, ids,
                          quiet_blank=("collected_date", "amount"))
    # defaults for optional money columns
    for c in ("wave_off", "penalty"):
        df[c] = df[c].map(lambda v: Decimal(0) if v is None else v)
    # drop incomplete rows
    no_loan = df["loan_no"].isna() if "loan_no" in found else pd.Series(False, index=df.index)
    no_date = df["collected_date"].isna() if "collected_date" in found else pd.Series(False, index=df.index)
    no_amt = df["amount"].isna() if "amount" in found else pd.Series(False, index=df.index)
    if "loan_no" in found and no_loan.any():
        res.issues.append(_issue("WARNING", kind, f"{int(no_loan.sum())} row(s) have no loan number and were dropped."))
    if "collected_date" in found and no_date.any():
        res.issues.append(_issue("WARNING", kind, f"{int((no_date & ~no_loan).sum())} row(s) have no collection date and were "
                                 "dropped.", df.loc[no_date, "loan_no"].dropna().tolist()))
    if "amount" in found and no_amt.any():
        res.issues.append(_issue("WARNING", kind, f"{int((no_amt & ~no_date & ~no_loan).sum())} row(s) have no collected amount "
                                 "and were dropped.", df.loc[no_amt, "loan_no"].dropna().tolist()))
    df = df[~(no_loan | no_date | no_amt)].reset_index(drop=True)
    res.df = df
    return res


def load_addresses(file, overrides: dict[str, str] | None = None, keep_prefixes=None,
              store: RunStore | None = None) -> LoadResult:
    """keep_prefixes: brand loan-number prefixes - rows of other products are dropped while reading (see _common).
    store: keep the rows on disk in this run's RunStore (result.stored, df None) - same rows and findings."""
    if store is not None:
        return _safe("addresses", _name_of(file), lambda: _load_addresses_store(file, overrides, keep_prefixes, store))
    return _safe("addresses", _name_of(file), lambda: _load_addresses(file, overrides, keep_prefixes))


def _load_addresses(file, overrides, keep_prefixes=None) -> LoadResult:
    kind = "addresses"
    res, raw, header, found, _body = _common(file, kind, ADDRESS_COLUMNS, overrides, keep_prefixes)
    if raw is None:
        return res
    if raw.empty:
        return _finish_empty(res, ADDRESS_COLUMNS)
    ids = _loan_ids(raw, found)
    df = _convert_columns(raw, ADDRESS_COLUMNS, found, header, kind, res.issues, ids, quiet_blank=("address",))
    n0 = len(df)
    if "loan_no" in found:
        nl = df["loan_no"].isna()
        if nl.any():
            res.issues.append(_issue("INFO", kind, f"{int(nl.sum())} row(s) with no loan number were ignored."))
            df = df[~nl]
    if "address" in found:
        na = df["address"].isna()
        if na.any():
            res.issues.append(_issue("INFO", kind, f"{int(na.sum())} row(s) with a blank address were ignored.",
                                     df.loc[na, "loan_no"].dropna().tolist()))
            df = df[~na]
    df = df.reset_index(drop=True)
    if "pincode" in found:
        bad = df["pincode"].map(lambda p: p is not None and len(p) != 6)
        if bad.any():
            res.issues.append(_issue("WARNING", kind, f"{int(bad.sum())} address(es) have a pincode that is not 6 digits.",
                                     df.loc[bad, "loan_no"].tolist()))
    res.df = df
    return res


# ------------------------------------------------------------------ store mode (big files)
# Same steps as the loaders above, a row at a time: rows are converted as they are read and written to the run's
# temp SQLite store; the findings are counted on the way (same texts, counts and listed loans).
_KNOWN_STATUS = CLOSING_STATUSES | OPEN_STATUSES | WRITE_OFF_STATUSES


def _lid(r: list, li: int | None) -> str:
    if li is None:
        return ""
    v = r[li]
    return "" if _blank(v) else str(v).strip()


def _stored(res: LoadResult, store: RunStore, table: str, columns: list[tuple], n: int, date_col: str | None):
    res.stored = StoredRows(store, table, [c[0] for c in columns], n, date_col)
    res.stored.loan_exact = True       # the loan column = the rows' loan_no text (compile_inputs can reuse the table)
    return res


def _load_disbursal_store(file, overrides, keep_prefixes, store: RunStore) -> LoadResult:
    kind, columns = "disbursal", DISBURSAL_COLUMNS
    names = [c[0] for c in columns]
    t_raw = store.new_table("disb_raw")
    w = Writer(store, t_raw)
    S: dict[str, Any] = {"no_loan": 0}

    def make_sink(found):
        conv = S["conv"] = _ConvStream(columns, found, kind)
        li = found.get("loan_no")

        def sink(r):
            lid = _lid(r, li)
            if li is not None and not lid:
                S["no_loan"] += 1          # rows without a loan number are dropped before converting
                return
            vals = conv.row(r, lid)
            w.add(skey(vals[0]), None, tuple(vals))
        return sink

    with store.tx():
        res, _raw, header, found, n = _common(file, kind, columns, overrides, keep_prefixes, make_sink,
                                              seen=SeenSet(store) if keep_prefixes else None)
        w.flush()
    if not n:
        store.drop(t_raw)
        return res if n is None else _finish_empty(res, columns)
    conv: _ConvStream = S["conv"]
    if "loan_no" in found and S["no_loan"]:
        res.issues.append(_issue("WARNING", kind, f"{S['no_loan']} row(s) have no loan number and were ignored."))
    roi_dec = conv.roi_fraction()
    res.issues.extend(conv.issues(roi_dec))
    fix = [j for j, frac in roi_dec.items() if frac]
    # duplicates: first row of each loan number is kept
    store._seq += 1
    dup = f"dup_{store._seq}"
    store.con.execute(f"CREATE TABLE {dup} (ord INTEGER PRIMARY KEY, loan TEXT)")
    if "loan_no" in found:
        store.index_loan(t_raw)
        with store.tx():
            store.con.execute(f"INSERT INTO {dup} SELECT ord, loan FROM (SELECT ord, loan, ROW_NUMBER() OVER "
                              f"(PARTITION BY loan ORDER BY ord) AS rn FROM {t_raw}) WHERE rn > 1")
        nd = store.x(f"SELECT COUNT(*) FROM {dup}")[0][0]
        if nd:
            sm = _Samp()
            for _o, ln in store.pages(dup, "ord, loan"):
                sm.add(ln)
                if len(sm.out) >= _MAX_LOANS_SHOWN:
                    break
            res.issues.append(Issue("WARNING", kind, f"{nd} loan number(s) appear more than once; only the first "
                                    "row of each was kept.", sm.out))
    # second pass: ROI as percent, status labels, repayment amount -> final table
    ix = {c: i for i, c in enumerate(names)}
    i_ln, i_st, i_rep, i_amt, i_roi, i_ten, i_dd = (ix[c] for c in ("loan_no", "status", "repayment_amount",
                                                                     "loan_amount", "roi_pct_day", "tenure_days",
                                                                     "disbursal_date"))
    check_status = "status" in found
    can_calc = all(c in found for c in ("loan_amount", "roi_pct_day", "tenure_days"))
    have_col = "repayment_amount" in found
    labels: set = set()
    unk_n, unk_s, calc_n, calc_s = 0, _Samp(), 0, _Samp()
    t_fin = store.new_table("disb")
    wf = Writer(store, t_fin)
    with store.tx():
        for _o, b in store.pages(t_raw, "ord, data", f"ord NOT IN (SELECT ord FROM {dup})"):
            v = list(_unpickle(b))
            for j in fix:
                v[j] = _roi_fix(v[j])
            if check_status:
                st = v[i_st]
                if st is not None and st.strip().lower() not in _KNOWN_STATUS:
                    labels.add(st)
                    unk_n += 1
                    unk_s.add(v[i_ln])
            cur = v[i_rep]
            if cur is None and can_calc and v[i_amt] is not None and v[i_roi] is not None and v[i_ten] is not None:
                cur = Decimal(v[i_amt]) * (1 + v[i_roi] / 100 * Decimal(v[i_ten]))
                cur = Decimal(int(cur)) if cur == cur.to_integral_value() else cur.normalize()
                calc_n += 1
                calc_s.add(v[i_ln])
            v[i_rep] = cur
            wf.add(skey(v[i_ln]), dord(v[i_dd]), tuple(v))
        wf.flush()
    store.drop(t_raw)
    store.drop(dup)
    if unk_n:
        lab = sorted(labels)
        res.issues.append(Issue("WARNING", kind, "Some loan status labels are not recognised: "
                                + ", ".join(f"'{x}'" for x in lab[:10])
                                + ". Please check these are spelled as expected.", unk_s.out))
    if calc_n:
        res.issues.append(Issue("INFO", kind, ("Repayment Amount was not filled for " if have_col else
                                "There is no Repayment Amount column, so it was calculated (loan amount + interest) for ")
                                + f"{calc_n} loan(s).", calc_s.out))
    elif not have_col and not can_calc:
        res.issues.append(_issue("WARNING", kind, "No Repayment Amount column and not enough information (amount, ROI, "
                                 "tenure) to calculate it."))
    return _stored(res, store, t_fin, columns, wf.n, "disbursal_date")


def _load_collections_store(file, overrides, keep_prefixes, store: RunStore) -> LoadResult:
    kind, columns = "collections", COLLECTION_COLUMNS
    names = [c[0] for c in columns]
    ix = {c: i for i, c in enumerate(names)}
    t = store.new_table("coll")
    w = Writer(store, t)
    S: dict[str, Any] = {"nl": 0, "nd": 0, "na": 0, "any_nd": False, "any_na": False,
                         "nd_s": _Samp(), "na_s": _Samp()}

    def make_sink(found):
        conv = S["conv"] = _ConvStream(columns, found, kind, quiet_blank=("collected_date", "amount"))
        li = found.get("loan_no")
        f_ln, f_d, f_a = "loan_no" in found, "collected_date" in found, "amount" in found
        i_wo, i_pen, i_d, i_a = ix["wave_off"], ix["penalty"], ix["collected_date"], ix["amount"]
        nd_s, na_s = S["nd_s"], S["na_s"]

        def sink(r):
            v = conv.row(r, _lid(r, li))
            if v[i_wo] is None:
                v[i_wo] = Decimal(0)
            if v[i_pen] is None:
                v[i_pen] = Decimal(0)
            ln = v[0]
            no_loan = f_ln and ln is None
            no_date = f_d and v[i_d] is None
            no_amt = f_a and v[i_a] is None
            if no_loan:
                S["nl"] += 1
            if no_date:
                S["any_nd"] = True
                if not no_loan:
                    S["nd"] += 1
                if ln is not None:
                    nd_s.add(ln)
            if no_amt:
                S["any_na"] = True
                if not (no_date or no_loan):
                    S["na"] += 1
                if ln is not None:
                    na_s.add(ln)
            if not (no_loan or no_date or no_amt):
                w.add(skey(ln), dord(v[i_d]), tuple(v))
        return sink

    with store.tx():
        res, _raw, header, found, n = _common(file, kind, columns, overrides, keep_prefixes, make_sink)
        w.flush()
    if not n:
        store.drop(t)
        return res if n is None else _finish_empty(res, columns)
    res.issues.extend(S["conv"].issues({}))
    if "loan_no" in found and S["nl"]:
        res.issues.append(_issue("WARNING", kind, f"{S['nl']} row(s) have no loan number and were dropped."))
    if "collected_date" in found and S["any_nd"]:
        res.issues.append(Issue("WARNING", kind, f"{S['nd']} row(s) have no collection date and were "
                                "dropped.", S["nd_s"].out))
    if "amount" in found and S["any_na"]:
        res.issues.append(Issue("WARNING", kind, f"{S['na']} row(s) have no collected amount "
                                "and were dropped.", S["na_s"].out))
    return _stored(res, store, t, columns, w.n, "collected_date")


def _load_addresses_store(file, overrides, keep_prefixes, store: RunStore) -> LoadResult:
    kind, columns = "addresses", ADDRESS_COLUMNS
    names = [c[0] for c in columns]
    ix = {c: i for i, c in enumerate(names)}
    t = store.new_table("addr")
    w = Writer(store, t)
    S: dict[str, Any] = {"nl": 0, "na": 0, "bp": 0, "na_s": _Samp(), "bp_s": _Samp()}

    def make_sink(found):
        conv = S["conv"] = _ConvStream(columns, found, kind, quiet_blank=("address",))
        li = found.get("loan_no")
        f_ln, f_ad, f_pin = "loan_no" in found, "address" in found, "pincode" in found
        i_ad, i_pin = ix["address"], ix["pincode"]
        na_s, bp_s = S["na_s"], S["bp_s"]

        def sink(r):
            v = conv.row(r, _lid(r, li))
            ln = v[0]
            if f_ln and ln is None:
                S["nl"] += 1
                return
            if f_ad and v[i_ad] is None:
                S["na"] += 1
                if ln is not None:
                    na_s.add(ln)
                return
            if f_pin:
                pin = v[i_pin]
                if pin is not None and len(pin) != 6:
                    S["bp"] += 1
                    bp_s.add(ln)
            w.add(skey(ln), None, tuple(v))
        return sink

    with store.tx():
        res, _raw, header, found, n = _common(file, kind, columns, overrides, keep_prefixes, make_sink)
        w.flush()
    if not n:
        store.drop(t)
        return res if n is None else _finish_empty(res, columns)
    res.issues.extend(S["conv"].issues({}))
    if "loan_no" in found and S["nl"]:
        res.issues.append(_issue("INFO", kind, f"{S['nl']} row(s) with no loan number were ignored."))
    if "address" in found and S["na"]:
        res.issues.append(Issue("INFO", kind, f"{S['na']} row(s) with a blank address were ignored.", S["na_s"].out))
    if "pincode" in found and S["bp"]:
        res.issues.append(Issue("WARNING", kind, f"{S['bp']} address(es) have a pincode that is not 6 digits.",
                                S["bp_s"].out))
    return _stored(res, store, t, columns, w.n, None)


def _unpickle(b):
    import pickle
    return pickle.loads(b)


# ------------------------------------------------------------------ previous upload (official template)
def _cell_text(v: Any, date_col: bool) -> Any:
    if v is None:
        return np.nan
    if isinstance(v, bool):
        return str(v)
    if isinstance(v, (datetime, date)):
        d = v.date() if isinstance(v, datetime) else v
        return d.strftime("%d%m%Y") if date_col else str(v)
    if isinstance(v, (int, np.integer)):
        s = str(int(v))
    elif isinstance(v, (float, np.floating)):
        s = str(int(v)) if float(v).is_integer() else repr(float(v))
    else:
        s = str(v)
        if s.strip() == "":
            return np.nan
        return s
    if date_col and s.isdigit() and len(s) < 8:
        s = s.zfill(8)
    return s


def _ddmmyyyy(v: Any) -> date | None:
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = re.sub(r"\.0+$", "", str(v).strip())
    if not s.isdigit():
        return None
    s = s.zfill(8)
    return _mk(s[4:], s[2:4], s[:2])


def load_previous(file, store: RunStore | None = None) -> LoadResult:
    """store: rows kept on disk (result.stored); result.df then holds only the account number and account type
    columns (brand detection / checks), and meta["template_path"] replaces meta["template_bytes"]."""
    return _safe("previous", _name_of(file), lambda: _load_previous(file, store))


# ------------------------------------------------------------------ first upload (no previous CIBIL file)
BLANK_TEMPLATE = Path(__file__).parent / "assets" / "blank_template.xlsx"
MEMBER_ID_RE = re.compile(r"^[A-Z0-9]{10}$")          # UCRF: Member Code A/N fixed 10, e.g. NB37940001
SHORT_NAME_RE = re.compile(r"^[A-Z0-9 &.\-]{1,16}$")   # UCRF: Member Short Name A/N up to 16


def first_upload_base(member_id: str, short_name: str) -> LoadResult:
    """Stand-in for the 'last CIBIL file' when a brand has never been reported: blank official template, no rows.
    The engine then reports every loan in the disbursal export (open AND closed), because none went to CIBIL yet."""
    kind = "previous"
    res = LoadResult(kind=kind, source_name="(first upload - no previous file)", df=None)
    mid = (member_id or "").strip().upper()
    sn = (short_name or "").strip().upper()
    if not MEMBER_ID_RE.match(mid):
        res.issues.append(Issue("ERROR", kind, "Member ID must be exactly 10 letters/digits, as given by CIBIL "
                                               "(for example NB12340001)."))
    if not SHORT_NAME_RE.match(sn):
        res.issues.append(Issue("ERROR", kind, "Member short name must be 1-16 letters/digits, as given by CIBIL."))
    if not BLANK_TEMPLATE.exists():
        res.issues.append(Issue("ERROR", kind, "The blank CIBIL template is missing from the tool (cibil_core/assets)."))
    if res.issues:
        return res
    res.df = pd.DataFrame(columns=STANDARD_TEMPLATE_HEADERS, dtype=object)
    res.header_row = TEMPLATE_HEADER_ROW - 1
    res.meta = {"member_id": mid, "short_name": sn, "cycle": "", "date_reported": None,
                "template_bytes": BLANK_TEMPLATE.read_bytes(), "first_upload": True}
    res.issues.append(Issue("INFO", kind, f"First upload for member {mid} / {sn}: every loan in the disbursal export "
                                          f"up to the reporting date goes in the file, open and closed."))
    return res


def _load_previous(file, store: RunStore | None = None) -> LoadResult:
    kind = "previous"
    src = _Src(file)
    tpl_path = None
    try:
        if store is not None and not src.error:     # copied to the run's temp folder: it is the new file's template
            tpl_path = store.file_path(f"previous_{id(src)}.xlsx")
            with open(tpl_path, "wb") as fo:
                shutil.copyfileobj(src.stream(), fo, 1 << 20)
            file_bytes = None
        else:
            file_bytes = None if src.error else src.read_all()      # kept whole: it is also the new file's template
    finally:
        src.close()
    res = LoadResult(kind=kind, source_name=src.name, df=None)
    if src.error:
        res.issues.append(Issue("ERROR", kind, src.error))
        return res
    not_tpl = Issue("ERROR", kind, "This doesn't look like the CIBIL upload file (sheet 'Data Submission Form' not found).")
    if src.kind != "xlsx":
        if src.kind == "xls":
            res.issues.append(Issue("ERROR", kind, "This is an old-style .xls file. Please upload the .xlsx file that was "
                                    "sent to CIBIL."))
        else:
            res.issues.append(not_tpl)
        return res
    import openpyxl
    try:
        wb = openpyxl.load_workbook(tpl_path if tpl_path else io.BytesIO(file_bytes), read_only=True, data_only=True)
    except Exception:
        res.issues.append(Issue("ERROR", kind, f"We couldn't read '{src.name}'. It may be damaged - please upload the original "
                                "CIBIL upload file."))
        return res
    try:
        return _previous_rows(res, wb, src, file_bytes, tpl_path, store)
    finally:
        wb.close()          # read-only workbooks keep their file open (Windows: the temp folder could not be deleted)


def _previous_rows(res: LoadResult, wb, src, file_bytes, tpl_path, store) -> LoadResult:
    kind = "previous"
    not_tpl = Issue("ERROR", kind, "This doesn't look like the CIBIL upload file (sheet 'Data Submission Form' not found).")
    if TEMPLATE_SHEET not in wb.sheetnames:
        res.issues.append(not_tpl)
        return res
    ws = wb[TEMPLATE_SHEET]
    rows = ws.iter_rows(min_row=1, values_only=True)
    top: list[tuple] = []
    for i, r in enumerate(rows, start=1):
        top.append(r)
        if i >= TEMPLATE_HEADER_ROW:
            break
        if i == 6:
            pass
    if len(top) < TEMPLATE_HEADER_ROW:
        res.issues.append(not_tpl)
        return res
    r6 = list(top[5]) + [None] * 4
    member_id = _clean(r6[0])
    short_name = _clean(r6[1])
    cycle = _clean(r6[2])
    d_rep = _ddmmyyyy(r6[3])
    if not member_id:
        res.issues.append(Issue("ERROR", kind, "The Reporting Member ID (row 6, column A) is empty in this file."))
    if d_rep is None:
        res.issues.append(Issue("ERROR", kind, "The 'Date Reported' (row 6, column D) is missing or not a valid date in this file."))
    if cycle and cycle.upper() not in CYCLES:
        res.issues.append(Issue("WARNING", kind, f"Reporting cycle '{cycle}' is not one of the usual ones ({', '.join(CYCLES)})."))
    header = list(top[TEMPLATE_HEADER_ROW - 1])
    while header and header[-1] is None:
        header.pop()
    header = [("" if h is None else str(h)) for h in header]
    if ACCOUNT_COL not in header:
        res.issues.append(Issue("ERROR", kind, f"Column '{ACCOUNT_COL}' not found on row {TEMPLATE_HEADER_ROW}. "
                                "This doesn't look like the CIBIL upload file."))
        return res
    if header != STANDARD_TEMPLATE_HEADERS:
        diff = [h for h in STANDARD_TEMPLATE_HEADERS if h not in header]
        extra = [h for h in header if h not in STANDARD_TEMPLATE_HEADERS]
        bits = []
        if diff:
            bits.append("missing: " + ", ".join(f"'{x}'" for x in diff[:6]))
        if extra:
            bits.append("unexpected: " + ", ".join(f"'{x}'" for x in extra[:6]))
        res.issues.append(Issue("WARNING", kind, "The column headings in this file are different from the standard CIBIL "
                                "template" + (" (" + "; ".join(bits) + ")" if bits else " (order or spacing differs)") + "."))
    acc_i = header.index(ACCOUNT_COL)
    date_cols = [("date" in h.lower() or "birth" in h.lower()) for h in header]
    data = []
    if store is not None:      # rows on disk; only the two columns the checks use stay in memory
        slim = [i for i, h in enumerate(header) if h in (ACCOUNT_COL, "Account Type")]
        t = store.new_table("prev")
        w = Writer(store, t)
        with store.tx():
            for r in ws.iter_rows(min_row=TEMPLATE_HEADER_ROW + 1, values_only=True):
                r = list(r)
                if acc_i >= len(r) or r[acc_i] is None or str(r[acc_i]).strip() == "":
                    break
                r = r[: len(header)] + [None] * (len(header) - len(r))
                v = tuple(_cell_text(x, date_cols[i]) for i, x in enumerate(r))
                w.add(skey(v[acc_i]), None, v)
                data.append([v[i] for i in slim])
            w.flush()
        res.stored = StoredRows(store, t, header, w.n)
        res.df = pd.DataFrame(data, columns=[header[i] for i in slim], dtype=object)
        meta_tpl = {"template_path": tpl_path}
    else:
        for r in ws.iter_rows(min_row=TEMPLATE_HEADER_ROW + 1, values_only=True):
            r = list(r)
            if acc_i >= len(r) or r[acc_i] is None or str(r[acc_i]).strip() == "":
                break
            r = r[: len(header)] + [None] * (len(header) - len(r))
            data.append([_cell_text(v, date_cols[i]) for i, v in enumerate(r)])
        res.df = pd.DataFrame(data, columns=header, dtype=object)
        meta_tpl = {"template_bytes": file_bytes}
    res.header_row = TEMPLATE_HEADER_ROW - 1
    res.meta = {"member_id": member_id, "short_name": short_name, "cycle": cycle, "date_reported": d_rep, **meta_tpl}
    if res.df.empty:
        res.issues.append(Issue("WARNING", kind, "No account rows were found in this file."))
    return res
