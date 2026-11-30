"""A loopback A6 marketplace with two deterministic price books and no purchase endpoints."""

import json
import sys
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit
from urllib.request import Request, urlopen


PORT = 8039
GATEWAY_PORT = 8040
MODELS = {
    "Acme-Responses.1": "responses",
    "Orbit-Chat.2": "chat",
    "nova-messages.3": "messages",
}
LISTING_COUNTS = {model: 7 if protocol == "chat" else 6 for model, protocol in MODELS.items()}
SEARCH = "/api/marketplace/public/channels/search"


def offers(model, protocol, after, stamp):
    end = stamp // 7200 * 7200
    books = [100_000, 125_000, 160_000, 290_000, 450_000, 650_000]
    if after:
        books.reverse()
    model_index = list(MODELS).index(model) + 1
    rows = []
    for index, price in enumerate(books):
        supplier = 101 + index
        rows.append({
            "model_name": model, "test_endpoint": protocol, "brand": "Fixture Lab",
            "supplier_id": supplier, "supplier_name": f"Fixture merchant {supplier}",
            "channel_id": model_index * 1000 + supplier, "channel_name": f"Lane {index + 1}",
            "listing_id": model_index * 10000 + supplier, "listing_availability": 1,
            "authenticity_guaranteed": True, "authenticity_guarantee_badge_key": "silver",
            "charge_type": "per_token", "pricing_currency": "USD", "pricing_unit": "per_1m_tokens",
            "input_price_micros": price, "output_price_micros": price * 5,
            "cache_read_price_micros": price // 10, "cache_write_price_micros": price,
            "per_request_price_micros": 0, "p50_ttft_ms": 200 + 10 * index,
            "cache_hit_state": "rate", "cache_hit_rate_24h": 9000,
            "sr_24h_state": "rate", "success_rate_24h": 9995, "sample_count": 12000,
            "last_success_at": stamp - 10,
            "b24": [{"t": end - k * 7200, "k": 1999, "s": 2000} for k in range(6, 0, -1)],
        })
    if protocol == "chat":
        # The same model advertises Responses on a seed slot only. All tradable channels speak Chat.
        rows.insert(0, {**rows[0], "supplier_id": 201, "supplier_name": "Fixture seed",
                        "channel_id": model_index * 1000 + 201, "listing_id": model_index * 10000 + 201,
                        "test_endpoint": "responses", "listing_availability": 0, "is_seed": True})
    return rows


class Marketplace(ThreadingHTTPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", PORT), Handler)
        self.lock = threading.Lock()
        self.advanced = False
        self.writes = []
        self.credentials = []
        self.inference = []
        self.full_searches = Counter()
        self.gateway_reads = Counter()
        self.gateway_writes = []

    def stats(self):
        return {"advanced": self.advanced, "writes": list(self.writes),
                "credentials": list(self.credentials), "inference": list(self.inference),
                "full_searches": dict(self.full_searches), "gateway_reads": dict(self.gateway_reads),
                "gateway_writes": list(self.gateway_writes)}


class JsonAPI(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, data, code=200):
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class Handler(JsonAPI):
    def dispatch(self):
        req = urlsplit(self.path)
        path = unquote(req.path)
        params = {k: v[0] for k, v in parse_qs(req.query).items()}
        method = self.command
        market = self.server
        with market.lock:
            if method == "GET" and path == "/_fixture/stats":
                return self.reply(market.stats())
            if method == "POST" and path == "/_fixture/advance":
                market.advanced = True
                return self.reply(market.stats())
            if any(self.headers.get(k) for k in ("Authorization", "Cookie", "New-Api-User", "X-Api-Key")):
                market.credentials.append([method, path])
            if path.startswith(("/v1/", "/anthropic/")):
                market.inference.append([method, path])
            if method != "GET":
                market.writes.append([method, path])
                return self.reply({"success": False}, 405)
            if path == SEARCH:
                model = params["model"]
                page, size = int(params["page"]), int(params["page_size"])
                sid, cid = (int(params.get(k, 0)) for k in ("supplier_id", "channel_id"))
                now = int(time.time())
                rows = offers(model, MODELS[model], market.advanced, now) if model in MODELS else []
                if sid or cid:
                    rows = [r for r in rows if r["supplier_id"] == sid and r["channel_id"] == cid]
                elif page == 1 and size == 500:
                    market.full_searches[model] += 1
                query = {**params, "page": page, "page_size": size, "supplier_id": sid, "channel_id": cid,
                         "exclude_unavailable": params.get("exclude_unavailable") == "true",
                         "include_seed": params.get("include_seed") == "true"}
                data = {"query": query, "total": len(rows), "items": rows[(page-1)*size:page*size],
                        "stale": False, "snapshot_generated_at": now, "source": "fixture-market"}
            elif path == "/api/pricing":
                data = [{"model_name": m, "supported_endpoint_types": [p]} for m, p in MODELS.items()]
            elif path == "/api/marketplace/hot-models":
                data = {"items": [{"model_name": m, "listing_count": n} for m, n in LISTING_COUNTS.items()]}
            elif path.startswith("/api/marketplace/platform-models/") and path.endswith("/price-range"):
                model = path.split("/")[-2]
                data = {"platform_model": model, "pricing_currency": "USD",
                        "listing_count": LISTING_COUNTS.get(model, 0)}
            else:
                return self.reply({"success": False}, 404)
            return self.reply({"success": True, "data": data})

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = dispatch


class EmptyGateway(JsonAPI):
    """Count native admin access independently of anonymous marketplace traffic."""

    def dispatch(self):
        path = urlsplit(self.path).path
        with self.server.market.lock:
            if self.command != "GET":
                self.server.market.gateway_writes.append([self.command, path])
                return self.reply({"code": 405}, 405)
            self.server.market.gateway_reads[path] += 1
            if self.headers.get("x-api-key") != "fixture-native-readback":
                return self.reply({"code": 401}, 401)
            if path not in ("/api/v1/admin/groups", "/api/v1/admin/channels"):
                return self.reply({"code": 404}, 404)
            return self.reply({"code": 0, "data": {"items": [], "total": 0}})

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = dispatch


if __name__ == "__main__":
    action = sys.argv[1]
    if action == "serve":
        market = Marketplace()
        gateway = ThreadingHTTPServer(("127.0.0.1", GATEWAY_PORT), EmptyGateway)
        gateway.market = market
        threading.Thread(target=gateway.serve_forever, daemon=True).start()
        market.serve_forever()
    elif action in {"stats", "advance"}:
        req = Request(f"http://127.0.0.1:{PORT}/_fixture/{action}", method="GET" if action == "stats" else "POST")
        with urlopen(req, timeout=5) as res:
            print(res.read().decode())
    else:
        sys.exit("usage: market.py serve|stats|advance")
