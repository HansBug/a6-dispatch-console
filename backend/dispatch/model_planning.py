"""Compute procurement shares from a complete public A6 market and model-scoped real usage."""

import os
import time
from pathlib import Path

from dispatch.dispatch_config import is_public_model_id
from dispatch.portfolio.analysis import plan_detail
from dispatch.portfolio.incumbents import operating_bindings
from dispatch.portfolio.policy import planning_policy
from dispatch.portfolio.registry import key_for
from dispatch.portfolio.samples import read_samples
from dispatch.portfolio.source import Collector
from dispatch.procurement.planning import complete


def compute_model_plan(
    model,
    protocol,
    *,
    state_root=None,
    previous=None,
    ttl_seconds=900,
    exposure_desired=None,
    exposure_effective=None,
):
    def error(reason):
        return {"status": "error", "plan": None, "reason": reason, "evidence": {}}

    if not is_public_model_id(model):
        return error("invalid_model")
    if protocol not in ("responses", "chat", "messages"):
        return error("invalid_protocol")
    if type(ttl_seconds) is not int or not 1 <= ttl_seconds <= 259200:
        return error("invalid_market_ttl")
    spec = {
        "model": model,
        "display_name": model,
        "aliases": [],
        "protocol": protocol,
        "key": key_for(model),
        "ttl_seconds": ttl_seconds,
    }
    try:
        policy = planning_policy(model, protocol)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
        return error("invalid_planning_policy")
    root = Path(state_root or os.environ.get("A6_CONTROLLER_STATE_DIR", "/var/lib/a6/state"))
    collector = Collector(0.45, 3)
    try:
        snap = collector.collect(model)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError):
        return error("market_unavailable")
    try:
        now = time.time()
        if snap["items"]:
            if not complete(snap, model, now):
                return error("invalid_market_snapshot")
        elif (
            snap.get("model") != model
            or snap.get("scope") != "full_public_search"
            or type(snap.get("asof")) is not int
            or not -5 <= now - snap["asof"] <= 600
        ):
            return error("invalid_market_snapshot")
        if now >= snap["asof"] + ttl_seconds:
            return error("market_snapshot_expired")
        catalog = collector.catalog(model)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError):
        return error("invalid_market_snapshot")
    try:
        events = read_samples(root, model, protocol, snap["asof_end"], policy["local_window_hours"])
    except (OSError, ValueError, KeyError, TypeError):
        return error("telemetry_unavailable")
    try:
        incumbents = operating_bindings(root, model, protocol, exposure_desired, exposure_effective)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return error("binding_scope_unavailable")
    try:
        return plan_detail(spec, snap, policy, catalog, previous, events, incumbents)
    except (KeyError, TypeError, ValueError, RuntimeError, ArithmeticError):
        return error("solver_unavailable")
