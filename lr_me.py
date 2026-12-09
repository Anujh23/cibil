"""
Lending Rupee (LR) month-end CIBIL file builder.

Takes the last uploaded file (e.g. Consumer_W3_23112026_NB37940001_CPLR.xlsx), keeps only LR loans
("LDR..." account numbers), carries forward the ones still open, rolls them forward to the reporting
date with the collection data, adds loans disbursed after the last file, and writes the official
TransUnion CIBIL template (member / short name taken from the previous file).

Usage:
  python lr_me.py --asof 30112026 --prev Consumer_W3_23112026_NB37940001_CPLR.xlsx
  python lr_me.py --asof 30112026 --prev ... --loans LDR1,LDR2      # sample (file gets _SAMPLE suffix)
"""
import argparse
import re

from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pandas as pd

from cibil import (CLOSING_STATUSES as CWL_CLOSING, GENDER, PIN_PREFIX, clean_name, ddmmyyyy, dec, half_up, latest, norm_state,
                   parse_date, printable, to_int, valid_email, valid_mobile, valid_pan, writable)
from cibil_template import write_cibil_template

ROOT = Path(__file__).parent
ACC = "Curr/New Account No"
# LR also has "Settled To Closed" (settled account later paid in full) -> a closure, NOT a settlement (03)
CLOSING_STATUSES = CWL_CLOSING | {"settled to closed"}

LR = {
    "prefix": "LDR",                       # LR account numbers in the shared CP+LR upload
    "brand_suffix": "LR",                  # output: Consumer_<cycle>_<DDMMYYYY>_<member>_LR.xlsx
    "disbursal_glob": "LR_inputs/Lending Rupee_Disbursed_Reporting_Data*.xlsx",
    "collection_glob": "LR_inputs/Lending Rupee_Collection_Reporting_Data*.xlsx",
    "report_glob": "LR_inputs/Lending Rupee_CIBIL_Report*.xlsx",
    "penal_rate_per_day": Decimal("1.25"),  # % of loan amount per day past due (confirm vs W3 - see notes)
    "account_type": "69",
    "report_ckyc": True,                   # team fills CKYC from disbursal 'Ckyc Number'
    # sheet says Closed/Preclose/Settlement but the closing payment is dated after the reporting date:
    # 'open' = closing payment not received by the reporting date -> loan shown open (Anuj 2026-12-02, final);
    # 'close_on_asof' = follow the sheet and close it on the reporting date
    "sheet_closed_after_asof": "open",
    # Anuj 2026-12-04: 2-3 day cooling period -> if the sheet says Closed and the loan is already past due
    # (penalty running) on the reporting date, report it CLOSED (Date Closed = reporting date), not overdue
    # Anuj 2026-12-04: full repayment received by the reporting date + only a small late penalty left with
    # DPD <= this -> report CLOSED on the day the full repayment came in (penalty treated as waived)
    "small_penalty_close_dpd": 3,
    "cooling_close_overdue": False,     # reverted same day - Anuj: closed only if paid by reporting date
}


# ---------------------------------------------------------------- loading
def read_x(glob):
    f = latest(glob)
    df = pd.read_excel(f, dtype=str).fillna("")
    df.columns = [c.strip() for c in df.columns]
    df["Loan No"] = df["Loan No"].str.strip()
    print(f"  {f.name}: {len(df)} rows")
    return df


def load(prev_path):
    print("inputs:")
    disb = read_x(LR["disbursal_glob"])
    coll = read_x(LR["collection_glob"])
    rep = read_x(LR["report_glob"])
    coll["date"] = coll["Collected Date"].map(parse_date)
    coll["amount"] = coll["Collected Amount"].map(dec)
    coll["status"] = coll["Status"].str.strip().str.lower()

    prev = pd.read_excel(prev_path, sheet_name="Data Submission Form", header=9, dtype=str)
    prev.columns = [str(c) for c in prev.columns]
    prev = prev[prev[ACC].fillna("").str.strip().str.startswith(LR["prefix"])].copy()
    prev[ACC] = prev[ACC].str.strip()
    print(f"  {Path(prev_path).name}: {len(prev)} {LR['prefix']} rows carried as last upload")
    return disb, coll, rep, prev


def prev_header(prev_path):
    import openpyxl
    ws = openpyxl.load_workbook(prev_path, read_only=True)["Data Submission Form"]
    row6 = [c.value for c in next(ws.iter_rows(min_row=6, max_row=6))]
    return {"member_id": str(row6[0]).strip(), "short_name": str(row6[1]).strip(),
            "cycle": str(row6[2]).strip(), "date_reported": str(row6[3]).strip().zfill(8)}


# ---------------------------------------------------------------- per-loan economics
def economics(ln, d_row, c_rows, p_row):
    """Loan amount, per-day ROI %, tenure days, repay date, repayment amount (exact) with source fallbacks:
    disbursal file -> collection rows -> last upload (W3)."""
    if d_row is not None:
        P = to_int(d_row["Loan Amount"])
        roi_pct = dec(d_row["ROI"]) * 100 if dec(d_row["ROI"]) < 1 else dec(d_row["ROI"])
        tenure = to_int(d_row["Tenure"])
        repay = parse_date(d_row["Repay Date"])
        R = dec(d_row["Repayment Amount"]) if d_row["Repayment Amount"] else P * (1 + roi_pct / 100 * tenure)
        return P, roi_pct, tenure, repay, R, "disbursal"
    if c_rows:
        c0 = c_rows[0]
        P = to_int(c0["Approval Amount"])
        R = dec(c0["Repayment Amount"])
        repay = parse_date(c0["Repay Date"])
        roi_pct = dec(p_row["Rate of Interest"]) if p_row is not None and p_row["Rate of Interest"] else Decimal(0)
        tenure = to_int(p_row["RepaymentTenure"]) if p_row is not None else 0
        return P, roi_pct, tenure, repay, R, "collections"
    # nothing but last upload: derive repay date from its DPD, repayment from ROI x tenure
    P = to_int(p_row["High Credit/Sanctioned Amt"])
    roi_pct = dec(p_row["Rate of Interest"] or 0)
    tenure = to_int(p_row["RepaymentTenure"])
    opened = parse_date(_ddmm_to_iso(p_row["Date Opened/Disbursed"]))
    repay = opened + timedelta(days=tenure) if opened else None
    R = P * (1 + roi_pct / 100 * tenure)
    return P, roi_pct, tenure, repay, R, "last upload"


def _ddmm_to_iso(v):
    v = str(v or "").strip().split(".")[0].zfill(8)
    return f"{v[4:]}-{v[2:4]}-{v[:2]}" if v.isdigit() and len(v) == 8 else ""


def roll_forward(ln, d_row, c_rows, p_row, asof, prev_date=None):
    """State of the loan on `asof`: status, closed date, balance, overdue, DPD, settlement amounts."""
    P, roi_pct, tenure, repay, R_x, src = economics(ln, d_row, c_rows, p_row)
    if src == "last upload" and p_row is not None and p_row.get("Amt Overdue") and prev_date:
        # loan in none of the input files: continue from last upload's own overdue so the month-end value is
        # exactly W3 + 1.25% x HC x extra days (repayment can't be rebuilt exactly from W3's rounded ROI)
        # Prefer exact R = HC x (1 + ROI x tenure) (can end in .50, e.g. 27184.50) when it
        # reproduces W3's overdue; otherwise rebuild R from W3's half-up-rounded overdue (floor, whole rupees)
        pen_prev = P * LR["penal_rate_per_day"] / 100 * max((prev_date - repay).days, 0)
        if half_up(R_x + pen_prev) != half_up(dec(p_row["Amt Overdue"])):
            R_x = Decimal(int(dec(p_row["Amt Overdue"]) - pen_prev))
    c = sorted([(r["date"], r["amount"], r["status"]) for r in c_rows if r["date"] and r["date"] <= asof],
               key=lambda x: x[0])
    paid_x = sum((a for _, a, _ in c), Decimal(0))
    closing = [x for x in c if x[2] in CLOSING_STATUSES]
    rate = LR["penal_rate_per_day"] / 100
    notes = []

    def penal_until(dd):
        return P * rate * max((dd - repay).days, 0) if repay and dd else Decimal(0)

    # status: disbursal sheet first (user rule), else collections
    sheet = (d_row["Status"].strip() if d_row is not None else "")
    if not sheet and closing:
        kind = "SETTLED (03)" if any(x[2] == "settlement" for x in closing) else "closed"
        notes.append(f"not in disbursal sheet - {kind} taken from collections; confirm with full disbursal export")
    later_close = None
    if sheet:
        if sheet.lower() in CLOSING_STATUSES and not closing:
            in_penalty = bool(repay and asof > repay)
            cooling = LR["cooling_close_overdue"] and in_penalty
            if LR["sheet_closed_after_asof"] == "close_on_asof" or cooling:
                # Anuj: sheet says closed. Either 'close_on_asof' for all, or (cooling period rule) only the ones
                # already past due / carrying penalty. Closing payment is dated after the reporting date and CIBIL
                # rejects Date Closed > Date Reported (p.34) -> close ON the reporting date.
                later = sorted(r["date"] for r in c_rows
                               if r["date"] and r["date"] > asof and r["status"] in CLOSING_STATUSES)
                later_close = later[0] if later else None
                closing = [(asof, Decimal(0), sheet.lower())]
                why = "cooling period: sheet closed, penalty running" if cooling else f"sheet '{sheet}'"
                notes.append(f"{why} - reported closed on {asof:%d-%m-%Y} (actual closing payment "
                             f"{later_close or 'not in collections'} is after the reporting date)")
            else:
                notes.append(f"sheet '{sheet}' but no closing payment by reporting date - reported open")
        if sheet.lower() not in CLOSING_STATUSES and closing:
            notes.append(f"collections closed {max(x[0] for x in closing)} but sheet '{sheet}' - reported open")
            closing = []
    # Anuj 2026-12-04: customer paid the FULL repayment by the reporting date and only the late penalty is left
    # (e.g. 550 = 1.25% x 2 days). If that penalty was waived off (Wave Off on any collection row - waivers are
    # booked on the closing row, sometimes processed after the reporting date) -> closed on the last payment
    # date. No waiver -> open, penalty shown as overdue.
    if not closing and repay and asof > repay and c and paid_x >= R_x:
        waived = sum((dec(r.get("Wave Off") or 0) for r in c_rows), Decimal(0))
        left = half_up(R_x + penal_until(asof) - paid_x)
        dpd_now = (asof - repay).days
        run, full_day = Decimal(0), c[-1][0]           # day the cumulative payments reached the full repayment
        for d_, a_, _ in c:
            run += a_
            if run >= R_x:
                full_day = d_
                break
        if waived > 0:
            closing = [(c[-1][0], Decimal(0), "closed")]
            notes.append(f"full repayment paid by {c[-1][0]}, penalty {left} waived off ({waived}) - reported closed")
        elif dpd_now <= LR["small_penalty_close_dpd"]:
            # Anuj 2026-12-04 (auto rule): full repayment in by the reporting date, only a small penalty from a
            # 1-3 day delay left -> closed on the day the full repayment came in
            closing = [(full_day, Decimal(0), "closed")]
            c = [x for x in c if x[0] <= full_day]       # Date Closed / Last Payment = that day
            notes.append(f"full repayment paid {full_day}, only small penalty {left} left (DPD {dpd_now} <= "
                         f"{LR['small_penalty_close_dpd']}) - reported closed (penalty treated as waived)")
        else:
            notes.append(f"full repayment paid by reporting date, only penalty {left} left, no waive-off recorded "
                         f"- reported open (closes once the waiver is booked)")
    st = {"P": P, "R": half_up(R_x), "roi_pct": roi_pct, "tenure": tenure, "repay": repay, "src": src,
          "paid": half_up(paid_x), "last_pay": c[-1][0] if c else None, "closed": None, "settled": False,
          "balance": P, "overdue": 0, "dpd": 0, "wo_total": 0, "wo_principal": 0, "settle_amt": 0, "notes": notes}
    if closing:
        # team (W3, 54/54): Date Closed = latest payment of any kind on/before the report date
        st["closed"] = max([x[0] for x in closing] + ([st["last_pay"]] if st["last_pay"] else []))
        st["settled"] = (sheet.lower() == "settlement") if sheet else any(x[2] == "settlement" for x in closing)
        st["balance"] = 0
        if st["settled"]:
            # settled after the reporting date (sheet rule above): count payments up to the real settlement day
            pay_x = paid_x if not later_close else sum(
                (r["amount"] for r in c_rows if r["date"] and r["date"] <= later_close), Decimal(0))
            close_d = later_close or st["closed"]
            R_close = R_x
            if repay and tenure and close_d < repay:   # settled before due date: interest only up to that day
                R_close = P * (1 + roi_pct / 100 * max(tenure - (repay - close_d).days, 0))  # (team ME, 2/2)
            st["wo_total"] = max(half_up(R_close + penal_until(close_d) - pay_x), 0)
            st["wo_principal"] = min(max(P - half_up(pay_x), 0), st["wo_total"])
            st["settle_amt"] = half_up(pay_x)
            if st["wo_total"] <= 0 or st["settle_amt"] <= 0:
                st["settled"] = False
        return st
    if repay and asof > repay:
        out = max(half_up(R_x + penal_until(asof) - paid_x), 0)
        st["overdue"], st["dpd"] = out, (min((asof - repay).days, 900) if out > 0 else 0)
    return st


# ---------------------------------------------------------------- rows
def valid_ckyc(v):
    """CKYC is a 14-digit number; masked ones like XXXXXXXXXX0901 are not reportable."""
    d = re.sub(r"\D", "", str(v or ""))
    return d if len(d) == 14 and "X" not in str(v).upper() else ""


def lr_name(raw):
    """Team style for new loans (W3 196/198, team ME 30-11 all rule-based cases): title case, every
    single-letter initial dropped (RAVI K S -> Ravi, A R SHARMA -> Sharma)."""
    return " ".join(t for t in clean_name(raw, upper=False).title().split() if len(t) > 1)


def new_row(d_row, rep_rows, member, short):
    """Static columns for a loan that was not in the last upload (built like cibil.py does)."""
    r, issues = {}, []
    # team style (W3, 196/198): title case, single-letter initials dropped
    name = lr_name(d_row["Name"])
    dob = parse_date(d_row["DOB"])
    g = GENDER.get(d_row["Gender"].strip().lower())
    pan = d_row["Pancard"].strip().upper()
    mob = valid_mobile(d_row["Mobile"])
    r.update({"Consumer Name": name, "Date of Birth": ddmmyyyy(dob) if dob else None, "Gender": int(g) if g else None,
              "Income Tax ID Number": pan if valid_pan(pan) else None, "Telephone No.Mobile": int(mob) if mob else None,
              "Email ID 1": d_row["Email"].strip() if valid_email(d_row["Email"]) else None})  # team keeps case
    if not dob:
        issues.append("REJECT: DOB missing/invalid")
    if not g:
        issues.append("REJECT: gender missing")
    if not (valid_pan(pan) or mob):
        issues.append("REJECT: no valid PAN or mobile")
    # CIBIL Report can hold 2+ address rows per loan (and blank rows). Like the team: first Verified row,
    # but skip junk (no words / under 10 chars, e.g. just a PIN code)
    cands = []
    for i, a in enumerate(rep_rows):
        if not str(a.get("Address", "")).strip():
            continue
        text = re.sub(r"^\s*(HOME|OFFICE|CURRENT|PERMANENT|RESIDENCE)(\s+ADDRESS)?\s*[:\-]+\s*", "",
                      printable(a["Address"]), flags=re.I)
        # team style (W3, 183/198): report Address only (no city appended), special chars -> spaces
        text = re.sub(r"\s+", " ", re.sub(r"[^A-Za-z0-9 ]", " ", text)).strip()
        stc = norm_state(a.get("State", "")) or norm_state(d_row.get("State", ""))
        pin = re.sub(r"\D", "", str(a.get("Pincode", "")).split(".")[0])
        if stc and len(pin) == 6 and PIN_PREFIX[stc][0] <= int(pin[:2]) <= PIN_PREFIX[stc][1] and len(text) >= 3:
            verified = str(a.get("Address Status", "")).strip().lower() == "verified"
            real = bool(re.search(r"[A-Za-z]{2,}", text)) and len(text) >= 10
            cands.append(((verified, real, -i), (text, stc, pin)))
    addr = max(cands, key=lambda c: c[0])[1] if cands else None
    if addr:
        r.update({"Address Line 1": addr[0], "State Code 1": addr[1], "PIN Code 1": int(addr[2]),
                  "Address Category 1": "04"})
        if len(addr[0]) < 10:
            issues.append(f"WARN: address only {len(addr[0])} chars - CIBIL may not match it, get full address")
    else:
        issues.append("REJECT: no valid address (CIBIL Report)")
    ck = valid_ckyc(d_row.get("Ckyc Number", ""))
    if ck and LR.get("report_ckyc"):
        r["CKYC"] = ck
    r.update({"Current/New Member Code": member, "Current/New Member Short Name": short,
              "Curr/New Account No": d_row["Loan No"], "Account Type": LR["account_type"], "Ownership Indicator": "1"})
    return r, issues


def apply_state(r, st, d_row, asof):
    """Dynamic columns (team style) from the rolled-forward state."""
    over = st["dpd"] > 0
    disb_date = parse_date(d_row["Disbursal Date"]) if d_row is not None else None
    if disb_date:
        r["Date Opened/Disbursed"] = ddmmyyyy(disb_date)
    r.update({
        "Date of Last Payment": ddmmyyyy(st["last_pay"]) if st["last_pay"] else None,
        "Date Closed": ddmmyyyy(st["closed"]) if st["closed"] else None,
        "Date Reported": ddmmyyyy(asof),
        "High Credit/Sanctioned Amt": st["P"], "Current  Balance": st["balance"],
        "Amt Overdue": st["overdue"] if over else None, "No of Days Past Due": st["dpd"] if over else None,
        "Asset Classification": None if over else "01",
        "Credit Facility Status": "03" if st["settled"] else None,
        "Written- off Amount (Total) ": st["wo_total"] if st["settled"] else None,
        "Written- off Principal Amount": st["wo_principal"] if st["settled"] else None,
        "Settlement Amt": st["settle_amt"] if st["settled"] else None,
        "Rate of Interest": f"{st['roi_pct']:.2f}", "RepaymentTenure": st["tenure"],
    })
    return r


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--asof", required=True)
    ap.add_argument("--prev", required=True, help="last uploaded CIBIL template (CP+LR)")
    ap.add_argument("--cycle", default="ME")
    ap.add_argument("--loans")
    args = ap.parse_args()
    asof = datetime.strptime(args.asof, "%d%m%Y").date()
    prev_path = ROOT / args.prev
    hdr = prev_header(prev_path)
    prev_date = datetime.strptime(hdr["date_reported"], "%d%m%Y").date()
    disb, coll, rep, prev = load(prev_path)

    d_by = {r["Loan No"]: r for r in disb.to_dict("records")}
    c_by, r_by = {}, {}
    for r in coll.to_dict("records"):
        c_by.setdefault(r["Loan No"], []).append(r)
    for r in rep.to_dict("records"):
        r_by.setdefault(r["Loan No"], []).append(r)
    p_by = {r[ACC]: {k: ("" if pd.isna(v) else v) for k, v in r.items()} for r in prev.to_dict("records")}

    rows, log = [], []
    # 1) carry forward: open in last upload
    for ln, p in p_by.items():
        if p["Date Closed"]:
            continue                                   # closed & reported last time -> not repeated
        st = roll_forward(ln, d_by.get(ln), c_by.get(ln, []), p, asof, prev_date)
        r = {k: (v if v != "" else None) for k, v in p.items() if not k.startswith("Unnamed")}
        if not r.get("CKYC") and ln in d_by and LR.get("report_ckyc"):   # team fills missing CKYC from sheet
            r["CKYC"] = valid_ckyc(d_by[ln].get("Ckyc Number", "")) or None
        rows.append(apply_state(r, st, d_by.get(ln), asof))
        log += [(ln, "carried", n) for n in st["notes"]]
    # 2) loans not in the last upload, disbursed on/before as-of
    for ln, d in d_by.items():
        dd = parse_date(d["Disbursal Date"])
        if ln in p_by or not dd or dd > asof:
            continue
        st = roll_forward(ln, d, c_by.get(ln, []), None, asof)
        if dd <= prev_date:
            # older than last upload but not in it: closed & reported in an earlier weekly file -> skip;
            # still open, or closed after the last cut -> it was missed, report it now
            if st["closed"] and st["closed"] <= prev_date:
                continue
            st["notes"].append(f"disbursed {dd} but missing from last upload - added now")
        r, issues = new_row(d, r_by.get(ln, []), hdr["member_id"], hdr["short_name"])
        log += [(ln, "new", i) for i in issues + st["notes"]]
        if any(i.startswith("REJECT") for i in issues):
            continue
        rows.append(apply_state(r, st, d, asof))

    if args.loans:
        keep = {x.strip() for x in args.loans.split(",")}
        rows = [r for r in rows if r["Curr/New Account No"] in keep]
    out_dir = ROOT / "outputs"
    out_dir.mkdir(exist_ok=True)
    now = datetime.now()
    sfx = "_SAMPLE" if args.loans else ""
    out = writable(out_dir / f"Consumer_{args.cycle}_{asof:%d%m%Y}_{hdr['member_id']}_{LR['brand_suffix']}{sfx}.xlsx", now)
    write_cibil_template(prev_path, out, {"member_id": hdr["member_id"], "short_name": hdr["short_name"],
                                          "cycle": args.cycle, "date_reported": ddmmyyyy(asof)}, rows)
    lg = pd.DataFrame(log, columns=["Loan No", "Group", "Note"])
    lx = writable(out_dir / f"LR_check_{asof:%d%m%Y}.xlsx", now)
    lg.to_excel(lx, index=False)
    n_closed = sum(1 for r in rows if r.get("Date Closed"))
    print(f"rows written: {len(rows)} (open {len(rows) - n_closed}, closed {n_closed}) | notes: {len(lg)}")
    print(f"-> {out}\n-> {lx}")


if __name__ == "__main__":
    main()
