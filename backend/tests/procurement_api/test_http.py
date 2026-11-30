from types import SimpleNamespace

from fastapi.testclient import TestClient
from sqlalchemy import select

from .test_queue import register, sessions, pytestmark, workspace_db


def test_allocation_is_private_and_publication_uses_role_csrf_and_durable_audit(sessions, monkeypatch):
    from app.main import app
    from app.models import Audit, User
    from app.security import COOKIE, create_session, csrf

    origin = "http://127.0.0.1:8000"
    runtime = SimpleNamespace(db=sessions.begin, origins={origin})
    monkeypatch.setattr(app.state, "runtime", runtime, raising=False)
    with sessions.begin() as db:
        register(db, "new-model", "chat")
        tokens = {}
        for role in ("viewer", "operator"):
            actor = User(username=role, password_hash="unused", role=role, active=True)
            db.add(actor)
            db.flush()
            tokens[role] = create_session(db, actor.id)
    client = TestClient(app, base_url=origin)
    try:
        base = "/api/workspace/models/new-model/"
        assert client.get(base+"allocation").status_code == 401
        payload = {"desired": True, "expected_version": 1}
        client.cookies.set(COOKIE, tokens["viewer"])
        seen = client.get(base+"allocation")
        assert seen.status_code == 200 and seen.json()["protocol"] == "chat"
        headers = {"origin": origin, "x-csrf-token": csrf(tokens["viewer"])}
        assert client.put(base+"exposure", json=payload, headers=headers).status_code == 403
        client.cookies.set(COOKIE, tokens["operator"])
        assert client.put(base+"exposure", json=payload, headers={"origin":origin}).status_code == 403
        headers = {"origin": origin, "x-csrf-token": csrf(tokens["operator"])}
        assert client.put(base+"exposure", json={**payload,"desired":"on"}, headers=headers).status_code == 422
        assert client.put(base+"exposure", json=payload, headers={**headers, "origin":"http://foreign.example"}).status_code == 403
        changed = client.put(base+"exposure", json=payload, headers=headers)
        assert changed.status_code == 200
        assert changed.json()["exposure"]["desired"] and changed.json()["exposure"]["effective"] is None
        assert client.get(base+"allocation").json()["exposure"] == changed.json()["exposure"]
    finally:
        client.close()
    with sessions.begin() as db:
        assert db.execute(select(Audit.action, Audit.subject)).all() == [("exposure.enable","new-model")]


def test_historical_evidence_is_scoped_to_model_and_attempt(sessions, monkeypatch):
    from app.main import app
    from app.models import User
    from app.procurement_api.service import claim_plan, complete_plan
    from app.security import COOKIE, create_session
    from .test_queue import success
    origin = "http://127.0.0.1:8000"
    monkeypatch.setattr(app.state, "runtime", SimpleNamespace(db=sessions.begin, origins={origin}), raising=False)
    with sessions.begin() as db:
        register(db, "first-model")
        job = claim_plan(db)
        complete_plan(db, job, success(job))
        register(db, "second-model")
        user = User(username="reader", password_hash="unused", role="viewer", active=True)
        db.add(user)
        db.flush()
        token = create_session(db, user.id)
    client = TestClient(app, base_url=origin)
    try:
        client.cookies.set(COOKIE, token)
        path = "/api/workspace/models/first-model/allocation"
        frozen = client.get(path).json()["latest"]
        record = client.get(path + "/history/" + str(frozen["id"]))
        assert record.status_code == 200 and record.json() == frozen
        wrong = path.replace("first-model", "second-model") + "/history/" + str(frozen["id"])
        assert client.get(wrong).status_code == 404
    finally:
        client.close()
