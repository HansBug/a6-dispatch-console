"""Project scoped capacity trials, historical budgets and procurement readings."""

import math
import re
from datetime import datetime
from decimal import Decimal

from .common import (
    BINDING,
    DATA_ERRORS,
    PILOT,
    UTC,
    availability,
    document,
    enum,
    instant,
    integer,
    money,
    number,
    require,
    stamp,
)


def trial_metrics(trial, ids, sellers):
    counters = ("requests", "successes", "errors", "elapsed_ms", "peak_inflight", "queued_at_sample",
                "clients", "account_cap", "user_cap", "native_inflight_at_sample", "client_p50_ms", "client_p95_ms",
                "positive_accounts", "fixture_users", "fixture_user_concurrency", "all_trial_requests", "all_trial_successes")
    data = {k: integer(trial.get(k)) for k in counters}
    per = trial.get("peak_per_account") or {}
    data["peak_per_account"] = {str(a): integer(per[str(a)]) for a in sorted(ids) if str(a) in per}
    standby = integer(trial.get("standby_account_id"), 1)
    data["standby_account_id"] = standby if standby in ids else None
    data["status_counts"] = {k: integer(n) for k, n in (trial.get("status_counts") or {}).items()
                             if re.fullmatch(r"[1-5][0-9]{2}", k)}
    data["policy_shares"] = {sid: n for sid, n in (trial.get("policy_shares") or {}).items()
                             if sid in sellers and number(n) is not None and n <= 1}
    return data


def pressure_view(state, scope, pool=PILOT):
    doc = document(state / "capacity-report.json")
    if not doc:
        return None, availability("missing")
    try:
        require(doc.get("group_id") == pool.group_id and doc.get("channel_id") == pool.channel_id)
        cohort = doc["native"]
        ids = {r["account_id"] for r in cohort}
        require(isinstance(cohort, list) and len(ids) == len(cohort) and ids and ids <= scope.keys())
        require(
            all(
                type(r["account_id"]) is int
                and type(r["supplier_id"]) is int
                and scope[r["account_id"]]["supplier_id"] == r["supplier_id"]
                and integer(r.get("concurrency"), 1) is not None
                for r in cohort
            )
        )
        total = sum(r["concurrency"] for r in cohort)
        require(total == integer(doc.get("native_configured_slots")))
        view = {
            "native_configured_slots": total,
            "native_verified_at": stamp(doc.get("native_verified_at")),
            "downstream_user_concurrency": integer(doc.get("downstream_user_concurrency"), 1),
            "kind": None,
            "asof": None,
            "single_user": None,
        }
        trial = doc.get("pressure")
        if trial is None:
            return view, availability("configured", view["native_verified_at"])
        kind = enum(trial.get("kind"), ("isolated_native_synthetic", "isolated_native_direct"))
        require(
            kind
            and integer(trial.get("external_provider_calls")) == 0
        )
        sampled = stamp(trial.get("asof"))
        require(sampled)
        runtime = doc.get("native_runtime") or {}
        def image_ref(value):
            return value if isinstance(value, str) and re.fullmatch(r"[a-z0-9][a-z0-9./:_-]{0,210}:[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}", value) else None
        def image_id(value):
            return value if isinstance(value, str) and re.fullmatch(r"sha256:[a-f0-9]{64}", value) else None
        tested, running = image_ref(trial.get("native_image")), image_ref(runtime.get("image"))
        tested_id, running_id = image_id(trial.get("native_image_id")), image_id(runtime.get("image_id"))
        method = enum(trial.get("routing"), ("signed_native_account_id", "native_weighted_direct"))
        if kind == "isolated_native_synthetic":
            evidence = "archived_v2_signed" if method == "signed_native_account_id" else "archived_synthetic"
        elif method != "native_weighted_direct" or not all((tested, running, tested_id, running_id)):
            evidence = "runtime_unverified"
        elif (tested, tested_id) != (running, running_id):
            evidence = "image_mismatch"
        else:
            evidence = "matched_native_image"
        view.update(kind=kind, routing=method, asof=sampled, external_provider_calls=0,
                    tested_image=tested, tested_image_id=tested_id, runtime_image=running, runtime_image_id=running_id,
                    runtime_verified_at=stamp(doc.get("native_runtime_verified_at") or doc.get("native_verified_at")),
                    archival=evidence != "matched_native_image", evidence_status=evidence, account_ids=sorted(ids),
                    roster_matches_current=ids == scope.keys())
        sellers = {str(scope[a]["supplier_id"]) for a in ids}
        view.update(trial_metrics(trial, ids, sellers))
        require(
            view["requests"] is not None
            and view["successes"] is not None
            and view["successes"] <= view["requests"]
        )
        for name in ("single_user", "single_user_overflow", "standby_workload"):
            single = trial.get(name)
            if isinstance(single, dict):
                view[name] = trial_metrics(single, ids, sellers)
        view["history"] = [
            {"kind": old["kind"], "routing": old["routing"], "archival": True,
             "evidence_status": "archived_v2_signed" if old["routing"] == "signed_native_account_id" else "archived_native_image",
             "asof": stamp(old.get("asof")),
             "tested_image": image_ref(old.get("native_image")), "tested_image_id": image_id(old.get("native_image_id")),
             "requests": integer(old.get("requests")), "peak_inflight": integer(old.get("peak_inflight"))}
            for old in (doc.get("pressure_history") or [])[-8:] if isinstance(old, dict)
            and (old.get("kind"), old.get("routing")) in (("isolated_native_synthetic", "signed_native_account_id"),
                                                          ("isolated_native_direct", "native_weighted_direct"))
            and integer(old.get("external_provider_calls")) == 0
        ]
        return view, availability("ok", sampled)
    except DATA_ERRORS:
        return None, availability("invalid")


def budget_view(state):
    budget = document(state / "experiment-budget.json")
    units, rate = integer(budget.get("total_hard_key_quotas_units")), integer(budget.get("quota_per_usd"), 1)
    if units is None or rate is None:
        return None
    return {
        "quota_per_usd": rate,
        "total_hard_key_quotas_units": units,
        "per_key_units": integer(budget.get("per_key_units")),
        "initial_per_key_units": integer(budget.get("per_key_units")),
        "hard_total_usd": float(Decimal(units) / rate),
        "max_allowed_new_key_quota_usd": number(budget.get("max_allowed_new_key_quota_usd")),
        "automatic_paid_probe": budget.get("automatic_paid_probe")
        if type(budget.get("automatic_paid_probe")) is bool
        else None,
    }


def reading_status(at, interval, now, failed=False):
    observed = at if isinstance(at, datetime) else instant(at)
    if failed or not observed or observed > now or not interval:
        return "unavailable"
    return "stale" if (now - observed).total_seconds() > 2 * interval + 30 else "ok"


PIN_REASONS = (
    "ready", "read_unavailable", "token_disabled", "token_exhausted", "key_profile_mismatch", "pin_missing",
    "pin_identity_conflict", "pin_fallback", "pin_ineffective", "paused_price_changed", "listing_unavailable",
    "price_terms_changed", "pin_quote_mismatch", "price_policy_pending",
)


def continuous_budget(raw, scope, now, interval, failed):
    a6 = raw.get("a6_budget")
    a6 = a6 if isinstance(a6, dict) else {}
    at = stamp(a6.get("observed_at"))
    status = reading_status(at, interval, now, failed)
    wallet_at = stamp(a6.get("wallet_verified_at"))
    wallet_status = reading_status(wallet_at, interval, now, failed or a6.get("wallet_read_unavailable") is True)
    rate = integer(a6.get("quota_per_usd"), 1)
    units = integer(a6.get("wallet_units"), -(2**53 - 1)) if wallet_status == "ok" else None
    value = a6.get("global_balance_usd")
    balance = None
    if units is not None and rate:
        balance = units / rate
        if value is not None and (type(value) not in (float, int) or not math.isclose(value, balance, abs_tol=1e-7)):
            units, balance, wallet_status = None, None, "invalid"
    elif wallet_status == "ok":
        wallet_status = "unavailable"
    observed = a6.get("accounts") or {}
    require(isinstance(observed, dict))
    accounts = {}
    for sid, row in observed.items():
        if not isinstance(row, dict):
            continue
        aid = integer(row.get("account_id"), 1)
        if aid not in scope or sid != str(scope[aid]["supplier_id"]):
            continue
        if any(k in row and integer(row[k], 1) != scope[aid][k] for k in BINDING[:3]):
            continue
        verified_at = stamp(row.get("verified_at"))
        read = reading_status(verified_at, interval, now, failed or row.get("read_unavailable") is True)
        fresh = read == "ok"
        usage_at = stamp(row.get("usage_verified_at", verified_at))
        usage = reading_status(usage_at, interval, now, failed or
                               row.get("usage_read_unavailable", row.get("read_unavailable")) is True)
        key = {k: row[k] if fresh and type(row.get(k)) is bool else None
               for k in ("enabled", "pinned", "route_effective", "auto_accept")}
        key["unlimited_quota"] = row.get("unlimited_quota") if (usage == "ok" or fresh) and type(row.get("unlimited_quota")) is bool else None
        if not fresh and row.get("reason") == "pin_ineffective" and row.get("route_effective") is False and (
                row.get("pinned") is True and reading_status(verified_at, interval, now, failed) == "ok"):
            key.update(enabled=False, pinned=True, route_effective=False)
        key.update(account_id=aid, used_units=integer(row.get("used_units")) if usage == "ok" else None,
                   status=integer(row.get("status")) if usage == "ok" or fresh else None,
                   remaining_units=integer(row.get("remaining_units"), -(2**53 - 1))
                   if key["unlimited_quota"] is False else None,
                   verified_at=verified_at, read_status=read, usage_verified_at=usage_at, usage_read_status=usage,
                   reason=enum(row.get("reason"), PIN_REASONS),
                   auto_accept_bps=integer(row.get("auto_accept_bps")) if fresh else None)
        price = row.get("price")
        if fresh and isinstance(price, dict) and isinstance(price.get("price_micros"), dict):
            prices = {k + "_price_micros": integer(price["price_micros"].get(k + "_price_micros"))
                      for k in ("input", "output", "cache_read", "cache_write", "per_request")}
            kind = enum(price.get("charge_type"), ("per_token", "per_request"))
            unit = enum(price.get("pricing_unit"), ("per_1m_tokens", "per_request"))
            if price.get("pricing_currency") == "USD" and kind and unit and all(v is not None for v in prices.values()):
                key["price"] = dict(charge_type=kind, pricing_currency="USD", pricing_unit=unit, price_micros=prices)
        accounts[sid] = key
    used = [row["used_units"] for row in accounts.values() if row["used_units"] is not None]
    complete = bool(accounts) and len(accounts) == len(observed) == len(used)
    total = integer(a6.get("used_units"))
    if not complete or a6.get("usage_complete") is False or total != sum(used) or status != "ok":
        total = None
    return dict(accounts=accounts, used_units=total, observed_keys=len(used) if at else None,
                reported_keys=len(observed) if at else None,
                quota_per_usd=rate, wallet_units=units, global_balance_usd=balance,
                wallet_enabled=a6.get("wallet_enabled") if wallet_status == "ok" and type(a6.get("wallet_enabled")) is bool else None,
                wallet_verified_at=wallet_at, wallet_status=wallet_status, observed_at=at,
                read_status=("partial" if status == "ok" and (total is None or wallet_status != "ok" or
                             any(row["read_status"] != "ok" for row in accounts.values())) else status))


def procurement_view(state, scope, pool=PILOT, *, now=None, continuous=False, report=None):
    report = document(state / "status.json") if report is None else report
    raw = report.get("procurement")
    if (report.get("model"), report.get("group_id")) != (pool.model, pool.group_id):
        report, raw = {}, None
    continuous = continuous or report.get("procurement_mode") == "continuous" or report.get("profile") == "continuous"
    if not isinstance(raw, dict) or raw.get("model") != pool.model:
        if not continuous:
            return None
        raw = {}
    continuous = continuous or raw.get("profile") == "continuous"
    interval = integer(report.get("interval_seconds"), 1)
    stage = (report.get("stages") or {}).get("procurement") or {}
    now = now or datetime.now(UTC)
    actions = ("awaiting_full_market_and_telemetry", "awaiting_verified_native_channel_commit",
               "selection_already_owned", "below_replan_saving",
               "owned_account_limit", "no_idle_donor_with_feasible_n_minus_one", "waiting_for_verified_donor_exclusion",
               "waiting_for_donor_settlement", "enrolled", "full_market_infeasible", "recovered_committed_inventory",
               "selection_changed_unused_funds_retained", "issued_token_pending_economic_or_quote_revalidation",
               "awaiting_wallet_observation", "awaiting_binding_observation", "global_wallet_depleted", "enrollment_deferred", "new_merchant_selected")
    out = {"as_of": stamp(report.get("finished_at")), "action": enum(raw.get("action"), actions),
           "owned_accounts": integer(raw.get("owned_accounts")), "candidate_supplier_id": integer(raw.get("candidate_supplier_id"), 1),
           "donor_supplier_id": integer(raw.get("donor_supplier_id"), 1)}
    out['depleted_suppliers'] = sorted({sid for sid in raw.get('depleted_suppliers',[])
                                        if integer(sid,1) in {r['supplier_id'] for r in scope.values()}})
    for field, names in (
        ("a6_budget", ("hard_units", "used_units", "remaining_units", "allocated_lifetime_units", "unallocated_units",
                       "pending_token_units", "unconfirmed_issuance_reserved_units", "overdraw_units", "uncovered_overdraw_units",
                       "spendable_remaining_units", "available_to_allocate_units")),
        ("funding", ("free_units", "minimum_new_units", "idle_with_sufficient_unused_quota")),
    ):
        data = raw.get(field)
        if isinstance(data, dict):
            out[field] = {k: integer(data.get(k), -(2**53 - 1) if k == "remaining_units" else 0) for k in names}
    a6 = raw.get("a6_budget")
    if continuous:
        ledger = continuous_budget(raw, scope, now, interval, stage.get("ok") is False)
        out.update(profile="continuous", a6_budget=ledger, poll_interval_seconds=interval,
                   read_status=ledger["read_status"])
        poll = document(state / "price-watch.json")
        if (poll.get("profile"), poll.get("model")) == ("continuous", pool.model):
            ptime = instant(poll.get("observed_at"))
            changed = instant(poll.get("changed_at"))
            period = integer(poll.get("interval_seconds"), 1)
            out["price_watch"] = dict(as_of=stamp(ptime), changed_at=stamp(changed) if ptime and changed and changed <= ptime else None,
                                      interval_seconds=period, observed_pins=integer(poll.get("observed_pins")),
                                      status=reading_status(ptime, period, now))
        out.pop("funding", None)
        out["depleted_suppliers"] = [int(sid) for sid, row in ledger["accounts"].items()
                                     if row["unlimited_quota"] is False and row["remaining_units"] is not None
                                     and row["remaining_units"] <= 0]
    elif isinstance(a6, dict):
        enrolled = {str(row["supplier_id"]) for row in scope.values()}
        out["a6_budget"]["accounts"] = {
            sid: {**{k: integer(row.get(k), -(2**53 - 1) if k == "remaining_units" else 0)
                     for k in ("used_units", "remaining_units", "allocated_lifetime_units")},
                  "phase": enum(row.get("phase"), ("pending",))}
            for sid, row in (a6.get("accounts") or {}).items() if isinstance(row, dict)
            and (sid in enrolled or sid == str(out["candidate_supplier_id"]) and row.get("phase") == "pending")
        }
    native = raw.get("native_quotas")
    if isinstance(native, dict):
        accounts = {}
        for sid, row in (native.get("accounts") or {}).items():
            if not isinstance(row, dict):
                continue
            aid = integer(row.get("account_id"), 1)
            if aid in scope and sid == str(scope[aid]["supplier_id"]):
                limit, used = money(row.get("limit_usd")), money(row.get("used_usd"))
                accounts[sid] = {"account_id": aid, "concurrency": integer(row.get("concurrency")),
                                 "limit_usd": float(limit) if limit is not None else None,
                                 "used_usd": float(used) if used is not None else None}
        envelope = money(native.get("native_account_quota_usd"))
        out["native_quotas"] = {"accounts": accounts, "changes": integer(native.get("changes")),
                                "state": enum(native.get("state"), ("verified", "native_budget_exhausted", "awaiting_verified_native_channel_commit")),
                                "native_account_quota_usd": float(envelope) if envelope is not None else None}
    market = raw.get("market_plan")
    if isinstance(market, dict):
        summary = {k: integer(market.get(k)) for k in ("market_listings", "eligible_suppliers")}
        summary.update(market_asof=stamp(market.get("market_asof")), feasible=(
            market.get("feasible") if type(market.get("feasible")) is bool else None),
            reason=enum(market.get("reason"), (*actions, "new_merchant_selected")))
        summary['comparison_metric'] = enum(market.get('comparison_metric'),('objective_per_expected_delivery','usd_per_expected_delivery'))
        for k in ("owned_usable_forecast_per_hour", "full_usable_forecast_per_hour",
                  "owned_minimum_outage_service_per_hour", "full_minimum_outage_service_per_hour",
                  "owned_primary_usd_per_expected_delivery", "full_primary_usd_per_expected_delivery",
                  "owned_primary_objective_per_expected_delivery", "full_primary_objective_per_expected_delivery",
                  "owned_worst_outage_objective_per_expected_delivery", "full_worst_outage_objective_per_expected_delivery"):
            summary[k] = number(market.get(k))
        for k in ("owned_continuity_state", "full_continuity_state"):
            summary[k] = enum(market.get(k), ("protected", "degraded"))
        for k in ("primary_saving_fraction", "worst_outage_saving_fraction", "primary_objective_improvement_fraction",
                  "worst_outage_objective_improvement_fraction"):
            n = market.get(k)
            summary[k] = n if type(n) in (int, float) and math.isfinite(n) and -1e10 <= n <= 1 else None
        for k in ("base_weights", "peak_weights"):
            summary[k] = {sid: n for sid, n in (market.get(k) or {}).items()
                          if re.fullmatch(r"[1-9][0-9]{0,15}", sid) and number(n) is not None and n <= 1}
        summary["selected_bindings"] = {
            sid: ids for sid, ids in (market.get("selected_bindings") or {}).items() if sid in summary["peak_weights"]
            and isinstance(ids, list) and len(ids) == 2 and all(integer(i, 1) is not None for i in ids)
        }
        out["market_plan"] = summary
    return out
