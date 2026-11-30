"""Seed the durable planning queue and the independent native publication intent."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0003_procurement"
down_revision = "0002_catalog"
branch_labels = None
depends_on = None


def upgrade():
    name = sa.Text(collation="C")
    timestamp = sa.DateTime(timezone=True)
    op.create_table("ws_procurement_attempts",
        sa.Column("id", sa.BigInteger, sa.Identity(), primary_key=True),
        sa.Column("model", name, sa.ForeignKey("ws_models.model"), nullable=False),
        sa.Column("catalog_revision", sa.BigInteger, nullable=False),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("calculated_at", timestamp, nullable=False),
        sa.Column("reason", sa.Text),
        sa.Column("plan", JSONB),
        sa.Column("evidence", JSONB, nullable=False),
        sa.CheckConstraint("status IN ('ready','infeasible','error')"),
        sa.CheckConstraint("status <> 'ready' OR plan IS NOT NULL"))
    op.create_index("ws_procurement_attempt_model", "ws_procurement_attempts", ["model", sa.text("id DESC")])
    op.create_table("ws_procurement_state",
        sa.Column("model", name, sa.ForeignKey("ws_models.model"), primary_key=True),
        sa.Column("catalog_revision", sa.BigInteger, nullable=False),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("next_run_at", timestamp),
        sa.Column("lease_token", sa.Uuid),
        sa.Column("lease_until", timestamp),
        sa.Column("failures", sa.Integer, server_default="0", nullable=False),
        sa.Column("latest_id", sa.BigInteger, sa.ForeignKey("ws_procurement_attempts.id")),
        sa.Column("last_success_id", sa.BigInteger, sa.ForeignKey("ws_procurement_attempts.id")),
        sa.CheckConstraint("status IN ('queued','running','ready','infeasible','error','paused')"),
        sa.CheckConstraint("(lease_until IS NULL) = (lease_token IS NULL)"))
    op.create_index("ws_procurement_due", "ws_procurement_state", ["next_run_at"])
    op.create_table("ws_model_exposures",
        sa.Column("model", name, sa.ForeignKey("ws_models.model"), primary_key=True),
        sa.Column("desired", sa.Boolean, nullable=False),
        sa.Column("effective", sa.Boolean),
        sa.Column("version", sa.BigInteger, server_default="1", nullable=False),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("native_status", sa.Text),
        sa.Column("reason", sa.Text),
        sa.Column("group_id", sa.BigInteger),
        sa.Column("channel_id", sa.BigInteger),
        sa.Column("applied_plan_id", sa.BigInteger, sa.ForeignKey("ws_procurement_attempts.id")),
        sa.Column("applied_revision", sa.Text),
        sa.Column("checked_at", timestamp),
        sa.Column("next_run_at", timestamp),
        sa.Column("lease_token", sa.Uuid),
        sa.Column("lease_until", timestamp),
        sa.Column("failures", sa.Integer, server_default="0", nullable=False),
        sa.CheckConstraint("status IN ('off','pending','on','error')"),
        sa.CheckConstraint("(lease_until IS NULL) = (lease_token IS NULL)"))
    op.create_index("ws_exposure_due", "ws_model_exposures", ["next_run_at"])
    op.execute("""INSERT INTO ws_procurement_state(model,catalog_revision,status,next_run_at)
        SELECT model,revision,CASE WHEN enabled AND archived_at IS NULL THEN 'queued' ELSE 'paused' END,
               CASE WHEN enabled AND archived_at IS NULL THEN now() END FROM ws_models""")
    op.execute("""INSERT INTO ws_model_exposures(model,desired,status,group_id,channel_id,next_run_at)
        SELECT m.model,b.model IS NOT NULL,CASE WHEN b.model IS NOT NULL THEN 'pending' ELSE 'off' END,
               b.group_id,b.channel_id,CASE WHEN b.model IS NOT NULL THEN now() END
        FROM ws_models AS m LEFT JOIN ws_native_binding AS b ON b.model=m.model""")


def downgrade():
    raise RuntimeError("Downgrade would discard procurement history. Restore a matching backup.")
