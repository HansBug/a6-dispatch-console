"""Associate public preparation receipts with their immutable calculation and fenced native readback."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0005_exposure_enrollment"
down_revision = "0004_exposure_recovery"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("ws_model_exposures", sa.Column("gate_enabled", sa.Boolean))
    op.add_column("ws_model_exposures", sa.Column("enrollment", JSONB, nullable=False,
                                                  server_default=sa.text("'[]'::jsonb")))
    op.add_column("ws_model_exposures", sa.Column("enrollment_plan_id", sa.BigInteger,
                                                  sa.ForeignKey("ws_procurement_attempts.id")))
    op.add_column("ws_model_exposures", sa.Column("checkpoint_token", sa.Uuid))


def downgrade():
    raise RuntimeError("Downgrade would discard native preparation readbacks. Restore a matching backup.")
