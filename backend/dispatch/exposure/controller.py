"""Recoverable execution of a catalog model's desired exposure and persisted procurement plan."""

import contextlib
import hashlib
import os
import time
from pathlib import Path

from dispatch import a6_bind as bind
from dispatch import a6_provision as provision
from dispatch import native_pool as np
from dispatch import reconcile as rc
from dispatch.procurement import store
from . import buyer as purchasing
from . import native
from . import preparation
from .native import Pending, require


class Guarded:
    def __init__(self, api, guard, budget):
        self.api, self.guard, self.budget = api, guard, budget

    def call(self, method, path, *args, **kwargs):
        self.budget()
        if method != "GET" and (method, path) != ("POST", provision.REVEAL):
            self.guard()
        return self.api.call(method, path, *args, **kwargs)

    def pages(self, path, **query):
        self.budget()
        return self.api.pages(path, **query)


def result(effective=None, status="pending", reason=None, **fields):
    return {
        "effective": effective,
        "status": status,
        "reason": reason,
        "group_id": None,
        "channel_id": None,
        "applied_plan_id": None,
        "applied_revision": None,
        "accounts": [],
        **fields,
    }


class Exposure:
    def __init__(
        self,
        private,
        state,
        model,
        protocol,
        *,
        buyer,
        admin,
        owner,
        guard=None,
        primary=False,
        group_id=None,
        channel_id=None,
        legacy_root=None,
        on_applied=None,
    ):
        self.model, self.protocol = np.model_name(model), protocol
        np.protocol_profile(protocol)
        self.slug = hashlib.sha256(model.encode()).hexdigest()
        self.private, self.state = Path(private), Path(state)
        self.path = self.private / (self.slug + ".json")
        self.guard = guard
        self.on_applied = on_applied
        self.owner = str(owner)
        self.buyer = Guarded(buyer, self.check, self.check_budget)
        self.admin = Guarded(admin, self.check, self.check_budget)
        self.primary, self.gid, self.cid = primary, group_id, channel_id
        self.legacy_root = Path(legacy_root) if legacy_root else None
        self.window, self.record, self.probe_gid = None, {}, None
        self.preparation_deadline = None
        self.invalidated = False

    def check_budget(self):
        if self.preparation_deadline is not None and time.monotonic() >= self.preparation_deadline:
            raise preparation.PreparationTimeout()

    def check(self):
        self.check_budget()
        if self.guard is not None:
            try:
                current = self.guard()
            except Exception:
                raise Pending("superseded") from None
            require(current is not False, "superseded")
        if self.window is not None:
            native.check_window(self.window)
        if self.probe_gid:
            native.supported_group(self.admin.api, self.record.get("group_id") or self.probe_gid)

    def save(self):
        provision.store_private(self.path, self.record, replace=True)

    def read(self):
        sources = {
            "buyer_origin": bind.BASE,
            "native_origin": getattr(self.admin.api, "base", None),
            "inference_base": np.A6_BASE_URL,
        }
        if self.path.exists():
            self.record = provision.private_read(self.path)
            require(self.record.get("sources") == sources, "ownership_conflict")
        else:
            self.record = {
                "version": 1,
                "owner": self.owner,
                "model": self.model,
                "protocol": self.protocol,
                "sources": sources,
                "bindings": {},
                "proofs": {},
            }
        require(
            self.record.get("version") == 1
            and self.record.get("owner") == self.owner
            and self.record.get("model") == self.model,
            "ownership_conflict",
        )
        # Unpublished models can switch their catalog protocol. Published IDs identify a particular native group.
        if self.record.get("protocol") != self.protocol:
            require(
                not self.record.get("group_started") and not self.record.get("group_id"), "ownership_conflict"
            )
            self.record["protocol"] = self.protocol
        for configured, field in ((self.gid, "group_id"), (self.cid, "channel_id")):
            require(
                not configured or not self.record.get(field) or self.record[field] == configured,
                "ownership_conflict",
            )
        if not self.primary and (self.gid or self.cid):
            require(
                (not self.gid or self.record.get("group_id") == self.gid)
                and (not self.cid or self.record.get("channel_id") == self.cid),
                "ownership_conflict",
            )

    def receipt(self, head, *, reason=None):
        allowed = head["enabled"]
        accounts = []
        for tx in self.record["bindings"].values():
            if not tx.get("bound"):
                continue
            aid = tx["account_id"]
            member = (head.get("members") or {}).get(str(aid), {})
            proof = self.record.get("proofs", {}).get(head["revision"], {}).get(str(aid), {})
            prepared = self.record.get("binding_checks", {}).get(purchasing.identity(tx["candidate"]), {})
            pending_proof = (
                prepared.get("proof", {}) if prepared.get("state") == "verified" and not member else {}
            )
            accounts.append(
                {
                    **tx["candidate"],
                    "model": self.model,
                    "account_id": aid,
                    "token_id": tx["token_id"],
                    "share": member.get("share", 0),
                    "state": member.get("state", "excluded"),
                    "role": member.get("role", "standby"),
                    "pin_verified_at": None,
                    **pending_proof,
                    **proof,
                    "applied_revision": head["revision"] if proof else None,
                }
            )
        return result(
            allowed,
            "open" if allowed else "closed",
            reason,
            group_id=self.record["group_id"],
            channel_id=self.record["channel_id"],
            applied_plan_id=head.get("plan_id") if allowed else None,
            applied_revision=head["revision"],
            accounts=sorted(accounts, key=lambda r: r["account_id"]),
        )

    def write_scope(self, report):
        self.state.mkdir(mode=0o700, parents=True, exist_ok=True)
        doc = {
            "version": 1,
            "model": self.model,
            "protocol": self.protocol,
            "native_protocol": np.NATIVE_PROTOCOL[self.protocol],
            "verified_at": rc.stamp(rc.now_utc()),
            "preparation": {
                "version": 1,
                "checked_at": rc.stamp(rc.now_utc()),
                "bindings": preparation.bindings(self),
                "candidates": report.get("enrollment", []),
                "bootstrap_pending": report.get("bootstrap_pending") is True,
            },
            **{k: report[k] for k in ("gate_enabled", "preparation_plan_id") if k in report},
            **{
                k: report[k]
                for k in (
                    "group_id",
                    "channel_id",
                    "effective",
                    "applied_plan_id",
                    "applied_revision",
                    "accounts",
                )
            },
        }
        store.write(self.state / (self.slug + ".json"), doc)

    def old(self):
        gid, cid = self.record.get("group_id"), self.record.get("channel_id")
        if not gid or not cid:
            return None
        group = native.supported_group(self.admin, gid)
        np.check_group(group, [], self.model, protocol=self.protocol)
        require(group.get("id") == gid, "ownership_conflict")
        return native.checked_channel(self.admin, self.model, self.protocol, gid, cid)[1]

    def held(self, tx, *, enable):
        """Block an owned route immediately if its executable binding drifts. Preserve operator holds."""
        aid = tx.get("account_id")
        if not tx.get("bound") or not aid:
            return
        row = self.admin.call("GET", f"/admin/accounts/{aid}")
        binding = np.inspect_account(row, self.model, rc.now_utc(), protocol=self.protocol)
        target = tx["candidate"]
        require(
            row.get("group_ids") == [self.record["group_id"]]
            and all(binding[k] == target[k] for k in np.IDENTITY),
            "ownership_conflict",
        )
        existing = (row.get("extra") or {}).get("a6_dispatch_health")
        if enable:
            if not existing or existing.get("source") != "procurement-proof-v1":
                return
            value = None
        else:
            if existing and existing.get("source") != "procurement-proof-v1":
                if native.when(existing["until"]) > rc.now_utc():
                    return
            value = {
                "version": 1,
                "source": "procurement-proof-v1",
                "model": self.model,
                **target,
                "until": "9999-12-31T23:59:59Z",
            }
        if value != existing:
            native.update_account(self.admin, aid, extra={"a6_dispatch_health": value})
            after = self.admin.call("GET", f"/admin/accounts/{aid}")
            require((after.get("extra") or {}).get("a6_dispatch_health") == value, "native_unavailable")

    def verify(self, row, tx, *, enroll, read_only=False):
        try:
            key, proof = purchasing.proof(
                self.buyer, self.owner, self.model, self.protocol, row, tx, self.save, confirm=not read_only
            )
            gid = self.record["group_id"]
            account = (
                native.ensure_account(self.admin, self.model, self.protocol, gid, tx, key, self.save)
                if enroll
                else native.inspect(
                    self.admin, self.model, self.protocol, tx["account_id"], tx["candidate"], key, gid
                )
            )
            hold = (account.get("extra") or {}).get("a6_dispatch_health")
            if hold and hold.get("source") != "procurement-proof-v1":
                require(native.when(hold["until"]) <= rc.now_utc(), "native_member_unavailable")
            require(np.available_now(account, self.model, rc.now_utc()), "native_member_unavailable")
        except preparation.FAILURES as exc:
            preparation.remember(self, tx, error=exc)
            if (
                tx.get("bound")
                and self.preparation_deadline is None
                and isinstance(exc, Pending)
                and str(exc) in ("price_changed", "binding_unverified", "native_member_unavailable")
            ):
                self.invalidated = True
            if (
                not read_only
                and isinstance(exc, Pending)
                and str(exc) in ("price_changed", "binding_unverified")
            ):
                self.held(tx, enable=False)
            raise
        preparation.remember(self, tx, proof=proof)
        return proof

    def transaction(self, row):
        name = purchasing.identity(row)
        checks = self.record.get("binding_checks", {})
        incumbent = self.record["bindings"].get(name)
        if incumbent and incumbent.get("bound"):
            return incumbent
        for other_name, other in self.record["bindings"].items():
            if other_name == name or other["candidate"]["supplier_id"] != row["supplier_id"]:
                continue
            if other.get("bound"):
                require(checks.get(other_name, {}).get("state") == "unavailable", "incumbent_binding")
            elif other.get("inherited") or other.get("attempted_at"):
                raise Pending("binding_unverified")
        if name not in self.record["bindings"]:
            self.record["bindings"][name] = purchasing.new_record(self.model, row)
            self.save()
        return self.record["bindings"][name]

    def publish(self, plan_id, plan, old):
        gid, cid = self.record["group_id"], self.record["channel_id"]
        observed, expires = native.check_window(plan)
        selected = []
        eligible = {}
        proofs = {}
        rows = plan["accounts"]
        for row in rows:
            tx = self.transaction(row)
            if not tx.get("bound"):
                self.verify(row, tx, enroll=True)
            member = {**row, "model": self.model, "account_id": tx["account_id"]}
            selected.append(member)
            eligible[(self.model, row["supplier_id"])] = member
        drains = []
        for row in plan.get("draining_accounts", []):
            tx = self.record["bindings"].get(purchasing.identity(row))
            require(tx and tx.get("bound"), "binding_unverified")
            # Only an independently verified quote and pin may continue serving conversations.
            previous = self.record.get("proofs", {}).get(old["revision"], {}).get(str(tx["account_id"]))
            require(previous, "binding_unverified")
            billable = {**previous, **row}
            proofs[str(tx["account_id"])] = self.verify(billable, tx, enroll=False)
            member = {**row, "model": self.model, "account_id": tx["account_id"]}
            drains.append(member)
            eligible[(self.model, row["supplier_id"])] = member
        checked = rc.validate_plan(
            {**plan, "accounts": selected, "draining_accounts": drains},
            eligible,
            expected_protocol=self.protocol,
        )
        members = {}
        for row in [*checked["accounts"], *drains]:
            available = row in checked["accounts"]
            member = {k: row[k] for k in np.IDENTITY}
            member.update(
                share=row["share"] if available else 0,
                role=row["role"] if available else "standby",
                state="selected" if available else "draining",
                domain=row.get("domain", str(row["supplier_id"])),
            )
            if available and checked.get("continuity_first"):
                member["capacity_per_hour"] = row["capacity_per_hour"]
            members[str(row["account_id"])] = member
        head = {
            k: checked[k]
            for k in (
                "merchant_cap",
                "failovers",
                "continuity_first",
                "continuity_state",
                "normal_merchant_cap",
                "usable_forecast_per_hour",
                "requested_forecast_per_hour",
            )
            if k in checked
        }
        head.update(
            enabled=True,
            feasible=True,
            protocol=np.NATIVE_PROTOCOL[self.protocol],
            plan_id=plan_id,
            group_id=gid,
            account_ids=sorted(map(int, members)),
            members=members,
            observed_at=observed,
            expires_at=expires,
        )
        head["revision"] = rc.revision([self.model, head])
        require(
            not old.get("plan_id") or native.when(observed) >= native.when(old["observed_at"]), "stale_plan"
        )
        native.stage(self.admin, self.model, self.protocol, gid, self.record["bindings"].values(), old, head)
        # A slow registration cannot commit an outdated price/pin/credential or a superseded catalog generation.
        for row in rows:
            tx = self.record["bindings"][purchasing.identity(row)]
            proofs[str(tx["account_id"])] = self.verify(row, tx, enroll=False)
        self.check()
        self.record["proofs"] = {k: v for k, v in self.record["proofs"].items() if k == old["revision"]}
        self.record["proofs"][head["revision"]] = proofs
        self.save()
        committed = native.commit(self.admin, self.model, self.protocol, gid, cid, old, head)
        # Clear a publisher quarantine only after this exact, freshly proved plan is the visible head.
        for row in rows:
            self.held(self.record["bindings"][purchasing.identity(row)], enable=True)
        self.check()
        return preparation.prepare(self, committed, plan)

    def reconcile(self, desired, plan_id, plan, recovery):
        self.check()
        # A stock gateway stores arbitrary channel JSON too. Only this binary-computed admin field
        # proves that the server interprets it. Never send buyer credentials to an unverified route.
        if (not self.primary or self.legacy_root is not None) and (
            desired or self.record.get("group_started") or self.gid
        ):
            self.probe_gid = self.record.get("group_id") or self.gid
            if not self.probe_gid:
                groups = self.admin.pages("/admin/groups")
                if groups:
                    self.probe_gid = groups[0]["id"]
            if self.probe_gid:
                native.supported_group(self.admin, self.probe_gid)
        if self.primary:
            from .legacy import adopt, legacy_status

            if self.legacy_root is None:
                require(not self.record.get("adopted"), "ownership_conflict")
                return legacy_status(self)
            if not self.record.get("adopted"):
                require(recovery is None, "ownership_conflict")
                adopt(self)
        if not desired:
            if not self.record.get("group_started") and not self.record.get("group_id"):
                return result(False, "closed")
            # After a transport failure the private intent can precede ID readback. Discover it without issuing keys.
            _, head = native.dedicated(
                self.admin, self.record, self.save, self.model, self.protocol, create=False
            )
            if head is None:
                return result(False, "closed")
            if head["enabled"]:
                head = native.commit(
                    self.admin,
                    self.model,
                    self.protocol,
                    self.record["group_id"],
                    self.record["channel_id"],
                    head,
                    native.closed_head(self.model, self.protocol, self.record["group_id"]),
                )
            report = self.receipt(head, reason="closed_inflight_possible")
            self.write_scope(report)
            return report
        if recovery is not None:
            require(
                plan is None
                and plan_id is None
                and isinstance(recovery, dict)
                and recovery.get("model") == self.model
                and recovery.get("protocol") == self.protocol
                and isinstance(recovery.get("attempt_id"), (int, str))
                and str(recovery["attempt_id"]).isascii()
                and str(recovery["attempt_id"]).isdigit()
                and int(recovery["attempt_id"]) > 0,
                "plan_unavailable",
            )
            native.check_window(recovery)
            self.window = recovery
            head = self.old()
            require(head is not None and bool(self.record.get("bindings")), "ownership_conflict")
            try:
                native.verify_slots(self.admin, self.model, self.protocol, head)
            except (ValueError, KeyError, TypeError, OSError):
                # A missing incumbent account can itself be the reason to prepare a replacement.
                # The protected group and channel were read, but this old allocation has no full slot proof.
                head = {**head, "plan_id": None}
            return preparation.prepare(self, head, recovery, recovery_id=recovery["attempt_id"])
        require(
            isinstance(plan_id, str)
            and plan_id
            and isinstance(plan, dict)
            and plan.get("model") == self.model
            and plan.get("protocol") == self.protocol
            and plan.get("feasible", True) is True
            and bool(plan.get("accounts")),
            "plan_unavailable",
        )
        native.check_window(plan)
        self.window = plan
        # Validate the proposed commercial identities and weights before an account ID exists.
        targets = bind.load_targets(plan)
        preview = {
            (self.model, t["supplier_id"]): {**t, "model": self.model, "account_id": None} for t in targets
        }
        for r in plan.get("draining_accounts", []):
            preview[(self.model, r["supplier_id"])] = {**r, "model": self.model, "account_id": None}
        rc.validate_plan(plan, preview, expected_protocol=self.protocol)
        require(all(t.get("approved_quote") for t in targets), "plan_unavailable")
        _, old = native.dedicated(self.admin, self.record, self.save, self.model, self.protocol)
        self.probe_gid = self.record["group_id"]
        return self.publish(plan_id, plan, old)

    def run(self, desired, plan_id, plan, *, recovery=None):
        self.job_deadline = time.monotonic() + int(os.getenv("A6_EXPOSURE_TIMEOUT_SECONDS", "180")) - 3
        self.invalidated = False
        self.window, self.probe_gid = None, None
        self.private.mkdir(mode=0o700, parents=True, exist_ok=True)
        provision.check_private(self.private, directory=True)
        try:
            with rc.writer_lock(self.private / self.slug), contextlib.ExitStack() as locks:
                self.read()
                if self.primary and self.legacy_root is not None:
                    from .legacy import legacy_locks

                    legacy_locks(locks, self)
                try:
                    return self.reconcile(desired, plan_id, plan, recovery)
                except (Pending, ValueError, bind.Blocked, KeyError, OSError, TypeError) as exc:
                    self.window = None
                    reason = preparation.reason(exc)
                    if reason == "superseded":
                        return result(reason=reason)
                    try:
                        head = self.old()
                        if head is not None:
                            native.verify_slots(self.admin, self.model, self.protocol, head)
                            report = self.receipt(head)
                            report.update(status="degraded" if head["enabled"] else "pending", reason=reason)
                            if (
                                desired
                                and not head["enabled"]
                                and any(b["state"] == "verified" for b in preparation.bindings(self))
                            ):
                                report["bootstrap_pending"] = True
                            self.write_scope(report)
                            if self.invalidated:
                                report["replan_required"] = True
                            return report
                    except (ValueError, KeyError, TypeError, OSError):
                        pass
                    return result(
                        reason=reason,
                        group_id=self.record.get("group_id"),
                        channel_id=self.record.get("channel_id"),
                    )
        except (ValueError, bind.Blocked, OSError, KeyError, TypeError) as exc:
            reason = str(exc) if isinstance(exc, Pending) else "ownership_conflict"
            return result(reason=reason, group_id=self.gid, channel_id=self.cid)
