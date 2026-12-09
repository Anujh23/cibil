"""Admin-only user management. No public signup."""
from __future__ import annotations

import re

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .api_runs import _iso
from .auth import audit, check_password_policy, hash_password, require_admin
from .db import get_db
from .models import User

router = APIRouter(prefix="/api/admin")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class NewUser(BaseModel):
    email: str
    name: str
    role: str = "user"
    password: str


class NewPassword(BaseModel):
    password: str


def user_json(u: User) -> dict:
    return {"id": u.id, "email": u.email, "name": u.name, "role": u.role, "is_active": u.is_active,
            "created_at": _iso(u.created_at), "last_login_at": _iso(u.last_login_at)}


def create_user(db: Session, email: str, name: str, role: str, password: str) -> User:
    email = email.strip().lower()
    if not EMAIL_RE.match(email):
        raise ValueError("That does not look like an email address.")
    if role not in ("admin", "user"):
        raise ValueError("Role must be admin or user.")
    if not name.strip():
        raise ValueError("Name is required.")
    check_password_policy(password)
    if db.scalar(select(User).where(User.email == email)):
        raise ValueError("A user with this email already exists.")
    u = User(email=email, name=name.strip()[:120], role=role, password_hash=hash_password(password))
    db.add(u)
    db.commit()
    return u


def _get(db: Session, uid: int) -> User:
    u = db.get(User, uid)
    if u is None:
        raise HTTPException(404, "User not found.")
    return u


@router.get("/users")
def list_users(admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    return {"users": [user_json(u) for u in db.scalars(select(User).order_by(User.id))]}


@router.post("/users")
def add_user(body: NewUser, request: Request, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    try:
        u = create_user(db, body.email, body.name, body.role, body.password)
    except ValueError as e:
        raise HTTPException(422, str(e))
    audit(db, "admin_create_user", request, user=admin, target=u.email, role=u.role)
    return user_json(u)


def _active_admins(db: Session) -> int:
    return db.scalar(select(func.count()).select_from(User).where(User.role == "admin", User.is_active.is_(True))) or 0


@router.post("/users/{uid}/disable")
def disable(uid: int, request: Request, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    u = _get(db, uid)
    if u.id == admin.id:
        raise HTTPException(400, "You cannot disable your own account.")
    if u.role == "admin" and u.is_active and _active_admins(db) <= 1:
        raise HTTPException(400, "Cannot disable the last active admin.")
    u.is_active = False
    db.commit()
    audit(db, "admin_disable_user", request, user=admin, target=u.email)
    return user_json(u)


@router.post("/users/{uid}/enable")
def enable(uid: int, request: Request, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    u = _get(db, uid)
    u.is_active = True
    db.commit()
    audit(db, "admin_enable_user", request, user=admin, target=u.email)
    return user_json(u)


@router.post("/users/{uid}/reset-password")
def reset_password(uid: int, body: NewPassword, request: Request, admin: User = Depends(require_admin),
                   db: Session = Depends(get_db)):
    u = _get(db, uid)
    try:
        check_password_policy(body.password)
    except ValueError as e:
        raise HTTPException(422, str(e))
    u.password_hash = hash_password(body.password)     # also kills that user's existing sessions
    db.commit()
    audit(db, "admin_reset_password", request, user=admin, target=u.email)
    return user_json(u)
