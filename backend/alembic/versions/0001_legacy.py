"""Install the historical schema or adopt an intact, checksum-verified deployment."""

import hashlib
from pathlib import Path

from alembic import op
import sqlalchemy as sa

import app

revision = "0001_legacy"
down_revision = None
branch_labels = None
depends_on = None

SCRIPTS = (
    ("001_identity.sql", "f235c0de50a62b310e7d7f3871d6b9436581b7b58a94bdb04d6c037e141d8643"),
    ("020_catalog.sql", "20ba5bdc49ea50c78916199afba6509ea42f4d17a71144cb72b87c5c8d2f329c"),
    ("021_muted_merchant_colors.sql", "f4f186cafa1014d37694bd86d35ff83135a5ebc20c1aebb1993f3637aaac0094"),
)
ORIGINAL_CATALOG = ("020_catalog.sql", "fd2f17c702670fd52730672efc730e7610839ac6abd193d992ffa88a9cbc4744")
IDENTITY = {
    "ws_users": "id username password_hash role active created_at updated_at",
    "ws_sessions": "token_hash user_id expires_at created_at",
    "ws_login_limits": "bucket attempts expires_at",
    "ws_audit": "id at actor_id action subject",
}
CATALOG = {
    "ws_catalog": "singleton revision color_revision",
    "ws_vendors": "key label color",
    "ws_native_binding": "singleton model protocol vendor group_id channel_id",
    "ws_models": "model display_name protocol mode enabled vendor aliases interval_seconds ttl_seconds official_url group_id channel_id verification revision archived_at created_at",
    "ws_model_names": "name model",
    "ws_model_history": "revision model changed_at snapshot",
    "ws_color_sources": "model source observed_at expires_at as_of supplier_ids",
    "ws_merchant_colors": "supplier_id color selected",
}

# PostgreSQL assigns these names when executing the immutable historical SQL.
# Extra operator indexes are harmless. The constraints and indexes the old code
# relied on must still be present and valid before the schema is adopted.
CONSTRAINT_SUFFIXES = {
    "ws_migrations": "pkey",
    "ws_users": "pkey username_key role_check username_check",
    "ws_sessions": "pkey user_id_fkey token_hash_check",
    "ws_login_limits": "pkey",
    "ws_audit": "pkey actor_id_fkey",
    "ws_catalog": "pkey singleton_check revision_check color_revision_check",
    "ws_vendors": "pkey color_check",
    "ws_native_binding": "pkey singleton_check channel_id_check group_id_check protocol_check vendor_fkey model_protocol_vendor_group_id_channel_id_key",
    "ws_models": "pkey aliases_check check check1 check2 display_name_check interval_seconds_check mode_check model_check protocol_check revision_check vendor_fkey",
    "ws_model_names": "pkey model_fkey",
    "ws_model_history": "pkey model_fkey",
    "ws_color_sources": "pkey check model_fkey source_check supplier_ids_check",
    "ws_merchant_colors": "pkey color_check supplier_id_check",
}


def verify_layout(bind, count, tables, original_catalog):
    expected = {"ws_migrations": "version checksum applied_at"}
    if count >= 1:
        expected.update(IDENTITY)
    if count >= 2:
        expected.update(CATALOG)
        if original_catalog:
            del expected["ws_native_binding"]
    if count >= 3:
        expected["ws_merchant_colors"] += " color_origin color_palette_version"
    if set(expected) != tables:
        raise RuntimeError("Inconsistent legacy migration ledger and workspace tables.")
    inspector = sa.inspect(bind)
    for name, columns in expected.items():
        if {c["name"] for c in inspector.get_columns(name)} != set(columns.split()):
            raise RuntimeError(f"Incomplete legacy migration in {name}.")
    required = {f"{name}_{suffix}" for name in expected for suffix in CONSTRAINT_SUFFIXES[name].split()}
    if count >= 2:
        required.add("ws_merchant_color_unique")
        if not original_catalog:
            required.add("ws_models_model_protocol_vendor_group_id_channel_id_fkey")
    if count >= 3:
        required.update({"ws_color_origin_version", "ws_merchant_colors_color_origin_check"})
    present = set(
        bind.scalars(
            sa.text(
                "SELECT conname FROM pg_constraint WHERE "
                "connamespace=current_schema()::regnamespace AND convalidated"
            )
        )
    )
    if not required <= present:
        raise RuntimeError(
            "Missing constraints from legacy migration: " + ", ".join(sorted(required - present))
        )
    if count >= 1:
        indexes = set(
            bind.scalars(
                sa.text(
                    "SELECT c.relname FROM pg_class c JOIN pg_index i ON c.oid=i.indexrelid "
                    "WHERE c.relnamespace=current_schema()::regnamespace AND i.indisvalid"
                )
            )
        )
        if not {"ws_sessions_user", "ws_sessions_expiry", "ws_audit_recent"} <= indexes:
            raise RuntimeError("Missing indexes from legacy identity migration.")
    if count >= 2:
        singleton = bind.scalar(sa.text("SELECT EXISTS(SELECT 1 FROM ws_catalog WHERE singleton)"))
        vendors = set(bind.scalars(sa.text("SELECT key FROM ws_vendors")))
        if not singleton or not {"openai", "anthropic", "other"} <= vendors:
            raise RuntimeError("Missing catalog data from legacy migration.")


def adopt_original_binding(bind):
    # The first release stored its binding on the protected active row and enforced it
    # in a CHECK constraint. Read those identifiers from the database before dropping mode.
    if bind.scalar(sa.text("SELECT count(*) FROM ws_models WHERE mode='active'")) != 1:
        raise RuntimeError("The legacy native model must have exactly one active binding.")
    op.create_table(
        "ws_native_binding",
        sa.Column("singleton", sa.Boolean, primary_key=True),
        sa.Column("model", sa.Text(collation="C"), nullable=False),
        sa.Column("protocol", sa.Text, nullable=False),
        sa.Column("vendor", sa.Text, sa.ForeignKey("ws_vendors.key"), nullable=False),
        sa.Column("group_id", sa.BigInteger, nullable=False),
        sa.Column("channel_id", sa.BigInteger, nullable=False),
        sa.CheckConstraint("singleton"),
        sa.CheckConstraint("protocol='responses'"),
        sa.CheckConstraint("group_id>0"),
        sa.CheckConstraint("channel_id>0"),
        sa.UniqueConstraint("model", "protocol", "vendor", "group_id", "channel_id"),
    )
    fields = ["model", "protocol", "vendor", "group_id", "channel_id"]
    op.execute(
        "INSERT INTO ws_native_binding SELECT true,model,protocol,vendor,group_id,channel_id FROM ws_models WHERE mode='active'"
    )
    op.create_foreign_key(
        "ws_models_model_protocol_vendor_group_id_channel_id_fkey",
        "ws_models",
        "ws_native_binding",
        fields,
        fields,
    )


def upgrade():
    bind = op.get_bind()
    tables = {name for name in sa.inspect(bind).get_table_names() if name.startswith("ws_")}
    if not tables:
        op.create_table(
            "ws_migrations",
            sa.Column("version", sa.Text, primary_key=True),
            sa.Column("checksum", sa.Text, nullable=False),
            sa.Column(
                "applied_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.func.now()
            ),
        )
        tables.add("ws_migrations")
    if "ws_migrations" not in tables:
        raise RuntimeError("Untracked workspace tables; cannot adopt a partial legacy migration.")
    ledger = list(
        bind.execute(sa.text("SELECT version,checksum FROM ws_migrations ORDER BY version")).tuples()
    )
    original_catalog = len(ledger) >= 2 and ledger[1] == ORIGINAL_CATALOG
    known = (SCRIPTS[0], ORIGINAL_CATALOG, SCRIPTS[2]) if original_catalog else SCRIPTS
    if ledger != list(known[: len(ledger)]):
        raise RuntimeError("Unexpected legacy migration sequence or checksum.")
    verify_layout(bind, len(ledger), tables, original_catalog)
    directory = Path(app.__file__).parent / "migrations"
    for index, (name, checksum) in enumerate(SCRIPTS):
        raw = (directory / name).read_bytes()
        if hashlib.sha256(raw).hexdigest() != checksum:
            raise RuntimeError(f"Bundled legacy migration {name} does not match its recorded checksum.")
        if index >= len(ledger):
            # The original scripts include PostgreSQL DO blocks and multiple SQL statements.
            bind.connection.driver_connection.execute(raw.decode(), prepare=False)
            bind.execute(
                sa.text("INSERT INTO ws_migrations(version, checksum) VALUES(:name, :checksum)"),
                {"name": name, "checksum": checksum},
            )

    if original_catalog:
        adopt_original_binding(bind)


def downgrade():
    raise RuntimeError("Restoring a pre-Alembic deployment requires a matching database backup.")
