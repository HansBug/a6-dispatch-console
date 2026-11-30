"""Adopt genuine deployments in place and fail closed on an inconsistent ledger."""

import os
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest

from .pg import database

pytestmark = pytest.mark.skipif(not os.getenv("A6_CATALOG_TEST_DSN"), reason="requires disposable PostgreSQL")


def upgrade(db, revision="head"):
    from app.db import build_engine, upgrade_database

    engine = build_engine(db.dsn)
    try:
        with engine.begin() as conn:
            upgrade_database(conn, revision)
    finally:
        engine.dispose()


def test_two_startups_can_upgrade_an_empty_database():
    with database() as db:
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(lambda _: upgrade(db), range(2)))
        with db.raw() as conn:
            assert conn.execute("SELECT count(*) AS n FROM alembic_version").fetchone()["n"] == 1
            assert conn.execute("SELECT count(*) AS n FROM ws_users").fetchone()["n"] == 0
            assert conn.execute("SELECT revision FROM ws_catalog").fetchone()["revision"] == 1


@pytest.mark.parametrize("count", [1, 2, 3])
def test_upgrade_preserves_existing_identity_sessions_and_history(count):
    with database() as db:
        db.apply_legacy(count)
        with db.raw() as conn:
            uid = conn.execute(
                "INSERT INTO ws_users(username,password_hash,role) VALUES ('original','opaque-existing-hash','admin') RETURNING id"
            ).fetchone()["id"]
            conn.execute(
                "INSERT INTO ws_sessions(token_hash,user_id,expires_at) VALUES (%s,%s,now()+interval '1 day')",
                (b"x" * 32, uid),
            )
            if count >= 2:
                conn.execute(
                    "INSERT INTO ws_models(model,display_name,protocol,mode,vendor,revision,aliases) VALUES ('registered','原设置','chat','watch_only','other',4,'{alias}')"
                )
                conn.execute(
                    "INSERT INTO ws_model_names VALUES ('registered','registered'),('alias','registered')"
                )
                conn.execute("INSERT INTO ws_model_history VALUES (4,'registered',now(),'{\"legacy\":true}')")
                conn.execute("UPDATE ws_catalog SET revision=4")
        upgrade(db)
        upgrade(db)
        with db.raw() as conn:
            assert conn.execute("SELECT id,password_hash FROM ws_users").fetchall() == [
                {"id": uid, "password_hash": "opaque-existing-hash"}
            ]
            assert (
                bytes(conn.execute("SELECT token_hash FROM ws_sessions").fetchone()["token_hash"])
                == b"x" * 32
            )
            if count >= 2:
                assert conn.execute(
                    "SELECT model,display_name,protocol,aliases,enabled FROM ws_models"
                ).fetchone() == {
                    "model": "registered",
                    "display_name": "原设置",
                    "protocol": "chat",
                    "aliases": ["alias"],
                    "enabled": True,
                }
                assert conn.execute("SELECT snapshot FROM ws_model_history").fetchall() == [
                    {"snapshot": {"legacy": True}}
                ]
                assert conn.execute("SELECT revision FROM ws_catalog").fetchone()["revision"] == 4


@pytest.mark.parametrize(
    "damage",
    [
        "UPDATE ws_migrations SET checksum='incorrect' WHERE version='020_catalog.sql'",
        "DROP TABLE ws_model_history",
        "ALTER TABLE ws_users DROP CONSTRAINT ws_users_username_key",
        "ALTER TABLE ws_model_names DROP CONSTRAINT ws_model_names_model_fkey",
        "ALTER TABLE ws_sessions DROP CONSTRAINT ws_sessions_token_hash_check",
        "DROP INDEX ws_sessions_expiry",
        "DELETE FROM ws_vendors WHERE key='openai'",
        "ALTER TABLE ws_merchant_colors DROP COLUMN color_palette_version CASCADE",
        "DELETE FROM ws_migrations WHERE version='020_catalog.sql'",
        "DELETE FROM ws_migrations WHERE version='021_muted_merchant_colors.sql'",
        "DROP TABLE ws_migrations",
    ],
)
def test_inconsistent_legacy_database_is_rejected_without_stamping(damage):
    with database() as db:
        db.apply_legacy()
        with db.raw() as conn:
            conn.execute(damage)
        with pytest.raises(RuntimeError, match="legacy|migration"):
            upgrade(db)
        with db.raw() as conn:
            assert (
                conn.execute("SELECT to_regclass('alembic_version') AS version").fetchone()["version"] is None
            )
            assert conn.execute("SELECT revision FROM ws_catalog").fetchone()["revision"] == 1


def test_adopt_original_single_native_schema_from_the_model_itself():
    with database() as db:
        db.apply_legacy()
        with db.raw() as conn:
            # Original installations constrained the native identity on ws_models directly.
            conn.execute(
                "ALTER TABLE ws_models DROP CONSTRAINT ws_models_model_protocol_vendor_group_id_channel_id_fkey"
            )
            conn.execute("DROP TABLE ws_native_binding")
            conn.execute(
                "UPDATE ws_migrations SET checksum=%s WHERE version='020_catalog.sql'",
                ("fd2f17c702670fd52730672efc730e7610839ac6abd193d992ffa88a9cbc4744",),
            )
            conn.execute(
                "INSERT INTO ws_models(model,display_name,protocol,mode,vendor,group_id,channel_id,revision) VALUES ('old-primary','Existing','responses','active','other',17,49,3)"
            )
            conn.execute("UPDATE ws_catalog SET revision=3,color_revision=19")
        upgrade(db)
        with db.raw() as conn:
            assert conn.execute(
                "SELECT model,protocol,vendor,group_id,channel_id FROM ws_native_binding"
            ).fetchone() == {
                "model": "old-primary",
                "protocol": "responses",
                "vendor": "other",
                "group_id": 17,
                "channel_id": 49,
            }
            assert conn.execute("SELECT revision,color_revision FROM ws_catalog").fetchone() == {
                "revision": 3,
                "color_revision": 19,
            }
            with pytest.raises(psycopg.errors.ForeignKeyViolation), conn.transaction():
                conn.execute("UPDATE ws_models SET group_id=999 WHERE model='old-primary'")


def test_case_sensitive_public_model_ids_have_separate_database_identities():
    with database() as db:
        upgrade(db)
        with db.raw() as conn:
            for name in ("Sample-Model-V2", "sample-model-v2"):
                conn.execute(
                    "INSERT INTO ws_models(model,display_name,protocol,vendor,revision) VALUES(%s,%s,%s,%s,1)",
                    (name, name, "chat", "other"),
                )
                conn.execute("INSERT INTO ws_model_names(name,model) VALUES(%s,%s)", (name, name))
            assert [r["model"] for r in conn.execute("SELECT model FROM ws_models ORDER BY model")] == [
                "Sample-Model-V2",
                "sample-model-v2",
            ]


def test_existing_browser_cookie_and_credentials_survive_restart(tmp_path, monkeypatch):
    import base64
    import hashlib
    import secrets

    from fastapi.testclient import TestClient
    from app.main import app
    from app.runtime import Runtime

    origin = "http://127.0.0.1:8000"
    password = secrets.token_urlsafe(22)
    token = secrets.token_urlsafe(32)
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(
        password.encode(), salt=salt, n=2**17, r=8, p=1, maxmem=192 * 1024 * 1024, dklen=32
    )
    old_hash = "scrypt17$" + base64.b64encode(salt + derived).decode()
    (tmp_path / "observer").write_text(secrets.token_urlsafe(32))
    monkeypatch.setenv("WORKSPACE_ADMIN_PASSWORD_FILE", str(tmp_path / "unused-bootstrap-file"))
    monkeypatch.setenv("WORKSPACE_CONFIG_PATH", str(tmp_path / "models.json"))
    monkeypatch.setenv("WORKSPACE_OBSERVER_TOKEN_FILE", str(tmp_path / "observer"))
    monkeypatch.setenv("WORKSPACE_PUBLIC_ORIGINS", origin)
    # Color selection is independent of the authentication upgrade.
    monkeypatch.setattr(Runtime, "read", lambda *args: (503, "text/plain", b""))
    with database() as instance:
        (tmp_path / "db.dsn").write_text(instance.dsn)
        monkeypatch.setenv("WORKSPACE_DATABASE_URL_FILE", str(tmp_path / "db.dsn"))
        instance.apply_legacy()
        with instance.raw() as db:
            uid = db.execute(
                "INSERT INTO ws_users(username,password_hash,role) VALUES ('prior-owner',%s,'admin') RETURNING id",
                (old_hash,),
            ).fetchone()["id"]
            db.execute(
                "INSERT INTO ws_sessions(token_hash,user_id,expires_at) VALUES (%s,%s,now()+interval '8 hours')",
                (hashlib.sha256(token.encode()).digest(), uid),
            )
        for _ in range(2):
            with TestClient(app, base_url=origin) as browser:
                browser.cookies.set("a6_workspace_session", token)
                response = browser.get("/api/session")
                assert response.status_code == 200
                assert response.json()["user"]["id"] == uid
                assert response.json()["user"]["role"] == "admin"
                browser.cookies.clear()
                result = browser.post(
                    "/api/session/login",
                    headers={"origin": origin},
                    json={"username": "prior-owner", "password": password},
                )
                assert result.status_code == 200
        with instance.raw() as db:
            assert db.execute("SELECT username,password_hash FROM ws_users").fetchall() == [
                {"username": "prior-owner", "password_hash": old_hash}
            ]
            assert (
                db.execute("SELECT count(*) AS n FROM ws_audit WHERE action='admin.bootstrap'").fetchone()[
                    "n"
                ]
                == 0
            )


def test_fresh_workspace_has_no_publication_intent_or_placeholder_model(tmp_path, monkeypatch):
    import secrets
    from fastapi.testclient import TestClient
    from app.main import app
    from app.runtime import Runtime

    origin = "http://127.0.0.1:8000"
    password = secrets.token_urlsafe(22)
    (tmp_path / "admin").write_text(password)
    (tmp_path / "observer").write_text(secrets.token_urlsafe(32))
    monkeypatch.delenv("A6_BOOTSTRAP_NATIVE_BINDING", raising=False)
    monkeypatch.setenv("WORKSPACE_ADMIN_PASSWORD_FILE", str(tmp_path / "admin"))
    monkeypatch.setenv("WORKSPACE_BOOTSTRAP_USERNAME", "new-owner")
    monkeypatch.setenv("WORKSPACE_CONFIG_PATH", str(tmp_path / "models.json"))
    monkeypatch.setenv("WORKSPACE_OBSERVER_TOKEN_FILE", str(tmp_path / "observer"))
    monkeypatch.setenv("WORKSPACE_PUBLIC_ORIGINS", origin)
    monkeypatch.setattr(Runtime, "read", lambda *args: (503, "text/plain", b""))
    with database() as instance:
        (tmp_path / "db.dsn").write_text(instance.dsn)
        monkeypatch.setenv("WORKSPACE_DATABASE_URL_FILE", str(tmp_path / "db.dsn"))
        with TestClient(app, base_url=origin) as client:
            result = client.post(
                "/api/session/login",
                headers={"origin": origin},
                json={"username": "new-owner", "password": password},
            )
            assert result.status_code == 200
            assert result.json()["workspace"]["active_model"] is None
            assert result.json()["workspace"]["group_id"] is None
            assert client.get("/api/workspace/models").json()["models"] == []
            with instance.raw() as db:
                assert db.execute("SELECT count(*) AS n FROM ws_native_binding").fetchone()["n"] == 0
                assert db.execute("SELECT count(*) AS n FROM ws_model_exposures").fetchone()["n"] == 0
                assert db.execute("SELECT count(*) AS n FROM ws_procurement_state").fetchone()["n"] == 0


def test_opt_in_requires_explicit_binding_parameters(monkeypatch):
    from app import domain

    monkeypatch.setenv("A6_BOOTSTRAP_NATIVE_BINDING", "1")
    monkeypatch.delenv("A6_GROUP_ID", raising=False)
    with database() as instance:
        instance.upgrade()
        with instance.sessions.begin() as db, pytest.raises(RuntimeError, match="A6_GROUP_ID"):
            domain.bootstrap_catalog(db)
