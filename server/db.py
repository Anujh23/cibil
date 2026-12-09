"""SQLAlchemy engine/session. DATABASE_URL env; default sqlite for local dev (prod: postgresql+psycopg://...)."""
from __future__ import annotations

import os
import re

from sqlalchemy import MetaData, create_engine, text
from sqlalchemy.orm import DeclarativeBase, sessionmaker
from sqlalchemy.pool import StaticPool

# DB_SCHEMA: put every app table in its own Postgres schema (e.g. cibil_desk) so the app can share a database that
# already has other tables (users, ...) without reading or touching them. Unset = default schema (local sqlite).
DB_SCHEMA = (os.environ.get("DB_SCHEMA") or "").strip() or None
if DB_SCHEMA and not re.fullmatch(r"[a-z_][a-z0-9_]{0,40}", DB_SCHEMA):
    raise RuntimeError("DB_SCHEMA must be lower-case letters, digits and _ (e.g. cibil_desk).")


class Base(DeclarativeBase):
    metadata = MetaData(schema=DB_SCHEMA)


def make_engine(url: str | None = None):
    url = url or os.environ.get("DATABASE_URL") or "sqlite:///./cibil_dev.db"
    if url.startswith("postgres://"):
        url = "postgresql+psycopg://" + url[len("postgres://"):]
    elif url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]
    kw: dict = {"future": True, "pool_pre_ping": True}
    if url.startswith("sqlite"):
        kw["connect_args"] = {"check_same_thread": False}
        if ":memory:" in url or url in ("sqlite://", "sqlite:///"):
            kw["poolclass"] = StaticPool
    return create_engine(url, **kw)


engine = make_engine()
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def init_db() -> None:
    """Create the schema (if DB_SCHEMA) and any MISSING app tables. Never drops or alters anything."""
    from . import models  # noqa: F401  (register tables)
    if DB_SCHEMA and engine.dialect.name == "postgresql":
        with engine.begin() as c:
            c.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{DB_SCHEMA}"'))
    Base.metadata.create_all(engine)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
