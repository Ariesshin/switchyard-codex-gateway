"""HTTP and configuration safety checks. All state lives in disposable local directories."""
from contextlib import closing
import http.client
import json
from pathlib import Path
import secrets
import stat
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from probability_router.console import Console, Store
from probability_router.gateway import Gateway


class SimulatedGateway:
    def __init__(self):
        self.current = None
        self.plans = []

    def apply(self, plan):
        self.plans.append(plan)
        self.current = {'config_revision': plan['revision'], 'ready': True}
        return self.current

    def health(self):
        return self.current

    def stop(self):
        self.current = None


class WebTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.gateway = SimulatedGateway()
        self.store = Store(self.root, 14000, 14001, supervisor=self.gateway)
        self.server = Console(('127.0.0.1', 0), self.store)
        self.addCleanup(self.server.server_close)
        t = threading.Thread(target=self.server.serve_forever, args=(.01,), daemon=True)
        t.start()
        self.addCleanup(self.server.shutdown)
        self.key = secrets.token_urlsafe(30)
        self.workspace = self.store.workspace

    def request(self, path='/api/state', data=None, *, auth=True, headers=None, expected=200):
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        h = {'Authorization': 'Bearer ' + self.server.token} if auth else {}
        if data is not None:
            h.update({'Origin': self.server.origin, 'Content-Type': 'application/json'})
            h['X-Console-Token'] = self.server.token
            if not isinstance(data, bytes):
                data = json.dumps(data).encode()
        h.update(headers or {})
        try:
            conn.request('POST' if data is not None else 'GET', path, data, h)
            r = conn.getresponse()
            raw = r.read()
            self.assertEqual(r.status, expected, (path, r.status))
            self.assertEqual(r.getheader('Cache-Control'), 'no-store')
            self.assertIsNone(r.getheader('Set-Cookie'))
            self.assertIn("frame-ancestors 'none'", r.getheader('Content-Security-Policy'))
            self.assertNotIn(self.key.encode(), raw)
            self.assertNotIn(self.server.token.encode(), raw)
            return json.loads(raw) if r.getheader('Content-Type').startswith('application/json') else raw
        finally:
            conn.close()

    def draft(self):
        state = self.request()
        return {k: state[k] for k in ('revision', 'config', 'runtime', 'providers', 'deployment')}

    def configured(self):
        body = self.draft()
        body['providers'] = [{'id': 'demo', 'name': 'Example', 'format': 'openai_chat', 'preset': 'custom',
                              'base_url': 'https://example.test/v1', 'api_key': self.key}]
        body['config']['candidates'] = [dict(id=cid, model='demo-' + cid, channel='demo', route='direct-' + cid,
            tier=tier, enabled=True, priority=1, input_modalities=['text'], tool_calls=True,
            reference_price_model='demo-' + cid) for cid, tier in [('mini','efficient'), ('pro','capable')]]
        return body

    def save(self, body):
        return {'revision': self.request('/api/save', body)['revision'], 'confirm': True}

    def test_console_and_gateway_bind_without_host_resolution(self):
        config = self.configured()['config']
        with patch('socket.getfqdn', side_effect=AssertionError('unexpected reverse lookup')), \
             patch('socket.gethostbyaddr', side_effect=AssertionError('unexpected DNS query')):
            with Console(('127.0.0.1', 0), self.store) as admin, \
                 Gateway(('127.0.0.1', 0), config, edition='lite') as gateway:
                for listener in (admin, gateway):
                    self.assertEqual(listener.server_name, '127.0.0.1')
                    self.assertGreater(listener.server_port, 0)
                    self.assertEqual(listener.socket.getsockname(), ('127.0.0.1', listener.server_port))
                    self.assertTrue(listener.daemon_threads)
                self.assertEqual(admin.origin, f'http://127.0.0.1:{admin.server_port}')

    def test_gateway_rejects_non_loopback_binding(self):
        with self.assertRaisesRegex(ValueError, 'http_requires_ipv4_loopback'):
            Gateway(('0.0.0.0', 0), self.configured()['config'], edition='lite')

    def test_no_config_needed_before_first_visit(self):
        state = self.request()
        self.assertEqual(state['providers'], [])
        self.assertEqual(state['runtime']['default_route'], 'switchyard-policy')
        self.assertFalse(state['applied'])
        self.assertFalse(state['capabilities']['backend'])
        self.assertFalse(self.workspace.path.exists())
        self.assertFalse((self.root / '.runtime/privacy').exists())
        for path in ('/', '/app.js', '/style.css'):
            self.request(path, auth=False)

    def test_auth_origin_queries_and_host(self):
        for path in ('/api/state', '/api/advisor/logs', '/api/export'):
            self.request(path, auth=False, expected=401)
        self.request(headers={'Host':'example.test'}, expected=403)
        self.request(auth=False, headers={'Cookie':'session=' + self.server.token}, expected=401)
        self.request('/api/state?access=' + self.server.token, auth=False, expected=400)
        self.request(headers={'Authorization':'Bearer \xe9'}, expected=401)
        for header in ('Origin', 'Authorization', 'X-Console-Token', 'Host'):
            self.request('/api/save', {}, headers={header: 'other'}, expected=403)
        self.request('/api/save', {}, headers={'Content-Type':'text/plain'}, expected=400)
        with self.assertRaises(ValueError):
            Console(('0.0.0.0', 0), self.store)

    def test_open_ticket_is_short_lived_and_single_use(self):
        ticket = self.server.open_link().split('#open=')[1]
        self.assertNotEqual(ticket, self.server.token)
        header = {'X-Open-Ticket': ticket, 'Origin': 'https://other.example'}
        self.request('/api/unlock', b'', auth=False, headers=header, expected=403)
        with closing(http.client.HTTPConnection(*self.server.server_address, timeout=5)) as conn:
            header['Origin'] = self.server.origin
            conn.request('POST', '/api/unlock', b'', header)
            response = conn.getresponse()
            self.assertEqual(response.status, 200)
            self.assertTrue(json.loads(response.read())['access'] == self.server.token)
        self.request('/api/unlock', b'', auth=False, headers=header, expected=403)
        with patch('probability_router.console.time.monotonic', return_value=-100):
            expired = self.server.open_link().split('#open=')[1]
        self.assertFalse(self.server.redeem(expired))

    def test_reject_malformed_json_without_exception_detail(self):
        for raw in (b'null', b'[]', b'{', b'\xff', b'{"a":1,"a":2}', b'{"a":Infinity}', b'{"a":1e999}'):
            self.request('/api/save', raw, expected=400)
        # The server rejects an oversized length before accepting the body.
        self.request('/api/preview', b'', headers={'Content-Length':'1048577'}, expected=413)
        for value in (None, [], {'policy': None}, {'schema_version': 1, 'policy': [], 'candidates': []}):
            self.request('/api/save', {**self.draft(), 'config':value}, expected=400)
        self.request('/api/save', b'{"revision":"private"}', expected=409)
        self.assertFalse(self.workspace.path.exists())

    def test_preview_and_save_provider_only_are_offline(self):
        body = self.configured()
        body['config']['candidates'] = []
        with patch('socket.getaddrinfo', wraps=__import__('socket').getaddrinfo) as resolve:
            result = self.request('/api/preview', body)
            self.assertTrue(result['changes'])
            self.assertFalse(self.workspace.path.exists())
            saved = self.save(body)
            self.assertFalse(any(c.args[0] == 'example.test' for c in resolve.call_args_list))
        self.assertTrue(self.request()['providers'][0]['has_key'])
        self.request('/api/apply', saved, expected=400)
        self.assertFalse(self.gateway.plans)
        self.assertEqual(stat.S_IMODE(self.workspace.directory.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.workspace.path.stat().st_mode), 0o600)

    def test_apply_stop_resume_and_rollback_do_not_cross_versions(self):
        doc = self.configured()
        a = self.save(doc)
        self.request('/api/save', doc, expected=409)
        self.request('/api/apply', {'revision':a['revision']}, expected=400)
        self.request('/api/apply', a)
        self.assertTrue(self.request()['applied'])
        plan = self.gateway.plans[-1]
        self.assertTrue(plan['env']['SY_PROVIDER_000'] == self.key)
        for name in ('routes', 'pools', 'runtime'):
            self.assertNotIn(self.key.encode(), plan[name].read_bytes())
            self.assertEqual(stat.S_IMODE(plan[name].stat().st_mode), 0o600)
        d = self.draft()
        d['runtime']['default_route'] = 'switchyard-capable'
        b = self.save(d)
        self.assertFalse(self.request()['applied'])
        self.gateway.stop()
        self.workspace.deploy(self.gateway)
        self.assertEqual(self.gateway.current['config_revision'], a['revision'])
        self.request('/api/test', {**b, 'model':'switchyard-capable'}, expected=400)
        self.request('/api/rollback', a, expected=409)
        self.request('/api/rollback', b)
        state = self.request()
        self.assertEqual(state['runtime']['default_route'], 'switchyard-policy')
        self.assertNotIn(state['revision'], (a['revision'], b['revision']))
        self.assertEqual(len(self.gateway.plans), 2)
        c = {'confirm':True, 'revision':state['revision']}
        self.request('/api/stop', c)
        self.assertIsNone(self.workspace.deploy(self.gateway))
        self.request('/api/apply', c)
        self.assertTrue(self.request()['applied'])

    def test_endpoint_or_protocol_change_requires_reauthorization(self):
        saved = self.save(self.configured())
        for k, v in [('format', 'openai_responses'), ('base_url', 'https://other.example/v1')]:
            d = self.draft()
            p = d['providers'][0]
            p[k] = v
            self.request('/api/discover', {**saved, 'provider':p}, expected=400)
            self.request('/api/preview', d, expected=400)
            self.request('/api/save', d, expected=400)
            p['clear_key'] = True
            self.request('/api/preview', d)
        self.save(d)
        self.assertFalse(self.request()['providers'][0]['has_key'])

    def test_import_export_and_key_rotation(self):
        a = self.save(self.configured())
        exported = self.request('/api/export')
        self.assertNotIn('has_key', exported['providers'][0])
        self.assertNotIn('api_key', exported['providers'][0])
        imported = self.request('/api/import', {**a,'document':exported})
        self.assertTrue(imported['providers'][0]['has_key'])
        exported['providers'][0]['base_url'] = 'https://other.example/v1'
        self.assertFalse(self.request('/api/import', {**a,'document':exported})['providers'][0]['has_key'])
        exported['providers'][0]['api_key'] = self.key
        self.request('/api/import', {**a,'document':exported}, expected=400)
        self.assertEqual(self.draft()['revision'], a['revision'])
        d = self.draft(); d['providers'][0]['api_key'] = secrets.token_urlsafe(32)
        self.assertIn('has_key', self.request('/api/preview', d)['changes'][0]['path'])
        self.assertNotEqual(self.save(d), a)

    def test_failed_write_preserves_private_document(self):
        self.save(self.configured())
        before = self.workspace.path.read_bytes()
        d = self.draft(); d['runtime']['first_byte_timeout'] = 7
        with patch('probability_router.config_transaction.os.replace', side_effect=OSError(self.key)):
            self.request('/api/save', d, expected=503)
        self.assertEqual(before, self.workspace.path.read_bytes())
        self.assertEqual(list(self.workspace.directory.iterdir()), [self.workspace.path])

    def test_untrusted_file_paths_and_locks(self):
        with self.workspace.acquire():
            with self.assertRaises(BlockingIOError):
                self.workspace.acquire()
        p = self.root / 'foreign'; p.write_text(self.key)
        self.workspace.path.symlink_to(p)
        self.request(expected=503)
        self.assertEqual(p.read_text(), self.key)

    def test_privacy_test_cannot_call_a_processor(self):
        body = {'text':'hello reader@example.test', 'settings':{}, 'confirm':True}
        result = self.request('/api/privacy/test', body)
        self.assertIn('[EMAIL_', result['messages'][0]['content'])
        self.assertNotIn('reader@example.test', json.dumps(result))
        for s in ({'local_only':False}, {'processor_url':'https://example.test'}, {'api_key_env':'EXAMPLE'}):
            self.request('/api/privacy/test', {**body, 'settings':s}, expected=400)

    def test_log_is_metadata_only_and_counts_unknown_attempts(self):
        (self.root/'logs').mkdir()
        log = self.root/'logs/decisions.jsonl'
        row = {'requestmodel':'switchyard-synergy','messages':[self.key], 'text':self.key,
               'attempts':[{'candidate':'mini','model':'demo', 'usage':{'prompt_tokens':3,'completion_tokens':2}}],
               'advisor':{'messages':[self.key],'attempts':[{'candidate':'pro','role':'advisor'}]}}
        log.write_text(json.dumps(row)+'\n{')
        state = self.request()
        self.assertEqual(state['usage']['requests'], 1)
        self.assertEqual(state['usage']['unknown_attempts'], 2)
        self.assertEqual(state['usage']['input_tokens'], 3)
        self.assertIsNone(state['usage']['known_cost_usd'])
        self.assertNotIn('messages', state['logs'][0])

    def test_reject_unsafe_flags_and_confused_advisors(self):
        d = self.configured()
        for change in ({'advisor_prefer':['mini']}, {'compaction_timeout':2}, {'decision_threshold':-1},
                       {'advisor_privacy':{'enabled': False}}, {'advisor_enabled': 1}):
            self.request('/api/save', {**d,'runtime':{**d['runtime'], **change}}, expected=400)
        for action in ('apply', 'stop', 'rollback', 'test', 'discover', 'privacy/test', 'import'):
            self.request('/api/' + action, {'revision':d['revision'], 'confirm':1}, expected=400)
        self.assertFalse(self.gateway.plans)


if __name__ == '__main__':
    unittest.main()
