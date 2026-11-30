"""Single-field model registration ranks exact, current marketplace protocol evidence."""

import os
import time

import pytest

from app.catalog_market import verify

MODEL = "Mixed-Model"


def offer(listing, protocol, **fields):
    return {
        "model_name": MODEL,
        "test_endpoint": protocol,
        "listing_id": listing,
        "supplier_id": 1000 + listing,
        "channel_id": 2000 + listing,
        "listing_availability": 1,
        **fields,
    }


def market(rows, *, current=None):
    def read(model, page, size, *, supplier=None, channel=None):
        data = rows
        if supplier is not None:
            data = [
                r
                for r in (current if current is not None else rows)
                if r["supplier_id"] == supplier and r["channel_id"] == channel
            ]
        return {
            "query": {
                "model": model,
                "page": page,
                "page_size": size,
                "route_status": "all",
                "exclude_unavailable": False,
                "include_seed": True,
                "supplier_id": supplier or 0,
                "channel_id": channel or 0,
            },
            "total": len(data),
            "items": data[(page - 1) * size : page * size],
            "snapshot_generated_at": int(time.time()),
            "stale": current is not None and supplier is None,
        }

    return read


def other_models():
    return [offer(i, "responses", model_name=MODEL + "-variant") for i in range(2, 101)]


@pytest.mark.parametrize(
    "unavailable",
    [
        {"is_seed": True},
        {"listing_availability": 0},
        {"supplier_channel_disabled": True},
        {"user_channel_disabled": True},
        {"cooldown_status": {"state": "cooling"}},
        {"circuit_status": "open"},
    ],
)
def test_tradable_chat_on_later_page_outweighs_an_unavailable_responses_listing(unavailable):
    rows = [
        offer(1, "responses", **unavailable),
        *other_models(),
        *[offer(i, "chat") for i in range(101, 107)],
    ]
    proof = verify(MODEL, None, market(rows))
    assert (proof["protocol"], proof["verified_listings"], proof["witness"]["listing_id"]) == ("chat", 6, 101)
    assert verify(MODEL, "responses", market(rows))["witness"]["listing_id"] == 1


def test_equal_tradability_uses_one_protocol_order_across_page_boundaries():
    rows = [offer(1, "chat"), *other_models(), offer(101, "responses"), offer(102, "messages")]
    assert verify(MODEL, None, market(rows))["protocol"] == "responses"
    assert verify(MODEL, None, market(list(reversed(rows))))["protocol"] == "responses"
    assert verify(MODEL, None, market([offer(1, "messages"), offer(2, "chat")]))["protocol"] == "chat"


def test_available_witness_is_used_even_when_a_seed_for_that_protocol_is_listed_first():
    rows = [offer(1, "messages", is_seed=True), offer(2, "messages")]
    assert verify(MODEL, None, market(rows))["witness"]["listing_id"] == 2


def test_only_fresh_scoped_responses_can_confirm_stale_listing_availability():
    cached = [offer(1, "responses"), offer(2, "chat")]
    current = [offer(1, "responses", is_seed=True), offer(2, "chat")]
    proof = verify(MODEL, None, market(cached, current=current))
    assert (proof["protocol"], proof["basis"], proof["witness"]["listing_id"]) == ("chat", "exact_listing", 2)


def test_exact_weak_evidence_keeps_a_deterministic_fallback_when_all_protocols_lack_supply():
    rows = [offer(1, "messages", is_seed=True), offer(2, "chat", listing_availability=0)]
    assert verify(MODEL, None, market(rows))["protocol"] == "chat"


@pytest.mark.skipif(not os.getenv("A6_CATALOG_TEST_DSN"), reason="requires disposable PostgreSQL")
def test_restoring_an_existing_model_preserves_its_registered_protocol(monkeypatch):
    from app import domain
    from .pg import database

    monkeypatch.setattr(domain, "_market_page", market([offer(1, "responses"), offer(2, "chat")]))
    with database() as instance:
        instance.upgrade()
        with instance.sessions.begin() as db:
            added = domain.create_model(db, {"model": MODEL, "expected_revision": 1, "protocol": "chat"})
            assert added["model"]["protocol"] == "chat"
        with instance.sessions.begin() as db:
            archived = domain.delete_model(db, MODEL, {"expected_revision": added["revision"]})
        with instance.sessions.begin() as db:
            restored = domain.create_model(db, {"model": MODEL, "expected_revision": archived["revision"]})
            assert restored["model"]["protocol"] == restored["model"]["verification"]["protocol"] == "chat"


def test_explicit_protocol_can_use_a_current_witness_without_reading_unrelated_stale_pages():
    rows = [offer(1, "chat"), *other_models(), offer(101, "responses")]
    source = market(rows, current=rows)

    def read(model, page, size, **scope):
        if page != 1:
            raise OSError("unrelated page is temporarily unavailable")
        return source(model, page, size, **scope)

    proof = verify(MODEL, "chat", read)
    assert (proof["protocol"], proof["basis"]) == ("chat", "exact_listing")


def test_verified_tradable_responses_survives_an_unavailable_lower_priority_targeted_feed():
    rows = [offer(1, "responses"), *other_models(), offer(101, "chat")]
    source = market(rows)

    def read(model, page, size, **scope):
        if scope:
            raise OSError("lower priority scoped feed unavailable")
        data = source(model, page, size)
        data["stale"] = page == 2
        return data

    proof = verify(MODEL, None, read)
    assert (proof["protocol"], proof["witness"]["listing_id"]) == ("responses", 1)
