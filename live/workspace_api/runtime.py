import hashlib
import logging
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool, PoolTimeout

from . import domain
from .observer import observer_authorization
from .security import APIError, audit, encode_password, validate_username

LOG = logging.getLogger("a6.workspace")
BASE = Path(__file__).parent


def secret_file(name):
    path = Path(os.environ[name])
    with path.open("rb") as stream:
        data = stream.read(4097)
    if len(data) > 4096:
        raise RuntimeError("Workspace secret file exceeds the allowed size.")
    return data.decode("utf-8").rstrip("\r\n")


def settings():
    origins = set(os.getenv("WORKSPACE_PUBLIC_ORIGINS", "http://127.0.0.1:8000,http://localhost:8000").split(","))
    for origin in origins:
        url = urlsplit(origin)
        if url.scheme not in {"http", "https"} or not url.hostname or url.netloc != origin.split("://")[-1] or url.username or url.password or (url.scheme == "http" and url.hostname not in {"127.0.0.1", "localhost", "::1"}):
            raise RuntimeError("Invalid workspace public origin.")
    origin = os.getenv("WORKSPACE_DASHBOARD_URL", "http://127.0.0.1:8001")
    u = urlsplit(origin)
    if u.scheme != "http" or u.hostname not in {"127.0.0.1", "localhost", "::1"} or u.netloc != origin.split("://")[-1] or u.username or u.password:
        raise RuntimeError("Dashboard origin must be a local HTTP authority.")
    target = Path(os.getenv("WORKSPACE_CONFIG_PATH", "/run/a6-workspace/models.json"))
    if target.name != "models.json" or not target.is_absolute():
        raise RuntimeError("Invalid materialized configuration path.")
    return origins, origin, target.parent


class Runtime:
    def __init__(self):
        self.origins, self.dashboard, self.directory = settings()
        self.pool = ConnectionPool(secret_file("WORKSPACE_DATABASE_URL_FILE"), min_size=1, max_size=10,
                                   timeout=4, open=False, max_waiting=24, reconnect_timeout=15,
                                   kwargs={"row_factory": dict_row, "connect_timeout": 4,
                                           "application_name": "a6_workspace_api",
                                           "options": "-c statement_timeout=10000 -c lock_timeout=6000"})
        self.http = httpx.Client(base_url=self.dashboard, trust_env=False, follow_redirects=False,
                                 timeout=httpx.Timeout(8, connect=2, pool=2),
                                 limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
                                 headers={"Accept-Encoding": "identity", "Authorization": observer_authorization()})
        self.stopping, self.changed = threading.Event(), threading.Event()
        self.thread = threading.Thread(target=self._worker, name="workspace-materialize", daemon=True)

    @contextmanager
    def db(self):
        try:
            with self.pool.connection() as conn:
                yield conn
        except (PoolTimeout, psycopg.OperationalError) as exc:
            raise APIError(503, "database_unavailable", "Workspace storage is temporarily unavailable.") from exc

    def start(self):
        self.pool.open()
        self.pool.wait(timeout=25)
        with self.db() as conn:
            name = conn.execute("SELECT current_database() AS name").fetchone()["name"]
            if name != "a6workspace":
                raise RuntimeError("Workspace requires its dedicated a6workspace database.")
            conn.execute("SELECT pg_advisory_xact_lock(610369001)")
            conn.execute("CREATE TABLE IF NOT EXISTS ws_migrations(version text PRIMARY KEY, checksum text NOT NULL, applied_at timestamptz NOT NULL DEFAULT now())")
            for path in sorted((BASE / "migrations").glob("[0-9]*.sql")):
                sql = path.read_bytes()
                digest = hashlib.sha256(sql).hexdigest()
                existing = conn.execute("SELECT checksum FROM ws_migrations WHERE version=%s", (path.name,)).fetchone()
                if existing:
                    if existing["checksum"] != digest:
                        raise RuntimeError("Applied workspace migration differs from its source.")
                    continue
                conn.execute(sql.decode("utf-8"), prepare=False)
                conn.execute("INSERT INTO ws_migrations(version,checksum) VALUES(%s,%s)", (path.name, digest))
            domain.bootstrap_catalog(conn)
            if not conn.execute("SELECT 1 FROM ws_users LIMIT 1").fetchone():
                name = validate_username(os.getenv("WORKSPACE_BOOTSTRAP_USERNAME", "workspace-owner"))
                encoded = encode_password(secret_file("WORKSPACE_ADMIN_PASSWORD_FILE"))
                user = conn.execute("INSERT INTO ws_users(username,password_hash,role) VALUES(%s,%s,'admin') RETURNING id", (name, encoded)).fetchone()
                audit(conn, user["id"], "admin.bootstrap", user["id"])
        self.directory.mkdir(parents=True, exist_ok=True)
        self.publish()
        self.thread.start()

    def publish(self):
        with self.db() as conn:
            domain.refresh_visuals(conn)
        with self.db() as conn:
            domain.materialize(conn, self.directory)

    def request_publish(self):
        # The mutation is committed before signaling. The SQL revision is authoritative.
        self.changed.set()
        try:
            self.publish()
        except Exception:
            LOG.warning("Workspace projection will retry.")

    def _worker(self):
        import json
        while not self.stopping.is_set():
            self.changed.clear()
            try:
                status, _, body = self.read("/api/color-selections", b"", 2 << 20)
                if status == 200:
                    snapshot = json.loads(body)
                    with self.db() as conn:
                        domain.sync_visuals(conn, snapshot)
            except Exception:
                LOG.debug("Workspace selection feed will retry.")
            try:
                self.publish()
                with self.db() as conn:
                    conn.execute("DELETE FROM ws_sessions WHERE expires_at<=now()")
            except Exception:
                LOG.warning("Workspace background update will retry.")
            self.changed.wait(20)

    def stop(self):
        self.stopping.set()
        self.changed.set()
        if self.thread.is_alive():
            self.thread.join(timeout=18)
        self.http.close()
        self.pool.close()

    def read(self, path, query, limit):
        # Every caller chooses a fixed allowlisted path or a restricted static asset.
        # No browser headers, cookies or credentials are forwarded.
        url = self.http.base_url.copy_with(path=path, query=query or None)
        try:
            with self.http.stream("GET", url) as source:
                if source.status_code in {401, 403}:
                    raise APIError(502, "invalid_read_source", "The workspace cannot authenticate its observation source.")
                if source.status_code // 100 == 3:
                    raise APIError(502, "invalid_read_source", "The dashboard source is temporarily unavailable.")
                if source.headers.get("Content-Encoding", "identity").lower() != "identity":
                    raise APIError(502, "invalid_read_source", "Unexpected dashboard response encoding.")
                declared = source.headers.get("Content-Length")
                if declared and (not declared.isdigit() or len(declared) > 10 or int(declared) > limit):
                    raise APIError(502, "read_source_too_large", "The dashboard response exceeded its limit.")
                deadline = time.monotonic() + 10
                data = bytearray()
                for chunk in source.iter_raw():
                    if time.monotonic() > deadline:
                        raise APIError(503, "read_source_timeout", "The dashboard source is temporarily unavailable.")
                    if len(data) + len(chunk) > limit:
                        raise APIError(502, "read_source_too_large", "The dashboard response exceeded its limit.")
                    data.extend(chunk)
                return source.status_code, source.headers.get("Content-Type", "application/octet-stream"), bytes(data)
        except httpx.HTTPError as exc:
            raise APIError(503, "read_source_unavailable", "The dashboard source is temporarily unavailable.") from exc
