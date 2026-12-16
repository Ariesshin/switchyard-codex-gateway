"""Exercise provider discovery, key binding and the compiler without public network access."""
from http.server import BaseHTTPRequestHandler
import json
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import threading
import tomllib
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from probability_router import catalog
from probability_router.loopback import ThreadingLoopbackServer


class Directory(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        self.server.hits.append((self.path, self.headers))
        if self.path == '/redirect/models':
            self.send_response(307)
            self.send_header('Location', '/v1/models')
            self.end_headers()
            return
        payload = json.dumps({'data': [{'id': 'demo/fast:1'}, {'id': 'demo/fast:1'},
                                      {'id': self.server.marker}, {'id': 'bad\nvalue'}, None]}).encode()
        self.send_response(200)
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class Catalog(unittest.TestCase):
    def setUp(self):
        self.doc = catalog.empty()
        self.key = secrets.token_hex(20)
        self.p = {'id':'demo', 'name':'Example', 'base_url':'https://example.test/v1',
                  'format':'openai_chat', 'preset':'custom', 'api_key':self.key}
        self.c = {'id':'mini', 'model':'demo/fast:1', 'route':'direct-mini', 'tier':'efficient',
                  'channel':'demo', 'reference_price_model':'demo/fast:1', 'input_modalities':['text'],
                  'tool_calls':True, 'enabled':True, 'priority':1}
        self.doc['config']['candidates'].append(self.c)
        self.doc['providers'].append(self.p)

    def checked(self):
        return catalog.validate(self.doc, catalog.empty(), {14001, 14000, 14010})

    def test_urls_and_explicit_decision_port(self):
        for url in ('file:///home', 'http://example.test/v1', 'https://example.test?auth',
                    'https://example.test/#', 'https://user@example.test', 'http://localhost:14010',
                    'http://127.0.0.1:14000/v1', 'https://127.0.0.1', 'https://example.test:70000',
                    'https://example.test/v1/../data', 'https://example.test/v1/messages',
                    'https://example.test/v1\r\nX:Header', 'http://127.0.0.2:15001'):
            with self.subTest(url=url), self.assertRaises(ValueError):
                catalog.endpoint(url, {14010,14000})
        for url in ('https://example.test', 'http://127.0.0.1:14001', 'http://localhost:18000/health'):
            with self.assertRaises(ValueError):
                catalog.endpoint(url, {14001}, decision=True)
        self.assertEqual(catalog.endpoint('http://localhost:18000/', set()), 'http://127.0.0.1:18000')

    def test_alias_collisions_and_unsafe_config(self):
        for cid in (*catalog.RESERVED, 'direct-mini', 'x.y', 'a]b', 'constructor'):
            self.doc['config']['candidates'] = [self.c, {**self.c,'id':cid,'route':'direct-'+cid,'model':'other'}]
            with self.assertRaises(ValueError):
                self.checked()
        self.doc['config']['candidates'] = [self.c]
        for extra in ({'api_key_env':'HOME'}, {'extra_headers':{'x':'x'}}, {'clear_key':True},
                      {'api_key':'a\nb'}, {'name':'bad\nname'}):
            with self.assertRaises(ValueError):
                catalog.provider({**self.p, **extra}, {}, set())
        self.doc['runtime']['default_route'] = 'switchyard'
        with self.assertRaises(ValueError):
            self.checked()

    def test_api_key_is_bound_to_provider_id_address_and_protocol(self):
        old = self.checked()
        changed = catalog.public(old)
        no_key = changed['providers'][0]
        self.assertTrue(catalog.validate(changed, old, set())['providers'][0]['api_key'] == self.key)
        no_key.update(id='new')
        self.assertFalse(catalog.provider(no_key, {'demo':self.p}, set())['api_key'])
        no_key.update(id='demo', base_url='https://new.example/v1')
        with self.assertRaises(ValueError):
            catalog.provider(no_key, {'demo':self.p}, set())

    def test_detect_duplicate_paste_into_exportable_fields(self):
        for field in ('model', 'reference_price_model'):
            original = self.c[field]
            self.c[field] = self.key
            with self.assertRaises(catalog.Invalid):
                self.checked()
            self.c[field] = original
        self.p['base_url'] += '/' + self.key
        with self.assertRaises(catalog.Invalid):
            self.checked()

    def test_render_all_wire_formats_and_dry_run(self):
        self.doc['config']['candidates'].append({**self.c,'enabled':False, 'model':'unused', 'id':'off','route':'direct-off'})
        for fmt, preset in [('openai_chat','opencode_go'),('openai_responses','codex'),('anthropic_messages','anthropic')]:
            with self.subTest(fmt=fmt), tempfile.TemporaryDirectory() as tmp:
                self.p.update(format=fmt,preset=preset)
                doc = self.checked()
                routes, pools, env = catalog.compile_routes(doc)
                self.assertNotIn(self.key.encode(), routes + pools)
                self.assertEqual(tomllib.loads(pools.decode()), doc['config'])
                self.assertEqual(list(tomllib.loads(routes.decode())['routes']), ['mini'])
                path = Path(tmp)/'routes.toml'; path.write_bytes(routes)
                result = subprocess.run([ROOT/'.runtime/bin/switchyard-server-fidelity', '--config', path, '--dry-run'],
                                        cwd=tmp, env=env, capture_output=True, timeout=8)
                self.assertEqual(result.returncode, 0)

    def test_discovery_headers_no_redirects_and_no_reflected_key(self):
        server = ThreadingLoopbackServer(('127.0.0.1',0), Directory)
        server.marker, server.hits = self.key, []
        t = threading.Thread(target=server.serve_forever, args=(.02,), daemon=True)
        t.start(); self.addCleanup(server.server_close); self.addCleanup(server.shutdown)
        base = f'http://127.0.0.1:{server.server_port}'
        for fmt in catalog.PROTOCOLS:
            self.p.update(format=fmt,base_url=base+'/v1')
            data = catalog.discover(self.checked()['providers'][0])
            self.assertEqual(data['models'], ['demo/fast:1'])
            path, headers = server.hits[-1]
            self.assertEqual(path, '/v1/models')
            if fmt == 'anthropic_messages':
                self.assertTrue(headers['x-api-key'] == self.key)
                self.assertNotIn('Authorization',headers)
            else:
                self.assertTrue(headers['Authorization'] == 'Bearer ' + self.key)
                self.assertNotIn('x-api-key',headers)
        self.p['base_url'] = base+'/redirect'
        with self.assertRaisesRegex(catalog.Invalid, '307'):
            catalog.discover(self.checked()['providers'][0])
        self.assertEqual(len(server.hits),4)

    def test_reject_mixed_private_dns_answers_before_dial(self):
        answers = [(None,None,None,None,('127.0.0.1',443))]
        with patch('socket.getaddrinfo', return_value=answers), patch('socket.create_connection') as dial:
            with self.assertRaises(catalog.Invalid):
                catalog.discover(self.checked()['providers'][0])
            dial.assert_not_called()

    def test_example_is_importable(self):
        document = json.loads((ROOT/'examples/two-groups.json').read_text())
        self.assertEqual(document.pop('schema_version'), 2)
        data = catalog.validate(document, catalog.empty(), set(), importing=True)
        self.assertEqual(len(data['config']['candidates']), 2)
        self.assertFalse(catalog.compile_routes(data)[2])


if __name__ == '__main__':
    unittest.main()
