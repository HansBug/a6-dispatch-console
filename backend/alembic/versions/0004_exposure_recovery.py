"""Remember when a remote opening could have outlived a lost worker response."""
from alembic import op
import sqlalchemy as sa

revision = "0004_exposure_recovery"
down_revision = "0003_procurement"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("ws_model_exposures", sa.Column("opening_attempted", sa.Boolean,
                                                  nullable=False, server_default=sa.false()))
    # When upgrading a running queue, old attempts may lack returned native IDs.
    op.execute("""UPDATE ws_model_exposures SET opening_attempted=true
                  WHERE desired OR version>1 OR checked_at IS NOT NULL OR group_id IS NOT NULL
                        OR channel_id IS NOT NULL OR lease_token IS NOT NULL""")


def downgrade():
    raise RuntimeError("Downgrade would discard native publication recovery state. Restore a matching backup.")
