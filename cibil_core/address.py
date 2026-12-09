"""Address line cleaning for the CIBIL file (Anuj 2026-12-09).

State and PIN are reported in their own fields (State Code / PIN Code), so they are taken OUT of the address text.
UCRF v3.74 p.27: the address is free text in Address Lines 1-5, max 40 chars each (200 total), words must not be
split and the address must not be truncated - so every character we save matters.

What clean_address() removes:
  * the record's PIN (anywhere), any 6-digit PIN-looking number at the end, and words like "PIN", "Pincode"
  * state names (full name or common spelling, any state) at the end of the address and right before a PIN;
    the record's own state name anywhere, unless it is part of a place name ("Karnataka Bank Road", "Kerala House")
  * the record's 2-letter state code (MH, KA, TS ...) and "India" at the very end
  * junk words: Null, NA, N/A, Nil, None, Nan, Undefined, "Landmark NA", "Same as above"
  * the same word(s) typed twice in a row ("403 B 403 B" -> "403 B", "Hyderabad Hyderabad" -> "Hyderabad")
Never removed: city/town/district names. Delhi, Chandigarh and Puducherry are cities too, so one copy always stays.
If cleaning would leave fewer than 10 characters or no word of 3+ letters, the original text is kept.
"""
from __future__ import annotations

import re

STATE_NAMES = {  # state code -> spellings seen in addresses (lower case, single spaces)
    "01": ["jammu and kashmir", "jammu kashmir", "j and k", "jandk"],
    "02": ["himachal pradesh"], "03": ["punjab"], "04": ["chandigarh"],
    "05": ["uttarakhand", "uttaranchal", "uttrakhand"], "06": ["haryana"],
    "07": ["nct of delhi", "new delhi", "delhi"], "08": ["rajasthan"],
    "09": ["uttar pradesh", "uttarpradesh"], "10": ["bihar"], "11": ["sikkim"], "12": ["arunachal pradesh"],
    "13": ["nagaland"], "14": ["manipur"], "15": ["mizoram"], "16": ["tripura"], "17": ["meghalaya"],
    "18": ["assam"], "19": ["west bengal", "westbengal"], "20": ["jharkhand"], "21": ["odisha", "orissa"],
    "22": ["chhattisgarh", "chattisgarh", "chhatisgarh"], "23": ["madhya pradesh", "madhyapradesh"],
    "24": ["gujarat", "gujrat"],
    "25": ["dadra and nagar haveli and daman and diu", "dadra and nagar haveli", "daman and diu"],
    "27": ["maharashtra", "maharastra", "maharashtr"], "28": ["andhra pradesh", "andhrapradesh"],
    "29": ["karnataka", "karnatak"], "30": ["goa"], "31": ["lakshadweep"], "32": ["kerala", "keralam"],
    "33": ["tamil nadu", "tamilnadu", "tamilnad"], "34": ["puducherry", "pondicherry"],
    "35": ["andaman and nicobar islands", "andaman and nicobar"], "36": ["telangana", "telengana", "telagana"],
    "37": ["ladakh"],
}
STATE_ABBR = {"01": ["jk"], "02": ["hp"], "03": ["pb"], "04": ["ch"], "05": ["uk"], "06": ["hr"], "07": ["dl"],
              "08": ["rj"], "09": ["up"], "10": ["br"], "11": ["sk"], "12": ["ar"], "13": ["nl"], "14": ["mn"],
              "15": ["mz"], "16": ["tr"], "17": ["ml"], "18": ["as"], "19": ["wb"], "20": ["jh"], "21": ["od", "or"],
              "22": ["cg"], "23": ["mp"], "24": ["gj"], "27": ["mh"], "28": ["ap"], "29": ["ka"], "30": ["ga"],
              "32": ["kl"], "33": ["tn"], "34": ["py"], "36": ["ts", "tg"], "37": ["la"]}
CITY_STATES = {"04", "07", "34"}            # the state name is also the city -> keep one copy
# a state name followed by one of these is a place/institution name, not the state
PLACE_WORDS = {"bank", "road", "rd", "nagar", "colony", "bhavan", "bhawan", "sadan", "house", "layout", "society",
               "housing", "board", "gramin", "apartment", "apartments", "apts", "complex", "street", "st", "marg",
               "chowk", "circle", "vidhan", "secretariat", "police", "electricity", "transport", "rifles", "gate",
               "school", "college", "university", "hospital", "club", "market", "building", "tower", "towers",
               "bazar", "bazaar", "garden", "gardens", "mill", "mills", "ward", "camp", "lines", "quarters", "qtrs",
               "residency", "enclave", "plaza", "mall", "hotel", "office", "bus", "stand", "station", "park",
               "vihar", "puram", "pur", "ganj", "bagh", "gali", "mohalla", "sector", "block", "phase", "national",
               "state", "high", "public", "medical", "dental", "engineering", "institute", "academy", "times"}
JUNK = {"null", "na", "nil", "none", "nan", "undefined", "n a", "not available", "not applicable", "same as above",
        "same as permanent", "same as current", "xxx", "xx"}
PIN_WORDS = {"pin", "pincode", "pin code", "pin no", "postal code", "zip", "zipcode", "code"}

_ALL_STATE = sorted({s for v in STATE_NAMES.values() for s in v}, key=len, reverse=True)


def _words(s: str) -> list[str]:
    return s.split()


def _match_phrase(toks: list[str], i: int, phrase: str) -> int:
    """Length (in tokens) of `phrase` starting at toks[i], else 0. Case-insensitive; 'and' may be '&'-free."""
    p = phrase.split()
    if i + len(p) > len(toks):
        return 0
    return len(p) if [t.lower() for t in toks[i:i + len(p)]] == p else 0


def _strip_tail(toks: list[str], stc: str, pin: str) -> list[str]:
    """Repeatedly drop PIN / state / India / 'PIN' / junk / state code from the END."""
    abbr = set(STATE_ABBR.get(stc, []))
    changed = True
    while toks and changed:
        changed = False
        last = toks[-1].lower()
        if re.fullmatch(r"[1-9]\d{5}", last) or last == pin or last in PIN_WORDS or last in ("india", "bharat") \
                or last in JUNK or last in abbr:
            toks = toks[:-1]
            changed = True
            continue
        for ph in _ALL_STATE:                                   # multi-word state names at the end
            n = len(ph.split())
            if len(toks) > n and [t.lower() for t in toks[-n:]] == ph.split():
                code = next(c for c, v in STATE_NAMES.items() if ph in v)
                if code in CITY_STATES and sum(1 for j in range(len(toks) - n + 1)
                                               if _match_phrase(toks, j, ph) or
                                               any(_match_phrase(toks, j, q) for q in STATE_NAMES[code])) < 2:
                    break                                       # the only "Delhi" is the city - keep it
                toks = toks[:-n]
                changed = True
                break
    return toks


def clean_address(text: str, state_code: str | None = None, pin: str | int | None = None) -> str:
    """Return the address text without state, PIN and junk. See module doc."""
    original = re.sub(r"\s+", " ", str(text or "")).strip()
    if not original:
        return original
    stc = str(state_code or "").strip().zfill(2) if str(state_code or "").strip() else ""
    pin = re.sub(r"\D", "", str(pin or "").split(".")[0])
    s = re.sub(r"[^A-Za-z0-9 ]", " ", original)
    # leading label: "Home Address", "Address", "Residential Address Is", "Add"
    s = re.sub(r"^\s*(home|residential|residence|current|permanent|present|communication|res)?\s*"
               r"(address|addr|add)\b(\s+is\b)?\s*", "", s, flags=re.I)
    s = re.sub(r"\bstate\s+code\s*\d{1,2}\b", " ", s, flags=re.I)                    # "State Code 33"
    s = re.sub(r"([a-z])([A-Z])", r"\1 \2", s)                                         # "HyderabadTelangana"
    s = re.sub(r"(?<=[A-Za-z])(?=[1-9]\d{5}(?!\d))", " ", s)                           # "Kolkata700008"
    s = re.sub(r"(?<![0-9])([1-9]\d{5})(?=[A-Za-z])", r"\1 ", s)                       # "560067Sbc"
    s = re.sub(r"\b(" + "|".join(re.escape(x) for x in _ALL_STATE) + r")\s+state\b", r"\1", s,
               flags=re.I)                                                              # "Telangana State"
    s = re.sub(r"\b(pin|pin ?code|postal ?code)\s*(no)?\s*(?=[1-9]\d{5}\b)", " ", s, flags=re.I)  # "PIN 500072"
    s = re.sub(r"\b[1-9]\d{2}\s\d{3}\b(?=\s*$)", " ", s)                               # "500 072" at the end
    # junk words anywhere ("Landmark NA", "Null Null", "N A")
    s = re.sub(r"\b(landmark|near|opp|opposite)\s+(na|nil|null|none|n a)\b", " ", s, flags=re.I)
    s = re.sub(r"\b(null|nil|none|nan|undefined|not available|not applicable|same as (above|permanent|current))\b",
               " ", s, flags=re.I)
    s = re.sub(r"(?:(?<=\s)|^)(na|n a)(?=\s|$)", " ", s, flags=re.I)
    toks = _words(s)

    # state name right before a PIN-looking number, anywhere -> drop the state (the number goes later)
    out, i = [], 0
    while i < len(toks):
        hit = 0
        for ph in _ALL_STATE:
            n = _match_phrase(toks, i, ph)
            if n and i + n < len(toks) and re.fullmatch(r"[1-9]\d{5}", toks[i + n]):
                code = next(c for c, v in STATE_NAMES.items() if ph in v)
                if code not in CITY_STATES:
                    hit = n
                break
        if hit:
            i += hit
            continue
        out.append(toks[i])
        i += 1
    toks = [t for t in out if t != pin]                                                # the record's PIN anywhere

    # the record's own state name anywhere, unless it is a place name (followed by Road/Bank/Nagar ...)
    if stc in STATE_NAMES and stc not in CITY_STATES:
        out, i = [], 0
        while i < len(toks):
            n = max((_match_phrase(toks, i, ph) for ph in STATE_NAMES[stc]), default=0)
            nxt = toks[i + n].lower() if n and i + n < len(toks) else ""
            if n and nxt not in PLACE_WORDS:
                i += n
                continue
            out.append(toks[i])
            i += 1
        toks = out

    toks = _strip_tail(toks, stc, pin)

    # the same 1-4 words typed twice in a row
    changed = True
    while changed:
        changed = False
        for n in range(min(12, len(toks) // 2), 0, -1):
            for i in range(len(toks) - 2 * n + 1):
                if [t.lower() for t in toks[i:i + n]] == [t.lower() for t in toks[i + n:i + 2 * n]]:
                    if n == 1 and toks[i].isdigit():
                        continue                                # "1 1" can be a real flat/house number
                    toks = toks[:i + n] + toks[i + 2 * n:]
                    changed = True
                    break
            if changed:
                break

    s = " ".join(toks).strip()
    if len(s) < 10 or not re.search(r"[A-Za-z]{3,}", s):
        return re.sub(r"\s+", " ", re.sub(r"[^A-Za-z0-9 ]", " ", original)).strip()
    return s
