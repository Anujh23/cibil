"""
Temporary on-disk store for ONE run, so a big run does not hold its rows in RAM.

Rows of the uploaded files (and the rows of the file being made) go into a SQLite file in a fresh temp folder; only
small chunks are in memory at any time. The folder is deleted when the run ends - also when it fails
(`with RunStore() as st: ...`). Customer data is only ever written here: never to Postgres, never to the log.

Tables all have the same shape: (ord INTEGER PRIMARY KEY, loan TEXT, dord INTEGER, data BLOB [, extra columns])
  ord  = row order (0, 1, 2 ... in the order the rows were read)
  loan = the row's loan number as the engine keys it (text, stripped; "" when blank)
  dord = date.toordinal() of the kind's date column (disbursal / collection date) or NULL - for min/max without
         reading every row
  data = pickle of the row's values (a tuple in `columns` order; output rows: the row dict)
"""
from __future__ import annotations

import os
import pickle
import shutil
import sqlite3
import tempfile
from contextlib import contextmanager
from datetime import date
from typing import Any, Iterator

_P = pickle.HIGHEST_PROTOCOL
_dumps, _loads = pickle.dumps, pickle.loads
PAGE = 2_000          # rows per read query (every query is read to the end: no statement is left open)
FLUSH = 2_000         # rows per insert batch


def skey(v: Any) -> str:
    """The engine's loan-number text (engine._s): "" for None / NaN / NaT / blank text, else str(v).strip()."""
    if v is None:
        return ""
    if isinstance(v, float):
        return "" if v != v else str(v).strip()
    if isinstance(v, str):
        return v.strip()
    try:
        import pandas as pd
        if v is pd.NaT:
            return ""
    except Exception:  # noqa: BLE001
        pass
    return str(v).strip()


def remove_stale(max_age_s: float = 6 * 3600, base_dir: str | None = None) -> int:
    """Delete run folders left behind by a process that was killed (e.g. out of memory) - older than max_age_s,
    so never one a running request still uses. -> number of folders removed."""
    import time
    root = base_dir or tempfile.gettempdir()
    n = 0
    try:
        names = os.listdir(root)
    except OSError:
        return 0
    for name in names:
        if not name.startswith("cibil_run_"):
            continue
        d = os.path.join(root, name)
        try:
            if os.path.isdir(d) and time.time() - os.path.getmtime(d) > max_age_s:
                shutil.rmtree(d, ignore_errors=True)
                n += 1
        except OSError:
            pass
    return n


def dord(v: Any) -> int | None:
    return v.toordinal() if type(v) is date else None


class RunStore:
    """One run's temp SQLite file. Use as a context manager; close() deletes the folder."""

    def __init__(self, base_dir: str | None = None):
        self.dir = tempfile.mkdtemp(prefix="cibil_run_", dir=base_dir)
        self.path = os.path.join(self.dir, "run.sqlite")
        try:
            con = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
            for p in ("journal_mode=OFF", "synchronous=OFF", "cache_size=-16000", "temp_store=FILE",
                      "locking_mode=EXCLUSIVE"):
                con.execute("PRAGMA " + p).fetchall()
        except Exception:
            shutil.rmtree(self.dir, ignore_errors=True)
            raise
        self.con = con
        self._seq = 0
        self._depth = 0
        self.closed = False

    # -- lifetime
    def __enter__(self) -> "RunStore":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            self.con.close()
        finally:
            shutil.rmtree(self.dir, ignore_errors=True)

    def __del__(self):        # last resort; the run's `with` block normally closed it already
        try:
            self.close()
        except Exception:  # noqa: BLE001
            pass

    # -- helpers
    def disk_bytes(self) -> int:
        n = 0
        for f in os.listdir(self.dir):
            try:
                n += os.path.getsize(os.path.join(self.dir, f))
            except OSError:
                pass
        return n

    def file_path(self, name: str) -> str:
        return os.path.join(self.dir, name)

    def x(self, sql: str, params=()) -> list:
        """Run one statement and read it to the end."""
        return self.con.execute(sql, params).fetchall()

    @contextmanager
    def tx(self):
        """One transaction around many writes (nested calls join the outer one)."""
        if self._depth == 0:
            self.con.execute("BEGIN")
        self._depth += 1
        try:
            yield self
        finally:
            self._depth -= 1
            if self._depth == 0:
                self.con.execute("COMMIT")

    def new_table(self, base: str, extra: tuple[str, ...] = ()) -> str:
        self._seq += 1
        t = f"{base}_{self._seq}"
        cols = "".join(f", {c}" for c in extra)
        self.con.execute(f"CREATE TABLE {t} (ord INTEGER PRIMARY KEY, loan TEXT, dord INTEGER, data BLOB{cols})")
        return t

    def drop(self, table: str) -> None:
        self.con.execute(f"DROP TABLE IF EXISTS {table}")

    def index_loan(self, table: str) -> None:
        self.con.execute(f"CREATE INDEX IF NOT EXISTS ix_{table} ON {table}(loan, ord)")

    def pages(self, table: str, cols: str = "ord, data", where: str = "", params=()) -> Iterator[tuple]:
        """Rows of a table in `ord` order, a page at a time (every query is read to the end)."""
        last = -1
        w = f" AND ({where})" if where else ""
        sql = f"SELECT {cols} FROM {table} WHERE ord > ?{w} ORDER BY ord LIMIT {PAGE}"
        assert cols.split(",")[0].strip() == "ord"
        while True:
            page = self.con.execute(sql, (last, *params)).fetchall()
            if not page:
                return
            yield from page
            if len(page) < PAGE:
                return
            last = page[-1][0]


class Writer:
    """Buffered appends to a table: add(loan, dord, values, *extra)."""

    def __init__(self, store: RunStore, table: str, n_extra: int = 0):
        self.store, self.table = store, table
        self.sql = f"INSERT INTO {table} VALUES ({', '.join(['?'] * (4 + n_extra))})"
        self.buf: list[tuple] = []
        self.n = 0

    def add(self, loan: str, d: int | None, values: Any, *extra) -> None:
        self.buf.append((self.n, loan, d, _dumps(values, _P), *extra))
        self.n += 1
        if len(self.buf) >= FLUSH:
            self.flush()

    def flush(self) -> None:
        if self.buf:
            with self.store.tx():
                self.store.con.executemany(self.sql, self.buf)
            self.buf.clear()


class SeenSet:
    """Set of texts on disk (add -> True the first time a text is added)."""

    def __init__(self, store: RunStore):
        self.store = store
        store._seq += 1
        self.t = f"seen_{store._seq}"
        store.con.execute(f"CREATE TABLE {self.t} (k TEXT PRIMARY KEY) WITHOUT ROWID")

    def add(self, k: str) -> bool:
        return self.store.con.execute(f"INSERT OR IGNORE INTO {self.t} VALUES (?)", (k,)).rowcount == 1


class StoredRows:
    """A loader's / compile_inputs' rows kept in a RunStore (LoadResult.stored). Values are exactly what the
    in-memory DataFrame would hold (row tuples in `columns` order)."""

    def __init__(self, store: RunStore, table: str, columns: list[str], n: int, date_col: str | None = None):
        self.store, self.table, self.columns, self.n, self.date_col = store, table, list(columns), n, date_col

    def __len__(self) -> int:
        return self.n

    def rows(self) -> Iterator[tuple]:
        for _o, b in self.store.pages(self.table, "ord, data"):
            yield _loads(b)

    def rows_with(self) -> Iterator[tuple[int, str, int | None, tuple]]:
        """(ord, loan key, date ordinal, values)."""
        for o, ln, d, b in self.store.pages(self.table, "ord, loan, dord, data"):
            yield o, ln, d, _loads(b)

    def loans(self) -> Iterator[str]:
        for _o, ln in self.store.pages(self.table, "ord, loan"):
            yield ln

    def column(self, name: str) -> Iterator[Any]:
        i = self.columns.index(name)
        for r in self.rows():
            yield r[i]

    def date_minmax(self) -> tuple[date | None, date | None]:
        lo, hi = self.store.x(f"SELECT MIN(dord), MAX(dord) FROM {self.table} WHERE dord IS NOT NULL")[0]
        return (date.fromordinal(lo) if lo is not None else None, date.fromordinal(hi) if hi is not None else None)


class Row:
    """Read-only row (same as engine._Row): values in a tuple + column index shared by every row of a table."""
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


class Lookup:
    """engine.by_loan's dict, on disk: loan number -> first row of that loan (multi=False) or all its rows in file
    order (multi=True). Keys: loan numbers starting with one of `prefixes`, in order of first appearance."""

    def __init__(self, sr: StoredRows, prefixes: tuple[str, ...], multi: bool, conv=None, row_cls=Row):
        self.st, self.t, self.multi, self.conv, self.row_cls = sr.store, sr.table, multi, conv, row_cls
        self.prefixes = prefixes
        cols = sr.columns
        self.ix = {k: n for n, k in enumerate(cols)}
        st = self.st
        st.index_loan(self.t)
        st._seq += 1
        self.ft = f"first_{st._seq}"
        st.con.execute(f"CREATE TABLE {self.ft} (f INTEGER PRIMARY KEY, loan TEXT)")
        st.con.execute(f"INSERT INTO {self.ft} SELECT MIN(ord), loan FROM {self.t} WHERE loan != '' GROUP BY loan")
        self._n = None
        self._lk, self._lv = _MISSING, None
        self._one = f"SELECT data FROM {self.t} WHERE loan = ? ORDER BY ord LIMIT 1"
        self._all = f"SELECT data FROM {self.t} WHERE loan = ? ORDER BY ord"
        self._has = f"SELECT 1 FROM {self.t} WHERE loan = ? LIMIT 1"

    def _ok(self, k) -> bool:
        return isinstance(k, str) and bool(k) and k.upper().startswith(self.prefixes)

    def _row(self, b):
        v = _loads(b)
        if self.conv is not None:
            v = tuple(self.conv(x) for x in v)
        return self.row_cls(self.ix, v)

    def get(self, k, default=None):
        if not self._ok(k):
            return default
        if self.multi:
            got = self.st.con.execute(self._all, (k,)).fetchall()
            return [self._row(b) for (b,) in got] if got else default
        if k != self._lk:             # the engine asks for the same loan several times in a row
            got = self.st.con.execute(self._one, (k,)).fetchall()
            self._lk, self._lv = k, (self._row(got[0][0]) if got else None)
        return default if self._lv is None else self._lv

    def __getitem__(self, k):
        v = self.get(k, _MISSING)
        if v is _MISSING:
            raise KeyError(k)
        return v

    def __contains__(self, k) -> bool:
        return self._ok(k) and bool(self.st.con.execute(self._has, (k,)).fetchall())

    def keys(self) -> Iterator[str]:
        for _f, k in self._first_pages():
            if self._ok(k):
                yield k

    def _first_pages(self):
        last = -1
        sql = f"SELECT f, loan FROM {self.ft} WHERE f > ? ORDER BY f LIMIT {PAGE}"
        while True:
            page = self.st.con.execute(sql, (last,)).fetchall()
            if not page:
                return
            yield from page
            if len(page) < PAGE:
                return
            last = page[-1][0]

    def items(self) -> Iterator[tuple[str, Any]]:
        if self.multi:
            for _f, k in self._first_pages():
                if self._ok(k):
                    yield k, self.get(k)
            return
        last = -1
        sql = (f"SELECT f.f, f.loan, t.data FROM {self.ft} f JOIN {self.t} t ON t.ord = f.f "
               f"WHERE f.f > ? ORDER BY f.f LIMIT {PAGE}")
        while True:
            page = self.st.con.execute(sql, (last,)).fetchall()
            if not page:
                return
            for _f, k, b in page:
                if self._ok(k):
                    yield k, self._row(b)
            if len(page) < PAGE:
                return
            last = page[-1][0]

    def __iter__(self):
        return self.keys()

    def __len__(self) -> int:
        if self._n is None:
            self._n = sum(1 for _ in self.keys())
        return self._n

    def __bool__(self) -> bool:
        return len(self) > 0


_MISSING = object()


class OutRows:
    """The rows of the file being made (dicts), on disk, in order: append, len, iterate, [i], [a:b],
    last row of an account. Iterating reads them back a page at a time."""

    def __init__(self, store: RunStore, acc_key: str):
        self.st, self.acc_key = store, acc_key
        self.t = store.new_table("out", extra=("pan TEXT",))
        self.w = Writer(store, self.t, n_extra=1)
        self._indexed = False

    def append(self, r: dict, pan: str = "") -> None:
        self.w.add(r[self.acc_key], None, r, pan)

    def _sync(self) -> None:
        self.w.flush()

    def __len__(self) -> int:
        return self.w.n

    def __bool__(self) -> bool:
        return self.w.n > 0

    def __iter__(self) -> Iterator[dict]:
        self._sync()
        for _o, b in self.st.pages(self.t, "ord, data"):
            yield _loads(b)

    def __getitem__(self, i):
        self._sync()
        n = self.w.n
        if isinstance(i, slice):
            a, b, step = i.indices(n)
            if step != 1:
                return [self[j] for j in range(a, b, step)]
            if b <= a:
                return []
            got = self.st.x(f"SELECT data FROM {self.t} WHERE ord >= ? AND ord < ? ORDER BY ord", (a, b))
            return [_loads(x) for (x,) in got]
        if i < 0:
            i += n
        if not 0 <= i < n:
            raise IndexError(i)
        return _loads(self.st.x(f"SELECT data FROM {self.t} WHERE ord = ?", (i,))[0][0])

    def last_of(self, acc: str):
        """The last row of this account (like {acc: row for row in rows}[acc]) or None."""
        self._sync()
        if not self._indexed:
            self.st.index_loan(self.t)
            self._indexed = True
        got = self.st.x(f"SELECT data FROM {self.t} WHERE loan = ? ORDER BY ord DESC LIMIT 1", (acc,))
        return _loads(got[0][0]) if got else None

    def dup_accounts(self) -> list[str]:
        self._sync()
        return [a for (a,) in self.st.x(f"SELECT loan FROM {self.t} GROUP BY loan HAVING COUNT(*) > 1")]

    def repeat_pans(self) -> int:
        self._sync()
        return self.st.x(f"SELECT COUNT(*) FROM (SELECT pan FROM {self.t} WHERE pan != '' GROUP BY pan "
                         f"HAVING COUNT(*) > 1)")[0][0]

    def accounts(self) -> set[str]:
        self._sync()
        return {a for (_o, a) in self.st.pages(self.t, "ord, loan")}
