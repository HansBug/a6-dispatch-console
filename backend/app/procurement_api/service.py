"""Transactional queue and read models. External network operations run outside these transactions."""
import json
import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.catalog_market import DomainError, stamp
from app.models import Catalog, CatalogModel
from . import enrollment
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
            "applied_revision": row.applied_revision, "native_status": row.native_status, "gate_enabled": row.gate_enabled,
            "group_id": row.group_id, "channel_id": row.channel_id, "enrollment": row.enrollment,
            "enrollment_plan_id": row.enrollment_plan_id}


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
    state = db.get(ProcurementState, name, with_for_update=True, populate_existing=True)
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
            if state is not None and state.status != "paused" and (state.status == "running" or
                    not desired and row.opening_attempted):
                # A closed pool uses the full market. A calculation already running used another intent.
                state.status, state.next_run_at = "queued", _now(db)
                state.lease_token = state.lease_until = None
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
    exposure_desired: bool | None
    exposure_effective: bool | None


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
    recovery: dict | None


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
    exposure = db.get(Exposure, row.model, populate_existing=True)
    row.status = "running"
    return PlanJob(row.model, model.protocol, _lease(row, now, timeout_seconds),
                   prior.plan if prior else None, model.ttl_seconds,
                   exposure.desired if exposure is not None else None,
                   exposure.effective if exposure is not None else None)


# Persist public diagnostic categories. The private publisher journal owns detailed upstream errors.
_PLAN_REASONS = frozenset((
    "invalid_model", "invalid_protocol", "invalid_planning_policy", "invalid_market_ttl", "invalid_market_snapshot",
    "market_unavailable", "market_snapshot_expired", "telemetry_unavailable", "solver_unavailable",
    "no_feasible_allocation", "no_tradeable_capacity", "zero_requested_demand", "planning_failed",
    "planning_timeout", "invalid_planner_result", "no_exact_model_protocol_listings", "unsupported_price",
    "cooldown_or_open", "unavailable_or_identity", "reported_no_success", "local_deadline_or_completion_below_floor",
    "invalid_market_counts", "billing_attribution_conflict", "last_success_stale", "no_evidenced_capacity",
    "binding_scope_unavailable", "no_tradeable_bound_capacity",
))
_PUBLICATION_REASONS = frozenset((
    "worker_not_configured", "native_unavailable", "provider_unavailable", "ownership_conflict",
    "legacy_writer", "plan_unavailable", "stale_plan", "price_changed", "binding_unverified",
    "native_member_unavailable", "superseded", "closed_inflight_possible", "publisher_busy",
    "publication_timeout", "native_readback_unverified", "incompatible_gateway", "enrollment_pending",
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
        plan = enrollment.public_sections(plan)
        if isinstance(evidence.get("analysis"), dict):
            evidence = {**evidence, "analysis": enrollment.public_sections(evidence["analysis"])}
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
    if status == "ready" or _recovery(attempt, row, model, now) is not None:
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


def _recovery(attempt, state, model, now):
    if (not attempt or attempt.status != "infeasible" or state.status == "queued" or
            attempt.catalog_revision != state.catalog_revision or not model.enabled or model.archived_at is not None):
        return None
    analysis = attempt.evidence.get("analysis")
    source = analysis.get("recovery") if isinstance(analysis, dict) else None
    if (not isinstance(source, dict) or source.get("scope") != "bound_pool" or source.get("model") != model.model or
            source.get("protocol") != model.protocol or not _fresh_asof(source.get("asof"), model.ttl_seconds, now)):
        return None
    try:
        expires = datetime.fromisoformat(source["expires_at"].replace("Z", "+00:00"))
    except (KeyError, AttributeError, TypeError, ValueError):
        return None
    if expires.tzinfo is None or expires <= now or not enrollment.identities(source):
        return None
    keys = ("model", "protocol", "asof", "expires_at", "scope", "binding_source", "enrollment_targets", "binding_rechecks")
    return {"attempt_id": attempt.id, **{k: source[k] for k in keys if k in source}}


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
    fresh = (row.desired and state.status != "queued" and model.enabled and model.archived_at is None and
             _fresh(state, attempt, model, now))
    recovery = _recovery(attempt, state, model, now) if row.desired else None
    if row.desired and not (fresh or recovery) and (not primary or attempt is not None and state.status == "queued"):
        row.next_run_at = None  # A successful future calculation wakes this intent in the same transaction.
        row.lease_until = row.lease_token = None
        row.status, row.reason = "pending", "awaiting_fresh_plan"
        return None
    previously_attempted = row.opening_attempted
    if row.desired:
        row.opening_attempted = True  # Commit before any upstream mutation can start.
    row.checkpoint_token = None
    return PublicationJob(row.model, model.protocol, _lease(row, now, timeout_seconds), row.version,
                          row.desired, primary, previously_attempted, row.group_id, row.channel_id, attempt.id if fresh else None,
                          attempt.plan if fresh else None, recovery)


def current_publication(db: Session, job: PublicationJob) -> bool:
    now = _now(db)
    row = db.get(Exposure, job.model, populate_existing=True)
    if (row is None or row.lease_token != job.token or row.version != job.version or
            row.desired != job.desired or row.lease_until is None or row.lease_until <= now):
        return False
    if job.recovery:
        state = db.get(ProcurementState, job.model, populate_existing=True)
        attempt = db.get(PlanAttempt, state.latest_id) if state.latest_id else None
        return (state.latest_id == job.recovery["attempt_id"] and
                _recovery(attempt, state, _model(db, job.model), now) is not None)
    if job.plan_id:
        state = db.get(ProcurementState, job.model, populate_existing=True)
        model = _model(db, job.model)
        attempt = db.get(PlanAttempt, job.plan_id)
        return state.latest_id == job.plan_id and _fresh(state, attempt, model, now)
    return True


def _positive_id(value):
    return value if type(value) is int and 0 < value <= 9_007_199_254_740_991 else None


def _native_revision(result):
    revision = result.get("applied_revision")
    return revision if isinstance(revision, str) and re.fullmatch(r"[a-f0-9]{16,64}", revision) else None


def _ready_attempt_id(db, model, value):
    number = str(value)
    if re.fullmatch(r"[1-9][0-9]{0,15}", number):
        return db.scalar(sa.select(PlanAttempt.id).where(PlanAttempt.model == model, PlanAttempt.id == int(number),
                                                         PlanAttempt.status == "ready"))
    return None


def _current_receipt(db, row, job, result, now):
    kind = result.get("status")
    row.native_status = kind if kind in ("closed", "open", "pending", "degraded", "legacy") else None
    effective = result.get("effective")
    row.effective = effective if type(effective) is bool else None
    gate = result.get("gate_enabled")
    row.gate_enabled = gate if type(gate) is bool else row.effective
    if row.effective is not None or row.gate_enabled is not None:
        row.checked_at = now
    for field in ("group_id", "channel_id"):
        observed = _positive_id(result.get(field))
        if observed is not None:
            setattr(row, field, observed)
    row.applied_revision = _native_revision(result)
    row.applied_plan_id = None
    if row.applied_revision and (row.effective is True or job.recovery and row.gate_enabled is True):
        # The native head can name an earlier allocation whose acknowledgment was lost.
        row.applied_plan_id = _ready_attempt_id(db, job.model, result.get("applied_plan_id"))
    return (job.plan_id is not None and row.applied_plan_id == job.plan_id and row.native_status == "open"
            and row.effective is True)


def _save_preparation(row, job, result, now, *, exact):
    source = job.recovery or job.plan or {}
    attempt_id = job.recovery["attempt_id"] if job.recovery else job.plan_id
    ack = result.get("preparation_plan_id")
    attested = (str(ack) == str(attempt_id) if job.recovery or ack is not None else exact)
    if job.desired and attempt_id is not None and attested and enrollment.identities(source):
        row.enrollment, pending = enrollment.receipts(source, result.get("enrollment"), now)
        row.enrollment_plan_id = attempt_id
        return pending
    if not job.desired or not row.effective or row.enrollment_plan_id != row.applied_plan_id or exact:
        row.enrollment, row.enrollment_plan_id = [], None
    return False


def checkpoint_publication(db: Session, job: PublicationJob, result: dict) -> bool:
    """Record the native gate and allocation before candidate I/O. Keep the publication lease."""
    row = db.get(Exposure, job.model, with_for_update=True, populate_existing=True)
    if row is None or not job.desired or not current_publication(db, job) or not _native_revision(result):
        return False
    if any(known is not None and result.get(key) != known for key, known in
           (("group_id", job.group_id), ("channel_id", job.channel_id))):
        return False
    if job.recovery:
        # A recovery job observes the old gate. Even a successful recovery has no new allocation.
        gate, effective, kind = result.get("gate_enabled"), result.get("effective"), result.get("status")
        observed = (gate is True and effective is None and kind == "degraded" or
                    gate is False and effective is False and kind == "pending")
        if not observed or str(result.get("preparation_plan_id")) != str(job.recovery["attempt_id"]):
            return False
        head = result.get("applied_plan_id")
        if head is not None and _ready_attempt_id(db, job.model, head) is None:
            return False
    elif (job.plan_id is None or result.get("status") != "open" or result.get("effective") is not True or
          str(result.get("applied_plan_id")) != str(job.plan_id)):
        return False
    now = _now(db)
    exact = _current_receipt(db, row, job, result, now)
    pending = _save_preparation(row, job, result, now, exact=exact)
    row.checkpoint_token = job.token
    row.status = "on" if exact else "error"
    row.reason = "enrollment_pending" if pending else _code(result.get("reason"), _PUBLICATION_REASONS, None)
    return True


def complete_publication(db: Session, job: PublicationJob, result: dict) -> bool:
    state = db.get(ProcurementState, job.model, with_for_update=True, populate_existing=True)
    row = db.get(Exposure, job.model, with_for_update=True, populate_existing=True)
    if row is None or row.lease_token != job.token:
        return False
    now = _now(db)
    if row.lease_until is None or row.lease_until <= now:
        return False
    expected = job.recovery["attempt_id"] if job.recovery else job.plan_id
    stamped = job.token == row.checkpoint_token and expected is not None
    row.lease_token = row.lease_until = row.checkpoint_token = None
    if (job.desired and not job.primary and not job.verify_absence and not row.group_id and not row.channel_id
            and result.get("no_mutation_attempted") is True and result.get("reason") == "worker_not_configured"):
        row.opening_attempted = False

    ready_before = {enrollment.identity(r) for r in row.enrollment if r["state"] == "ready"}
    if stamped and type(result.get("effective")) is not bool and type(result.get("gate_enabled")) is not bool:
        # The same job lost its optional preparation response after its verified native readback.
        exact = job.plan_id is not None and job.plan_id == row.applied_plan_id
        pending = True
    else:
        exact = _current_receipt(db, row, job, result, now)
        pending = _save_preparation(row, job, result, now, exact=exact)
    if row.version != job.version or (expected is not None and state.latest_id != expected):
        row.status, row.reason, row.next_run_at = "pending", "superseded", now
        return True
    model = _model(db, job.model)
    kind = row.native_status
    closed = not row.desired and row.effective is False and kind == "closed"
    legacy = job.primary and kind == "legacy" and row.applied_revision is not None
    retained = (job.recovery is not None and kind in ("open", "degraded") and
                row.applied_plan_id is not None and row.applied_revision is not None)
    opened = row.desired and row.effective is True and (exact or legacy or retained)
    if closed or opened:
        row.status = "on" if opened else "off"
        row.reason = "enrollment_pending" if pending else _code(result.get("reason"), _PUBLICATION_REASONS, None)
        row.failures = row.failures + 1 if pending else 0
        delay = _backoff(row.failures, model.interval_seconds) if pending else model.interval_seconds
        row.next_run_at = now + timedelta(seconds=delay) if opened else None
    else:
        row.failures += 1
        row.status = "error"
        row.reason = "enrollment_pending" if pending else _code(result.get("reason"), _PUBLICATION_REASONS,
                                                                "native_readback_unverified")
        row.next_run_at = now + timedelta(seconds=_backoff(row.failures))
    invalidated = (result.get("replan_required") is True and row.reason in
                   ("price_changed", "binding_unverified", "native_member_unavailable"))
    bootstrap = (result.get("bootstrap_pending") is True and row.effective is False and kind == "pending")
    if job.desired and job.plan_id is not None and not exact and (invalidated or bootstrap):
        attempt = db.get(PlanAttempt, job.plan_id)
        cooldown = min(30, model.interval_seconds, 5 * 2 ** min(3, max(0, row.failures - 1)))
        due = max(now, attempt.calculated_at + timedelta(seconds=cooldown))
        state.next_run_at = min(state.next_run_at, due) if state.next_run_at is not None else due
        row.next_run_at = None  # The next immutable calculation wakes publication. Never retry invalidated weights.
    newly_ready = any(r["state"] == "ready" and enrollment.identity(r) not in ready_before for r in row.enrollment)
    if newly_ready and row.desired and model.enabled and model.archived_at is None:
        state.next_run_at = now
    return True
