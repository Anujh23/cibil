"""FastAPI app: security headers, Origin check, upload cap, generic errors, auth-gated static files."""
from __future__ import annotations

import logging
import os
import secrets
import traceback
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from . import api_admin, api_files, api_home, api_runs, auth, products
from .api_files import MAX_UPLOAD, MAX_UPLOAD_MB
from .db import SessionLocal, init_db

log = logging.getLogger("cibil.server")
STATIC = Path(__file__).parent / "static"
STATE_CHANGING = {"POST", "PUT", "PATCH", "DELETE"}
PUBLIC_FILES = {"login.html"}          # plus anything under static/public/
MEDIA = {".js": "text/javascript", ".css": "text/css", ".html": "text/html"}      # fixed: OS registries differ
CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; "
       "object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'")


def bootstrap_admin() -> str | None:
    """Admin login from the host's settings (Render has no shell): BOOTSTRAP_ADMIN_EMAIL + BOOTSTRAP_ADMIN_PASSWORD.
    On every start while both are set, that login is guaranteed to work: the account is created if missing, its
    password is set if different, and it is made an active admin. Delete BOOTSTRAP_ADMIN_PASSWORD after logging in."""
    email = os.environ.get("BOOTSTRAP_ADMIN_EMAIL", "").strip().lower()
    pw = os.environ.get("BOOTSTRAP_ADMIN_PASSWORD", "").strip()     # stray spaces pasted into the host settings
    if not (email and pw):
        return None
    from sqlalchemy import delete, select

    from .models import LoginAttempt, User
    with SessionLocal() as db:
        try:
            u = db.scalar(select(User).where(User.email == email))
            if u is None:
                u = api_admin.create_user(db, email, os.environ.get("BOOTSTRAP_ADMIN_NAME", "Admin"), "admin", pw)
                log.warning("Created the admin account %s from BOOTSTRAP_ADMIN_*.", u.email)
            else:
                auth.check_password_policy(pw)
                changed = []
                if not auth.verify_password(pw, u.password_hash):   # re-hash only when different (keeps sessions)
                    u.password_hash = auth.hash_password(pw)
                    changed.append("password set")
                if u.role != "admin" or not u.is_active:
                    u.role, u.is_active = "admin", True
                    changed.append("made active admin")
                log.warning("Admin account %s from BOOTSTRAP_ADMIN_*: %s.", u.email, ", ".join(changed) or "already OK")
            db.execute(delete(LoginAttempt).where(LoginAttempt.email == email))   # a restart unlocks a 429 lockout
            db.commit()
        except ValueError as e:
            log.error("BOOTSTRAP_ADMIN_* not used: %s", e)
            return None
    log.warning("BOOTSTRAP_ADMIN_PASSWORD is set - delete it from the settings once you have logged in.")
    return u.email


@asynccontextmanager
async def lifespan(app: FastAPI):
    auth.secret_key()          # raises in prod when SECRET_KEY is missing
    init_db()
    bootstrap_admin()
    yield


app = FastAPI(title="CIBIL", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


def _headers(resp, api: bool):
    resp.headers["Content-Security-Policy"] = CSP
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Cache-Control"] = "no-store"
    if auth.is_prod():
        resp.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return resp


def _origin_ok(request: Request) -> bool:
    origin = request.headers.get("origin")
    if not origin:
        return False
    allowed = {o.strip().rstrip("/") for o in os.environ.get("ALLOWED_ORIGINS", "").split(",") if o.strip()}
    if origin.rstrip("/") in allowed:
        return True
    return urlparse(origin).netloc.lower() == (request.headers.get("host") or "").lower()


def _signed_in(request: Request) -> bool:
    with SessionLocal() as db:
        return auth.user_from_request(request, db) is not None


@app.middleware("http")
async def guard(request: Request, call_next):
    api = request.url.path.startswith("/api/")
    if request.method in STATE_CHANGING:
        if not _origin_ok(request):
            return _headers(JSONResponse({"detail": "Request blocked (origin check)."}, status_code=403), api)
        cl = request.headers.get("content-length")
        if cl is None and request.headers.get("content-type", "").startswith("multipart/"):
            return _headers(JSONResponse({"detail": "Content-Length required."}, status_code=411), api)
        if MAX_UPLOAD and cl and cl.isdigit() and int(cl) > MAX_UPLOAD:
            return _headers(JSONResponse({"detail": f"Upload too large (max {MAX_UPLOAD_MB} MB per request)."}, status_code=413), api)
        # FastAPI reads a multipart body (to a temp file) BEFORE current_user runs: refuse uploads from anyone not
        # signed in here, before the body is read, so nobody can fill the disk without logging in.
        if api and request.headers.get("content-type", "").startswith("multipart/") \
                and not await run_in_threadpool(_signed_in, request):
            return _headers(JSONResponse({"detail": "Please log in."}, status_code=401), api)
    try:
        resp = await call_next(request)
    except Exception as exc:  # noqa: BLE001
        eid = secrets.token_hex(4)
        # frames + exception TYPE only: the message may contain customer values
        log.error("error_id=%s %s %s %s\n%s", eid, request.method, request.url.path, type(exc).__name__,
                  "".join(traceback.format_tb(exc.__traceback__)))
        resp = JSONResponse({"detail": "Something went wrong. Nothing was saved. Quote this error id to the analyst.",
                             "error_id": eid}, status_code=500)
    return _headers(resp, api)


@app.exception_handler(RequestValidationError)
async def validation_handler(request: Request, exc: RequestValidationError):
    fields = sorted({".".join(str(x) for x in e.get("loc", [])[1:]) for e in exc.errors()})     # never echo input values
    return JSONResponse({"detail": "Invalid request: check " + (", ".join(f for f in fields if f) or "the form") + "."},
                        status_code=422)


app.include_router(auth.router)
app.include_router(api_files.router)
app.include_router(api_runs.router)
app.include_router(api_home.router)
app.include_router(api_admin.router)
app.include_router(products.router)


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/")
@app.get("/{path:path}")
def static_files(request: Request, path: str = ""):
    if path.startswith("api/") or path == "api":
        raise HTTPException(404, "Not found.")
    rel = path or "index.html"
    target = (STATIC / rel).resolve()
    if STATIC.resolve() not in target.parents or not target.is_file():
        raise HTTPException(404, "Not found.")
    public = rel in PUBLIC_FILES or target.relative_to(STATIC.resolve()).parts[0] == "public"
    if not public:
        with SessionLocal() as db:
            if auth.user_from_request(request, db) is None:
                return RedirectResponse("/login.html", status_code=302)
    return FileResponse(target, media_type=MEDIA.get(target.suffix.lower()))
