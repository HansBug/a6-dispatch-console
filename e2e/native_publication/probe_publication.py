"""Publish through the console worker, then submit ordinary JSON/SSE calls to the real Go gateway."""

import collections
import json
import os
import secrets
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from batch_recovery import exercise_batch_recovery
from buyer_http import BuyerFixture
from catalog import CHAT, LEGACY, MESSAGES, RESPONSES
from cooldown import exercise_cooldown
from gateway import Scope, check, price_card, records
from legacy import migrate
from probe import Probe, request_body


def exercise(probe, fixture):
    # Import after configuring the buyer management origin. The inference origin is the TLS supplier's separate DNS alias.
    from dispatch.publisher.exposure import reconcile_exposure

    def apply(product, desired, generation, plan, scope=None):
        protocol = (
            "chat" if product.protocol == "chat_completions" else product.protocol
        )
        where = {"group_id": scope.group, "channel_id": scope.channel} if scope else {}
        report = reconcile_exposure(
            product.model,
            protocol,
            desired,
            generation,
            plan,
            verify_absence=not desired and bool(scope),
            **where,
        )
        check(
            report["status"] == ("open" if desired else "closed")
            and report["effective"] is desired,
            f"{product.protocol} native publication/readback {report['status']} ({report['reason']})",
        )
        if desired:
            check(
                report["applied_plan_id"] == generation and report["applied_revision"],
                f"{product.protocol} readback matches stored plan ID",
            )
        return report

    products = [RESPONSES, CHAT, MESSAGES]
    shares = [0.75, 0.25, 0.5]
    legacy = Scope(probe.admin, LEGACY)
    for product, share in zip(products, shares):
        apply(product, False, None, None)
        check(
            not any(
                t["model_limits"] == product.model for t in fixture.tokens.values()
            ),
            "default closed without buyer keys",
        )
        original = fixture.plan(product, share)
        opened = apply(product, True, "first-" + product.model, original)
        scope = SimpleNamespace(
            group=opened["group_id"],
            channel=opened["channel_id"],
            accounts={a["supplier_id"]: a["account_id"] for a in opened["accounts"]},
            revision=opened["applied_revision"],
            product=product,
        )
        probe.scopes[product] = scope
        before = sorted(scope.accounts.values())
        replay = apply(product, True, "first-" + product.model, original, scope)
        check(
            replay["applied_revision"] == scope.revision
            and [a["account_id"] for a in replay["accounts"]] == before,
            "idempotent worker replay",
        )
        # Set the fixture's local retail prices so native usage and customer balances reconcile independently.
        probe.admin.manage(
            "PUT",
            f"/channels/{scope.channel}",
            {"model_pricing": [price_card(product)]},
        )
    probe.buyer = probe.admin.user("publisher-buyer", probe.scopes.values())
    probe.keys = {p: probe.admin.key(probe.buyer, s) for p, s in probe.scopes.items()}
    for product, share in zip(products, shares):
        scope = probe.scopes[product]
        check(
            probe.models(product) == [product.model], "native listing after publication"
        )
        counts = collections.Counter()
        for i in range(8):
            row = probe.post(
                product,
                body=request_body(
                    product, f"first {product.model} session {i}", stream=bool(i % 2)
                ),
            )
            counts[row["sid"]] += 1
        a, b = product.supplier_ids
        check(
            counts[a] == round(8 * share) and counts[b] == round(8 * (1 - share)),
            f"{product.protocol} weighted first sessions {dict(counts)}",
        )
        close = apply(product, False, None, None, scope)
        scope.revision = close["applied_revision"]
        check(probe.models(product) == [], "native listing after closure")
        before = len(records())
        probe.post(product, status=503)
        check(len(records()) == before, "closed group reached supplier")
        other = products[(products.index(product) + 1) % len(products)]
        probe.post(other)
        replan = fixture.plan(product, 1)
        opened = apply(product, True, "reopened-" + product.model, replan, scope)
        scope.revision = opened["applied_revision"]
        check(
            scope.group == opened["group_id"]
            and scope.channel == opened["channel_id"]
            and scope.accounts
            == {r["supplier_id"]: r["account_id"] for r in opened["accounts"]},
            "stable native registration",
        )
        check(probe.models(product) == [product.model], "regenerated native listing")
        check(
            all(probe.post(product)["sid"] == a for _ in range(3)),
            "reopened first-session weights",
        )
        probe.results[product.protocol + "_publication"] = {
            "initial_first_sessions": dict(counts),
            "group_id": scope.group,
            "channel_id": scope.channel,
            "native_accounts": scope.accounts,
            "closed_http": 503,
            "closed_supplier_posts": 0,
            "reopened_first_sessions": {str(a): 3},
            "revision": scope.revision,
        }
    check(
        len(fixture.tokens) == len(fixture.pins) == len(fixture.receipts) == 6,
        "unique pinned buyer keys",
    )
    token_ids = set(fixture.tokens)
    exact_pins = {
        tid for tid, pin in fixture.pins.items()
        if pin["fallback_to_smart_routing"] is False and pin["fallback_effective"] is False
    }
    check(
        fixture.invalid_token_batches == 0
        and all(token["routing_allow_fallback"] is True for token in fixture.tokens.values())
        and token_ids == fixture.token_readbacks == exact_pins
        and token_ids == fixture.pin_readbacks == fixture.route_readbacks,
        "every new token kept its A6 default and had its model pin and single-supplier route verified",
    )
    probe.results["buyer_registrations"] = {
        "issued": len(fixture.tokens),
        "pins": len(fixture.pins),
        "models": len(products),
        "invalid_batch_requests": fixture.invalid_token_batches,
        "token_default_fallback": True,
        "model_pins_with_fallback_disabled": len(exact_pins),
        "verified_single_supplier_routes": len(fixture.route_readbacks),
    }
    probe.results["existing_responses_handoff"] = migrate(probe, fixture, legacy)
    probe.scopes[LEGACY] = legacy
    buyer = probe.admin.user("legacy-buyer", [legacy])
    probe.keys[LEGACY] = probe.admin.key(buyer, legacy)
    probe.post(LEGACY)
    legacy_close = reconcile_exposure(
        LEGACY.model,
        "responses",
        False,
        None,
        None,
        primary=True,
        group_id=legacy.group,
        channel_id=legacy.channel,
    )
    check(
        legacy_close["status"] == "closed" and legacy_close["effective"] is False,
        "close adopted group",
    )
    legacy.revision = legacy_close["applied_revision"]
    check(probe.models(LEGACY) == [], "adopted group model listing closes")
    probe.post(LEGACY, status=503)
    baseline = collections.Counter(row["status"] for row in probe.requests)
    baseline_posts = len(records())
    check(
        baseline == {200: 37, 503: 4} and baseline_posts == 37,
        "original 41-request publication baseline",
    )
    probe.results["publication_baseline"] = {
        "downstream_requests": len(probe.requests),
        "successful_requests": baseline[200],
        "closed_requests": baseline[503],
        "supplier_posts": baseline_posts,
    }
    probe.results["incumbent_publication_during_issuance_cooldown"] = exercise_cooldown(
        probe, fixture
    )
    probe.results["legacy_invalid_batch_recovery"] = exercise_batch_recovery(probe, fixture.access)
    return probe.report()


def incompatible(probe, fixture):
    from dispatch.publisher.exposure import reconcile_exposure

    def inventory():
        return {
            name: probe.admin.manage("GET", f"/{name}?page=1&page_size=100")["total"]
            for name in ("groups", "channels", "accounts")
        }

    before = inventory()
    for product in (RESPONSES, CHAT, MESSAGES):
        plan = fixture.plan(product, 0.5)
        opened = reconcile_exposure(
            product.model, plan["protocol"], True, "unsupported", plan
        )
        closed = reconcile_exposure(
            product.model, plan["protocol"], False, None, None, verify_absence=True
        )
        for attempt in (opened, closed):
            check(
                attempt["reason"] == "incompatible_gateway"
                and attempt["effective"] is None
                and not attempt["applied_plan_id"],
                "cannot report a working gate on an incompatible binary",
            )
    check(before == inventory(), "incompatible gateway received registration writes")
    check(
        not fixture.tokens and not fixture.pins and not fixture.receipts,
        "incompatible gateway issued buyer keys",
    )
    check(not records(), "incompatible gateway reached a supplier")
    probe.results["binary_capability"] = {
        "tested_models": 3,
        "reason": "incompatible_gateway",
        "native_inventory_delta": 0,
        "new_buyer_tokens": 0,
    }
    return probe.report()


def main():
    baseline = sys.argv[1:] == ["incompatible"]
    probe = Probe("publisher-baseline" if baseline else "publisher", products=())
    management_secret = secrets.token_hex(24)
    with (
        TemporaryDirectory() as tmp,
        BuyerFixture([LEGACY, RESPONSES, CHAT, MESSAGES], management_secret) as fixture,
    ):
        credentials = Path(tmp) / "credentials.env"
        credentials.write_text(
            f"A6_USER_ID=77\nA6_SYSTEM_ACCESS_TOKEN={management_secret}\n"
            f"SUB2API_ADMIN_TOKEN={probe.admin.token}\n"
        )
        credentials.chmod(0o600)
        os.environ.update(
            A6_EXPOSURE_PRIVATE_DIR=str(Path(tmp) / "private"),
            A6_EXPOSURE_STATE_DIR=str(Path(tmp) / "scopes"),
            A6_EXPOSURE_CREDENTIALS_FILE=str(credentials),
            A6_API_ORIGIN=fixture.origin,
            SUB2API_ADMIN_URL="http://127.0.0.1:8080",
            A6_INFERENCE_BASE_URL="https://" + os.environ["FIXTURE_DNS"] + "/v1",
        )
        print(
            json.dumps(
                incompatible(probe, fixture) if baseline else exercise(probe, fixture)
            )
        )


if __name__ == "__main__":
    main()
