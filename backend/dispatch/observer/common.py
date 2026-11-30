"""Bounded, typed readers for public observer snapshots."""

import http.client
import math
import os
import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation

from dispatch import billing_join, native_pool, reconcile
from dispatch.dispatch_config import ACTIVE_MODEL as MODEL, CHANNEL_ID as CHANNEL, GROUP_ID as GROUP



@dataclass(frozen=True)
class NativePool:
    model: str
    protocol: str
    group_id: int
    channel_id: int

    def __post_init__(self):
        native_pool.model_name(self.model)
        if self.protocol not in ("responses", "chat", "messages") or any(type(i) is not int or i <= 0 for i in (self.group_id, self.channel_id)):
            raise ValueError("invalid dedicated native pool")


PILOT = NativePool(MODEL, "responses", GROUP, CHANNEL)
BINDING = ("supplier_id", "channel_id", "listing_id", "account_id")
TERMINALS = ("completed", "failed", "incomplete", "cancelled", "canceled", "error", "response.error",
             "response.completed", "response.done", "response.failed", "response.incomplete", "response.cancelled", "response.canceled")
BROKER_ORIGIN = os.getenv("WORKSPACE_BROKER_URL", "http://127.0.0.1:" + os.getenv("A6_READ_BROKER_PORT", "8002"))
MAX_DOCUMENT = 1 << 20
MAX_LEDGER = 12 << 20
MAX_JOURNAL = 1 << 20
MAX_LINE = 512 << 10
MAX_RECORDS = 100_000
UTC = reconcile.UTC
DATA_ERRORS = (
    OSError,
    ValueError,
    TypeError,
    KeyError,
    IndexError,
    AttributeError,
    ArithmeticError,
    RecursionError,
    http.client.HTTPException,
)
EXCLUSIONS = frozenset(
    (
        "unavailable_or_identity",
        "protocol_unverified",
        "cooldown_or_open",
        "not_provisioned",
        "badge_below_floor",
        "unsupported_price",
        "market_ttft_missing_or_slow",
        "last_success_stale",
        "thin_or_missing_window",
        "billing_attribution_conflict",
        "a6_funding_depleted",
        "a6_route_unavailable",
        "no_evidenced_capacity",
        "procurement_quiesce",
        "no_local_slo_evidence",
        "local_deadline_or_completion_below_floor",
    )
)
OUTCOMES = frozenset(
    (
        "success",
        "response_failed",
        "incomplete",
        "upstream_abort",
        "upstream_error",
        "transport_error",
        "client_abort",
    )
)
BILLING_STATUS = (
    frozenset(
        (
            "verified",
            "duplicate_edge",
            "edge_id_missing",
            "edge_id_conflict",
            "native_request_reused",
            "native_client_id_missing",
            "native_read_unavailable",
            "native_usage_missing",
            "native_usage_ambiguous",
            "native_account_unknown",
            "a6_request_id_missing",
            "binding_identity_missing",
            "token_binding_invalid",
            "token_binding_missing",
            "token_binding_conflict",
            "a6_read_unavailable",
            "a6_log_missing",
            "a6_token_unmatched",
            "a6_consumption_missing",
            "a6_error_only",
            "a6_ambiguous",
            "a6_settlement_unconfirmed",
            "channel_unknown",
            "fallback_unknown",
            "a6_request_reused",
        )
    )
    | billing_join.KNOWN_MISMATCH
)
SETTLED = ("incremental", "exported_detail")
STAGES = (
    "native_inventory",
    "a6_pins",
    "native_usage",
    "a6_billing",
    "native_ops",
    "telemetry",
    "a6_public_market",
    "buyer_prices",
    "market_bid_journal",
    "native_prepublication_audit",
    "health_inputs",
    "native_health_errors",
    "native_health_publication",
    "native_quota_publication",
    "procurement",
    "publish_policy",
    "native_publication",
)


def require(condition):
    if not condition:
        raise ValueError("invalid observation")


def integer(value, minimum=0):
    return value if type(value) is int and minimum <= value <= 2**53 - 1 else None


def number(value):
    if type(value) not in (int, float) or not 0 <= value <= 1e17 or not math.isfinite(value):
        return None
    return value


def money(value):
    if type(value) not in (int, float, str) or len(str(value)) > 40:
        return None
    try:
        d = Decimal(str(value))
        return d if d.is_finite() and 0 <= d <= 1e14 and d.as_tuple().exponent >= -24 else None
    except (ValueError, InvalidOperation):
        return None


def enum(value, choices, default=None):
    return value if isinstance(value, str) and value in choices else default


def instant(value):
    try:
        if type(value) is int:
            return datetime.fromtimestamp(value, UTC)
        return reconcile.instant(value)
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def stamp(value):
    if not isinstance(value, datetime):
        value = instant(value)
    return reconcile.stamp(value) if value is not None else None


def rev(value):
    return value if isinstance(value, str) and re.fullmatch("[0-9a-f]{16}", value) else None


def availability(status, as_of=None):
    return {"ok": status == "ok", "status": status, "as_of": stamp(as_of)}


def document(path):
    try:
        with path.open("rb") as f:
            raw = f.read(MAX_DOCUMENT + 1)
        require(len(raw) <= MAX_DOCUMENT)
        data = reconcile.decode_json(raw)
        require(isinstance(data, dict))
        return data
    except DATA_ERRORS:
        return {}


def journal(path, limit):
    """Read only a bounded tail of complete JSON lines and report any incompleteness."""
    try:
        with path.open("rb") as f:
            size = f.seek(0, 2)
            offset = max(0, size - limit)
            f.seek(max(0, offset - 1))
            buf = f.read(limit + 1)
        if offset:
            _, _, buf = buf.partition(b"\n")
        lines = buf.split(b"\n")
        fragment = lines.pop()
        partial = bool(offset or fragment)
        if len(lines) > MAX_RECORDS:
            lines, partial = lines[-MAX_RECORDS:], True
        rows = []
        for line in lines:
            if not line:
                continue
            try:
                require(len(line) <= MAX_LINE)
                obj = reconcile.decode_json(line)
                require(isinstance(obj, dict))
                rows.append(obj)
            except DATA_ERRORS:
                partial = True
        return rows, "partial" if partial else "ok"
    except FileNotFoundError:
        return [], "missing"
    except DATA_ERRORS:
        return [], "unavailable"
