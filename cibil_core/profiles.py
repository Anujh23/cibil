"""
Brand profiles for payday products. A non-technical user only picks the brand in the UI; everything here is the
business rulebook agreed with Anuj (Dec 2026). A new payday brand = copy a profile, change label/prefix/suffix.
"""
from __future__ import annotations

from copy import deepcopy

# Defaults = rules confirmed for CWL and LR (both reproduce the team's uploads)
PAYDAY_DEFAULTS: dict = {
    "product_type": "Payday",          # only payday (bullet) loans are supported; EMI needs other rules
    "account_type": "69",              # Short Term Personal Loan
    "ownership": "1",
    "penal_rate_per_day": 1.25,        # % of loan amount per day past due, added to Amount Overdue
    "small_penalty_close_dpd": 3,      # full repayment by reporting date + only penalty left + DPD <= 3 -> closed
    "writeoff_include_penalty": True,  # written-off amount = repayment + penalty to write-off date - paid (False:
                                       # repayment - paid, i.e. no penalty)
    "weekly_cuts": True,               # closures already reported in an earlier file are not repeated
    "report_ckyc": True,               # CKYC (14 digits) from the disbursal export
    "fill_last_payment_date": True,    # team leaves blank; Anuj chose to fill it
    "name_style": "title_drop_initials",   # "Ravi K S" -> "Ravi"
    "address_category": "04",
    "address_strip_state_pin": True,      # state + PIN have their own fields -> not repeated in the address text
}

PROFILES: dict[str, dict] = {
    "LR": {
        "label": "Lending Rupee (LR)",
        "account_prefixes": ["LDR"],   # rows of this brand inside a shared upload (CP+LR file has LPCP too)
        "brand_suffix": "LR",          # output: Consumer_<cycle>_<DDMMYYYY>_<member>_<suffix>.xlsx
    },
    "CWL": {
        "label": "Creditwalle (CWL)",
        "account_prefixes": ["CWL"],
        "brand_suffix": "CW",
    },
    "CPY": {
        "label": "CreditPey (CPY)",
        "account_prefixes": ["CPY"],
        "brand_suffix": "CPY",
    },
    "D2D": {
        "label": "D2D (DTD)",
        "account_prefixes": ["DTD"],   # member NB37940001 (shared with LR), own file ..._D2D.xlsx
        "brand_suffix": "D2D",
    },
}


def get_profile(key: str) -> dict:
    """Profile merged over the payday defaults."""
    p = deepcopy(PAYDAY_DEFAULTS)
    p.update(deepcopy(PROFILES[key]))
    p["key"] = key
    return p


def detect_brand(prev_df, meta: dict, file_name: str) -> dict:
    """Read brand details from the last uploaded CIBIL file (no typing needed):
    - account-number prefixes = leading letters of 'Curr/New Account No'; payday = account type 69 (EMI etc skipped)
    - brand name = short name in the file header (+ prefix); file suffix = known brand's suffix, else the last
      token of the file name (Consumer_W3_23112026_NB37940001_CPLR.xlsx -> CPLR), else the prefix itself."""
    import re
    from collections import Counter
    from pathlib import Path

    from .schema import ACCOUNT_COL

    stats: dict[str, Counter] = {}
    types = prev_df["Account Type"] if "Account Type" in prev_df.columns else [""] * len(prev_df)
    for acc, typ in zip(prev_df[ACCOUNT_COL], types):
        acc = "" if acc is None or str(acc) == "nan" else str(acc).strip()
        if not acc:
            continue
        p = re.match(r"[A-Za-z]*", acc).group(0).upper()
        stats.setdefault(p, Counter())[str(typ).strip().split(".")[0].zfill(2) if str(typ) != "nan" else ""] += 1
    payday = sorted(p for p, c in stats.items() if c.most_common(1)[0][0] == PAYDAY_DEFAULTS["account_type"])
    skipped = {p: (sum(c.values()), c.most_common(1)[0][0]) for p, c in stats.items() if p not in payday}
    known = {pre: k for k, prof in PROFILES.items() for pre in prof["account_prefixes"]}
    stem = re.sub(r"\s*\(\d+\)$", "", Path(file_name or "").stem.strip())      # "..._D2D (1)" -> "..._D2D"
    token = re.sub(r"[^A-Z0-9]", "", stem.split("_")[-1].upper()) if "_" in stem else ""
    member = str((meta or {}).get("member_id") or "").strip().upper()
    if (not re.fullmatch(r"[A-Z0-9]{1,10}", token) or token.isdigit() or token == member
            or re.fullmatch(r"[A-Z]{2}\d{6,}", token) or token in {"W1", "W2", "W3", "ME", "AH", "SAMPLE"}):
        token = ""                                     # member ID / date / cycle is not a brand code
    if len(payday) == 1 and payday[0] in known:
        suffix = PROFILES[known[payday[0]]]["brand_suffix"]
    elif token and not skipped:
        suffix = token
    else:
        suffix = "".join(payday) or token or "BRAND"
    short = str((meta or {}).get("short_name") or "").strip() or "Brand"
    return {"label": f"{short} ({', '.join(payday) or 'all accounts'})", "prefixes": payday, "suffix": suffix,
            "rows": {p: sum(stats[p].values()) for p in payday}, "skipped": skipped,
            "known_brand": PROFILES[known[payday[0]]]["label"] if len(payday) == 1 and payday[0] in known else ""}


def new_brand_profile(label: str, prefixes: list[str], suffix: str) -> dict:
    """Ad-hoc profile for a payday brand that has no entry yet (UI 'Other payday brand')."""
    p = deepcopy(PAYDAY_DEFAULTS)
    p.update({"key": suffix.upper(), "label": label, "account_prefixes": [x.strip().upper() for x in prefixes if x.strip()],
              "brand_suffix": suffix.upper()})
    return p
