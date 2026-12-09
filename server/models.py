"""Tables. NO customer data: users, run metadata/counts/hashes, audit log, login attempts."""
from __future__ import annotations

from datetime import date, datetime, timezone

from sqlalchemy import JSON, Boolean, Date, DateTime, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String(254), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(120))
    role: Mapped[str] = mapped_column(String(10), default="user")          # admin | user
    password_hash: Mapped[str] = mapped_column(String(255))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Run(Base):
    __tablename__ = "runs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    brand_key: Mapped[str] = mapped_column(String(40), index=True)
    brand_label: Mapped[str] = mapped_column(String(120))
    cycle: Mapped[str] = mapped_column(String(4))
    report_date: Mapped[date] = mapped_column(Date, index=True)
    status: Mapped[str] = mapped_column(String(12), default="draft", index=True)   # draft | uploaded | superseded
    is_test: Mapped[bool] = mapped_column(Boolean, default=False)
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    output_name: Mapped[str] = mapped_column(String(200))
    output_sha256: Mapped[str] = mapped_column(String(64), index=True)
    base_name: Mapped[str] = mapped_column(String(200))
    base_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)   # None = first upload
    base_member: Mapped[str | None] = mapped_column(String(40), nullable=True)
    base_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    summary: Mapped[dict] = mapped_column(JSON, default=dict)        # counts only
    spec: Mapped[dict] = mapped_column(JSON, default=dict)           # checks/passed/failed/warnings counts
    inputs: Mapped[list] = mapped_column(JSON, default=list)         # [{kind,name,size,sha256}]
    blockers: Mapped[list] = mapped_column(JSON, default=list)       # [{code,message}]
    warnings: Mapped[list] = mapped_column(JSON, default=list)
    uploaded_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    uploaded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AuditLog(Base):
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    email: Mapped[str | None] = mapped_column(String(254), nullable=True)
    action: Mapped[str] = mapped_column(String(40), index=True)
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    ip: Mapped[str | None] = mapped_column(String(64), nullable=True)


class LoginAttempt(Base):
    """Failed logins only (rate limit). Shared via DB so it works across 2 instances."""
    __tablename__ = "login_attempts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String(254), index=True)
    ip: Mapped[str] = mapped_column(String(64), index=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class Product(Base):
    """Payday products added from the app (built-in ones live in cibil_core/profiles.py). No customer data."""
    __tablename__ = "products"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    key: Mapped[str] = mapped_column(String(10), unique=True, index=True)     # = code at the end of the file name
    label: Mapped[str] = mapped_column(String(120))
    prefixes: Mapped[str] = mapped_column(String(100))                        # "ABC" or "ABC,XYZ"
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
