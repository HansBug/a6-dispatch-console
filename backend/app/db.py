"""PostgreSQL engine and the Alembic upgrade used by the API and deployment CLI."""

import os
from pathlib import Path

from alembic import command
from alembic.config import Config
from psycopg.conninfo import conninfo_to_dict
from sqlalchemy import Connection, Engine, create_engine, func, select
from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    pass


def secret_file(name: str) -> str:
    with Path(os.environ[name]).open("rb") as stream:
        value = stream.read(4097)
    if len(value) > 4096:
        raise RuntimeError("Workspace secret file exceeds the allowed size.")
    return value.decode().rstrip("\r\n")


def build_engine(dsn: str | None = None) -> Engine:
    params = conninfo_to_dict(dsn if dsn is not None else secret_file("WORKSPACE_DATABASE_URL_FILE"))
    params.setdefault("application_name", "a6_workspace")
    params.setdefault("connect_timeout", 4)
    params["options"] = (
        params.get("options", "") + " -c statement_timeout=30000 -c lock_timeout=8000"
    ).strip()
    return create_engine(
        "postgresql+psycopg://",
        connect_args=params,
        hide_parameters=True,
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=5,
        pool_timeout=4,
    )


def lock_schema(connection: Connection) -> None:
    if connection.scalar(select(func.current_database())) != "a6workspace":
        raise RuntimeError("Workspace requires its dedicated a6workspace database.")
    connection.execute(select(func.pg_advisory_xact_lock(610369001)))


def upgrade_database(connection: Connection, revision: str = "head") -> None:
    """Upgrade and retain the startup lock until the caller commits its transaction."""
    lock_schema(connection)
    app_path = Path(__file__).resolve().parent
    scripts = app_path.parent / "alembic"
    if not (scripts / "env.py").is_file():
        scripts = app_path / "_alembic"
    config = Config()
    config.set_main_option("script_location", str(scripts))
    config.attributes["connection"] = connection
    command.upgrade(config, revision)
