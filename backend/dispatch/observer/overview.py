"""Assemble the observed routing, usage and provenance for a dedicated model pool."""

import os
from functools import lru_cache
from datetime import datetime
from pathlib import Path

from dispatch.broker.scope import model_hash, read_scopes

from .common import (
    BINDING,
    DATA_ERRORS,
    PILOT,
    NativePool,
    UTC,
    availability,
    document,
    instant,
    integer,
    require,
    stamp,
)
from .native import (
    history_view,
    inventory_scope,
    native_snapshot,
    routing_view,
    score_view,
)
from .usage import (
    activity,
    telemetry_view,
)
from .operations import (
    budget_view,
    pressure_view,
    procurement_view,
)


class Overview:
    def __init__(self, state, read_native, pool=PILOT, additional_pools=(), workspace=None, *, read_factory=None,
                 catalog=None, ledger_state=None, legacy_root=None):
        from dispatch.observer.workspace import Catalog

        self.pool = pool
        self.state = Path(state)
        self.ledger_state = self.state if ledger_state is None else ledger_state
        self.native_pools = {pool.model: self}
        for app in additional_pools:
            require(all(app.pool.model != other.pool.model and app.pool.group_id != other.pool.group_id and
                        app.pool.channel_id != other.pool.channel_id and app.state.resolve() != other.state.resolve()
                        for other in self.native_pools.values()))
            self.native_pools[app.pool.model] = app
        self.read_native = read_native
        self.read_factory = lru_cache(maxsize=64)(read_factory) if read_factory else None
        self.legacy_root = pool == PILOT if legacy_root is None else legacy_root
        config = Path(workspace)/'models.json' if workspace is not None else Path(
            os.getenv('WORKSPACE_CONFIG_PATH', self.state/'workspace-config/models.json'))
        require(config.name=='models.json')
        self.catalog = catalog if catalog is not None else Catalog(config, self.native_pools)
        for child in self.native_pools.values():
            child.catalog = self.catalog

    def scoped_bindings(self):
        directory = Path(os.getenv("A6_EXPOSURE_STATE_DIR", self.state / "procurement-scopes"))
        return directory, read_scopes(self.state, directory)

    def bound_pool(self, entry, scopes=None):
        """Resolve the publisher's verified binding and the monitor's exact-model ledger."""
        model, protocol = entry["model"], entry["protocol"]
        digest = model_hash(model)
        directory, current = scopes if scopes is not None else self.scoped_bindings()
        record = current.get(model)
        if record:
            observed = instant(record.verified_at)
            if record.protocol != protocol or (observed and observed > datetime.now(UTC)):
                return None
            group, channel = record.group_id, record.channel_id
        elif (directory / (digest + ".json")).is_symlink() or (directory / (digest + ".json")).exists():
            # The broker rejects invalid readbacks and collisions, even if older IDs were configured.
            return None
        else:
            exposure = entry.get("exposure") or {}
            group, channel = exposure.get("group_id"), exposure.get("channel_id")
            if group is None and channel is None:
                group, channel = entry["group_id"], entry["channel_id"]
        if not integer(group, 1) or not integer(channel, 1):
            return None
        pool = NativePool(model, protocol, group, channel)
        ledger = self.state / "models" / digest[:24]
        if ledger.resolve() != ledger.absolute():
            return None
        configured = self.native_pools.get(model)
        if configured and pool == configured.pool:
            if not ledger.exists():
                return configured
            controller = configured.state
            reader = configured.read_native
        else:
            controller = ledger
            reader = self.read_factory(pool) if self.read_factory else None
        return Overview(controller, reader, pool, catalog=self.catalog, ledger_state=ledger, legacy_root=False)

    def primary_pool(self):
        entries, _ = self.catalog.models()
        entry = entries.get(self.pool.model)
        if entry is None:
            from .portfolio import UnknownModel
            raise UnknownModel()
        bound = self.bound_pool(entry)
        require(bound is not None)
        return bound, entry

    def primary_insights(self, hours, overview):
        bound, _ = self.primary_pool()
        require(all(overview.get(k) == getattr(bound.pool, k) for k in ("model", "protocol", "group_id", "channel_id")))
        return bound.insights(hours, overview)

    def insights(self, hours, overview=None):
        from dispatch.observer.insights import build_insights

        return build_insights(self.state, self.overview(hours) if overview is None else overview, ledger_state=self.ledger_state)

    def models(self, hours, primary=None):
        from dispatch.observer import portfolio

        return portfolio.models(self, hours, primary)

    def model(self, name, hours, primary=None):
        from dispatch.observer import portfolio

        return portfolio.model(self, name, hours, primary)

    def overview(self, hours, *, interval=None):
        require(hours in (1, 6, 24))
        now = datetime.now(UTC)
        sources = {}
        inv = document(self.ledger_state / "inventory.json")
        try:
            scope = inventory_scope(inv, self.pool)
            sources["inventory"] = availability("ok", inv.get("verified_at"))
        except DATA_ERRORS:
            scope = {}
            sources["inventory"] = availability("unavailable")
        inventory = scope
        scope, snapshot, counters, sources["native"] = native_snapshot(self.read_native, inventory, now, self.pool)
        now = datetime.now(UTC)
        route, roles = routing_view(self.state, scope, snapshot, sources["native"], now, sources, self.pool)
        sellers = {str(r["supplier_id"]) for r in scope.values()}
        history, route["last_feasible"], sources["history"] = history_view(self.state, sellers, now, hours, self.pool)
        scores, sources["scores"] = score_view(self.state, scope, route, now, self.pool)
        # An atomically sampled ledger retains retired accounts after the channel switches to a new listing.
        ledger_bindings = {**scope, **inventory}
        stats, edge, bills, requests = telemetry_view(
            self.ledger_state, ledger_bindings, now, hours, sources, self.pool, allow_legacy=self.legacy_root
        )
        policy = document(self.state / "pilot-policy.json")
        report = document(self.state / "status.json")
        if (report.get("model"), report.get("group_id")) != (self.pool.model, self.pool.group_id):
            report = {}
        reported = report.get("procurement")
        continuous = route.get("continuity_first") is True or (
            policy.get("model") == self.pool.model and policy.get("continuity_first") is True) or (
            report.get("profile") == "continuous" or report.get("procurement_mode") == "continuous" or
            isinstance(reported, dict) and reported.get("model") == self.pool.model and reported.get("profile") == "continuous")
        try:
            procurement = procurement_view(self.state, scope, self.pool, now=now, continuous=continuous, report=report)
        except DATA_ERRORS:
            procurement = None
            sources["procurement"] = availability("invalid")
        else:
            sources["procurement"] = availability((procurement or {}).get("read_status", "ok") if procurement else "missing",
                                                  (procurement or {}).get("as_of"))
        measured_budget = (procurement or {}).get("a6_budget") or {}
        continuous = continuous or (procurement or {}).get("profile") == "continuous"
        budget = {"profile": "continuous", "quota_per_usd": measured_budget.get("quota_per_usd")} if continuous else budget_view(self.state)
        if budget and measured_budget and not continuous:
            amounts = {row["allocated_lifetime_units"] for row in measured_budget.get("accounts", {}).values()}
            budget["per_key_units"] = amounts.pop() if len(amounts) == 1 else None
            budget.update({k: measured_budget.get(k) for k in ("used_units", "remaining_units", "allocated_lifetime_units", "unallocated_units")})
        poll_interval = stats.get("interval_seconds") or route["interval_seconds"] or interval
        if (poll_interval and stats["ledger_age_seconds"] is not None
                and stats["ledger_age_seconds"] > 2 * poll_interval + 30):
            sources["telemetry"] = availability("stale", stats["window_end"])
            for stream in ("edge", "receipts", "native_dispatch"):
                if sources[stream]["ok"]:
                    sources[stream] = availability("stale", stats["window_end"])
        if not sources["native_dispatch"]["ok"] or not sources["edge"]["ok"]:
            stats["native_new_attempts"] = None
        for key, field in (("slots", "concurrency"), ("busy", "busy")):
            values = [row[field] for row in counters.values()] if counters else []
            stats[key] = sum(values) if values and all(n is not None for n in values) else None
        stats["slots_unlimited"] = any(row["concurrency"] == 0 for row in counters.values()) if counters else None
        if stats["slots_unlimited"]:
            stats["slots"] = None
        merchants = []
        colors = self.catalog.colors()
        merchant_colors = {r['supplier_id']:r for r in colors['merchants']}
        for aid, binding in sorted(scope.items(), key=lambda pair: pair[1]["supplier_id"]):
            sid = str(binding["supplier_id"])
            row = {k: binding[k] for k in BINDING}
            row["share"] = (route["weights"] or {}).get(sid)
            row["effective_share"] = (route["effective_weights"] or {}).get(sid)
            row['selection_state'] = (route.get('selection_states') or {}).get(sid)
            row['role'] = roles.get(sid) if row['selection_state']=='selected' else None
            saved = merchant_colors.get(binding['supplier_id']) or {}
            row['selected'] = saved.get('selected')
            row['color'] = saved.get('display_color',colors['neutral'])
            row.update(
                (counters or {}).get(aid, dict.fromkeys(("schedulable", "concurrency", "busy", "priority")))
            )
            row.update(
                scores.get(
                    aid,
                    dict.fromkeys(
                        (
                            "tier",
                            "exclusion_reasons",
                            "market_p50_ttft_ms",
                            "modeled_capacity_per_hour",
                            "local_qualified",
                        )
                    ),
                )
            )
            row.update(
                activity(
                    None if edge is None else [e for e in edge if all(e[k] == binding[k] for k in BINDING)],
                    None if bills is None else [r for r in bills if all(r[k] == binding[k] for k in BINDING)],
                )
            )
            row["new_count"] = row["new_attempts"]
            if stats["native_new_attempts"] is None:
                row["native_new_attempts"] = None
            row["observed_new_share"] = (100 * row["native_new_attempts"] / stats["native_new_attempts"]
                                         if stats["native_new_attempts"] and row["native_new_attempts"] is not None else None)
            row["a6_quota"] = measured_budget.get("accounts", {}).get(sid)
            row["native_quota"] = ((procurement or {}).get("native_quotas") or {}).get("accounts", {}).get(sid)
            merchants.append(row)
        pressure, sources["pressure"] = pressure_view(self.state, scope, self.pool)
        expected_image = os.getenv("SUB2API_RUNTIME_IMAGE")
        if pressure and continuous and pressure.get("kind") == "isolated_native_direct" and (
                not expected_image or pressure.get("tested_image") != expected_image):
            pressure.update(archival=True, evidence_status="archived_native_image")
            sources["pressure"] = availability("archived", pressure.get("asof"))
        return {
            "generated_at": stamp(now),
            "model": self.pool.model,
            "protocol": self.pool.protocol,
            "group_id": self.pool.group_id,
            "channel_id": self.pool.channel_id,
            "hours": hours,
            "routing": route,
            "stats": stats,
            "merchants": merchants,
            "requests": requests,
            "history": history,
            "pressure": pressure,
            "availability": sources,
            "budget": budget,
            "procurement": procurement,
        }
