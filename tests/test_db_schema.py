"""DB_SCHEMA: the app shares a database that already has its own tables (users, runs, ...) and must not read or touch
them. Runs in a subprocess (DB_SCHEMA is read at import). SQLite stand-in: the schema is an ATTACHed database."""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

APP_RUN = textwrap.dedent(r'''
    import sys
    from sqlalchemy import event
    sys.path.insert(0, sys.argv[1])
    from server import db
    @event.listens_for(db.engine, "connect")
    def _attach(conn, _):
        conn.execute(f"ATTACH DATABASE '{sys.argv[2]}' AS cibil_desk")
    from fastapi.testclient import TestClient
    from server.main import app
    from server.api_admin import create_user
    with TestClient(app) as c:                              # startup: init_db() creates the app tables
        with db.SessionLocal() as s:
            create_user(s, "boss@x.com", "Boss", "admin", "A-strong-pass-123")
        h = {"Origin": "http://testserver"}
        assert c.post("/api/login", json={"email": "boss@x.com", "password": "A-strong-pass-123"}, headers=h).status_code == 200
        assert c.post("/api/products", json={"name": "Credit Sure", "prefixes": "CRS"}, headers=h).status_code == 200
        assert "CRS" in [r["brand_key"] for r in c.get("/api/home").json()["rows"]]
        # the existing "users" table has someone with this email -> must NOT be able to log in (separate table)
        assert c.post("/api/login", json={"email": "old@company.com", "password": "x" * 12}, headers=h).status_code == 401
    print("APP-OK")
''')


def _dump(path: Path) -> dict:
    con = sqlite3.connect(path)
    try:
        tables = [r[0] for r in con.execute("select name from sqlite_master where type='table' order by name")]
        return {t: (con.execute(f"select sql from sqlite_master where name='{t}'").fetchone()[0],
                    con.execute(f"select * from {t} order by 1").fetchall()) for t in tables}
    finally:
        con.close()


def test_app_tables_live_in_their_own_schema(tmp_path):
    main_db, schema_db = tmp_path / "customer_insight.db", tmp_path / "cibil_desk.db"
    con = sqlite3.connect(main_db)          # an existing database with its OWN users/runs tables and data
    con.executescript("""
        create table users (id integer primary key, email text, segment text);
        insert into users values (1, 'old@company.com', 'gold'), (2, 'b@company.com', 'silver');
        create table runs (id integer primary key, note text);
        insert into runs values (7, 'existing run');
        create table customer_scores (customer_id integer, score integer);
        insert into customer_scores values (101, 720);
    """)
    con.commit()
    con.close()
    before = _dump(main_db)

    env = {**os.environ, "DB_SCHEMA": "cibil_desk", "DATABASE_URL": f"sqlite:///{main_db.as_posix()}", "ENV": "dev"}
    r = subprocess.run([sys.executable, "-c", APP_RUN, str(ROOT), schema_db.as_posix()], env=env, cwd=tmp_path,
                       capture_output=True, text=True, timeout=120)
    assert "APP-OK" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]

    assert _dump(main_db) == before                                   # existing tables + data untouched
    app_tables = set(_dump(schema_db))
    assert {"users", "runs", "audit_log", "login_attempts", "products"} <= app_tables
    assert _dump(schema_db)["products"][1][0][1] == "CRS"              # app data went to the app schema


def test_bad_schema_name_refused():
    env = {**os.environ, "DB_SCHEMA": "cibil; drop table users"}
    r = subprocess.run([sys.executable, "-c", f"import sys; sys.path.insert(0, {str(ROOT)!r}); import server.db"],
                       env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode != 0 and "DB_SCHEMA must be" in r.stderr
