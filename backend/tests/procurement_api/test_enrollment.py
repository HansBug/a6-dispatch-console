from datetime import datetime, timedelta, timezone

from app.procurement_api import service, worker
from .test_queue import make_due, pytestmark as pytestmark, register, success


TARGET = {"model":"new-model","supplier_id":77,"channel_id":60,"listing_id":91,"share":0.7,"role":"primary",
          "domain":"77","price_micros":{"input_price_micros":70,"output_price_micros":100,
          "cache_read_price_micros":5,"cache_write_price_micros":90,"per_request_price_micros":0},
          "pricing_currency":"USD","pricing_unit":"per_1m_tokens","charge_type":"per_token"}


def proposed(job):
    result = success(job)
    plan = result["plan"]
    plan["enrollment_targets"] = [dict(TARGET)]
    result["evidence"]["analysis"].update(
        market_target={"accounts":[dict(TARGET)], "scope":"full_public_search"},
        executable={"accounts":plan["accounts"], "scope":"bound_pool"},
        enrollment_targets=[dict(TARGET)],
    )
    return result


def publication(db):
    register(db)
    plan = service.claim_plan(db)
    service.complete_plan(db, plan, proposed(plan))
    service.set_exposure(db, plan.model, True, 1)
    return service.claim_publication(db)


def receipt(job):
    return {"status":"open","effective":True,"applied_plan_id":str(job.plan_id),
            "applied_revision":"fed0f00d00000001","group_id":4,"channel_id":8,
            "reason":"enrollment_pending","enrollment":[
                {**{k:TARGET[k] for k in ("supplier_id","channel_id","listing_id")},
                 "state":"pending","reason":"issuance_unconfirmed","api_key":"private-key-canary",
                 "checked_at":datetime.now(timezone.utc).isoformat(), "provider_body":"private-upstream-canary"}]}


def test_worker_passes_database_intent_and_readback_even_on_cold_and_reopening(sessions, monkeypatch):
    from dispatch import model_planning
    with sessions.begin() as db:
        job = publication(db)
        assert service.complete_publication(db, job, receipt(job))
        make_due(db)
        on = service.claim_plan(db)
        assert (on.exposure_desired,on.exposure_effective) == (True, True)
        captured = {}
        monkeypatch.setattr(model_planning, "compute_model_plan",
                            lambda m,p,**kw: captured.update(model=m,protocol=p,**kw))
        worker._calculate(on)
        assert captured["exposure_desired"] is True and captured["exposure_effective"] is True
        service.set_exposure(db, job.model, False, 2)
        assert not service.complete_plan(db, on, proposed(on))
        closing = service.claim_publication(db)
        service.complete_publication(db, closing, {"status":"closed","effective":False,"group_id":4,"channel_id":8})
        service.set_exposure(db, job.model, True, 3)
        reopening = service.claim_plan(db)
        assert (reopening.exposure_desired,reopening.exposure_effective) == (True, False)
        assert service.claim_publication(db) is None  # Never reopen with the obsolete bound-only plan.


def test_pending_candidate_only_records_public_receipt_for_exact_listing_and_plan(sessions):
    with sessions.begin() as db:
        job = publication(db)
        report = receipt(job)
        report["enrollment"].append({**report["enrollment"][0],"listing_id":999,"state":"ready"})
        assert service.complete_publication(db, job, report)
        doc = service.allocation_for(db, job.model)
        view = doc["exposure"]
        assert view["status"] == "on" and view["effective"] is True and view["reason"] == "enrollment_pending"
        assert view["enrollment_plan_id"] == view["applied_plan_id"] == job.plan_id
        assert view["enrollment"] == [{k:report["enrollment"][0][k] for k in (
            "supplier_id","channel_id","listing_id","state","reason","checked_at")}]
        assert "private-" not in repr(doc)
        assert doc["latest"]["plan"]["accounts"][0]["supplier_id"] == 12
        assert doc["latest"]["evidence"]["analysis"]["market_target"]["accounts"][0]["supplier_id"] == 77
        assert doc["latest"]["plan"]["enrollment_targets"][0]["listing_id"] == 91


def test_exact_head_checkpoint_survives_candidate_timeout_without_releasing_the_lease(sessions):
    with sessions.begin() as db:
        job = publication(db)
    with sessions.begin() as db:
        assert not service.checkpoint_publication(db, job, {**receipt(job),"applied_plan_id":"991"})
        assert service.checkpoint_publication(db, job, receipt(job))
    with sessions.begin() as db:
        assert service.claim_publication(db) is None
        assert service.current_publication(db, job)
        assert service.complete_publication(db, job, {"status":"error","reason":"publication_timeout"})
        view = service.exposure_for(db, job.model)
        assert view["status"] == "on" and view["effective"] is True and view["applied_plan_id"] == job.plan_id
        assert view["reason"] == "enrollment_pending"
        assert view["enrollment"][0]["state"] == "pending"
        assert not service.checkpoint_publication(db, job, receipt(job))


def test_new_plan_cannot_inherit_candidate_or_effective_acknowledgment_from_other_head(sessions):
    with sessions.begin() as db:
        old = publication(db)
        assert service.complete_publication(db, old, receipt(old))
        make_due(db)
        new = service.claim_plan(db)
        service.complete_plan(db, new, proposed(new))
        newer = service.claim_publication(db)
        assert newer.plan_id != old.plan_id
        assert not service.checkpoint_publication(db, newer, receipt(old))
        service.complete_publication(db, newer, {"status":"error", "reason":"publication_timeout"})
        view = service.exposure_for(db, new.model)
        assert view["status"] == "error" and view["effective"] is None
        assert view["enrollment_plan_id"] is None and view["enrollment"] == []


def failed_pool(job):
    import time
    from datetime import timedelta
    return {"status":"infeasible", "reason":"no_tradeable_bound_capacity", "plan":None, "evidence":{"analysis":{
        "recovery":{"model":job.model, "protocol":job.protocol, "scope":"bound_pool","binding_source":"exposure_registry",
                    "asof":int(time.time()), "expires_at":(datetime.now(timezone.utc)+timedelta(minutes=5)).isoformat(),
                    "enrollment_targets":[dict(TARGET)], "binding_rechecks":[]},
        "enrollment_targets":[dict(TARGET)],"executable":{"scope":"bound_pool","feasible":False,"accounts":[]}}}}


def test_recovery_attempt_prepares_candidates_and_preserves_the_verified_old_gate(sessions):
    with sessions.begin() as db:
        old = publication(db)
        service.complete_publication(db, old, receipt(old))
        make_due(db)
        calc = service.claim_plan(db)
        service.complete_plan(db, calc, failed_pool(calc))
        doc = service.allocation_for(db, calc.model)
        attempt_id = doc["latest"]["id"]
        assert doc["latest"]["plan"] is None and doc["latest"]["reason"] == "no_tradeable_bound_capacity"
        work = service.claim_publication(db)
        assert work.plan_id is None and work.plan is None and work.recovery["attempt_id"] == attempt_id
        report = {**receipt(old), "status":"degraded", "effective":None, "gate_enabled":True,
                  "preparation_plan_id":str(attempt_id)}
        assert service.checkpoint_publication(db, work, report)
    with sessions.begin() as db:
        assert service.complete_publication(db, work, {"status":"error","reason":"publication_timeout"})
        view = service.exposure_for(db, calc.model)
        assert view["gate_enabled"] is True and view["effective"] is None
        assert view["applied_plan_id"] == old.plan_id != view["enrollment_plan_id"] == attempt_id
        assert view["enrollment"][0]["reason"] == "issuance_unconfirmed"


def test_closing_a_degraded_gate_discards_its_bound_only_queued_recovery(sessions):
    with sessions.begin() as db:
        prior = publication(db)
        service.complete_publication(db, prior, receipt(prior))
        make_due(db)
        calc = service.claim_plan(db)
        service.complete_plan(db, calc, failed_pool(calc))
        recovery = service.claim_publication(db)
        service.complete_publication(db, recovery, {**receipt(prior), "status": "degraded", "effective": None,
                                     "gate_enabled": True, "preparation_plan_id": str(recovery.recovery["attempt_id"])})
        service.set_exposure(db, prior.model, False, prior.version)
        closing = service.claim_publication(db)
        service.complete_publication(db, closing, {"status":"closed", "effective":False, "group_id":4, "channel_id":8})
        service.set_exposure(db, prior.model, True, closing.version)
        assert service.claim_publication(db) is None
        fresh = service.claim_plan(db)
        assert fresh is not None and fresh.exposure_desired is True and fresh.exposure_effective is False


def test_expired_recovery_quote_stays_in_history_and_never_reaches_the_publisher(sessions):
    with sessions.begin() as db:
        prior = publication(db)
        service.complete_publication(db, prior, receipt(prior))
        make_due(db)
        calc = service.claim_plan(db)
        failure = failed_pool(calc)
        failure["evidence"]["analysis"]["recovery"]["expires_at"] = (
            datetime.now(timezone.utc) - timedelta(seconds=2)).isoformat()
        service.complete_plan(db, calc, failure)
        assert service.allocation_for(db, calc.model)["latest"]["status"] == "infeasible"
        assert service.claim_publication(db) is None


def test_newly_unavailable_incumbent_queues_a_bounded_replan_and_stops_retrying_that_generation(sessions):
    from datetime import timedelta
    from sqlalchemy import func, select
    from app.procurement_api.models import ProcurementState

    with sessions.begin() as db:
        prior = publication(db)
        service.complete_publication(db, prior, receipt(prior))
        make_due(db)
        calc = service.claim_plan(db)
        service.complete_plan(db, calc, proposed(calc))
        work = service.claim_publication(db)
        assert work.plan_id != prior.plan_id
        failed = {**receipt(prior), "reason":"price_changed","status":"degraded","replan_required":True}
        service.complete_publication(db, work, failed)
        now=db.scalar(select(func.clock_timestamp()))
        due=db.get(ProcurementState,work.model).next_run_at
        assert now < due <= now + timedelta(seconds=15)
        assert service.claim_plan(db) is None
        assert service.claim_publication(db) is None
        assert service.exposure_for(db, work.model)["applied_plan_id"] == prior.plan_id


def test_public_planning_sections_exclude_private_binding_and_receipt_fields(sessions):
    with sessions.begin() as db:
        register(db)
        job=service.claim_plan(db)
        result=proposed(job)
        result["plan"]["enrollment_targets"][0].update(api_key="private-planner-canary", account_id=93)
        result["evidence"]["analysis"]["market_target"]["accounts"][0]["headers"]={"authorization":"private-proof-canary"}
        service.complete_plan(db,job,result)
        doc=service.allocation_for(db,job.model)
        assert doc["status"] == "ready" and "private-" not in repr(doc)
        assert doc["latest"]["plan"]["enrollment_targets"][0] == TARGET


def test_real_publisher_entry_checkpoints_in_a_separate_database_transaction(workspace_db, monkeypatch, tmp_path):
    from dispatch.publisher import exposure
    dsn=tmp_path/"db.dsn"
    dsn.write_text(workspace_db.dsn)
    monkeypatch.setenv("WORKSPACE_DATABASE_URL_FILE",str(dsn))
    with workspace_db.sessions.begin() as db:
        job=publication(db)
    def remote(model,protocol,desired,plan_id,plan,*,guard,on_applied,recovery,**options):
        assert guard() and desired and recovery is None and plan["enrollment_targets"] == [TARGET]
        reported=receipt(job)
        on_applied(reported)
        with workspace_db.sessions.begin() as db:
            view=service.exposure_for(db,model)
            assert view["applied_plan_id"] == int(plan_id) and view["status"] == "on"
            assert service.claim_publication(db) is None
        return reported
    monkeypatch.setattr(exposure,"reconcile_exposure",remote)
    finished=worker._reconcile(job)
    with workspace_db.sessions.begin() as db:
        assert service.complete_publication(db,job,finished)


def test_migration_preserves_an_existing_applied_plan_and_signed_in_session():
    from sqlalchemy import text
    from app.db import upgrade_database
    from app.tests.pg import database

    with database() as pg:
        with pg.engine.begin() as conn:
            upgrade_database(conn, "0004_exposure_recovery")
            conn.execute(text("""INSERT INTO ws_models(model,display_name,protocol,vendor,revision)
                                 VALUES ('old-model','Old','messages','other',2)"""))
            user = conn.scalar(text("""INSERT INTO ws_users(username,password_hash,role)
                                       VALUES ('operations','test-hash','operator') RETURNING id"""))
            conn.execute(text("""INSERT INTO ws_sessions(token_hash,user_id,expires_at)
                                 VALUES (decode(repeat('ab',32),'hex'),:user,now()+ interval '1 hour')"""),
                         {"user": user})
            attempt = conn.scalar(text("""INSERT INTO ws_procurement_attempts
                                          (model,catalog_revision,status,calculated_at,plan,evidence)
                                          VALUES ('old-model',2,'ready',now(),jsonb_build_object('schema',1),'{}')
                                          RETURNING id"""))
            conn.execute(text("""INSERT INTO ws_procurement_state(model,catalog_revision,status,latest_id,last_success_id)
                                 VALUES ('old-model',2,'ready',:plan,:plan)"""), {"plan": attempt})
            conn.execute(text("""INSERT INTO ws_model_exposures
                                 (model,desired,effective,status,native_status,checked_at,applied_plan_id,
                                  applied_revision,version,opening_attempted,group_id,channel_id)
                                 VALUES ('old-model',true,true,'on','open',now(),:plan,'fed0f00d00000001',7,true,4,8)"""),
                         {"plan": attempt})

        def snapshot(conn):
            tables = ("ws_users", "ws_sessions", "ws_models", "ws_procurement_state", "ws_procurement_attempts",
                      "ws_model_exposures")
            return {table: dict(conn.execute(text(f"SELECT * FROM {table}")).mappings().one()) for table in tables}

        with pg.engine.begin() as conn:
            before = snapshot(conn)
        pg.upgrade()
        pg.upgrade()
        with pg.engine.begin() as conn:
            assert conn.scalar(text("SELECT version_num FROM alembic_version")) == "0005_exposure_enrollment"
            after = snapshot(conn)
        assert after["ws_model_exposures"].pop("enrollment") == []
        for column in ("gate_enabled", "enrollment_plan_id", "checkpoint_token"):
            assert after["ws_model_exposures"].pop(column) is None
        assert before == after
