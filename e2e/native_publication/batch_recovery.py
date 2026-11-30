"""Resume legacy buyer orders in an independent, closed native group."""

import hashlib
import json
import os
import time
from unittest.mock import patch

from buyer_http import BuyerFixture, BuyerHTTPError
from catalog import Product
from gateway import check


class RecoveryIssuer(BuyerFixture):
    def __init__(self, product, access):
        super().__init__([product], access)
        self.history = []
        self.unconfirmed_name = None
        self.unconfirmed_replies = iter(
            [
                (409, "token_batch_unconfirmed"),
                (503, "token_batch_write_failed"),
                (409, "token_batch_unconfirmed"),
            ]
        )

    def api(self, method, path, query, body, headers):
        if (method, path) == ("GET", "/api/token/search"):
            result = super().api(method, path, query, body, headers)
            self.history.append({"name": query["keyword"], "found": result["total"]})
            return result
        if (method, path) == ("POST", "/api/token/batch-create"):
            name = body["tokens"][0]["name"]
            event = {"name": name, "key": headers["Idempotency-Key"], "body": body}
            self.history.append(event)
            try:
                if name == self.unconfirmed_name:
                    raise BuyerHTTPError(*next(self.unconfirmed_replies))
                result = super().api(method, path, query, body, headers)
            except BuyerHTTPError as exc:
                event.update(http=exc.status, code=exc.code)
                raise
            event["http"] = 200
            return result
        return super().api(method, path, query, body, headers)


def exercise_batch_recovery(probe, access):
    from dispatch import a6_bind, a6_provision, native_pool
    from dispatch.dispatch_config import native_origin
    from dispatch.exposure import buyer, native
    from dispatch.exposure.controller import Exposure
    from dispatch.publisher.exposure import credentials, reconcile_exposure

    product = Product("fixture-batch-recovery", "responses", (701, 702))
    with RecoveryIssuer(product, access) as issuer, patch.object(a6_bind, "BASE", issuer.origin):
        worker = Exposure(
            os.environ["A6_EXPOSURE_PRIVATE_DIR"],
            os.environ["A6_EXPOSURE_STATE_DIR"],
            product.model,
            product.protocol,
            owner="77",
            buyer=a6_bind.API("77", access),
            admin=native_pool.Admin(native_origin(), credentials=credentials()),
        )
        worker.read()
        native.dedicated(
            worker.admin, worker.record, worker.save, product.model, product.protocol
        )
        rows = [issuer.allocation_row(sid, 0.5) for sid in product.supplier_ids]
        order_ids = [buyer.identity(row) for row in rows]
        now = int(time.time())
        # A pre-upgrade order has an attempt timestamp and its original key, but no batch format or receipt.
        for row in rows:
            tx = worker.transaction(row)
            tx["attempted_at"] = now - 60
        worker.save()
        historical = worker.record["bindings"]
        invalid, uncertain = [historical[k] for k in order_ids]
        issuer.unconfirmed_name = uncertain["item"]["name"]
        recovery = {
            "model": product.model,
            "protocol": product.protocol,
            "attempt_id": 1,
            "asof": now,
            "expires_at": now + 900,
            "enrollment_targets": rows,
        }
        group = worker.record["group_id"]
        channel = worker.record["channel_id"]

        def run():
            return reconcile_exposure(
                product.model,
                product.protocol,
                True,
                None,
                None,
                group_id=group,
                channel_id=channel,
                recovery=recovery,
            )

        def retry_due():
            # Advance only this fixture's retry timer. Each invocation reloads the actual private journal.
            state = a6_provision.private_read(worker.path)
            for order in state["preparation_orders"].values():
                order["retry_at"] = 0
            a6_provision.store_private(worker.path, state, replace=True)
            return run()

        def accounts():
            return probe.admin.manage("GET", f"/accounts?group={group}&page=1&page_size=100")[
                "items"
            ]

        def writes(tx):
            return [e for e in issuer.history if e["name"] == tx["item"]["name"] and "key" in e]

        check(not accounts(), "the recovery group starts without native accounts")
        first = run()
        check(
            first["effective"] is False
            and not issuer.tokens
            and not issuer.pins
            and not accounts(),
            "neither failed legacy order created a token, pin or native account",
        )
        state = a6_provision.private_read(worker.path)["bindings"]
        blocked = state[order_ids[0]]
        rejection = blocked["batch_rejection"]
        (original,) = writes(invalid)
        digest = hashlib.sha256(
            json.dumps(original["body"], sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        check(
            original["key"] == rejection["key"] == invalid["id"]
            and original["http"] == rejection["http_status"] == 400
            and original["code"] == rejection["code"] == "token_batch_invalid"
            and rejection["body_sha256"] == digest
            and rejection["observed_at"] >= now
            and "corrected_batch" not in blocked,
            "the private rejection matches the HTTP code, original key and received request parameters",
        )
        check(
            "batch_rejection" not in state[order_ids[1]],
            "an ambiguous HTTP reply cannot authorize correction",
        )

        ready = retry_due()
        settled = retry_due()
        state = a6_provision.private_read(worker.path)["bindings"]
        repaired, unresolved = [state[k] for k in order_ids]
        original, corrected = writes(invalid)
        old_item, new_item = original["body"]["tokens"][0], corrected["body"]["tokens"][0]
        check(
            old_item["routing_allow_fallback"] is False
            and {k: v for k, v in old_item.items() if k != "routing_allow_fallback"} == new_item,
            "the corrected token keeps its exact name and all supported parameters",
        )
        check(
            corrected["http"] == 200
            and corrected["key"] == repaired["corrected_batch"]["key"] != original["key"]
            and repaired["id"] == original["key"]
            and repaired["batch_rejection"] == rejection,
            "the corrected HTTP request has a new key and the original receipt survives restart",
        )
        between = issuer.history[
            issuer.history.index(original) + 1 : issuer.history.index(corrected)
        ]
        lookups = [e for e in between if e["name"] == old_item["name"] and "found" in e]
        check(
            len(lookups) >= 2 and all(e["found"] == 0 for e in lookups),
            "correction is preceded by a fresh empty lookup and its second exact-name check",
        )
        ambiguous = writes(uncertain)
        check(
            [a["http"] for a in ambiguous] == [409, 503, 409]
            and all(
                a["key"] == uncertain["id"] and a["body"] == ambiguous[0]["body"]
                for a in ambiguous
            )
            and not {"batch_rejection", "corrected_batch", "token_id", "account_id"}
            & unresolved.keys(),
            "unknown and temporary replies preserve the original key and complete legacy request",
        )
        (account,) = accounts()
        tid = repaired["token_id"]
        check(
            account["id"] == repaired["account_id"]
            and issuer.receipts == {corrected["key"]: tid}
            and set(issuer.tokens) == set(issuer.pins) == issuer.route_readbacks == {tid},
            "restart produced exactly one model-scoped token, verified pin and native account",
        )
        head = probe.admin.manage("GET", f"/channels/{channel}")["features_config"][
            "a6_dispatch"
        ]["models"][product.model]
        expected = dict(zip(product.supplier_ids, ("ready", "pending")))
        check(
            all(
                {e["supplier_id"]: e["state"] for e in report["enrollment"]} == expected
                for report in (ready, settled)
            ),
            "only the corrected order is ready",
        )
        check(
            ready["effective"] is False
            and settled["effective"] is False
            and not head["enabled"]
            and not head["account_ids"],
            "the isolated recovery group remained closed to inference",
        )
        return {
            "original_http": original["http"],
            "original_code": rejection["code"],
            "original_body_sha256": digest,
            "exact_empty_name_checks_before_correction": len(lookups),
            "correction_http": corrected["http"],
            "separate_idempotency_keys": corrected["key"] != original["key"],
            "ambiguous_http": [a["http"] for a in ambiguous],
            "ambiguous_distinct_keys": len({a["key"] for a in ambiguous}),
            "issued": len(issuer.tokens),
            "pins": len(issuer.pins),
            "native_accounts": 1,
            "effective": settled["effective"],
        }
