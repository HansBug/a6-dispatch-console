"""Run due PostgreSQL jobs. Each remote operation has a hard process deadline."""
import argparse
import logging
import multiprocessing
import os
import signal
import threading
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

from app.db import build_engine
from .models import Exposure, PlanAttempt, ProcurementState
from .service import (PublicationJob, checkpoint_publication, claim_plan, claim_publication, complete_plan,
                      complete_publication, current_publication)

LOG = logging.getLogger("a6.procurement")


class OperationTimeout(Exception):
    pass


def _child(send, operation, args):
    with send:
        try:
            result = operation(*args)
        except Exception:
            # Upstreams can include secret headers or private URLs in their exceptions.
            send.send((False, None))
        else:
            send.send((True, result))


def bounded(operation, args, timeout):
    context = multiprocessing.get_context("spawn")
    receive, send = context.Pipe(duplex=False)
    process = context.Process(target=_child, args=(send, operation, args), daemon=True)
    try:
        process.start()
        send.close()
        if not receive.poll(timeout):
            raise OperationTimeout
        ok, result = receive.recv()
        if not ok:
            raise RuntimeError("external_operation_failed")
        return result
    finally:
        send.close()
        receive.close()
        if process.pid is not None:
            process.join(timeout=0.1)
            if process.is_alive():
                process.kill()
                process.join()
            process.close()


def _calculate(job):
    from dispatch.model_planning import compute_model_plan
    return compute_model_plan(job.model, job.protocol, previous=job.previous, ttl_seconds=job.ttl_seconds,
                              exposure_desired=job.exposure_desired, exposure_effective=job.exposure_effective)


def _reconcile(job):
    from dispatch.publisher.exposure import reconcile_exposure

    # A database-wide per-model lock also covers overlapping workers during rolling restarts.
    # The publisher additionally journals any upstream issuance that outlives a response.
    engine = build_engine()
    try:
        sessions = sessionmaker(engine)
        with sessions.begin() as db:
            acquired = db.scalar(select(func.pg_try_advisory_xact_lock(610369003, func.hashtext(job.model))))
            if not acquired:
                return {"status": "pending", "effective": None, "reason": "publisher_busy"}

            def guard():
                return current_publication(db, job)

            def on_applied(report):
                with sessions.begin() as receipt_db:
                    if not checkpoint_publication(receipt_db, job, report):
                        raise RuntimeError("superseded")

            if not guard():
                return {"status": "pending", "effective": None, "reason": "superseded"}
            return reconcile_exposure(job.model, job.protocol, job.desired,
                                      str(job.plan_id) if job.plan_id is not None else None,
                                      job.plan, primary=job.primary, group_id=job.group_id,
                                      channel_id=job.channel_id, guard=guard,
                                      verify_absence=not job.desired and job.verify_absence,
                                      on_applied=on_applied, recovery=job.recovery)
    finally:
        engine.dispose()


def run_one(sessions, *, calculate=None, publish=None, plan_timeout=120, publication_timeout=180, prefer_plan=False):
    with sessions.begin() as db:
        if prefer_plan:
            job = claim_plan(db, plan_timeout) or claim_publication(db, publication_timeout)
        else:
            job = claim_publication(db, publication_timeout) or claim_plan(db, plan_timeout)
    if job is None:
        return False
    publication = isinstance(job, PublicationJob)
    try:
        if publication:
            result = publish(job) if publish else bounded(_reconcile, (job,), publication_timeout)
        else:
            result = calculate(job) if calculate else bounded(_calculate, (job,), plan_timeout)
        if not isinstance(result, dict):
            raise ValueError("invalid_adapter_result")
    except Exception as exc:
        if isinstance(exc, OperationTimeout):
            reason = "publication_timeout" if publication else "planning_timeout"
        else:
            reason = "native_unavailable" if publication else "planning_failed"
        LOG.warning("Task failed for model %s (%s).", job.model, reason)
        result = {"status": "error", "reason": reason, "evidence": {}}
    event = None
    with sessions.begin() as db:
        if publication:
            if complete_publication(db, job, result):
                saved = db.get(Exposure, job.model)
                event = ("publication", job.model, saved.applied_plan_id, saved.status)
        elif complete_plan(db, job, result):
            saved = db.get(ProcurementState, job.model)
            event = ("planning", job.model, saved.latest_id, saved.status)
    if event is not None:
        # Log the committed record. Its ID resolves to the full allocation and evidence in the workspace.
        LOG.info("%s model=%s plan_id=%s status=%s", *event)
    return True


def _seconds(name, default, maximum):
    value = int(os.getenv(name, str(default)))
    if not 1 <= value <= maximum:
        raise ValueError(f"{name} must be between 1 and {maximum}")
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    command = parser.add_mutually_exclusive_group()
    command.add_argument("--once", action="store_true", help="process one due job, if any")
    command.add_argument("--check", action="store_true", help="verify access to migrated queue tables")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    engine = build_engine()
    sessions = sessionmaker(engine, expire_on_commit=False)
    try:
        if args.check:
            with sessions.begin() as db:
                db.execute(select(ProcurementState.model).limit(1))
                db.execute(select(Exposure.opening_attempted, Exposure.enrollment_plan_id).limit(1))
                db.execute(select(PlanAttempt.id).limit(1))
            return
        options = {"plan_timeout": _seconds("A6_PLAN_TIMEOUT_SECONDS", 120, 3600),
                   "publication_timeout": _seconds("A6_EXPOSURE_TIMEOUT_SECONDS", 180, 3600)}
        if args.once:
            run_one(sessions, **options)
            return
        stop = threading.Event()
        for signum in (signal.SIGTERM, signal.SIGINT):
            signal.signal(signum, lambda *_: stop.set())

        def consume(prefer_plan):
            while not stop.is_set():
                try:
                    if run_one(sessions, **options, prefer_plan=prefer_plan):
                        prefer_plan = not prefer_plan
                        continue
                except Exception as exc:
                    LOG.warning("Queue unavailable (%s).", type(exc).__name__)
                stop.wait(1)

        workers = _seconds("A6_PROCUREMENT_WORKERS", 2, 16)
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="procurement") as pool:
            tasks = [pool.submit(consume, index % 2 == 0) for index in range(workers)]
            for task in tasks:
                task.result()
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
