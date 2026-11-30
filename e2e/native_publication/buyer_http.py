"""Local A6 management protocol. The TLS supplier independently checks the issued inference credentials."""

import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlsplit

from catalog import credential

BATCH_TOKEN_FIELDS = {
    "name",
    "remain_quota",
    "unlimited_quota",
    "expired_time",
    "model_limits_enabled",
    "model_limits",
    "allow_ips",
    "group",
    "cross_group_retry",
}
PRICES = {
    "input_price_micros": 95000,
    "output_price_micros": 600000,
    "cache_read_price_micros": 4000,
    "cache_write_price_micros": 90000,
    "per_request_price_micros": 0,
}
TERMS = {
    "pricing_currency": "USD",
    "charge_type": "per_token",
    "pricing_unit": "per_1m_tokens",
}


class IssuanceCooldown(Exception):
    """A new buyer key is temporarily unavailable for this supplier."""


class InvalidTokenBatch(Exception):
    """The batch contains fields outside A6's public token creation contract."""


class BuyerFixture:
    def __init__(self, products, access):
        self.access = access
        self.tokens, self.pins, self.receipts = {}, {}, {}
        self.products = {sid: p for p in products for sid in p.supplier_ids}
        self.issuance_barriers = {}
        self.issuance_attempts = {}
        self.issuance_refusals = {}
        self.invalid_token_batches = 0
        self.token_readbacks = set()
        self.pin_readbacks = set()
        self.route_readbacks = set()
        self.supplier_by_token = {}
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self.handler())
        self.origin = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()

    def handler(self):
        owner = self

        class Management(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def dispatch(self):
                parsed = urlsplit(self.path)
                query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
                body = json.loads(
                    self.rfile.read(int(self.headers.get("content-length", 0))) or b"{}"
                )
                try:
                    assert self.headers.get("Authorization") == owner.access
                    assert self.headers.get("New-Api-User") == "77"
                    result = owner.api(
                        self.command, parsed.path, query, body, self.headers
                    )
                    code, data = 200, {"success": True, "data": result}
                except IssuanceCooldown as exc:
                    code, data = 429, {"success": False, "code": "fixture_issuance_cooldown"}
                    owner.issuance_refusals.setdefault(exc.args[0], []).append(code)
                except InvalidTokenBatch:
                    code, data = 400, {"success": False, "code": "token_batch_invalid"}
                    owner.invalid_token_batches += 1
                except (AssertionError, ValueError, KeyError, IndexError):
                    code, data = (
                        400,
                        {"success": False, "code": "fixture_request_rejected"},
                    )
                raw = json.dumps(data).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = do_PUT = dispatch

        return Management

    def offer(self, sid):
        product = self.products[sid]
        protocol = (
            "chat" if product.protocol == "chat_completions" else product.protocol
        )
        return {
            **TERMS,
            **PRICES,
            "supplier_id": sid,
            "channel_id": sid + 1000,
            "listing_id": sid + 2000,
            "model_name": product.model,
            "test_endpoint": protocol,
            "listing_availability": 1,
            "authenticity_guaranteed": True,
            "authenticity_guarantee_badge_key": "silver",
        }

    def api(self, method, path, query, body, headers):
        if path == "/api/user/self":
            return {"id": 77, "quota": 5000000, "status": 1}
        if path == "/api/marketplace/channels/search":
            row = self.offer(int(query["supplier_id"]))
            assert row["model_name"] == query["model"] and row["channel_id"] == int(
                query["channel_id"]
            )
            return {"total": 1, "items": [row]}
        if path == "/api/token/search":
            rows = [t for t in self.tokens.values() if t["name"] == query["keyword"]]
            return {"total": len(rows), "items": rows}
        if method == "POST" and path == "/api/token/batch-create":
            key = headers["Idempotency-Key"]
            items = body.get("tokens")
            if not isinstance(items, list) or any(
                not isinstance(item, dict) or not item.keys() <= BATCH_TOKEN_FIELDS
                for item in items
            ):
                raise InvalidTokenBatch
            (item,) = items
            sid = int(item["name"].rsplit("-s", 1)[1])
            self.issuance_attempts.setdefault(sid, []).append(key)
            if key not in self.receipts:
                assert (
                    self.products[sid].model == item["model_limits"]
                    and item["model_limits_enabled"] is True
                )
                assert (
                    item["unlimited_quota"] is True
                    and item["expired_time"] == -1
                    and not item["cross_group_retry"]
                )
                if sid in self.issuance_barriers:
                    submitted, release = self.issuance_barriers[sid]
                    submitted.set()
                    assert release.wait(20), "fixture did not release the pending issuance"
                    raise IssuanceCooldown(sid)
                tid = 50000 + sid
                assert tid not in self.tokens
                self.tokens[tid] = {
                    **item,
                    "id": tid,
                    "user_id": 77,
                    "used_quota": 0,
                    "status": 1,
                    "created_time": int(time.time()),
                    "routing_allow_fallback": True,
                }
                self.supplier_by_token[tid] = sid
                self.receipts[key] = tid
            return [{"id": self.receipts[key]}]
        if method == "POST" and path == "/api/token/batch/keys":
            return {
                "keys": {
                    str(tid): credential(self.supplier_by_token[tid])
                    for tid in body["ids"]
                }
            }
        if method == "GET" and path.startswith("/api/token/"):
            tid = int(path.split("/")[3])
            if not path.endswith("/routes"):
                self.token_readbacks.add(tid)
                return self.tokens[tid]
            pin = self.pins[tid]
            assert query["model"] == pin["model_name"]
            self.route_readbacks.add(tid)
            return [
                {
                    "model_name": pin["model_name"],
                    "route_type": "pin",
                    "route_status": "pin_here",
                    "channel_id": pin["channel_id"],
                    "channel_ids": [pin["channel_id"]],
                    "supplier_ids": [pin["supplier_id"]],
                    "pin_lifecycle_status": "active",
                }
            ]
        if method == "GET" and path == "/api/subscriptions":
            return {"total": 0, "items": []}
        if method == "GET" and path == "/api/marketplace/pins":
            tid = int(query["token_id"])
            pin = self.pins.get(tid)
            if pin:
                self.pin_readbacks.add(tid)
            return [pin] if pin else []
        if method == "POST" and path == "/api/marketplace/pin":
            tid = body["token_id"]
            sid = self.supplier_by_token[tid]
            offer = self.offer(sid)
            assert tid not in self.pins and body["channel_id"] == offer["channel_id"]
            assert (
                body["model_name"] == offer["model_name"]
                and body["fallback_to_smart_routing"] is False
            )
            assert body["auto_accept"] == {
                "enabled": True,
                "unit": "percentage_bps",
                "limit": 100000,
            }
            self.pins[tid] = {
                **body,
                "id": tid,
                "supplier_id": sid,
                "status": "active",
                "route_effective": True,
                "fallback_effective": False,
                "auto_accept_enabled": True,
                "auto_accept_unit": "percentage_bps",
                "auto_accept_limit": 100000,
                "created_at": int(time.time()),
                "confirmed_charge_type": "per_token",
                "current_charge_type": "per_token",
                **{
                    prefix + k: v
                    for prefix in ("confirmed_", "current_")
                    for k, v in PRICES.items()
                },
            }
            return {}
        raise AssertionError((method, path))

    def allocation_row(self, sid, weight):
        raw = self.offer(sid)
        return {
            **TERMS,
            "model": raw["model_name"],
            "supplier_id": sid,
            "channel_id": raw["channel_id"],
            "listing_id": raw["listing_id"],
            "price_micros": PRICES.copy(),
            "badge": "silver",
            "share": weight,
            "role": "primary" if weight else "standby",
            "domain": str(sid),
        }

    def plan(self, product, share):
        now = int(time.time())
        sids = product.supplier_ids
        rows = [self.allocation_row(sid, weight) for sid, weight in zip(sids, (share, 1 - share))]
        return {
            "model": product.model,
            "protocol": self.offer(sids[0])["test_endpoint"],
            "feasible": True,
            "asof": now,
            "expires_at": now + 900,
            "merchant_cap": 1,
            "accounts": rows,
            "failovers": {
                str(sid): {"weights": {str(other): 1}}
                for sid, other in zip(sids, reversed(sids))
            },
        }
