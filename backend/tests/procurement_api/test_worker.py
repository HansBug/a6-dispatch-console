import logging
import time

import pytest

from .test_queue import register, sessions, success, pytestmark, workspace_db


def sleepy():
    time.sleep(15)
    return {"leaked": True}


def test_worker_deadline_terminates_the_external_operation():
    from app.procurement_api.worker import bounded, OperationTimeout
    start = time.monotonic()
    with pytest.raises(OperationTimeout):
        bounded(sleepy, (), 0.25)
    assert time.monotonic() - start < 5


def test_worker_persists_failure_then_publishes_only_a_fresh_acknowledged_plan(sessions, caplog):
    from app.procurement_api.worker import run_one
    from app.procurement_api.service import allocation_for, set_exposure
    from .test_queue import make_due

    caplog.set_level(logging.INFO, logger='a6.procurement')
    with sessions.begin() as db:
        doc = register(db)
        set_exposure(db, "new-model", True, doc["exposure"]["version"])

    def failed(job):
        raise OSError("upstream rejected private auth-token-canary")

    assert run_one(sessions, calculate=failed)
    with sessions.begin() as db:
        first = allocation_for(db, "new-model")
        assert first["status"] == "error" and first["latest"]["reason"] == "planning_failed"
        assert "canary" not in repr(first)
        make_due(db)
    assert run_one(sessions, calculate=success)
    with sessions.begin() as db:
        ready = allocation_for(db, "new-model")
        assert ready["exposure"]["desired"] and ready["exposure"]["effective"] is None

    def native(job):
        assert job.plan == ready["latest"]["plan"]
        return {"status": "open", "effective": True, "applied_plan_id": str(job.plan_id),
                "group_id": 77, "channel_id": 43, "applied_revision": "6d8f412103279e0d"}

    assert run_one(sessions, publish=native)
    with sessions.begin() as db:
        live = allocation_for(db, "new-model")
        assert live["exposure"]["effective"] and live["exposure"]["applied_plan_id"] == ready["latest"]["id"]
    assert not run_one(sessions)
    assert f"model=new-model plan_id={ready['latest']['id']} status=ready" in caplog.text
    assert f"model=new-model plan_id={ready['latest']['id']} status=on" in caplog.text
    assert 'auth-token-canary' not in caplog.text


def test_worker_keeps_the_runtime_capability_failure_visible_to_the_operator(sessions):
    from app.procurement_api.service import allocation_for, set_exposure
    from app.procurement_api.worker import run_one

    with sessions.begin() as db:
        doc = register(db)
        set_exposure(db, 'new-model', True, doc['exposure']['version'])
    assert run_one(sessions, calculate=success)
    assert run_one(sessions, publish=lambda job: {'status': 'pending', 'effective': None,
                                                'reason': 'incompatible_gateway'})
    with sessions.begin() as db:
        exposure = allocation_for(db, 'new-model')['exposure']
        assert exposure['reason'] == 'incompatible_gateway'
        assert exposure['effective'] is None and exposure['status'] == 'error'


def test_deployed_worker_commands_use_pg_queue_and_preserve_provider_failure(workspace_db, tmp_path, monkeypatch):
    import sys
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    from app.procurement_api import worker
    from app.procurement_api.service import allocation_for, claim_plan, complete_plan, set_exposure
    from .test_queue import make_due

    class Unavailable(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            self.send_response(503)
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Unavailable)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    dsn = tmp_path / "worker.dsn"
    dsn.write_text(workspace_db.dsn)
    monkeypatch.setenv("WORKSPACE_DATABASE_URL_FILE", str(dsn))
    monkeypatch.setenv("A6_MARKET_ORIGIN", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("A6_API_ORIGIN", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("A6_CONTROLLER_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("A6_EXPOSURE_PRIVATE_DIR", raising=False)
    try:
        monkeypatch.setattr(sys, "argv", ["worker", "--check"])
        worker.main()
        with workspace_db.sessions.begin() as db:
            register(db)
        monkeypatch.setattr(sys, "argv", ["worker", "--once"])
        worker.main()
        with workspace_db.sessions.begin() as db:
            first = allocation_for(db, "new-model")
            assert first["latest"]["reason"] == "market_unavailable"
            make_due(db)
            job = claim_plan(db)
            complete_plan(db, job, success(job))
            set_exposure(db, job.model, True, 1)
        worker.main()
        with workspace_db.sessions.begin() as db:
            state = allocation_for(db, "new-model")
            assert state["status"] == "ready"
            assert state["exposure"]["status"] == "error"
            assert state["exposure"]["effective"] is None and state["exposure"]["reason"] == "worker_not_configured"
        worker.main()
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_daemon_picks_up_committed_work_and_shuts_down_cleanly(workspace_db, tmp_path):
    import os
    import signal
    import subprocess
    import sys
    from datetime import timedelta
    from sqlalchemy import func, select
    from app.procurement_api.models import ProcurementState
    from app.procurement_api.service import allocation_for, set_exposure

    dsn = tmp_path / "worker.dsn"
    dsn.write_text(workspace_db.dsn)
    env = {**os.environ, "WORKSPACE_DATABASE_URL_FILE":str(dsn), "A6_PROCUREMENT_WORKERS":"2",
           "A6_EXPOSURE_PRIVATE_DIR": str(tmp_path / "absent-journal"), "A6_API_ORIGIN":"http://127.0.0.1:9",
           "A6_MARKET_ORIGIN":"http://127.0.0.1:9", "SUB2API_ADMIN_URL":"http://127.0.0.1:9"}
    process = subprocess.Popen([sys.executable, "-m", "app.procurement_api.worker"], env=env)
    try:
        with workspace_db.sessions.begin() as db:
            register(db)
            set_exposure(db, "new-model", True, 1)
            set_exposure(db, "new-model", False, 2)
            db.get(ProcurementState, "new-model").next_run_at = db.scalar(select(func.now())) + timedelta(hours=1)
        deadline = time.monotonic() + 18
        while True:
            with workspace_db.sessions.begin() as db:
                result = allocation_for(db, "new-model")
            if result["exposure"]["status"] == "off" or time.monotonic() >= deadline:
                break
            time.sleep(.1)
        assert result["exposure"]["effective"] is False
        process.send_signal(signal.SIGTERM)
        assert process.wait(10) == 0
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
