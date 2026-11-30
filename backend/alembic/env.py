from alembic import context

from app import models  # noqa: F401 — register workspace tables with Alembic
from app.db import Base, build_engine, lock_schema
from app.procurement_api import models as procurement_models  # noqa: F401 — register procurement tables


def migrate(connection):
    lock_schema(connection)
    context.configure(
        connection=connection,
        target_metadata=Base.metadata,
        include_object=lambda obj, name, kind, reflected, other: name != "ws_migrations",
    )
    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    raise RuntimeError("Workspace migrations must verify the connected PostgreSQL database.")
existing = context.config.attributes.get("connection")
if existing is not None:
    migrate(existing)
else:
    engine = build_engine()
    try:
        with engine.begin() as connection:
            migrate(connection)
    finally:
        engine.dispose()
