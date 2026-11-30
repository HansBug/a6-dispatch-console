#!/usr/bin/env python3
"""Publish one verified multi-model A6/Sub2API ingress policy per polling cycle."""

import argparse
import contextlib
import fcntl
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path


UTC = timezone.utc
LIMIT = 16 * 1024 * 1024
ID_FIELDS = ("supplier_id", "channel_id", "listing_id")
DATE = re.compile(
    r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?(Z|[+-]\d{2}:\d{2})"
)
PUBLIC_ENV = {
    "A6_API_ORIGIN",
    "A6_MARKET_ORIGIN",
    "A6_INFERENCE_BASE_URL",
    "A6_ACTIVE_MODEL",
    "A6_GROUP_ID",
    "A6_CHANNEL_ID",
    "A6_HIGHS_THREADS",
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "TMPDIR",
    "VIRTUAL_ENV",
    "LD_LIBRARY_PATH",
    "PYTHONPATH",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "all_proxy",
}


def need(condition, message):
    if not condition:
        raise ValueError(message)


def now_utc():
    return datetime.now(UTC)


def stamp(value):
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def instant(value):
    match = DATE.fullmatch(value) if isinstance(value, str) else None
    need(match, "expected RFC3339 timestamp with timezone")
    head, fraction, offset = match.groups()
    micros = (fraction or "").ljust(6, "0")[:6]
    return datetime.fromisoformat(
        f"{head}.{micros}{offset.replace('Z', '+00:00')}"
    ).astimezone(UTC)


def unique_fields(pairs):
    result = {}
    for key, val in pairs:
        need(key not in result, f"duplicate JSON field {key!r}")
        result[key] = val
    return result


def decode_json(content):
    need(len(content) <= LIMIT, "JSON payload exceeds limit")
    return json.loads(content, object_pairs_hook=unique_fields)


def read_json(path):
    with Path(path).open("rb") as handle:
        return decode_json(handle.read(LIMIT + 1))


def positive_id(value, name):
    need(type(value) is int and value > 0, f"invalid {name}")
    return value


def ids(row):
    return tuple(positive_id(row.get(field), field) for field in ID_FIELDS)


def weight(value):
    need(
        type(value) in (float, int) and math.isfinite(value) and 0 <= value <= 1,
        "invalid weight",
    )
    return float(value)


def positive_rate(value):
    need(type(value) in (int, float) and math.isfinite(value) and value > 0,
         "expected a finite positive evidenced rate")
    return float(value)


def normalized(values):
    need(abs(math.fsum(values) - 1.0) <= 1e-6, "weights must sum to 1")


def seen_at(value, now):
    when = instant(value)
    need(when <= now + timedelta(seconds=5), "timestamp is in the future")
    return when


def as_object(value, label):
    need(isinstance(value, dict), f"{label} must be a JSON object")
    return value


def argv(value):
    need(
        isinstance(value, list)
        and value
        and all(isinstance(s, str) and s for s in value),
        "expected a nonempty array of command arguments",
    )
    return value


class Config:
    def __init__(self, path):
        path = Path(path).resolve()
        self.base = path.parent
        self.data = as_object(read_json(path), "config")
        self.output = self.path(self.data["policy_file"])
        self.models = as_object(self.data["models"], "models")
        need(self.models, "at least one configured model is required")
        for model, spec in self.models.items():
            need(isinstance(model, str) and model, "invalid model")
            as_object(spec, "model configuration")
            positive_id(spec.get("group_id"), "expected Sub2API group_id")
            need(
                spec.get("inventory") or spec.get("audit_command"),
                f"{model} needs an inventory or audit_command",
            )
        self.producer = argv(self.data["producer"])
        self.pins = self.path(self.data["pin_attestations"])
        self.telemetry = (
            self.path(self.data["telemetry"]) if self.data.get("telemetry") else None
        )
        self.health = (
            self.path(self.data["health_file"])
            if self.data.get("health_file")
            else None
        )
        need(self.health != self.output, "health and policy must be separate files")
        self.ttl = self.seconds("ttl_seconds", 1800)
        self.inventory_ttl = self.seconds("inventory_ttl_seconds", 1800)
        self.pin_ttl = self.seconds("pin_ttl_seconds", 604800)
        self.interval = self.seconds("interval_seconds", 300)
        self.timeout = self.seconds("timeout_seconds", 120)

    def path(self, value):
        need(isinstance(value, str) and value, "missing configured file path")
        return (self.base / value).resolve()

    def seconds(self, name, default):
        return positive_id(self.data.get(name, default), name)


def command(cfg, args, message=None, *, native=False):
    allowed = PUBLIC_ENV | (
        {"SUB2API_ADMIN_KEY", "SUB2API_ADMIN_TOKEN"} if native else set()
    )
    env = {key: val for key, val in os.environ.items() if key in allowed}
    try:
        result = subprocess.run(
            args,
            cwd=cfg.base,
            input=json.dumps(message or {}).encode(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=cfg.timeout,
            env=env,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise ValueError(
            f"configured {'audit' if native else 'producer'} command failed to run ({type(exc).__name__})"
        ) from None
    need(
        result.returncode == 0,
        f"configured {'audit' if native else 'producer'} command exited {result.returncode}",
    )
    return result.stdout


def get_inventory(cfg, model):
    spec = cfg.models[model]
    if spec.get("audit_command"):
        with tempfile.TemporaryDirectory(prefix="a6-readonly-audit-") as tmp:
            out = Path(tmp) / "inventory.json"
            audit_args = argv(spec["audit_command"])
            need(
                "{out}" in audit_args,
                "audit command must include {out} as a separate argument",
            )
            args = [str(out) if x == "{out}" else x for x in audit_args]
            command(cfg, args, native=True)
            return read_json(out)
    return read_json(cfg.path(spec["inventory"]))


def inventory_rows(cfg, model, raw, now):
    as_object(raw, "inventory")
    group = cfg.models[model]["group_id"]
    need(
        raw.get("version") == 1
        and raw.get("model") == model
        and raw.get("protocol") == "responses"
        and raw.get("group_id") == group,
        f"{model}: native inventory group/model mismatch",
    )
    expiry = seen_at(raw.get("verified_at"), now) + timedelta(seconds=cfg.inventory_ttl)
    need(expiry > now, f"{model}: native inventory has expired")
    need(isinstance(raw.get("accounts"), list), "inventory accounts must be an array")
    rows = {}
    accounts = set()
    for item in raw["accounts"]:
        sid, cid, lid = ids(as_object(item, "inventory account"))
        aid = positive_id(item.get("account_id"), "Sub2API account_id")
        need(
            sid not in rows and aid not in accounts,
            f"{model}: duplicate account/supplier in native inventory",
        )
        need(
            item.get("model") == model and item.get("alias", model) == model
            and type(item.get("schedulable")) is bool,
            f"{model}: invalid account model/schedulable",
        )
        accounts.add(aid)
        rows[sid] = {
            "model": model,
            "supplier_id": sid,
            "channel_id": cid,
            "listing_id": lid,
            "account_id": aid,
            "group_id": group,
            "schedulable": item["schedulable"],
        }
    return rows, expiry


def pin_key(model, row):
    return (
        model,
        *ids(row),
        positive_id(row.get("account_id"), "attested account_id"),
        positive_id(row.get("group_id"), "attested group_id"),
    )


def pin_evidence(cfg, now):
    manifest = as_object(read_json(cfg.pins), "pin attestations")
    need(
        manifest.get("version") == 1 and isinstance(manifest.get("bindings"), list),
        "invalid pin attestations",
    )
    verified = {}
    for pin in manifest["bindings"]:
        as_object(pin, "pin attestation")
        model = pin.get("model")
        need(isinstance(model, str) and model, "missing attested model")
        key = pin_key(model, pin)
        need(key not in verified, "duplicate pin attestation")
        need(
            isinstance(pin.get("evidence_ref"), str) and pin["evidence_ref"].strip(),
            "missing A6 evidence_ref",
        )
        expires = seen_at(pin.get("verified_at"), now) + timedelta(seconds=cfg.pin_ttl)
        token_id = (
            positive_id(pin["token_id"], "A6 token record ID")
            if pin.get("token_id") is not None
            else None
        )
        verified[key] = (expires, token_id)
    return verified


def eligible_inventory(cfg, now, inventories):
    verified = pin_evidence(cfg, now)
    eligible, deadlines = {}, {}
    for model, raw in inventories.items():
        rows, expiry = inventory_rows(cfg, model, raw, now)
        for sid, row in rows.items():
            pin_end, token_id = verified.get(pin_key(model, row), (None, None))
            if row["schedulable"] and pin_end and pin_end > now:
                if token_id is not None:
                    row["token_id"] = token_id
                eligible[(model, sid)] = row
                deadlines[(model, sid)] = min(expiry, pin_end)
    return eligible, deadlines


def validate_plan(plan, eligible, *, expected_protocol="responses"):
    as_object(plan, "model policy")
    model = plan.get("model")
    need(
        isinstance(model, str)
        and expected_protocol in ("responses", "chat", "messages")
        and plan.get("protocol") == expected_protocol
        and plan.get("feasible", True) is True,
        "expected a feasible policy for the requested protocol",
    )
    rows = plan.get("accounts")
    need(isinstance(rows, list) and rows, "policy needs at least one account")
    cap = weight(plan.get("merchant_cap", 1.0))
    need(cap > 0, "merchant cap must be positive")
    continuity = plan.get("continuity_first", False)
    need(type(continuity) is bool, "invalid continuity flag")
    metadata = {}
    if continuity:
        state = plan.get("continuity_state")
        normal = weight(plan.get("normal_merchant_cap"))
        demand = positive_rate(plan.get("usable_forecast_per_hour"))
        requested = positive_rate(plan.get("requested_forecast_per_hour", demand))
        need(state in ("protected", "degraded") and 0 < normal <= cap + 1e-8
             and demand <= requested + 1e-8, "inconsistent continuity policy")
        need(state != "protected" or cap <= normal + 1e-8, "protected mix exceeds normal concentration")
        metadata.update(continuity_first=True, continuity_state=state, normal_merchant_cap=normal,
                        usable_forecast_per_hour=demand, requested_forecast_per_hour=requested)
    pool = {}
    for item in rows:
        sid, cid, lid = ids(as_object(item, "policy account"))
        bound = eligible.get((model, sid))
        need(
            bound and ids(bound) == (sid, cid, lid) and bound.get("model") == model
            and item.get("model", model) == model and item.get("alias", model) == model,
            f"{model}: supplier {sid} binding is not eligible",
        )
        need(sid not in pool, "duplicate nominal supplier")
        portion = weight(item.get("share"))
        role = item.get("role")
        need(
            (role == "primary" and portion > 0) or (role == "standby" and portion == 0),
            "share and role disagree",
        )
        pool[sid] = {k: bound[k] for k in (*ID_FIELDS, "account_id", "model")}
        if "token_id" in bound:
            pool[sid]["token_id"] = bound["token_id"]
        domain = item.get("domain", str(sid))
        need(isinstance(domain, str) and domain, "invalid supplier failure domain")
        pool[sid]["domain"] = domain
        if continuity:
            pool[sid]["capacity_per_hour"] = positive_rate(item.get("capacity_per_hour"))
        if "price_micros" in item:
            quoted = as_object(item["price_micros"], "price_micros")
            fields = (
                "input_price_micros",
                "output_price_micros",
                "cache_read_price_micros",
                "cache_write_price_micros",
                "per_request_price_micros",
            )
            if all(type(quoted.get(k)) is int and quoted[k] >= 0 for k in fields):
                pool[sid]["price_micros"] = {k: quoted[k] for k in fields}
        pool[sid].update(share=portion, role=role)
    normalized(r["share"] for r in pool.values())
    failovers = {}
    suppliers = {str(sid) for sid in pool}
    for failed, scenario in as_object(plan.get("failovers"), "failovers").items():
        need(failed in suppliers, "unknown failed supplier")
        as_object(scenario, "failure scenario")
        need(scenario.get("feasible", True) is True, "infeasible failure scenario")
        raw_weights = as_object(scenario.get("weights"), "failover weights")
        good = {}
        for reserve, raw in raw_weights.items():
            need(reserve in suppliers, "unknown failover supplier")
            w = weight(raw)
            need(
                reserve != failed or w == 0,
                "positive failover weight on failed supplier",
            )
            if w:
                good[reserve] = w
        normalized(good.values())
        failure_domain = pool[int(failed)]["domain"]
        need(
            all(pool[int(s)]["domain"] != failure_domain for s in good),
            "failed domain has positive failover share",
        )
        failovers[failed] = {"weights": good, "domain": failure_domain}
        if continuity:
            scenario_cap = weight(scenario.get("merchant_cap"))
            scenario_rate = positive_rate(scenario.get("usable_forecast_per_hour"))
            need(normal <= scenario_cap + 1e-8 and scenario_rate <= demand + 1e-8,
                 "inconsistent outage demand or cap")
            need(state != "protected" or
                 (scenario_cap <= normal + 1e-8 and math.isclose(scenario_rate, demand, rel_tol=1e-8)),
                 "protected outage must cover normal demand and concentration")
            failovers[failed].update(merchant_cap=scenario_cap, usable_forecast_per_hour=scenario_rate)
    sole_domain = len({r["domain"] for r in pool.values()}) == 1
    need(
        (continuity and state == "degraded" and sole_domain)
        or all(str(s) in failovers for s, r in pool.items() if r["share"]),
        "missing N-1 scenario for primary supplier",
    )
    nominal = {str(s): r["share"] for s, r in pool.items()}
    by_case = [(nominal, cap, demand if continuity else None)]
    by_case.extend((s["weights"], s.get("merchant_cap", cap), s.get("usable_forecast_per_hour"))
                   for s in failovers.values())
    for case, case_cap, rate in by_case:
        domains = {}
        for sid, share in case.items():
            row = pool[int(sid)]
            domain = row["domain"]
            domains[domain] = domains.get(domain, 0.0) + share
            if continuity:
                need(share * rate <= row["capacity_per_hour"] + 1e-8 * max(1, rate),
                     "allocation exceeds binding capacity")
        need(
            max(domains.values()) <= case_cap + 1e-8,
            "risk concentration exceeds the configured cap",
        )
    if continuity:
        draining = {}
        raw_drains = plan.get("draining_accounts", [])
        need(isinstance(raw_drains, list), "draining accounts must be an array")
        for item in raw_drains:
            sid, cid, lid = ids(as_object(item, "draining account"))
            bound = eligible.get((model, sid))
            need(bound and ids(bound) == (sid, cid, lid) and bound["model"] == model
                 and item.get("model", model) == model and item.get("account_id", bound["account_id"]) == bound["account_id"]
                 and sid not in pool and sid not in draining, "invalid draining account binding")
            draining[sid] = {k: bound[k] for k in (*ID_FIELDS, "account_id", "model", "token_id") if k in bound}
        metadata["draining_accounts"] = [draining[s] for s in sorted(draining)]
    return {
        **metadata,
        "model": model,
        "protocol": expected_protocol,
        "merchant_cap": cap,
        "accounts": [pool[s] for s in sorted(pool)],
        "failovers": failovers,
    }


def revision(models):
    canonical = json.dumps(
        models,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode()
    return hashlib.sha256(canonical).hexdigest()[:16]


def last_good(cfg, now):
    try:
        active = as_object(read_json(cfg.output), "active policy")
        need(
            active.get("version") == 1
            and isinstance(active["models"], dict)
            and active["revision"] == revision(active["models"]),
            "bad active policy",
        )
        observed, expires = (
            instant(active["observed_at"]),
            instant(active["expires_at"]),
        )
        need(observed < expires, "invalid active policy window")
        return {
            "state": "serving" if now < expires else "expired",
            "observed_at": active["observed_at"],
            "expires_at": active["expires_at"],
            "revision": active["revision"],
            **({"previous_revision": active["previous_revision"]} if "previous_revision" in active else {}),
        }
    except FileNotFoundError:
        return {"state": "missing"}
    except (OSError, TypeError, KeyError, ValueError, OverflowError):
        return {"state": "invalid"}


@contextlib.contextmanager
def writer_lock(outfile):
    outfile.parent.mkdir(parents=True, exist_ok=True)
    with outfile.with_name(outfile.name + ".lock").open("a+b") as guard:
        try:
            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("another local writer is active") from None
        yield


def atomic_json(path, value):
    data = (
        json.dumps(value, sort_keys=True, indent=2, allow_nan=False) + "\n"
    ).encode()
    fd, tmp = tempfile.mkstemp(prefix="." + path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(tmp).unlink(missing_ok=True)


def current_policy(cfg, now):
    doc = as_object(read_json(cfg.output), "current policy")
    need(
        doc.get("version") == 1
        and set(doc["models"]) == set(cfg.models)
        and revision(doc["models"]) == doc.get("revision"),
        "invalid current policy revision or models",
    )
    need(
        instant(doc["observed_at"]) <= now + timedelta(seconds=5)
        and instant(doc["expires_at"]) > now,
        "current policy has expired or is future-dated",
    )
    return doc


def publish_health(cfg, doc, active_revision, now):
    previous = None
    if cfg.health.exists():
        try:
            prior = read_json(cfg.health)
            choices = (prior, prior.get("previous") or {})
            for option in choices:
                if (
                    option.get("policy_revision") == active_revision
                    and active_revision != doc["policy_revision"]
                    and instant(option["expires_at"]) > now
                ):
                    previous = {k: v for k, v in option.items() if k != "previous"}
                    break
            if (
                prior.get("policy_revision") == doc["policy_revision"]
                and instant(prior["expires_at"]) > now
                and instant(prior["observed_at"]) > instant(doc["observed_at"])
            ):
                return
        except (AttributeError, KeyError, ValueError, OSError, TypeError):
            pass  # A verified replacement also repairs a corrupt local health file.
    if previous:
        doc = dict(doc, previous=previous)
    cfg.health.parent.mkdir(parents=True, exist_ok=True)
    atomic_json(cfg.health, doc)


def observe_health(cfg, publish=False, clock=now_utc):
    from dispatch.health_feed import make_health

    need(cfg.health, "health_file is not configured")
    policy = current_policy(cfg, clock())
    inventories = {model: get_inventory(cfg, model) for model in cfg.models}
    now = clock()
    eligible, _ = eligible_inventory(cfg, now, inventories)
    health = make_health(cfg, policy, inventories, eligible, now)
    if publish:
        with writer_lock(cfg.output):
            now = clock()
            active = current_policy(cfg, now)
            need(
                active["revision"] == policy["revision"],
                "active revision changed during health collection; retry",
            )
            need(instant(health["expires_at"]) > now, "health expired before publish")
            publish_health(cfg, health, active["revision"], now)
    return {
        "status": "health-published" if publish else "health-dry-run",
        "revision": policy["revision"],
        "expires_at": health["expires_at"],
        "models": health["models"],
        "edge_coverage": health["edge_coverage"],
    }


def reconcile(cfg, publish=False, producer=None, clock=now_utc):
    raw_inventories = {model: get_inventory(cfg, model) for model in cfg.models}
    now = clock()
    eligible, _ = eligible_inventory(cfg, now, raw_inventories)
    telemetry = {"source": "none"}
    if cfg.telemetry:
        need(cfg.telemetry.is_file(), "configured telemetry file is missing")
        telemetry = {"source": "edge_jsonl", "path": str(cfg.telemetry)}
    try:
        starting_policy = current_policy(cfg, now)
        previous_models = starting_policy["models"]
        starting_revision = starting_policy["revision"]
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        previous_models = {}
        starting_revision = last_good(cfg, now).get("revision")
    message = {
        "now": stamp(now),
        "inventory": list(eligible.values()),
        "telemetry": telemetry,
        "previous_models": previous_models,
    }
    if producer:
        result = producer(message)
    else:
        args = [
            str(cfg.telemetry) if x == "{telemetry}" and cfg.telemetry else x
            for x in cfg.producer
        ]
        result = decode_json(command(cfg, args, message))
    as_object(result, "producer result")
    need(result.get("feasible", True) is True, "producer found no feasible rollout")
    now = clock()
    if cfg.health:
        # A slow public fetch or solver must not exhaust the short native health lease.
        health_ttl = cfg.seconds("health_ttl_seconds", 60)
        for model, raw in raw_inventories.items():
            if (
                cfg.models[model].get("audit_command")
                and (now - instant(raw["verified_at"])).total_seconds() > health_ttl / 2
            ):
                raw_inventories[model] = get_inventory(cfg, model)
    now = clock()
    eligible, deadlines = eligible_inventory(cfg, now, raw_inventories)
    observed = seen_at(result.get("observed_at"), now)
    expires = min(observed, now) + timedelta(seconds=cfg.ttl)
    need(expires > now, "public observation has expired")
    plans = result.get("policies")
    if plans is None and isinstance(result.get("models"), dict):
        plans = list(result["models"].values())
        need(
            all(
                k == as_object(v, "policy value").get("model")
                for k, v in result["models"].items()
            ),
            "mismatched model key",
        )
    need(isinstance(plans, list), "producer must emit policies")
    models = {}
    for plan in plans:
        # A closed, dated solver result can establish that the current workload is
        # unsafe. Publish a per-model stop; keep the lease only for observation errors.
        if (
            isinstance(plan, dict)
            and plan.get("schema") == 1
            and plan.get("feasible") is False
            and plan.get("accounts") == []
            and plan.get("failovers") == {}
            and plan.get("protocol") == "responses"
            and isinstance(plan.get("reason"), str)
            and plan["reason"]
            and type(plan.get("asof")) is int
            and abs(plan["asof"] - observed.timestamp()) < 1
        ):
            verified = {
                "model": plan.get("model"),
                "protocol": "responses",
                "feasible": False,
                "reason": "no_feasible_allocation",
                "accounts": [],
                "failovers": {},
            }
            if plan.get("continuity_first") is True:
                demand = plan.get("requested_forecast_per_hour")
                need(type(demand) in (int, float) and math.isfinite(demand) and demand >= 0
                     and type(plan.get("usable_forecast_per_hour")) in (int, float)
                     and plan["usable_forecast_per_hour"] == 0, "invalid continuous stop rate")
                reason = "no_tradeable_capacity" if demand else "zero_requested_demand"
                need(plan["reason"] == reason, "invalid continuous stop reason")
                verified.update(continuity_first=True, requested_forecast_per_hour=demand,
                                usable_forecast_per_hour=0, reason=reason)
        else:
            verified = validate_plan(plan, eligible)
        model = verified["model"]
        need(
            model not in models and model in cfg.models, "unexpected or duplicate model"
        )
        models[model] = verified
        leased = [*verified["accounts"], *verified.get("draining_accounts", [])]
        if leased:
            expires = min(
                expires,
                *(deadlines[model, r["supplier_id"]] for r in leased),
            )
    need(set(models) == set(cfg.models), "producer omitted a configured model")
    need(
        expires > now, "native inventory or pin evidence expired during reconciliation"
    )
    policy = {
        "version": 1,
        "observed_at": stamp(observed),
        "expires_at": stamp(expires),
        "revision": revision(models),
        "models": models,
    }
    health = None
    if cfg.health:
        from dispatch.health_feed import make_health

        health = make_health(cfg, policy, raw_inventories, eligible, now)
    # Network and solver work run outside the lock so the independent health worker keeps ticking.
    with writer_lock(cfg.output) if publish else contextlib.nullcontext():
        now = clock()
        need(expires > now, "evidence expired before publication")
        current = last_good(cfg, now)
        if current.get("revision") and any(m.get("continuity_first") for m in models.values()):
            predecessor = (current.get("previous_revision") if current["revision"] == policy["revision"]
                           else current["revision"])
            if predecessor:
                policy["previous_revision"] = predecessor
        if "observed_at" in current:
            prior_time = instant(current["observed_at"])
            need(
                observed >= prior_time,
                "new source snapshot is older than active policy",
            )
            if observed == prior_time and current["revision"] != policy["revision"]:
                old_models = read_json(cfg.output)["models"]
                need(
                    all(
                        models[m] == old_models[m] or models[m].get("feasible") is False
                        or models[m].get("continuity_first") is True
                        for m in models
                    ),
                    "conflicting revisions for the same source observation",
                )
                if any(models[m] != old_models[m] and models[m].get("continuity_first") for m in models):
                    need(starting_revision == current["revision"], "continuity predecessor changed during solve")
        unchanged = all(
            current.get(k) == policy[k]
            for k in ("revision", "observed_at", "expires_at")
        )
        status = "unchanged" if unchanged else "published"
        if not publish:
            status = "dry-run"
        else:
            if health:
                need(
                    instant(health["expires_at"]) > now,
                    "health expired before publication",
                )
                publish_health(cfg, health, current.get("revision"), now)
            if not unchanged:
                atomic_json(cfg.output, policy)
    return {
        "status": status,
        "revision": policy["revision"],
        "observed_at": policy["observed_at"],
        "expires_at": policy["expires_at"],
        "telemetry": telemetry["source"],
        "eligible_count": len(eligible),
        "models": {k: len(v["accounts"]) for k, v in models.items()},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    parser.add_argument(
        "--watch", action="store_true", help="poll repeatedly; one cycle is the default"
    )
    parser.add_argument(
        "--health-only",
        action="store_true",
        help="refresh incidents against the live revision",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--publish",
        action="store_true",
        help="atomically replace the live policy after all checks",
    )
    mode.add_argument(
        "--dry-run", action="store_true", help="perform read-only validation (default)"
    )
    args = parser.parse_args()
    try:
        cfg = Config(args.config)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(2, f"invalid config: {exc}\n")
    while True:
        try:
            action = observe_health if args.health_only else reconcile
            report = action(cfg, publish=args.publish)
            rc = 0
        except (OSError, ValueError, KeyError, TypeError, OverflowError) as exc:
            report = {
                "status": "rejected",
                "reason": str(exc),
                "last_good": last_good(cfg, now_utc()),
            }
            rc = 1
        print(json.dumps(report, ensure_ascii=False), flush=True)
        if not args.watch:
            return rc
        interval = (
            cfg.seconds("health_interval_seconds", 15)
            if args.health_only
            else cfg.interval
        )
        time.sleep(interval)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
