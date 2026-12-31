"""API tests. Synthetic data for logic; real-data regression is skipped when the local files are absent."""
from __future__ import annotations

import base64
import io
import json
import os
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

os.environ["DATABASE_URL"] = "sqlite://"          # in-memory
os.environ["ENV"] = "dev"
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import openpyxl
import pandas as pd
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from cibil_core import inputs
from cibil_core.schema import BuildResult
from server import auth, db as dbmod
from server import api_runs
from server.db import Base, SessionLocal, engine as db_engine
from server.main import app
from server.models import Run, User

ORIGIN = {"Origin": "http://testserver"}
PW = "correct-horse-1"
GOLDEN = ROOT / "golden" / "GOLDEN_LR_ME_30112026.xlsx"       # verified LR ME file; customer data, git/docker-ignored
LR = ROOT / "LR_inputs"
REAL = {"prev": ROOT / "Consumer_W3_23112026_NB37940001_CPLR.xlsx",
        "disb": LR / "Lending Rupee_Disbursed_Reporting_Data (8).xlsx",
        "coll": LR / "Lending Rupee_Collection_Reporting_Data (7).xlsx",
        "addr": LR / "Lending Rupee_CIBIL_Report (1).xlsx"}


# ------------------------------------------------------------------ fixtures
@pytest.fixture(autouse=True)
def fresh_db():
    Base.metadata.drop_all(db_engine)
    Base.metadata.create_all(db_engine)
    yield


def add_user(email="u@x.com", name="Una User", role="user", pw=PW, active=True) -> User:
    from server.api_admin import create_user
    with SessionLocal() as s:
        u = create_user(s, email, name, role, pw)
        if not active:
            u.is_active = False
            s.commit()
        return u


@pytest.fixture
def client():
    with TestClient(app) as c:
        c.headers.update(ORIGIN)
        yield c


def login(c, email="u@x.com", pw=PW):
    return c.post("/api/login", json={"email": email, "password": pw})


@pytest.fixture
def user_c(client):
    add_user()
    assert login(client).status_code == 200
    return client


@pytest.fixture
def admin_c(client):
    add_user("a@x.com", "Ada Admin", "admin")
    assert login(client, "a@x.com").status_code == 200
    return client


# ------------------------------------------------------------------ auth
def test_login_ok_and_fail(client):
    add_user()
    assert client.get("/api/me").status_code == 401
    bad = login(client, pw="wrong-password")
    assert bad.status_code == 401 and "Wrong" in bad.json()["detail"]
    assert login(client, "nobody@x.com").status_code == 401
    r = login(client)
    assert r.status_code == 200 and r.json()["role"] == "user"
    assert client.get("/api/me").json()["email"] == "u@x.com"
    sc = r.headers["set-cookie"].lower()
    assert "httponly" in sc and "samesite=strict" in sc
    assert client.post("/api/logout").status_code == 200
    assert client.get("/api/me").status_code == 401


def test_disabled_user_cannot_login_or_continue(client):
    u = add_user()
    login(client)
    with SessionLocal() as s:
        s.get(User, u.id).is_active = False
        s.commit()
    assert client.get("/api/me").status_code == 401
    assert login(client).status_code == 401


def test_rate_limit(client):
    add_user()
    for _ in range(5):
        assert login(client, pw="bad-bad-bad-bad").status_code == 401
    assert login(client, pw="bad-bad-bad-bad").status_code == 429
    assert login(client).status_code == 429           # right password is blocked too while locked


def test_idle_timeout(user_c, monkeypatch):
    t0 = auth.now()
    monkeypatch.setattr(auth, "now", lambda: t0 + 29 * 60)
    assert user_c.get("/api/me").status_code == 200        # refreshes the sliding window
    monkeypatch.setattr(auth, "now", lambda: t0 + 29 * 60 + 29 * 60)
    assert user_c.get("/api/me").status_code == 200
    monkeypatch.setattr(auth, "now", lambda: t0 + 29 * 60 + 29 * 60 + 31 * 60)
    assert user_c.get("/api/me").status_code == 401


def test_tampered_cookie_rejected(user_c):
    user_c.cookies.clear()
    user_c.cookies.set("cibil_session", "garbage.token")
    assert user_c.get("/api/me").status_code == 401


def test_admin_only_routes(user_c):
    assert user_c.get("/api/admin/users").status_code == 403
    r = user_c.post("/api/admin/users", json={"email": "n@x.com", "name": "N", "role": "user", "password": PW})
    assert r.status_code == 403


def test_admin_user_management(admin_c):
    r = admin_c.post("/api/admin/users", json={"email": "N@x.com", "name": "New", "role": "user", "password": PW})
    assert r.status_code == 200 and r.json()["email"] == "n@x.com"
    uid = r.json()["id"]
    assert admin_c.post("/api/admin/users", json={"email": "n@x.com", "name": "x", "password": PW}).status_code == 422
    assert admin_c.post("/api/admin/users", json={"email": "q@x.com", "name": "x", "password": "short"}).status_code == 422
    assert [u["email"] for u in admin_c.get("/api/admin/users").json()["users"]] == ["a@x.com", "n@x.com"]
    # reset password kills old password; disable blocks login
    assert admin_c.post(f"/api/admin/users/{uid}/reset-password", json={"password": "another-pass-9"}).status_code == 200
    with TestClient(app) as c2:
        c2.headers.update(ORIGIN)
        assert login(c2, "n@x.com").status_code == 401
        assert login(c2, "n@x.com", "another-pass-9").status_code == 200
        assert admin_c.post(f"/api/admin/users/{uid}/disable").status_code == 200
        assert c2.get("/api/me").status_code == 401
    me = admin_c.get("/api/me").json()["id"]
    assert admin_c.post(f"/api/admin/users/{me}/disable").status_code == 400


def test_origin_check(client):
    add_user()
    c = TestClient(app)                                   # no default Origin header
    assert c.post("/api/login", json={"email": "u@x.com", "password": PW}).status_code == 403
    assert c.post("/api/login", json={"email": "u@x.com", "password": PW},
                  headers={"Origin": "https://evil.example"}).status_code == 403
    assert c.post("/api/login", json={"email": "u@x.com", "password": PW}, headers=ORIGIN).status_code == 200
    assert c.get("/api/me").status_code == 200            # GET needs no Origin


def test_headers_and_static_gate(client):
    r = client.get("/login.html")
    assert r.status_code == 200
    assert "script-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["x-frame-options"] == "DENY" and r.headers["cache-control"] == "no-store"
    assert client.get("/public/login.js").status_code == 200
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/login.html"
    assert client.get("/js/app.js", follow_redirects=False).status_code == 302
    assert client.get("/api/nope").status_code == 404
    assert client.get("/docs").status_code in (302, 404)
    assert client.get("/openapi.json").status_code in (302, 404)
    add_user()
    login(client)
    assert client.get("/").status_code == 200
    assert client.get("/api/me").headers["cache-control"] == "no-store"
    assert client.get("/%2e%2e/%2e%2e/server/db.py", follow_redirects=False).status_code in (302, 404)


def test_static_assets_gated_and_content_types(client):
    assets = ["/css/app.css", "/js/util.js", "/js/api.js", "/js/app.js", "/js/view-home.js", "/js/view-wizard.js",
              "/js/view-review.js", "/js/view-history.js", "/js/view-admin.js"]
    for a in assets:
        r = client.get(a, follow_redirects=False)
        assert r.status_code == 302 and r.headers["location"] == "/login.html", a
    for a in ("/login.html", "/public/login.js", "/public/login.css"):      # public: needed before login
        assert client.get(a).status_code == 200, a
    add_user()
    login(client)
    for a in assets:
        r = client.get(a)
        assert r.status_code == 200, a
        want = "text/css" if a.endswith(".css") else "text/javascript"
        assert want in r.headers["content-type"], (a, r.headers["content-type"])
    html = client.get("/").text
    assert "<script>" not in html and " onclick=" not in html and "style=" not in html
    for a in assets:
        assert a in html or a == "/css/app.css" and a in html


def test_bootstrap_admin_login_always_works(client, monkeypatch):
    from server import main as srv
    monkeypatch.setenv("BOOTSTRAP_ADMIN_EMAIL", "Boss@X.com")
    monkeypatch.setenv("BOOTSTRAP_ADMIN_PASSWORD", "short")
    assert srv.bootstrap_admin() is None                                  # weak password -> refused, nothing made
    monkeypatch.setenv("BOOTSTRAP_ADMIN_PASSWORD", PW)
    assert srv.bootstrap_admin() == "boss@x.com"                          # created
    assert login(client, "boss@x.com").status_code == 200 and client.get("/api/me").json()["role"] == "admin"
    with SessionLocal() as s:
        h1 = s.scalar(text("select password_hash from users where email='boss@x.com'"))
    assert srv.bootstrap_admin() == "boss@x.com"                          # restart, same password -> untouched
    with SessionLocal() as s:
        assert s.scalar(text("select password_hash from users where email='boss@x.com'")) == h1
        s.execute(text("update users set role='user', is_active=0 where email='boss@x.com'"))
        s.commit()
    client.cookies.clear()
    for _ in range(5):
        login(client, "boss@x.com", "wrong-password-123")
    assert login(client, "boss@x.com").status_code == 429                 # locked out
    monkeypatch.setenv("BOOTSTRAP_ADMIN_PASSWORD", "  A-new-strong-pass-99 " + chr(10))
    assert srv.bootstrap_admin() == "boss@x.com"                          # restart: password reset (trimmed), unlocked
    assert login(client, "boss@x.com").status_code == 401
    assert login(client, "boss@x.com", "A-new-strong-pass-99").status_code == 200
    assert client.get("/api/me").json()["role"] == "admin"
    monkeypatch.delenv("BOOTSTRAP_ADMIN_PASSWORD")
    assert srv.bootstrap_admin() is None                                  # setting removed -> nothing happens


def test_upload_cap(user_c):
    from server.api_files import MAX_UPLOAD, MAX_UPLOAD_MB
    assert MAX_UPLOAD_MB == 0 and MAX_UPLOAD is None                     # default: no limit
    assert user_c.get("/api/brands").json()["max_upload_mb"] == 0
    for mb in (61, 600, 5000):                                           # the old 60 MB / 500 MB caps are gone
        ok = user_c.post("/api/files/inspect", data={"kind": "disbursal"}, files={"file": ("a.csv", b"x")},
                         headers={"Content-Length": str(mb * 1024 * 1024), **ORIGIN})
        assert ok.status_code != 413


def test_upload_cap_when_set(monkeypatch):
    import subprocess, sys
    code = ("import os; os.environ['DATABASE_URL']='sqlite://'; from fastapi.testclient import TestClient; "
            "from server.main import app; c = TestClient(app); "
            "r = c.post('/api/files/inspect', files={'file': ('a.csv', b'x')}, "
            "headers={'Origin': 'http://testserver', 'Content-Length': str(120 * 1024 * 1024 + 1)}); "
            "print(r.status_code, r.json()['detail'])")
    out = subprocess.run([sys.executable, "-c", code], env={**os.environ, "MAX_UPLOAD_MB": "120"},
                         capture_output=True, text=True, cwd=ROOT)
    assert out.stdout.strip().splitlines()[-1] == "413 Upload too large (max 120 MB per request).", out.stderr[-500:]


def test_upload_limit_setting_checked():
    import subprocess, sys
    code = "import server.api_files as a; print(a.MAX_UPLOAD_MB, a.MAX_UPLOAD)"
    env = {**os.environ, "MAX_UPLOAD_MB": "120"}
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, cwd=ROOT)
    assert out.stdout.strip() == f"120 {120 * 1024 * 1024}"
    env["MAX_UPLOAD_MB"] = "0"                                         # 0 = no limit
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, cwd=ROOT)
    assert out.stdout.strip() == "0 None"
    no_cap = ("import os; os.environ['DATABASE_URL']='sqlite://'; from fastapi.testclient import TestClient; "
              "from server.main import app; c = TestClient(app); "
              "r = c.post('/api/files/inspect', files={'file': ('a.csv', b'x')}, "
              "headers={'Origin': 'http://testserver', 'Content-Length': str(5000 * 1024 * 1024)}); print(r.status_code)")
    out = subprocess.run([sys.executable, "-c", no_cap], env=env, capture_output=True, text=True, cwd=ROOT)
    assert out.stdout.strip().splitlines()[-1] == "401", out.stderr[-500:]   # past any size gate (not 413): login next
    env["MAX_UPLOAD_MB"] = "lots"
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, cwd=ROOT)
    assert out.returncode != 0 and "MAX_UPLOAD_MB" in out.stderr


def test_upload_refused_before_body_when_not_signed_in(client, monkeypatch):
    import starlette.requests
    from server import api_files

    def boom(*a, **k):
        raise AssertionError("the upload body was read")
    monkeypatch.setattr(starlette.requests.Request, "_get_form", boom)     # FastAPI parses multipart through this
    monkeypatch.setattr(api_files, "read_upload", boom)
    big = {"file": ("a.csv", b"x" * (2 * 1024 * 1024))}
    for path in ("/api/files/inspect", "/api/runs", "/api/runs/1/mark-uploaded"):
        r = client.post(path, data={"kind": "disbursal"}, files=big)
        assert r.status_code == 401 and r.json()["detail"] == "Please log in.", path
    client.cookies.set(auth.COOKIE, "forged-token")
    assert client.post("/api/files/inspect", data={"kind": "disbursal"}, files=big).status_code == 401
    assert client.post("/api/login", json={"email": "x@x.com", "password": "nope-nope-nope"}).status_code == 401  # JSON: untouched


def test_upload_view_streams_from_disk(user_c):
    import hashlib

    from server.api_files import Upload
    body = ("Loan No,Disbursal Date\n" + "".join(f"LDR{i},01-11-2026\n" for i in range(120_000))).encode()
    assert len(body) > 2 * 1024 * 1024                                  # past Starlette's 1 MB in-memory spool
    r = user_c.post("/api/files/inspect", data={"kind": "disbursal", "brand": "LR"}, files={"file": ("big.csv", body)})
    assert r.status_code == 200, r.text[:300]
    j = r.json()
    assert j["size"] == len(body) and j["sha256"] == hashlib.sha256(body).hexdigest() and j["name"] == "big.csv"
    v = Upload(io.BytesIO(body), "big.csv")
    assert (v.size, v.sha256) == (len(body), hashlib.sha256(body).hexdigest()) and v.tell() == 0
    txt = io.TextIOWrapper(io.BufferedReader(v), encoding="utf-8", newline="")
    assert txt.readline() == "Loan No,Disbursal Date\n"
    txt.close()                                                          # closing a wrapper must not close the upload
    v.seek(0)
    assert v.read(7) == b"Loan No" and not v.closed and v.readable() and v.seekable()


def test_prod_requires_secret(monkeypatch):
    monkeypatch.setenv("ENV", "prod")
    monkeypatch.delenv("SECRET_KEY", raising=False)
    with pytest.raises(RuntimeError):
        auth.secret_key()


# ------------------------------------------------------------------ synthetic data
PAN, MOB, NAME = "QWERT9876Z", "9123456780", "Zorblax Testname"


def make_prev(ddmmyyyy: str, member="NB00000001", loans=("LDR100", "LDR101")) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Data Submission Form"
    ws["A6"], ws["B6"], ws["C6"], ws["D6"] = member, "TESTBRAND", "ME", ddmmyyyy
    for j, h in enumerate(inputs.STANDARD_TEMPLATE_HEADERS, start=1):
        ws.cell(row=10, column=j, value=h)
    hdr = inputs.STANDARD_TEMPLATE_HEADERS
    for i, ln in enumerate(loans):
        ws.cell(row=11 + i, column=hdr.index("Curr/New Account No") + 1, value=ln)
        ws.cell(row=11 + i, column=hdr.index("Account Type") + 1, value="69")
    b = io.BytesIO()
    wb.save(b)
    return b.getvalue()


def xlsx(df: pd.DataFrame) -> bytes:
    b = io.BytesIO()
    df.to_excel(b, index=False)
    return b.getvalue()


def disb(max_date="2026-11-30") -> bytes:
    return xlsx(pd.DataFrame({
        "Loan No": ["LDR100", "LDR101", "LDR102"], "Disbursal Date": ["2026-11-01", "2026-11-02", max_date],
        "Loan Amount": [5000, 6000, 7000], "Repay Date": ["2026-11-20"] * 3, "Status": ["Disbursed"] * 3,
        "ROI": [0.01] * 3, "Tenure": [15] * 3, "Name": [NAME] * 3, "DOB": ["1990-01-01"] * 3, "Gender": ["Male"] * 3,
        "Mobile": [MOB] * 3, "Pancard": [PAN] * 3}))


def coll(max_date="2026-11-29") -> bytes:
    return xlsx(pd.DataFrame({"Loan No": ["LDR100"], "Collected Date": [max_date], "Collected Amount": [100],
                              "Status": ["success"]}))


def addr() -> bytes:
    return xlsx(pd.DataFrame({"Loan No": ["LDR100", "LDR101", "LDR102"], "Address": ["1 Fake Road"] * 3,
                              "Pincode": ["560001"] * 3, "State": ["Karnataka"] * 3}))


def fake_build_factory(monkeypatch, out_prev_date="30112026", spec_failed=0, dup=0, output_tag="a", **summary):
    """Replace only engine.build: valid previous-style bytes as the 'output' so it can be a later base file."""
    def fake(profile, prev, d, c, a, asof, cycle, sample):
        data = make_prev(asof.strftime("%d%m%Y"), loans=("LDR100", "LDR101", "LDR" + output_tag.upper()))
        s = {"rows": 3, "open": 3, "closed": 0, "settled": 0, "written_off": 0, "carried_forward": 2, "new_loans": 1,
             "overdue_rows": 0, "duplicate_loans": dup, "pan_conflicts": 0, "left_out": 0, "spec_failed": spec_failed}
        s.update(summary)
        return BuildResult(header={}, rows=[{"Curr/New Account No": "LDR100", "Consumer Name": NAME, "PAN": PAN}],
                           summary=s, checklist=pd.DataFrame({"Group": ["A"], "Loan No": ["LDR100"], "Mobile": [MOB]}),
                           issues=[], template_xlsx=data, checklist_xlsx=b"CL", queries_xlsx=b"",
                           spec_report={"checks": 10, "passed": 10 - spec_failed, "failed": spec_failed, "warnings": 0,
                                        "failures": pd.DataFrame()},
                           output_name=f"Consumer_ME_{asof:%d%m%Y}_NB00000001_LR.xlsx",
                           missed=pd.DataFrame(), not_in_disbursal=pd.DataFrame(), ignored_closed=pd.DataFrame(),
                           queries=pd.DataFrame())
    monkeypatch.setattr(api_runs.engine, "build", fake)


def post_run(c, prev=None, report_date="2026-11-30", cycle="ME", brand="LR", sample="", disbursal=None, collections=None,
             overrides="", prev_name="prev.xlsx", addresses=None):
    prev = prev if prev is not None else make_prev("23112026")
    files = [("previous", (prev_name, prev, "application/octet-stream")),
             ("disbursal", ("d.xlsx", disbursal or disb(), "application/octet-stream")),
             ("collections", ("c.xlsx", collections or coll(), "application/octet-stream")),
             ("addresses", ("a.xlsx", addresses or addr(), "application/octet-stream"))]
    return c.post("/api/runs", data={"brand": brand, "report_date": report_date, "cycle": cycle, "sample_loans": sample,
                                     "overrides": overrides}, files=files)


@pytest.fixture
def clock(monkeypatch):
    monkeypatch.setattr(api_runs, "today", lambda: date(2026, 12, 9))


# ------------------------------------------------------------------ inspect
def test_inspect_previous_and_disbursal(user_c):
    r = user_c.post("/api/files/inspect", data={"kind": "previous", "brand": "LR"},
                    files={"file": ("Consumer_ME_23112026_NB1_LR.xlsx", make_prev("23112026"))})
    j = r.json()
    assert r.status_code == 200 and j["meta"]["member_id"] == "NB00000001" and j["meta"]["date_reported"] == "2026-11-23"
    assert j["detected_brand"]["prefixes"] == ["LDR"] and len(j["sha256"]) == 64
    r = user_c.post("/api/files/inspect", data={"kind": "disbursal", "brand": "LR"}, files={"file": ("d.xlsx", disb())})
    j = r.json()
    assert j["rows"] == 3 and j["date_range"] == {"min": "2026-11-01", "max": "2026-11-30"} and j["mapping"]["loan_no"] == "Loan No"
    r = user_c.post("/api/files/inspect", data={"kind": "collections", "brand": "CWL"}, files={"file": ("c.xlsx", coll())})
    assert r.json()["status"] == "errors"          # none of its loans start with CWL
    r = user_c.post("/api/files/inspect", data={"kind": "disbursal"}, files={"file": ("x.csv", b"a,b\n1,2\n")})
    assert r.status_code == 200 and r.json()["status"] == "errors" and r.json()["missing_required"]
    assert user_c.post("/api/files/inspect", data={"kind": "bogus"}, files={"file": ("x", b"1")}).status_code == 422


def test_inspect_requires_login(client):
    assert client.post("/api/files/inspect", data={"kind": "disbursal"}, files={"file": ("x", b"1")}).status_code == 401


# ------------------------------------------------------------------ run flow (fake build)
def test_run_ok_and_no_pii_in_db(user_c, monkeypatch, clock):
    fake_build_factory(monkeypatch)
    r = post_run(user_c)
    j = r.json()
    assert r.status_code == 200, j
    assert j["run"]["status"] == "draft" and j["blockers"] == []
    assert base64.b64decode(j["files"]["cibil"]["b64"])[:2] == b"PK"
    assert any(w["code"] == "no_uploaded_run" and w["level"] == "INFO" for w in j["warnings"])
    # masking in tables
    assert j["tables"]["checklist"]["rows"][0][2] == "91xxxxxx80"
    # DB scan: nothing customer-ish anywhere
    dump = _dump_db().lower()
    for needle in (PAN, MOB, NAME, "fake road", "ldr100"):
        assert needle.lower() not in dump, needle


def test_run_inputs_have_date_ranges_and_home_file(user_c, monkeypatch, clock):
    monkeypatch.setenv("TRACK_FROM", "2026-01")
    fake_build_factory(monkeypatch)
    j = post_run(user_c).json()
    ins = {i["kind"]: i for i in user_c.get(f"/api/runs/{j['run']['id']}").json()["inputs"]}
    assert ins["disbursal"]["rows"] == 3 and ins["disbursal"]["date_min"] == "2026-11-01" and ins["disbursal"]["date_max"] == "2026-11-30"
    assert ins["collections"]["date_max"] == "2026-11-29" and ins["addresses"]["date_min"] is None
    for k in ("settled", "written_off"):
        assert j["tables"][k]["total"] == 0
    cells = {c["cycle"]: c for r in user_c.get("/api/home", params={"month": "2026-11"}).json()["rows"] if r["brand_key"] == "LR" for c in r["cycles"]}
    assert cells["ME"]["file"] == j["run"]["output_name"]


def test_closing_rows_tables():
    rows = [{"Curr/New Account No": "L1", "Date Closed": "01122026", "Credit Facility Status": "03",
             "Written- off Amount (Total) ": 500, "Written- off Principal Amount": 400, "Settlement Amt": 300},
            {"Curr/New Account No": "L2", "Credit Facility Status": "02", "Written- off Amount (Total) ": 900},
            {"Curr/New Account No": "L3"}]
    s, w = api_runs._closing_rows(rows, "03"), api_runs._closing_rows(rows, "02")
    assert list(s["Loan No"]) == ["L1"] and s["Settlement amount"][0] == 300
    assert list(w["Loan No"]) == ["L2"] and w["Total written off"][0] == 900
    assert api_runs._closing_rows(rows, "99") is None


def _dump_db() -> str:
    out = []
    with SessionLocal() as s:
        for t in Base.metadata.sorted_tables:
            for row in s.execute(text(f"select * from {t.name}")).all():
                out.append(json.dumps([str(x) for x in row], default=str))
    return "\n".join(out)


def test_blockers(user_c, monkeypatch, clock):
    fake_build_factory(monkeypatch, spec_failed=2, dup=1)
    j = post_run(user_c).json()
    assert {b["code"] for b in j["blockers"]} == {"format_checks_failed", "duplicate_loans"}
    rid = j["run"]["id"]
    out = base64.b64decode(j["files"]["cibil"]["b64"])
    r = user_c.post(f"/api/runs/{rid}/mark-uploaded", files={"file": ("o.xlsx", out)})
    assert r.status_code == 400 and "blockers" in r.json()["detail"]


def test_test_mode_never_uploadable(user_c, monkeypatch, clock):
    fake_build_factory(monkeypatch)
    j = post_run(user_c, sample="LDR100, LDR101").json()
    assert [b["code"] for b in j["blockers"]] == ["test_mode"] and j["run"]["is_test"]
    out = base64.b64decode(j["files"]["cibil"]["b64"])
    r = user_c.post(f"/api/runs/{j['run']['id']}/mark-uploaded", files={"file": ("o.xlsx", out)})
    assert r.status_code == 400 and "test" in r.json()["detail"].lower()


def test_pre_build_blockers(user_c, monkeypatch, clock):
    fake_build_factory(monkeypatch)
    r = post_run(user_c, prev=make_prev("30112026"))                    # base date == reporting date
    assert r.status_code == 422 and "base_date" in [b["code"] for b in r.json()["detail"]["blockers"]]
    r = post_run(user_c, prev=make_prev("23112026", loans=("CWL1",)))   # wrong brand prefix
    assert r.status_code == 422 and "base_prefix" in [b["code"] for b in r.json()["detail"]["blockers"]]
    r = post_run(user_c, report_date="2026-11-28")                      # not a reporting day
    assert r.status_code == 422
    r = post_run(user_c, report_date="2026-12-09", cycle="W1")          # today is not allowed
    assert r.status_code == 422
    with SessionLocal() as s:
        assert s.query(Run).count() == 0


def test_stale_warning(user_c, monkeypatch, clock):
    fake_build_factory(monkeypatch)
    j = post_run(user_c, disbursal=disb("2026-11-25"), collections=coll("2026-11-20")).json()
    msgs = [w["message"] for w in j["warnings"] if w["code"].startswith("stale_")]
    assert any("5 day(s) short" in m for m in msgs) and any("10 day(s) short" in m for m in msgs)


def test_mark_uploaded_flow_and_hash_warning(user_c, monkeypatch, clock):
    fake_build_factory(monkeypatch, output_tag="a")
    j1 = post_run(user_c).json()
    out1 = base64.b64decode(j1["files"]["cibil"]["b64"])
    rid1 = j1["run"]["id"]
    # wrong file rejected, right accepted
    r = user_c.post(f"/api/runs/{rid1}/mark-uploaded", files={"file": ("x.xlsx", make_prev("30112026"))})
    assert r.status_code == 400 and "checksum" in r.json()["detail"]
    assert user_c.get(f"/api/runs/{rid1}").json()["status"] == "draft"
    r = user_c.post(f"/api/runs/{rid1}/mark-uploaded", files={"file": ("o.xlsx", out1)})
    assert r.status_code == 200 and r.json()["status"] == "uploaded" and r.json()["uploaded_by"]["name"] == "Una User"
    assert user_c.post(f"/api/runs/{rid1}/mark-uploaded", files={"file": ("o.xlsx", out1)}).status_code == 409
    # same brand+cycle+date again -> new draft; marking it supersedes the first
    fake_build_factory(monkeypatch, output_tag="b")
    j2 = post_run(user_c).json()
    assert any(w["code"] == "base_not_uploaded_file" for w in j2["warnings"])     # base = old W3 file, not run 1's output
    out2 = base64.b64decode(j2["files"]["cibil"]["b64"])
    assert user_c.post(f"/api/runs/{j2['run']['id']}/mark-uploaded", files={"file": ("o.xlsx", out2)}).status_code == 200
    assert user_c.get(f"/api/runs/{rid1}").json()["status"] == "superseded"
    # next cycle: base == the uploaded file -> no hash warning; different base -> warning naming date and user
    monkeypatch.setattr(api_runs, "today", lambda: date(2026, 12, 20))
    fake_build_factory(monkeypatch, output_tag="c")
    j3 = post_run(user_c, prev=out2, report_date="2026-12-09", cycle="W1").json()
    assert j3["run"]["id"] and not any(w["code"] in ("base_not_uploaded_file", "no_uploaded_run") for w in j3["warnings"]), j3["warnings"]
    j4 = post_run(user_c, prev=out1, report_date="2026-12-09", cycle="W1").json()
    w = [w for w in j4["warnings"] if w["code"] == "base_not_uploaded_file"]
    assert w and "not the file marked as uploaded on" in w[0]["message"] and "by Una User" in w[0]["message"]
    runs = user_c.get("/api/runs", params={"brand": "LR", "status": "uploaded"}).json()["runs"]
    assert [r["id"] for r in runs] == [j2["run"]["id"]]
    assert len(user_c.get("/api/runs", params={"month": "2026-12"}).json()["runs"]) == 2


def test_mark_uploaded_one_click(user_c, monkeypatch, clock):
    fake_build_factory(monkeypatch, output_tag="a")
    j = post_run(user_c).json()
    rid = j["run"]["id"]
    assert not any(w["code"] == "not_in_disbursal" for w in j["warnings"])       # no longer a warning
    r = user_c.post(f"/api/runs/{rid}/mark-uploaded")                            # no file: just a click
    assert r.status_code == 200 and r.json()["status"] == "uploaded"
    assert user_c.post(f"/api/runs/{rid}/mark-uploaded").status_code == 409
    fake_build_factory(monkeypatch, output_tag="t")
    t = post_run(user_c, sample="LDR100").json()                                 # test run: never
    assert user_c.post(f"/api/runs/{t['run']['id']}/mark-uploaded").status_code == 400
    fake_build_factory(monkeypatch, output_tag="b", spec_failed=1)
    b = post_run(user_c).json()                                                  # blockers: never
    assert user_c.post(f"/api/runs/{b['run']['id']}/mark-uploaded").status_code == 400
    with SessionLocal() as s:
        det = [d for (a, d) in s.execute(text("select action, detail from audit_log")) if a == "mark_uploaded"]
    last = json.loads(det[-1]) if isinstance(det[-1], str) else det[-1]
    assert last["file_checked"] is False


# ------------------------------------------------------------------ home grid
def test_home_grid(user_c, monkeypatch):
    monkeypatch.setattr(api_runs, "today", lambda: date(2026, 11, 28))
    monkeypatch.setenv("TRACK_FROM", "2026-01")
    u = add_user("o@x.com", "Olly Other")

    def mk(brand, cycle, rd, status, test=False):
        with SessionLocal() as s:
            s.add(Run(brand_key=brand, brand_label=brand, cycle=cycle, report_date=rd, status=status, is_test=test,
                      created_by=u.id, uploaded_by=u.id if status == "uploaded" else None,
                      uploaded_at=datetime.now(timezone.utc) if status == "uploaded" else None,
                      output_name="o.xlsx", output_sha256="0" * 64, base_name="b", base_sha256="1" * 64))
            s.commit()
    mk("LR", "W3", date(2026, 11, 23), "uploaded")
    mk("LR", "W2", date(2026, 11, 16), "draft")            # due 23rd passed, only a draft -> overdue
    mk("CWL", "ME", date(2026, 11, 30), "draft")           # not due yet -> draft
    mk("CWL", "W3", date(2026, 11, 23), "uploaded", test=True)   # test runs ignored
    mk("CWL", "W1", date(2026, 11, 9), "superseded")
    g = user_c.get("/api/home", params={"month": "2026-11"}).json()
    cell = {(r["brand_key"], c["cycle"]): c for r in g["rows"] for c in r["cycles"]}
    assert cell[("LR", "W3")]["status"] == "uploaded" and cell[("LR", "W3")]["by"] == "Olly Other"
    assert cell[("LR", "W2")]["status"] == "overdue" and cell[("LR", "W2")]["has_draft"] and cell[("LR", "W2")]["run_id"]
    assert cell[("LR", "W1")]["status"] == "overdue" and cell[("LR", "W1")]["run_id"] is None
    assert cell[("LR", "ME")]["status"] == "not_started" and cell[("LR", "ME")]["days_left"] == 9
    assert cell[("LR", "ME")]["due_date"] == "2026-12-07"
    assert cell[("CWL", "ME")]["status"] == "draft"
    assert cell[("CWL", "W3")]["status"] == "not_started"   # test run ignored (due 30th)
    assert cell[("CPY", "W1")]["status"] == "overdue"
    assert user_c.get("/api/home").json()["month"] == "2026-11"
    assert user_c.get("/api/brands").json()["brands"][-1]["key"] == "_other"


def test_home_starts_from_track_month(user_c, monkeypatch):
    monkeypatch.setattr(api_runs, "today", lambda: date(2026, 12, 9))
    monkeypatch.delenv("TRACK_FROM", raising=False)                # default: Dec 2026
    g = user_c.get("/api/home", params={"month": "2026-11"}).json()
    assert g["month"] == "2026-12" and g["min_month"] == "2026-12"   # Nov is never shown
    assert all(c["report_date"] >= "2026-12-01" for r in g["rows"] for c in r["cycles"])
    assert user_c.get("/api/home").json()["month"] == "2026-12"
    assert user_c.get("/api/home", params={"month": "2027-01"}).json()["month"] == "2027-01"


def test_products_add_list_remove(user_c, monkeypatch):
    monkeypatch.setattr(api_runs, "today", lambda: date(2026, 12, 9))
    keys = [b["key"] for b in user_c.get("/api/brands").json()["brands"]]
    assert keys[:4] == ["LR", "CWL", "CPY", "D2D"] and keys[-1] == "_other"
    bad = [({"name": "Credit Sure", "prefixes": "CPYX"}, "overlaps"),          # would grab CreditPey loans
           ({"name": "Credit Sure", "prefixes": "CRS", "code": "LR"}, "already used"),
           ({"name": "Credit Sure", "prefixes": "C1"}, "prefix"),
           ({"name": "", "prefixes": "CRS"}, "name")]
    for body, word in bad:
        r = user_c.post("/api/products", json=body)
        assert r.status_code == 422 and word in r.json()["detail"], (body, r.text)
    r = user_c.post("/api/products", json={"name": "Credit Sure", "prefixes": "crs"})
    assert r.status_code == 200 and r.json() == {"key": "CRS", "label": "Credit Sure (CRS)", "product_type": "Payday",
                                                 "prefixes": ["CRS"], "code": "CRS", "custom": True}
    assert user_c.post("/api/products", json={"name": "Credit Sure 2", "prefixes": "CRSX"}).status_code == 422
    rows = {r["brand_key"]: r for r in user_c.get("/api/home").json()["rows"]}
    assert rows["CRS"]["custom"] and rows["CRS"]["brand_label"] == "Credit Sure (CRS)" and not rows["LR"]["custom"]
    assert user_c.delete("/api/products/CRS").status_code == 403                # users add, only admins remove
    with SessionLocal() as s:
        audit_actions = [a for (a,) in s.execute(text("select action from audit_log"))]
    assert "product_added" in audit_actions


def test_products_admin_remove_and_readd(admin_c, monkeypatch):
    monkeypatch.setattr(api_runs, "today", lambda: date(2026, 12, 9))
    assert admin_c.post("/api/products", json={"name": "Credit Sure", "prefixes": "CRS"}).status_code == 200
    assert admin_c.delete("/api/products/LR").status_code == 404                # built-ins stay
    assert admin_c.delete("/api/products/CRS").status_code == 200
    assert "CRS" not in [r["brand_key"] for r in admin_c.get("/api/home").json()["rows"]]
    r = admin_c.post("/api/products", json={"name": "Credit Sure", "prefixes": "CRS", "code": "CRS"})
    assert r.status_code == 200 and "CRS" in [b["key"] for b in admin_c.get("/api/brands").json()["brands"]]


def _qck_files():
    qck = lambda b: xlsx(pd.read_excel(io.BytesIO(b), dtype=str).replace(r"^LDR", "QCK", regex=True))   # noqa: E731
    return [("disbursal", ("d.xlsx", qck(disb()), "application/octet-stream")),
            ("collections", ("c.xlsx", qck(coll()), "application/octet-stream")),
            ("addresses", ("a.xlsx", qck(addr()), "application/octet-stream"))]


def test_first_upload_new_brand_added_as_product(user_c, monkeypatch, clock):
    monkeypatch.setenv("TRACK_FROM", "2026-01")
    fake_build_factory(monkeypatch)
    base = {"brand": "_other", "report_date": "2026-11-30", "cycle": "ME", "first_upload": "true",
            "member_id": "NB00000001", "short_name": "TESTNBFC", "prefixes": "QCK", "brand_name": "Quick Cash"}
    r = user_c.post("/api/runs", data={**base, "sample_loans": "QCK100"}, files=_qck_files())   # test run: not complete
    assert r.status_code == 200 and r.json()["product_added"] is None
    assert "QCK" not in [b["key"] for b in user_c.get("/api/brands").json()["brands"]]
    r = user_c.post("/api/runs", data=base, files=_qck_files())                                # made, no blockers -> added
    assert r.status_code == 200 and r.json()["product_added"] == "QCK"
    rows = {x["brand_key"]: x for x in user_c.get("/api/home", params={"month": "2026-11"}).json()["rows"]}
    assert rows["QCK"]["brand_label"] == "Quick Cash (QCK)" and rows["QCK"]["custom"]
    assert {c["cycle"]: c for c in rows["QCK"]["cycles"]}["ME"]["run_id"]          # its first file shows on Home
    r = user_c.post("/api/runs", data=base, files=_qck_files())     # now listed: a second "new brand" QCK is refused
    assert r.status_code == 422 and "QCK" in json.dumps(r.json())


def test_other_brand_added_from_last_cibil_file(user_c, monkeypatch, clock):
    fake_build_factory(monkeypatch, output_tag="q")
    prev = make_prev("23112026", loans=("QCK100", "QCK101"))
    # name/code from the last file's name (a browser copy " (1)" is ignored), prefix from its loans
    r = post_run(user_c, brand="_other", prev=prev, prev_name="Consumer_W3_23112026_NB00000001_QC (1).xlsx",
                 disbursal=_qck_files()[0][1][1], collections=_qck_files()[1][1][1], addresses=_qck_files()[2][1][1])
    assert r.status_code == 200, r.text[:500]
    j = r.json()
    assert j["product_added"] == "QC" and j["run"]["brand_key"] == "QC"
    b = {x["key"]: x for x in user_c.get("/api/brands").json()["brands"]}
    assert b["QC"]["label"] == "QC (QCK)" and b["QC"]["prefixes"] == ["QCK"] and b["QC"]["custom"]
    # same brand again through "Other payday brand" -> runs as the listed product, nothing new added
    r = post_run(user_c, brand="_other", prev=prev, prev_name="Consumer_W3_23112026_NB00000001.xlsx",
                 disbursal=_qck_files()[0][1][1], collections=_qck_files()[1][1][1], addresses=_qck_files()[2][1][1])
    assert r.status_code == 200 and r.json()["product_added"] is None and r.json()["run"]["brand_key"] == "QC"
    assert any("already in the product list" in c["text"] for c in r.json()["checks"])
    # a built-in brand's file through "Other" -> treated as that brand (LR), not a new product
    r = post_run(user_c, brand="_other")
    assert r.status_code == 200 and r.json()["run"]["brand_key"] == "LR" and r.json()["product_added"] is None


# ------------------------------------------------------------------ real data (local only)
real_ok = all(p.exists() for p in REAL.values()) and GOLDEN.exists()


@pytest.mark.skipif(not real_ok, reason="real LR files not present")
def test_real_lr_me_regression(user_c, monkeypatch):
    files = [("previous", (REAL["prev"].name, REAL["prev"].read_bytes(), "application/octet-stream")),
             ("disbursal", (REAL["disb"].name, REAL["disb"].read_bytes(), "application/octet-stream")),
             ("collections", (REAL["coll"].name, REAL["coll"].read_bytes(), "application/octet-stream")),
             ("addresses", (REAL["addr"].name, REAL["addr"].read_bytes(), "application/octet-stream"))]
    r = user_c.post("/api/runs", data={"brand": "LR", "report_date": "2026-11-30", "cycle": "ME"}, files=files)
    assert r.status_code == 200, r.text[:500]
    j = r.json()
    out = base64.b64decode(j["files"]["cibil"]["b64"])
    kw = dict(sheet_name="Data Submission Form", header=9, dtype=str)
    got = pd.read_excel(io.BytesIO(out), **kw).fillna("")
    gold = pd.read_excel(GOLDEN, **kw).fillna("")
    # verified file + the address rule of 2026-12-09 (no state / PIN / junk in the address text)
    from cibil_core.address import clean_address
    gold["Address Line 1"] = [clean_address(a, s, p) for a, s, p in
                              zip(gold["Address Line 1"], gold["State Code 1"], gold["PIN Code 1"])]
    pd.testing.assert_frame_equal(got, gold)
    assert j["spec"]["failed"] == 0
    missed = j["tables"]["missed"]
    assert missed["total"] == 1 and missed["rows"][0][missed["columns"].index("Loan No")].startswith("LDR")
    assert j["blockers"] == []
    # mark-uploaded with wrong then right file
    rid = j["run"]["id"]
    assert user_c.post(f"/api/runs/{rid}/mark-uploaded", files={"file": ("p.xlsx", REAL["prev"].read_bytes())}).status_code == 400
    assert user_c.post(f"/api/runs/{rid}/mark-uploaded", files={"file": ("o.xlsx", out)}).status_code == 200
    # no customer strings anywhere in the DB
    dump = _dump_db().lower()
    d = inputs.load_disbursal(REAL["disb"]).df
    vals = set()
    for col in ("pan", "mobile", "name"):
        vals |= {str(v).strip().lower() for v in d[col].dropna() if len(str(v).strip()) >= 6}
    leaked = [v for v in vals if v in dump]
    assert not leaked, f"{len(leaked)} customer values found in DB"


# ------------------------------------------------------------------ first upload (brand never reported)
@pytest.mark.skipif(not all(p.exists() for p in REAL.values()), reason="real LR files not on this machine")
def test_first_upload_real_lr(user_c):
    files = [("disbursal", (REAL["disb"].name, REAL["disb"].read_bytes(), "application/octet-stream")),
             ("collections", (REAL["coll"].name, REAL["coll"].read_bytes(), "application/octet-stream")),
             ("addresses", (REAL["addr"].name, REAL["addr"].read_bytes(), "application/octet-stream"))]
    # no previous file and no tick -> refused
    r = user_c.post("/api/runs", data={"brand": "LR", "report_date": "2026-11-23", "cycle": "W3"}, files=files)
    assert r.status_code == 422
    # bad member id -> refused with a blocker
    r = user_c.post("/api/runs", data={"brand": "LR", "report_date": "2026-11-23", "cycle": "W3", "first_upload": "true",
                                       "member_id": "NB12", "short_name": "NAMANCPL"}, files=files)
    assert r.status_code == 422
    # "new brand" with a prefix that belongs to a product in the list -> refused, pick that product instead
    r = user_c.post("/api/runs", data={"brand": "_other", "report_date": "2026-11-23", "cycle": "W3",
                                       "first_upload": "true", "member_id": "NB37940001", "short_name": "NAMANCPL",
                                       "prefixes": "LDR", "brand_name": "Lending Rupee", "suffix": "LRX"}, files=files)
    assert r.status_code == 422 and "LDR" in json.dumps(r.json())
    # first upload: every loan in the export up to the date; blank template; no hash warning
    r = user_c.post("/api/runs", data={"brand": "LR", "report_date": "2026-11-23", "cycle": "W3",
                                       "first_upload": "true", "member_id": "NB37940001", "short_name": "NAMANCPL"},
                    files=files)
    assert r.status_code == 200, r.text[:500]
    j = r.json()
    assert j["spec"]["failed"] == 0 and j["blockers"] == []
    out = pd.read_excel(io.BytesIO(base64.b64decode(j["files"]["cibil"]["b64"])), sheet_name="Data Submission Form",
                        header=9, dtype=str)
    hdr = pd.read_excel(io.BytesIO(base64.b64decode(j["files"]["cibil"]["b64"])), sheet_name="Data Submission Form",
                        header=None, nrows=6, dtype=str).iloc[5, :4].tolist()
    assert hdr == ["NB37940001", "NAMANCPL", "W3", "23112026"]
    assert out["Curr/New Account No"].notna().sum() == j["summary"]["rows"] > 0
    assert not any(w["code"] == "base_not_uploaded_file" for w in j["warnings"])


def test_table_json_blanks_are_json_safe():
    import json

    import numpy as np
    import pandas as pd

    from server.masking import table_json
    df = pd.DataFrame({"Loan": ["A1", None], "Amount": [100.0, np.nan], "Name": ["Ravi", None],
                       "Dt": [pd.Timestamp("2026-11-30"), pd.NaT], "N": pd.array([1, None], dtype="Int64")})
    t = table_json(df)
    json.dumps(t, allow_nan=False)                     # the Render 500: NaN in a response
    assert t["rows"][1] == ["", "", "", "", ""] and t["rows"][0][0] == "A1"


# ------------------------------------------------------------------ other products dropped while reading
def _mixed_disb() -> bytes:
    rows = [{"Loan No": f"LDR{100 + i}", "Disbursal Date": "2026-11-%02d" % (1 + i), "Loan Amount": 5000,
             "Repay Date": "2026-11-28", "Status": "Disbursed", "ROI": 0.01, "Tenure": 15, "Name": NAME,
             "DOB": "1990-01-01", "Gender": "Male", "Mobile": MOB, "Pancard": PAN} for i in range(3)]
    rows += [{"Loan No": f"DTD{500 + i}", "Disbursal Date": "2025-01-%02d" % (1 + i), "Loan Amount": 100,
              "Repay Date": "2025-01-28", "Status": "Closed", "ROI": 0.01, "Tenure": 15, "Name": NAME,
              "DOB": "1990-01-01", "Gender": "Male", "Mobile": MOB, "Pancard": PAN} for i in range(5)]
    return pd.DataFrame(rows).to_csv(index=False).encode()


def test_inspect_drops_other_products_while_reading(user_c):
    from cibil_core.compile import compile_inputs
    mixed = _mixed_disb()
    j = user_c.post("/api/files/inspect", data={"kind": "disbursal", "brand": "LR"}, files={"file": ("d.csv", mixed)}).json()
    assert j["rows"] == 3 and j["date_range"] == {"min": "2026-11-01", "max": "2026-11-03"}
    assert any("5 row(s) of another product ignored (DTD 5)" in i["message"] for i in j["issues"])
    j2 = user_c.post("/api/files/inspect", data={"kind": "disbursal", "brand": "_other", "prefixes": "ldr"},
                     files={"file": ("d.csv", mixed)}).json()
    assert j2["rows"] == 3 and any("another product" in i["message"] for i in j2["issues"])
    j3 = user_c.post("/api/files/inspect", data={"kind": "disbursal", "brand": "_other"}, files={"file": ("d.csv", mixed)}).json()
    assert j3["rows"] == 8                                       # prefixes unknown -> unfiltered, as before
    full = inputs.load_disbursal(io.BytesIO(mixed))
    assert len(compile_inputs("disbursal", [full], ("LDR",)).df) == 3


def test_run_drops_other_products_but_keeps_file_counts(user_c, monkeypatch, clock):
    monkeypatch.setenv("TRACK_FROM", "2026-01")
    seen = {}

    def spy(profile, prev, d, c, a, asof, cycle, sample):
        seen["loans"] = sorted(d.df["loan_no"]) if d.df is not None else \
            sorted(r[d.stored.columns.index("loan_no")] for r in d.stored.rows())      # rows on disk (RunStore)
        seen["warn"] = [i.message for i in d.issues if "another product" in i.message]
        return real(profile, prev, d, c, a, asof, cycle, sample)
    fake_build_factory(monkeypatch)
    real = api_runs.engine.build
    monkeypatch.setattr(api_runs.engine, "build", spy)
    j = post_run(user_c, disbursal=_mixed_disb())
    assert j.status_code == 200, j.text[:300]
    assert seen["loans"] == ["LDR100", "LDR101", "LDR102"] and seen["warn"] and "DTD 5" in seen["warn"][0]
    ins = {i["kind"]: i for i in user_c.get(f"/api/runs/{j.json()['run']['id']}").json()["inputs"]}
    # run history keeps the whole file's row count and date range, as before the filter
    assert ins["disbursal"]["rows"] == 8 and ins["disbursal"]["date_min"] == "2025-01-01"
    assert ins["disbursal"]["date_max"] == "2026-11-03"
