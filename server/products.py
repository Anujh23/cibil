"""Products = built-in brand profiles (cibil_core/profiles.py) + payday products added from the app (DB)."""
from __future__ import annotations

import re

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from cibil_core.profiles import PROFILES, get_profile, new_brand_profile

from .auth import audit, current_user, require_admin
from .db import get_db
from .models import Product, User

router = APIRouter()
OTHER = "_other"
PREFIX_RE = re.compile(r"^[A-Z]{2,6}$")
CODE_RE = re.compile(r"^[A-Z0-9]{1,10}$")


def all_profiles(db: Session) -> dict[str, dict]:
    """key -> full profile; built-ins first, then active app-added products in the order they were added."""
    out = {k: get_profile(k) for k in PROFILES}
    for p in db.scalars(select(Product).where(Product.is_active.is_(True)).order_by(Product.id)):
        if p.key not in out:
            prof = new_brand_profile(p.label, p.prefixes.split(","), p.key)
            prof["custom"] = True
            out[p.key] = prof
    return out


def profile_for(db: Session, key: str) -> dict | None:
    return all_profiles(db).get(key) if key and key != OTHER else None


def check_new(db: Session, name: str, prefixes: list[str] | str, code: str = "") -> tuple[str, list[str], str]:
    """Validate a new product. Returns (label, prefixes, code); raises ValueError in plain English."""
    name = re.sub(r"\s+", " ", (name or "").strip())
    if not 2 <= len(name) <= 60 or not re.search(r"[A-Za-z]", name):
        raise ValueError("Product name: 2 to 60 characters, for example Credit Sure.")
    if isinstance(prefixes, str):
        prefixes = re.split(r"[,\s;]+", prefixes)
    pf = list(dict.fromkeys(p.strip().upper() for p in prefixes if p and p.strip()))
    if not pf or len(pf) > 5 or not all(PREFIX_RE.match(p) for p in pf):
        raise ValueError("Loan-number prefix: 2 to 6 letters, for example CRS. Separate several with commas.")
    code = re.sub(r"\s+", "", (code or "").upper()) or pf[0]
    if not CODE_RE.match(code):
        raise ValueError("File-name code: letters or digits only, up to 10.")
    profs = all_profiles(db)
    if code in profs or code == OTHER.upper():
        raise ValueError(f"The code {code} is already used by {profs[code]['label'] if code in profs else 'the app'}. "
                         f"If this is that product, choose it from the list instead.")
    for k, p in profs.items():
        for q in p["account_prefixes"]:
            clash = [x for x in pf if x.startswith(q.upper()) or q.upper().startswith(x)]
            if clash:   # the engine picks loans by "starts with", so LP and LPCP would grab each other's loans
                raise ValueError(f"Prefix {clash[0]} overlaps {q}, which belongs to {p['label']}. "
                                 f"If this is that product, choose it from the list instead.")
    if name.upper() == code and pf != [code]:
        label = f"{code} ({', '.join(pf)})"          # name read from a file name: D2D + DTD -> "D2D (DTD)"
    else:
        label = name if code.lower() in name.lower() else f"{name} ({code})"
    return label, pf, code


def add_product(db: Session, name: str, prefixes, code: str, user: User) -> Product:
    label, pf, code = check_new(db, name, prefixes, code)
    p = db.scalar(select(Product).where(Product.key == code))      # removed earlier -> bring it back with new details
    if p is None:
        p = Product(key=code, label=label, prefixes=",".join(pf), created_by=user.id)
        db.add(p)
    else:
        p.label, p.prefixes, p.is_active, p.created_by = label, ",".join(pf), True, user.id
    db.commit()
    return p


def product_json(p: dict) -> dict:
    return {"key": p["key"], "label": p["label"], "product_type": p["product_type"],
            "prefixes": p["account_prefixes"], "code": p["brand_suffix"], "custom": bool(p.get("custom"))}


class NewProduct(BaseModel):
    name: str
    prefixes: str
    code: str = ""


@router.get("/api/products")
def list_products(user: User = Depends(current_user), db: Session = Depends(get_db)):
    return {"products": [product_json(p) for p in all_profiles(db).values()]}


@router.post("/api/products")
def create_product(body: NewProduct, request: Request, user: User = Depends(current_user),
                   db: Session = Depends(get_db)):
    """Any signed-in user can add a payday product (accounts are created by an admin only)."""
    try:
        p = add_product(db, body.name, body.prefixes, body.code, user)
    except ValueError as e:
        raise HTTPException(422, str(e))
    audit(db, "product_added", request, user=user, key=p.key, prefixes=p.prefixes)
    return product_json(all_profiles(db)[p.key])


@router.delete("/api/products/{key}")
def remove_product(key: str, request: Request, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    """Hide an app-added product (built-ins cannot be removed). Its past runs stay in History."""
    p = db.scalar(select(Product).where(Product.key == key.upper(), Product.is_active.is_(True)))
    if p is None:
        raise HTTPException(404, "Only products added in the app can be removed.")
    p.is_active = False
    db.commit()
    audit(db, "product_removed", request, user=admin, key=p.key)
    return {"ok": True}
