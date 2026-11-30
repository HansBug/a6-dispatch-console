"""Separate catalog membership from publication while preserving the original native binding."""

from alembic import op
import sqlalchemy as sa

revision = "0002_catalog"
down_revision = "0001_legacy"
branch_labels = None
depends_on = None


def upgrade():
    # The composite foreign key retains the installer-selected model, protocol, vendor and binding.
    op.drop_column("ws_models", "mode")
    op.drop_constraint("ws_models_model_check", "ws_models", type_="check")
    op.create_check_constraint(
        "ws_models_model_check", "ws_models", "model ~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,78}$'"
    )
    op.create_check_constraint(
        "ws_models_binding_pair", "ws_models", "(group_id IS NULL) = (channel_id IS NULL)"
    )
    op.add_column(
        "ws_catalog", sa.Column("identity_initialized", sa.Boolean, nullable=False, server_default=sa.false())
    )
    op.execute(
        "UPDATE ws_catalog SET identity_initialized=true WHERE EXISTS(SELECT 1 FROM ws_users) "
        "OR EXISTS(SELECT 1 FROM ws_audit) OR EXISTS(SELECT 1 FROM ws_native_binding)"
    )


def downgrade():
    raise RuntimeError(
        "The legacy catalog cannot represent all publication states. Restore a matching backup."
    )
