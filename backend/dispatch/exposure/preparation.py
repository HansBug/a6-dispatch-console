"""Prepare future merchant bindings after the separately committed, executable allocation."""

import contextlib
import re
import signal
import threading
import time

from dispatch import a6_bind as bind
from dispatch import a6_provision as provision
from dispatch import native_pool as np
from dispatch import reconcile as rc
from . import buyer
from .native import Pending

# These bound background registration work in one job. They never limit inference or spend.
SECONDS_PER_RUN = 20
ORDERS_PER_RUN = 2
RETRY_SECONDS = 30
FAILURES = (ValueError, bind.Blocked, OSError, KeyError, TypeError)


def reason(error):
    if isinstance(error, Pending):
        return str(error)
    if isinstance(error, np.PoolError):
        return "native_unavailable"
    if isinstance(error, (bind.APIError, OSError)):
        return "provider_unavailable"
    if isinstance(error, bind.Blocked):
        return "binding_unverified"
    return "plan_unavailable"


def phase(error):
    match = re.match(r"(GET|POST|PUT) (/api/[A-Za-z0-9_/-]+) ", str(error))
    if not match:
        return "unknown"
    method, path = match.groups()
    if (method, path) == ("POST", provision.BATCH):
        return "token_issue"
    if (method, path) == ("POST", provision.REVEAL):
        return "token_reveal"
    if path == "/api/token/search":
        return "token_search"
    if path.endswith("/routes") or "/marketplace/pin" in path or "/price-notices" in path:
        return "pin"
    if path.startswith("/api/token/"):
        return "token_lookup"
    if path.endswith("/search"):
        return "public_quote"
    return "unknown"


def remember(worker, tx, *, proof=None, error=None):
    checks = worker.record.setdefault("binding_checks", {})
    name = buyer.identity(tx["candidate"])
    prior = checks.get(name, {})
    observed = rc.stamp(rc.now_utc())
    if proof:
        checks[name] = {"state": "verified", "checked_at": observed, "proof": proof}
    else:
        code = reason(error)
        unusable = code in {"binding_unverified", "native_member_unavailable", "price_changed"}
        checks[name] = {
            **prior,
            "state": "unavailable" if unusable else prior.get("state", "registered"),
            "checked_at": observed,
            "reason": code,
        }
        if isinstance(error, bind.APIError):
            # The HTTP client discards raw response bodies and keeps only validated API codes.
            checks[name]["provider"] = {
                "http_status": error.http_status,
                "code": error.code,
                "phase": phase(error),
            }
    worker.save()


def bindings(worker):
    checks = worker.record.get("binding_checks", {})
    result = []
    for name, tx in worker.record["bindings"].items():
        if not tx.get("bound"):
            continue
        check = checks.get(name, {})
        result.append(
            {
                **tx["candidate"],
                "account_id": tx["account_id"],
                "token_id": tx["token_id"],
                "state": check.get("state", "registered"),
                "checked_at": check.get("checked_at"),
            }
        )
    return sorted(result, key=lambda row: row["account_id"])


@contextlib.contextmanager
def time_limit(worker, seconds):
    """The POSIX publication process can interrupt an in-progress HTTP body read at the deadline."""
    worker.preparation_deadline = time.monotonic() + seconds
    main = threading.current_thread() is threading.main_thread()
    alarm = main and signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)

    def expired(*_):
        raise PreparationTimeout()

    if alarm:
        handler = signal.signal(signal.SIGALRM, expired)
        signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        if alarm:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, handler)
        worker.preparation_deadline = None


class PreparationTimeout(BaseException):
    """Interrupt internal HTTP retry/readback loops without changing their ordinary error handling."""


def report_for(worker, head, candidates, recovery_id):
    report = worker.receipt(head)
    report["enrollment"] = [
        {k: row[k] for k in (*np.IDENTITY, "state", "reason", "checked_at")} for row in candidates
    ]
    report["reason"] = "enrollment_pending" if any(r["state"] == "pending" for r in candidates) else None
    if recovery_id is not None:
        report.update(
            preparation_plan_id=str(recovery_id),
            gate_enabled=head["enabled"],
            status="degraded" if head["enabled"] else "pending",
            effective=None if head["enabled"] else False,
            reason=report["reason"] or "plan_unavailable",
        )
    worker.write_scope(report)
    return report


def prepare(worker, head, plan, *, recovery_id=None):
    orders = worker.record.setdefault("preparation_orders", {})
    targets = []
    seen = set()
    rows = [(row, True) for row in plan.get("binding_rechecks") or []]
    rows += [(row, False) for row in plan.get("enrollment_targets") or []]
    for row, recheck in rows:
        try:
            target = bind.load_targets({"model": worker.model, "accounts": [row]})[0]
            if row.get("model", worker.model) != worker.model or not target.get("approved_quote"):
                continue
            name = buyer.identity(row)
        except (KeyError, ValueError, TypeError, bind.Blocked):
            continue
        if name in seen:
            continue
        seen.add(name)
        item = orders.setdefault(
            name,
            {
                **{k: row[k] for k in np.IDENTITY},
                "state": "pending",
                "reason": "enrollment_pending",
                "checked_at": rc.stamp(rc.now_utc()),
            },
        )
        # An earlier ready record proves only that exact quote. Enrollment is rechecked at publication.
        check = worker.record.get("binding_checks", {}).get(name, {})
        if item["state"] == "ready" and (
            item.get("quote") != target["approved_quote"] or check.get("state") != "verified"
        ):
            item.update(state="pending", reason="price_changed", retry_at=0)
        targets.append((row, item, target["approved_quote"], recheck))
    items = [t[1] for t in targets]
    report = report_for(worker, head, items, recovery_id)
    if not targets:
        return report
    worker.save()
    if worker.on_applied is not None:
        try:
            worker.on_applied(report)
        except Exception:
            return report
    due = sorted(
        (x for x in targets if x[1]["state"] != "ready" and x[1].get("retry_at", 0) <= time.time()),
        key=lambda x: x[1].get("last_attempt", 0),
    )
    remaining = min(SECONDS_PER_RUN, worker.job_deadline - time.monotonic())
    if not due or remaining <= 0:
        return report
    item = due[0][1]
    try:
        with time_limit(worker, remaining):
            for row, item, quote, recheck in due[:ORDERS_PER_RUN]:
                attempt(worker, row, item, quote, recheck)
                worker.save()
                if item["reason"] in ("stale_plan", "superseded", "incompatible_gateway"):
                    break
    except PreparationTimeout:
        item.update(state="pending", reason="preparation_timeout", checked_at=rc.stamp(rc.now_utc()))
    worker.save()
    return report_for(worker, head, items, recovery_id)


def attempt(worker, row, item, quote, recheck):
    tx = None
    try:
        worker.check()
        # Persist before any remote operation so a killed job yields to other candidates on its next turn.
        item["last_attempt"] = time.time()
        item["retry_at"] = item["last_attempt"] + RETRY_SECONDS
        worker.save()
        if recheck:
            tx = worker.record["bindings"].get(buyer.identity(row))
            if not tx or not tx.get("bound"):
                raise Pending("binding_unverified")
        else:
            tx = worker.transaction(row)
        worker.verify(row, tx, enroll=not tx.get("bound"), read_only=recheck)
    except FAILURES as exc:
        code = reason(exc)
        if code == "provider_unavailable" and tx and tx.get("attempted_at") and not tx.get("token_id"):
            rejected = (getattr(exc, "http_status", None), getattr(exc, "code", None)) in {
                (400, "token_batch_invalid"),
                (400, "token_batch_item_invalid"),
                (409, "token_limit_reached"),
                (503, "token_batch_write_failed"),
            }
            code = "issuance_rejected" if rejected else "issuance_unconfirmed"
        count = min(4, item.get("failures", 0) + 1)
        item.update(
            state="pending",
            reason=code,
            failures=count,
            retry_at=time.time() + RETRY_SECONDS * 2 ** (count - 1),
        )
    else:
        item.update(state="ready", reason=None, failures=0, quote=quote)
    item["checked_at"] = rc.stamp(rc.now_utc())
