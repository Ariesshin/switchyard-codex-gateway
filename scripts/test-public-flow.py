#!/usr/bin/env python3
"""Offline acceptance test. Build both native binaries first; run with Python 3.11+."""
import http.client
import json
import os
from pathlib import Path
import shutil
import socket
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler

ROOT = Path(__file__).resolve().parents[1]
HOST = '127.0.0.1'
CHAT = '/v1/chat/completions'
DEFAULT = 'switchyard-default'
LITE = ('switchyard-policy', 'switchyard-efficient', 'switchyard-capable')
FULL_ONLY = ('switchyard', 'switchyard-synergy')
ADVICE = 'Synthetic advisor: check the boundary case.'
MODELS = {'fast': 'demo-small', 'spare': 'demo-spare', 'expert': 'demo-large'}
BINARIES = ('switchyard-server-fidelity', 'switchyard-stage-policy')


class Fixture(BaseHTTPRequestHandler):
    timeout = 5

    def log_message(self, *_):
        pass

    def reply(self, data, status=200, kind='application/json'):
        raw = data if isinstance(data, bytes) else json.dumps(data).encode()
        self.send_response(status)
        self.send_header('Content-Type', kind)
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class SystemOne(Fixture):
    def do_GET(self):
        self.server.probes.append(self.path)
        if self.path != '/health' or not self.server.ready:
            return self.reply({'status': 'unavailable'}, 503)
        self.reply({'status': 'ok'})

    def do_POST(self):
        if self.path != '/v1/systemone':
            return self.reply({}, 404)
        self.server.calls.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
        chosen = self.server.choice
        scores = {t: .99 if t == chosen else .01 for t in ('efficient', 'capable')}
        self.reply({'answers': {'tier': {'type': 'choice', 'choice': chosen, 'probabilities': scores}}})


class Chat(Fixture):
    def do_GET(self):
        if self.path != '/v1/models':
            return self.reply({}, 404)
        self.reply({'object': 'list', 'data': [{'id': name} for name in MODELS.values()]})

    def do_POST(self):
        if self.path != CHAT:
            return self.reply({}, 404)
        data = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.server.calls.append(data)
        if getattr(self.server, 'redirect', False) and len(self.server.calls) == 1:
            self.send_response(307)
            self.send_header('Location', CHAT)
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        if data.get('model') not in MODELS.values():
            return self.reply({}, 400)
        if data['model'] == self.server.unavailable:
            return self.reply({'error': {'message': 'Synthetic model unavailable'}}, 503)
        base = {'id': 'chatcmpl-demo', 'model': data['model'], 'created': 1}
        if data.get('stream'):
            # Only the internal advisor requests streaming in these tests.
            def chunk(delta, reason=None):
                choice = {'index': 0, 'delta': delta, 'finish_reason': reason}
                value = {**base, 'object': 'chat.completion.chunk', 'choices': [choice]}
                return 'data: ' + json.dumps(value) + '\n\n'
            stream = chunk({'role': 'assistant', 'content': ADVICE}) + chunk({}, 'stop') + 'data: [DONE]\n\n'
            return self.reply(stream.encode(), kind='text/event-stream')
        message = {'role': 'assistant', 'content': 'OK'}
        self.reply({**base, 'object': 'chat.completion', 'choices': [
            {'index': 0, 'message': message, 'finish_reason': 'stop'}],
            'usage': {'prompt_tokens': 10, 'completion_tokens': 1, 'total_tokens': 11}})


class PublicFlow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Import even the in-process console from disposable public sources. Each
        # test gets its own deployment, logs, privacy store and native processes.
        binaries = ROOT / '.runtime/bin'
        for name in BINARIES:
            path = binaries / name
            if not path.is_file() or path.resolve() != path or not os.access(path, os.X_OK):
                raise RuntimeError(f'Build the native binary first: .runtime/bin/{name}')
        cls.source = Path(cls.enterClassContext(tempfile.TemporaryDirectory(dir=ROOT / '.runtime'))).resolve()
        shutil.copytree(ROOT / 'probability_router', cls.source / 'probability_router',
                        ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
        shutil.copyfile(ROOT / 'reference-prices.json', cls.source / 'reference-prices.json')
        (cls.source / '.runtime').mkdir(mode=0o700)
        (cls.source / '.runtime/bin').mkdir(mode=0o700)
        for name in BINARIES:
            shutil.copy(binaries / name, cls.source / '.runtime/bin' / name)
        sys.path.insert(0, str(cls.source))
        try:
            from probability_router import console
            from probability_router.loopback import LoopbackHTTPServer
            if console.ROOT != cls.source:
                raise RuntimeError('Run this test as a standalone script')
            cls.module = console
            cls.fixture_server = LoopbackHTTPServer
        finally:
            sys.path.pop(0)

    def serve(self, server):
        self.enterContext(server)
        thread = threading.Thread(target=server.serve_forever, args=(.02,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return server

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=ROOT / '.runtime'))).resolve()
        shutil.copytree(self.source, root, dirs_exist_ok=True)
        self.transcript = root / '.runtime/synergy-advisor-transcript.jsonl'
        self.chat = self.serve(self.fixture_server((HOST, 0), Chat))
        self.decision = self.serve(self.fixture_server((HOST, 0), SystemOne))
        self.chat.calls, self.decision.calls, self.decision.probes = [], [], []
        self.chat.unavailable = None
        self.decision.ready, self.decision.choice = True, 'efficient'
        # Reserve both ports simultaneously until the other listeners are bound.
        with socket.socket() as gateway, socket.socket() as backend:
            gateway.bind((HOST, 0))
            backend.bind((HOST, 0))
            self.port, self.backend = gateway.getsockname()[1], backend.getsockname()[1]
            store = self.module.Store(root, self.port, self.backend)
            self.addCleanup(store.supervisor.close)
            self.web = self.serve(self.module.Console((HOST, 0), store))
        state = self.api('state')
        self.assertEqual(state['providers'], [])
        self.assertIsNone(state['runtimeRevision'])
        self.revision = state['revision']
        self.provider = {'id': 'demo', 'name': 'Synthetic Chat', 'format': 'openai_chat',
                         'preset': 'custom', 'base_url': f'http://{HOST}:{self.chat.server_port}/v1'}
        self.config = state['config']
        self.config['policy']['total_deadline_seconds'] = 10
        self.config['candidates'] = [
            {'id': ident, 'channel': 'demo', 'model': model, 'reference_price_model': model,
             'route': 'direct-' + ident, 'tier': 'capable' if ident == 'expert' else 'efficient',
             'enabled': True, 'priority': n, 'input_modalities': ['text'], 'tool_calls': True}
            for n, (ident, model) in enumerate(MODELS.items())]

    def request(self, port, path, body=None, status=200):
        headers = {'Content-Type': 'application/json', 'Connection': 'close'}
        if port == self.web.server_port:
            session = self.web.token
            headers.update({'Authorization': 'Bearer ' + session,
                            'Origin': self.web.origin, 'X-Console-Token': session})
        conn = http.client.HTTPConnection(HOST, port, timeout=20)
        try:
            raw = json.dumps(body).encode() if body is not None else None
            conn.request('POST' if raw else 'GET', path, raw, headers)
            response = conn.getresponse()
            result = json.loads(response.read())
            self.assertEqual(response.status, status, (path, result))
            return result
        finally:
            conn.close()

    def api(self, action, body=None, status=200):
        return self.request(self.web.server_port, '/api/' + action, body, status)

    def confirm(self, action, status=200, **fields):
        return self.api(action, {'revision': self.revision, 'confirm': True, **fields}, status)

    def save(self, edition, default, **runtime):
        doc = {'revision': self.revision, 'providers': [self.provider], 'config': self.config,
               'deployment': {'edition': edition, 'managed_decision': False,
                              'decision_endpoint': f'http://{HOST}:{self.decision.server_port}'},
               'runtime': {'default_route': default, **runtime}}
        preview = self.api('preview', doc)
        self.assertTrue(preview['valid'] and preview['changes'])
        saved = self.api('save', doc)
        self.assertNotEqual(saved['revision'], self.revision)
        self.revision = saved['revision']

    def apply(self, edition):
        result = self.confirm('apply')
        self.assertTrue(result['applied'])
        self.assertEqual(result['health'], {'ready': True, 'backend_ready': True, 'policy_ready': True,
            'decision_ready': edition == 'full', 'edition': edition, 'config_revision': self.revision})
        models = self.request(self.port, '/v1/models')['data']
        modes = LITE + FULL_ONLY if edition == 'full' else LITE
        self.assertCountEqual([m['id'] for m in models],
                              [DEFAULT, *modes, *MODELS, *('direct-' + k for k in MODELS)])

    def route(self, model, *expected, messages=None, **fields):
        before = len(self.chat.calls)
        result = self.request(self.port, CHAT, {'model': model, 'stream': False,
            'messages': messages or [{'role': 'user', 'content': 'Check this step.'}], **fields})
        calls = self.chat.calls[before:]
        self.assertEqual([c['model'] for c in calls], [MODELS[k] for k in expected], model)
        self.assertEqual(result['choices'][0]['message']['content'], 'OK')
        return calls

    def test_lite_policy_aliases_and_single_model_probe(self):
        directory = self.confirm('discover', provider=self.provider)
        self.assertCountEqual(directory['models'], MODELS.values())
        self.save('lite', 'switchyard-capable')
        self.apply('lite')
        for model, target in [(DEFAULT, 'expert'), ('switchyard-policy', 'fast'),
                              ('switchyard-efficient', 'fast'), ('switchyard-capable', 'expert'),
                              ('spare', 'spare'), ('direct-spare', 'spare')]:
            self.route(model, target)
        self.route('switchyard-policy', 'expert', messages=[
            {'role': 'user', 'content': 'Inspect the build.'},
            {'role': 'assistant', 'content': '', 'tool_calls': [{'type': 'function', 'id': 't1',
             'function': {'name': 'build', 'arguments': '{}'}}]},
            {'role': 'tool', 'tool_call_id': 't1', 'content': 'Out of memory'}])
        self.chat.calls.clear()
        for model in FULL_ONLY:
            error = self.request(self.port, CHAT, {'model': model, 'messages': []}, 400)
            self.assertEqual(error['error']['code'], 'model_unavailable_in_lite')
        self.assertEqual(self.chat.calls, [])
        for model, target in [('direct-spare', 'spare'), (DEFAULT, 'expert')]:
            self.chat.calls.clear()
            result = self.confirm('test', model=model)
            self.assertTrue(result['ok'], result)
            self.assertEqual([c['model'] for c in self.chat.calls], [MODELS[target]])
            self.assertEqual(self.chat.calls[0]['messages'], [{'role': 'user', 'content': 'Reply with exactly OK.'}])
        # A failed single-model test must not silently succeed through the spare.
        self.chat.calls.clear()
        self.chat.unavailable = MODELS['fast']
        result = self.confirm('test', model='direct-fast')
        self.assertFalse(result['ok'])
        self.assertEqual([c['model'] for c in self.chat.calls], [MODELS['fast']])
        self.route('switchyard-efficient', 'fast', 'spare')
        self.assertEqual(self.decision.probes + self.decision.calls, [])

    def test_full_five_routes_and_advisor_off_by_default(self):
        self.save('full', 'switchyard')
        self.apply('full')
        for model, target in zip(LITE, ('fast', 'fast', 'expert')):
            self.route(model, target)
        self.assertEqual(self.decision.calls, [])
        self.route('switchyard', 'fast')  # A failed decision would have selected capable.
        self.decision.choice = 'capable'
        self.route(DEFAULT, 'expert')
        self.route('switchyard-synergy', 'fast')
        self.assertEqual(len(self.decision.calls), 3)
        for call in self.decision.calls:
            self.assertEqual(call['questions']['tier']['type'], 'choice')
            self.assertEqual(set(call['questions']['tier']['criteria']), {'efficient', 'capable'})
        self.assertNotEqual(self.decision.calls[0]['questions'], self.decision.calls[-1]['questions'])

    def test_backend_does_not_replay_generation_on_http_redirect(self):
        self.chat.redirect = True
        self.save('lite', 'switchyard-policy')
        self.apply('lite')
        result = self.confirm('test', model='direct-fast')
        self.assertFalse(result['ok'])
        self.assertEqual(len(self.chat.calls), 1)

    def test_synergy_masks_only_advisor_and_preserves_executor_history(self):
        email = 'fixture@example.org'
        messages = [{'role': 'system', 'content': 'EXECUTOR_ONLY'},
                    {'role': 'user', 'content': 'Contact ' + email + ' about the design.'}]
        tools = [{'type': 'function', 'function': {'name': 'synthetic_check', 'parameters': {'type': 'object'}}}]
        for transcript in (False, True):
            self.save('full', 'switchyard-synergy', advisor_enabled=True, advisor_transcript_enabled=transcript)
            self.apply('full')
            self.decision.choice = 'efficient'
            ordinary, = self.route('switchyard-synergy', 'fast', messages=messages)
            self.assertEqual(ordinary['messages'], messages)
            self.decision.choice = 'capable'
            advisor, executor = self.route(DEFAULT, 'expert', 'fast', messages=messages, tools=tools)
            self.assertTrue(advisor['stream'])
            self.assertFalse(advisor.get('tools'))
            self.assertNotIn(email, json.dumps(advisor))
            self.assertNotIn('EXECUTOR_ONLY', json.dumps(advisor))
            self.assertRegex(advisor['messages'][-1]['content'], r'Contact \[EMAIL_\d+\] about the design')
            self.assertEqual(executor['messages'][:-1], messages)
            self.assertIn(ADVICE, executor['messages'][-1]['content'])
            self.assertEqual(executor['tools'][0]['function']['name'], 'synthetic_check')
            entries = self.api('advisor/logs')['entries']
            self.assertEqual(self.transcript.exists(), transcript)
            self.assertEqual(len(entries), int(transcript))
            if transcript:
                self.assertEqual(entries[0]['privacy']['status'], 'sanitized')
                self.assertEqual(entries[0]['messages'], advisor['messages'])
                self.assertEqual(entries[0]['advice'], ADVICE)
                self.assertNotIn(email, json.dumps(entries))
            state = json.dumps(self.api('state'))
            self.assertNotIn(email, state)
            self.assertNotIn(ADVICE, state)

    def test_failed_apply_keeps_live_revision_then_rollback_stop_and_restart(self):
        self.save('lite', 'switchyard-efficient')
        self.apply('lite')
        original = self.revision
        self.decision.ready = False
        self.save('full', 'switchyard-capable')
        self.assertEqual(self.confirm('apply', 503)['error'], 'activation_failed')
        self.assertIn('/health', self.decision.probes)
        state = self.api('state')
        self.assertFalse(state['applied'])
        self.assertEqual((state['runtimeRevision'], state['revision']), (original, self.revision))
        self.assertTrue(state['health']['ready'])
        self.confirm('test', 400, model=DEFAULT)
        self.assertEqual(self.chat.calls, [])
        self.route(DEFAULT, 'fast')
        self.revision = self.confirm('rollback')['revision']
        self.apply('lite')
        self.confirm('stop')
        self.assertIsNone(self.api('state')['runtimeRevision'])
        for port in (self.port, self.backend):
            with socket.socket() as check:
                check.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                check.bind((HOST, port))
                check.listen(1)
        self.apply('lite')
        self.route(DEFAULT, 'fast')


if __name__ == '__main__':
    unittest.main(verbosity=2, catchbreak=True)
