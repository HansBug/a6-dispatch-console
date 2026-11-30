"""Project verified Sub2API group, channel and account reads into routing statistics."""

import http.client
import threading
import time
from datetime import datetime, timedelta
from urllib.parse import urlsplit

from dispatch import native_pool, reconcile
from dispatch.dispatch_config import origin

from .common import (
    BINDING,
    DATA_ERRORS,
    EXCLUSIONS,
    MAX_DOCUMENT,
    MAX_JOURNAL,
    PILOT,
    STAGES,
    UTC,
    availability,
    document,
    enum,
    instant,
    integer,
    journal,
    number,
    require,
    rev,
    stamp,
)


class Broker:
    """The only outbound host and three fixed read paths are the selector's read broker."""

    def __init__(self, address, key_file, pool=PILOT):
        self.pool = pool
        self.address = urlsplit(origin(address, loopback_only=True))
        require(self.address.scheme == "http")
        self.key_file = key_file
        self.lock = threading.Lock()
        self.cached = None
        self.until = 0

    def get(self, path, key):
        conn = http.client.HTTPConnection(self.address.hostname, self.address.port, timeout=3)
        try:
            conn.request(
                "GET", "/api/v1/admin/" + path, headers={"x-api-key": key, "Accept": "application/json"}
            )
            with conn.getresponse() as res:
                require(res.status == 200)
                raw = res.read(MAX_DOCUMENT + 1)
            require(len(raw) <= MAX_DOCUMENT)
            data = reconcile.decode_json(raw)
            require(type(data.get("code")) is int and data["code"] == 0 and isinstance(data["data"], dict))
            return data["data"]
        finally:
            conn.close()

    def sample(self):
        with self.key_file.open("rb") as f:
            raw = f.read(8193)
        require(len(raw) <= 8192)
        keys = [
            line.partition("=")[2]
            for line in raw.decode().splitlines()
            if line.startswith("SUB2API_ADMIN_KEY=")
        ]
        require(len(keys) == 1 and keys[0] and keys[0].isascii() and not any(c.isspace() for c in keys[0]))
        key = keys[0]
        channel = self.get(f"channels/{self.pool.channel_id}", key)
        group = self.get(f"groups/{self.pool.group_id}", key)
        items, total = [], None
        for page_no in range(1, 1000):
            page = self.get(f"accounts?group={self.pool.group_id}&page={page_no}&page_size=100", key)
            count = integer(page.get("total"))
            require(count is not None and total in (None, count) and page.get("page") == page_no
                    and page.get("page_size") == 100 and isinstance(page.get("items"), list)
                    and len(page["items"]) == min(100, count - len(items)))
            total = count
            items.extend(page["items"])
            if len(items) == total:
                break
        require(len(items) == total)
        require(channel == self.get(f"channels/{self.pool.channel_id}", key))
        return channel, group, items

    def __call__(self):
        with self.lock:
            if time.monotonic() >= self.until:
                try:
                    self.cached = (*self.sample(), datetime.now(UTC))
                except DATA_ERRORS:
                    self.cached = None
                self.until = time.monotonic() + 4
            require(self.cached is not None)
            return self.cached


def inventory_scope(inv, pool=PILOT, *, selected_roster=False):
    require(
        inv.get("version") == 1
        and inv.get("model") == pool.model
        and inv.get("protocol") == pool.protocol
        and inv.get("group_id") == pool.group_id
        and inv.get("policy_channel_id", pool.channel_id) == pool.channel_id
    )
    rows = inv["accounts"]
    require(isinstance(rows, list) and bool(rows))
    scope = {}
    for row in rows:
        require(all(integer(row.get(f), 1) is not None for f in BINDING))
        aid = row["account_id"]
        require(aid not in scope and row.get("model", pool.model) == pool.model)
        scope[aid] = {k: row[k] for k in BINDING}
        scope[aid]["model"] = pool.model
        if "alias" in row:  # A pre-migration inventory can still describe retained receipts.
            scope[aid]["alias"] = row["alias"]
    if selected_roster:
        require(len({r["supplier_id"] for r in scope.values()}) == len(rows))
    return scope


def native_snapshot(read, inventory, now, pool=PILOT):
    try:
        raw = read()
    except DATA_ERRORS:
        return inventory, None, None, availability("unavailable")
    try:
        channel, group, members = raw[:3]
        at = raw[3] if len(raw) == 4 else now
        require(
            channel.get("id") == pool.channel_id
            and channel.get("group_ids") == [pool.group_id]
            and group.get("id") == pool.group_id
            and channel.get("status") == "active"
            and channel.get("billing_model_source") == "upstream"
            and channel.get("restrict_models") is False
        )
        # Old Responses groups predate the managed group description and account protocol marker.
        protocol = pool.protocol if pool.protocol != "responses" or group.get("description") == native_pool.MANAGED_GROUP else None
        native_pool.check_group(group, [channel], pool.model, protocol=protocol)
        marker = channel_marker(channel, pool=pool)
        ids = marker["account_ids"]
        if marker.get("enabled") is False:
            require(marker.get("feasible") is False and ids == [] and marker.get("members") == {}
                    and marker.get("failovers") == {})
            return inventory, (channel, group, []), None, availability("ok", at)
        require(isinstance(ids, list) and ids and all(integer(a, 1) is not None for a in ids)
                and len(set(ids)) == len(ids))
        committed = set(ids)
        require(isinstance(members, list))
        if marker.get("continuity_first") is True:
            bindings = [dict(marker["members"][str(aid)], account_id=aid) for aid in ids]
            live = inventory_scope(dict(version=1, model=pool.model, protocol=pool.protocol,
                                        group_id=pool.group_id, accounts=bindings), pool, selected_roster=True)
            counts = {}
            rows = {}
            for row in members:
                aid = integer(row.get("id"), 1)
                if aid not in live:
                    continue
                counts[aid] = counts.get(aid, 0) + 1
                try:
                    require(row.get("group_ids") == [pool.group_id] and integer(row.get("concurrency")) is not None)
                    inspected = native_pool.inspect_account(row, pool.model, now, protocol=protocol)
                    require(all(inspected[k] == live[aid][k] for k in BINDING))
                    rows[aid] = row
                except DATA_ERRORS:
                    continue
            rows = {aid: row for aid, row in rows.items() if counts[aid] == 1}
            metrics = {aid: native_metrics(rows.get(aid), pool, now) for aid in live}
            return live, (channel, group, list(rows.values())), metrics, availability("ok", at)
        require(all(row.get("group_ids") == [pool.group_id] for row in members))
        # Unlisted canonical accounts may be staged before the single Channel commit.
        all_inspected = [native_pool.inspect_account(r, pool.model, now, protocol=protocol) for r in members]
        require(len({r["account_id"] for r in all_inspected}) == len(all_inspected))
        for raw in members:
            require(integer(raw.get("concurrency")) is not None)
            if raw["id"] not in committed:
                require(raw["extra"].get("a6_dispatch_pending") is True)
                pending = raw["extra"]["a6_dispatch"]
                share = dispatch_share(pending, pool=pool)
                if pending.get("state") == "managed_pending":
                    require(not pending.get("revision") and share == 0)
                else:
                    require(rev(pending.get("revision")) and (pending.get("state") == "selected"
                            or pending.get("state") in ("draining", "excluded", "halted") and share == 0))
        inspected = [r for r in all_inspected if r["account_id"] in committed]
        members = [r for r in members if r["id"] in committed]
        live = inventory_scope(
            {"version": 1, "model": pool.model, "protocol": pool.protocol, "group_id": pool.group_id, "accounts": inspected}, pool=pool, selected_roster=True
        )
        require(set(live) == committed)
        require(all(all(live[aid][k] == inventory[aid][k] for k in BINDING) for aid in live.keys() & inventory.keys()))
        rows = {row["id"]: row for row in members}
        metrics = {aid: native_metrics(row, pool, now) for aid, row in rows.items()}
        return live, (channel, group, members), metrics, availability("ok", at)
    except DATA_ERRORS:
        return inventory, None, None, availability("scope_mismatch")


def native_metrics(row, pool, now):
    row = row or {}
    return dict(concurrency=integer(row.get("concurrency")), busy=integer(row.get("current_concurrency")),
                priority=integer(row.get("priority"), -1_000_000), schedulable=native_pool.available_now(row, pool.model, now))


def percent(value):
    require(number(value) is not None and value <= 1)
    return round(float(value) * 100, 10)


def weights(raw, sellers):
    require(isinstance(raw, dict) and set(raw) <= sellers)
    return {s: percent(w) for s, w in raw.items()}


def failovers(raw, sellers, nested):
    require(isinstance(raw, dict) and set(raw) <= sellers)
    return {s: weights(item["weights"] if nested else item, sellers) for s, item in raw.items()}


def channel_marker(channel, pool=PILOT):
    config = channel["features_config"]["a6_dispatch"]
    require(type(config.get("version")) is int and config["version"] == 1 and set(config["models"]) == {pool.model})
    marker = config["models"][pool.model]
    require(integer(marker.get("group_id"), 1) == pool.group_id)
    if "protocol" in config or "protocol" in marker or "enabled" in marker or pool.protocol != "responses":
        require(config.get("protocol") == marker.get("protocol") == native_pool.NATIVE_PROTOCOL[pool.protocol]
                and type(marker.get("enabled")) is bool and marker["enabled"] is marker.get("feasible"))
    return marker


def dispatch_share(item, pool=PILOT):
    share = number(item.get("share"))
    require(item.get("model") == pool.model and isinstance(item.get("domain"), str) and item["domain"]
            and share is not None and share <= 1 and item.get("role") == ("primary" if share else "standby"))
    return share


def suppression_deadline(account, bound, now, pool=PILOT):
    extra = account["extra"]
    if extra.get("a6_dispatch_health") is None:
        return None
    marker = extra["a6_dispatch_health"]
    until = instant(marker["until"])
    require(until is not None)
    if until <= now:
        return None
    require(type(marker.get("version")) is int and marker["version"] == 1 and marker.get("model") == pool.model)
    require(all(integer(marker.get(k), 1) == bound[k] for k in BINDING[:3]))
    return until


def matches_commit(account, marker, item, pool):
    extra = account["extra"]
    candidate = extra["a6_dispatch"]
    dispatch_share(candidate, pool=pool)
    if candidate.get("revision") != marker["revision"]:
        candidate = extra["a6_dispatch_previous"]
        dispatch_share(candidate, pool=pool)
    fields = ("share", "role", "state", "domain")
    return candidate.get("revision") == marker["revision"] and all(candidate.get(k) == item[k] for k in fields) and (
        marker.get("continuity_first") is not True or candidate.get("capacity_per_hour", 0) == item.get("capacity_per_hour", 0))


def surviving_target(selected, down, demand):
    """Project the native first-assignment probabilities at its attainable hourly demand."""
    live = {str(r["supplier_id"]): r for r in selected if str(r["supplier_id"]) not in down}
    rate = min(demand, sum(r["capacity_per_hour"] for r in live.values()))
    if not rate:
        return None, "none"
    primary = {s: r["share"] for s, r in live.items() if r["share"] > 0}
    reserve = {s: r["capacity_per_hour"] for s, r in live.items() if r["share"] == 0}
    assigned, remaining = {}, rate
    active = dict(primary)
    while active and remaining > 0:
        total = sum(active.values())
        saturated = [s for s, w in active.items() if remaining * w / total >= live[s]["capacity_per_hour"]]
        if not saturated:
            assigned.update({s: remaining * w / total for s, w in active.items()})
            remaining = 0
            break
        for sid in saturated:
            assigned[sid] = live[sid]["capacity_per_hour"]
            remaining -= assigned[sid]
            del active[sid]
    if remaining > 0 and reserve:
        total = sum(reserve.values())
        assigned.update({s: remaining * cap / total for s, cap in reserve.items()})
    clipped = any(abs(assigned.get(s, 0) / rate - w / sum(primary.values())) > 1e-8 for s, w in primary.items())
    return assigned, "standby_capacity" if not primary else "capacity_redistribution" if clipped else "surviving_primary"


def valid_native_vector(vector, domains, cap, lost=None):
    require(isinstance(vector, dict) and number(cap) is not None and 0 < cap <= 1)
    totals = {}
    for sid, share in vector.items():
        require(sid in domains and number(share) is not None and share <= 1)
        domain = domains[sid]
        require(domain != lost or share == 0)
        totals[domain] = totals.get(domain, 0) + share
    total = sum(totals.values())
    require(abs(total - 1) <= 1e-6 and max(totals.values()) / total <= cap + 1e-8)


def usable_contingencies(plan, domains):
    """The picker discards an unusable case for a failed domain and redistributes locally."""
    require(isinstance(plan["failovers"], dict))
    cases, first, invalid = {}, {}, set()
    for sid, case in plan["failovers"].items():
        if sid not in domains:
            continue
        domain = domains[sid]
        try:
            require(isinstance(case, dict) and case.get("domain") == domain)
            valid_native_vector(case["weights"], domains, case["merchant_cap"], domain)
            vector = {s: w for s, w in case["weights"].items() if w}
            previous = first.setdefault(domain, vector)
            require(previous.keys() == vector.keys() and all(abs(w - previous[s]) <= 1e-8 for s, w in vector.items()))
            cases[sid] = dict(domain=domain, weights=vector, merchant_cap=case["merchant_cap"],
                              usable_forecast_per_hour=number(case.get("usable_forecast_per_hour")))
        except DATA_ERRORS:
            invalid.add(domain)
    return {s: case for s, case in cases.items() if case["domain"] not in invalid}


def committed_allocation(marker, members, scope, now, pool=PILOT):
    assignments = marker["members"]
    require(isinstance(assignments, dict) and set(assignments) == {str(aid) for aid in scope})
    feasible = marker["feasible"]
    selected, drains, domains, down, until = [], [], {}, set(), []
    continuous = marker.get("continuity_first") is True
    actual = {a["id"]: a for a in members}
    for aid, bound in scope.items():
        account = actual.get(aid)
        sid = str(bound["supplier_id"])
        item = assignments[str(aid)]
        require(all(integer(item.get(k), 1) == bound[k] for k in BINDING[:3]))
        require(number(item.get("share")) is not None and item["share"] <= 1
                and isinstance(item.get("domain"), str) and item["domain"]
                and item.get("role") == ("primary" if item["share"] else "standby"))
        if not continuous:
            require(matches_commit(account, marker, item, pool))
        if item["state"] == "draining":
            require(item["role"] == "standby" and item["share"] == 0 and item.get("capacity_per_hour", 0) == 0)
            drains.append(bound)
            continue
        if item["state"] == ("excluded" if feasible else "halted"):
            require(item["role"] == "standby" and item["share"] == 0)
            require(not continuous or item.get("capacity_per_hour", 0) == 0)
            continue
        require(feasible and item["state"] == "selected")
        selected.append({**bound, **{k: item[k] for k in ("share", "role", "domain")}})
        if continuous:
            capacity = number(item.get("capacity_per_hour"))
            require(capacity)
            selected[-1]["capacity_per_hour"] = capacity
        domains[sid] = item["domain"]
        try:
            if continuous:
                require(account and matches_commit(account, marker, item, pool))
            deadline = suppression_deadline(account, bound, now, pool=pool)
            schedulable = native_pool.available_now(account, pool.model, now)
        except DATA_ERRORS:
            if not continuous:
                raise
            down.add(sid)
            continue
        if deadline:
            until.append(deadline)
        if deadline or not schedulable:
            down.add(sid)
    if not feasible:
        return None, {}, [], None, "none"
    plan = {"model": pool.model, "protocol": pool.protocol, "accounts": selected,
                "merchant_cap": marker["merchant_cap"], "failovers": marker["failovers"]}
    if continuous:
        plan.update(continuity_first=True, continuity_state=enum(marker.get("continuity_state"), ("protected", "degraded")),
                    normal_merchant_cap=number(marker.get("normal_merchant_cap")), draining_accounts=drains,
                    usable_forecast_per_hour=number(marker.get("usable_forecast_per_hour")),
                    requested_forecast_per_hour=number(marker.get("requested_forecast_per_hour")))
        require(plan["continuity_state"] and plan["normal_merchant_cap"] and plan["usable_forecast_per_hour"] and
                plan["normal_merchant_cap"] <= marker["merchant_cap"])
    allowed = {(pool.model, bound["supplier_id"]): bound for bound in scope.values()}
    if continuous:
        valid_native_vector({str(row["supplier_id"]): row["share"] for row in selected}, domains, plan["merchant_cap"])
        checked = {**plan, "failovers": usable_contingencies(plan, domains)}
    else:
        checked = reconcile.validate_plan(plan, allowed, expected_protocol=pool.protocol)
    scenarios = checked["failovers"]
    require(all(case["domain"] == marker["failovers"][sid]["domain"] for sid, case in scenarios.items()))
    marked = marker.get("down") or []
    require(isinstance(marked, list) and all(integer(s, 1) is not None and (continuous or str(s) in domains) for s in marked))
    down.update(str(s) for s in marked if str(s) in domains)
    failed_domains = {domains[sid] for sid in down}
    base = {str(row["supplier_id"]): row["share"] for row in checked["accounts"]}
    by_domain = {}
    for sid, backup in scenarios.items():
        if base[sid]:
            previous = by_domain.setdefault(domains[sid], backup["weights"])
            require(previous == backup["weights"])
    for vector, cap in [(base, checked["merchant_cap"]), *(
            (v["weights"], v.get("merchant_cap", checked["merchant_cap"])) for v in scenarios.values())]:
        totals = {}
        for sid, share in vector.items():
            totals[domains[sid]] = totals.get(domains[sid], 0) + share
        require(max(totals.values())/sum(vector.values()) <= cap + 1e-8)
    deadline = min(until, default=None)
    if continuous:
        if not any(base[s] for s in down):
            return checked, base, sorted(down), deadline, "normal"
        if len(failed_domains) == 1:
            domain = next(iter(failed_domains))
            case = next((case["weights"] for case in scenarios.values() if case["domain"] == domain), None)
            if case and not any(case.get(s, 0) for s in down):
                return checked, case, sorted(down), deadline, "outage_plan"
        effective, basis = surviving_target(selected, down, checked["usable_forecast_per_hour"])
        return checked, effective, sorted(down), deadline, basis
    down = sorted(s for s in domains if domains[s] in failed_domains)
    if len(failed_domains) > 1:
        return checked, None, down, deadline, "none"
    takeover = [scenarios[s]["weights"] for s in down if base[s]]
    effective = takeover[0] if takeover else base
    require(all(vector == effective for vector in takeover))
    return checked, effective, down, deadline, "outage_plan" if takeover else "normal"


def matched_health(doc, revision, sellers, now, pool=PILOT):
    def check(health):
        require(type(health.get("version")) is int and health["version"] == 1)
        require(instant(health["observed_at"]) <= now < instant(health["expires_at"]))

    try:
        check(doc)
        use = doc if doc.get("policy_revision") == revision else doc["previous"]
        check(use)
        require(use.get("policy_revision") == revision)
        down = use["models"][pool.model]["down"]
        require(isinstance(down, list) and all(integer(s, 1) is not None and str(s) in sellers for s in down))
        require(len(set(down)) == len(down))
        return use, set(map(str, down))
    except DATA_ERRORS:
        return None, None


def planning_view(allocation):
    requested = number(allocation.get("requested_forecast_per_hour"))
    usable = number(allocation.get("usable_forecast_per_hour"))
    mode = enum(allocation.get("continuity_mode"), ("full_demand", "reduced_demand", "infeasible"))
    basis = enum(allocation.get("publication_basis"), (
        "requested_demand_all_constraints", "highest_feasible_whole_demand_all_constraints", "no_feasible_whole_demand",
        "protected_at_maximum_service", "degraded_at_maximum_service", "no_tradeable_capacity", "zero_requested_demand"))
    trials = allocation.get("demand_trials")
    if (requested is None or usable is None or not 0 <= usable <= requested or not mode or not basis
            or not isinstance(trials, list) or len(trials) > 100):
        return {}
    if any(not isinstance(t, dict) or number(t.get("demand")) is None or type(t.get("feasible")) is not bool for t in trials):
        return {}
    return {"continuity_mode": mode, "publication_basis": basis, "requested_forecast_per_hour": requested,
            "usable_forecast_per_hour": usable, "demand_trials": [{"demand": t["demand"], "feasible": t["feasible"]} for t in trials]}


def public_plan(plan, sellers, pool=PILOT):
    if plan is None:
        return {"model": pool.model, "protocol": pool.protocol, "feasible": False, "accounts": [], "failovers": {}}
    labels = {}
    for row in sorted(plan["accounts"], key=lambda item: item["supplier_id"]):
        name = row["domain"]
        labels.setdefault(name, name if name in sellers else "group-" + str(row["supplier_id"]))
    return {
        "model": pool.model, "protocol": pool.protocol, "feasible": True, "merchant_cap": plan["merchant_cap"],
        **{k: plan[k] for k in ("continuity_first", "continuity_state", "normal_merchant_cap",
                                  "usable_forecast_per_hour", "requested_forecast_per_hour") if k in plan},
        **({"draining_accounts": [{k: row[k] for k in BINDING} for row in plan["draining_accounts"]]}
           if "draining_accounts" in plan else {}),
        "accounts": [{**{k: row[k] for k in (*BINDING, "share", "role", "capacity_per_hour") if k in row}, "domain": labels[row["domain"]]}
                     for row in plan["accounts"]],
        "failovers": {sid: {"domain": labels[case["domain"]], "weights": case["weights"],
                            **{k: case[k] for k in ("merchant_cap","usable_forecast_per_hour") if k in case}}
                      for sid, case in plan["failovers"].items()},
    }


def routing_view(state, scope, snapshot, native_av, now, sources, pool=PILOT):
    report = document(state / "status.json")
    if (report.get("model"), report.get("group_id")) != (pool.model, pool.group_id):
        report = {}
    config = document(state / "pilot-policy.json")
    cap = number(config.get("merchant_cap")) if config.get("model") == pool.model else None
    sellers = {str(r["supplier_id"]) for r in scope.values()}
    src = report.get("stages") or {}
    stages = {
        k: src[k]["ok"]
        for k in STAGES
        if isinstance(src, dict) and isinstance(src.get(k), dict) and type(src[k].get("ok")) is bool
    }
    rout = {
        "state": "unavailable",
        "serving": None,
        "feasible": None,
        "reason": None,
        "revision": None,
        "observed_at": None,
        "expires_at": None,
        "health_at": None,
        "health_expires_at": None,
        "native_verified_at": None,
        "last_publication_at": None,
        "group_id": pool.group_id,
        "channel_id": pool.channel_id,
        "cap": percent(cap) if cap is not None and 0 < cap <= 1 else None,
        "weights": None,
        "effective_weights": None,
        "failovers": None,
        "down": None,
        "eligible_count": None,
        "interval_seconds": integer(report.get("interval_seconds"), 1),
        "health_interval_seconds": integer(report.get("health_interval_seconds"), 1),
        "forecast_per_hour": number(report.get("forecast_attempts_per_hour")),
        "last_feasible": None,
        "market_scope": None,
        "market_asof": None,
        "continuity_mode": None,
        "publication_basis": None,
        "requested_forecast_per_hour": None,
        "usable_forecast_per_hour": None,
        "demand_trials": None,
        "continuity_first": None,
        "continuity_state": None,
        "normal_cap": None,
        "target_basis": None,
        "target_valid_until": None,
        "control_stale": None,
        "stages": stages,
        "cycle_at": stamp(report.get("finished_at")),
    }
    sources["policy"], sources["health"] = availability("unavailable"), availability("unavailable")
    rout.update(authority="native_channel", next_health_change_at=None, committed_plan=None, selection_states=None)
    role = {}
    if snapshot is None:
        if native_av["status"] == "scope_mismatch":
            rout.update(state="native_mismatch", reason="native_commit_mismatch", serving=False)
        return rout, role
    try:
        channel, _group, members = snapshot
        marker = channel_marker(channel, pool=pool)
        revision = rev(marker.get("revision"))
        feasible = marker["feasible"]
        observed, expires = instant(marker["observed_at"]), instant(marker["expires_at"])
        if marker.get("enabled") is False:
            require(revision and observed and observed <= now and expires == observed)
            verified = instant(native_av["as_of"])
            require(verified and verified <= now)
            rout.update(state="halted", serving=False, feasible=False, reason="exposure_closed",
                        revision=revision, observed_at=stamp(observed), native_verified_at=stamp(verified),
                        target_valid_until=stamp(verified + timedelta(seconds=35)), eligible_count=0,
                        committed_plan=public_plan(None, sellers, pool), selection_states={}, weights={}, failovers={})
            sources["policy"] = availability("ok", observed)
            return rout, role
        require(revision and type(feasible) is bool and observed and expires and observed < expires)
        rout.update(revision=revision, feasible=feasible, observed_at=stamp(observed), expires_at=stamp(expires))
        rout["market_asof"] = stamp(observed)
        # Controller observations are shown with their own freshness. Native routing consumes the committed
        # Channel and account records, so an offline controller cannot shorten the lease on a valid commit.
        health_doc, _down = matched_health(document(state / "health.json"), revision, sellers, now, pool=pool)
        if health_doc:
            rout.update(health_at=stamp(health_doc["observed_at"]), health_expires_at=stamp(health_doc["expires_at"]))
            sources["health"] = availability("ok", health_doc["observed_at"])
        applied = document(state / "native-applied.json")
        plan_details = {}
        if (applied.get("channel_id"), applied.get("revision"), applied.get("expires_at")) == (
            pool.channel_id, revision, marker["expires_at"],
        ):
            rout["last_publication_at"] = stamp(applied.get("read_back_at"))
            if applied.get("observed_at") == marker["observed_at"]:
                plan_details = applied
        allocation = report.get("allocation") or {}
        if (stages.get("native_publication") is True and all(
                allocation.get(k) == marker[k] for k in ("revision", "observed_at", "expires_at"))):
            plan_details = allocation
            rout["market_scope"] = enum(report.get("market_scope"), ("full_public_search", "provisioned_only"))
        if not rout["market_scope"]:
            rout["market_scope"] = enum(plan_details.get("market_scope"), ("full_public_search", "provisioned_only"))
        rout.update(planning_view(plan_details))
        continuous = marker.get("continuity_first") is True
        rout.update(continuity_first=continuous, control_stale=now >= expires)
        if observed > now or (now >= expires and not continuous):
            code = "expired" if now >= expires else "unavailable"
            rout.update(state=code, serving=False, reason="policy_expired" if now >= expires else "policy_not_yet_active")
            sources["policy"] = availability(code, observed)
            return rout, role
        plan, effective, down, deadline, basis = committed_allocation(marker, members, scope, now, pool=pool)
        rout.update(native_verified_at=native_av["as_of"], down=sorted(map(int, down)),
                    next_health_change_at=stamp(deadline), committed_plan=public_plan(plan, sellers, pool=pool),
                    target_basis=basis)
        if continuous:
            read_at = instant(native_av["as_of"])
            require(read_at and read_at <= now)
            valid_until = read_at + timedelta(seconds=max(35, 2 * (rout["health_interval_seconds"] or 15)))
            if deadline:
                valid_until = min(valid_until, deadline)
            require(valid_until > now)
            rout["target_valid_until"] = stamp(valid_until)
            if plan:
                rout.update(continuity_state=plan["continuity_state"], normal_cap=percent(plan["normal_merchant_cap"]),
                            usable_forecast_per_hour=plan["usable_forecast_per_hour"],
                            requested_forecast_per_hour=plan["requested_forecast_per_hour"])
        rout['selection_states'] = {str(member['supplier_id']):member['state'] for member in marker['members'].values()}
        sources["policy"] = availability("stale" if rout["control_stale"] else "ok", observed)
        if not feasible:
            rout.update(state="halted", serving=False, reason="no_feasible_allocation", eligible_count=0,
                        weights={s: 0 for s in sellers}, effective_weights={s: 0 for s in sellers}, failovers={})
            return rout, role
        shares = {str(row["supplier_id"]): row["share"] for row in plan["accounts"]}
        role = {str(row["supplier_id"]): row["role"] for row in plan["accounts"]}
        rout.update(weights=weights({s: shares.get(s, 0) for s in sellers}, sellers),
                    failovers=failovers(plan["failovers"], sellers, True),
                    eligible_count=len(plan["accounts"]), cap=percent(plan["merchant_cap"]))
        if effective is None:
            if continuous:
                rout.update(state="halted", reason="no_healthy_selected_supplier", serving=False,
                            effective_weights={s: 0 for s in sellers})
            else:
                rout.update(state="unavailable", reason="multiple_failure_domains", serving=False)
        else:
            total = sum(effective.values())
            degraded = continuous and (rout["continuity_state"] == "degraded" or bool(down))
            state = "degraded" if degraded else "failover" if basis == "outage_plan" else "serving"
            rout.update(state=state, serving=True,
                        effective_weights={s: round(100 * effective.get(s, 0) / total, 10) for s in sellers})
    except DATA_ERRORS:
        rout.update(state="native_mismatch", reason="native_commit_mismatch", serving=False, effective_weights=None)
    return rout, role


def history_view(state, sellers, now, hours, pool=PILOT):
    cutoff = now - timedelta(hours=hours)
    retained, complete, found = [], True, False
    last_feasible = None
    last_signature = None
    for age in range(6, -1, -1):
        folder = state / "logs" / (now.date() - timedelta(days=age)).isoformat()
        rows, status = journal(folder / "history.jsonl", MAX_JOURNAL)
        if status == "missing":
            continue
        found = True
        complete = complete and status == "ok"
        for row in rows:
            try:
                if (row.get("model"), row.get("group_id")) != (pool.model, pool.group_id):
                    continue
                if (row.get("stages", {}).get("native_publication") or {}).get("ok") is not True:
                    continue
                at = instant(row.get("finished_at"))
                alloc = row["allocation"]
                revision, feasible = rev(alloc.get("revision")), alloc["feasible"]
                require(at and at <= now and revision and type(feasible) is bool)
                base = weights(alloc["weights"], sellers)
                backups = failovers(alloc["failovers"], sellers, False)
                if feasible:
                    require(abs(sum(base.values()) - 100) < 0.0001)
                    for sid, case in backups.items():
                        require(abs(sum(case.values()) - 100) < 0.0001 and not case.get(sid))
                else:
                    require(base == {} and backups == {})
                continuity = enum(alloc.get("continuity_state"), ("protected", "degraded")) if alloc.get("continuity_first") is True else None
                item = {
                    "ts": stamp(at),
                    "revision": revision,
                    "feasible": feasible,
                    "state": "degraded" if feasible and continuity == "degraded" else "serving" if feasible else "halted",
                    "continuity_state": continuity,
                    "weights": base,
                    "failovers": backups,
                    **planning_view(alloc),
                }
                if feasible:
                    last_feasible = item
                signature = (feasible, base, backups, continuity, item.get("usable_forecast_per_hour"))
                if signature != last_signature:
                    if at >= cutoff:
                        retained.append(item)
                    last_signature = signature
            except DATA_ERRORS:
                complete = False
    status = ("ok" if complete else "partial") if found else "missing"
    return list(reversed(retained[-36:])), last_feasible, availability(status)


def score_view(state, scope, route, now, pool=PILOT):
    for day in (now.date(), now.date() - timedelta(days=1)):
        rows, _ = journal(state / "logs" / day.isoformat() / "scores.jsonl", MAX_JOURNAL)
        for doc in reversed(rows):
            if (doc.get("model"), doc.get("revision")) != (pool.model, route["revision"]) or route[
                "revision"
            ] is None:
                continue
            if route["market_asof"] and stamp(doc.get("market_asof")) != route["market_asof"]:
                continue
            scores = {}
            if not isinstance(doc.get("scores"), list):
                continue
            bound = {(r["supplier_id"], r["channel_id"], r["listing_id"]): aid for aid, r in scope.items()}
            try:
                for r in doc["scores"]:
                    key = tuple(r.get(k) for k in BINDING[:3])
                    aid = bound.get(key)
                    if aid is None or r.get("model") != pool.model:
                        continue
                    require(aid not in scores)
                    exclusions = r.get("exclusions")
                    if isinstance(exclusions, list):
                        exclusions = sorted({enum(v, EXCLUSIONS, "other") for v in exclusions})
                    else:
                        exclusions = None
                    scores[aid] = {
                        "tier": enum(r.get("badge"), ("gold", "silver", "bronze", "none", "unverified")),
                        "exclusion_reasons": exclusions,
                        "market_p50_ttft_ms": number(r.get("p50_ttft_ms")),
                        "modeled_capacity_per_hour": number(r.get("capacity_per_hour")),
                        "local_qualified": r.get("local_qualified")
                        if type(r.get("local_qualified")) is bool
                        else None,
                    }
                return scores, availability(
                    "ok" if len(scores) == len(scope) else "partial", doc.get("logged_at")
                )
            except DATA_ERRORS:
                return {}, availability("invalid")
    return {}, availability("missing")
