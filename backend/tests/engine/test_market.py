from collections import Counter

import pytest

from dispatch import market


@pytest.mark.parametrize("changed_binding", [False, True], ids=["exact_repair", "relisted_channel"])
def test_duplicate_at_page_boundary_must_be_repaired_by_identity(serve_json, monkeypatch, changed_binding):
    model = "sample-pagination"
    requests = []

    def respond(method, path, query, body, headers):
        assert method == "GET" and body is None
        assert query["model"] == model and query["include_seed"] == "true"
        assert headers["Cache-Control"] == "no-cache"
        requests.append((path, query))
        targeted = "supplier_id" in query
        if targeted:
            assert path == "/source/" + market.SEARCH_PATH.lstrip("/")
            assert (query["supplier_id"], query["channel_id"]) == ("102", "202")
            ids = [102]
        elif query["page_size"] == "500":
            ids = range(1, 103)
        else:
            ids = range(1, 101) if query["page"] == "1" else [100, 101]
        rows = [
            {
                "listing_id": lid,
                "supplier_id": lid,
                "channel_id": 100 + lid,
                "model_name": model if lid != 1 else model + "-other",
                "b24": [],
            }
            for lid in ids
        ]
        if targeted and changed_binding:
            rows[0]["channel_id"] += 10
        data = {
            "query": query,
            "items": rows,
            "total": 1 if targeted else 102,
            "snapshot_generated_at": 200_000,
        }
        return 200, {"success": True, "data": data}

    with serve_json(respond) as base:
        monkeypatch.setattr(market, "URL", base + market.SEARCH_PATH)
        monkeypatch.setattr(market, "PUBLIC_API_URL", base + "/source" + market.SEARCH_PATH)
        if changed_binding:
            with pytest.raises(market.StaleSnapshot, match="identity|inventory"):
                market.collect_once(model)
        else:
            snap = market.collect_once(model)
            assert snap["scope"] == "full_public_search"
            assert len(snap["repair_pages"]) == 1
            assert (snap["public_search_total"], snap["exact_listings"]) == (102, 101)
            assert [row["listing_id"] for row in snap["items"]] == list(range(2, 103))
    assert len(requests) == 4


def test_enrolled_search_retries_only_refreshing_supplier(market_case, serve_json, monkeypatch):
    _, snap, targets = market_case
    calls = Counter()

    def respond(method, path, query, body, headers):
        assert method == "GET" and path == market.SEARCH_PATH
        sid = int(query["supplier_id"])
        calls[sid] += 1
        effective = {
            "model": query["model"],
            **{k: int(query[k]) for k in ("supplier_id", "channel_id", "page", "page_size")},
        }
        return 200, {
            "success": True,
            "data": {
                "query": effective,
                "total": 1,
                "stale": sid == 2 and calls[sid] == 1,
                "snapshot_generated_at": snap["asof"],
                "items": [snap["items"][sid - 1]],
            },
        }

    with serve_json(respond) as base:
        monkeypatch.setattr(market, "PUBLIC_API_URL", base + market.SEARCH_PATH)
        monkeypatch.setattr(market.time, "sleep", lambda _: None)
        result = market.collect_provisioned(snap["model"], targets[:2][::-1], now=snap["asof"] + 3)
    assert calls == {1: 1, 2: 2}
    assert result["scope"] == "provisioned_only" and result["public_search_total"] is None
    assert result["stale_retry_rounds"] == 1
    assert result["items"] == snap["items"][:2]


@pytest.mark.parametrize(
    ("problem", "message"),
    [
        ("stale", "stale"),
        ("future", "future-dated"),
        ("relocated", "absent"),
        ("thin", "six"),
        ("invalid_count", "observations"),
        ("partial_page", "coverage"),
        ("unsupported_price", "price"),
        ("wrong_filter", "filters"),
        ("duplicate_bucket", "observations"),
    ],
)
def test_enrolled_collection_requires_complete_current_market_evidence(
    market_case, monkeypatch, problem, message
):
    _, snap, targets = market_case
    row, asof = snap["items"][0], snap["asof"]

    def read(model, page, size, *, supplier, channel):
        effective = {
            "model": model,
            "supplier_id": supplier,
            "channel_id": channel,
            "page": page,
            "page_size": size,
        }
        meta = {"asof": asof, "total": 1, "effective_query": effective}
        data = {"items": [row], "total": 1}
        if problem == "stale":
            meta["asof"] -= 601
        elif problem == "future":
            meta["asof"] += 6
        elif problem == "relocated":
            row["listing_id"] += 1
        elif problem == "thin":
            row["b24"].pop(2)
        elif problem == "invalid_count":
            row["b24"][0]["k"] = row["b24"][0]["s"] + 1
        elif problem == "partial_page":
            data["total"] = meta["total"] = 2
        elif problem == "unsupported_price":
            row["input_price_micros"] = -1
        elif problem == "wrong_filter":
            effective["channel_id"] = 999
        else:
            row["b24"].append(row["b24"][0])
        return data, meta

    monkeypatch.setattr(market, "fetch_page", read)
    with pytest.raises(market.StaleSnapshot, match=message):
        market.collect_provisioned(snap["model"], targets[:1], now=asof)
