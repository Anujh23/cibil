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

from . import api_admin, api_files, api_home, api_runs, auth, products
from .db import SessionLocal, init_db

log = logging.getLogger("cibil.server")
STATIC = Path(__file__).parent / "static"
MAX_UPLOAD = 60 * 1024 * 1024
STATE_CHANGING = {"POST", "PUT", "PATCH", "DELETE"}
PUBLIC_FILES = {"login.html"}          # plus anything under static/public/
MEDIA = {".js": "text/javascript", ".css": "text/css", ".html": "text/html"}      # fixed: OS registries differ
CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; "
       "object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'")


def bootstrap_admin() -> str | None:
    """First admin on a host without a shell (Render free): BOOTSTRAP_ADMIN_EMAIL + BOOTSTRAP_ADMIN_PASSWORD env.
    Only acts when the database has NO users at all; remove the password env var after the first login."""
    email = os.environ.get("BOOTSTRAP_ADMIN_EMAIL", "").strip()
    pw = os.environ.get("BOOTSTRAP_ADMIN_PASSWORD", "")
    if not (email and pw):
        return None
    from sqlalchemy import func, select

    from .models import User
    with SessionLocal() as db:
        if db.scalar(select(func.count()).select_from(User)):
            return None
        try:
            u = api_admin.create_user(db, email, os.environ.get("BOOTSTRAP_ADMIN_NAME", "Admin"), "admin", pw)
        except ValueError as e:
            log.error("BOOTSTRAP_ADMIN_* not used: %s", e)
            return None
    log.warning("Created the first admin account %s. Remove BOOTSTRAP_ADMIN_PASSWORD from the settings now.", u.email)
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


@app.middleware("http")
async def guard(request: Request, call_next):
    api = request.url.path.startswith("/api/")
    if request.method in STATE_CHANGING:
        if not _origin_ok(request):
            return _headers(JSONResponse({"detail": "Request blocked (origin check)."}, status_code=403), api)
        cl = request.headers.get("content-length")
        if cl is None and request.headers.get("content-type", "").startswith("multipart/"):
            return _headers(JSONResponse({"detail": "Content-Length required."}, status_code=411), api)
        if cl and cl.isdigit() and int(cl) > MAX_UPLOAD:
            return _headers(JSONResponse({"detail": "Upload too large (max 60 MB per request)."}, status_code=413), api)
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
