"""Each PostgreSQL integration case owns a new schema and its search path."""

import hashlib
import os
import uuid
from contextlib import contextmanager
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
from sqlalchemy.orm import sessionmaker

from app.db import build_engine, upgrade_database

LEGACY = Path(__file__).resolve().parents[1] / "migrations"


class TestDatabase:
    __test__ = False

    def __init__(self, dsn):
        self.parent_dsn = dsn
        self.schema = "test_workspace_" + uuid.uuid4().hex
        with psycopg.connect(dsn, autocommit=True) as db:
            db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema)))
        self.dsn = make_conninfo(dsn, options=f"-c search_path={self.schema}")
        self.engine = build_engine(self.dsn)
        self.sessions = sessionmaker(self.engine, expire_on_commit=False)

    def raw(self):
        return psycopg.connect(self.dsn, row_factory=dict_row)

    def upgrade(self):
        with self.engine.begin() as conn:
            upgrade_database(conn)

    def close(self):
        self.engine.dispose()
        with psycopg.connect(self.parent_dsn, autocommit=True) as db:
            db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(self.schema)))

    def apply_legacy(self, n=3):
        with self.raw() as db:
            db.execute(
                "CREATE TABLE ws_migrations(version text PRIMARY KEY, checksum text NOT NULL, applied_at timestamptz NOT NULL DEFAULT now())"
            )
            for path in sorted(LEGACY.glob("*.sql"))[:n]:
                data = path.read_bytes()
                db.execute(data.decode())
                db.execute(
                    "INSERT INTO ws_migrations(version,checksum) VALUES (%s,%s)",
                    (path.name, hashlib.sha256(data).hexdigest()),
                )


@contextmanager
def database():
    instance = TestDatabase(os.environ["A6_CATALOG_TEST_DSN"])
    try:
        yield instance
    finally:
        instance.close()
