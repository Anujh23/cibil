"""
CIBIL / UCRF v3.74 consumer data file generator - CWL payday loans.

Usage:
  python cibil.py --asof 30112026                        # month-end file, all eligible loans
  python cibil.py --asof 30112026 --loans CWL123,CWL456  # test specific loans (prints decoded record)
  python cibil.py --asof 30112026 --initial-load         # also include loans closed before this month

Outputs (in ./outputs):
  <MEMBERID>-<DDMMYYYY>-<HHMMSS>.txt   bureau file (TUDF)
  cibil_check_<asof>.xlsx              Summary / Mapped fields / Issues
"""
import argparse
import re
import sys
from decimal import ROUND_HALF_UP, Decimal
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).parent

CONFIG = {
    "header_user_id": "NB99760001",      # CIBIL member ID (from team's Consumer_ME_30112026 upload)
    "member_code": "NB99760001",         # TL tag 01, exactly 10 chars, = header ID
    "member_short_name": "WOODSECU",     # as given by CIBIL
    "brand_suffix": "CW",                # file name: Consumer_<cycle>_<DDMMYYYY>_<member>_CW.xlsx
    "cibil_template": "Consumer_ME_30112026_NB99760001_CW.xlsx",  # official TransUnion template to fill
    "account_type": "69",                # 69 = Short Term Personal Loan (05 = Personal Loan)
    "ownership": "1",                    # 1 = Individual
    "payment_frequency": "05",           # 05 = Bullet payment
    # --- team style (confirmed by Anuj 2026-12-02) ---
    "penal_rate_per_day": 1.25,          # % of loan amount per day past due, added to Amount Overdue
    "roi_mode": "daily",                 # 'daily' = per-day as-is (team), 'annual' = x365 (spec reading)
    "tenure_unit": "days",               # 'days' (team) or 'months' (spec p.41)
    "balance_mode": "team",              # 'team' = loan amount while open; 'principal' = loan - principal repaid
    "writeoff_principal_mode": "team",   # 'team' = loan - paid (principal first); 'interest_first'
    "status_source": "disbursal",        # Anuj 2026-12-02: open/closed/settled ALWAYS from disbursal sheet Status;
                                         # Date Closed from collections. 'collections' = derive from payments only
    "weekly_cuts": True,                # Anuj 2026-12-02: a loan closed & reported in W1/W2/W3 is NOT repeated
                                         # in ME; ME = open loans + closures after the previous cut (9/16/23/ME)
    "income_net_gross": "N",             # N = Net, G = Gross
    "report_aadhaar": False,             # only full 12-digit Aadhaar passing Verhoeff check
    "newline_between_records": True,
    "address_alnum_only": True,          # address = letters, digits, spaces (no , . - / # etc.)
    "disbursal_glob": "Disbursed_Loan_Export_*.csv",
    "address_globs": ["CW Data*.xlsx", "CWL_Cibil_Data*.csv"],  # all merged per loan; first = preferred
    "address_category_mode": "team",     # 'team' = always 04, no residence code; 'derived' = from type
    "report_prefix": "CWL",              # -> CWL_CIBIL_Report_<asof>.xlsx (41-column Excel format)
    "collection_glob": "CWL*Collection Data*.xlsx",
}

CLOSING_STATUSES = {"closed", "payday preclose", "settlement"}

# ---------------------------------------------------------------- reference tables (Appendix B / C)
STATE_CODES = {
    "jammu and kashmir": "01", "himachal pradesh": "02", "punjab": "03", "chandigarh": "04",
    "uttarakhand": "05", "uttaranchal": "05", "haryana": "06", "delhi": "07", "new delhi": "07",
    "nct of delhi": "07", "rajasthan": "08", "uttar pradesh": "09", "bihar": "10", "sikkim": "11",
    "arunachal pradesh": "12", "nagaland": "13", "manipur": "14", "mizoram": "15", "tripura": "16",
    "meghalaya": "17", "assam": "18", "west bengal": "19", "jharkhand": "20", "orissa": "21",
    "odisha": "21", "chhattisgarh": "22", "chattisgarh": "22", "madhya pradesh": "23",
    "gujarat": "24", "dadra and nagar haveli and daman and diu": "25", "daman and diu": "25",
    "dadra and nagar haveli": "25", "maharashtra": "27", "andhra pradesh": "28",
    "karnataka": "29", "goa": "30", "lakshadweep": "31", "kerala": "32", "tamil nadu": "33",
    "pondicherry": "34", "puducherry": "34", "andaman and nicobar islands": "35",
    "andaman and nicobar": "35", "telangana": "36", "ladakh": "37",
}
PIN_PREFIX = {  # state code -> (min, max) first two digits of PIN
    "01": (18, 19), "02": (17, 17), "03": (14, 16), "04": (14, 16), "05": (24, 26),
    "06": (12, 13), "07": (11, 11), "08": (30, 34), "09": (20, 28), "10": (80, 85),
    "11": (73, 73), "12": (78, 79), "13": (79, 79), "14": (79, 79), "15": (79, 79),
    "16": (72, 79), "17": (79, 79), "18": (78, 79), "19": (70, 74), "20": (81, 83),
    "21": (75, 77), "22": (46, 49), "23": (45, 48), "24": (36, 39), "25": (36, 39),
    "27": (40, 44), "28": (50, 56), "29": (53, 59), "30": (40, 40), "31": (67, 68),
    "32": (67, 69), "33": (53, 67), "34": (53, 67), "35": (74, 74), "36": (50, 56),
    "37": (18, 19), "99": (90, 99),
}
ADDRESS_CATEGORY = {  # source Address Type -> (PA tag 08 category, PA tag 09 residence code)
    "permanent address": ("01", None),
    "rent": ("02", "02"),
    "current address": ("02", None),
}
GENDER = {"female": "1", "male": "2", "transgender": "3"}
OCCUPATION = {"salaried": "01", "self": "03"}

# field names, used by the decoder for the human-readable breakdown
FIELD_NAMES = {
    "PN": {"01": "Name 1", "02": "Name 2", "03": "Name 3", "04": "Name 4", "05": "Name 5",
           "07": "Date of Birth", "08": "Gender"},
    "ID": {"01": "ID Type", "02": "ID Number"},
    "PT": {"01": "Telephone", "03": "Telephone Type"},
    "EC": {"01": "Email"},
    "PA": {"01": "Address Line 1", "02": "Address Line 2", "03": "Address Line 3",
           "04": "Address Line 4", "05": "Address Line 5", "06": "State Code", "07": "PIN Code",
           "08": "Address Category", "09": "Residence Code"},
    "TL": {"01": "Member Code", "02": "Member Short Name", "03": "Account Number",
           "04": "Account Type", "05": "Ownership", "08": "Date Opened/Disbursed",
           "09": "Date of Last Payment", "10": "Date Closed", "11": "Date Reported",
           "12": "Sanctioned Amount", "13": "Current Balance", "14": "Amount Overdue",
           "15": "Days Past Due", "22": "Credit Facility Status", "26": "Asset Classification",
           "38": "Rate of Interest",
           "39": "Repayment Tenure (months)", "40": "EMI Amount", "41": "Written-off (Total)",
           "42": "Written-off (Principal)", "43": "Settlement Amount", "44": "Payment Frequency",
           "45": "Actual Payment Amount", "46": "Occupation", "47": "Income",
           "48": "Net/Gross Income", "49": "Monthly/Annual Income"},
}

# ---------------------------------------------------------------- helpers
def latest(glob, required=True):
    files = sorted(ROOT.glob(glob), key=lambda p: p.stat().st_mtime)
    if not files:
        if required:
            sys.exit(f"No file matching {glob} in {ROOT}")
        return None
    return files[-1]


def fld(tag, value):
    """Variable-length field: 2-char tag + 2-digit length + value."""
    value = str(value)
    if len(value) > 99:
        raise ValueError(f"value too long for tag {tag}: {value!r}")
    return f"{tag}{len(value):02d}{value}"


def ddmmyyyy(d):
    return d.strftime("%d%m%Y")


def parse_date(s):
    s = str(s or "").strip()[:10]
    for fmt in ("%d-%m-%Y", "%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    return None


def to_int(s):
    try:
        return int(round(float(str(s).replace(",", ""))))
    except (TypeError, ValueError):
        return 0


def printable(s):
    return re.sub(r"[^\x20-\x7E]", " ", str(s or ""))


def norm_state(s):
    s = re.sub(r"\s+", " ", str(s or "").lower().replace("&", " and ")).strip()
    return STATE_CODES.get(s)


def pack_words(text, width, max_fields):
    """Pack words into fields of `width` chars without splitting words. Returns (fields, overflow)."""
    fields, cur = [], ""
    for w in text.split():
        while len(w) > width:  # single word longer than a field: hard split (rare)
            if cur:
                fields.append(cur)
                cur = ""
            fields.append(w[:width])
            w = w[width:]
        if not cur:
            cur = w
        elif len(cur) + 1 + len(w) <= width:
            cur += " " + w
        else:
            fields.append(cur)
            cur = w
    if cur:
        fields.append(cur)
    return fields[:max_fields], len(fields) > max_fields


RELATION_TOKENS = {"S/O", "D/O", "W/O", "H/O"}


def clean_name(name, upper=True):
    s = printable(name)
    if upper:
        s = s.upper()
    s = re.sub(r"\b([SDWHsdwh])\s*[/\\]\s*[Oo]\b", lambda m: m.group(1).upper() + "/O", s)  # S / O -> S/O
    s = re.sub(r"[~!#$%^&*=|?+,@0-9]", " ", s)                # Appendix A disallowed + digits
    # slashes allowed only as a standalone S/O D/O W/O H/O token
    tokens = [t if t.upper() in RELATION_TOKENS else re.sub(r"[/\\]", " ", t) for t in s.split()]
    return re.sub(r"\s+", " ", " ".join(tokens)).strip()


def valid_pan(p):
    return bool(re.fullmatch(r"[A-Z]{3}[PH][A-Z]\d{4}[A-Z]", p or ""))


def valid_mobile(m):
    d = re.sub(r"\D", "", str(m or ""))[-10:]
    if re.fullmatch(r"[5-9]\d{9}", d) and len(set(d)) > 1:
        return d
    return None


def valid_email(e):
    e = str(e or "").strip()
    if " " in e or len(e) > 70 or e.count("@") != 1:
        return None
    if not re.fullmatch(r"[A-Za-z0-9._-]*[A-Za-z0-9][A-Za-z0-9._-]*@[A-Za-z0-9-]{2,}(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}", e):
        return None
    if len(re.sub(r"[^A-Za-z0-9]", "", e.split("@")[0])) < 2:
        return None
    return e.lower()


_VD = [[0,1,2,3,4,5,6,7,8,9],[1,2,3,4,0,6,7,8,9,5],[2,3,4,0,1,7,8,9,5,6],[3,4,0,1,2,8,9,5,6,7],
       [4,0,1,2,3,9,5,6,7,8],[5,9,8,7,6,0,4,3,2,1],[6,5,9,8,7,1,0,4,3,2],[7,6,5,9,8,2,1,0,4,3],
       [8,7,6,5,9,3,2,1,0,4],[9,8,7,6,5,4,3,2,1,0]]
_VP = [[0,1,2,3,4,5,6,7,8,9],[1,5,7,6,2,8,3,0,9,4],[5,8,0,3,7,9,6,1,4,2],[8,9,1,6,0,4,3,5,2,7],
       [9,4,5,3,1,2,6,8,7,0],[4,2,8,6,5,7,3,9,0,1],[2,7,9,3,8,0,6,4,1,5],[7,0,4,6,9,1,3,2,5,8]]


def valid_aadhaar(a):
    d = re.sub(r"\D", "", str(a or ""))
    if len(d) != 12 or d[0] in "01":
        return None
    c = 0
    for i, ch in enumerate(reversed(d)):
        c = _VD[c][_VP[i % 8][int(ch)]]
    return d if c == 0 else None


# ---------------------------------------------------------------- loading
def load_data():
    disb_f, coll_f = latest(CONFIG["disbursal_glob"]), latest(CONFIG["collection_glob"])
    disb = pd.read_csv(disb_f, dtype=str).fillna("")
    disb["Loan No"] = disb["Loan No"].str.strip()

    frames = []  # every address source is used; duplicates are removed per loan later
    for src, g in enumerate(CONFIG["address_globs"]):
        f = latest(g, required=False)
        if not f:
            continue
        a = (pd.read_csv(f, dtype=str) if f.suffix == ".csv" else pd.read_excel(f, dtype=str)).fillna("")
        a = a.rename(columns={"Loan No.": "Loan No", "Pin Code": "Pincode"})
        for col in ("Address Type", "City"):
            if col not in a:
                a[col] = ""
        a["Loan No"] = a["Loan No"].str.strip()
        a["Pincode"] = a["Pincode"].str.replace(r"\.0$", "", regex=True)
        a["_src"] = src
        frames.append(a[["Loan No", "Address Type", "Address", "City", "State", "Pincode", "_src"]])
        print(f"addresses : {f.name} ({a['Loan No'].nunique()} loans)")
    addr = pd.concat(frames, ignore_index=True)

    coll = pd.read_excel(coll_f, header=1, dtype=str).fillna("")
    coll["Loan No"] = coll["Loan No"].str.strip()
    coll["date"] = coll["Collected Date"].map(parse_date)
    coll["amount"] = pd.to_numeric(coll["Collected Amount"].str.replace(",", ""), errors="coerce").fillna(0.0)
    coll["status"] = coll["Status"].str.strip().str.lower()

    print(f"disbursal : {disb_f.name} ({len(disb)} loans)")
    print(f"collection: {coll_f.name} ({len(coll)} rows)")
    return disb, addr, coll


# ---------------------------------------------------------------- loan state as of reporting date
def as_coll_list(colls):
    """Collections for one loan -> list of (date, amount, status). Accepts DataFrame or list."""
    if isinstance(colls, pd.DataFrame):
        colls = list(colls[["date", "amount", "status"]].itertuples(index=False, name=None))
    return [c for c in colls if isinstance(c[0], date)]


def as_addr_list(addrs):
    if isinstance(addrs, pd.DataFrame):
        addrs = addrs.to_dict("records")
    return addrs


def dec(v):
    """Exact decimal (no float error): 0.95 stays 0.95, 7061.6 stays 7061.6."""
    return Decimal(str(round(float(v), 4))) if v not in (None, "") else Decimal(0)


def half_up(x):
    """Excel ROUND(): .5 goes up (Python's round() would give 18952 for 18952.5)."""
    return int(Decimal(x).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def loan_state(row, colls, asof):
    P = to_int(row["Loan Amount"])
    roi_x = dec(row["ROI"] or 0)
    roi = float(roi_x)
    tenure = to_int(row["Tenure"])
    R_x = P * (1 + roi_x / 100 * tenure)           # exact repay amount (verified vs Repay Amount)
    R = half_up(R_x)
    interest = R - P
    repay_date = parse_date(row["Repay Date"])
    month_start = asof.replace(day=1)

    c = [x for x in as_coll_list(colls) if x[0] <= asof]
    paid_x = sum((dec(a) for _, a, _ in c), Decimal(0))
    paid = half_up(paid_x)                           # sum first, round once
    closing = [x for x in c if x[2] in CLOSING_STATUSES]
    principal_paid = min(P, max(paid - interest, 0))  # appropriation: interest first, then principal
    rate = dec(CONFIG["penal_rate_per_day"]) / 100

    def penal_until(d):                              # team rule: loan x 1.25% x days past due (exact)
        return P * rate * max((d - repay_date).days, 0) if repay_date and d else Decimal(0)

    st = {
        "P": P, "R": R, "interest": interest, "roi": roi, "tenure_days": tenure,
        "repay_date": repay_date, "paid": paid,
        "last_pay_date": max(d for d, _, _ in c) if c else None,
        "paid_this_month": half_up(sum((dec(a) for d, a, _ in c if d >= month_start), Decimal(0))),
        "closed_date": None, "settled": False, "balance": 0, "overdue": 0, "dpd": 0,
        "wo_total": 0, "wo_principal": 0, "settlement_amt": 0, "notes": [],
        "status": "Active/Part Payment" if paid > 0 else "Active",
    }
    lms = str(row.get("Status", "")).strip()
    if CONFIG["status_source"] == "disbursal":
        # Anuj: status ALWAYS from the disbursal sheet; closing DATE from collections (latest closing row).
        # A closure dated after the reporting date means the loan was still open on that date.
        if lms.lower() in CLOSING_STATUSES:
            if not closing:
                st["notes"].append(f"disbursal sheet says '{lms}' but no closing payment on/before reporting date "
                                   f"- reported open (closed later, or collections missing)")
        else:
            if closing:
                st["notes"].append(f"collections show closure on {max(d for d, _, _ in closing)} but disbursal "
                                   f"sheet says '{lms}' - reported open (sheet status rules)")
            closing = []
    elif not closing and paid > 0 and paid_x >= R_x + penal_until(asof):  # all dues incl. penalty paid, never closed
        closing = [(st["last_pay_date"], 0, "closed")]
        st["notes"].append("fully paid (incl. penalty) with no closing row - auto-closed on last payment date")
    if closing:
        st["closed_date"] = max(d for d, _, _ in closing)
        st["settled"] = (lms.lower() == "settlement" if CONFIG["status_source"] == "disbursal"
                         else any(s == "settlement" for _, _, s in closing))
        if st["settled"]:
            st["wo_total"] = max(half_up(R_x + penal_until(st["closed_date"]) - paid_x), 0)
            if CONFIG["writeoff_principal_mode"] == "team":
                st["wo_principal"] = min(max(P - paid, 0), st["wo_total"])
            else:
                st["wo_principal"] = min(max(P - principal_paid, 0), st["wo_total"])
            st["settlement_amt"] = paid
            if st["wo_total"] <= 0 or st["settlement_amt"] <= 0:   # status 03 needs 41/42/43 > 0
                st["settled"] = False
                st["notes"].append("settlement with nothing written off / nothing paid - reported as plain closed")
        if not st["settled"] and st["last_pay_date"]:  # no tag 22 => Date Closed >= Date of Last Payment
            st["closed_date"] = max(st["closed_date"], st["last_pay_date"])
        if CONFIG["status_source"] == "disbursal":   # sheet label; a settlement downgraded above shows as Closed
            st["status"] = "Closed" if (lms.lower() == "settlement" and not st["settled"]) else lms
        else:
            st["status"] = ("Settlement" if st["settled"]
                            else "PAYDAY PRECLOSE" if any(s == "payday preclose" for _, _, s in closing)
                            else "Closed")
        return st

    team_bal = CONFIG["balance_mode"] == "team"
    if repay_date and asof > repay_date:          # past due: unpaid dues + penalty are overdue
        outstanding = max(half_up(R_x + penal_until(asof) - paid_x), 0)   # exact, rounded once (Excel-style)
        st["overdue"] = outstanding
        st["dpd"] = min((asof - repay_date).days, 900) if outstanding > 0 else 0
        st["balance"] = P if team_bal else outstanding
    else:                                          # not yet due: principal only (spec: excl. interest)
        st["balance"] = P if team_bal else P - principal_paid
    return st


def prev_cut(asof):
    """Latest reporting cut strictly before `asof`: the 9th, 16th, 23rd or month-end (UCRF W1/W2/W3/ME)."""
    import calendar
    prev_m = (asof.year, asof.month - 1) if asof.month > 1 else (asof.year - 1, 12)
    cands = [date(y, mth, d) for y, mth in ((asof.year, asof.month), prev_m)
             for d in (9, 16, 23, calendar.monthrange(y, mth)[1])]
    return max(c for c in cands if c < asof)


def asset_class(dpd):
    """RBI IRAC / SMA buckets -> (label, TL tag 26 code)."""
    if dpd <= 0:
        return "Standard", "01"
    if dpd <= 30:
        return "Special Mention Account (SMA 0)", "05"
    if dpd <= 60:
        return "Special Mention Account (SMA 1)", "05"
    if dpd <= 90:
        return "Special Mention Account (SMA 2)", "05"
    if dpd <= 90 + 365:
        return "Substandard/NPA", "02"
    return "Doubtful", "03"


# ---------------------------------------------------------------- record builder
def build_record(row, addrs, colls, asof):
    """Returns (record_text or None, mapped dict, issues list[(severity, msg)])."""
    issues = []
    loan_no = printable(row["Loan No"]).strip()
    st = loan_state(row, colls, asof)
    issues += [("WARN", n) for n in st["notes"]]
    disb_date = parse_date(row["Disbursal Date"])
    m = {"Loan No": loan_no}
    if not loan_no or len(loan_no) > 25:
        issues.append(("REJECT", f"loan number empty or longer than 25 chars: {loan_no!r}"))
    if st["P"] <= 0:
        issues.append(("REJECT", f"sanctioned amount invalid: {row['Loan Amount']!r}"))
    if st["last_pay_date"] and st["last_pay_date"] < disb_date:
        issues.append(("WARN", "payment dated before disbursal - Date of Last Payment omitted"))
        st["last_pay_date"] = None
    if st["repay_date"] and st["repay_date"] < disb_date:
        issues.append(("WARN", f"repay date {st['repay_date']} is before disbursal {disb_date} - fix in LMS"))
    if st["closed_date"] and st["closed_date"] < disb_date:
        issues.append(("WARN", "closing date before disbursal - set to disbursal date"))
        st["closed_date"] = disb_date

    # ---- PN
    if re.search(r"\d", str(row["Name"])):
        issues.append(("REJECT", "digits in name"))
    name = clean_name(row["Name"])
    tokens = [t for t in name.split() if t not in {"MR", "MR.", "MRS", "MRS.", "MS", "MS."}]
    if not any(len(re.sub(r"[^A-Z]", "", t)) >= 2 for t in tokens):
        issues.append(("REJECT", f"name invalid after cleaning: {row['Name']!r}"))
    if tokens and tokens[0] in RELATION_TOKENS:
        issues.append(("REJECT", "name starts with S/O, D/O, W/O or H/O"))
    name_fields, overflow = pack_words(name, 26, 5)
    if overflow or any(len(t) > 26 for t in name.split()):
        issues.append(("REJECT", "name too long (over 5x26 chars or a word over 26) - fix at source"))
    dob = parse_date(row["DOB"])
    if not dob or dob.year < 1900 or dob >= disb_date:
        issues.append(("REJECT", f"DOB missing/invalid: {row['DOB']!r}"))
    gender = GENDER.get(row["Gender"].strip().lower())
    if not gender:
        issues.append(("REJECT", f"gender invalid: {row['Gender']!r}"))

    pn = "PN03N01" + "".join(fld(f"{i+1:02d}", v) for i, v in enumerate(name_fields))
    if dob:
        pn += fld("07", ddmmyyyy(dob))
    if gender:
        pn += fld("08", gender)
    m.update({"Name": " ".join(name_fields), "DOB": dob, "Gender": gender})

    # ---- ID
    ids = []
    pan = row["Pancard"].strip().upper()
    if valid_pan(pan):
        ids.append(("01", pan))
    elif pan:
        issues.append(("WARN", f"PAN invalid, not reported: {pan!r}"))
    if CONFIG["report_aadhaar"] and (uid := valid_aadhaar(row["Aadhar No"])):
        ids.append(("06", uid))
    id_seg = "".join(f"ID03I{i+1:02d}" + fld("01", t) + fld("02", v) for i, (t, v) in enumerate(ids))
    m["PAN"] = pan if ids else ""

    # ---- PT
    mobile = valid_mobile(row["Mobile"])
    pt = ("PT03T01" + fld("01", mobile) + fld("03", "01")) if mobile else ""
    if not ids and not mobile:
        issues.append(("REJECT", "no valid ID and no valid mobile"))
    m["Mobile"] = mobile

    # ---- EC
    email = valid_email(row["Email"])
    ec = ("EC03C01" + fld("01", email)) if email else ""
    m["Email"] = email

    # ---- PA
    pa_segs, seen, first_addr = [], set(), None
    order = {"permanent address": 0, "rent": 1, "current address": 2}  # duplicates keep the richer row
    addrs = sorted(as_addr_list(addrs),
                   key=lambda a: (a.get("_src", 0), order.get(a["Address Type"].strip().lower(), 9)))
    for a in addrs:
        raw = printable(a["Address"]).strip()
        prefix = re.match(r"^\s*(HOME|OFFICE|CURRENT|PERMANENT|RESIDENCE)\s+ADDRESS\s*[-:]\s*", raw, flags=re.I)
        text = raw[prefix.end():] if prefix else raw
        text = re.sub(r"PIN\s*CODE\s*[-:]?\s*(\d{6})?\s*$", "", text, flags=re.I).strip().strip(",")
        key = (re.sub(r"[^A-Z0-9]", "", text.upper()), re.sub(r"\D", "", a["Pincode"]))  # same address from 2 files
        city = printable(a["City"]).strip()
        if city and city.lower() not in text.lower():
            text = f"{text}, {city}"
        text = text.upper()
        if CONFIG["address_alnum_only"]:       # drop , . - / # ( ) etc. -> letters, digits, spaces only
            text = re.sub(r"[^A-Z0-9 ]", " ", text)
        text = re.sub(r"\s+", " ", text).strip()
        if key in seen or len(seen) >= 5:
            continue
        lines, over = pack_words(text, 40, 5)
        if over:
            issues.append(("WARN", "address longer than 200 chars, truncated"))
        state = norm_state(a["State"]) or norm_state(row["State"])
        pin = re.sub(r"\D", "", a["Pincode"])
        bad = None
        if not state:
            bad = f"state not mapped: {a['State']!r}"
        elif len(pin) != 6 or pin.endswith("000"):
            bad = f"PIN invalid: {a['Pincode']!r}"
        elif not (PIN_PREFIX[state][0] <= int(pin[:2]) <= PIN_PREFIX[state][1]):
            bad = f"PIN {pin} does not match state code {state}"
        if len("".join(lines)) < 3:
            bad = "address text too short"
        if bad:
            issues.append(("WARN", f"address skipped - {bad}"))
            continue
        seen.add(key)
        cat, res = ADDRESS_CATEGORY.get(a["Address Type"].strip().lower(), ("04", None))
        if cat == "04" and prefix:  # uncategorised source, but text says "Office Address:" etc.
            cat = {"OFFICE": "03", "PERMANENT": "01"}.get(prefix.group(1).upper(), "02")
        if CONFIG["address_category_mode"] == "team":
            cat, res = "04", None
        seg = f"PA03A{len(seen):02d}" + "".join(fld(f"{i+1:02d}", l) for i, l in enumerate(lines))
        seg += fld("06", state) + fld("07", pin) + fld("08", cat)
        if res:
            seg += fld("09", res)
        pa_segs.append(seg)
        if first_addr is None:
            first_addr = {"text": " ".join(lines), "state": state, "pin": pin, "cat": cat, "res": res or ""}
    if not pa_segs:
        issues.append(("REJECT", "no valid address"))
    m["Addresses"] = len(pa_segs)

    # ---- TL
    roi_val = st["roi"] * 365 if CONFIG["roi_mode"] == "annual" else st["roi"]
    tl = "TL04T001"
    tl += fld("01", CONFIG["member_code"])
    if CONFIG["member_short_name"]:
        tl += fld("02", CONFIG["member_short_name"][:16])
    tl += fld("03", loan_no) + fld("04", CONFIG["account_type"]) + fld("05", CONFIG["ownership"])
    tl += fld("08", ddmmyyyy(disb_date))
    if st["last_pay_date"]:
        tl += fld("09", ddmmyyyy(st["last_pay_date"]))
    if st["closed_date"]:
        tl += fld("10", ddmmyyyy(st["closed_date"]))
    tl += fld("11", ddmmyyyy(asof))
    tl += fld("12", st["P"]) + fld("13", st["balance"]) + fld("14", st["overdue"])
    tl += fld("15", f"{st['dpd']:03d}")
    if st["settled"]:
        tl += fld("22", "03")
    ac_label, ac_code = asset_class(st["dpd"])
    tl += fld("26", ac_code)
    if roi_val > 0:
        tl += fld("38", f"{roi_val:.2f}")
    tenure_m = (st["tenure_days"] if CONFIG["tenure_unit"] == "days"
                else max(1, round(st["tenure_days"] / 30)))
    tl += fld("39", tenure_m)
    if st["R"] > 0:
        tl += fld("40", st["R"])
    if st["settled"]:
        tl += fld("41", st["wo_total"])
        tl += fld("42", st["wo_principal"])  # 0 allowed when 41 > 0 (p.42); team reports 0 too
        tl += fld("43", st["settlement_amt"])
    tl += fld("44", CONFIG["payment_frequency"])
    if st["paid_this_month"] > 0:
        tl += fld("45", st["paid_this_month"])
    occ = OCCUPATION.get(row["Employed"].strip().lower())
    if occ:
        tl += fld("46", occ)
    income = to_int(row["Monthly Income"])
    if income > 0:
        tl += fld("47", income) + fld("48", CONFIG["income_net_gross"]) + fld("49", "M")

    m.update({
        "Disbursal Date": disb_date, "Repay Date": st["repay_date"], "Sanctioned": st["P"],
        "Repay Amount": st["R"], "Paid till asof": st["paid"], "Current Balance": st["balance"],
        "Amount Overdue": st["overdue"], "DPD": st["dpd"], "Date Closed": st["closed_date"],
        "Settled": st["settled"], "ROI reported": round(roi_val, 2),
    })

    # ---- 41-column Excel row (same values as the bureau record above)
    month_start = asof.replace(day=1)
    if disb_date < month_start:
        opening = loan_state(row, colls, month_start - timedelta(days=1))["balance"]
    else:
        opening = st["P"]                      # disbursed this month
    fa = first_addr or {"text": "", "state": "", "pin": "", "cat": "", "res": ""}
    aadhaar = valid_aadhaar(row["Aadhar No"]) if CONFIG["report_aadhaar"] else None
    dt = lambda d: ddmmyyyy(d) if d else ""   # noqa: E731
    m["_export"] = {
        "Customer Name": " ".join(name_fields), "DOB": dt(dob), "Gender": gender or "",
        "PAN Number": pan if ids else "", "Aadhar Number": aadhaar or "",
        "Mobile": mobile or "", "Email": email or "",
        "Address": fa["text"], "State Name": STATE_NAMES.get(fa["state"], ""), "State Code": fa["state"],
        "Pincode": fa["pin"], "Address Category": fa["cat"], "Residence Code": fa["res"],
        "Member Code": CONFIG["member_code"], "Member Short Code": CONFIG["member_short_name"],
        "Loan Number": loan_no, "Account Type": CONFIG["account_type"],
        "OwnerShip Indicator": CONFIG["ownership"],
        "Date Opened/Disbursed Date": dt(disb_date), "Date of Last Payment": dt(st["last_pay_date"]),
        "Date Closed": dt(st["closed_date"]), "Loan Status": st["status"],
        "Loan Amount": st["P"], "Current Balance": st["balance"], "Amount Overdue": st["overdue"],
        "No of days past due": st["dpd"], "Suit Field / wilful default": "",
        "Credit Facility status": "03" if st["settled"] else "",
        "Asset Classification": ac_label, "Asset Classification Code": ac_code,
        "Rate of Interests": round(roi_val, 2), "Tenure": tenure_m, "EMI Amount": st["R"],
        "Written off Amount (Total)": st["wo_total"] if st["settled"] else "",
        "Written off Principal Amount (Total)": st["wo_principal"] if st["settled"] else "",
        "Settlement Amount": st["settlement_amt"] if st["settled"] else "",
        "Payment Frequency": CONFIG["payment_frequency"], "CKYC No": "",
        "Opening Balance": opening, "Closing Balance": st["balance"],
    }
    # ---- official TransUnion CIBIL template row (team style: same columns/types as Consumer_ME_30112026)
    overdue_on = st["dpd"] > 0
    m["_template"] = {
        "Consumer Name": clean_name(row["Name"], upper=False), "Date of Birth": dt(dob),
        "Gender": int(gender) if gender else None, "Income Tax ID Number": pan if ids else None,
        "Universal ID Number": aadhaar or None,
        "Telephone No.Mobile": int(mobile) if mobile else None, "Email ID 1": email or None,
        "Address Line 1": fa["text"] or None, "State Code 1": fa["state"] or None,
        "PIN Code 1": int(fa["pin"]) if fa["pin"] else None, "Address Category 1": fa["cat"] or None,
        "Residence Code 1": fa["res"] or None,
        "Current/New Member Code": CONFIG["member_code"], "Current/New Member Short Name": CONFIG["member_short_name"],
        "Curr/New Account No": loan_no, "Account Type": CONFIG["account_type"],
        "Ownership Indicator": CONFIG["ownership"], "Date Opened/Disbursed": dt(disb_date),
        "Date of Last Payment": dt(st["last_pay_date"]) or None, "Date Closed": dt(st["closed_date"]) or None,
        "Date Reported": dt(asof), "High Credit/Sanctioned Amt": st["P"], "Current  Balance": st["balance"],
        "Amt Overdue": st["overdue"] if overdue_on else None,
        "No of Days Past Due": st["dpd"] if overdue_on else None,
        "Credit Facility Status": "03" if st["settled"] else None,
        "Asset Classification": None if overdue_on else "01",
        "Rate of Interest": f"{roi_val:.2f}", "RepaymentTenure": tenure_m,
        "Written- off Amount (Total) ": st["wo_total"] if st["settled"] else None,
        "Written- off Principal Amount": st["wo_principal"] if st["settled"] else None,
        "Settlement Amt": st["settlement_amt"] if st["settled"] else None,
    }
    record = pn + id_seg + pt + ec + "".join(pa_segs) + tl + "ES02**"
    rejected = any(s == "REJECT" for s, _ in issues)
    return (None if rejected else record), m, issues


def header(asof, cycle):
    h = ("TUDF" + "12" + CONFIG["header_user_id"].ljust(30)[:30]
         + CONFIG["member_short_name"].ljust(16)[:16] + cycle.ljust(2)[:2] + ddmmyyyy(asof)
         + " " * 30 + " " + "00000" + " " * 48)
    assert len(h) == 146, len(h)
    return h


# ---------------------------------------------------------------- decoder (self-check + readable view)
SEG_NAMES = {"PN": "Name", "ID": "Identification", "PT": "Telephone", "EC": "Email",
             "PA": "Address", "TL": "Account", "TH": "Account History"}


def decode(record):
    """Parse one PN..ES02** record back into (segment, tag, field name, value) rows."""
    out, i, seg = [], 0, None
    while i < len(record):
        if record.startswith("ES02**", i):
            out.append(("ES", "", "End of Subject", "ES02**"))
            i += 6
            continue
        tag, ln = record[i:i + 2], int(record[i + 2:i + 4])
        val = record[i + 4:i + 4 + ln]
        if tag.isalpha():
            seg = tag
            out.append((seg, "", f"--- {SEG_NAMES.get(seg, seg)} segment", val))
        else:
            out.append((seg, tag, FIELD_NAMES.get(seg, {}).get(tag, "?"), val))
        i += 4 + ln
    return out


# ---------------------------------------------------------------- Excel view of records (one row per person)
STATE_NAMES = {
    "01": "Jammu & Kashmir", "02": "Himachal Pradesh", "03": "Punjab", "04": "Chandigarh",
    "05": "Uttarakhand", "06": "Haryana", "07": "Delhi", "08": "Rajasthan", "09": "Uttar Pradesh",
    "10": "Bihar", "11": "Sikkim", "12": "Arunachal Pradesh", "13": "Nagaland", "14": "Manipur",
    "15": "Mizoram", "16": "Tripura", "17": "Meghalaya", "18": "Assam", "19": "West Bengal",
    "20": "Jharkhand", "21": "Odisha", "22": "Chhattisgarh", "23": "Madhya Pradesh", "24": "Gujarat",
    "25": "Dadra & Nagar Haveli and Daman & Diu", "27": "Maharashtra", "28": "Andhra Pradesh",
    "29": "Karnataka", "30": "Goa", "31": "Lakshadweep", "32": "Kerala", "33": "Tamil Nadu",
    "34": "Puducherry", "35": "Andaman & Nicobar", "36": "Telangana", "37": "Ladakh",
    "77": "Foreign", "99": "APO",
}
CODE_MEANING = {
    ("PN", "08"): {"1": "Female", "2": "Male", "3": "Transgender"},
    ("ID", "01"): {"01": "PAN", "02": "Passport", "03": "Voter ID", "04": "Driving Licence",
                   "05": "Ration Card", "06": "Aadhaar (UID)", "09": "CKYC", "10": "G RAM G"},
    ("PT", "03"): {"00": "Not classified", "01": "Mobile", "02": "Home", "03": "Office"},
    ("PA", "06"): STATE_NAMES,
    ("PA", "08"): {"01": "Permanent", "02": "Residence", "03": "Office", "04": "Not categorized",
                   "05": "Mortgage property"},
    ("PA", "09"): {"01": "Owned", "02": "Rented"},
    ("TL", "04"): {"69": "Short Term Personal Loan", "05": "Personal Loan"},
    ("TL", "05"): {"1": "Individual", "2": "Authorised user", "3": "Guarantor", "4": "Joint", "5": "Deceased"},
    ("TL", "22"): {"02": "Written-off", "03": "Settled", "04": "Post (WO) Settled", "99": "Clear existing status"},
    ("TL", "26"): {"01": "Standard", "02": "Substandard", "03": "Doubtful", "04": "Loss", "05": "Special Mention Account"},
    ("TL", "44"): {"01": "Weekly", "02": "Fortnightly", "03": "Monthly", "05": "Bullet payment", "06": "Daily"},
    ("TL", "46"): {"01": "Salaried", "02": "Self Employed Professional", "03": "Self Employed", "04": "Others"},
    ("TL", "48"): {"N": "Net income", "G": "Gross income"},
    ("TL", "49"): {"M": "Monthly", "A": "Annual"},
}
DATE_TAGS = {("PN", "07"), ("TL", "08"), ("TL", "09"), ("TL", "10"), ("TL", "11")}
AMOUNT_TAGS = {("TL", t) for t in ("12", "13", "14", "40", "41", "42", "43", "45", "47")}
SEG_ORDER = {"PN": 0, "ID": 1, "PT": 2, "EC": 3, "PA": 4, "TL": 5, "ES": 6}


def meaning(seg, tag, val):
    if (seg, tag) in CODE_MEANING:
        return CODE_MEANING[(seg, tag)].get(val, "")
    if (seg, tag) in DATE_TAGS and len(val) == 8:
        return f"{val[:2]}-{val[2:4]}-{val[4:]}"
    if (seg, tag) in AMOUNT_TAGS and val.isdigit():
        return f"Rs {int(val):,}"
    if (seg, tag) == ("TL", "15"):
        return "Current (no overdue)" if int(val) == 0 else f"{int(val)} days past due"
    if (seg, tag) == ("TL", "38"):
        return f"{val}% p.a."
    return ""


def writable(path, now):
    try:
        open(path, "ab").close()
        return path
    except PermissionError:  # open in Excel
        alt = path.with_name(f"{path.stem}_{now:%H%M%S}{path.suffix}")
        print(f"({path.name} is open in Excel - writing {alt.name} instead)")
        return alt


def hide_text_number_warnings(path):
    """Codes are stored as text on purpose (keeps 01 / 000 / 06061992). Turn off Excel's green
    'number stored as text' triangles - openpyxl can't write <ignoredErrors>, so patch the XML."""
    import zipfile
    tag = '<ignoredErrors><ignoredError sqref="A1:XFD1048576" numberStoredAsText="1"/></ignoredErrors>'
    tmp = path.with_suffix(".tmp")
    with zipfile.ZipFile(path) as zin, zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", item.filename):
                xml = data.decode("utf-8")
                m = re.search(r"<(drawing|legacyDrawing|tableParts|extLst)\b|</worksheet>", xml)
                data = (xml[:m.start()] + tag + xml[m.start():]).encode("utf-8")
            zout.writestr(item, data)
    tmp.replace(path)


REPORT_COLUMNS = [  # exact headers of the 41-column CIBIL Excel format (as in Cashpey_CIBIL_Report)
    "#", "Customer Name", "DOB", "Gender", "PAN Number", "Aadhar Number", "Mobile", "Email", "Address",
    "State Name", "State Code", "Pincode", "Address Category", "Residence Code", "Member Code",
    "Member Short Code", "Loan Number", "Account Type", "OwnerShip Indicator", "Date Opened/Disbursed Date",
    "Date of Last Payment", "Date Closed", "Loan Status", "Loan Amount", "Current Balance", "Amount Overdue",
    "No of days past due", "Suit Field / wilful default", "Credit Facility status", "Asset Classification",
    "Asset Classification Code", "Rate of Interests", "Tenure", "EMI Amount", "Written off Amount (Total)",
    "Written off Principal Amount (Total)", "Settlement Amount", "Payment Frequency", "CKYC No",
    "Opening Balance", "Closing Balance",
]
REPORT_NUMERIC = {"#", "Loan Amount", "Current Balance", "Amount Overdue", "No of days past due",
                  "Rate of Interests", "Tenure", "EMI Amount", "Written off Amount (Total)",
                  "Written off Principal Amount (Total)", "Settlement Amount", "Opening Balance", "Closing Balance"}


def write_report_excel(rows, path):
    """41-column CIBIL Excel. Codes/dates/IDs as text (keeps leading zeros), amounts as numbers."""
    from openpyxl import Workbook
    from openpyxl.styles import Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    thin = Side(style="thin", color="BFBFBF")
    box = Border(left=thin, right=thin, top=thin, bottom=thin)
    wb = Workbook()
    ws = wb.active
    ws.title = "Worksheet"
    widths = [len(h) for h in REPORT_COLUMNS]
    for c, h in enumerate(REPORT_COLUMNS, start=1):
        cell = ws.cell(row=1, column=c, value=h)
        cell.font = Font(name="Arial", bold=True)
        cell.fill = PatternFill("solid", fgColor="D9E1F2")
        cell.border = box
    for r, data in enumerate(rows, start=2):
        values = {"#": r - 1, **data}
        for c, h in enumerate(REPORT_COLUMNS, start=1):
            v = values.get(h, "")
            cell = ws.cell(row=r, column=c, value=None if v == "" else v)
            cell.font = Font(name="Arial")
            cell.border = box
            if h in REPORT_NUMERIC:
                cell.number_format = "0.00" if h == "Rate of Interests" else "0"
            else:
                cell.number_format = "@"
            widths[c - 1] = max(widths[c - 1], len(str(v)))
    for c, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(c)].width = min(w + 2, 60)
    ws.freeze_panes = "C2"
    wb.save(path)
    hide_text_number_warnings(path)


def write_rows_excel(records, path, header_line):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    parsed = []  # per record: {(seg, instance, tag): (field name, value)}
    for rec in records:
        row, inst = {}, ""
        for seg, tag, nm, val in decode(rec):
            if seg == "ES":
                continue
            if not tag:
                inst = val
                continue
            row[(seg, inst, tag)] = (nm, val)
        parsed.append(row)
    cols = sorted({k for r in parsed for k in r}, key=lambda k: (SEG_ORDER[k[0]], k[1], k[2]))
    names = {k: r[k][0] for r in parsed for k in r}

    F = "Arial"
    thin = Side(style="thin", color="BFBFBF")
    box = Border(left=thin, right=thin, top=thin, bottom=thin)
    seg_fill = {"PN": "DDEBF7", "ID": "E2EFDA", "PT": "FFF2CC", "EC": "FCE4D6", "PA": "EDEDED", "TL": "D9E1F2"}
    wb = Workbook()

    # Sheet 1: one row per person
    ws = wb.active
    ws.title = "CIBIL Row"
    for c, k in enumerate(cols, start=1):
        seg, inst, tag = k
        g = ws.cell(row=1, column=c, value=f"{SEG_NAMES[seg]} ({seg} {inst})")
        g.font = Font(name=F, bold=True)
        g.fill = PatternFill("solid", fgColor=seg_fill[seg])
        h = ws.cell(row=2, column=c, value=f"{tag} - {names[k]}")
        h.font = Font(name=F, bold=True, color="FFFFFF")
        h.fill = PatternFill("solid", fgColor="1F4E78")
        h.alignment = Alignment(wrap_text=True, vertical="center")
        for cell in (g, h):
            cell.border = box
        width = len(h.value)
        for r, rec in enumerate(parsed, start=3):
            v = rec.get(k, ("", ""))[1]
            cell = ws.cell(row=r, column=c, value=v)
            cell.number_format = "@"  # keep leading zeros: 06061992, 000, 01
            cell.font = Font(name=F)
            cell.border = box
            width = max(width, len(v))
        ws.column_dimensions[get_column_letter(c)].width = min(max(width, 8) + 2, 45)
    # merge the segment-group header across each segment instance
    start = 1
    for c in range(2, len(cols) + 2):
        if c > len(cols) or cols[c - 1][:2] != cols[start - 1][:2]:
            if c - 1 > start:
                ws.merge_cells(start_row=1, start_column=start, end_row=1, end_column=c - 1)
            start = c
    ws.row_dimensions[2].height = 45
    ws.freeze_panes = "B3"

    # Sheet 2: vertical breakdown with meanings
    wd = wb.create_sheet("Field Breakdown")
    hdr = ["Loan No", "Segment", "Tag", "Field", "Length", "Reported Value", "Meaning"]
    for c, t in enumerate(hdr, start=1):
        cell = wd.cell(row=1, column=c, value=t)
        cell.font = Font(name=F, bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="1F4E78")
        cell.border = box
    r = 2
    for rec in parsed:
        loan = next((v for (s, _, t), (_, v) in rec.items() if s == "TL" and t == "03"), "")
        for k in cols:
            if k not in rec:
                continue
            seg, inst, tag = k
            nm, v = rec[k]
            vals = [loan, f"{SEG_NAMES[seg]} ({seg} {inst})", tag, nm, len(v), v, meaning(seg, tag, v)]
            for c, v2 in enumerate(vals, start=1):
                cell = wd.cell(row=r, column=c, value=v2)
                cell.font = Font(name=F)
                cell.border = box
                if c in (3, 6):
                    cell.number_format = "@"
                cell.fill = PatternFill("solid", fgColor=seg_fill[seg])
            r += 1
    for c, w in enumerate([22, 24, 6, 28, 8, 42, 30], start=1):
        wd.column_dimensions[get_column_letter(c)].width = w
    wd.freeze_panes = "A2"

    # Sheet 3: exact bureau text
    wr = wb.create_sheet("Raw TUDF")
    for i, line in enumerate([header_line] + records + ["TRLR"], start=1):
        cell = wr.cell(row=i, column=1, value=line)
        cell.font = Font(name="Consolas")
        cell.number_format = "@"
    wr.column_dimensions["A"].width = 160
    wr.cell(row=len(records) + 3, column=1,
            value="Row 1 = header (146 bytes), then one record per person, last row = TRLR. "
                  "Each field = 2-char tag + 2-digit length + value.").font = Font(name=F, italic=True)

    wb.save(path)
    hide_text_number_warnings(path)


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--asof", required=True, help="reporting date DDMMYYYY, e.g. 30112026")
    ap.add_argument("--cycle", default="ME", choices=["DL", "W1", "W2", "W3", "ME", "DC", "AH", "RR"])
    ap.add_argument("--loans", help="comma-separated loan numbers (test mode)")
    ap.add_argument("--initial-load", action="store_true", help="include loans closed before this month")
    ap.add_argument("--excel", action="store_true", help="also write one-row-per-person Excel (auto with --loans)")
    args = ap.parse_args()

    asof = datetime.strptime(args.asof, "%d%m%Y").date()
    if asof >= date.today():
        sys.exit("as-of date must be before today (spec: latest Date Reported is yesterday)")
    if (date.today() - asof).days > 365 and args.cycle not in ("DC", "RR"):
        sys.exit("as-of date older than 1 year is rejected by CICs (use --cycle DC for corrections)")
    mc = CONFIG["member_code"]
    if len(mc) != 10 or not CONFIG["header_user_id"].startswith(mc):
        sys.exit("CONFIG: member_code must be exactly 10 chars and match header_user_id")
    month_start = asof.replace(day=1)

    disb, addr, coll = load_data()
    disb["_d"] = disb["Disbursal Date"].map(parse_date)
    book = disb[disb["_d"].notna() & (disb["_d"] <= asof)]
    if args.loans:
        wanted = [x.strip() for x in args.loans.split(",")]
        book = book[book["Loan No"].isin(wanted)]
        missing = set(wanted) - set(book["Loan No"])
        if missing:
            print(f"not found / disbursed after as-of: {sorted(missing)}")

    addr_by, coll_by = {}, {}
    for a in addr.to_dict("records"):
        addr_by.setdefault(a["Loan No"], []).append(a)
    for ln, d, amt, s in coll[["Loan No", "date", "amount", "status"]].itertuples(index=False, name=None):
        coll_by.setdefault(ln, []).append((d, amt, s))

    # closures already reported in an earlier cycle are left out (team practice: ME carries only post-W3 closures)
    cutoff = prev_cut(asof) if CONFIG["weekly_cuts"] else month_start - timedelta(days=1)
    print(f"closures reported: after {cutoff:%d-%m-%Y} (previous cut)")
    records, mapped, issues, report_rows, template_rows = [], [], [], [], []
    skipped_closed = 0
    for row in book.to_dict("records"):
        ln = row["Loan No"]
        rec, m, iss = build_record(row, addr_by.get(ln, []), coll_by.get(ln, []), asof)
        export, trow = m.pop("_export"), m.pop("_template")
        if m["Date Closed"] and m["Date Closed"] <= cutoff and not args.initial_load and not args.loans:
            skipped_closed += 1
            continue
        mapped.append(m)
        issues += [{"Loan No": ln, "Severity": s, "Issue": msg} for s, msg in iss]
        if rec:
            assert "".join(v for *_, v in decode(rec)[-1:]) == "ES02**"  # round-trip parse
            records.append(rec)
            report_rows.append(export)
            template_rows.append(trow)

    out_dir = ROOT / "outputs"
    out_dir.mkdir(exist_ok=True)
    now = datetime.now()
    tpl = ROOT / CONFIG["cibil_template"]
    try:
        from cibil_template import write_cibil_template
    except ImportError:
        write_cibil_template = None
    if write_cibil_template and tpl.exists():
        suffix = "_SAMPLE" if args.loans else ""   # never mistake a test file for the real upload
        name = f"Consumer_{args.cycle}_{asof:%d%m%Y}_{CONFIG['member_code']}_{CONFIG['brand_suffix']}{suffix}.xlsx"
        cx = writable(out_dir / name, now)
        write_cibil_template(tpl, cx, {"member_id": CONFIG["header_user_id"], "short_name": CONFIG["member_short_name"],
                                       "cycle": args.cycle, "date_reported": ddmmyyyy(asof)}, template_rows)
        print(f"-> {cx}   (official CIBIL template, {len(template_rows)} rows)")
    else:
        print("(official template writer not available - skipped)")
    report_x = writable(out_dir / f"{CONFIG['report_prefix']}_CIBIL_Report_{asof:%Y-%m-%d}.xlsx", now)
    write_report_excel(report_rows, report_x)
    print(f"-> {report_x}")
    txt = out_dir / f"{CONFIG['header_user_id']}-{now:%d%m%Y}-{now:%H%M%S}.txt"
    sep = "\n" if CONFIG["newline_between_records"] else ""
    body = sep.join([header(asof, args.cycle)] + records + ["TRLR"])
    txt.write_bytes(body.encode("ascii"))

    mdf, idf = pd.DataFrame(mapped), pd.DataFrame(issues, columns=["Loan No", "Severity", "Issue"])
    summary = pd.DataFrame([
        ("As-of date", asof), ("Cycle", args.cycle), ("Loans in scope", len(mapped)),
        ("Records written", len(records)),
        ("Rejected (not written)", len(mapped) - len(records)),
        ("Skipped - closed before month", skipped_closed),
        ("Open", int((mdf["Date Closed"].isna()).sum()) if len(mdf) else 0),
        ("Open & overdue (DPD>0)", int((mdf["DPD"] > 0).sum()) if len(mdf) else 0),
        ("Total current balance", int(mdf["Current Balance"].sum()) if len(mdf) else 0),
        ("Output file", txt.name),
    ], columns=["Metric", "Value"])
    if (args.loans or args.excel) and records:
        loan_tag = (next(v for s, t, _, v in decode(records[0]) if s == "TL" and t == "03")
                    if len(records) == 1 else "rows")
        rows_x = writable(out_dir / f"CIBIL_{loan_tag}_{asof:%d%m%Y}.xlsx", now)
        write_rows_excel(records, rows_x, header(asof, args.cycle))
        print(f"-> {rows_x}")

    xlsx = writable(out_dir / f"cibil_check_{asof:%d%m%Y}.xlsx", now)
    with pd.ExcelWriter(xlsx) as w:
        summary.to_excel(w, sheet_name="Summary", index=False)
        mdf.to_excel(w, sheet_name="Mapped", index=False)
        idf.to_excel(w, sheet_name="Issues", index=False)

    print(summary.to_string(index=False))
    if args.loans:
        for rec in records:
            print("\nRAW RECORD:\n" + rec)
            print("\nDECODED:")
            for seg, tag, nm, val in decode(rec):
                print(f"  {seg:<3}{tag:<3}{nm:<28}{val}")
        if len(idf):
            print("\nISSUES:\n" + idf.to_string(index=False))
    print(f"\n-> {txt}\n-> {xlsx}")


if __name__ == "__main__":
    main()
