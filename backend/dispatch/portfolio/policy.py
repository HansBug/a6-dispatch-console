"""Load the same operator procurement policy for scheduled and on-demand model plans."""

import math
import os
from pathlib import Path

from dispatch import optimize
from dispatch.portfolio.registry import read_document

BASE = Path(__file__).resolve().parents[1]


def planning_policy(model, protocol, config_path=None):
    config_path = config_path or os.environ.get("A6_MODEL_PLANNING_CONFIG")
    config = read_document(Path(config_path)) if config_path else {}
    if not isinstance(config, dict):
        raise ValueError("invalid portfolio configuration")
    settings_dir = Path(config_path).parent if config_path else BASE

    def override_file(variable, key):
        value = os.getenv(variable) or config.get(key)
        return read_document(settings_dir / value) if value else {}

    policy = {
        **read_document(BASE / "policy.json"),
        **read_document(BASE / "monitor" / "continuous-preferences.json"),
    }
    allowed = set(policy) | {"price_prior_receipts", "latency_value_usd_per_second"}
    matches = [
        r for r in config.get("models", []) if r.get("model") == model and r.get("protocol") == protocol
    ]
    if len(matches) > 1:
        raise ValueError("ambiguous model policy")
    for settings in (
        override_file("A6_MODEL_PLANNING_POLICY", "allocation_policy"),
        config.get("analysis_overrides", {}),
        override_file("A6_MODEL_PLANNING_PREFERENCES", "selector_preferences"),
        matches[0].get("analysis_overrides", {}) if matches else {},
    ):
        if not isinstance(settings, dict) or settings.keys() - allowed:
            raise ValueError("unknown planning setting")
        policy.update(settings)
        if (
            "latency_value_usd_per_second" in settings
            and "request_latency_value_usd_per_second" not in settings
        ):
            # Legacy selectors value waiting on the nominal million-token basket. Scale it to
            # one prior request when an operator has not supplied the per-request preference.
            if policy["input_million"] <= 0:
                raise ValueError("invalid workload size")
            policy["request_latency_value_usd_per_second"] = (
                settings["latency_value_usd_per_second"]
                * policy["workload_prior_input_tokens"]
                / (1e6 * policy["input_million"])
            )
    policy.update(model=model, protocol=protocol)
    policy.setdefault("price_prior_receipts", policy["local_prior_attempts"])
    for key, value in policy.items():
        if key in (
            "require_n_minus_one",
            "require_local_qualification",
            "continuity_first",
            "compare_selector_scenarios",
        ):
            if type(value) is not bool:
                raise ValueError("invalid planning switch")
        elif key in ("channel_capacity_per_hour", "tier_share_floors", "failure_domain_by_supplier"):
            if not isinstance(value, dict):
                raise ValueError("invalid planning constraint")
        elif key not in ("model", "protocol", "minimum_badge"):
            if type(value) not in (int, float) or not math.isfinite(value):
                raise ValueError("invalid planning number")
    if type(policy["max_accounts"]) is not int:
        raise ValueError("invalid account count")
    for cid, capacity in policy["channel_capacity_per_hour"].items():
        if (
            not cid.isascii()
            or not cid.isdecimal()
            or int(cid) <= 0
            or type(capacity) not in (int, float)
            or not math.isfinite(capacity)
        ):
            raise ValueError("invalid channel capacity constraint")
    domains = policy["failure_domain_by_supplier"]
    names = {}
    for sid, name in domains.items():
        if not sid.isascii() or not sid.isdecimal() or int(sid) <= 0 or not isinstance(name, str) or not name:
            raise ValueError("invalid failure domain")
        # Preserve membership and numeric domain aliases without exposing private host names.
        names[name] = min(names.get(name, int(sid)), int(sid))
    policy["failure_domain_by_supplier"] = {
        sid: name if name.isascii() and name.isdecimal() else f"D{names[name]}"
        for sid, name in domains.items()
    }
    optimize.validate(policy)
    return policy
