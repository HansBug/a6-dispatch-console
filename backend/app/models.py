"""ORM mappings for workspace identities, catalog revisions and merchant colors."""

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base

TIME = sa.DateTime(timezone=True)
NAME = sa.Text(collation="C")


class User(Base):
    __tablename__ = "ws_users"
    id: Mapped[int] = mapped_column(sa.BigInteger, sa.Identity(always=True), primary_key=True)
    username: Mapped[str] = mapped_column(sa.String(48, collation="C"), unique=True)
    password_hash: Mapped[str] = mapped_column(sa.Text)
    role: Mapped[str] = mapped_column(sa.Text)
    active: Mapped[bool] = mapped_column(server_default=sa.true())
    created_at: Mapped[datetime] = mapped_column(TIME, server_default=sa.func.now())
    updated_at: Mapped[datetime] = mapped_column(TIME, server_default=sa.func.now())


class BrowserSession(Base):
    __tablename__ = "ws_sessions"
    token_hash: Mapped[bytes] = mapped_column(sa.LargeBinary, primary_key=True)
    user_id: Mapped[int] = mapped_column(sa.ForeignKey("ws_users.id", ondelete="CASCADE"))
    expires_at: Mapped[datetime] = mapped_column(TIME)
    created_at: Mapped[datetime] = mapped_column(TIME, server_default=sa.func.now())
    __table_args__ = (sa.Index("ws_sessions_user", "user_id"), sa.Index("ws_sessions_expiry", "expires_at"))


class LoginLimit(Base):
    __tablename__ = "ws_login_limits"
    bucket: Mapped[str] = mapped_column(sa.String(12), primary_key=True)
    attempts: Mapped[int] = mapped_column()
    expires_at: Mapped[datetime] = mapped_column(TIME)


class Audit(Base):
    __tablename__ = "ws_audit"
    id: Mapped[int] = mapped_column(sa.BigInteger, sa.Identity(always=True), primary_key=True)
    at: Mapped[datetime] = mapped_column(TIME, server_default=sa.func.now())
    actor_id: Mapped[int | None] = mapped_column(sa.ForeignKey("ws_users.id"))
    action: Mapped[str] = mapped_column(sa.String(48))
    subject: Mapped[str | None] = mapped_column(sa.String(96))
    __table_args__ = (sa.Index("ws_audit_recent", at.desc()),)


class Catalog(Base):
    __tablename__ = "ws_catalog"
    singleton: Mapped[bool] = mapped_column(primary_key=True)
    revision: Mapped[int] = mapped_column(sa.BigInteger)
    color_revision: Mapped[int] = mapped_column(sa.BigInteger)
    identity_initialized: Mapped[bool] = mapped_column(server_default=sa.false())


class Vendor(Base):
    __tablename__ = "ws_vendors"
    key: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    label: Mapped[str] = mapped_column(sa.Text)
    color: Mapped[str] = mapped_column(sa.Text)


class NativeBinding(Base):
    """Original install-time binding retained for compatible observer projections."""

    __tablename__ = "ws_native_binding"
    singleton: Mapped[bool] = mapped_column(primary_key=True)
    model: Mapped[str] = mapped_column(NAME)
    protocol: Mapped[str] = mapped_column(sa.Text)
    vendor: Mapped[str] = mapped_column(sa.ForeignKey("ws_vendors.key"))
    group_id: Mapped[int] = mapped_column(sa.BigInteger)
    channel_id: Mapped[int] = mapped_column(sa.BigInteger)
    __table_args__ = (sa.UniqueConstraint("model", "protocol", "vendor", "group_id", "channel_id"),)


class CatalogModel(Base):
    __tablename__ = "ws_models"
    model: Mapped[str] = mapped_column(NAME, primary_key=True)
    display_name: Mapped[str] = mapped_column(sa.Text)
    protocol: Mapped[str] = mapped_column(sa.Text)
    enabled: Mapped[bool] = mapped_column(server_default=sa.true())
    vendor: Mapped[str] = mapped_column(sa.ForeignKey("ws_vendors.key"))
    aliases: Mapped[list[str]] = mapped_column(ARRAY(sa.Text), server_default="{}")
    interval_seconds: Mapped[int] = mapped_column(server_default="300")
    ttl_seconds: Mapped[int] = mapped_column(server_default="900")
    official_url: Mapped[str | None] = mapped_column(sa.Text)
    group_id: Mapped[int | None] = mapped_column(sa.BigInteger)
    channel_id: Mapped[int | None] = mapped_column(sa.BigInteger)
    verification: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    revision: Mapped[int] = mapped_column(sa.BigInteger)
    archived_at: Mapped[datetime | None] = mapped_column(TIME)
    created_at: Mapped[datetime] = mapped_column(TIME, server_default=sa.func.clock_timestamp())
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["model", "protocol", "vendor", "group_id", "channel_id"],
            [
                "ws_native_binding.model",
                "ws_native_binding.protocol",
                "ws_native_binding.vendor",
                "ws_native_binding.group_id",
                "ws_native_binding.channel_id",
            ],
        ),
    )


class ModelName(Base):
    __tablename__ = "ws_model_names"
    name: Mapped[str] = mapped_column(NAME, primary_key=True)
    model: Mapped[str] = mapped_column(sa.ForeignKey("ws_models.model"))


class ModelHistory(Base):
    __tablename__ = "ws_model_history"
    revision: Mapped[int] = mapped_column(sa.BigInteger, primary_key=True)
    model: Mapped[str] = mapped_column(sa.ForeignKey("ws_models.model"), primary_key=True)
    changed_at: Mapped[datetime] = mapped_column(TIME, server_default=sa.func.clock_timestamp())
    snapshot: Mapped[dict] = mapped_column(JSONB)


class ColorSource(Base):
    __tablename__ = "ws_color_sources"
    model: Mapped[str] = mapped_column(sa.ForeignKey("ws_models.model"), primary_key=True)
    source: Mapped[str] = mapped_column(sa.Text)
    observed_at: Mapped[datetime] = mapped_column(TIME)
    expires_at: Mapped[datetime] = mapped_column(TIME)
    as_of: Mapped[datetime] = mapped_column(TIME)
    supplier_ids: Mapped[list[int]] = mapped_column(ARRAY(sa.BigInteger))


class MerchantColor(Base):
    __tablename__ = "ws_merchant_colors"
    supplier_id: Mapped[int] = mapped_column(sa.BigInteger, primary_key=True, autoincrement=False)
    color: Mapped[str] = mapped_column(sa.Text)
    selected: Mapped[bool] = mapped_column(server_default=sa.false())
    color_origin: Mapped[str] = mapped_column(sa.Text, server_default="legacy_unknown")
    color_palette_version: Mapped[int] = mapped_column(sa.SmallInteger, server_default="0")
    __table_args__ = (
        sa.UniqueConstraint("color", name="ws_merchant_color_unique", deferrable=True, initially="DEFERRED"),
    )
