"""Accounts, signed session cookie, login rate limit, audit helper. No public signup (admin creates users)."""
from __future__ import annotations

import hashlib
import os
import secrets
import time
from datetime import timedelta

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from itsdangerous import BadSignature, URLSafeSerializer
from pydantic import BaseModel
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from .db import get_db
from .models import AuditLog, LoginAttempt, User, utcnow

COOKIE = "cibil_session"
IDLE_TIMEOUT_S = 30 * 60
ABSOLUTE_TIMEOUT_S = 12 * 3600
RATE_MAX_FAILS = 5
RATE_WINDOW = timedelta(minutes=15)
MIN_PASSWORD_LEN = 10
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}

_ph = PasswordHasher()
_DUMMY_HASH = _ph.hash("dummy-password-for-timing")
_dev_secret = secrets.token_urlsafe(32)


def now() -> float:            # indirection so tests can move the clock
    return time.time()


def env() -> str:
    return os.environ.get("ENV", "dev").strip().lower()


def is_prod() -> bool:
    return env() in ("prod", "production")


def secret_key() -> str:
    k = os.environ.get("SECRET_KEY", "").strip()
    if k:
        return k
    if is_prod():
        raise RuntimeError("SECRET_KEY is not set. Refusing to start in production without it.")
    return _dev_secret      # dev only: sessions die on restart


def _signer() -> URLSafeSerializer:
    return URLSafeSerializer(secret_key(), salt="cibil-session-v1")


# ------------------------------------------------------------ passwords
def hash_password(pw: str) -> str:
    return _ph.hash(pw)


def verify_password(pw: str, hashed: str) -> bool:
    try:
        return _ph.verify(hashed, pw)
    except (VerificationError, InvalidHashError):
        return False


def check_password_policy(pw: str) -> None:
    if len(pw or "") < MIN_PASSWORD_LEN:
        raise ValueError(f"Password must be at least {MIN_PASSWORD_LEN} characters.")


def _pw_tag(u: User) -> str:
    return hashlib.sha256(u.password_hash.encode()).hexdigest()[:12]


# ------------------------------------------------------------ request helpers
def client_ip(request: Request) -> str:
    return (request.client.host if request.client else "") or "unknown"


def audit(db: Session, action: str, request: Request | None = None, user: User | None = None,
          email: str | None = None, **detail) -> None:
    """Never pass PII here (file name + hash + counts only)."""
    db.add(AuditLog(user_id=user.id if user else None, email=(user.email if user else email), action=action,
                    detail=detail, ip=client_ip(request) if request else None))
    db.commit()


def _cookie_secure(request: Request) -> bool:
    host = (request.url.hostname or "").lower()
    return is_prod() and host not in LOCAL_HOSTS


def _set_session(request: Request, response: Response, user: User, iat: float | None = None) -> None:
    t = now()
    token = _signer().dumps({"uid": user.id, "iat": iat or t, "ts": t, "pw": _pw_tag(user)})
    response.set_cookie(COOKIE, token, httponly=True, samesite="strict", secure=_cookie_secure(request), path="/")


def user_from_request(request: Request, db: Session) -> tuple[User, dict] | None:
    tok = request.cookies.get(COOKIE)
    if not tok:
        return None
    try:
        data = _signer().loads(tok)
    except BadSignature:
        return None
    t = now()
    if not isinstance(data, dict) or t - data.get("ts", 0) > IDLE_TIMEOUT_S or t - data.get("iat", 0) > ABSOLUTE_TIMEOUT_S:
        return None
    u = db.get(User, data.get("uid"))
    if u is None or not u.is_active or data.get("pw") != _pw_tag(u):
        return None
    return u, data


def current_user(request: Request, response: Response, db: Session = Depends(get_db)) -> User:
    got = user_from_request(request, db)
    if got is None:
        raise HTTPException(401, "Please log in.")
    u, data = got
    _set_session(request, response, u, data["iat"])      # sliding idle window
    return u


def require_admin(user: User = Depends(current_user)) -> User:
    if user.role != "admin":
        raise HTTPException(403, "Admin only.")
    return user


# ------------------------------------------------------------ routes
router = APIRouter()


class LoginBody(BaseModel):
    email: str
    password: str


def _recent_fails(db: Session, email: str, ip: str) -> int:
    since = utcnow() - RATE_WINDOW
    return db.scalar(select(func.count()).select_from(LoginAttempt).where(
        LoginAttempt.email == email, LoginAttempt.ip == ip, LoginAttempt.ts > since)) or 0


@router.post("/api/login")
def login(body: LoginBody, request: Request, response: Response, db: Session = Depends(get_db)):
    email = body.email.strip().lower()[:254]
    ip = client_ip(request)
    if _recent_fails(db, email, ip) >= RATE_MAX_FAILS:
        audit(db, "login_blocked", request, email=email)
        raise HTTPException(429, "Too many failed attempts. Try again in 15 minutes.")
    u = db.scalar(select(User).where(User.email == email))
    ok = verify_password(body.password, u.password_hash if u else _DUMMY_HASH) and u is not None and u.is_active
    if not ok:
        db.add(LoginAttempt(email=email, ip=ip))
        db.commit()
        audit(db, "login_failed", request, email=email)
        raise HTTPException(401, "Wrong email or password.")
    db.execute(delete(LoginAttempt).where(LoginAttempt.email == email, LoginAttempt.ip == ip))
    u.last_login_at = utcnow()
    db.commit()
    _set_session(request, response, u)
    audit(db, "login", request, user=u)
    return {"id": u.id, "email": u.email, "name": u.name, "role": u.role}


@router.post("/api/logout")
def logout(request: Request, response: Response, db: Session = Depends(get_db)):
    got = user_from_request(request, db)
    if got:
        audit(db, "logout", request, user=got[0])
    response.delete_cookie(COOKIE, path="/")
    return {"ok": True}


@router.get("/api/me")
def me(user: User = Depends(current_user)):
    return {"id": user.id, "email": user.email, "name": user.name, "role": user.role}
