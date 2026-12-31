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

import bisect

import pandas as pd

from .schema import CLOSING_STATUSES, WRITE_OFF_STATUSES, Issue, LoadResult
from .store import RunStore, StoredRows, Writer, dord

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


def compile_inputs(kind: str, results: list[LoadResult], prefixes: tuple[str, ...] | list[str] | None,
                   store: RunStore | None = None) -> LoadResult:
    """Merge per-file LoadResults of one kind. `prefixes` = brand account prefixes (None = no product check yet).
    store (or any result with rows on disk): the merge runs in the run's RunStore - same rows, same findings."""
    prefixes = tuple(p.upper() for p in prefixes) if prefixes else None
    if store is None:
        store = next((r.stored.store for r in results if r.stored is not None), None)
    if store is not None:
        return _compile_store(kind, results, prefixes, store)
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


# ------------------------------------------------------------------ store mode (big files)
_DATE_COL = {"disbursal": "disbursal_date", "collections": "collected_date"}


def _norm(v) -> str:
    return "" if v is None or (isinstance(v, float) and pd.isna(v)) else str(v).strip()


def _na(v):
    return None if v is None or (isinstance(v, float) and v != v) else v


class _Smallest:
    """The n smallest different values seen (sorted)."""

    def __init__(self, n: int = 200):
        self.n, self.v, self.s = n, [], set()

    def add(self, x) -> None:
        if x not in self.s and (len(self.v) < self.n or x < self.v[-1]):
            bisect.insort(self.v, x)
            self.s.add(x)
            if len(self.v) > self.n:
                self.s.discard(self.v.pop())


def _rows_of(r: LoadResult):
    """(values tuple) of a result's rows: stored rows, or the DataFrame's rows (small / empty results)."""
    if r.stored is not None:
        yield from r.stored.rows()
        return
    from .engine import _records
    for rec in _records(r.df, range(len(r.df))):
        yield tuple(rec.values())


def _columns_of(r: LoadResult) -> list[str]:
    return list(r.stored.columns) if r.stored is not None else [str(c) for c in r.df.columns]


def _loans_of(r: LoadResult, li: int):
    """The loan number text compile_inputs uses (_norm) of every row, in order."""
    if r.stored is not None and getattr(r.stored, "loan_exact", False):
        yield from r.stored.loans()          # the loan column is already that text ("" = blank)
        return
    for v in _rows_of(r):
        yield _norm(v[li])


def _compile_store(kind: str, results: list[LoadResult], prefixes, store: RunStore) -> LoadResult:
    """compile_inputs on rows kept in the RunStore: one pass per file for the product check, then SQL for the merge.
    Same findings (texts, counts, listed loans) and the same rows in the same order as the in-memory merge."""
    names = [r.source_name for r in results]
    issues: list[Issue] = []
    ck = f"{kind} (combined)"
    picked = []                     # (file index, result, columns, rows to use, all rows used?)
    for idx, r in enumerate(results):
        for i in r.issues:
            issues.append(Issue(i.level, i.file, f"{r.source_name}: {i.message}", list(i.loans)))
        if r.stored is None and r.df is None:
            continue
        cols = _columns_of(r)
        if "loan_no" not in cols:
            continue
        li = cols.index("loan_no")
        n_all = n_sel = n_mine = n_oth = 0
        counts: dict[str, int] = {}
        small = _Smallest()
        for ln in _loans_of(r, li):
            n_all += 1
            if ln == "":
                continue
            n_sel += 1
            if prefixes:
                if ln.upper().startswith(prefixes):
                    n_mine += 1
                else:
                    n_oth += 1
                    p = _prefix_of(ln)
                    counts[p] = counts.get(p, 0) + 1
                    small.add(ln)
        if prefixes:
            sk = r.prefix_skip if r.prefix_skip and r.prefix_skip.get("rows") else None
            n_other = n_oth + (sk["rows"] if sk else 0)
            if n_other:
                if sk:
                    allc = dict(sk["by_prefix"])
                    for p, c in counts.items():
                        allc[p] = allc.get(p, 0) + c
                    for x in sk["smallest"]:
                        small.add(x)
                else:
                    allc = counts
                found = pd.Series(list(allc.values()), index=list(allc.keys()), dtype="int64") \
                    .sort_values(ascending=False)
                loans = sorted(small.v)[:200]
                desc = ", ".join(f"{p} {n:,}" for p, n in found.head(5).items())
                if not n_mine:
                    issues.append(Issue("ERROR", ck,
                                        f"{r.source_name}: none of its {n_sel + (sk['rows'] if sk else 0):,} "
                                        f"loans start with {'/'.join(prefixes)} (found {desc}). This file belongs to "
                                        f"another product - remove it or pick the right brand.", []))
                else:
                    issues.append(Issue("WARNING", ck,
                                        f"{r.source_name}: {n_other:,} row(s) of another product ignored ({desc}). "
                                        f"Only loans starting with {'/'.join(prefixes)} are used.", loans))
            n_use = n_mine
        else:
            n_use = n_sel
        picked.append((idx, r, cols, n_use, n_use == n_all))

    if not picked:
        return LoadResult(kind, " + ".join(names), None, issues)
    mapping = {}
    for r in results:
        for c, s in (r.mapping or {}).items():
            mapping.setdefault(c, s)
    meta = {"files": names}
    dcol = _DATE_COL.get(kind)

    # one file, every row used, loan text already as compile_inputs makes it: the loader's table is the result
    if len(results) == 1:
        idx, r, cols, n_use, every = picked[0]
        st = r.stored
        if every and st is not None and getattr(st, "loan_exact", False) and (
                kind != "disbursal" or not store.x(f"SELECT 1 FROM {st.table} GROUP BY loan HAVING COUNT(*) > 1 "
                                                   f"LIMIT 1")):
            out = StoredRows(store, st.table, cols, len(st), st.date_col)
            out.loan_exact = True
            return LoadResult(kind, " + ".join(names), None, issues, mapping, meta=meta, stored=out)

    # general path: the rows used, file after file, into one table (+ what the merge needs)
    cols = picked[0][2]
    li = cols.index("loan_no")
    ci = {c: i for i, c in enumerate(cols)}
    t = store.new_table(f"comb_{kind}", extra=("fidx INTEGER", "k TEXT", "rk INTEGER", "st TEXT", "pn TEXT"))
    w = Writer(store, t, n_extra=5)
    with store.tx():
        for idx, r, rcols, _n, _e in picked:
            if rcols != cols:
                raise ValueError("files of one kind must have the same columns")
            for v in _rows_of(r):
                ln = _norm(v[li])
                if ln == "" or (prefixes and not ln.upper().startswith(prefixes)):
                    continue
                if v[li] != ln or type(v[li]) is not str:
                    v = v[:li] + (ln,) + v[li + 1:]
                k = rk = stv = pn = None
                if kind == "collections":
                    k = repr(tuple(str(v[ci[c]]) for c in ("loan_no", "collected_date", "amount", "status")))
                elif kind == "disbursal":
                    stv = _na(v[ci["status"]]) if "status" in ci else None
                    rk = _rank(v[ci["status"]]) if "status" in ci else _rank("")
                    pv = _na(v[ci["pan"]]) if "pan" in ci else None
                    pn = "" if pv is None else str(pv).upper().strip()
                    if stv is not None and not isinstance(stv, str):
                        stv = repr(stv)
                elif kind == "addresses":
                    k = repr(tuple(_na(v[ci[c]]) for c in ("loan_no", "address", "pincode", "state") if c in ci))
                w.add(ln, dord(v[ci[dcol]]) if dcol in ci else None, v, idx, k, rk, stv, pn)
        w.flush()
    n_in = w.n
    con = store.con
    store._seq += 1
    drop = f"drop_{store._seq}"
    con.execute(f"CREATE TABLE {drop} (ord INTEGER PRIMARY KEY)")
    if kind == "collections" and len(results) > 1:
        with store.tx():
            con.execute(f"INSERT INTO {drop} SELECT ord FROM (SELECT ord, ROW_NUMBER() OVER (PARTITION BY k, occ "
                        f"ORDER BY ord) AS rn FROM (SELECT ord, k, ROW_NUMBER() OVER (PARTITION BY k, fidx ORDER BY "
                        f"ord) AS occ FROM {t})) WHERE rn > 1")
        nd = store.x(f"SELECT COUNT(*) FROM {drop}")[0][0]
        if nd:
            issues.append(Issue("INFO", ck, f"{nd:,} payment(s) appeared in more than one collection "
                                              f"file and were counted once.", []))
    elif kind == "disbursal":
        store.index_loan(t)
        store._seq += 1
        ml = f"multi_{store._seq}"
        con.execute(f"CREATE TABLE {ml} (loan TEXT PRIMARY KEY) WITHOUT ROWID")
        with store.tx():
            con.execute(f"INSERT INTO {ml} SELECT loan FROM {t} GROUP BY loan HAVING COUNT(*) > 1")
        n_multi = store.x(f"SELECT COUNT(*) FROM {ml}")[0][0]
        if n_multi and "pan" in ci:
            bad = sorted(x for (x,) in store.x(f"SELECT loan FROM {t} WHERE loan IN (SELECT loan FROM {ml}) AND "
                                               f"pn != '' GROUP BY loan HAVING COUNT(DISTINCT pn) > 1"))
            if bad:
                issues.append(Issue("WARNING", ck, f"{len(bad):,} loan number(s) have DIFFERENT PANs in different "
                                                   f"disbursal files - check in CRM (same PAN on several loans is "
                                                   f"fine; one loan with two PANs is not).", bad[:200]))
        if n_multi:
            conflict = sorted(x for (x,) in store.x(f"SELECT loan FROM {t} WHERE loan IN (SELECT loan FROM {ml}) "
                                                    f"GROUP BY loan HAVING COUNT(DISTINCT st) > 1"))
            issues.append(Issue("INFO" if not conflict else "WARNING", ck,
                                f"{n_multi:,} loan(s) are in more than one disbursal file; "
                                f"the most up-to-date status was used"
                                + (f" ({len(conflict):,} had different statuses)." if conflict else "."),
                                conflict[:200]))
            with store.tx():        # winner per loan: most advanced status, then the later file, then the later row
                con.execute(f"INSERT INTO {drop} SELECT ord FROM (SELECT ord, ROW_NUMBER() OVER (PARTITION BY loan "
                            f"ORDER BY rk DESC, fidx DESC, ord DESC) AS rn FROM {t} WHERE loan IN (SELECT loan FROM "
                            f"{ml})) WHERE rn > 1")
        store.drop(ml)
    elif kind == "addresses" and len(results) > 1:
        with store.tx():
            con.execute(f"INSERT INTO {drop} SELECT ord FROM (SELECT ord, ROW_NUMBER() OVER (PARTITION BY k ORDER BY "
                        f"ord) AS rn FROM {t}) WHERE rn > 1")
    if store.x(f"SELECT 1 FROM {drop} LIMIT 1"):
        with store.tx():
            con.execute(f"DELETE FROM {t} WHERE ord IN (SELECT ord FROM {drop})")
    store.drop(drop)
    n_out = store.x(f"SELECT COUNT(*) FROM {t}")[0][0]
    if len(results) > 1:
        n_loans = store.x(f"SELECT COUNT(DISTINCT loan) FROM {t}")[0][0]
        issues.append(Issue("INFO", ck, f"Combined {len(results)} files: {n_in:,} rows read, {n_out:,} used "
                                          f"({n_loans:,} loans).", []))
    out = StoredRows(store, t, cols, n_out, dcol if dcol in ci else None)
    out.loan_exact = True
    return LoadResult(kind, " + ".join(names), None, issues, mapping, meta=meta, stored=out)
