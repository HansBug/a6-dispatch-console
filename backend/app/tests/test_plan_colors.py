"""Supplier identities are shared by observer selections, procurement plans, and chart exports."""

import json
import os
from datetime import datetime, timedelta, timezone

import pytest

from app import domain
from app.models import ColorSource
from app.procurement_api import service
from app.procurement_api.models import PlanAttempt, ProcurementState
from .pg import database

pytestmark = pytest.mark.skipif(not os.getenv("A6_CATALOG_TEST_DSN"), reason="requires disposable PostgreSQL")


def test_unpublished_ready_plan_assigns_and_expires_global_supplier_colors(monkeypatch, tmp_path):
    model = "Sample-Model"
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(domain, "validate_model", lambda *args: {"model": model, "protocol": "chat"})
    with database() as instance:
        instance.upgrade()
        with instance.sessions.begin() as db:
            registration = domain.create_model(db, {"model": model, "expected_revision": 1})
            assert registration["model"]["exposure"]["desired"] is False
            db.add(
                ColorSource(
                    model=model,
                    source="market",
                    observed_at=now,
                    expires_at=now + timedelta(minutes=5),
                    as_of=now,
                    supplier_ids=[44],
                )
            )
            domain.refresh_visuals(db)
        with instance.sessions.begin() as db:
            job = service.claim_plan(db)
        plan = {
            "schema": 1,
            "revision": "e1c2f4a600000001",
            "model": model,
            "protocol": "chat",
            "feasible": True,
            "asof": int(now.timestamp()),
            "accounts": [
                {"supplier_id": 11, "channel_id": 10, "listing_id": 101, "share": 1},
                {"supplier_id": 12, "channel_id": 20, "listing_id": 102, "share": 0},
                {"supplier_id": 13, "channel_id": 30, "listing_id": 103, "share": 0},
            ],
            "failovers": {"11": {"weights": {"12": 1}}},
        }
        with instance.sessions.begin() as db:
            assert service.complete_plan(db, job, {"status": "ready", "plan": plan, "evidence": {}})
        with instance.sessions.begin() as db:
            domain.materialize(db, tmp_path)
            colors = domain.get_colors(db)
            assert json.loads((tmp_path / "colors.json").read_text()) == colors
            assigned = {r["supplier_id"]: r["display_color"] for r in colors["merchants"] if r["selected"]}
            assert set(assigned) == {11, 12, 44}
            assert len(set(assigned.values())) == 3
            assert colors["neutral"] not in assigned.values()
            # Wall-clock expiry applies even before the next projection or allocation job.
            attempt = db.get(PlanAttempt, db.get(ProcurementState, model).latest_id)
            attempt.plan = {**attempt.plan, "asof": int((now - timedelta(hours=2)).timestamp())}
        with instance.sessions.begin() as db:
            colors = domain.get_colors(db)
            selected = {r["supplier_id"] for r in colors["merchants"] if r["selected"]}
            assert selected == {44}
            inactive = [r for r in colors["merchants"] if r["supplier_id"] in (11, 12)]
            assert all(
                r["display_color"] == colors["neutral"] and r["color"] == assigned[r["supplier_id"]]
                for r in inactive
            )
