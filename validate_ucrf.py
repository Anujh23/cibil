"""
Validator for UCRF Consumer v3.74 files (spec: c95dc0478b1e70dbde053fee830b2097.pdf).

Reads a generated TUDF .txt the way a CIC would and checks every segment / field against the
spec rules (page numbers quoted), then cross-checks the 41-column Excel against the .txt.
It does not use cibil.py's builder logic - only the Appendix B/C tables (audited vs the PDF).

Usage:
  python validate_ucrf.py                      # newest outputs/*.txt + newest CWL_CIBIL_Report*.xlsx
  python validate_ucrf.py path.txt --excel path.xlsx
"""
import argparse
import itertools
import re
from datetime import date, datetime
from pathlib import Path

import pandas as pd

from cibil import PIN_PREFIX  # Appendix C min/max PIN prefix per state code

ROOT = Path(__file__).parent
VALID_STATES = set(PIN_PREFIX) | {"77"}                                   # App B (p.53)
ACCOUNT_TYPES = ({f"{i:02d}" for i in range(0, 18)} | {"21"} | {f"{i}" for i in range(23, 48)}
                 | {f"{i}" for i in range(50, 60)} | {"61", "69", "70", "71"})  # App D (p.56-58)
CARD_TYPES = {"10", "16", "31", "35"}
NAME_DISALLOWED = set("~!#$%^&*=|?+,@")                                  # App A (p.52)
RELATION = {"S/O", "S\\O", "D/O", "D\\O", "W/O", "W\\O", "H/O", "H\\O"}
MAXLEN = {  # (segment, tag): (max length, fixed?)
    **{("PN", f"{i:02d}"): (26, False) for i in range(1, 6)}, ("PN", "07"): (8, True), ("PN", "08"): (1, True),
    ("ID", "01"): (2, True), ("ID", "02"): (30, False), ("ID", "03"): (8, True), ("ID", "04"): (8, True),
    ("PT", "01"): (20, False), ("PT", "02"): (10, False), ("PT", "03"): (2, True), ("EC", "01"): (70, False),
    **{("PA", f"{i:02d}"): (40, False) for i in range(1, 6)}, ("PA", "06"): (2, True), ("PA", "07"): (7, False),
    ("PA", "08"): (2, True), ("PA", "09"): (2, True),
    ("TL", "01"): (10, True), ("TL", "02"): (16, False), ("TL", "03"): (25, False), ("TL", "04"): (2, True),
    ("TL", "05"): (1, True), **{("TL", t): (8, True) for t in ("08", "09", "10", "11")},
    **{("TL", t): (20, False) for t in ("12", "13", "14", "34", "36", "37", "40", "41", "42", "43", "45", "47")},
    ("TL", "15"): (3, False), ("TL", "16"): (10, True), ("TL", "17"): (16, False), ("TL", "18"): (25, False),
    ("TL", "19"): (2, True), ("TL", "20"): (1, True), ("TL", "21"): (2, True), ("TL", "22"): (2, True),
    ("TL", "26"): (2, True), ("TL", "35"): (2, True), ("TL", "38"): (8, False), ("TL", "39"): (3, False),
    ("TL", "44"): (2, True), ("TL", "46"): (2, True), ("TL", "48"): (1, True), ("TL", "49"): (1, True),
}
NUMERIC = ({("PN", "07"), ("PN", "08"), ("ID", "01"), ("ID", "03"), ("ID", "04"), ("PA", "06"), ("PA", "08"),
            ("PA", "09"), ("PT", "03")} | {("TL", t) for t in ("04", "05", "08", "09", "10", "11", "12", "14", "15",
            "19", "20", "21", "22", "26", "34", "35", "36", "37", "39", "40", "41", "42", "43", "44", "45", "46", "47")})
SEG_MAX_BYTES = {"PN": 174, "ID": 71, "PT": 51, "EC": 81, "PA": 256, "TL": 564}           # p.9
SEG_ORDER = ["PN", "ID", "PT", "EC", "PA", "TL", "TH"]
SEG_PREFIX = {"PN": "N", "ID": "I", "PT": "T", "EC": "C", "PA": "A", "TH": "H"}
SEG_MAX_COUNT = {"PN": 1, "ID": 8, "PT": 10, "EC": 10, "PA": 5, "TL": 1, "TH": 47}


class Checker:
    """keep_pass=False: only count passed checks (the app needs the counts + the non-passed rows; keeping every
    PASS row cost ~300 MB for a 4,600-loan file)."""
    def __init__(self, keep_pass: bool = True):
        self.rows = []
        self.keep_pass = keep_pass
        self.n_checks = 0
        self.n_passed = 0

    def check(self, ok, loan, seg, tag, field, value, rule, page, severity="REJECT"):
        self.n_checks += 1
        if ok:
            self.n_passed += 1
            if not self.keep_pass:
                return ok
        self.rows.append({"Loan": loan, "Segment": seg, "Tag": tag, "Field": field, "Value": value,
                          "Rule": rule, "Spec page": page,
                          "Result": "PASS" if ok else ("FAIL" if severity == "REJECT" else severity)})
        return ok


def ddmmyyyy(v):
    try:
        d = datetime.strptime(v, "%d%m%Y").date()
        return d if date(1900, 1, 1) < d <= date.today() else None
    except (TypeError, ValueError):
        return None


def parse_record(rec):
    """-> list of segments: (segment tag, instance, [(field tag, value), ...], raw bytes)"""
    segs, i = [], 0
    while i < len(rec):
        if rec.startswith("ES02**", i):
            segs.append(("ES", "", [], "ES02**"))
            i += 6
            continue
        tag, ln = rec[i:i + 2], rec[i + 2:i + 4]
        if not ln.isdigit():
            raise ValueError(f"bad length at byte {i}: {rec[i:i + 10]!r}")
        val, n = rec[i + 4:i + 4 + int(ln)], 4 + int(ln)
        if tag.isalpha():
            segs.append([tag, val, [], rec[i:i + n]])
        else:
            segs[-1][2].append((tag, val))
            segs[-1][3] += rec[i:i + n]
        i += n
    return segs


_CHUNK = 1 << 20
_OK_BYTES = bytes(range(32, 127)) + b"\n\r"


def _body_chunks(path):
    """The file as text with CR/LF removed (= raw.decode('ascii', 'replace').replace('\r','').replace('\n','')),
    in pieces. ascii+replace maps each byte on its own, so chunking cannot change the text."""
    with open(path, "rb") as fh:
        while True:
            b = fh.read(_CHUNK)
            if not b:
                return
            yield b.decode("ascii", errors="replace").replace("\r", "").replace("\n", "")


def _scan(path):
    """Pass 1 (constant memory): printable / newline flags, first 146 body chars, body length, last 10 chars."""
    printable, newline = True, False
    with open(path, "rb") as fh:
        while True:
            b = fh.read(_CHUNK)
            if not b:
                break
            if printable and b.translate(None, _OK_BYTES):
                printable = False
            if not newline and b"\n" in b:
                newline = True
    head, n, last = "", 0, ""
    for t in _body_chunks(path):
        if len(head) < 146:
            head += t[:146 - len(head)]
        n += len(t)
        last = (last + t)[-10:]
    return printable, newline, head, n, last


def _records(path, start, length):
    """Records of body[start:start+length] split like re.findall(".*?ES02[*][*]", ...): each ends with ES02**;
    any remainder after the last ES02** is not a record (the framing check reports it)."""
    buf, skip, left = "", start, length
    for t in _body_chunks(path):
        if skip:
            if len(t) <= skip:
                skip -= len(t)
                continue
            t, skip = t[skip:], 0
        if left <= 0:
            break
        t = t[:left]
        left -= len(t)
        buf += t
        pos = 0
        while True:
            k = buf.find("ES02**", pos)
            if k < 0:
                break
            yield buf[pos:k + 6]
            pos = k + 6
        buf = buf[pos:]


def validate_txt(path, C, keep_parsed=None):
    """Streams the file twice (checks first, then record by record) instead of holding it in memory.
    keep_parsed: return {loan: segments} (needed by cross_check_excel). Default: only when the Checker keeps
    PASS rows (the CLI); the app's Checker(keep_pass=False) gets {} back and nothing is kept."""
    path = Path(path)
    if keep_parsed is None:
        keep_parsed = C.keep_pass
    printable, newline, hd, body_len, last10 = _scan(path)
    F = "FILE"
    C.check(re.fullmatch(r"[A-Za-z0-9_]+-\d{8}-\d{6}\.(txt|gpg)", path.name) is not None, F, "", "", "File name",
            path.name, "<MEMBER ID>-<DDMMYYYY>-<HHMMSS>.txt", "p.13")
    C.check(printable, F, "", "", "Characters", "",
            "only printable ASCII", "p.7")
    C.check(not newline, F, "", "", "Record separator", "newline after header/records",
            "spec defines no line breaks - confirm CIC accepts them on test upload", "p.10-11", "WARN")

    rest_len = max(0, body_len - 146)                 # rest = body[146:]
    rest_last = last10[-rest_len:] if rest_len else ""   # last (up to 10) chars of rest
    trlr_end = rest_last.endswith("TRLR")
    trlr_twice = rest_len >= 8 and rest_last[-8:-4] == "TRLR"     # rest[:-4].endswith("TRLR")
    C.check(trlr_end and not trlr_twice, F, "TRLR", "",
            "Trailer", rest_last[-4:], "exactly one TRLR, at the very end", "p.51")
    C.check(hd[0:4] in ("TUDF", "CONS"), F, "HD", "pos 1", "Segment Tag", hd[0:4], "TUDF or CONS", "p.14")
    C.check(hd[4:6] == "12", F, "HD", "pos 5", "Version", hd[4:6], "must be 12", "p.14")
    uid = hd[6:36].strip()
    C.check(bool(uid), F, "HD", "pos 7", "Member User ID", uid, "CIC-assigned member/processor ID", "p.14")
    C.check(uid != "MEMBERID01", F, "HD", "pos 7", "Member User ID", uid,
            "real CIC member ID (placeholder found)", "p.14")
    C.check(hd[52:54] in ("DL", "W1", "W2", "W3", "ME", "DC", "AH", "RR", "  "), F, "HD", "pos 53",
            "Reporting Cycle", hd[52:54], "DL/W1/W2/W3/ME/DC/AH/RR or spaces", "p.14")
    hdate = ddmmyyyy(hd[54:62])
    C.check(hdate is not None, F, "HD", "pos 55", "Date Reported & Certified", hd[54:62],
            "valid DDMMYYYY, not after today", "p.13, p.15")
    C.check(hd[92] in " " and hd[93:98] in ("00000", "     "), F, "HD", "pos 93-98", "Future use",
            hd[92:98], "space + zeros/spaces", "p.15")
    C.check(len(hd) == 146, F, "HD", "", "Header length", len(hd), "146 bytes", "p.14")

    rec_len = max(0, rest_len - 4)                    # rest[:-4]
    framed = rec_len == 0 or (rec_len >= 6 and rest_last[-10:-4] == "ES02**")
    C.check(framed, F, "", "", "Record framing", "",
            "every record ends with ES02** and nothing stray between records", "p.50")
    parsed = {}
    for rec in _records(path, 146, rec_len):
        segs = parse_record(rec)
        tl = dict(next((s[2] for s in segs if s[0] == "TL"), []))
        loan = tl.get("03", "?")
        if keep_parsed:
            parsed[loan] = segs
        validate_record(segs, loan, uid, hdate, C)
    return parsed


def validate_record(segs, loan, uid, hdate, C):
    names = [s[0] for s in segs]
    order_ok = [n for n in names if n != "ES"] == sorted([n for n in names if n != "ES"], key=SEG_ORDER.index)
    C.check(order_ok and names[-1] == "ES", loan, "", "", "Segment order", "-".join(names),
            "PN, ID, PT, EC, PA, TL, TH, ES", "p.10")
    for s in ("PN", "TL"):
        C.check(names.count(s) == 1, loan, s, "", f"{s} count", names.count(s), "exactly 1", "p.9")
    C.check(1 <= names.count("PA") <= 5, loan, "PA", "", "PA count", names.count("PA"), "1 to 5", "p.27")
    for s, mx in SEG_MAX_COUNT.items():
        insts = [x[1] for x in segs if x[0] == s]
        if s in SEG_PREFIX and insts:
            exp = [f"{SEG_PREFIX[s]}{i:02d}" for i in range(1, len(insts) + 1)]
            C.check(insts == exp and len(insts) <= mx, loan, s, "", "Segment numbering", ",".join(insts),
                    f"{exp[0]}, {SEG_PREFIX[s]}02 ... max {mx}", "p.16-45")
    C.check(any(x[0] == "TL" and x[1] == "T001" for x in segs), loan, "TL", "", "TL segment tag",
            "T001", "T001", "p.30")

    f = {}  # (seg, tag) -> value for first instance
    for seg, inst, fields, rawseg in segs:
        if seg == "ES":
            continue
        if seg in SEG_MAX_BYTES:
            C.check(len(rawseg) <= SEG_MAX_BYTES[seg], loan, seg, "", "Segment size", len(rawseg),
                    f"<= {SEG_MAX_BYTES[seg]} bytes", "p.9")
        tags = [t for t, _ in fields]
        C.check(tags == sorted(tags) and len(tags) == len(set(tags)), loan, seg, "", f"{seg} {inst} tag order",
                ",".join(tags), "field tags ascending, no repeats", "p.10")
        for t, v in fields:
            f.setdefault((seg, t), v)
            mx = MAXLEN.get((seg, t))
            if mx:
                ok = (len(v) == mx[0]) if mx[1] else (1 <= len(v) <= mx[0])
                C.check(ok, loan, seg, t, "length", v, f"{'exactly' if mx[1] else '1 to'} {mx[0]} chars", "p.16-44")
            if (seg, t) in NUMERIC:
                C.check(v.isdigit(), loan, seg, t, "numeric", v, "digits only", "p.7")
            if seg in ("PN", "PA", "TL", "EC", "PT", "ID"):
                C.check(all(32 <= ord(ch) <= 126 for ch in v), loan, seg, t, "printable", v, "ASCII 32-126", "p.7")

    # ---- PN (p.16-18, App A p.52)
    name = " ".join(v for (s, t), v in sorted(f.items()) if s == "PN" and t in ("01", "02", "03", "04", "05"))
    toks = name.split()
    has_id = any(s == "ID" for s, *_ in segs)
    has_pt = any(s == "PT" for s, *_ in segs)
    C.check(bool(name), loan, "PN", "01", "Consumer Name", name, "name required", "p.16")
    C.check(not re.search(r"\d", name), loan, "PN", "01-05", "Consumer Name", name, "no numbers in name", "p.17")
    C.check(not (set(name) & NAME_DISALLOWED), loan, "PN", "01-05", "Consumer Name", name,
            "no App A disallowed chars ~!#$%^&*=|?+,@", "p.52")
    C.check(all(("/" not in t and "\\" not in t) or t in RELATION for t in toks), loan, "PN", "01-05",
            "Consumer Name", name, "slash only as S/O, D/O, W/O, H/O", "p.17, p.52")
    C.check(bool(toks) and toks[0] not in RELATION, loan, "PN", "01", "Consumer Name", name,
            "must not begin with S/O etc.", "p.17")
    C.check(any(len(re.sub(r"[^A-Za-z]", "", t)) >= 2 for t in toks), loan, "PN", "01-05", "Consumer Name", name,
            "at least 1 token with 2+ letters", "p.16")
    if len(toks) == 1:
        C.check(has_id or has_pt, loan, "PN", "01", "Single name", name, "single name needs an ID or mobile", "p.16")
    dob = ddmmyyyy(f.get(("PN", "07"), ""))
    C.check(dob is not None, loan, "PN", "07", "Date of Birth", f.get(("PN", "07")), "required, valid DDMMYYYY",
            "p.18, p.13")
    C.check(f.get(("PN", "08")) in ("1", "2", "3"), loan, "PN", "08", "Gender", f.get(("PN", "08")),
            "1=F, 2=M, 3=TG; required", "p.18")

    # ---- ID (p.20-23)
    id_types = [dict(x[2]).get("01") for x in segs if x[0] == "ID"]
    C.check(len(id_types) == len(set(id_types)), loan, "ID", "01", "ID types unique", ",".join(map(str, id_types)),
            "each ID type once per record", "p.20")
    for seg, inst, fields, _ in segs:
        if seg != "ID":
            continue
        d = dict(fields)
        C.check(d.get("01") in {"01", "02", "03", "04", "05", "06", "09", "10"}, loan, "ID", "01", "ID Type",
                d.get("01"), "01-06, 09, 10 (07/08 rejected)", "p.20")
        if d.get("01") == "01":
            C.check(re.fullmatch(r"[A-Z]{3}[PH][A-Z]\d{4}[A-Z]", d.get("02", "")) is not None, loan, "ID", "02",
                    "PAN", d.get("02"), "5 letters + 4 digits + letter, 4th letter P or H", "p.21")
        if d.get("01") == "06":
            C.check(re.fullmatch(r"\d{12}", d.get("02", "")) is not None, loan, "ID", "02", "UID", "****",
                    "12 digits with valid check digit", "p.22")

    # ---- PT (p.24-25)
    for seg, inst, fields, _ in segs:
        if seg != "PT":
            continue
        d = dict(fields)
        ph = re.sub(r"\D", "", d.get("01", ""))
        C.check(len(ph) >= 5 and not ph.startswith("1"), loan, "PT", "01", "Telephone", d.get("01"),
                "5+ digits, must not start with 1", "p.24")
        if d.get("03") == "01":
            C.check(re.fullmatch(r"[5-9]\d{9}", ph[-10:]) is not None and len(set(ph)) > 1, loan, "PT", "01",
                    "Mobile", d.get("01"), "10 digits starting 5-9, not all same digit", "p.24-25")
        C.check(d.get("03") in ("00", "01", "02", "03"), loan, "PT", "03", "Telephone Type", d.get("03"),
                "00/01/02/03", "p.25")
    C.check(has_id or has_pt, loan, "ID/PT", "", "ID or Phone", "", "at least one valid ID or telephone", "p.10, p.24")

    # ---- EC (App E p.59)
    for seg, inst, fields, _ in segs:
        if seg != "EC":
            continue
        e = dict(fields).get("01", "")
        local, _, dom = e.partition("@")
        ok = (e.count("@") == 1 and " " not in e and len(re.sub(r"[^A-Za-z0-9]", "", local)) >= 2
              and re.fullmatch(r"[A-Za-z0-9._-]+", local) is not None and "." in dom
              and re.fullmatch(r"[A-Za-z0-9]{2,}[A-Za-z0-9.-]*\.[A-Za-z]{2,}", dom) is not None
              and "..." not in dom and not e.endswith((".", "@")))
        C.check(ok, loan, "EC", "01", "Email", e, "App E: one @, 2+ chars before, domain 2+ chars, TLD 2+ letters",
                "p.59")

    # ---- PA (p.27-29, App B/C p.53-55)
    for seg, inst, fields, _ in segs:
        if seg != "PA":
            continue
        d = dict(fields)
        lines = [d[t] for t in ("01", "02", "03", "04", "05") if t in d]
        C.check("01" in d, loan, "PA", "01", "Address Line 1", d.get("01"), "required", "p.27")
        C.check(len("".join(lines)) >= 3, loan, "PA", "01-05", "Address", " ".join(lines),
                "combined address lines >= 3 chars", "p.27")
        C.check(not re.search(r"[^A-Za-z0-9 ]", " ".join(lines)), loan, "PA", "01-05", "Address", " ".join(lines),
                "letters/digits/spaces only (your rule; spec allows printable)", "user rule", "WARN")
        st, pin = d.get("06"), re.sub(r"\D", "", d.get("07", ""))
        C.check(st in VALID_STATES, loan, "PA", "06", "State Code", st, "App B code, required", "p.28, p.53")
        C.check(len(pin) == 6 and not pin.endswith("000"), loan, "PA", "07", "PIN Code", pin,
                "6 digits, last 3 not 000", "p.28")
        if st in PIN_PREFIX and len(pin) == 6:
            lo, hi = PIN_PREFIX[st]
            C.check(lo <= int(pin[:2]) <= hi, loan, "PA", "07", "PIN vs State", f"{pin} / {st}",
                    f"first 2 digits {lo}-{hi} for state {st}", "p.28, p.54")
        C.check(d.get("08", "04") in ("01", "02", "03", "04", "05"), loan, "PA", "08", "Address Category",
                d.get("08"), "01-05", "p.29")
        if "09" in d:
            C.check(d["09"] in ("01", "02"), loan, "PA", "09", "Residence Code", d["09"], "01/02", "p.29")

    # ---- TL (p.30-44)
    g = lambda t: f.get(("TL", t))  # noqa: E731
    C.check(g("01") is not None and len(g("01")) == 10, loan, "TL", "01", "Member Code", g("01"),
            "exactly 10 chars", "p.30")
    C.check(g("01") is not None and uid.startswith(g("01")), loan, "TL", "01", "Member Code", g("01"),
            "must match header member ID", "p.30")
    C.check(bool(g("03")), loan, "TL", "03", "Account Number", g("03"), "required, max 25", "p.31")
    C.check(g("04") in ACCOUNT_TYPES, loan, "TL", "04", "Account Type", g("04"), "App D code", "p.32, p.56")
    C.check(g("05") in ("1", "2", "3", "4", "5"), loan, "TL", "05", "Ownership", g("05"), "1-5", "p.32")
    d8, d9, d10, d11 = (ddmmyyyy(g(t) or "") for t in ("08", "09", "10", "11"))
    d11 = d11 or hdate
    no22 = g("22") is None
    C.check(d8 is not None, loan, "TL", "08", "Date Opened", g("08"), "required valid date", "p.32")
    if d8:
        C.check(hdate is None or d8 <= hdate, loan, "TL", "08", "Date Opened", g("08"), "<= header date", "p.33")
        C.check(d9 is None or d8 <= d9, loan, "TL", "08", "Date Opened", g("08"), "<= Date of Last Payment", "p.33")
        C.check(d10 is None or d8 <= d10, loan, "TL", "08", "Date Opened", g("08"), "<= Date Closed", "p.33")
        C.check(d8 <= d11, loan, "TL", "08", "Date Opened", g("08"), "<= Date Reported (tag 11)", "p.33")
    if g("09"):
        C.check(d9 is not None and (hdate is None or d9 <= hdate) and d9 <= d11, loan, "TL", "09",
                "Date of Last Payment", g("09"), "valid, <= header date and tag 11", "p.33-34", "FIELD-REJECT")
        if d10 and no22:
            C.check(d9 <= d10, loan, "TL", "09", "Date of Last Payment", g("09"),
                    "<= Date Closed (when no tag 22)", "p.33", "FIELD-REJECT")
    if g("10"):
        C.check(d10 is not None and d10 <= d11, loan, "TL", "10", "Date Closed", g("10"), "valid, <= tag 11",
                "p.34")
        C.check(g("13") is not None and (g("13") == "0" or g("13").endswith("-")), loan, "TL", "10/13",
                "Date Closed vs Balance", f"closed {g('10')} / bal {g('13')}", "closed => balance 0 or negative",
                "p.34")
    C.check(d11 is not None and hdate is not None and d11 <= hdate and (date.today() - d11).days <= 365
            and d11 < date.today(), loan, "TL", "11", "Date Reported", g("11"),
            "<= header date, max 1 year old, latest yesterday", "p.34-35")
    C.check(g("12") is not None and g("12").isdigit(), loan, "TL", "12", "Sanctioned Amount", g("12"),
            "required, whole number >= 0", "p.35-36")
    C.check(g("13") is not None and re.fullmatch(r"\d{1,19}[+-]?", g("13")) is not None, loan, "TL", "13",
            "Current Balance", g("13"), "required, whole number, sign at end only", "p.36")
    C.check(g("15") is not None or g("26") is not None, loan, "TL", "15/26", "DPD or Asset Class",
            f"{g('15')} / {g('26')}", "one of them required", "p.37, p.40")
    if g("15") is not None:
        C.check(g("15").isdigit() and int(g("15")) <= 900, loan, "TL", "15", "Days Past Due", g("15"), "0-900",
                "p.37")
    if g("04") not in CARD_TYPES:
        od, dpd = int(g("14") or 0), int(g("15") or 0)
        C.check((od > 0) == (dpd > 0), loan, "TL", "14/15", "Overdue vs DPD", f"{od} / {dpd}",
                "non-card: overdue>0 <=> DPD>0", "p.37")
    if g("22"):
        C.check(g("22") in {f"{i:02d}" for i in range(18)} | {"99"}, loan, "TL", "22", "Credit Facility Status",
                g("22"), "00-17 or 99", "p.39-40")
        if g("22") in ("02", "03", "04"):
            C.check(int(g("41") or 0) > 0 or int(g("42") or 0) > 0, loan, "TL", "41/42", "Written-off amounts",
                    f"{g('41')} / {g('42')}", "required for status 02/03/04, not both 0", "p.42")
        if g("22") in ("03", "04", "15", "16"):
            C.check(int(g("43") or 0) > 0, loan, "TL", "43", "Settlement Amount", g("43"),
                    "required > 0 for status 03/04/15/16", "p.43")
    for t in ("41", "42"):
        if g(t):
            C.check(g("22") in ("02", "03", "04"), loan, "TL", t, "Written-off", g(t), "only with status 02/03/04",
                    "p.42", "FIELD-REJECT")
    if g("41") and g("42"):
        C.check(int(g("42")) <= int(g("41")), loan, "TL", "42", "WO Principal", g("42"), "<= WO Total", "p.42")
    if g("26"):
        C.check(g("26") in ("01", "02", "03", "04", "05"), loan, "TL", "26", "Asset Classification", g("26"),
                "01-05", "p.40")
    for t in ("36", "37"):
        if g(t):
            C.check(g("04") in CARD_TYPES, loan, "TL", t, "Credit/Cash Limit", g(t), "card account types only",
                    "p.41", "FIELD-REJECT")
    if g("38"):
        C.check(re.fullmatch(r"\d{1,4}\.\d{1,3}", g("38")) is not None and float(g("38")) > 0, loan, "TL", "38",
                "Rate of Interest", g("38"), "digits.digits, max 4 before / 3 after, not 0.0", "p.41",
                "FIELD-REJECT")
    if g("39"):
        C.check(int(g("39")) > 0, loan, "TL", "39", "Repayment Tenure", g("39"), "months, not 0", "p.41",
                "FIELD-REJECT")
    if g("40"):
        C.check(int(g("40")) > 0 and g("04") not in CARD_TYPES | {"12"}, loan, "TL", "40", "EMI Amount", g("40"),
                "> 0, not for card/overdraft types", "p.41-42", "FIELD-REJECT")
    if g("44"):
        C.check(g("44") in {f"{i:02d}" for i in range(1, 10)}, loan, "TL", "44", "Payment Frequency", g("44"),
                "01-09", "p.43", "FIELD-REJECT")
    if g("45"):
        C.check(int(g("45")) > 0, loan, "TL", "45", "Actual Payment", g("45"), "not 0", "p.43", "FIELD-REJECT")
    if g("46"):
        C.check(g("46") in ("01", "02", "03", "04"), loan, "TL", "46", "Occupation", g("46"), "01-04", "p.43",
                "FIELD-REJECT")
    if g("47"):
        C.check(int(g("47")) > 0, loan, "TL", "47", "Income", g("47"), "not 0", "p.43", "FIELD-REJECT")
    for t, ok_vals in (("48", ("G", "N")), ("49", ("M", "A"))):
        if g(t):
            C.check(g(t) in ok_vals and g("47") is not None, loan, "TL", t, "Income indicator", g(t),
                    f"{'/'.join(ok_vals)} and income present", "p.43-44", "FIELD-REJECT")
    if dob:
        for t, dd in (("09", d9), ("10", d10), ("11", d11)):
            if dd:
                C.check(dob <= dd, loan, "PN", "07", "DOB vs TL dates", f"{dob:%d%m%Y} / {dd:%d%m%Y}",
                        f"DOB <= TL tag {t}", "p.18")


EXCEL_MAP = {  # Excel column -> (segment, tag)
    "DOB": ("PN", "07"), "Gender": ("PN", "08"), "PAN Number": ("ID", "02"), "Mobile": ("PT", "01"),
    "Email": ("EC", "01"), "State Code": ("PA", "06"), "Pincode": ("PA", "07"), "Address Category": ("PA", "08"),
    "Residence Code": ("PA", "09"), "Member Code": ("TL", "01"), "Member Short Code": ("TL", "02"),
    "Loan Number": ("TL", "03"), "Account Type": ("TL", "04"), "OwnerShip Indicator": ("TL", "05"),
    "Date Opened/Disbursed Date": ("TL", "08"), "Date of Last Payment": ("TL", "09"), "Date Closed": ("TL", "10"),
    "Loan Amount": ("TL", "12"), "Current Balance": ("TL", "13"), "Amount Overdue": ("TL", "14"),
    "No of days past due": ("TL", "15"), "Credit Facility status": ("TL", "22"),
    "Asset Classification Code": ("TL", "26"), "Rate of Interests": ("TL", "38"), "Tenure": ("TL", "39"),
    "EMI Amount": ("TL", "40"), "Written off Amount (Total)": ("TL", "41"),
    "Written off Principal Amount (Total)": ("TL", "42"), "Settlement Amount": ("TL", "43"),
    "Payment Frequency": ("TL", "44"),
}


EXCEL_NUMERIC = {"Loan Amount", "Current Balance", "Amount Overdue", "No of days past due", "Rate of Interests",
                 "Tenure", "EMI Amount", "Written off Amount (Total)", "Written off Principal Amount (Total)",
                 "Settlement Amount"}


def norm(v, numeric=False):
    """Text cells compared as-is (keeps 01 / 06061992); amount cells compared as numbers."""
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return ""
    s = str(v).strip()
    if not numeric or s == "":
        return s
    x = float(s)
    return str(int(x)) if x == int(x) else f"{x:g}"


def cross_check_excel(xlsx, parsed, C):
    df = pd.read_excel(xlsx, dtype=str)
    C.check(len(df) == len(parsed), "EXCEL", "", "", "Row count", f"{len(df)} rows / {len(parsed)} records",
            "one Excel row per bureau record", "-")
    for _, r in df.iterrows():
        loan = r["Loan Number"]
        segs = parsed.get(loan)
        if not C.check(segs is not None, loan, "EXCEL", "", "Loan in .txt", loan, "Excel row has a bureau record",
                       "-"):
            continue
        first = {}
        for seg, inst, fields, _ in segs:
            for t, v in fields:
                first.setdefault((seg, t), v)
        name = " ".join(v for (s, t), v in sorted(first.items()) if s == "PN" and t <= "05")
        C.check(norm(r["Customer Name"]) == name, loan, "EXCEL", "", "Customer Name", "", "= PN name fields", "-")
        pa1 = next(x for x in segs if x[0] == "PA")
        addr = " ".join(v for t, v in pa1[2] if t <= "05")
        C.check(norm(r["Address"]) == addr, loan, "EXCEL", "", "Address", "", "= PA A01 address lines", "-")
        for col, key in EXCEL_MAP.items():
            num = col in EXCEL_NUMERIC
            xv, tv = norm(r[col], num), norm(first.get(key, ""), num)
            C.check(xv == tv, loan, "EXCEL", col, col, f"excel={xv!r} txt={tv!r}", "Excel = bureau file", "-")
        for col in ("DOB", "Date Opened/Disbursed Date", "Date of Last Payment", "Date Closed"):
            v = norm(r[col])
            if v:
                C.check(re.fullmatch(r"\d{8}", v) is not None, loan, "EXCEL", col, col, v,
                        "8-digit DDMMYYYY text (no lost leading zero)", "p.13")


TEMPLATE_TL = [  # official template column -> TL tag (order = tag order)
    ("Current/New Member Code", "01"), ("Current/New Member Short Name", "02"), ("Curr/New Account No", "03"),
    ("Account Type", "04"), ("Ownership Indicator", "05"), ("Date Opened/Disbursed", "08"),
    ("Date of Last Payment", "09"), ("Date Closed", "10"), ("Date Reported", "11"),
    ("High Credit/Sanctioned Amt", "12"), ("Current  Balance", "13"), ("Amt Overdue", "14"),
    ("No of Days Past Due", "15"), ("Suit Filed / Wilful Default", "21"), ("Credit Facility Status", "22"),
    ("Asset Classification", "26"), ("Value of Collateral", "34"), ("Type of Collateral", "35"),
    ("Credit Limit", "36"), ("Cash Limit", "37"), ("Rate of Interest", "38"), ("RepaymentTenure", "39"),
    ("EMI Amount", "40"), ("Written- off Amount (Total) ", "41"), ("Written- off Principal Amount", "42"),
    ("Settlement Amt", "43"), ("Payment Frequency", "44"), ("Actual Payment Amt", "45"), ("Occupation Code", "46"),
    ("Income", "47"), ("Net/Gross Income Indicator", "48"), ("Monthly/Annual Income Indicator", "49"),
]
TEMPLATE_IDS = [("Income Tax ID Number", "01"), ("Passport Number", "02"), ("Voter ID Number", "03"),
                ("Driving License Number", "04"), ("Ration Card Number", "05"), ("Universal ID Number", "06"),
                ("CKYC", "09")]


def template_to_tudf(xlsx):
    """Official TransUnion CIBIL Excel template -> TUDF text (exactly as CIBIL's converter would see the
    values), so the same spec checks run on the Excel the team actually uploads."""
    return "".join(iter_tudf(xlsx))


def write_tudf(xlsx, path):
    """template_to_tudf(xlsx) written to `path` piece by piece - the same bytes as
    Path(path).write_text(template_to_tudf(xlsx), encoding="ascii", errors="replace")."""
    with open(path, "w", encoding="ascii", errors="replace") as fh:
        for piece in iter_tudf(xlsx):
            fh.write(piece)


def iter_tudf(xlsx):
    """template_to_tudf as pieces (header, then "\n" + record per loan, then "\n" + "TRLR"), reading the sheet
    row by row (xlsx: path or binary file object)."""
    import openpyxl
    wb = openpyxl.load_workbook(xlsx, read_only=True, data_only=True)
    try:
        yield from _tudf_pieces(wb["Data Submission Form"])
    finally:
        wb.close()


def _tudf_pieces(ws):
    it = ws.iter_rows(min_row=6, values_only=True)
    top = list(itertools.islice(it, 5))
    h6, hdr = top[0], [str(h) if h is not None else "" for h in top[4]]
    del top

    def cell(v):
        if v is None:
            return ""
        if isinstance(v, float) and v == int(v):
            v = int(v)
        return str(v).strip()

    def f(tag, v):
        return f"{tag}{len(v):02d}{v}" if v else ""

    header = ("TUDF12" + cell(h6[0]).ljust(30)[:30] + cell(h6[1]).ljust(16)[:16] + cell(h6[2]).ljust(2)[:2]
              + cell(h6[3]).ljust(8)[:8] + " " * 31 + "00000" + " " * 48)
    yield header
    for vals in it:
        r = {h: cell(v) for h, v in zip(hdr, vals)}
        if not r.get("Curr/New Account No"):
            continue
        words, fields = r.get("Consumer Name", "").split(), []
        cur = ""
        for w in words:
            if cur and len(cur) + 1 + len(w) > 26:
                fields.append(cur)
                cur = w
            else:
                cur = f"{cur} {w}".strip()
        fields.append(cur) if cur else None
        pn = "PN03N01" + "".join(f(f"{i+1:02d}", v) for i, v in enumerate(fields[:5]))
        pn += f("07", r.get("Date of Birth", "")) + f("08", r.get("Gender", ""))
        ids = [(t, r.get(c, "")) for c, t in TEMPLATE_IDS if r.get(c, "")]
        idseg = "".join(f"ID03I{i+1:02d}" + f("01", t) + f("02", v) for i, (t, v) in enumerate(ids))
        phones = [(r.get(c, ""), t) for c, t in (("Telephone No.Mobile", "01"), ("Telephone No.Residence", "02"),
                                                 ("Telephone No.Office", "03")) if r.get(c, "")]
        pt = "".join(f"PT03T{i+1:02d}" + f("01", p) + f("03", t) for i, (p, t) in enumerate(phones))
        ec = "".join(f"EC03C{i+1:02d}" + f("01", e) for i, e in
                     enumerate([r.get(c, "") for c in ("Email ID 1", "Email ID 2") if r.get(c, "")]))
        pa = ""
        for n, (a, s, p, cat, res) in enumerate([(r.get(f"Address Line {k}", ""), r.get(f"State Code {k}", ""),
                                                  r.get(f"PIN Code {k}", ""), r.get(f"Address Category {k}", ""),
                                                  r.get(f"Residence Code {k}", "")) for k in (1, 2)]):
            if not a:
                continue
            lines, cur = [], ""
            for w in a.split():
                if cur and len(cur) + 1 + len(w) > 40:
                    lines.append(cur)
                    cur = w
                else:
                    cur = f"{cur} {w}".strip()
            lines.append(cur)
            pa += (f"PA03A{n+1:02d}" + "".join(f(f"{i+1:02d}", ln) for i, ln in enumerate(lines[:5]))
                   + f("06", s) + f("07", p) + f("08", cat) + f("09", res))
        tl = "TL04T001"
        for col, tag in TEMPLATE_TL:
            v = r.get(col, "")
            if tag == "15" and v:
                v = v.zfill(3)
            tl += f(tag, v)
        yield "\n" + pn + idseg + pt + ec + pa + tl + "ES02**"
    yield "\n" + "TRLR"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("txt", nargs="?")
    ap.add_argument("--excel")
    ap.add_argument("--template", help="validate an official CIBIL Excel template (what the team uploads)")
    args = ap.parse_args()
    out = ROOT / "outputs"
    newest = lambda pat: max(out.glob(pat), key=lambda p: p.stat().st_mtime, default=None)  # noqa: E731
    if args.template:
        tpath = Path(args.template)
        member = Path(tpath).stem.split("_")[3] if tpath.stem.count("_") >= 3 else "TEMPLATE"
        txt = out / f"{member}-{datetime.now():%d%m%Y}-{datetime.now():%H%M%S}.txt"
        txt.write_text(template_to_tudf(tpath), encoding="ascii", errors="replace")
        xlsx = None
        print(f"template   : {tpath.name} (converted to {txt.name} for checking)")
    else:
        txt = Path(args.txt) if args.txt else newest("*-*-*.txt")
        xlsx = Path(args.excel) if args.excel else newest("CWL_CIBIL_Report_*.xlsx")
        print(f"bureau file: {txt.name}\nexcel      : {xlsx.name if xlsx else '-'}")

    C = Checker()
    parsed = validate_txt(txt, C)
    if xlsx:
        cross_check_excel(xlsx, parsed, C)

    res = pd.DataFrame(C.rows)
    summary = res.groupby("Result").size().rename("Checks").reset_index()
    per_loan = res.pivot_table(index="Loan", columns="Result", values="Rule", aggfunc="count", fill_value=0)
    bad = res[res["Result"] != "PASS"]
    report = out / f"UCRF_validation_{txt.stem}.xlsx"
    with pd.ExcelWriter(report) as w:
        per_loan.reset_index().to_excel(w, sheet_name="Summary", index=False)
        bad.to_excel(w, sheet_name="Not Passed", index=False)
        res.to_excel(w, sheet_name="All Checks", index=False)
    print(summary.to_string(index=False))
    print("\n" + per_loan.to_string())
    if len(bad):
        print("\nNOT PASSED:")
        print(bad[["Loan", "Segment", "Tag", "Field", "Rule", "Spec page", "Result"]].to_string(index=False))
    print(f"\n-> {report}")


if __name__ == "__main__":
    main()
