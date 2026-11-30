import logging
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from sqlalchemy import delete, func, select
from sqlalchemy.exc import OperationalError, TimeoutError as PoolTimeout
from sqlalchemy.orm import Session, sessionmaker

from .db import build_engine, secret_file, upgrade_database
from .models import BrowserSession, Catalog, User

from . import domain
from .observer import observer_authorization
from .security import APIError, audit, encode_password, validate_username

LOG = logging.getLogger("a6.workspace")
BASE = Path(__file__).parent


def settings():
    origins = set(
        os.getenv("WORKSPACE_PUBLIC_ORIGINS", "http://127.0.0.1:8000,http://localhost:8000").split(",")
    )
    for origin in origins:
        url = urlsplit(origin)
        if (
            url.scheme not in {"http", "https"}
            or not url.hostname
            or url.netloc != origin.split("://")[-1]
            or url.username
            or url.password
            or (url.scheme == "http" and url.hostname not in {"127.0.0.1", "localhost", "::1"})
        ):
            raise RuntimeError("Invalid workspace public origin.")
    origin = os.getenv("WORKSPACE_DASHBOARD_URL", "http://127.0.0.1:8001")
    u = urlsplit(origin)
    if (
        u.scheme != "http"
        or u.hostname not in {"127.0.0.1", "localhost", "::1"}
        or u.netloc != origin.split("://")[-1]
        or u.username
        or u.password
    ):
        raise RuntimeError("Dashboard origin must be a local HTTP authority.")
    target = Path(os.getenv("WORKSPACE_CONFIG_PATH", "/run/a6-workspace/models.json"))
    if target.name != "models.json" or not target.is_absolute():
        raise RuntimeError("Invalid materialized configuration path.")
    return origins, origin, target.parent


class Runtime:
    def __init__(self):
        self.origins, self.dashboard, self.directory = settings()
        self.static = Path(os.getenv("WORKSPACE_STATIC_DIR", str(BASE.parents[1] / "frontend" / "dist")))
        self.engine = build_engine()
        self.sessions = sessionmaker(bind=self.engine, expire_on_commit=False)
        self.http = httpx.Client(
            base_url=self.dashboard,
            trust_env=False,
            follow_redirects=False,
            timeout=httpx.Timeout(8, connect=2, pool=2),
            limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
            headers={"Accept-Encoding": "identity", "Authorization": observer_authorization()},
        )
        self.stopping, self.changed = threading.Event(), threading.Event()
        self.thread = threading.Thread(target=self._worker, name="workspace-materialize", daemon=True)

    @contextmanager
    def db(self):
        try:
            with self.sessions() as db:
                yield db
                db.commit()
        except (PoolTimeout, OperationalError) as exc:
            raise APIError(
                503, "database_unavailable", "Workspace storage is temporarily unavailable."
            ) from exc

    def start(self):
        with self.engine.begin() as connection:
            upgrade_database(connection)
            # This session shares the migration transaction and advisory lock across replicas.
            with Session(bind=connection) as db:
                catalog = db.get(Catalog, True)
                if db.scalar(select(User.id).limit(1)) is None:
                    if catalog.identity_initialized:
                        raise RuntimeError("The initialized workspace has lost its identity records.")
                    username = validate_username(os.getenv("WORKSPACE_BOOTSTRAP_USERNAME", "workspace-owner"))
                    user = User(
                        username=username,
                        role="admin",
                        password_hash=encode_password(secret_file("WORKSPACE_ADMIN_PASSWORD_FILE")),
                    )
                    db.add(user)
                    db.flush()
                    audit(db, user.id, "admin.bootstrap", user.id)
                catalog.identity_initialized = True
                domain.bootstrap_catalog(db)
                db.commit()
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
                    conn.execute(delete(BrowserSession).where(BrowserSession.expires_at <= func.now()))
            except Exception:
                LOG.warning("Workspace background update will retry.")
            self.changed.wait(20)

    def stop(self):
        self.stopping.set()
        self.changed.set()
        if self.thread.is_alive():
            self.thread.join(timeout=18)
        self.http.close()
        self.engine.dispose()

    def read(self, path, query, limit):
        # Every caller chooses a fixed allowlisted path or a restricted static asset.
        # No browser headers, cookies or credentials are forwarded.
        url = self.http.base_url.copy_with(path=path, query=query or None)
        try:
            with self.http.stream("GET", url) as source:
                if source.status_code in {401, 403}:
                    raise APIError(
                        502,
                        "invalid_read_source",
                        "The workspace cannot authenticate its observation source.",
                    )
                if source.status_code // 100 == 3:
                    raise APIError(
                        502, "invalid_read_source", "The dashboard source is temporarily unavailable."
                    )
                if source.headers.get("Content-Encoding", "identity").lower() != "identity":
                    raise APIError(502, "invalid_read_source", "Unexpected dashboard response encoding.")
                declared = source.headers.get("Content-Length")
                if declared and (not declared.isdigit() or len(declared) > 10 or int(declared) > limit):
                    raise APIError(502, "read_source_too_large", "The dashboard response exceeded its limit.")
                deadline = time.monotonic() + 10
                data = bytearray()
                for chunk in source.iter_raw():
                    if time.monotonic() > deadline:
                        raise APIError(
                            503, "read_source_timeout", "The dashboard source is temporarily unavailable."
                        )
                    if len(data) + len(chunk) > limit:
                        raise APIError(
                            502, "read_source_too_large", "The dashboard response exceeded its limit."
                        )
                    data.extend(chunk)
                return (
                    source.status_code,
                    source.headers.get("Content-Type", "application/octet-stream"),
                    bytes(data),
                )
        except httpx.HTTPError as exc:
            raise APIError(
                503, "read_source_unavailable", "The dashboard source is temporarily unavailable."
            ) from exc
