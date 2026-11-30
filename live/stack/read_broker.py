#!/usr/bin/env python3
"""Serve narrowly scoped Sub2API routing metadata to the host-local monitoring console."""

import argparse
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import stat
import sys
from pathlib import Path
import re
import threading
from urllib.parse import parse_qsl, urlencode, urlsplit


if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from dispatch_config import ACTIVE_MODEL as MODEL, INFERENCE_BASE_URL, CHANNEL_ID as CHANNEL, GROUP_ID as GROUP, native_origin

APP_ROOT = Path(os.environ.get("A6_APP_ROOT", ".")).resolve()
NATIVE = urlsplit(native_origin())
LISTEN_PORT = int(os.environ.get("A6_READ_BROKER_PORT", "8002"))
PREFIX = "/api/v1/admin/"
REGISTRY = APP_ROOT / "state/procurement-scope/owned.json"
NATIVE_ENV = APP_ROOT / "private/sub2.env"
SELECTOR_ENV = APP_ROOT / "private/sub2-read.env"
IDENTITY = ('account_id', 'supplier_id', 'channel_id', 'listing_id')
MAX_REGISTRY_ACCOUNTS = 1024
MAX_REGISTRY_BYTES = 512 * 1024


def owned_accounts(path=REGISTRY):
    # Provisioning replaces this file atomically. Keep a single validated snapshot for each GET.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as handle:
        meta = os.fstat(handle.fileno())
        if (not stat.S_ISREG(meta.st_mode) or meta.st_mode & 0o077
                or meta.st_uid != os.geteuid() or not 1 <= meta.st_size <= MAX_REGISTRY_BYTES):
            raise ValueError('Invalid ownership registry')
        registry = json.loads(handle.read(MAX_REGISTRY_BYTES + 1))
    if (registry.get('version') != 1 or registry.get('model') != MODEL
            or registry.get('channel_id') != CHANNEL or registry.get('group_id') != GROUP):
        raise ValueError('Unexpected registry binding')
    rows = registry.get('accounts')
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_REGISTRY_ACCOUNTS:
        raise ValueError('Invalid ownership registry size')
    for row in rows:
        if (not isinstance(row, dict) or row.get('model') != MODEL
                or any(type(row.get(k)) is not int or row[k] <= 0 for k in IDENTITY)):
            raise ValueError('Invalid account binding')
    if any(len({r[k] for r in rows}) != len(rows) for k in IDENTITY):
        raise ValueError('Duplicate ownership binding')
    return {r['account_id']: {k: r[k] for k in IDENTITY[1:]} for r in rows}

MAX_RESPONSE = 4 * 1024 * 1024


def secret(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        meta = os.fstat(source.fileno())
        if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.geteuid()
                or meta.st_mode & 0o077 or not 1 <= meta.st_size <= 8192):
            raise ValueError("invalid private credential file")
        lines = source.read(8193).decode("ascii").splitlines()
    values = [line.partition("=")[2] for line in lines if line.startswith("SUB2API_ADMIN_KEY=")]
    if len(values) != 1 or not values[0] or not all(c.isprintable() and not c.isspace() for c in values[0]):
        raise ValueError("expected one nonempty management credential")
    return values[0]


def project_fields(source, fields):
    return {field: source[field] for field in fields if field in source}


def account_view(account, owned):
    if type(account.get('id')) is not int or account['id'] not in owned or account.get('group_ids') != [GROUP]:
        raise ValueError('Account outside selector scope')
    if account.get('platform') != 'openai' or account.get('type') != 'apikey':
        raise ValueError('Unexpected account type')
    pools = (account.get('extra') or {}).get('a6_pool') or {}
    if (pools.get('version') != 1 or pools.get('model') != MODEL
            or any(type(pools.get(k)) is not int or pools[k] != v for k, v in owned[account['id']].items())
            or (account.get('credentials') or {}).get('model_mapping') != {MODEL: MODEL}):
        raise ValueError('Native ownership differs from registry')
    result = project_fields(account, (
        'id', 'name', 'notes', 'platform', 'type', 'status', 'schedulable', 'group_ids', 'created_at', 'updated_at',
        'priority', 'concurrency', 'current_concurrency', 'rate_multiplier', 'auto_pause_on_expired', 'expires_at',
        'rate_limit_reset_at', 'overload_until', 'temp_unschedulable_until', 'quota_limit', 'quota_used',
        'quota_daily_limit', 'quota_daily_used', 'quota_weekly_limit', 'quota_weekly_used',
    ))
    credentials = account.get('credentials') or {}
    visible = project_fields(credentials, ('model_mapping', 'pool_mode'))
    if credentials.get('base_url') == INFERENCE_BASE_URL:
        visible['base_url'] = credentials['base_url']
    # A nonempty override must still make the selector reject the account. Header values can contain keys.
    if credentials.get('header_overrides'):
        visible['header_overrides'] = {'configured': True}
    result['credentials'] = visible
    result['credentials_status'] = {'has_api_key': (account.get('credentials_status') or {}).get('has_api_key') is True}
    result['extra'] = project_fields(account.get('extra') or {}, (
        'a6_pool', 'a6_dispatch', 'a6_dispatch_previous', 'a6_dispatch_pending', 'a6_dispatch_health',
        'quota_limit', 'quota_used', 'quota_daily_limit', 'quota_daily_used', 'quota_weekly_limit', 'quota_weekly_used',
        'openai_passthrough', 'openai_ws_force_http', 'openai_responses_mode',
        'upstream_request_id_header', 'model_rate_limits', 'openai_long_context_billing_enabled',
    ))
    return result


def route(target, owned):
    if len(target) > 256 or not target.startswith(PREFIX) or '%' in target or '#' in target:
        raise ValueError('Unsupported observation')
    parts = urlsplit(target)
    resource = parts.path.removeprefix(PREFIX)
    if not parts.query and '?' not in target:
        if resource in (f'channels/{CHANNEL}', f'groups/{GROUP}') or resource in {f'accounts/{i}' for i in owned}:
            return resource, '', None
        raise ValueError('Unsupported observation')
    if resource != 'accounts':
        raise ValueError('Unsupported observation')
    pairs = parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True, max_num_fields=3)
    params = dict(pairs)
    if len(pairs) != 3 or set(params) != {'group', 'page', 'page_size'} or params['group'] != str(GROUP):
        raise ValueError('Unsupported pagination')
    if not all(re.fullmatch(r'[1-9][0-9]{0,2}', params[key]) for key in ('page', 'page_size')):
        raise ValueError('Unsupported pagination')
    page, size = int(params['page']), int(params['page_size'])
    if size > 100:
        raise ValueError('Unsupported page size')
    return resource, '?' + urlencode({'group': GROUP, 'page': page, 'page_size': size}), (page, size)


def observation(resource, query, page, native_key, owned):
    connection = http.client.HTTPSConnection if NATIVE.scheme == 'https' else http.client.HTTPConnection
    conn = connection(NATIVE.hostname, NATIVE.port, timeout=8)
    try:
        conn.request('GET', PREFIX + resource + query, headers={'x-api-key': native_key, 'Accept': 'application/json'})
        res = conn.getresponse()
        if res.status != 200:
            raise ValueError('Native observation unavailable')
        raw = res.read(MAX_RESPONSE + 1)
        if len(raw) > MAX_RESPONSE:
            raise ValueError('Native observation too large')
        payload = json.loads(raw)
    finally:
        conn.close()
    if not isinstance(payload, dict) or payload.get('code') != 0 or not isinstance(payload.get('data'), dict):
        raise ValueError('Invalid native envelope')
    data = payload['data']
    if resource == f'channels/{CHANNEL}':
        if data.get('id') != CHANNEL or data.get('group_ids') != [GROUP]:
            raise ValueError('Unexpected native channel')
        result = project_fields(data, ('id', 'name', 'description', 'status', 'group_ids', 'features', 'billing_model_source',
                                       'model_mapping', 'model_pricing', 'restrict_models', 'created_at', 'updated_at'))
        result['features_config'] = project_fields(data.get('features_config') or {}, ('a6_dispatch',))
        return result
    if resource == f'groups/{GROUP}':
        if data.get('id') != GROUP or data.get('platform') != 'openai':
            raise ValueError('Unexpected native group')
        # Stock Group DTO contains group configuration. Account credentials have their own projection above.
        return data
    if resource != 'accounts':
        if data.get('id') != int(resource.split('/')[1]):
            raise ValueError('Unexpected native account')
        return account_view(data, owned)
    total, items = data.get('total'), data.get('items')
    if type(total) is not int or not 0 <= total <= len(owned) or not isinstance(items, list):
        raise ValueError('Invalid account page')
    page_num, page_size = page
    if (data.get('page'), data.get('page_size')) != page or len(items) != min(page_size, max(0, total-(page_num-1)*page_size)):
        raise ValueError('Unexpected account pagination')
    result = project_fields(data, ('total', 'page', 'page_size', 'pages'))
    result['items'] = [account_view(item, owned) for item in items]
    if len({row['id'] for row in result['items']}) != len(items):
        raise ValueError('Duplicate native account')
    return result


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128

    def __init__(self, native_key, selector_key):
        self.native_key = native_key
        self.selector_key = selector_key.encode()
        self.capacity = threading.BoundedSemaphore(32)
        super().__init__(('127.0.0.1', LISTEN_PORT), Handler)

    def process_request(self, req, peer):
        if self.capacity.acquire(blocking=False):
            try:
                super().process_request(req, peer)
            except BaseException:
                self.capacity.release()
                raise
        else:
            self.shutdown_request(req)

    def process_request_thread(self, req, peer):
        try:
            super().process_request_thread(req, peer)
        finally:
            self.capacity.release()


class Handler(BaseHTTPRequestHandler):
    timeout = 8

    def log_message(self, fmt, *args):
        pass

    def reply(self, status, message, data=None):
        raw = json.dumps({'code': 0 if status == 200 else status, 'message': message, 'data': data}, separators=(',', ':')).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(raw)))
        self.send_header('Connection', 'close')
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(raw)

    def do_GET(self):
        tokens = self.headers.get_all('x-api-key') or []
        if len(tokens) != 1 or not hmac.compare_digest(tokens[0].encode(), self.server.selector_key):
            self.reply(401, 'Reader authentication required')
            return
        if self.headers.get_all('Transfer-Encoding') or self.headers.get('Content-Length', '0') != '0':
            self.reply(400, 'GET must have an empty body')
            return
        try:
            owned = owned_accounts()
        except (OSError, ValueError, AttributeError, TypeError):
            self.reply(503, 'Ownership registry unavailable')
            return
        try:
            resource, query, page = route(self.path, owned)
        except ValueError:
            self.reply(403, 'Observation outside selector scope')
            return
        try:
            data = observation(resource, query, page, self.server.native_key, owned)
        except (OSError, http.client.HTTPException, TypeError, ValueError, AttributeError, KeyError):
            self.reply(503, 'Native observation unavailable')
            return
        self.reply(200, 'success', data)

    def reject_method(self):
        self.reply(405, 'Only GET observations are supported')

    do_POST = do_PUT = do_PATCH = do_DELETE = do_CONNECT = do_TRACE = do_OPTIONS = do_HEAD = reject_method


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--probe', action='store_true')
    args = parser.parse_args()
    selector_key = secret(SELECTOR_ENV)
    if args.probe:
        conn = http.client.HTTPConnection('127.0.0.1', LISTEN_PORT, timeout=6)
        try:
            conn.request('GET', PREFIX + f'groups/{GROUP}', headers={'x-api-key': selector_key})
            if conn.getresponse().status != 200:
                raise SystemExit(1)
        finally:
            conn.close()
        return
    with Server(secret(NATIVE_ENV), selector_key) as server:
        server.serve_forever()


if __name__ == '__main__':
    main()
