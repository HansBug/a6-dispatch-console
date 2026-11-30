"""Read the monitor's exact-model attempts and independently settled A6 charges."""

import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path

from dispatch import billing_join, optimize
from dispatch.dispatch_config import ACTIVE_MODEL
from dispatch.portfolio.registry import key_for

OUTCOMES = {"success", "response_failed", "incomplete", "upstream_error", "transport_error", "upstream_abort"}
EXTERNAL_FAULTS = {"operator", "customer", "ingress", "site_egress", "platform_outage"}


def _rows(path):
    if path.is_file():
        with path.open("rb") as stream:
            for line in stream:
                if line.strip():
                    yield json.loads(line)


def read_samples(state_root, model, protocol, end, hours):
    """The enriched journal owns attempt metrics. Ops only adds unmirrored provider errors."""
    root = Path(state_root)
    folder = root / "models" / key_for(model)
    # The single-model pre-migration monitor did not annotate protocol.
    legacy = model == ACTIVE_MODEL and protocol == "responses"
    start = end - hours * 3600
    samples, native_refs, conflicts = {}, set(), set()
    for name in ("enriched.jsonl", "health-attempts.jsonl"):
        path = folder / name
        if not path.is_file() and legacy:
            path = root / name
        for row in _rows(path):
            if (
                not isinstance(row, dict)
                or row.get("model") != model
                or row.get("protocol", "responses" if path.parent == root and legacy else None) != protocol
                or not all(
                    type(row.get(k)) is int and row[k] > 0
                    for k in ("supplier_id", "channel_id", "listing_id")
                )
            ):
                continue
            rid = row.get("request_id")
            join = row.get("billing_join") or {}
            if (
                not billing_join.identifier(rid)
                or not isinstance(join, dict)
                or join.get("count_attempt") is False
                or not (
                    row.get("outcome") in OUTCOMES
                    or row.get("source") == "sub2api_usage"
                    and row.get("outcome") == "unknown"
                )
                or row.get("upstream_attempted") is False
                or row.get("fault_scope") in EXTERNAL_FAULTS
                or row.get("http_status") in (401, 403)
                or not row.get("fault_scope")
                and row.get("http_status") in (400, 404, 405, 409, 413, 422)
            ):
                continue
            try:
                at = optimize.ts(row["ts"])
            except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
                continue
            if not start <= at <= end:
                continue
            if name == "health-attempts.jsonl":
                ref = row.get("native_ref_sha256")
                if (
                    row.get("source") != "sub2api_ops"
                    or row.get("fault_scope") != "provider"
                    or row["outcome"] == "success"
                    or ref
                    and (row.get("account_id"), ref) in native_refs
                ):
                    continue
            elif row.get("source") not in ("sub2_native", "legacy_edge", "sub2api_usage"):
                continue
            # Native references in the settlement journal are hashed before it is written.
            for ref in (rid, hashlib.sha256(rid.encode()).hexdigest()):
                native_refs.add((row.get("account_id"), ref))
            if rid in samples:
                before = samples[rid]
                if any(
                    before.get(k) != row.get(k)
                    for k in ("supplier_id", "channel_id", "listing_id", "account_id")
                ):
                    conflicts.add(rid)
                elif row["source"] != before["source"] and "sub2api_usage" in (
                    row["source"],
                    before["source"],
                ):
                    if before["source"] == "sub2api_usage":
                        samples[rid] = row
                elif before["outcome"] != row["outcome"]:
                    conflicts.add(rid)
                continue
            samples[rid] = row

    def receipt(row):
        join = row.get("billing_join") or {}
        key = join.get("a6_request_sha256")
        if (
            join.get("status") == "verified"
            and join.get("settlement") in ("incremental", "exported_detail")
            and type(row.get("account_id")) is int
            and join.get("native_account_id") == row["account_id"]
            and type(row.get("token_id")) is int
            and join.get("token_id") == row["token_id"]
            and join.get("actual_channel_id") == row["channel_id"]
            and join.get("fallback_used") is False
            and billing_join.identifier(key)
        ):
            return row["token_id"], key
        return None

    valid = [row for rid, row in samples.items() if rid not in conflicts]
    charges = Counter(receipt(row) for row in valid)
    by_binding = defaultdict(list)
    for row in valid:
        proof = receipt(row)
        join = row.get("billing_join") or {}
        row = dict(row, verified_receipt=bool(proof and charges[proof] == 1))
        if "cost_usd" in join and not row["verified_receipt"]:
            # Two native attempts may not independently claim the same A6 debit.
            row = dict(row, billing_join={k: v for k, v in join.items() if k != "cost_usd"})
        by_binding[(row["channel_id"], row["listing_id"], row["supplier_id"])].append(row)
    return by_binding
