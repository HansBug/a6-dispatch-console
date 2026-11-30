"""Transactional queue and read models. External network operations run outside these transactions."""
import json
import math
import re
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.catalog_market import DomainError, stamp
from app.models import Catalog, CatalogModel
from .models import Exposure, PlanAttempt, ProcurementState


def _now(db):
    return db.scalar(sa.select(sa.func.clock_timestamp()))


def _time(value):
    return stamp(value) if value is not None else None


def _model(db, name, *, lock=False):
    row = db.get(CatalogModel, name, with_for_update=lock, populate_existing=lock)
    if row is None:
        raise DomainError(404, "model_not_found", "模型尚未登记")
    return row


def _exposure_doc(row):
    return {"desired": row.desired, "effective": row.effective, "status": row.status, "version": row.version,
            "reason": row.reason, "checked_at": _time(row.checked_at), "applied_plan_id": row.applied_plan_id,
            "applied_revision": row.applied_revision, "native_status": row.native_status,
            "group_id": row.group_id, "channel_id": row.channel_id}


def exposures_for(db: Session, models: list[CatalogModel]) -> dict[str, dict]:
    if not models:
        return {}
    rows = db.scalars(sa.select(Exposure).where(Exposure.model.in_([m.model for m in models])))
    return {row.model: _exposure_doc(row) for row in rows}


def exposure_for(db: Session, model_id: str) -> dict:
    _model(db, model_id)
    row = db.get(Exposure, model_id)
    if row is None:
        raise DomainError(503, "procurement_unavailable", "型号尚未进入采购工作队列")
    return _exposure_doc(row)


def _attempt_doc(row):
    if row is None:
        return None
    return {"id": row.id, "status": row.status, "calculated_at": _time(row.calculated_at),
            "reason": row.reason, "plan": row.plan, "evidence": row.evidence}


def allocation_for(db: Session, model_id: str) -> dict:
    model = _model(db, model_id)
    state = db.get(ProcurementState, model_id)
    if state is None:
        raise DomainError(503, "procurement_unavailable", "型号尚未进入采购工作队列")
    history = db.execute(sa.select(PlanAttempt.id, PlanAttempt.status, PlanAttempt.calculated_at,
                                   PlanAttempt.reason).where(PlanAttempt.model == model_id)
                         .order_by(PlanAttempt.id.desc()).limit(24))
    documents = {a.id: _attempt_doc(a) for a in db.scalars(sa.select(PlanAttempt).where(
        PlanAttempt.model == model_id,
        PlanAttempt.id.in_([i for i in (state.latest_id, state.last_success_id) if i is not None])))}
    return {"model": model.model, "protocol": model.protocol, "status": state.status,
            "latest": documents.get(state.latest_id), "last_success": documents.get(state.last_success_id),
            "history": [{"id": a.id, "status": a.status, "calculated_at": _time(a.calculated_at),
                         "reason": a.reason} for a in history], "next_run_at": _time(state.next_run_at),
            "exposure": exposure_for(db, model_id)}


def historical_attempt(db: Session, name: str, attempt_id: int) -> dict:
    row = db.scalar(sa.select(PlanAttempt).where(PlanAttempt.model == name, PlanAttempt.id == attempt_id))
    if row is None:
        raise DomainError(404, "plan_attempt_not_found", "该型号没有这次采购计算")
    return _attempt_doc(row)


def assert_can_pause(db: Session, model: CatalogModel) -> None:
    # Catalog -> planning -> exposure is the lock order also used by plan completion.
    state = db.get(ProcurementState, model.model, with_for_update=True, populate_existing=True)
    row = db.get(Exposure, model.model, with_for_update=True, populate_existing=True)
    if state is None or row is None:
        raise DomainError(503, "procurement_unavailable", "缺少型号的采购或开放状态，暂时无法确认停采")
    if row.desired or row.effective or row.status != "off" or row.lease_token:
        raise DomainError(409, "exposure_active", "请先关闭对外服务，等原生网关确认后再停采或归档")


def catalog_changed(db: Session, model: CatalogModel) -> dict:
    """Called before the registration, update or archive transaction commits."""
    db.flush()
    now = _now(db)
    active = model.enabled and model.archived_at is None
    state = db.get(ProcurementState, model.model, with_for_update=True, populate_existing=True)
    if state is None:
        state = ProcurementState(model=model.model)
        db.add(state)
    if state.catalog_revision != model.revision:
        state.catalog_revision = model.revision
        state.status, state.next_run_at = ("queued", now) if active else ("paused", None)
        state.lease_token = state.lease_until = None
        state.failures = 0
    if db.get(Exposure, model.model) is None:
        primary = model.group_id is not None
        db.add(Exposure(model=model.model, desired=primary, opening_attempted=primary, status="pending" if primary else "off",
                        group_id=model.group_id, channel_id=model.channel_id, next_run_at=now if primary else None))
    db.flush()
    return allocation_for(db, model.model)


def set_exposure(db: Session, name: str, desired: bool, expected_version: int) -> dict:
    model = _model(db, name, lock=True)
    row = db.get(Exposure, name, with_for_update=True, populate_existing=True)
    if row is None:
        raise DomainError(503, "procurement_unavailable", "型号尚未进入采购工作队列")
    if expected_version != row.version:
        raise DomainError(409, "exposure_conflict", "对外服务设置已更新，请刷新后重试")
    if desired and (not model.enabled or model.archived_at is not None):
        raise DomainError(409, "model_inactive", "恢复采集后才能开启对外服务")
    if desired != row.desired or row.status == "error":
        if desired != row.desired:
            row.version += 1
        row.desired, row.status, row.reason = desired, "pending", None
        row.next_run_at, row.failures = _now(db), 0
    db.flush()
    return _exposure_doc(row)


@dataclass(frozen=True)
class PlanJob:
    model: str
    protocol: str
    token: UUID
    previous: dict | None
    ttl_seconds: int


@dataclass(frozen=True)
class PublicationJob:
    model: str
    protocol: str
    token: UUID
    version: int
    desired: bool
    primary: bool
    verify_absence: bool
    group_id: int | None
    channel_id: int | None
    plan_id: int | None
    plan: dict | None


def _due(table, now, priority):
    return (sa.select(table).where(table.next_run_at <= now,
            sa.or_(table.lease_until.is_(None), table.lease_until <= now))
            .order_by(priority, table.next_run_at, table.model).limit(1).with_for_update(skip_locked=True))


def _booking(db, name):
    # Close and calculation may overlap. Opening and a new calculation must select one generation.
    return db.scalar(sa.select(sa.func.pg_try_advisory_xact_lock(610369004, sa.func.hashtext(name))))


def _lease(row, now, timeout):
    row.lease_token = uuid4()
    row.lease_until = now + timedelta(seconds=timeout + 15)
    return row.lease_token


def claim_plan(db: Session, timeout_seconds: int = 120) -> PlanJob | None:
    now = _now(db)
    publishing = sa.exists().where(Exposure.model == ProcurementState.model, Exposure.desired,
                                   Exposure.lease_until > now)
    row = db.scalar(_due(ProcurementState, now, (ProcurementState.status != "queued")).where(~publishing).execution_options(populate_existing=True))
    if row is None or not _booking(db, row.model):
        return None
    if db.scalar(sa.select(Exposure.model).where(Exposure.model == row.model, Exposure.desired,
                                                  Exposure.lease_until > now)):
        return None
    model = _model(db, row.model)
    prior = db.get(PlanAttempt, row.last_success_id) if row.last_success_id else None
    row.status = "running"
    return PlanJob(row.model, model.protocol, _lease(row, now, timeout_seconds),
                   prior.plan if prior else None, model.ttl_seconds)


# Persist public diagnostic categories. The private publisher journal owns detailed upstream errors.
_PLAN_REASONS = frozenset((
    "invalid_model", "invalid_protocol", "invalid_planning_policy", "invalid_market_ttl", "invalid_market_snapshot",
    "market_unavailable", "market_snapshot_expired", "telemetry_unavailable", "solver_unavailable",
    "no_feasible_allocation", "no_tradeable_capacity", "zero_requested_demand", "planning_failed",
    "planning_timeout", "invalid_planner_result", "no_exact_model_protocol_listings", "unsupported_price",
    "cooldown_or_open", "unavailable_or_identity", "reported_no_success", "local_deadline_or_completion_below_floor",
    "invalid_market_counts", "billing_attribution_conflict", "last_success_stale", "no_evidenced_capacity",
))
_PUBLICATION_REASONS = frozenset((
    "worker_not_configured", "native_unavailable", "provider_unavailable", "ownership_conflict",
    "legacy_writer", "plan_unavailable", "stale_plan", "price_changed", "binding_unverified",
    "native_member_unavailable", "superseded", "closed_inflight_possible", "publisher_busy",
    "publication_timeout", "native_readback_unverified", "incompatible_gateway",
))


def _code(value, allowed, fallback):
    return value if isinstance(value, str) and value in allowed else fallback


def _fraction(value):
    return type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 1


def _valid_assignments(plan):
    accounts, failovers = plan.get("accounts"), plan.get("failovers")
    if not isinstance(accounts, list) or not accounts or not isinstance(failovers, dict):
        return False
    if any(not isinstance(a, dict) or not _fraction(a.get("share")) or
           not all(_positive_id(a.get(k)) for k in ("supplier_id", "channel_id", "listing_id"))
           for a in accounts):
        return False
    if not math.isclose(sum(a["share"] for a in accounts), 1, abs_tol=1e-5):
        return False
    members = {str(a["supplier_id"]) for a in accounts}
    for case in failovers.values():
        if not isinstance(case, dict) or not isinstance(case.get("weights"), dict):
            return False
        if any(str(key) not in members or not _fraction(share) for key, share in case["weights"].items()):
            return False
    return True


def _outcome(result, job):
    try:
        status, plan = result["status"], result.get("plan")
        evidence = result.get("evidence", {})
        if status not in ("ready", "infeasible", "error") or not isinstance(evidence, dict):
            raise ValueError
        if plan is not None and (not isinstance(plan, dict) or plan.get("model") != job.model or
                                 plan.get("protocol") != job.protocol):
            raise ValueError
        if status == "ready":
            if (not plan or plan.get("feasible") is not True or not isinstance(plan.get("revision"), str)
                    or not plan["revision"] or type(plan.get("asof")) is not int or not _valid_assignments(plan)):
                raise ValueError
        json.dumps([plan, evidence], allow_nan=False)
        reason = None if status == "ready" else _code(result.get("reason"), _PLAN_REASONS, "no_feasible_allocation"
                                                       if status == "infeasible" else "planning_failed")
        return status, plan, evidence, reason
    except (TypeError, ValueError, KeyError, AttributeError, OverflowError):
        return "error", None, {}, "invalid_planner_result"


def _backoff(failures, ceiling=300):
    return min(ceiling, 10 * (2 ** min(5, max(0, failures - 1))))


def complete_plan(db: Session, job: PlanJob, result: dict) -> bool:
    # The color directory, catalog writes and completed plans share the catalog lock. Network work has ended.
    db.get(Catalog, True, with_for_update=True, populate_existing=True)
    row = db.get(ProcurementState, job.model, with_for_update=True, populate_existing=True)
    if row is None or row.lease_token != job.token:
        return False
    model = _model(db, job.model)
    now = _now(db)
    if row.lease_until is None or row.lease_until <= now:
        return False
    status, plan, evidence, reason = _outcome(result, job)
    if status == "ready" and not _fresh_asof(plan["asof"], model.ttl_seconds, now):
        status, plan, reason = "error", None, "market_snapshot_expired"
    attempt = PlanAttempt(model=job.model, catalog_revision=row.catalog_revision, calculated_at=now,
                          status=status, plan=plan, reason=reason, evidence=evidence)
    db.add(attempt)
    db.flush()
    row.status, row.latest_id = status, attempt.id
    row.lease_token = row.lease_until = None
    row.failures = row.failures + 1 if status == "error" else 0
    delay = _backoff(row.failures, model.interval_seconds) if row.failures else model.interval_seconds
    row.next_run_at = now + timedelta(seconds=delay)
    if status == "ready":
        row.last_success_id = attempt.id
        exposure = db.get(Exposure, job.model, with_for_update=True, populate_existing=True)
        if exposure.desired:
            exposure.next_run_at = now
            if exposure.status != "error":
                exposure.status = "pending"
    from app.visual_directory import reconcile
    db.flush()
    reconcile(db)
    return True


def selected_plan_suppliers(db: Session) -> set[int]:
    """Current authorized commercial identities with positive normal or outage allocation."""
    query = (sa.select(PlanAttempt.plan["asof"], PlanAttempt.plan["accounts"], PlanAttempt.plan["failovers"],
                       CatalogModel.ttl_seconds)
             .join(ProcurementState, ProcurementState.latest_id == PlanAttempt.id)
             .join(CatalogModel, CatalogModel.model == ProcurementState.model)
             .where(PlanAttempt.status == "ready", PlanAttempt.catalog_revision == ProcurementState.catalog_revision,
                    CatalogModel.enabled, CatalogModel.archived_at.is_(None)))
    now = _now(db)
    selected = set()
    for asof, accounts, failovers, ttl in db.execute(query):
        if not _fresh_asof(asof, ttl, now) or not isinstance(accounts, list) or not isinstance(failovers, dict):
            continue
        # Outage maps are keyed by supplier ID. Unselected zero-share spares stay neutral.
        standby = {key for case in (failovers or {}).values() for key, share in case.get("weights", {}).items()
                   if type(share) in (float, int) and share > 0}
        selected.update(account["supplier_id"] for account in accounts
                        if _positive_id(account.get("supplier_id")) and
                        (account["share"] > 0 or str(account["supplier_id"]) in standby))
    return selected


def _fresh_asof(asof, ttl, now):
    return type(asof) is int and -5 <= now.timestamp() - asof < min(ttl, 600)


def _fresh(row, attempt, model, now):
    if not attempt or attempt.status != "ready" or not attempt.plan or attempt.catalog_revision != row.catalog_revision:
        return False
    return _fresh_asof(attempt.plan.get("asof"), model.ttl_seconds, now)


def claim_publication(db: Session, timeout_seconds: int = 180) -> PublicationJob | None:
    now = _now(db)
    planning = sa.exists().where(ProcurementState.model == Exposure.model, ProcurementState.lease_until > now)
    row = db.scalar(_due(Exposure, now, Exposure.desired).where(sa.or_(~Exposure.desired, ~planning))
                    .execution_options(populate_existing=True))
    if row is None or not _booking(db, row.model):
        return None
    model = _model(db, row.model)
    primary = model.group_id is not None
    state = db.get(ProcurementState, row.model, populate_existing=True)
    if row.desired and state.lease_until is not None and state.lease_until > now:
        return None
    attempt = db.get(PlanAttempt, state.latest_id) if state.latest_id else None
    fresh = row.desired and model.enabled and model.archived_at is None and _fresh(state, attempt, model, now)
    if row.desired and not fresh and not primary:
        row.next_run_at = None  # A successful future calculation wakes this intent in the same transaction.
        row.lease_until = row.lease_token = None
        row.status, row.reason = "pending", "awaiting_fresh_plan"
        return None
    previously_attempted = row.opening_attempted
    if row.desired:
        row.opening_attempted = True  # Commit before any upstream mutation can start.
    return PublicationJob(row.model, model.protocol, _lease(row, now, timeout_seconds), row.version,
                          row.desired, primary, previously_attempted, row.group_id, row.channel_id, attempt.id if fresh else None,
                          attempt.plan if fresh else None)


def current_publication(db: Session, job: PublicationJob) -> bool:
    now = _now(db)
    row = db.get(Exposure, job.model, populate_existing=True)
    if (row is None or row.lease_token != job.token or row.version != job.version or
            row.desired != job.desired or row.lease_until is None or row.lease_until <= now):
        return False
    if job.plan_id:
        state = db.get(ProcurementState, job.model, populate_existing=True)
        model = _model(db, job.model)
        attempt = db.get(PlanAttempt, job.plan_id)
        return state.latest_id == job.plan_id and _fresh(state, attempt, model, now)
    return True


def _positive_id(value):
    return value if type(value) is int and 0 < value <= 9_007_199_254_740_991 else None


def complete_publication(db: Session, job: PublicationJob, result: dict) -> bool:
    row = db.get(Exposure, job.model, with_for_update=True, populate_existing=True)
    if row is None or row.lease_token != job.token:
        return False
    now = _now(db)
    if row.lease_until is None or row.lease_until <= now:
        return False
    row.lease_token = row.lease_until = None
    if (job.desired and not job.primary and not job.verify_absence and not row.group_id and not row.channel_id
            and result.get("no_mutation_attempted") is True and result.get("reason") == "worker_not_configured"):
        # This task was the first possible writer. The adapter returned before touching either upstream.
        row.opening_attempted = False
    kind = result.get("status")
    row.native_status = kind if kind in ("closed", "open", "pending", "degraded", "legacy") else None
    effective = result.get("effective")
    row.effective = effective if type(effective) is bool else None
    if row.effective is not None:
        row.checked_at = now
    for field in ("group_id", "channel_id"):
        observed = _positive_id(result.get(field))
        if observed is not None:
            setattr(row, field, observed)
    revision = result.get("applied_revision")
    row.applied_revision = revision if isinstance(revision, str) and re.fullmatch(r"[a-f0-9]{16,64}", revision) else None
    applied_id = str(result.get("applied_plan_id", ""))
    row.applied_plan_id = None
    if row.effective is True and row.applied_revision and re.fullmatch(r"[1-9][0-9]{0,15}", applied_id):
        # A worker may have crashed after committing an older native head but before saving its acknowledgment.
        row.applied_plan_id = db.scalar(sa.select(PlanAttempt.id).where(PlanAttempt.model == job.model,
                                      PlanAttempt.id == int(applied_id), PlanAttempt.status == "ready"))
    confirmed = job.plan_id is not None and row.applied_plan_id == job.plan_id

    model = _model(db, job.model)
    state = db.get(ProcurementState, job.model, populate_existing=True)
    if row.version != job.version or (job.plan_id is not None and state.latest_id != job.plan_id):
        row.status, row.reason, row.next_run_at = "pending", "superseded", now
        return True
    closed = not row.desired and row.effective is False and kind == "closed"
    legacy = job.primary and kind == "legacy" and row.effective is True
    opened = row.desired and row.effective is True and (confirmed and kind == "open" or legacy)
    if closed or opened:
        row.status, row.failures = ("on" if opened else "off"), 0
        row.reason = _code(result.get("reason"), _PUBLICATION_REASONS, None)
        row.next_run_at = now + timedelta(seconds=model.interval_seconds) if opened else None
    else:
        row.failures += 1
        row.status = "error"
        row.reason = _code(result.get("reason"), _PUBLICATION_REASONS, "native_readback_unverified")
        row.next_run_at = now + timedelta(seconds=_backoff(row.failures))
    return True
