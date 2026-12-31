"""
Combine several uploaded files of the same kind (disbursal / collections / addresses) into one LoadResult,
and guard against mixing products: every loan number must start with the brand's account prefix.

Rules (Anuj, 2026-12-04):
  * Cross-product guard: rows whose loan number does not start with the brand prefix are dropped and reported.
    A file with NONE of the brand's loans is an ERROR (wrong product's file) - it blocks Generate.
  * Collections: the same payment in two overlapping exports is counted ONCE. Matching is per
    (loan, date, amount, status) and per occurrence, so genuine repeated payments inside one file are kept.
  * Disbursal: a loan in several exports -> the row with the most advanced status wins (Disbursed < Part Payment
    < Closed/Preclose/Settlement), ties -> the later file; conflicting statuses are reported.
  * Addresses: identical rows are kept once; different addresses for a loan are all kept (engine picks).
"""
from __future__ import annotations

import pandas as pd

from .schema import CLOSING_STATUSES, WRITE_OFF_STATUSES, Issue, LoadResult

_STATUS_RANK = {"disbursed": 0, "active": 0, "part payment": 1, "active/part payment": 1}


def _rank(status) -> int:
    """Status only moves forward: Disbursed < Part Payment < Write Off < Closed/Preclose/Settlement."""
    s = str(status or "").strip().lower()
    if s in CLOSING_STATUSES:
        return 3
    return 2 if s in WRITE_OFF_STATUSES else _STATUS_RANK.get(s, 0)


def _prefix_of(ln: str) -> str:
    out = ""
    for ch in str(ln):
        if ch.isalpha():
            out += ch
        else:
            break
    return out.upper() or "(no prefix)"


def compile_inputs(kind: str, results: list[LoadResult], prefixes: tuple[str, ...] | list[str] | None) -> LoadResult:
    """Merge per-file LoadResults of one kind. `prefixes` = brand account prefixes (None = no product check yet)."""
    prefixes = tuple(p.upper() for p in prefixes) if prefixes else None
    names = [r.source_name for r in results]
    issues: list[Issue] = []
    ck = f"{kind} (combined)"       # Issue.file for findings made here (UI shows per-file findings separately)
    picked = []                     # (file index, df, normalised loan numbers, rows to use)
    for idx, r in enumerate(results):
        for i in r.issues:          # keep each file's own findings, labelled with the file name
            issues.append(Issue(i.level, i.file, f"{r.source_name}: {i.message}", list(i.loans)))
        if r.df is None or "loan_no" not in r.df.columns:
            continue
        src = r.df
        ln = src["loan_no"].map(lambda v: "" if v is None or (isinstance(v, float) and pd.isna(v)) else str(v).strip())
        sel = (ln != "").to_numpy()
        if prefixes:
            mine = ln.str.upper().str.startswith(prefixes).to_numpy(dtype=bool) & sel
            other_m = sel & ~mine
            other_ln = ln[other_m]
            # rows of other products the loader already dropped while reading (keep_prefixes) - same report as before
            sk = r.prefix_skip if r.prefix_skip and r.prefix_skip.get("rows") else None
            n_other = len(other_ln) + (sk["rows"] if sk else 0)
            if n_other:
                if sk:
                    counts = dict(sk["by_prefix"])
                    for p in other_ln.map(_prefix_of):
                        counts[p] = counts.get(p, 0) + 1
                    found = pd.Series(list(counts.values()), index=list(counts.keys()), dtype="int64") \
                        .sort_values(ascending=False)       # = value_counts() on the rows (same counts, same order)
                    loans = sorted(set(other_ln.unique()) | set(sk["smallest"]))[:200]
                else:
                    found = other_ln.map(_prefix_of).value_counts()
                    loans = sorted(other_ln.unique())[:200]
                desc = ", ".join(f"{p} {n:,}" for p, n in found.head(5).items())
                if not mine.any():
                    issues.append(Issue("ERROR", ck,
                                        f"{r.source_name}: none of its {int(sel.sum()) + (sk['rows'] if sk else 0):,} "
                                        f"loans start with {'/'.join(prefixes)} (found {desc}). This file belongs to "
                                        f"another product - remove it or pick the right brand.", []))
                else:
                    issues.append(Issue("WARNING", ck,
                                        f"{r.source_name}: {n_other:,} row(s) of another product ignored ({desc}). "
                                        f"Only loans starting with {'/'.join(prefixes)} are used.", loans))
            sel = mine
        picked.append((idx, src, ln, sel))

    if not picked:
        return LoadResult(kind, " + ".join(names), None, issues)
    mapping = {}
    for r in results:
        for c, s in (r.mapping or {}).items():
            mapping.setdefault(c, s)

    # one file (the usual case): no merge work, so take the rows once instead of copy + concat + sorts (RAM peak).
    # Same result as the general path below: disbursal loan numbers are already unique per file (the loader keeps the
    # first row of each), collections/addresses are only de-duplicated across files.
    if len(results) == 1:
        idx, src, ln, sel = picked[0]
        lns = ln[sel]
        if not (kind == "disbursal" and lns.duplicated().any()):
            out = src.copy(deep=False) if sel.all() else src[sel]
            if not lns.equals(out["loan_no"]):
                out = out.copy()
                out["loan_no"] = lns.to_numpy()
            out.index = pd.RangeIndex(len(out))
            return LoadResult(kind, " + ".join(names), out, issues, mapping, meta={"files": names})

    frames = []
    for idx, src, ln, sel in picked:
        df = src[sel].copy()
        df["loan_no"] = ln[sel].to_numpy()
        df["_fidx"] = idx
        frames.append(df)
    comb = pd.concat(frames, ignore_index=True)
    n_in = len(comb)

    if kind == "collections" and len(results) > 1:
        key = ["loan_no", "collected_date", "amount", "status"]
        k = comb[key].astype(str)
        comb["_occ"] = k.assign(_f=comb["_fidx"]).groupby(key + ["_f"]).cumcount()
        dup = comb.assign(**{c: k[c] for c in key}).duplicated(subset=key + ["_occ"], keep="first")
        if dup.any():
            issues.append(Issue("INFO", ck, f"{int(dup.sum()):,} payment(s) appeared in more than one collection "
                                              f"file and were counted once.", []))
        comb = comb[~dup.values].drop(columns="_occ")
    elif kind == "disbursal":
        comb["_rank"] = comb.get("status", pd.Series([""] * len(comb))).map(_rank)
        multi = comb[comb.duplicated("loan_no", keep=False)]
        if len(multi) and "pan" in multi.columns:
            pans = multi.assign(_p=multi["pan"].fillna("").astype(str).str.upper().str.strip())
            pans = pans[pans["_p"] != ""].groupby("loan_no")["_p"].nunique()
            bad = sorted(pans[pans > 1].index)
            if bad:
                issues.append(Issue("WARNING", ck, f"{len(bad):,} loan number(s) have DIFFERENT PANs in different "
                                                   f"disbursal files - check in CRM (same PAN on several loans is "
                                                   f"fine; one loan with two PANs is not).", bad[:200]))
        if len(multi):
            conflict = multi.groupby("loan_no")["status"].nunique()
            conflict = sorted(conflict[conflict > 1].index)
            issues.append(Issue("INFO" if not conflict else "WARNING", ck,
                                f"{multi['loan_no'].nunique():,} loan(s) are in more than one disbursal file; "
                                f"the most up-to-date status was used"
                                + (f" ({len(conflict):,} had different statuses)." if conflict else "."),
                                conflict[:200]))
        comb["_pos"] = range(len(comb))
        comb = (comb.sort_values(["loan_no", "_rank", "_fidx"])
                .drop_duplicates("loan_no", keep="last")
                .sort_values(["_fidx", "_pos"])            # back to the files' own row order
                .drop(columns=["_rank", "_pos"]))
    elif kind == "addresses" and len(results) > 1:
        subset = [c for c in ("loan_no", "address", "pincode", "state") if c in comb.columns]
        comb = comb.drop_duplicates(subset=subset, keep="first")

    if len(results) > 1:
        issues.append(Issue("INFO", ck, f"Combined {len(results)} files: {n_in:,} rows read, {len(comb):,} used "
                                          f"({comb['loan_no'].nunique():,} loans).", []))
    return LoadResult(kind, " + ".join(names), comb.drop(columns="_fidx").reset_index(drop=True), issues, mapping,
                      meta={"files": names})
