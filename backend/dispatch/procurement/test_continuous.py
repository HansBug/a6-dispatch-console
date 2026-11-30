"""In-memory marketplace and native API doubles exercise real enrollment and recovery. All identifiers are synthetic."""

import copy
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from dispatch import a6_bind
from dispatch import a6_provision
from dispatch import native_pool as np
from dispatch import reconcile as rc
from dispatch.procurement import bootstrap, continuous, store
from urllib.parse import parse_qs, urlsplit
from dispatch.dispatch_config import ACTIVE_MODEL as MODEL, GROUP_ID, CHANNEL_ID, native_origin
from dispatch.broker import read_broker

ROOT = Path(__file__).resolve().parents[2]
OWNER = "42"


def quote(i, now):
    price = 45_000 if i == 6 else 100_000 + i * 10_000
    return {
        "model_name": MODEL,
        "supplier_id": i,
        "channel_id": i * 10,
        "listing_id": i * 100,
        "test_endpoint": "responses",
        "charge_type": "per_token",
        "pricing_currency": "USD",
        "pricing_unit": "per_1m_tokens",
        "input_price_micros": price,
        "output_price_micros": price * 5,
        "cache_read_price_micros": price // 10,
        "cache_write_price_micros": price,
        "per_request_price_micros": 0,
        "last_success_at": now - 10,
        "listing_availability": 1,
        "p50_ttft_ms": 200,
        "authenticity_guaranteed": True,
        "cache_hit_state": "rate",
        "authenticity_guarantee_badge_key": "silver",
        "cache_hit_rate_24h": 9000,
        "b24": [{"t": now - k * 7200, "k": 1999, "s": 2000} for k in range(6, 0, -1)],
    }


def page_evidence(snap):
    n = snap["public_search_total"]

    def meta(size):
        return {
            "effective_query": {
                "model": MODEL,
                "page": 1,
                "page_size": size,
                "supplier_id": 0,
                "channel_id": 0,
                "route_status": "all",
                "exclude_unavailable": False,
                "include_seed": True,
            },
            "total": n,
            "count": n,
            "asof": snap["asof"],
        }

    return {**snap, "schema": 1, "bulk": meta(500), "pages": [meta(100)]}


def fixture_key(s):
    return "sk-local-control-fixture-" + str(s)


class Buyer:
    def __init__(self, offers):
        self.offers = offers
        self.tokens = {}
        self.pins = {}
        self.receipts = {}
        self.calls = []
        self.fail_batch = True
        self.fail_pin = True
        for i in range(1, 6):
            self.add(
                100 + i,
                {
                    "name": "owned-" + str(i),
                    "remain_quota": 100,
                    "model_limits": MODEL,
                },
            )
            self.tokens[100 + i]["used_quota"] = 1

    def add(self, tid, payload):
        self.tokens[tid] = {
            "id": tid,
            "user_id": int(OWNER),
            "used_quota": 0,
            "status": 1,
            "unlimited_quota": False,
            "model_limits_enabled": True,
            "cross_group_retry": False,
            "expired_time": -1,
            "group": "auto",
            "allow_ips": "",
            "pricing_strategy": "auto",
            "routing_preference": "auto",
            "routing_enabled": True,
            "routing_allow_fallback": False,
            "pricing_custom_pct": 0,
            "created_time": int(time.time()),
            "accessed_time": 0,
            **payload,
        }

    def call(self, method, path, query=None, body=None, extra_headers=None):
        self.calls.append((method, path))
        if path == "/api/status":
            return {"quota_per_unit": 500000}
        if path == a6_bind.SEARCH:
            r = self.offers[query["supplier_id"]]
            return {"items": [r], "total": 1}
        if path == "/api/token/search":
            matches = [r for r in self.tokens.values() if r["name"] == query["keyword"]]
            return {"items": matches, "total": len(matches)}
        if path == a6_provision.BATCH:
            receipt = extra_headers["Idempotency-Key"]
            if receipt not in self.receipts:
                tid = max(self.tokens) + 1
                self.add(tid, body["tokens"][0])
                self.receipts[receipt] = [{"id": tid, "key": fixture_key(tid)}]
            if self.fail_batch:
                self.fail_batch = False
                raise a6_bind.Blocked("batch timeout after commit")
            return self.receipts[receipt]
        if path == a6_provision.REVEAL:
            return {"keys": {str(i): fixture_key(i) for i in body["ids"]}}
        if path == "/api/token/" and method == "PUT":
            self.tokens[body["id"]].update(body)
            return {}
        if path.startswith("/api/token/") and method == "GET":
            return copy.deepcopy(self.tokens[int(path.split("/")[-1])])
        if path == a6_bind.POOLS:
            return {"items": [], "total": 0}
        if path == a6_bind.PINS:
            row = self.pins.get(query["token_id"])
            return [row] if row else []
        if path == a6_bind.PIN:
            tid = body["token_id"]
            offer = self.offers[body["channel_id"] // 10]
            assert tid not in self.pins
            assert (
                body["auto_accept"]["enabled"] is False
                and body["fallback_to_smart_routing"] is False
            )
            self.pins[tid] = {
                **body,
                "status": "active",
                "id": tid,
                "route_effective": True,
                "fallback_effective": False,
                "auto_accept_enabled": False,
                "auto_accept_limit": 0,
                "current_charge_type": "per_token",
                "confirmed_charge_type": "per_token",
                **{"current_" + k: offer[k] for k in a6_bind.PRICE_FIELDS},
                **{"confirmed_" + k: offer[k] for k in a6_bind.PRICE_FIELDS},
            }
            if self.fail_pin:
                self.fail_pin = False
                raise a6_bind.Blocked("pin timeout after commit")
            return {}
        raise AssertionError((method, path))


class FakeNative:
    def __init__(self):
        self.accounts = {}
        self.channels = []
        self.group = {}
        self.fail_stage = True
        self.fail_join = True

    def add(self, spec):
        aid = max(self.accounts, default=0) + 1
        self.accounts[aid] = copy.deepcopy(spec) | {
            "id": aid,
            "group_ids": [],
            "credentials_status": {"has_api_key": True},
            "schedulable": True,
            "status": "active",
            "current_concurrency": 0,
        }

    def pages(self, path, **query):
        if path == "/admin/channels":
            return copy.deepcopy(self.channels)
        if path == "/admin/accounts":
            return copy.deepcopy(
                [
                    r
                    for r in self.accounts.values()
                    if not query.get("group") or query["group"] in r["group_ids"]
                ]
            )
        raise AssertionError(path)

    def call(self, method, path, body=None):
        if method == "POST" and path == "/admin/groups":
            self.group = body | {"id": GROUP_ID, "status": "active"}
            return self.group
        if path == f"/admin/groups/{GROUP_ID}":
            return self.group
        if method == "POST" and path == "/admin/channels":
            self.channels = [copy.deepcopy(body) | {"id": CHANNEL_ID, "status": "active"}]
            return self.channels[0]
        if path == f"/admin/channels/{CHANNEL_ID}":
            if method == "PUT":
                self.channels[0].update(copy.deepcopy(body))
            return copy.deepcopy(self.channels[0])
        if method == "GET" and path.startswith("/admin/accounts/data?"):
            ids = map(int, parse_qs(urlsplit(path).query)["ids"][0].split(","))
            fields = (
                "name",
                "credentials",
                "extra",
                "notes",
                "platform",
                "type",
                "concurrency",
                "priority",
                "rate_multiplier",
            )
            return {
                "proxies": [],
                "exported_at": "2024-01-01T00:00:00Z",
                "accounts": [
                    {
                        k: copy.deepcopy(self.accounts[i][k])
                        for k in fields
                        if k in self.accounts[i]
                    }
                    for i in ids
                ],
            }
        if method == "POST" and path == "/admin/accounts/data":
            for spec in body["data"]["accounts"]:
                self.add(spec)
            if len(self.accounts) == 6 and self.fail_stage:
                self.fail_stage = False
                raise np.PoolError("import timeout after commit")
            return {
                "account_created": len(body["data"]["accounts"]),
                "account_failed": 0,
                "errors": [],
            }
        if method == "POST" and path == "/admin/accounts/bulk-update":
            for i in body["account_ids"]:
                r = self.accounts[i]
                if "extra" in body:
                    r["extra"].update(copy.deepcopy(body["extra"]))
                if "concurrency" in body:
                    r["concurrency"] = body["concurrency"]
                if "group_ids" in body:
                    r["group_ids"] = list(body["group_ids"])
            if (
                body.get("group_ids") == [GROUP_ID]
                and self.fail_join
                and body["account_ids"] == [6]
            ):
                self.fail_join = False
                raise np.PoolError("group timeout after commit")
            return {"failed": 0, "success_ids": list(body["account_ids"])}
        if method == "GET" and path.startswith("/admin/accounts/"):
            return copy.deepcopy(self.accounts[int(path.split("/")[-1])])
        raise AssertionError((method, path))


class SpotExchange(Buyer):
    def __init__(self, offers):
        super().__init__(copy.deepcopy(offers))
        self.wallet_units = 1_250_000
        self.wallet_enabled = True
        self.token_read_failures = set()
        self.listing_read_failures = set()
        for sid in range(1, 6):
            tid = 100 + sid
            self.tokens[tid].update(unlimited_quota=True, remain_quota=-300, used_quota=50_000)
            self.add_pin(tid, sid)

    def add_pin(self, tid, sid):
        listing = self.offers[sid]
        self.pins[tid] = {
            'id': tid, 'token_id': tid, 'supplier_id': sid, 'model_name': MODEL,
            'channel_id': listing['channel_id'], 'status': 'active', 'route_effective': True,
            'fallback_to_smart_routing': False, 'fallback_effective': False,
            'auto_accept_enabled': True, 'auto_accept_unit': 'percentage_bps',
            'auto_accept_limit': 100000, 'auto_accept_revision': 1, 'created_at': 1000,
            'confirmed_charge_type': 'per_token', 'current_charge_type': 'per_token',
        }
        for field in a6_bind.PRICE_FIELDS:
            self.pins[tid]['confirmed_' + field] = listing[field]
            self.pins[tid]['current_' + field] = listing[field]

    def call(self, method, path, query=None, body=None, extra_headers=None):
        if path == '/api/user/self':
            if self.wallet_units is None:
                raise TimeoutError()
            return {'id': int(OWNER), 'quota': self.wallet_units, 'status': 1 if self.wallet_enabled else 2}
        if path == '/api/marketplace/price-notices':
            return []
        if path == a6_bind.PINS:
            return copy.deepcopy(list(self.pins.values()))
        if method == 'GET' and path.startswith('/api/token/') and path.endswith('/routes'):
            pin = self.pins.get(int(path.split('/')[-2]))
            if not pin:
                return []
            return [{'model_name': MODEL, 'route_type': 'pin', 'route_status': 'pin_elsewhere',
                     'pin_lifecycle_status': pin['status'], 'channel_id': pin['channel_id'],
                     'channel_ids': [pin['channel_id']], 'supplier_ids': [pin['supplier_id']]}]
        if path == a6_bind.SEARCH:
            if query['supplier_id'] in self.listing_read_failures:
                raise TimeoutError()
            return {'items': [self.offers[query['supplier_id']]], 'total': 1}
        if method == 'GET' and path in {f'/api/token/{tid}' for tid in self.token_read_failures}:
            raise TimeoutError()
        if path == a6_bind.PIN:
            self.calls.append((method, path))
            assert body['fallback_to_smart_routing'] is False
            assert body['auto_accept']['enabled'] is True
            assert body['token_id'] not in self.pins
            self.add_pin(body['token_id'], body['channel_id'] // 10)
            if self.fail_pin:
                self.fail_pin = False
                raise TimeoutError()
            return {}
        return super().call(method, path, query, body, extra_headers)


class SpotNative(FakeNative):
    def __init__(self):
        super().__init__()
        self.writes = []

    def call(self, method, path, body=None):
        if method != 'GET':
            self.writes.append((method, path, copy.deepcopy(body)))
        return super().call(method, path, body)

    def add(self, spec):
        super().add({'concurrency': 0, **spec})


class ContinuousTests(unittest.TestCase):
    def setUp(self):
        self.mod = continuous
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.keys = {str(sid): fixture_key(100 + sid) for sid in range(1, 6)}
        self.state, self.private = root / 'state', root / 'private'
        self.state.mkdir(mode=0o700)
        self.private.mkdir(mode=0o700)
        self.folder = self.private / 'procurement'
        now = int(time.time())
        self.offers = {i: quote(i, now) for i in range(1, 7)}
        self.snap = page_evidence({'scope': 'full_public_search', 'model': MODEL, 'asof': now,
                                   'asof_end': now, 'public_search_total': 6, 'exact_listings': 6,
                                   'items': list(self.offers.values())})
        self.buyer = SpotExchange(self.offers)
        self.admin = SpotNative()
        self.s = SimpleNamespace(state=self.state, private=self.private, model=MODEL, group=GROUP_ID,
                                 policy=rc.read_json(ROOT / 'dispatch/policy.json') | {'model': MODEL, 'forecast_attempts_per_hour': 30},
                                 data={'channel_id': CHANNEL_ID}, number=lambda n, d: d, quota_rate=500000)
        self.s.continuous = True
        self.s.native_url = native_origin()
        self.report = {'billing_conflict_suppliers': [], 'a6_data_through': now}
        rows = [{k: v[k] for k in np.IDENTITY} | {'account_id': sid, 'model': MODEL}
                | a6_bind.price(v) for sid, v in self.offers.items() if sid <= 5]
        plan = {'version': 1, 'model': MODEL, 'protocol': 'responses', 'accounts': rows}
        bundle = np.render(plan, self.keys, 9, '')
        self.admin.call('POST', '/admin/groups', np.group_payload(plan))
        self.admin.call('POST', '/admin/channels', {'name': 'A6 Dispatch ' + MODEL, 'group_ids': [GROUP_ID], 'billing_model_source': 'upstream',
                        'restrict_models': False, 'model_mapping': {}})
        self.admin.call('POST', '/admin/accounts/data', {'data': bundle, 'skip_default_group_bind': True})
        self.admin.call('POST', '/admin/accounts/bulk-update', {'account_ids': [1, 2, 3, 4, 5], 'group_ids': [GROUP_ID]})
        self.admin.writes.clear()
        tokens = {str(i): 100 + i for i in range(1, 6)}
        ledger = {s: {'token_id': tid, 'name': 'owned-' + s, 'authorized_units': 100}
                  for s, tid in tokens.items()}
        store.commit(self.folder, {'plan': plan, 'keys': self.keys, 'tokens': tokens, 'import': bundle,
                                   'ledger': {'owner': OWNER, 'accounts': ledger}})
        store.write_scope(self.state, store.scope_document(rows, MODEL, GROUP_ID, CHANNEL_ID))
        (self.state / 'enriched.jsonl').touch(mode=0o600)

    def test_first_install_proves_the_seed_with_readback_and_retries_locally(self):
        seed = store.current(self.folder)
        checked = bootstrap.verified_generation(
            self.s, seed["plan"], seed["tokens"], seed["keys"], self.buyer, self.admin, OWNER,
        )
        self.assertFalse(self.admin.writes)
        self.assertTrue(all(method == "GET" or (method, path) == ("POST", a6_provision.REVEAL)
                            for method, path in self.buyer.calls))
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            state, private = root / "state", root / "private"
            state.mkdir(mode=0o700)
            private.mkdir(mode=0o700)
            settings = SimpleNamespace(state=state, private=private, model=MODEL, group=GROUP_ID,
                                       data={"channel_id": CHANNEL_ID})
            bootstrap.install(settings, checked)
            generation = (private / "procurement/current").resolve()
            bootstrap.install(settings, checked)
            self.assertEqual((private / "procurement/current").resolve(), generation)
            self.assertEqual(checked, store.current(private / "procurement"))
            self.assertEqual(len(read_broker.owned_accounts(state / "procurement-scope/owned.json")), len(self.keys))
            self.assertEqual(rc.read_json(state / "provisioned-plan.json"), checked["plan"])

    def test_first_install_rejects_an_unrelated_credential_before_adoption(self):
        seed = store.current(self.folder)
        keys = {**seed["keys"], "1": fixture_key(999)}
        with self.assertRaisesRegex(ValueError, "provider and local credential differ"):
            bootstrap.verified_generation(self.s, seed["plan"], seed["tokens"], keys, self.buyer, self.admin, OWNER)
        self.assertFalse(self.admin.writes)

    def run_cycle(self, market=True):
        return self.mod.Controller(self.s, self.buyer, self.admin, OWNER).run(
            self.snap if market else None, self.report if market else None)

    def held(self):
        inventory = np.audit_provisioned(self.admin, store.current(self.folder)['plan'], GROUP_ID, slots=None)
        return self.mod.funding_holds(self.s, inventory)

    def test_global_wallet_and_exact_key_status_drive_holds_with_unlimited_keys(self):
        self.buyer.tokens[101]['routing_allow_fallback'] = True
        report = self.run_cycle(False)
        self.assertEqual(report['profile'], 'continuous')
        budget = report['a6_budget']
        self.assertEqual(budget['used_units'], 250000)
        self.assertEqual(budget['wallet_units'], 1250000)
        self.assertEqual(budget['global_balance_usd'], 2.5)
        self.assertIsNone(budget['accounts']['1']['remaining_units'])
        self.assertTrue(budget['accounts']['1']['unlimited_quota'])
        self.assertTrue(budget['accounts']['1'].get('token_default_fallback'))
        self.assertIs(budget['accounts']['1'].get('pin_fallback_effective'), False)
        self.assertEqual(budget['accounts']['1'].get('resolved_route_status'), 'pin_elsewhere')
        self.assertEqual(self.held(), set())
        self.buyer.tokens[102]['status'] = 2
        self.buyer.wallet_units = None
        budget = self.run_cycle(False)['a6_budget']
        self.assertTrue(budget['wallet_read_unavailable'])
        self.assertEqual(budget['wallet_units'], 1250000)
        self.assertEqual(self.held(), {2})
        self.buyer.wallet_units = 0
        self.run_cycle(False)
        self.assertEqual(self.held(), {1, 2, 3, 4, 5})
        self.buyer.wallet_units = None
        self.run_cycle(False)
        self.assertEqual(self.held(), {1, 2, 3, 4, 5})
        self.buyer.wallet_units = 25
        self.run_cycle(False)
        self.assertEqual(self.held(), {2})
        self.assertEqual(self.admin.writes, [])

    def test_stale_read_retains_timestamp_but_an_exact_price_hold_takes_effect(self):
        first = self.run_cycle(False)['a6_budget']
        self.buyer.token_read_failures.add(101)
        self.buyer.pins[102].update(status='paused_price_changed', route_effective=False)
        result = self.run_cycle(False)['a6_budget']
        self.assertEqual(result['accounts']['1']['verified_at'], first['accounts']['1']['verified_at'])
        self.assertTrue(result['accounts']['1']['read_unavailable'])
        self.assertEqual(result['accounts']['1']['used_units'], 50000)
        self.assertEqual(self.held(), {2})
        self.buyer.token_read_failures.add(102)
        self.run_cycle(False)
        self.assertEqual(self.held(), {2})
        self.assertEqual(self.admin.writes, [])

    def test_unreadable_wallet_at_startup_preserves_individually_verified_supply(self):
        self.buyer.wallet_units = None
        report = self.run_cycle()
        self.assertIsNone(report['a6_budget']['wallet_units'])
        self.assertEqual(self.held(), set())
        self.assertFalse(self.admin.writes)
        self.assertFalse(self.buyer.receipts)

    def test_observed_ineffective_pin_precedes_cached_route_when_quote_read_fails(self):
        self.run_cycle(False)
        self.buyer.pins[102].update(status='paused_price_changed', route_effective=False)
        self.buyer.listing_read_failures.add(2)
        budget = self.run_cycle(False)['a6_budget']
        self.assertTrue(budget['accounts']['2']['read_unavailable'])
        self.assertFalse(budget['accounts']['2']['route_effective'])
        self.assertEqual(self.held(), {2})

    def test_historical_paid_usage_survives_loss_of_token_metadata_with_exact_identity(self):
        self.run_cycle(False)
        self.buyer.tokens[102]['name'] = 'unrelated-token'
        budget = self.run_cycle(False)['a6_budget']
        self.assertEqual(self.held(), {2})
        self.assertEqual(budget['used_units'], 250000)
        self.assertFalse(budget['usage_complete'])
        self.assertEqual(budget['accounts']['2']['used_units'], 50000)
        self.assertFalse(budget['accounts']['2']['enabled'])

    def test_foreign_native_binding_for_same_merchant_and_model_never_gets_another_key(self):
        foreign = {**self.offers[6], 'listing_id': 806, 'channel_id': 706}
        plan = {'model': MODEL, 'protocol': 'responses', 'accounts': [foreign]}
        self.admin.add(np.render(plan, {'6': fixture_key(123)}, 3, '')['accounts'][0])
        self.admin.accounts[6]['group_ids'] = [9]
        self.assertEqual(self.run_cycle()['action'], 'enrollment_deferred')
        self.assertFalse(self.buyer.receipts)
        self.assertFalse(self.admin.writes)

    def test_full_market_enrollment_recovers_without_issuing_or_grouping_twice(self):
        for _ in range(8):
            out = self.run_cycle()
            docs = store.current(self.folder)
            self.assertEqual({s: docs['keys'][s] for s in self.keys}, self.keys)
            self.assertEqual([self.admin.accounts[i]['concurrency'] for i in range(1, 6)], [9] * 5)
            self.assertEqual(self.held(), set())
            if out['inventory_changed']:
                break
            self.assertEqual(out['action'], 'enrollment_deferred')
            self.assertEqual(len(docs['plan']['accounts']), 5)
        self.assertTrue(out['inventory_changed'], out)
        self.assertEqual(out['action'], 'enrolled')
        self.assertEqual(set(out['a6_budget']['accounts']), set('123456'))
        self.assertEqual(len(self.buyer.receipts), 1)
        self.assertEqual(self.buyer.calls.count(('POST', a6_bind.PIN)), 1)
        self.assertEqual(self.buyer.calls.count(('PUT', '/api/token/')), 0)
        self.assertEqual([p for _, p, _ in self.admin.writes], ['/admin/accounts/data','/admin/accounts/bulk-update'])
        imported = self.admin.writes[0][2]['data']['accounts'][0]
        self.assertNotIn('concurrency', imported)
        self.assertNotIn('quota_limit', imported['extra'])
        self.assertEqual(self.admin.writes[1][2], {'account_ids': [6], 'group_ids': [GROUP_ID]})
        self.assertEqual(self.admin.accounts[6]['credentials']['model_mapping'], {MODEL: MODEL})
        self.assertEqual(self.run_cycle()['action'], 'selection_already_owned')
        self.assertEqual(len(self.admin.accounts), 6)
        self.assertEqual(len(self.admin.writes), 2)

    def test_executable_quote_and_partial_coverage_prevent_unnecessary_issuance(self):
        self.snap['scope'] = 'provisioned_only'
        self.run_cycle()
        self.assertFalse(self.buyer.receipts)
        self.snap['scope'] = 'full_public_search'
        for k in ('input_price_micros', 'output_price_micros'):
            self.buyer.offers[6][k] *= 100
        report = self.run_cycle()
        self.assertIn(report['action'], ('below_replan_saving', 'selection_already_owned'))
        self.assertFalse(self.buyer.receipts)
        self.assertFalse(self.admin.writes)
        self.buyer.offers[1]['input_price_micros'] *= 3
        self.buyer.pins[101]['current_input_price_micros'] = self.buyer.offers[1]['input_price_micros']
        budget = self.run_cycle(False)['a6_budget']
        effective = self.mod.executable_snapshot(self.snap, store.current(self.folder), budget)
        self.assertEqual(effective['items'][0]['input_price_micros'], 330000)
        self.assertEqual(self.snap['items'][0]['input_price_micros'], 110000)
        self.assertEqual(effective['items'][5], self.snap['items'][5])

    def test_thirteenth_historical_binding_can_enter_twelve_merchant_portfolio(self):
        self.buyer.fail_batch = self.buyer.fail_pin = self.admin.fail_stage = self.admin.fail_join = False
        docs = store.current(self.folder)
        for sid in range(7, 14):
            tid = 100 + sid
            offer = quote(sid, int(time.time()))
            name = f'owned-{sid}'
            self.buyer.offers[sid] = offer
            self.buyer.add(tid, {'name': name, 'model_limits': MODEL, 'unlimited_quota': True, 'remain_quota': 0})
            self.buyer.add_pin(tid, sid)
            row = {k: offer[k] for k in np.IDENTITY} | {'account_id': sid - 1, 'model': MODEL} | a6_bind.price(offer)
            single = {'model': MODEL, 'protocol': 'responses', 'accounts': [row]}
            key = fixture_key(tid)
            spec = np.render(single, {str(sid): key}, 8, '')['accounts'][0]
            self.admin.add(spec)
            self.admin.accounts[sid - 1]['group_ids'] = [GROUP_ID]
            docs['plan']['accounts'].append(row)
            docs['tokens'][str(sid)] = tid
            docs['keys'][str(sid)] = key
            docs['ledger']['accounts'][str(sid)] = {'name': name, 'token_id': tid}
            docs['import']['accounts'].append(spec)
        store.commit(self.folder, docs)
        store.write_scope(self.state, store.scope_document(docs['plan']['accounts'], MODEL, GROUP_ID, CHANNEL_ID))
        self.assertEqual(self.run_cycle()['action'], 'enrolled')
        self.assertEqual(len(store.current(self.folder)['plan']['accounts']), 13)
        scoped = read_broker.owned_accounts(self.state / 'procurement-scope' / 'owned.json')
        self.assertEqual(scoped[13], {'supplier_id': 6, 'channel_id': 60, 'listing_id': 600})
        with self.assertRaises(ValueError):
            read_broker.route(read_broker.PREFIX + 'accounts/14', scoped)
        self.assertLessEqual(len(self.run_cycle()['market_plan']['peak_weights']), 12)

    def test_buyer_certification_downgrade_is_replanned_before_issuing_key(self):
        self.buyer.offers[6]['authenticity_guarantee_badge_key'] = 'bronze'
        report = self.run_cycle()
        self.assertIn(report['action'], ('below_replan_saving', 'selection_already_owned'))
        self.assertFalse(self.buyer.receipts)
        self.assertFalse(self.admin.writes)

    def test_verified_native_join_recovers_on_partial_market_after_lost_response(self):
        self.buyer.fail_batch = self.buyer.fail_pin = self.admin.fail_stage = False
        self.assertEqual(self.run_cycle()['action'], 'enrollment_deferred')
        self.assertEqual(self.admin.accounts[6]['group_ids'], [GROUP_ID])
        self.assertEqual(len(store.current(self.folder)['tokens']), 5)
        self.assertTrue(self.run_cycle(False)['inventory_changed'])
        self.assertEqual(len(store.current(self.folder)['tokens']), 6)
        self.assertEqual(len(self.admin.writes), 2)

    def test_continuity_profile_scores_multiple_listings_of_one_new_merchant(self):
        self.s.policy['continuity_first'] = True
        self.buyer.fail_batch = self.buyer.fail_pin = self.admin.fail_stage = self.admin.fail_join = False
        other = {**self.offers[6], 'channel_id': 666, 'listing_id': 6666, 'input_price_micros': 890000,
                 'output_price_micros': 4000000}
        self.snap = page_evidence({**self.snap, 'items': [other, *self.snap['items']],
                                   'public_search_total': 7, 'exact_listings': 7})
        self.assertEqual(self.run_cycle()['action'], 'enrolled')
        self.assertEqual(len(self.buyer.receipts), 1)
        self.assertEqual(self.buyer.pins[106]['channel_id'], 60)
        self.assertEqual(self.admin.accounts[6]['extra']['a6_pool']['listing_id'], 600)

    def test_expensive_independent_spare_is_enrolled_if_sole_primary_has_no_outage_service(self):
        self.s.policy['continuity_first'] = True
        for aid in (2, 3, 4, 5):
            self.admin.accounts[aid]['status'] = 'inactive'
        for k in ('input_price_micros', 'output_price_micros'):
            self.offers[6][k] *= 100
            self.buyer.offers[6][k] = self.offers[6][k]
        self.buyer.fail_batch = self.buyer.fail_pin = self.admin.fail_stage = self.admin.fail_join = False
        report = self.run_cycle()
        self.assertEqual(report['action'], 'enrolled')
        self.assertEqual(report['market_plan']['owned_minimum_outage_service_per_hour'], 0)
        self.assertEqual(report['market_plan']['full_minimum_outage_service_per_hour'], 30)
        self.assertGreater(report['market_plan']['full_primary_usd_per_expected_delivery'],
                           report['market_plan']['owned_primary_usd_per_expected_delivery'])

    def test_only_owned_solver_inputs_can_claim_settled_native_and_token_evidence(self):
        c = continuous.Controller(self.s, self.buyer, self.admin, OWNER)
        live, prospective = c.candidates(self.snap, c.members(), self.report, c.observe())
        incumbent = next(r for r in live if r['supplier_id'] == 3)
        self.assertEqual((incumbent.get('account_id'), incumbent.get('token_id')), (3, 103))
        self.assertTrue(prospective)
        self.assertTrue(all('account_id' not in r and 'token_id' not in r for r in prospective))


if __name__ == '__main__':
    unittest.main()
