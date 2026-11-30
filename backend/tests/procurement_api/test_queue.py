"""Queue durability, readback and races against an isolated, migrated PostgreSQL schema."""
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch

import pytest
from sqlalchemy import select, func, text
from sqlalchemy.orm import sessionmaker

from app.tests.pg import database


pytestmark = pytest.mark.skipif(not os.environ.get("A6_CATALOG_TEST_DSN"), reason="requires disposable PostgreSQL")


@pytest.fixture
def workspace_db():
    with database() as db:
        db.upgrade()
        yield db


@pytest.fixture
def sessions(workspace_db):
    return workspace_db.sessions


def register(db, name="new-model", protocol="messages"):
    from app.models import CatalogModel
    from app.procurement_api.service import catalog_changed

    model = CatalogModel(model=name, display_name=name, protocol=protocol, vendor="other",
                         enabled=True, revision=2)
    db.add(model)
    db.flush()
    return catalog_changed(db, model)


def success(job, *, revision="e1c2f4a600000001"):
    # Two real assignments in this frozen test market; application preserves the IDs and shares.
    return {"status": "ready", "reason": None,
            "plan": {"model": job.model, "protocol": job.protocol, "schema": 1, "revision": revision,
                     "asof": int(time.time()), "feasible": True,
                     "accounts": [{"supplier_id": 12, "channel_id": 28, "listing_id": 39, "share": .6},
                                  {"supplier_id": 17, "channel_id": 22, "listing_id": 45, "share": .4}],
                     "failovers": {"12": {"weights": {"17": 1}}}},
            "evidence": {"market": {"exact_listings": 2}, "analysis": {"feasible": True},
                         "native": {"sample_count": 0}}}


def make_due(db, model="new-model"):
    from app.procurement_api.models import ProcurementState
    state = db.get(ProcurementState, model)
    state.next_run_at = db.scalar(select(func.now())) - timedelta(seconds=1)


def test_registered_row_and_first_job_commit_together_with_exact_plan_and_failure_history(sessions):
    from app.procurement_api.service import allocation_for, claim_plan, complete_plan

    with sessions.begin() as db:
        initial = register(db)
        assert initial["status"] == "queued" and initial["next_run_at"]
        assert initial["latest"] is None and initial["last_success"] is None
        assert initial["exposure"]["desired"] is False
    with sessions.begin() as db:
        job = claim_plan(db)
        assert (job.model, job.protocol, job.previous) == ("new-model", "messages", None)
    with sessions.begin() as db:
        assert allocation_for(db, job.model)["status"] == "running"
        result = success(job)
        assert complete_plan(db, job, result)
    with sessions.begin() as db:
        first = allocation_for(db, job.model)
        assert first["status"] == "ready"
        assert first["latest"]["plan"] == result["plan"]
        assert first["last_success"]["evidence"] == result["evidence"]
        assert first["history"][0]["id"] == first["latest"]["id"]
        assert claim_plan(db) is None
        make_due(db)
    with sessions.begin() as db:
        following = claim_plan(db)
        assert following.previous == result["plan"]
    with sessions.begin() as db:
        complete_plan(db, following, {"status": "infeasible", "plan": None,
                                      "reason": "no_feasible_allocation",
                                      "evidence": {"market": {"exact_listings": 1}}})
        view = allocation_for(db, following.model)
        assert view["status"] == "infeasible"
        assert view["latest"]["reason"] == "no_feasible_allocation"
        assert view["latest"]["evidence"] == {"market": {"exact_listings": 1}}
        assert view["last_success"] == first["latest"]
        assert [a["status"] for a in view["history"]] == ["infeasible", "ready"]


def test_workers_claim_once_and_expired_worker_cannot_overwrite_replacement(sessions):
    from app.procurement_api.models import ProcurementState
    from app.procurement_api.service import allocation_for, claim_plan, complete_plan

    with sessions.begin() as db:
        register(db)
    gate = Barrier(2)
    def race():
        with sessions.begin() as db:
            gate.wait(timeout=5)
            return claim_plan(db)
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [j for j in pool.map(lambda _: race(), range(2)) if j]
    assert len(jobs) == 1
    with sessions.begin() as db:
        state = db.get(ProcurementState, jobs[0].model)
        state.lease_until = db.scalar(select(func.now())) - timedelta(seconds=1)
    with sessions.begin() as db:
        retry = claim_plan(db)
        assert retry and retry.token != jobs[0].token
    with sessions.begin() as db:
        assert complete_plan(db, retry, success(retry))
    with sessions.begin() as db:
        assert not complete_plan(db, jobs[0], {"status":"error", "reason":"market_unavailable", "evidence": {}})
        assert [a["status"] for a in allocation_for(db, retry.model)["history"]] == ["ready"]


def test_archive_pauses_and_restore_restarts_without_erasing_history(sessions):
    from app.models import CatalogModel
    from app.procurement_api.service import allocation_for, catalog_changed, claim_plan, complete_plan

    with sessions.begin() as db:
        register(db)
        first = claim_plan(db)
        complete_plan(db, first, success(first))
        make_due(db)
    with sessions.begin() as db:
        interrupted = claim_plan(db)
    with sessions.begin() as db:
        row = db.get(CatalogModel, "new-model")
        row.enabled = False
        row.archived_at = db.scalar(select(func.now()))
        row.revision += 1
        assert catalog_changed(db, row)["status"] == "paused"
    with sessions.begin() as db:
        assert not complete_plan(db, interrupted, success(interrupted))
        assert claim_plan(db) is None
        row = db.get(CatalogModel, "new-model")
        row.enabled, row.archived_at, row.revision = True, None, row.revision + 1
        assert catalog_changed(db, row)["status"] == "queued"
    with sessions.begin() as db:
        assert claim_plan(db).protocol == "messages"
        assert len(allocation_for(db, "new-model")["history"]) == 1


def test_exposure_only_acknowledges_gateway_readback_and_uses_the_saved_plan(sessions):
    from app.catalog_market import DomainError
    from app.models import CatalogModel
    from app.procurement_api.service import (allocation_for, assert_can_pause, claim_plan, claim_publication,
                                             complete_plan, complete_publication, set_exposure)

    with sessions.begin() as db:
        doc = register(db)
        job = claim_plan(db)
        plan = success(job)
        complete_plan(db, job, plan)
        assert claim_publication(db) is None
        requested = set_exposure(db, job.model, True, doc["exposure"]["version"])
        assert requested["status"] == "pending" and requested["effective"] is None
        with pytest.raises(DomainError) as blocked:
            assert_can_pause(db, db.get(CatalogModel, job.model))
        assert blocked.value.status_code == 409
    with sessions.begin() as db:
        publishing = claim_publication(db)
        assert publishing.desired and not publishing.primary and publishing.plan == plan["plan"]
        assert publishing.plan_id == allocation_for(db, job.model)["last_success"]["id"]
    with sessions.begin() as db:
        assert claim_publication(db) is None
        complete_publication(db, publishing, {"status": "open", "effective": True,
                            "group_id": 4, "channel_id": 8, "applied_revision": "fa42867380112a53",
                            "applied_plan_id": str(publishing.plan_id), "reason": None,
                            "accounts": [], "token": "sensitive-canary"})
        live = allocation_for(db, job.model)["exposure"]
        assert live["effective"] is True and live["status"] == "on"
        assert live["applied_plan_id"] == publishing.plan_id and live["checked_at"]
        assert "sensitive-canary" not in repr(live)
        with pytest.raises(DomainError) as stale:
            set_exposure(db, job.model, False, doc["exposure"]["version"])
        assert stale.value.status_code == 409
        off = set_exposure(db, job.model, False, live["version"])
        assert off["effective"] is True and off["status"] == "pending"
    with sessions.begin() as db:
        closing = claim_publication(db)
        assert not closing.desired and closing.group_id == 4 and closing.channel_id == 8
        complete_publication(db, closing, {"status": "closed", "effective": False, "group_id": 4,
                                          "channel_id": 8, "applied_revision": None, "applied_plan_id": None})
        closed = allocation_for(db, job.model)["exposure"]
        assert closed["effective"] is False and closed["status"] == "off"
        assert_can_pause(db, db.get(CatalogModel, job.model))


def test_latest_failure_and_old_snapshot_cannot_open_a_new_route(sessions):
    from app.procurement_api.service import (allocation_for, claim_plan, claim_publication, complete_plan,
                                             set_exposure)
    with sessions.begin() as db:
        first = register(db)
        job = claim_plan(db)
        result = success(job)
        complete_plan(db, job, result)
        set_exposure(db, job.model, True, first["exposure"]["version"])
        with patch("app.procurement_api.service._now", return_value=db.scalar(select(func.now()))+timedelta(hours=1)):
            assert claim_publication(db) is None
        assert allocation_for(db, job.model)["exposure"]["effective"] is None
        make_due(db)
    with sessions.begin() as db:
        next_job = claim_plan(db)
        complete_plan(db, next_job, {"status":"error", "reason":"market_unavailable",
                                     "evidence": {"market": {"fresh": False}}})
        assert claim_publication(db) is None
        view = allocation_for(db, next_job.model)
        assert view["latest"]["reason"] == "market_unavailable"
        assert view["last_success"]["id"] != view["latest"]["id"]


def test_legacy_rows_are_queued_by_migration_without_fabricating_gateway_state():
    from app.db import build_engine, upgrade_database
    from app.procurement_api.service import allocation_for

    with database() as test_db:
        engine = build_engine(test_db.dsn)
        try:
            with engine.begin() as conn:
                upgrade_database(conn, "0002_catalog")
                conn.execute(text("""INSERT INTO ws_native_binding (singleton,model,protocol,vendor,group_id,channel_id)
                    VALUES (true,'main-model','responses','other',5,9)"""))
                conn.execute(text("""INSERT INTO ws_models (model,display_name,protocol,vendor,group_id,channel_id,revision)
                    VALUES ('main-model','Main','responses','other',5,9,1),
                           ('second-model','Second','chat','other',NULL,NULL,2)"""))
                upgrade_database(conn)
            with sessionmaker(engine).begin() as db:
                main, second = (allocation_for(db, model) for model in ("main-model","second-model"))
                assert main["status"] == second["status"] == "queued"
                assert main["exposure"]["desired"] is True and main["exposure"]["effective"] is None
                assert (main["exposure"]["group_id"],main["exposure"]["channel_id"]) == (5,9)
                assert second["exposure"]["desired"] is False and second["last_success"] is None
        finally:
            engine.dispose()


def test_changed_intent_is_fenced_during_native_staging_and_reconciles_the_last_readback(sessions):
    from app.procurement_api.service import (allocation_for, claim_plan, claim_publication, complete_plan,
                                             complete_publication, current_publication, set_exposure)
    with sessions.begin() as db:
        register(db)
        job = claim_plan(db)
        complete_plan(db, job, success(job))
        set_exposure(db, job.model, True, 1)
        opening = claim_publication(db)
        assert current_publication(db, opening)
    with sessions.begin() as db:
        set_exposure(db, job.model, False, 2)
        assert not current_publication(db, opening)
        assert claim_publication(db) is None
    with sessions.begin() as db:
        complete_publication(db, opening, {"status":"open","effective":True,
                             "applied_plan_id": str(opening.plan_id), "applied_revision":"abcd100020003000"})
        latest = allocation_for(db, job.model)["exposure"]
        assert latest["effective"] is True and not latest["desired"] and latest["status"] == "pending"
    with sessions.begin() as db:
        closing = claim_publication(db)
        assert closing and not closing.desired


def test_cannot_persist_a_stale_calculation_as_a_new_success(sessions):
    from app.procurement_api.service import allocation_for, claim_plan, complete_plan
    with sessions.begin() as db:
        register(db)
        job = claim_plan(db)
        result = success(job)
        result["plan"]["asof"] -= 3600
        complete_plan(db, job, result)
        view = allocation_for(db, job.model)
        assert view["latest"]["status"] == "error"
        assert view["latest"]["reason"] == "market_snapshot_expired"
        assert view["last_success"] is None


def test_never_records_an_untrusted_adapter_reason_in_publication_history(sessions):
    from app.procurement_api.service import (allocation_for, claim_plan, claim_publication, complete_plan,
                                             complete_publication, set_exposure)
    with sessions.begin() as db:
        register(db)
        plan = claim_plan(db)
        complete_plan(db, plan, success(plan))
        set_exposure(db, plan.model, True, 1)
        job = claim_publication(db)
        complete_publication(db, job, {"effective":None, "reason":"secret_provider_access_token"})
        returned = allocation_for(db, job.model)["exposure"]
        assert returned["reason"] == "native_readback_unverified"
        assert "secret_provider_access_token" not in repr(returned)
        assert set_exposure(db, job.model, True, returned["version"])["status"] == "pending"
        assert claim_publication(db) is not None


def test_an_opening_generation_can_finish_before_a_short_cadence_recomputes(sessions):
    from app.procurement_api.service import (claim_plan, claim_publication, complete_plan,
                                             complete_publication, set_exposure)
    with sessions.begin() as db:
        register(db)
        plan = claim_plan(db)
        complete_plan(db, plan, success(plan))
        set_exposure(db, plan.model, True, 1)
        opening = claim_publication(db)
        make_due(db)
        assert claim_plan(db) is None
        complete_publication(db, opening, {"status":"open", "effective":True,
                             "applied_plan_id": str(opening.plan_id), "applied_revision":"abcd100020003000"})
        assert claim_plan(db)


def test_pause_requires_both_durable_state_rows(sessions):
    from app.catalog_market import DomainError
    from app.models import CatalogModel
    from app.procurement_api.models import Exposure
    from app.procurement_api.service import assert_can_pause
    with sessions.begin() as db:
        register(db)
        db.delete(db.get(Exposure, "new-model"))
        db.flush()
        with pytest.raises(DomainError) as missing:
            assert_can_pause(db, db.get(CatalogModel, "new-model"))
        assert missing.value.status_code == 503


def test_unfinished_opening_requires_remote_absence_proof_after_a_worker_restart(sessions):
    from app.procurement_api.models import Exposure
    from app.procurement_api.service import claim_plan, claim_publication, complete_plan, set_exposure

    with sessions.begin() as db:
        register(db)
        plan = claim_plan(db)
        complete_plan(db, plan, success(plan))
        set_exposure(db, plan.model, True, 1)
        assert claim_publication(db).desired
    with sessions.begin() as db:
        row = db.get(Exposure, "new-model")
        row.lease_until = db.scalar(select(func.now())) - timedelta(seconds=1)
        set_exposure(db, plan.model, False, 2)
    with sessions.begin() as db:
        closing = claim_publication(db)
        assert not closing.desired and closing.group_id is None and closing.channel_id is None
        assert closing.verify_absence


def test_cancelling_a_first_opening_that_failed_before_any_mutation_can_finish_without_credentials(sessions):
    from app.procurement_api.service import (claim_plan, claim_publication, complete_plan,
                                             complete_publication, set_exposure)
    with sessions.begin() as db:
        register(db)
        plan = claim_plan(db)
        complete_plan(db, plan, success(plan))
        set_exposure(db, plan.model, True, 1)
        job = claim_publication(db)
        complete_publication(db, job, {"status":"pending", "effective":None, "reason":"worker_not_configured",
                                      "no_mutation_attempted":True})
        set_exposure(db, plan.model, False, 2)
        assert not claim_publication(db).verify_absence


def test_initial_calculation_takes_precedence_over_existing_periodic_backlog(sessions):
    from app.procurement_api.service import claim_plan, complete_plan
    with sessions.begin() as db:
        register(db, "old-model")
        previous = claim_plan(db)
        complete_plan(db, previous, success(previous))
        make_due(db, "old-model")
        register(db, "fresh-model")
        assert claim_plan(db).model == "fresh-model"


def test_palette_selection_uses_only_fresh_positive_or_real_failover_suppliers(sessions):
    from app.models import MerchantColor
    from app.procurement_api.service import claim_plan, complete_plan, selected_plan_suppliers
    with sessions.begin() as db:
        register(db)
        job = claim_plan(db)
        result = success(job)
        result["plan"]["accounts"].extend([
            {"supplier_id":32, "channel_id":120, "listing_id":211, "share":0},
            {"supplier_id":44, "channel_id":121, "listing_id":212, "share":0},
        ])
        result["plan"]["failovers"] = {"12":{"weights":{"17":0.7,"32":0.3,"44":0}}}
        complete_plan(db, job, result)
        assert selected_plan_suppliers(db) == {12,17,32}
        assert {c.supplier_id for c in db.scalars(select(MerchantColor)) if c.selected} == {12,17,32}
        make_due(db)
        retry = claim_plan(db)
        complete_plan(db,retry,{"status":"infeasible","reason":"no_tradeable_capacity","evidence":{}})
        assert selected_plan_suppliers(db) == set()
        assert {c.supplier_id for c in db.scalars(select(MerchantColor)) if c.selected} == set()


def test_invalid_candidate_or_outage_structure_becomes_durable_failure(sessions):
    from app.procurement_api.service import claim_plan, complete_plan, allocation_for
    with sessions.begin() as db:
        register(db)
        job = claim_plan(db)
        result = success(job)
        result["plan"]["failovers"] = ["not a supplier outage map"]
        complete_plan(db, job, result)
        doc = allocation_for(db, job.model)
        assert doc["status"] == "error" and doc["latest"]["reason"] == "invalid_planner_result"
        assert doc["last_success"] is None


def test_verified_older_native_head_recovers_its_saved_plan_id_after_lost_ack(sessions):
    from app.procurement_api.service import (allocation_for, claim_plan, claim_publication, complete_plan,
                                             complete_publication, set_exposure)
    with sessions.begin() as db:
        register(db)
        plan = claim_plan(db)
        complete_plan(db, plan, success(plan))
        old_id = allocation_for(db, plan.model)["latest"]["id"]
        make_due(db)
        newer = claim_plan(db)
        complete_plan(db, newer, success(newer, revision="e3c2f4a600000001"))
        set_exposure(db, plan.model, True, 1)
        opening = claim_publication(db)
        complete_publication(db, opening, {"status":"degraded", "reason":"price_changed", "effective":True,
                             "applied_plan_id":str(old_id), "applied_revision":"abcd100020003000"})
        result = allocation_for(db, plan.model)["exposure"]
        assert result["status"] == "error" and result["effective"] is True
        assert result["applied_plan_id"] == old_id and result["applied_plan_id"] != opening.plan_id
