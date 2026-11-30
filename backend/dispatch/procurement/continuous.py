"""Continuous spot procurement for a canonical-model native group."""

import hmac
import os
import secrets
import time
from collections import defaultdict
from datetime import timedelta

from dispatch import a6_bind
from dispatch import a6_provision
from dispatch import adaptive_allocation
from dispatch.dispatch_config import native_origin
from dispatch import native_pool as np
from dispatch import optimize
from dispatch import reconcile as rc

from . import native, planning, spot_a6, store

OBSERVATION = "continuous-observation.json"
ENROLLMENTS = "continuous-enrollments.json"
NATIVE_RECEIPT_SECONDS = 3600


def _scope(s, docs):
    rc.need(docs["plan"]["model"] == s.model, "procurement model differs from the native policy")
    return {"version": 1, "profile": "continuous", "model": s.model, "group_id": s.group,
            "channel_id": s.data["channel_id"], "owner": str(docs["ledger"]["owner"])}


def _load_scoped(path, scope):
    if not path.exists():
        return {}
    document = a6_provision.private_read(path)
    rc.need(all(document.get(k) == v for k, v in scope.items()), "continuous procurement scope changed")
    return document


def _identity(docs, row):
    return {k: row[k] for k in (*planning.IDENTITY, "account_id")} | {
        "token_id": docs["tokens"][str(row["supplier_id"])]
    }


def _matches(row, identity):
    return isinstance(row, dict) and all(type(row.get(k)) is int and row[k] == v for k, v in identity.items())


def _route_ready(row):
    return (row.get("enabled") is True and row.get("pinned") is True
            and row.get("route_effective") is True and row.get("auto_accept") is True
            and row.get("unlimited_quota") is True and row.get("status") == 1 and row.get("price") is not None)


def _observation(s, docs, observed):
    """Merge independent wallet, token, and route reads without renewing a cached route."""
    folder = s.private / "procurement"
    scope = _scope(s, docs)
    path = folder / OBSERVATION
    previous = _load_scoped(path, scope).get("a6_budget", {})
    now = rc.now_utc()
    stamp = rc.stamp(now)
    lease = timedelta(seconds=s.number("pin_ttl_seconds", 900))
    accounts = {}
    for binding in docs["plan"]["accounts"]:
        sid = str(binding["supplier_id"])
        identity = _identity(docs, binding)
        row = observed["accounts"][sid]
        rc.need(_matches(row, {k: identity[k] for k in (*planning.IDENTITY, "token_id")})
                and row.get("model_name") == s.model, "A6 observation changed identity")
        old = previous.get("accounts", {}).get(sid)
        if not _matches(old, identity):
            old = {}
        partial = row["read_unavailable"] is True
        # A transport failure can leave fresh token counters even when the pin service timed out.
        # Keep the last fully observed route decision, including a prior explicit pause.
        route = old if partial else row
        when = old.get("verified_at") if partial else row.get("verified_at") or stamp
        if partial and row.get("pinned") is True and row.get("route_effective") is False:
            route = {**row, "enabled": False, "reason": "pin_ineffective"}
            when = stamp
        expires = rc.instant(when) + lease if when else None
        result = {
            **identity,
            **{k: route.get(k) for k in ("enabled", "pinned", "route_effective", "auto_accept",
                                          "auto_accept_bps", "pin_fallback", "pin_fallback_effective",
                                          "resolved_route_status", "price")},
            "reason": route.get("reason") or "read_unavailable",
            "read_unavailable": partial, "verified_at": when,
            "valid_until": rc.stamp(expires) if expires else None,
        }
        for key, source in (("status", "token_status"), ("token_default_fallback", "token_default_fallback"),
                            ("unlimited_quota", "unlimited_quota"), ("remaining_units", "remaining_units")):
            value = row.get(source)
            result[key] = old.get(key) if value is None and partial else value
        if result["unlimited_quota"] is True:
            result["remaining_units"] = None
        usage_observed = type(row.get("used_units")) is int
        result["usage_read_unavailable"] = not usage_observed
        result["used_units"] = row["used_units"] if usage_observed else old.get("used_units")
        result["usage_verified_at"] = stamp if usage_observed else old.get("usage_verified_at")
        accounts[sid] = result

    wallet = observed.get("wallet_units")
    missing = type(wallet) is not int
    amount = previous.get("wallet_units") if missing else wallet
    enabled = observed.get("wallet_enabled")
    rate = observed.get("quota_per_usd") or previous.get("quota_per_usd")
    used = [r["used_units"] for r in accounts.values() if type(r["used_units"]) is int]
    budget = {
        "observed_at": observed.get("observed_at") or stamp, "accounts": accounts,
        "used_units": sum(used) if used else None,
        "usage_complete": all(not r["usage_read_unavailable"] for r in accounts.values()),
        "remaining_units": None, "quota_per_usd": rate, "wallet_units": amount,
        "wallet_enabled": previous.get("wallet_enabled") if enabled is None else enabled,
        "wallet_read_unavailable": missing,
        "wallet_verified_at": previous.get("wallet_verified_at") if missing else stamp,
        "global_balance_usd": amount / rate if amount is not None and rate else None,
    }
    store.write(path, {**scope, "a6_budget": budget})
    return budget


def _wallet_held(budget):
    amount = budget.get("wallet_units")
    return budget.get("wallet_enabled") is False or type(amount) is int and amount <= 0


def _held(docs, inventory, budget):
    owned = {a["supplier_id"]: _identity(docs, a) for a in docs["plan"]["accounts"]}
    holds = set()
    for row in inventory["accounts"]:
        sid = row["supplier_id"]
        identity = owned.get(sid)
        if not identity or not _matches(row, {k: identity[k] for k in (*planning.IDENTITY, "account_id")}):
            holds.add(sid)
            continue
        record = budget.get("accounts", {}).get(str(sid))
        if _wallet_held(budget) or record and (
            not _matches(record, identity) or record.get("enabled") is False
            or record.get("status") in (2, 3, 4) or record.get("unlimited_quota") is False
        ):
            holds.add(sid)
    return holds


def funding_holds(s, inventory):
    """Return authoritative wallet/key/route holds. Native health and pin leases are applied separately."""
    folder = s.private / "procurement"
    docs = store.current(folder)
    scope = _scope(s, docs)
    rc.need(inventory.get("model") == s.model and inventory.get("group_id") == s.group,
            "continuous funding evidence inventory mismatch")
    budget = _load_scoped(folder / OBSERVATION, scope).get("a6_budget", {})
    return _held(docs, inventory, budget)


def _quoted(row, price):
    return {**row, **{k: price[k] for k in a6_bind.TERMS}, **price["price_micros"]}


def executable_snapshot(snap, docs, a6_budget):
    """Overlay verified executable prices only on the matching provisioned market listing."""
    rc.need(snap["model"] == docs["plan"]["model"], "executable quote model mismatch")
    by_id = {planning.identity(a): _identity(docs, a) for a in docs["plan"]["accounts"]}
    now = rc.now_utc()
    items = []
    for row in snap["items"]:
        identity = by_id.get(planning.identity(row))
        proof = a6_budget.get("accounts", {}).get(str(row["supplier_id"]), {})
        if (identity and _matches(proof, identity) and _route_ready(proof) and proof.get("valid_until")
                and rc.instant(proof["valid_until"]) > now):
            row = _quoted(row, proof["price"])
        items.append(row)
    return {**snap, "items": items}


def _improvements(prior, full, *, objective):
    before, after = planning.costs(prior, objective=objective), planning.costs(full, objective=objective)
    if before is None or after is None:
        return None
    return [(b - a) / b if b else 0.0 for b, a in zip(before, after)]


def _service(plan):
    """Compare delivered capacity and the service that survives each actually exposed outage."""
    demand = plan["usable_forecast_per_hour"]
    outages = [plan["failovers"].get(str(r["supplier_id"])) for r in plan["accounts"] if r["share"] > 1e-7]
    minimum = min((case.get("usable_forecast_per_hour", demand) if case else 0 for case in outages), default=0)
    protected = plan.get("continuity_state", "protected" if plan["feasible"] else "unavailable") == "protected"
    cases = [plan, *(case for case in outages if case)]
    return tuple(round(v, 8) for v in (demand, int(protected), minimum,
                 -max(c.get("slow_share", 0) for c in cases),
                 -max(c.get("quality_shortfall", 0) for c in cases),
                 -max(c.get("merchant_cap", plan.get("merchant_cap", 1)) for c in cases)))


def _worth_adding(prior, full, policy):
    if not full["feasible"]:
        return False
    current, future = _service(prior), _service(full)
    if current != future:
        return future > current
    difference = _improvements(prior, full, objective=True)
    return bool(difference and max(difference) > 1e-9
                and max(difference) >= policy.get("replan_minimum_saving", 0.02))


def _decision(snap, policy, events, live, candidates, previous):
    # Sensitivity scenarios do not change the selected allocation or its objective.
    p = dict(policy, compare_selector_scenarios=False)
    def solve(items):
        return adaptive_allocation.solve(snap, p, events, items, previous=previous)[0]

    owned = solve(live)
    marginal = {}

    def addition(member):
        key = planning.identity(member)
        if key not in marginal:
            marginal[key] = solve(live + [member])
        return marginal[key]

    if p.get("continuity_first") and candidates:
        # The runtime optimizer consumes one immutable binding per merchant. Evaluate alternative
        # listings against the actual holdings before constructing the hypothetical full roster.
        scores, _ = optimize.summarize(snap, p, events, live + candidates)
        eligible = {planning.identity(r): r for r in scores if not r["exclusions"]}
        by_supplier = defaultdict(list)
        for member in candidates:
            if planning.identity(member) in eligible:
                by_supplier[member["supplier_id"]].append(member)

        def rank(member):
            plan = addition(member)
            costs = planning.costs(plan, objective=True) or (float("inf"), float("inf"))
            score = eligible[planning.identity(member)]
            return (_service(plan), -costs[0], -costs[1], -score["objective_per_attempt"],
                    score["capacity_per_hour"], -member["listing_id"])

        candidates = [items[0] if len(items) == 1 else max(items, key=rank) for items in by_supplier.values()]
    full = solve(live + candidates) if candidates else owned
    peaks = planning.peaks(full)
    participants = [r for r in full["accounts"] if peaks[r["supplier_id"]] > 1e-7]
    selected = {planning.identity(r) for r in candidates}
    new = [r for r in participants if planning.identity(r) in selected]
    new.sort(key=lambda r: (-r["share"], -peaks[r["supplier_id"]], r["supplier_id"]))
    summary = {
        "market_listings": len(snap["items"]), "market_asof": snap["asof"],
        "eligible_suppliers": full["eligible_suppliers"], "feasible": full["feasible"],
        "base_weights": {str(r["supplier_id"]): r["share"] for r in participants},
        "peak_weights": {str(r["supplier_id"]): peaks[r["supplier_id"]] for r in participants},
        "selected_bindings": {str(r["supplier_id"]): [r["channel_id"], r["listing_id"]] for r in participants},
        "comparison_metric": ("objective_per_expected_delivery" if
                              "objective_per_expected_delivery" in (full.get("metrics") or {}) else
                              "usd_per_expected_delivery"),
    }
    for label, plan in (("owned", owned), ("full", full)):
        summary[label + "_usable_forecast_per_hour"] = plan["usable_forecast_per_hour"]
        summary[label + "_minimum_outage_service_per_hour"] = _service(plan)[2]
        summary[label + "_continuity_state"] = plan.get("continuity_state")
        for field, objective in (("usd", False), ("objective", True)):
            costs = planning.costs(plan, objective=objective) or (None, None)
            for role, cost in zip(("primary", "worst_outage"), costs):
                summary[f"{label}_{role}_{field}_per_expected_delivery"] = cost
    for field, objective in (("saving", False), ("objective_improvement", True)):
        gains = _improvements(owned, full, objective=objective) or (None, None)
        for role, gain in zip(("primary", "worst_outage"), gains):
            summary[f"{role}_{field}_fraction"] = gain

    if not full["feasible"]:
        return None, summary | {"reason": "full_market_infeasible"}
    if not new:
        return None, summary | {"reason": "selection_already_owned"}
    if _worth_adding(owned, full, p):
        # N-1 feasibility may require enrolling several suppliers across successive cycles.
        if not owned["feasible"] or len(new) == 1:
            return new[0], summary | {"reason": "new_merchant_selected"}
        for row in new:
            member = {k: row[k] for k in planning.IDENTITY} | {"model": p["model"], "schedulable": True}
            if _worth_adding(owned, addition(member), p):
                return row, summary | {"reason": "new_merchant_selected"}
        if _service(full) > _service(owned):
            return new[0], summary | {"reason": "new_merchant_selected"}
    return None, summary | {"reason": "below_replan_saving"}


def verified_export(admin, plan, keys):
    """Verify the full private restore against the exact keys and preserve native operator settings."""
    expected = {r["supplier_id"]: r for r in np.plan_rows(plan)}
    ids = sorted(r["account_id"] for r in expected.values())
    records = {}
    for start in range(0, len(ids), 100):
        batch = ids[start:start + 100]
        raw = admin.call("GET", "/admin/accounts/data?ids=" + ",".join(map(str, batch)) + "&include_proxies=false")
        rc.need(raw.get("proxies") == [] and len(raw["accounts"]) == len(batch), "unexpected native restore export size")
        for entry in raw["accounts"]:
            marker = entry["extra"]["a6_pool"]
            sid = marker["supplier_id"]
            binding = expected.get(sid)
            rc.need(binding and binding["account_id"] in batch and sid not in records
                    and planning.identity(marker) == planning.identity(binding),
                    "native restore binding differs from procurement inventory")
            # The export includes the real credential and omits the admission/status fields of the list DTO.
            np.inspect_account({**entry, "id": binding["account_id"], "credentials_status": {"has_api_key": True}},
                               plan["model"], rc.now_utc())
            rc.need(hmac.compare_digest(entry["credentials"]["api_key"], keys[str(sid)]),
                    "native export and owned A6 credential differ")
            records[sid] = entry
    return {"type": "sub2api-data", "version": 1, "exported_at": raw["exported_at"], "proxies": [],
            "accounts": [records[s] for s in sorted(records)]}


class Controller:
    def __init__(self, s, api, admin, owner):
        self.s, self.api, self.admin, self.owner = s, api, admin, str(owner)
        self.folder = s.private / "procurement"
        self.docs = store.current(self.folder)
        self.scope = _scope(s, self.docs)
        rc.need(self.scope["owner"] == self.owner and s.policy["model"] == s.model
                and s.policy["protocol"] == "responses" and s.policy["require_n_minus_one"] is True
                and optimize.TIERS[s.policy["minimum_badge"]] >= optimize.TIERS["bronze"],
                "continuous procurement identity or allocation policy mismatch")
        spot_a6.owned(self.docs, self.owner)
        np.checked_secrets(self.docs["plan"], self.docs["keys"])
        self.journal = self.folder / ENROLLMENTS
        self.pending = _load_scoped(self.journal, self.scope).get("pending", {})
        self.legacy = dict(self.docs["ledger"].get("held", {}))
        pilot_journal = self.folder / "transaction.json"
        if pilot_journal.exists():
            tx = a6_provision.private_read(pilot_journal)
            self.legacy[str(tx["candidate"]["supplier_id"])] = tx
        for sid, tx in self.pending.items():
            rc.need(str(tx["candidate"]["supplier_id"]) == sid and tx["model"] == s.model
                    and tx["item"] == spot_a6.new_item(tx["model"], tx["candidate"]),
                    "continuous issuance journal differs from the owned model and supplier")
        self.out = {"profile": "continuous", "model": s.model, "inventory_changed": False,
                    "owned_accounts": len(self.docs["tokens"]), "quiesce_suppliers": []}

    def save(self):
        if self.pending:
            store.write(self.journal, {**self.scope, "pending": self.pending})
        else:
            self.journal.unlink(missing_ok=True)
            a6_provision.sync_dir(self.folder)

    def scope_docs(self):
        return {**self.docs, "ledger": {**self.docs["ledger"], "held": {**self.legacy, **self.pending}}}

    def observe(self):
        data = spot_a6.observe(self.api, self.docs, self.owner, confirm_notices=True)
        budget = _observation(self.s, self.docs, data)
        self.out["a6_budget"] = budget
        self.out["depleted_suppliers"] = sorted(_held(self.docs, self.docs["plan"], budget))
        return budget

    def members(self):
        return native.group(self.admin, self.scope_docs(), self.scope)[1]

    def candidates(self, snap, members, report, budget):
        now = rc.now_utc()
        owned = {a["supplier_id"]: a for a in self.docs["plan"]["accounts"]}
        blocked = set(report.get("billing_conflict_suppliers") or []) | set(self.out["depleted_suppliers"])
        reserved = {int(s): tx["candidate"] for s, tx in {**self.legacy, **self.pending}.items()}
        channels = {r["channel_id"]: sid for sid, r in {**reserved, **owned}.items()}
        listings = {r["listing_id"]: sid for sid, r in {**reserved, **owned}.items()}
        live, new = [], []
        for offer in snap["items"]:
            sid = offer["supplier_id"]
            marker = reserved.get(sid)
            if (sid in blocked or str(sid) in self.legacy or channels.get(offer["channel_id"], sid) != sid
                    or listings.get(offer["listing_id"], sid) != sid
                    or marker and planning.identity(offer) != planning.identity(marker)):
                continue
            row = {k: offer[k] for k in planning.IDENTITY} | {"model": self.s.model, "schedulable": True}
            if sid not in owned:
                new.append(row)
                continue
            identity = owned[sid]
            native_row = members[identity["account_id"]]
            pin = budget["accounts"][str(sid)]
            if (planning.identity(offer) != planning.identity(identity) or not _route_ready(pin)
                    or rc.instant(pin["valid_until"]) <= now
                    or not np.available_now(native_row, self.s.model, now)):
                continue
            hold = (native_row.get("extra") or {}).get("a6_dispatch_health")
            if hold and (hold.get("model") != self.s.model or planning.identity(hold) != planning.identity(row)
                         or rc.instant(hold["until"]) > now):
                continue
            live.append({**row, "account_id": identity["account_id"], "token_id": pin["token_id"]})
        return live, new

    def stage(self, tx, key):
        candidate, model = tx["candidate"], tx["model"]
        sid = str(candidate["supplier_id"])
        record = np.find_account(self.admin, candidate, model)
        if tx.get("native_attempted_at") is None:
            rc.need(record is None, "candidate already has an unmanaged native account")
            tx["native_attempted_at"] = int(time.time())
            self.save()
        if record is None:
            rc.need(0 <= time.time() - tx["native_attempted_at"] < NATIVE_RECEIPT_SECONDS,
                    "native import receipt expired before ownership could be verified")
            plan = {"model": model, "protocol": "responses", "accounts": [candidate]}
            spec = np.render(plan, {sid: key}, None, "")["accounts"][0]
            spec["extra"]["a6_procurement_txid"] = tx["id"]
            bundle = {"type": "sub2api-data", "version": 1, "proxies": [], "accounts": [spec]}
            result = self.admin.call("POST", "/admin/accounts/data", {"data": bundle, "skip_default_group_bind": True})
            rc.need(result.get("account_created") == 1 and result.get("account_failed") == 0 and not result.get("errors"),
                    "native import rejected")
            record = np.find_account(self.admin, candidate, model)
        rc.need(record and record["extra"].get("a6_procurement_txid") == tx["id"]
                and (record.get("group_ids") or []) in ([], [self.s.group]), "native staging ownership changed")
        binding = np.inspect_account(record, model, rc.now_utc())
        rc.need(np.valid_pending(record, binding), "native staging account lost its pending marker")
        verified_export(self.admin, {"model": model, "protocol": "responses", "accounts": [binding]}, {sid: key})
        if tx.get("binding"):
            rc.need(_matches(binding, {k: tx["binding"][k] for k in (*planning.IDENTITY, "account_id")}),
                    "staged native account changed")
        tx["binding"] = {k: binding[k] for k in (*planning.IDENTITY, "account_id", "model")}
        self.save()
        return record

    def write_scope(self):
        store.write_scope(self.s.state, store.scope_document(store.scope_accounts(self.scope_docs()), self.s.model,
                                                             self.s.group, self.scope["channel_id"]))

    def finish(self, sid):
        rc.atomic_json(self.s.state / "provisioned-plan.json", self.docs["plan"])
        self.write_scope()
        del self.pending[sid]
        self.save()
        self.out.update(inventory_changed=True, owned_accounts=len(self.docs["tokens"]))
        store.prune(self.folder)

    def commit(self, sid, member):
        tx = self.pending[sid]
        model = self.s.model
        binding = np.inspect_account(member, model, rc.now_utc())
        rc.need(member.get("group_ids") == [self.s.group] and member["extra"].get("a6_procurement_txid") == tx["id"]
                and np.valid_pending(member, binding) and _matches(binding, {k: tx["binding"][k]
                    for k in (*planning.IDENTITY, "account_id")}), "native group membership is unverified")
        row = {**tx["binding"], **tx["price"]}
        docs = self.docs
        plan = {**docs["plan"], "accounts": sorted([*docs["plan"]["accounts"], row], key=lambda a: a["supplier_id"])}
        records = {**docs["ledger"]["accounts"], sid: {"name": tx["item"]["name"], "token_id": tx["token_id"]}}
        new = {**docs, "plan": plan, "tokens": {**docs["tokens"], sid: tx["token_id"]},
               "keys": {**docs["keys"], sid: tx["key"]}, "ledger": {**docs["ledger"], "accounts": records}}
        spot_a6.owned(new, self.owner)
        np.checked_secrets(plan, new["keys"])
        new["import"] = verified_export(self.admin, plan, new["keys"])
        store.commit(self.folder, new)
        self.docs = new
        self.finish(sid)
        self.observe()
        return self.out | {"action": "enrolled"}

    def enroll(self, candidate, quote):
        sid = str(candidate["supplier_id"])
        tx = self.pending.get(sid)
        for r in self.admin.pages("/admin/accounts", platform="openai"):
            extra = r.get("extra") or {}
            marker = extra.get("a6_pool") or {}
            if marker.get("supplier_id") == candidate["supplier_id"] and marker.get("model") == self.s.model:
                rc.need(tx and tx.get("native_attempted_at") and extra.get("a6_procurement_txid") == tx["id"]
                        and planning.identity(marker) == planning.identity(candidate),
                        "merchant already has an unmanaged native binding for the same model")
        if tx is None:
            row = {k: candidate[k] for k in planning.IDENTITY} | {"minimum_badge": candidate["badge"]} | quote
            tx = {"id": secrets.token_hex(24), "model": self.s.model, "candidate": row,
                  "item": spot_a6.new_item(self.s.model, row), "attempted_at": None, "token_id": None}
            self.pending[sid] = tx
            self.save()
        key = spot_a6.issue_token(self.api, self.owner, tx, self.save)
        rc.need(tx["token_id"] not in self.docs["tokens"].values()
                and key not in self.docs["keys"].values()
                and all(other.get("token_id") != tx["token_id"] for s, other in self.pending.items() if s != sid),
                "issued token conflicts with existing ownership")
        target = {**tx["candidate"], "minimum_badge": candidate["badge"],
                  "model_name": self.s.model, "token_id": tx["token_id"]}
        proof = spot_a6.ensure_new_pin(self.api, self.owner, target, tx["item"])
        rc.need(proof["enabled"] is True and proof["route_effective"] is True
                and proof["pinned"] is True and proof["unlimited_quota"] is True and proof["price"] == quote,
                "new pin or executable quote changed before enrollment")
        if tx.get("key") is not None:
            rc.need(hmac.compare_digest(tx["key"], key), "issued A6 credential changed")
        tx.update(key=key, price=quote)
        self.save()
        record = self.stage(tx, key)
        self.write_scope()
        aid = tx["binding"]["account_id"]
        if (record.get("group_ids") or []) != [self.s.group]:
            changed = self.admin.call("POST", "/admin/accounts/bulk-update",
                                      {"account_ids": [aid], "group_ids": [self.s.group]})
            rc.need(changed.get("failed") == 0 and changed.get("success_ids") == [aid], "native group join rejected")
        return self.commit(sid, self.members()[aid])

    def run(self, snap, report):
        budget = self.observe()
        try:
            for sid, tx in list(self.pending.items()):
                if sid in self.docs["tokens"]:
                    rc.need(tx.get("token_id") == self.docs["tokens"][sid]
                            and hmac.compare_digest(tx["key"], self.docs["keys"][sid]), "committed key changed")
                    self.finish(sid)
                    return self.out | {"action": "recovered_committed_inventory"}
            members = self.members()
            for sid, tx in self.pending.items():
                aid = (tx.get("binding") or {}).get("account_id")
                if aid in members:
                    return self.commit(sid, members[aid])
            if _wallet_held(budget):
                return self.out | {"action": "global_wallet_depleted"}
            if not planning.complete(snap, self.s.model, time.time()) or not report:
                return self.out | {"action": "awaiting_full_market_and_telemetry"}
            if budget["wallet_read_unavailable"] or budget["wallet_units"] is None:
                return self.out | {"action": "awaiting_wallet_observation"}
            # Missing binding evidence is not a reason to buy replacement accounts.
            now = rc.now_utc()
            if any(r["read_unavailable"] and (not r["verified_at"] or r["enabled"] is True
                       and rc.instant(r["valid_until"]) <= now) for r in budget["accounts"].values()):
                return self.out | {"action": "awaiting_binding_observation"}
            live, candidates = self.candidates(snap, members, report, budget)
            snap = executable_snapshot(snap, self.docs, budget)
            events = optimize.local_stats(self.s.state / "enriched.jsonl", self.s.model,
                                          snap["asof_end"], self.s.policy)
            prior = self.s.state / "policy.json"
            previous = rc.read_json(prior)["models"].get(self.s.model) if prior.is_file() else None
            # If the executable buyer quote differs, re-run the same market objective before creating a key.
            checked = {}
            while True:
                candidate, summary = _decision(snap, self.s.policy, events, live, candidates, previous)
                self.out["market_plan"] = summary
                if not candidate:
                    return self.out | {"action": summary["reason"]}
                sid = str(candidate["supplier_id"])
                self.out["candidate_supplier_id"] = candidate["supplier_id"]
                slots = set(self.docs["tokens"]) | set(self.legacy) | set(self.pending)
                if sid not in slots and len(slots) >= store.MAX_REGISTRY_ACCOUNTS:
                    return self.out | {"action": "owned_account_limit"}
                identity = planning.identity(candidate)
                if identity not in checked:
                    target = {**candidate, "minimum_badge": candidate["badge"], "model_name": self.s.model,
                              "token_id": (self.pending.get(sid) or {}).get("token_id")}
                    try:
                        checked[identity] = spot_a6.listing_quote(self.api, target)
                    except spot_a6.Condition as exc:
                        if str(exc) == "read_unavailable":
                            raise
                        candidates = [r for r in candidates if planning.identity(r) != identity]
                        self.out.setdefault("buyer_exclusions", {})[sid] = str(exc)
                        continue
                quote = checked[identity]
                if (quote["price_micros"] == candidate["price_micros"]
                        and all(quote[k] == candidate.get(k) for k in a6_bind.TERMS)):
                    return self.enroll(candidate, quote)
                snap = {**snap, "items": [_quoted(r, quote) if planning.identity(r) == identity else r
                                         for r in snap["items"]]}
        except (a6_bind.Blocked, OSError, ValueError, KeyError, TypeError) as exc:
            # Reconciliation of proven incumbents can continue after an individual onboarding failure.
            return self.out | {"action": "enrollment_deferred", "error_type": type(exc).__name__}


def cycle(s, snap, report):
    owner = os.environ["A6_USER_ID"]
    api = a6_bind.API(owner, os.environ["A6_SYSTEM_ACCESS_TOKEN"])
    rc.need(s.native_url.rstrip("/") == native_origin(), "unexpected native procurement origin")
    with rc.writer_lock(s.state / "inventory.native-console"):
        return Controller(s, api, np.Admin(s.native_url), owner).run(snap, report)


def after_publication(s):
    """Refresh the owner-only restore export. The native endpoint is read-only."""
    rc.need(s.native_url.rstrip("/") == native_origin(), "unexpected native procurement origin")
    folder = s.private / "procurement"
    with rc.writer_lock(s.state / "inventory.native-console"):
        docs = store.current(folder)
        _scope(s, docs)
        fresh = verified_export(np.Admin(s.native_url), docs["plan"], docs["keys"])
        changed = fresh["accounts"] != docs["import"]["accounts"] or fresh["proxies"] != docs["import"]["proxies"]
        if changed:
            store.commit(folder, {**docs, "import": fresh})
            store.prune(folder)
    return {"state": "verified", "restore_updated": changed, "owned_accounts": len(docs["tokens"])}
