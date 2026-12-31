"""Home grid (brand x cycle for a month), brands, cycle helper."""
from __future__ import annotations

import calendar
import os
from datetime import date, timedelta

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from cibil_core import engine

from . import api_runs
from .api_files import MAX_UPLOAD_MB
from .api_runs import APP_CYCLES, CYCLE_NAMES, OTHER, _iso, last_cycle_date
from .auth import current_user
from .db import get_db
from .models import Run, User
from .products import all_profiles, product_json

router = APIRouter()


def due_days() -> int:
    """Days after the reporting date by which the upload is due (assumption: 7, override with DUE_DAYS)."""
    try:
        return int(os.environ.get("DUE_DAYS", "7"))
    except ValueError:
        return 7


def track_from() -> tuple[int, int]:
    """First month the Home grid shows (older months are hidden). Default Dec 2026, override with TRACK_FROM=YYYY-MM."""
    try:
        y, m = (int(x) for x in os.environ.get("TRACK_FROM", "2026-12").split("-"))
        date(y, m, 1)
        return y, m
    except ValueError:
        return 2026, 12


def cycle_date(y: int, m: int, cycle: str) -> date:
    return date(y, m, {"W1": 9, "W2": 16, "W3": 23}.get(cycle) or calendar.monthrange(y, m)[1])


@router.get("/api/brands")
def brands(user: User = Depends(current_user), db: Session = Depends(get_db)):
    return {"brands": [product_json(p) for p in all_profiles(db).values()]
            + [{"key": OTHER, "label": "Other payday brand", "product_type": "Payday", "custom": False}],
            "cycles": [{"key": c, "name": CYCLE_NAMES[c]} for c in APP_CYCLES], "max_upload_mb": MAX_UPLOAD_MB}


@router.get("/api/cycle-info")
def cycle_info(date_: str | None = None, user: User = Depends(current_user)):
    """Default reporting date + suggested cycle (same rules as the Streamlit app)."""
    t = api_runs.today()
    try:
        d = date.fromisoformat(date_) if date_ else last_cycle_date(t)
    except ValueError:
        raise HTTPException(422, "date must be YYYY-MM-DD.")
    sug = engine.suggest_cycle(d)
    return {"default_date": last_cycle_date(t).isoformat(), "date": d.isoformat(),
            "suggested_cycle": sug if sug in APP_CYCLES else None, "is_reporting_day": sug in APP_CYCLES,
            "max_date": (t - timedelta(days=1)).isoformat()}


@router.get("/api/home")
def home(month: str | None = None, user: User = Depends(current_user), db: Session = Depends(get_db)):
    t = api_runs.today()
    try:
        y, m = (int(x) for x in month.split("-")) if month else (t.year, t.month)
        date(y, m, 1)
    except ValueError:
        raise HTTPException(422, "month must be YYYY-MM.")
    min_y, min_m = track_from()
    if (y, m) < (min_y, min_m):
        y, m = min_y, min_m
    first, last = date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])
    runs = db.scalars(select(Run).where(Run.report_date >= first, Run.report_date <= last, Run.is_test.is_(False),
                                        Run.status != "superseded").order_by(Run.id)).all()
    names = {u.id: u.name for u in db.scalars(select(User))}
    out = []
    for k, prof in all_profiles(db).items():
        row = {"brand_key": k, "brand_label": prof["label"], "custom": bool(prof.get("custom")), "cycles": []}
        for c in APP_CYCLES:
            rd = cycle_date(y, m, c)
            due = rd + timedelta(days=due_days())
            mine = [r for r in runs if r.brand_key == k and r.cycle == c and r.report_date == rd]
            up = next((r for r in reversed(mine) if r.status == "uploaded"), None)
            last_run = up or (mine[-1] if mine else None)
            if up:
                status = "uploaded"
            elif due < t:
                status = "overdue"
            elif mine:
                status = "draft"
            else:
                status = "not_started"
            row["cycles"].append({
                "cycle": c, "report_date": rd.isoformat(), "due_date": due.isoformat(), "days_left": (due - t).days,
                "status": status, "has_draft": bool(mine) and up is None,
                "run_id": last_run.id if last_run else None,
                "file": last_run.output_name if last_run else None,
                "by": names.get(last_run.uploaded_by if up else last_run.created_by) if last_run else None,
                "at": _iso(up.uploaded_at if up else last_run.created_at) if last_run else None})
        out.append(row)
    return {"month": f"{y:04d}-{m:02d}", "min_month": f"{min_y:04d}-{min_m:02d}", "today": t.isoformat(), "rows": out}
