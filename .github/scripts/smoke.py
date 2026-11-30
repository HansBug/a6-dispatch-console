"""Exercise a freshly built workspace from the host, reading the bootstrap password on stdin."""

import json
import os
import sys
from html.parser import HTMLParser
from http.cookiejar import CookieJar
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener


class Entrypoint(HTMLParser):
    module = None

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == 'script' and attributes.get('type') == 'module':
            self.module = attributes.get('src')


def main():
    origin = 'http://127.0.0.1:' + os.environ.get('WORKSPACE_PORT', '8000')
    jar = CookieJar()
    browser = build_opener(ProxyHandler({}), HTTPCookieProcessor(jar))

    def read(path, *, body=None, csrf=None, status=200):
        headers = {}
        data = None
        if body is not None:
            headers = {'Origin': origin, 'Content-Type': 'application/json'}
            data = json.dumps(body).encode()
        if csrf:
            headers['X-CSRF-Token'] = csrf
        try:
            reply = browser.open(Request(origin + path, data=data, headers=headers), timeout=10)
        except HTTPError as exc:
            reply = exc
        with reply:
            if reply.status != status:
                raise RuntimeError(f'{path} returned HTTP {reply.status}; expected {status}')
            return reply.read()

    read('/healthz')
    read('/readyz')
    read('/login')
    read('/api/session', status=401)
    username = os.environ.get('WORKSPACE_BOOTSTRAP_USERNAME', 'workspace-owner')
    session = json.loads(read('/api/session/login', body={
        'username': username, 'password': sys.stdin.readline().rstrip('\r\n'),
    }))
    assert session['user']['username'] == username and session['user']['role'] == 'admin'
    assert any(cookie.has_nonstandard_attr('HttpOnly') for cookie in jar)
    catalog = json.loads(read('/api/workspace/models'))
    if os.environ.get('A6_BOOTSTRAP_NATIVE_BINDING') == '1':
        assert [row['model'] for row in catalog['models']] == [os.environ['A6_ACTIVE_MODEL']]
    else:
        assert session['workspace']['active_model'] is None and session['workspace']['group_id'] is None
        assert catalog['models'] == [], 'A fresh workspace has no registered models'
        observed = json.loads(read('/api/models?hours=1'))
        assert observed['models'] == [], 'The observer must expose the empty workspace'
    document = Entrypoint()
    document.feed(read('/').decode())
    assert document.module and document.module.startswith('/assets/') and document.module.endswith('.js')
    assert read(document.module)
    read('/api/session/logout', body={}, csrf=session['csrf_token'])
    read(document.module, status=401)
    print('Verified readiness, admin login, model catalog, compiled Vue asset and session revocation.')


if __name__ == '__main__':
    main()
