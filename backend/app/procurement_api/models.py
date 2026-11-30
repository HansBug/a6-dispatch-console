"""A plan attempt is immutable. The per-model rows schedule work and point to its results."""
from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base
from app.models import TIME


class PlanAttempt(Base):
    __tablename__ = "ws_procurement_attempts"
    id: Mapped[int] = mapped_column(sa.BigInteger, sa.Identity(), primary_key=True)
    model: Mapped[str] = mapped_column(sa.ForeignKey("ws_models.model"))
    catalog_revision: Mapped[int] = mapped_column(sa.BigInteger)
    status: Mapped[str] = mapped_column(sa.Text)
    calculated_at: Mapped[datetime] = mapped_column(TIME)
    reason: Mapped[str | None] = mapped_column(sa.Text)
    plan: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    evidence: Mapped[dict] = mapped_column(JSONB)
    __table_args__ = (
        sa.Index("ws_procurement_attempt_model", "model", id.desc()),
        sa.CheckConstraint("status IN ('ready','infeasible','error')"),
        sa.CheckConstraint("status <> 'ready' OR plan IS NOT NULL"),
    )


class ProcurementState(Base):
    __tablename__ = "ws_procurement_state"
    model: Mapped[str] = mapped_column(sa.ForeignKey("ws_models.model"), primary_key=True)
    catalog_revision: Mapped[int] = mapped_column(sa.BigInteger)
    status: Mapped[str] = mapped_column(sa.Text)
    next_run_at: Mapped[datetime | None] = mapped_column(TIME)
    lease_token: Mapped[UUID | None] = mapped_column(sa.Uuid)
    lease_until: Mapped[datetime | None] = mapped_column(TIME)
    failures: Mapped[int] = mapped_column(server_default="0")
    latest_id: Mapped[int | None] = mapped_column(sa.ForeignKey("ws_procurement_attempts.id"))
    last_success_id: Mapped[int | None] = mapped_column(sa.ForeignKey("ws_procurement_attempts.id"))
    __table_args__ = (
        sa.Index("ws_procurement_due", "next_run_at"),
        sa.CheckConstraint("status IN ('queued','running','ready','infeasible','error','paused')"),
        sa.CheckConstraint("(lease_until IS NULL) = (lease_token IS NULL)"),
    )


class Exposure(Base):
    __tablename__ = "ws_model_exposures"
    model: Mapped[str] = mapped_column(sa.ForeignKey("ws_models.model"), primary_key=True)
    desired: Mapped[bool]
    opening_attempted: Mapped[bool] = mapped_column(server_default=sa.false())
    effective: Mapped[bool | None]
    gate_enabled: Mapped[bool | None]
    version: Mapped[int] = mapped_column(sa.BigInteger, server_default="1")
    status: Mapped[str] = mapped_column(sa.Text)
    native_status: Mapped[str | None] = mapped_column(sa.Text)
    reason: Mapped[str | None] = mapped_column(sa.Text)
    group_id: Mapped[int | None] = mapped_column(sa.BigInteger)
    channel_id: Mapped[int | None] = mapped_column(sa.BigInteger)
    applied_plan_id: Mapped[int | None] = mapped_column(sa.ForeignKey("ws_procurement_attempts.id"))
    applied_revision: Mapped[str | None] = mapped_column(sa.Text)
    enrollment: Mapped[list] = mapped_column(JSONB, server_default=sa.text("'[]'::jsonb"))
    enrollment_plan_id: Mapped[int | None] = mapped_column(sa.ForeignKey("ws_procurement_attempts.id"))
    checkpoint_token: Mapped[UUID | None] = mapped_column(sa.Uuid)
    checked_at: Mapped[datetime | None] = mapped_column(TIME)
    next_run_at: Mapped[datetime | None] = mapped_column(TIME)
    lease_token: Mapped[UUID | None] = mapped_column(sa.Uuid)
    lease_until: Mapped[datetime | None] = mapped_column(TIME)
    failures: Mapped[int] = mapped_column(server_default="0")
    __table_args__ = (
        sa.Index("ws_exposure_due", "next_run_at"),
        sa.CheckConstraint("status IN ('off','pending','on','error')"),
        sa.CheckConstraint("(lease_until IS NULL) = (lease_token IS NULL)"),
    )
