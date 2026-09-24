#!/usr/bin/env python3
"""The edge half of the عیار test-site contract, read from what Caddy itself
makes of deploy/Caddyfile (`caddy adapt`), not from grepping the text.

2026-09-14: app.adaniamzo.com sent every /apps/gold request straight to the
main container, so a prepared candidate could not be tried before Publish.
The fix is one route; this test keeps it exactly one route:

  • app.adaniamzo.com: /apps/gold, /apps/gold/*, /api/gold/* → release gateway,
    ahead of the catch-all; nothing else on that site reaches the gateway;
  • app.mohsenzjg.cfd (same site block) is NOT a test site;
  • notes and the catch-all keep their own upstreams;
  • ayardevelop.com still sends the shop to the gateway, API answers no-store.

    python3 tests/test-ayar-preview-caddy.py [path/to/Caddyfile]
"""
import json
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
GATEWAY = '127.0.0.1:3080'
PREVIEW_PATHS = {'/apps/gold', '/apps/gold/*', '/api/gold/*'}


def fail(msg):
    print('FAIL:', msg, file=sys.stderr)
    raise SystemExit(1)


def dials(node):
    """Every upstream a route (and its subroutes) can proxy to."""
    out = set()
    if isinstance(node, dict):
        if node.get('handler') == 'reverse_proxy':
            out |= {u.get('dial') for u in node.get('upstreams', [])}
        for value in node.values():
            out |= dials(value)
    elif isinstance(node, list):
        for value in node:
            out |= dials(value)
    return out


def site(servers, host):
    for server in servers.values():
        for route in server.get('routes', []):
            hosts = {h for m in route.get('match', []) for h in m.get('host', [])}
            if host in hosts:
                return hosts, route['handle'][0]['routes']
    fail('no site block serves ' + host)


def main():
    caddyfile = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / 'deploy/Caddyfile'
    if not shutil.which('caddy'):
        print('SKIP: caddy is not installed here')
        return
    adapted = subprocess.run(['caddy', 'adapt', '--config', str(caddyfile), '--adapter', 'caddyfile'],
                             capture_output=True, text=True)
    if adapted.returncode:
        fail('caddy adapt: ' + adapted.stderr[-400:])
    servers = json.loads(adapted.stdout)['apps']['http']['servers']

    hosts, routes = site(servers, 'app.adaniamzo.com')
    if 'app.mohsenzjg.cfd' not in hosts:
        fail('the personal site block changed shape')
    preview = [i for i, r in enumerate(routes) if GATEWAY in dials(r)]
    if len(preview) != 1:
        fail('exactly one route on the personal site may reach the gateway, found %d' % len(preview))
    route = routes[preview[0]]
    matchers = route.get('match') or []
    if len(matchers) != 1:
        fail('the test-site route must be one matcher set')
    match = matchers[0]
    if set(match) != {'host', 'path'}:
        fail('the test-site route must match host AND path only: %s' % sorted(match))
    if match['host'] != ['app.adaniamzo.com']:
        fail('only app.adaniamzo.com is the test site, got %s' % match['host'])
    if set(match['path']) != PREVIEW_PATHS:
        fail('test-site paths must be exactly %s, got %s' % (sorted(PREVIEW_PATHS), match['path']))
    catch_all = [i for i, r in enumerate(routes) if not r.get('match') and '127.0.0.1:3000' in dials(r)]
    if not catch_all or catch_all[-1] < preview[0]:
        fail('the test-site route must come before the main container catch-all')
    if dials(route) != {GATEWAY}:
        fail('the test-site route proxies somewhere besides the gateway: %s' % dials(route))
    notes = [r for r in routes if any('/notes/*' in m.get('path', []) for m in r.get('match') or [])]
    if not notes or dials(notes[0]) != {'127.0.0.1:3000', '127.0.0.1:4000'}:
        fail('notes must keep its own auth check and upstream')
    body = json.dumps(route)
    if '"no-store"' not in body:
        fail('test-site API answers must be no-store at the edge too')

    _, shop = site(servers, 'ayardevelop.com')
    to_gateway = [r for r in shop if GATEWAY in dials(r)]
    if len(to_gateway) != 1:
        fail('ayardevelop.com must keep exactly one gateway route')
    paths = {p for m in to_gateway[0].get('match', []) for p in m.get('path', [])}
    for need in ('/', '/api/gold/*', '/apps/gold/*', '/login'):
        if need not in paths:
            fail('ayardevelop.com lost %s from its gateway route' % need)
    if '"no-store"' not in json.dumps(to_gateway[0]):
        fail('ayardevelop.com API no-store header is gone')

    print('PASS: test-site routing — only عیار\'s paths on app.adaniamzo.com reach the release gateway')


if __name__ == '__main__':
    main()
