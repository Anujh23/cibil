"""CLI: python -m server.manage create-user --email a@b.com --name "A B" --role admin"""
from __future__ import annotations

import argparse
import getpass
import sys

from .api_admin import create_user
from .db import DB_SCHEMA, SessionLocal, engine, init_db


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="server.manage")
    sub = ap.add_subparsers(dest="cmd", required=True)
    cu = sub.add_parser("create-user", help="create an account (password is prompted)")
    cu.add_argument("--email", required=True)
    cu.add_argument("--name", required=True)
    cu.add_argument("--role", choices=["admin", "user"], default="user")
    sub.add_parser("init-db", help="create tables")
    a = ap.parse_args(argv)
    print(f"Database: {engine.url.render_as_string(hide_password=True)} | schema: {DB_SCHEMA or '(default)'}")
    init_db()
    if a.cmd == "init-db":
        print("Tables ready.")
        return 0
    pw = getpass.getpass("Password: ")
    if pw != getpass.getpass("Repeat password: "):
        print("Passwords do not match.", file=sys.stderr)
        return 1
    with SessionLocal() as db:
        try:
            u = create_user(db, a.email, a.name, a.role, pw)
        except ValueError as e:
            print(str(e), file=sys.stderr)
            return 1
    print(f"Created {u.role} {u.email}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
