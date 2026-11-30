import json
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qsl, urlsplit

import pytest

from dispatch import optimize


@pytest.fixture
def market_case():
    """Six invented offers on one completed two-hour grid, with known relative costs."""
    policy = json.loads(Path(optimize.__file__).with_name("policy.json").read_text())
    model = "example-engine-model"
    policy.update(model=model, protocol="responses", require_n_minus_one=True)
    asof = 240 * 7200
    items = []
    inventory = []
    for sid in range(1, 7):
        identity = {"supplier_id": sid, "channel_id": 100 + sid, "listing_id": 200 + sid}
        inventory.append(
            {
                **identity,
                "model": model,
                "account_id": 300 + sid,
                "token_id": 400 + sid,
                "schedulable": True,
            }
        )
        items.append(
            {
                **identity,
                "model_name": model,
                "listing_availability": 1,
                "test_endpoint": "responses",
                "last_success_at": asof - 60,
                "p50_ttft_ms": 800,
                "cache_hit_state": "rate",
                "cache_hit_rate_24h": 8000,
                "authenticity_guaranteed": True,
                "authenticity_guarantee_badge_key": "silver",
                "charge_type": "per_token",
                "pricing_currency": "USD",
                "pricing_unit": "per_1m_tokens",
                "input_price_micros": sid * 1_000_000,
                "output_price_micros": 4_000_000,
                "cache_read_price_micros": 200_000,
                "cache_write_price_micros": 2_000_000,
                "per_request_price_micros": 0,
                "b24": [{"t": asof - i * 7200, "s": 400, "k": 400} for i in range(6, 0, -1)],
            }
        )
    snap = {
        "schema": 1,
        "model": model,
        "asof": asof,
        "asof_end": asof,
        "exact_listings": len(items),
        "items": items,
    }
    return policy, snap, inventory


@pytest.fixture
def serve_json():
    """Exercise the actual HTTP clients against a short-lived loopback service."""

    @contextmanager
    def serve(respond):
        failures = []

        class Handler(BaseHTTPRequestHandler):
            def handle_json(self):
                url = urlsplit(self.path)
                length = int(self.headers.get("Content-Length", "0"))
                try:
                    body = json.loads(self.rfile.read(length)) if length else None
                    status, response = respond(
                        self.command, url.path, dict(parse_qsl(url.query)), body, self.headers
                    )
                except Exception as exc:
                    failures.append(exc)
                    status, response = 500, {"error": "unexpected fixture request"}
                data = json.dumps(response).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = handle_json

            def log_message(self, *args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            try:
                yield f"http://127.0.0.1:{server.server_port}"
            finally:
                server.shutdown()
                thread.join()
                if failures:
                    raise failures[0]

    return serve
