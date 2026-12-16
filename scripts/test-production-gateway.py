#!/usr/bin/env python3
"""Real-loopback integration tests; no production traffic or service restarts."""
import base64
import contextlib
import http.client
import io
import json
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from http.server import BaseHTTPRequestHandler

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from probability_router.gateway import Gateway, THRESHOLD, task_state, completion_reason
import probability_router.gateway as gateway_module
from probability_router import runtime_config
from probability_router.loopback import ThreadingLoopbackServer
from probability_router.compaction import COMPACTION_INSTRUCTION, is_compaction


@contextlib.contextmanager
def serving(server):
    thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


class FakeBackend(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *_):
        pass

    def do_GET(self):
        self.server.probes = getattr(self.server, 'probes', 0) + 1
        self.send_response(503 if getattr(self.server, 'fail', False) else 200)
        self.send_header('Content-Length', '2')
        self.end_headers()
        self.wfile.write(b'{}')

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.server.calls.append((self.path, body, dict(self.headers)))
        route = body['model']
        behavior = self.server.behaviors.get(route, 'success')
        if behavior == 'timeout':
            self.server.release.wait(1)
            return
        if isinstance(behavior, int):
            data = b'{"error":{"message":"SECRET_UPSTREAM_ECHO"}}'
            self.send_response(behavior)
            self.send_header('Set-Cookie', 'SECRET_COOKIE')
            self.send_header('X-Provider-Debug', 'SECRET_DEBUG')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if body.get('stream'):
            if route.startswith('route-c') and body.get('reasoning_effort') == 'low':
                # Advisor reply: streamed, no tools, usage reported, clean stop.
                status = self.server.advisor_status
                if status != 200:
                    self.send_response(status)
                    self.send_header('Content-Length', '0')
                    self.end_headers()
                    return
                data = (b'data: {"choices":[{"delta":{"content":"ADVICE: inspect the failing step first."}}]}\n\n'
                        b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
                        b'data: {"choices":[],"usage":{"prompt_tokens":500,"completion_tokens":40}}\n\n'
                        b'data: [DONE]\n\n')
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream')
                self.send_header('Connection', 'close')
                self.end_headers()
                self.wfile.write(data)
                self.close_connection = True
                return
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Connection', 'close')
            self.end_headers()
            self.close_connection = True
            if behavior == 'slow_stream':
                # Real output, then keeps emitting content well past the
                # selection budget; must finish rather than be cut off.
                for i in range(6):
                    self.wfile.write(('data: {"choices":[{"index":0,"delta":{"content":"P%d"}}]}\n\n' % i).encode())
                    self.wfile.flush()
                    self.server.release.wait(.2)
                self.wfile.write(b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')
                self.wfile.flush()
                return
            if behavior == 'summary_slow_complete':
                self.wfile.write(b'data: {"choices":[{"index":0,"delta":{"content":"SUMMARY"}}]}\n\n')
                self.wfile.flush()
                time.sleep(.2)
                self.wfile.write(b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')
                self.wfile.flush()
                return
            if behavior == 'content_then_stall':
                self.wfile.write(b'data: {"choices":[{"index":0,"delta":{"content":"HALF"}}]}\n\n')
                self.wfile.flush()
                self.server.release.wait(1)
                return
            if behavior == 'role_then_stall':
                self.wfile.write(b'data: {"choices":[{"index":0,"delta":{"role":"assistant"}}]}\n\n')
                self.wfile.flush()
                self.server.release.wait(1)
                return
            if behavior == 'partial_then_disconnect':
                self.wfile.write(b'data: {"choices":[{"index":0,"delta":{"content":"DISCARD_ME"}}]}\n\n')
                self.wfile.flush()
                self.server.release.wait(.12)
                try:
                    self.wfile.write(b': ping\n\n')
                    self.wfile.flush()
                except OSError:
                    pass
                self.server.release.wait(.2)
                return
            if behavior == 'partial_then_stall':
                self.wfile.write(b'data: {"choices":[{"index":0,"delta":{"content":"DISCARD_ME"}}]}\n\n')
                self.wfile.flush()
                self.server.release.wait(1)
                return
            if behavior == 'firsterror':
                data = b'event: error\ndata: {"error":{"message":"bad"}}\n\n'
            elif behavior == 'truncated':
                data = b'data: {"choices":[{"delta":{"content":"ONLY_A"}}]}\n\n'
            elif behavior == 'lateerror':
                data = b'data: {"choices":[{"delta":{"content":"ONLY_A"}}]}\n\nevent: error\ndata: {"error":{"message":"SECRET_UPSTREAM_ECHO"}}\n\n'
            elif behavior == 'summary_tool':
                data = b'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"bad","function":{"name":"delete","arguments":"{}"}}]}}]}\n\ndata: {"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}\n\ndata: [DONE]\n\n'
            elif behavior == 'summary_length':
                data = b'data: {"choices":[{"index":0,"delta":{"content":"DISCARD_ME"}}]}\n\ndata: {"choices":[{"index":0,"delta":{},"finish_reason":"length"}]}\n\ndata: [DONE]\n\n'
            elif behavior == 'missingfinish':
                data = b'data: {"choices":[{"delta":{"content":"ONLY_A"}}]}\n\ndata: [DONE]\n\n'
            elif self.path == '/v1/responses':
                # Real protocol sample: visible output text before the terminal event.
                data = (b'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"OK"}\n\n'
                        b'event: response.completed\ndata: {"type":"response.completed","response":{"output":'
                        b'[{"type":"message","content":[{"type":"output_text","text":"OK"}]}]}}\n\n')
            elif self.path == '/v1/messages':
                data = (b'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
                        b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"OK"}}\n\n'
                        b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"}}\n\n'
                        b'event: message_stop\ndata: {"type":"message_stop"}\n\n')
            else:
                data = b'data: {"choices":[{"delta":{"content":"OK"}}]}\n\ndata: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
            self.wfile.write(data)
            self.wfile.flush()
        else:
            # Non-stream success carries visible content for every protocol shape.
            data = json.dumps({'id': route, 'usage': {'input_tokens': 3, 'output_tokens': 2}, 'ok': True,
                               'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': 'OK'}, 'finish_reason': 'stop'}],
                               'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': 'OK'}]}],
                               'content': [{'type': 'text', 'text': 'OK'}], 'stop_reason': 'end_turn'}).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)


class FakeDecision(FakeBackend):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.server.calls.append(body)
        if getattr(self.server, 'busy_count', 0) > 0:
            self.server.busy_count -= 1
            self.send_response(429)
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        if self.server.fail:
            self.send_response(503)
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        p = self.server.probability
        data = json.dumps({'answers': {'tier': {'type': 'choice', 'choice': 'capable' if p >= .5 else 'efficient',
                              'probabilities': {'efficient': 1-p, 'capable': p}}}}).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class Integration(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.temp = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.backend = self.stack.enter_context(serving(ThreadingLoopbackServer(('127.0.0.1', 0), FakeBackend)))
        self.backend.calls, self.backend.behaviors = [], {}
        self.backend.release = threading.Event()
        self.backend.advisor_status = 200
        self.addCleanup(self.backend.release.set)
        self.decision = self.stack.enter_context(serving(ThreadingLoopbackServer(('127.0.0.1', 0), FakeDecision)))
        self.decision.calls, self.decision.probability, self.decision.fail = [], .01, False
        candidates = []
        for name, tier in [('e-first', 'efficient'), ('e-second', 'efficient'), ('c-first', 'capable'), ('c-second', 'capable')]:
            candidates.append({'id': name, 'route': 'route-' + name, 'model': name, 'tier': tier,
                               'enabled': True, 'priority': 0, 'input_modalities': ['text', 'image'], 'tool_calls': True,
                               'channel': 'fake', 'reference_price_model': name})
        config = {'schema_version': 1, 'policy': {'max_total_attempts': 4, 'total_deadline_seconds': 120,
                  'default_tier': 'capable', 'allow_cross_tier_downgrade': False, 'retry_after_output_started': False},
                  'candidates': candidates}
        self.log = Path(self.temp) / 'decisions.jsonl'
        self.start_gateway(config)

    def start_gateway(self, config, **options):
        self.gateway = self.stack.enter_context(serving(Gateway(('127.0.0.1', 0), config,
            backend='http://127.0.0.1:' + str(self.backend.server_port),
            decision_endpoint='http://127.0.0.1:' + str(self.decision.server_port), decision_log=self.log,
            first_byte_timeout=.15, total_timeout=.8, decision_timeout=.2, stream_idle_timeout=.3, **options)))
        self.gateway.privacy_root = Path(self.temp).resolve()
        self.recorded = threading.Event()
        original_record = self.gateway.record
        def record(value):
            original_record(value)
            self.recorded.set()
        self.gateway.record = record

    def get(self, path):
        with contextlib.closing(http.client.HTTPConnection('127.0.0.1', self.gateway.server_port, timeout=3)) as conn:
            conn.request('GET', path)
            response = conn.getresponse()
            return response.status, json.loads(response.read())

    def request(self, model='switchyard-efficient', path='/v1/chat/completions', **extra):
        self.recorded.clear()
        body = {'model': model, 'messages': [{'role': 'user', 'content': 'Solve the actual task SECRET_PROMPT'}], **extra}
        connection = http.client.HTTPConnection('127.0.0.1', self.gateway.server_port, timeout=3)
        try:
            connection.request('POST', path, json.dumps(body), {
                'Content-Type': 'application/json', 'Authorization': 'Bearer test',
                'Cookie': 'SECRET_COOKIE', 'X-Api-Key': 'dummy', 'X-User-Identity': 'user-123',
                'X-Arbitrary-Extension': 'SECRET_EXTENSION', 'Proxy-Authorization': 'SECRET_PROXY',
                'X-Switchyard-Privacy-Space': 'PRIVATE_HEADER', 'Anthropic-Version': '2023-06-01'})
            response = connection.getresponse()
            self.assertNotIn('SECRET_', str(response.getheaders()))
            data = response.read()
            self.assertTrue(self.recorded.wait(2), 'request decision log completed')
            return response.status, data
        finally:
            connection.close()

    def routes(self):
        return [body['model'] for _, body, _ in self.backend.calls]

    def test_runtime_defaults_and_local_only_consent(self):
        defaults = runtime_config.validate({})
        self.assertEqual(defaults, runtime_config.DEFAULTS)
        self.assertEqual(defaults['default_route'], 'switchyard-policy')
        self.assertEqual(self.gateway.edition, 'full')
        self.assertTrue(defaults['advisor_privacy']['enabled'])
        self.assertTrue(defaults['advisor_privacy']['local_only'])
        self.assertIsNone(defaults['advisor_prefer'])
        for flag in ('advisor_enabled', 'synergy_cross_tier_fallback', 'advisor_transcript_enabled'):
            self.assertIs(defaults[flag], False)
            self.assertIs(getattr(self.gateway, flag), False)
            for wrong in (0, 1, None, 'true'):
                with self.assertRaises(ValueError):
                    runtime_config.validate({flag: wrong})
        for settings in ({'processor_url': 'https://example.invalid/v1'}, {'local_only': False},
                         {'api_key_env': 'FAKE_ENV_NAME'}, {'review_with_startlux': True},
                         {'trusted_origin': 'https://example.invalid'}, {'model': 'model-id'}):
            with self.assertRaises(ValueError):
                runtime_config.validate({'advisor_privacy': {'enabled': False, **settings}})
        for wrong in ('switchyard-default', 'not-a-mode', 'e-first', None):
            with self.assertRaises(ValueError):
                runtime_config.validate({'default_route': wrong})
        for name in runtime_config.ROUTES:
            settings = runtime_config.validate({'default_route': name, 'advisor_prefer': ['c-second']})
            with Gateway(('127.0.0.1', 0), self.gateway.config, **runtime_config.kwargs(settings)) as g:
                runtime_config.apply_extra(g, settings)
                self.assertEqual(runtime_config.effective(g), settings)
        for name in runtime_config.FULL_ONLY_ROUTES:
            with self.assertRaisesRegex(ValueError, 'unavailable_in_lite'):
                Gateway(('127.0.0.1', 0), self.gateway.config, edition='lite', default_route=name)
        for name in (*runtime_config.ROUTES, 'switchyard-default', 'e-second'):
            self.gateway.config['candidates'][0]['route'] = name
            with self.assertRaisesRegex(ValueError, 'reserved_candidate_alias'):
                Gateway(('127.0.0.1', 0), self.gateway.config, edition='lite')

    def test_cli_lite_by_default_and_optional_revision_without_model_files(self):
        temp = Path(self.temp)
        pools = temp / 'pools.toml'
        cfg = self.gateway.config
        table = lambda fields: '\n'.join(f'{k}={json.dumps(v)}' for k, v in fields.items())
        pools.write_text('schema_version=1\n[policy]\n' + table(cfg['policy']) + '\n[[candidates]]\n' +
                         table(cfg['candidates'][0]))
        runtime = temp / 'runtime.json'
        runtime.write_text(json.dumps({'default_route': 'switchyard-efficient'}))
        args = ['--port', '0', '--pools', str(pools), '--runtime-config', str(runtime),
                '--backend', f'http://127.0.0.1:{self.backend.server_port}',
                '--decision-endpoint', f'http://127.0.0.1:{self.decision.server_port}',
                '--decision-log', str(self.log), '--advisor-state', str(temp / 'ledger.json'),
                '--advisor-transcript', str(temp / 'qa.jsonl')]
        observed = []
        def inspect_server(g):
            observed.append((g.edition, g.config_revision, g.default_route, g.decision_model))
        with patch.object(Gateway, 'serve_forever', inspect_server):
            gateway_module.main(args + ['--deployment-revision', 'Ab12', '--decision-config', str(temp / 'missing')])
            gateway_module.main(args + ['--edition', 'full'])
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                gateway_module.main(args + ['--deployment-revision', 'not-hex'])
        self.assertEqual(observed[0], ('lite', 'Ab12', 'switchyard-efficient', 'unspecified'))
        self.assertEqual(observed[1][0], 'full')
        self.assertRegex(observed[1][1], '^[a-f0-9]{64}$')
        self.assertFalse((temp / 'qa.jsonl').exists())
        self.assertFalse((temp / 'ledger.json').exists())

    def test_lite_models_health_and_routes_never_probe_or_wait_for_decisions(self):
        self.gateway.config['candidates'][1]['enabled'] = False
        self.start_gateway(self.gateway.config, edition='lite')
        self.gateway.config_revision = 'a3' * 32
        self.decision.fail = True
        pick = {'tier': 'efficient', 'source': 'fall_open', 'image_count': 0, 'confidence': 0}
        with patch.object(gateway_module.stage_policy, 'available', return_value=True), \
             patch.object(gateway_module.stage_policy, 'select', return_value=pick) as picker, \
             patch.object(gateway_module.Handler, 'decide', side_effect=AssertionError), self.gateway.decision_lock:
            status, health = self.get('/health')
            self.assertEqual(status, 200)
            self.assertTrue(health['ready'] and health['backend_ready'] and health['policy_ready'])
            self.assertFalse(health['decision_ready'])
            self.assertEqual(health['edition'], 'lite')
            self.assertEqual(health['config_revision'], self.gateway.config_revision)
            ids = {m['id'] for m in self.get('/v1/models')[1]['data']}
            self.assertEqual(ids, {'switchyard-default', 'switchyard-policy', 'switchyard-efficient',
                                   'switchyard-capable', 'e-first', 'c-first', 'c-second',
                                   'route-e-first', 'route-c-first', 'route-c-second'})
            for model in ('switchyard', 'switchyard-synergy'):
                status, data = self.request(model)
                self.assertEqual(status, 400)
                self.assertEqual(json.loads(data)['error']['code'], 'model_unavailable_in_lite')
            self.assertEqual(self.request('e-second')[0], 400)
            self.assertEqual(self.request('SECRET_UNRECOGNIZED')[0], 400)
            self.assertNotIn('SECRET_UNRECOGNIZED', self.log.read_text())
            self.assertEqual(self.routes(), [])
            for model in ('switchyard-default', 'switchyard-policy', 'switchyard-efficient',
                          'switchyard-capable', 'c-second'):
                self.assertEqual(self.request(model, stream=True)[0], 200)
            self.assertEqual(picker.call_count, 2)
            self.assertEqual(self.routes(), ['route-e-first'] * 3 + ['route-c-first', 'route-c-second'])
        self.assertEqual(self.decision.calls, [])
        self.assertEqual(getattr(self.decision, 'probes', 0), 0)

    def test_full_default_alias_preserves_all_five_mode_semantics(self):
        self.decision.probability = .99
        pick = {'tier': 'efficient', 'source': 'fall_open', 'image_count': 0, 'confidence': 0}
        with patch.object(gateway_module.stage_policy, 'select', return_value=pick):
            for model, route in [('switchyard-policy', 'route-e-first'), ('switchyard', 'route-c-first'),
                                 ('switchyard-synergy', 'route-e-first'), ('switchyard-capable', 'route-c-first'),
                                 ('switchyard-efficient', 'route-e-first')]:
                self.gateway.default_route = model
                self.assertEqual(self.request('switchyard-default')[0], 200)
                self.assertEqual(self.routes()[-1], route)
                event = json.loads(self.log.read_text().splitlines()[-1])
                self.assertEqual(event['request_alias'], 'switchyard-default')
                self.assertEqual(event['requestmodel'], model)
        self.assertEqual(len(self.decision.calls), 2)
        self.decision.fail = True
        status, health = self.get('/health')
        self.assertEqual(status, 503)
        self.assertTrue(health['backend_ready'])
        self.assertFalse(health['decision_ready'])
        self.assertEqual(health['edition'], 'full')

    def test_groups_order_and_protocol_body_preservation(self):
        for group, route, path in [('switchyard-efficient', 'route-e-first', '/v1/chat/completions'),
                                   ('switchyard-capable', 'route-c-first', '/v1/messages'),
                                   ('switchyard-efficient', 'route-e-first', '/v1/responses')]:
            status, _ = self.request(group, path, tools=[{'type': 'function', 'function': {'name': 'test'}}], temperature=.3)
            self.assertEqual(status, 200)
            actual_path, body, headers = self.backend.calls[-1]
            self.assertEqual(actual_path, path)
            self.assertEqual(body['model'], route)
            self.assertEqual(body['temperature'], .3)
            self.assertNotIn('SECRET_', str(headers))
            self.assertFalse({'authorization', 'cookie', 'x-api-key', 'proxy-authorization'} &
                             {h.lower() for h in headers})
            self.assertNotIn('user-123', str(headers))
            self.assertNotIn('PRIVATE_HEADER', str(headers))
            self.assertEqual('Anthropic-Version' in headers, path == '/v1/messages')
            self.assertEqual(int(headers['Content-Length']), len(json.dumps(body, ensure_ascii=False, allow_nan=False).encode()))

    def test_direct_alias_and_exact_route_never_fallback(self):
        for alias in ('e-first', 'route-e-first'):
            self.backend.behaviors['route-e-first'] = 429
            status, _ = self.request(alias)
            self.assertEqual(status, 429)  # Exact routes preserve upstream quota/rate errors.
        self.assertEqual(self.routes(), ['route-e-first', 'route-e-first'])

    def test_same_tier_rescue_and_no_cross_tier(self):
        for status in (429, 401, 403, 408, 500, 502, 503, 504):
            self.backend.calls.clear()
            self.backend.behaviors['route-e-first'] = status
            self.assertEqual(self.request()[0], 200)
            self.assertEqual(self.routes(), ['route-e-first', 'route-e-second'])
        self.backend.behaviors['route-e-second'] = 429
        self.backend.calls.clear()
        self.assertEqual(self.request()[0], 502)
        self.assertEqual(self.routes(), ['route-e-first', 'route-e-second'])

    def test_auto_cross_tier_both_directions_and_forced_isolation(self):
        self.gateway.config['policy']['auto_cross_tier_fallback'] = True
        for p, chosen, backup in [(.01, 'e', 'c'), (.9, 'c', 'e')]:
            self.decision.probability = p
            self.backend.behaviors = {'route-' + chosen + '-first': 502,
                                      'route-' + chosen + '-second': 429}
            self.backend.calls.clear()
            self.assertEqual(self.request('switchyard', stream=True)[0], 200)
            self.assertEqual(self.routes(), ['route-' + chosen + '-first',
                                            'route-' + chosen + '-second', 'route-' + backup + '-first'])
            event = json.loads(self.log.read_text().splitlines()[-1])
            self.assertTrue(event['transport_succeeded'])
            self.assertTrue(event['cross_tier_fallback'])
            self.assertNotEqual(event['tier'], event['selectedtier'])
            self.backend.calls.clear()
            forced = 'switchyard-efficient' if chosen == 'e' else 'switchyard-capable'
            self.assertEqual(self.request(forced)[0], 502)
            self.assertEqual(len(self.routes()), 2)

    def test_cross_tier_global_budget_and_deadline(self):
        self.gateway.config['policy']['auto_cross_tier_fallback'] = True
        self.backend.behaviors = {'route-e-first': 502, 'route-e-second': 503}
        self.gateway.config['policy']['max_total_attempts'] = 2
        self.assertEqual(self.request('switchyard')[0], 502)
        self.assertEqual(self.routes(), ['route-e-first', 'route-e-second'])
        self.backend.calls.clear()
        self.gateway.total_timeout = .05
        self.backend.behaviors = {'route-e-first': 'timeout'}
        self.gateway.config['policy']['max_total_attempts'] = 4
        start = time.monotonic()
        self.assertEqual(self.request('switchyard')[0], 502)
        self.assertLess(time.monotonic() - start, .5)
        self.assertEqual(self.routes(), ['route-e-first'])

    def test_all_candidates_fail_once_without_gateway_retry(self):
        self.gateway.config['policy']['auto_cross_tier_fallback'] = True
        self.backend.behaviors = {c['route']: 503 for c in self.gateway.config['candidates']}
        self.assertEqual(self.request('switchyard')[0], 502)
        self.assertEqual(len(self.routes()), 4)
        self.assertEqual(len(set(self.routes())), 4)

    def test_decision_queue_wait_and_bounded_timeout(self):
        # Start the real lock contention when the handler reaches the queue,
        # not before the HTTP client and server threads have been scheduled.
        self.gateway.total_timeout = 2.5
        self.gateway.decision_timeout = 1.5
        lock = self.gateway.decision_lock
        lock.acquire()
        release = threading.Timer(.05, lock.release)
        def acquire(*, timeout):
            release.start()
            return lock.acquire(timeout=timeout)
        with patch.object(self.gateway, 'decision_lock', wraps=lock) as gate:
            gate.acquire.side_effect = acquire
            self.assertEqual(self.request('switchyard')[0], 200)
        release.join()
        event = json.loads(self.log.read_text().splitlines()[-1])
        self.assertGreater(event['decision_queue_ms'], 20)
        self.assertTrue(event['decision_called'])
        self.assertEqual(event['decision_status'], 'model_choice', event.get('decision_error'))
        self.assertGreater(event['decision_call_ms'], 0)
        self.assertNotIn('decision_unavailable', event['errors'])
        self.gateway.decision_lock.acquire()
        count = len(self.decision.calls)
        self.gateway.decision_timeout = .7
        try:
            with patch.object(gateway_module, 'DECISION_QUEUE_WAIT', .12), \
                 patch.object(self.gateway, 'decision_lock', wraps=lock) as gate:
                self.assertEqual(self.request('switchyard')[0], 200)
                gate.acquire.assert_called_once_with(timeout=.12)
        finally:
            self.gateway.decision_lock.release()
        event = json.loads(self.log.read_text().splitlines()[-1])
        self.assertIn('decision_unavailable', event['errors'])
        self.assertEqual(len(self.decision.calls), count)
        self.assertFalse(event['decision_called'])
        self.assertEqual(event['decision_status'], 'queue_timeout')
        self.assertNotIn('decision_call_ms', event)
        self.assertLess(event['decision_queue_ms'], 500)

    def summary_request(self, model='switchyard'):
        return self.request(model, stream=True, messages=[{'role':'user','content':'Remember all constraints.'},{'role':'user','content':COMPACTION_INSTRUCTION}])

    def test_compaction_429_and_partial_failure_are_internal(self):
        self.gateway.compaction_first_output_timeout=.08
        self.gateway.compaction_attempt_timeout=.18
        self.gateway.compaction_timeout=1
        self.gateway.first_byte_timeout=.6
        self.gateway.config['policy']['auto_cross_tier_fallback']=True
        self.decision.probability=.9
        self.backend.behaviors={'route-c-first':429,'route-c-second':'partial_then_stall'}
        status,data=self.summary_request()
        self.assertEqual(status,200)
        self.assertIn(b'OK',data)
        self.assertNotIn(b'DISCARD_ME',data)
        self.assertNotIn(b'error',data)
        self.assertEqual(self.routes(),['route-c-first','route-c-second','route-e-first'])
        self.assertEqual(len(self.decision.calls),1)
        event=json.loads(self.log.read_text().splitlines()[-1])
        self.assertEqual(event['request_kind'],'compaction')
        self.assertEqual(event['delivery_mode'],'atomic')
        self.assertTrue(event['transport_succeeded'])
        self.assertEqual(event['errors'],[])
        self.assertTrue(event['cross_tier_fallback'])

    def test_compaction_role_only_does_not_consume_completion_budget(self):
        self.gateway.compaction_first_output_timeout=.06
        self.gateway.compaction_attempt_timeout=.5
        self.gateway.compaction_timeout=1
        self.gateway.first_byte_timeout=.7
        self.backend.behaviors={'route-e-first':'role_then_stall'}
        start=time.monotonic()
        status,data=self.summary_request('switchyard-efficient')
        self.assertEqual(status,200)
        self.assertIn(b'OK',data)
        self.assertLess(time.monotonic()-start,.4)
        self.assertEqual(self.routes(),['route-e-first','route-e-second'])

    def test_decision_busy_retries_within_deadline(self):
        # Leave room for the configured two-second decision budget after the
        # executor reserve. The default tiny fixture budget left only 100 ms
        # for both HTTP requests after the 500 ms retry delay.
        self.gateway.total_timeout = 3
        self.gateway.decision_timeout = 2
        self.decision.busy_count = 1
        status, _ = self.request('switchyard')
        self.assertEqual(status, 200)
        event = json.loads(self.log.read_text().splitlines()[-1])
        self.assertEqual(event['decision_status'], 'model_choice', event.get('decision_error'))
        self.assertEqual(event['decision_busy_retries'], 1)
        self.assertEqual(len(self.decision.calls), 2)
        self.assertLess(event['decision_call_ms'], self.gateway.decision_timeout * 1000)

    def test_busy_retry_never_restarts_the_selection_budget(self):
        handler = object.__new__(gateway_module.Handler)
        handler.server = self.gateway
        self.gateway.decision_timeout = 2
        # A request budget of 800 ms leaves 600 ms after the executor reserve.
        # Verify the exact remaining budget and a late wakeup without relying
        # on the host scheduler to wake up inside a 100 ms window.
        for wake, expected_calls in ((.5, 2), (.61, 1)):
            now = [1.0]
            record = {'errors': [], 'decision_called': False}
            self.gateway.decision_retry_at = 0
            answers = [ValueError('estimator_http_429'), {'raw_probabilities': {'capable': 0.01}}]
            def advance(seconds):
                self.assertEqual(seconds, .5)
                now[0] += wake
            with patch.object(gateway_module, 'time') as clock, \
                 patch.object(gateway_module.direct_choice, 'evaluate', side_effect=answers) as call:
                clock.monotonic.side_effect = lambda: now[0]
                clock.sleep.side_effect = advance
                choice = handler.decide({}, [], False, record, 1.8)
            self.assertEqual(call.call_count, expected_calls)
            self.assertAlmostEqual(call.call_args_list[0].kwargs['timeout'], .6)
            if expected_calls == 2:
                self.assertAlmostEqual(call.call_args_list[1].kwargs['timeout'], .1)
                self.assertEqual((choice, record['decision_status']), ('efficient', 'model_choice'))
            else:
                self.assertEqual((choice, record['decision_error']), ('capable', 'decision_timeout'))

    def test_decision_http_failure_is_classified(self):
        self.decision.fail = True
        self.assertEqual(self.request('switchyard')[0], 200)
        event = json.loads(self.log.read_text().splitlines()[-1])
        self.assertEqual(event['decision_error'], 'estimator_http_503')
        self.assertEqual(event['decision_status'], 'call_failed')

    def test_estimator_overload_stops_retries_then_probes_after_cooldown(self):
        self.gateway.total_timeout = 5
        self.gateway.decision_timeout = 3
        self.decision.busy_count = 100
        self.assertEqual(self.request('switchyard')[0], 200)
        event = json.loads(self.log.read_text().splitlines()[-1])
        self.assertEqual(event['decision_error'], 'estimator_http_429')
        self.assertLess(event['decision_call_ms'], 2500)
        calls = len(self.decision.calls)
        self.decision.busy_count = 0
        self.assertEqual(self.request('switchyard')[0], 200)
        event = json.loads(self.log.read_text().splitlines()[-1])
        self.assertEqual(event['decision_status'], 'cooldown_fallback')
        self.assertEqual(len(self.decision.calls), calls)
        self.assertEqual(self.routes(), ['route-c-first', 'route-c-first'])
        self.gateway.decision_retry_at = time.monotonic() - 1
        self.assertEqual(self.request('switchyard', stream=True)[0], 200)
        event = json.loads(self.log.read_text().splitlines()[-1])
        self.assertEqual(event['decision_status'], 'model_choice')
        self.assertEqual(self.routes()[-1], 'route-e-first')
        attempt = event['attempts'][0]
        self.assertLessEqual(attempt['headers_ms'], attempt['first_progress_ms'])
        self.assertLessEqual(attempt['first_progress_ms'], attempt['first_output_ms'])

    def test_compaction_production_attempt_budget(self):
        # Longer summary ceilings let the client receive a complete checkpoint.
        self.assertEqual(self.gateway.compaction_timeout, 420)
        self.assertEqual(self.gateway.compaction_attempt_timeout, 360)
        self.assertEqual(self.gateway.compaction_first_output_timeout, 120)

    def test_compaction_slow_generation_completes_atomically(self):
        self.gateway.compaction_first_output_timeout = .1
        self.gateway.compaction_attempt_timeout = .4
        self.gateway.compaction_timeout = 1
        self.backend.behaviors = {'route-e-first': 'summary_slow_complete'}
        status, data = self.summary_request('switchyard-efficient')
        self.assertEqual(status, 200)
        self.assertIn(b'SUMMARY', data)
        self.assertIn(b'[DONE]', data)
        self.assertEqual(self.routes(), ['route-e-first'])

    def test_compaction_invalid_summary_is_discarded(self):
        for behavior in ('truncated','lateerror','missingfinish','summary_length','summary_tool'):
            self.backend.calls.clear()
            self.backend.behaviors={'route-e-first':behavior}
            status,data=self.summary_request('switchyard-efficient')
            self.assertEqual(status,200,behavior)
            self.assertIn(b'OK',data)
            self.assertNotIn(b'ONLY_A',data)
            self.assertNotIn(b'DISCARD_ME',data)
            self.assertNotIn(b'delete',data)
            self.assertEqual(self.routes(),['route-e-first','route-e-second'])

    def test_compaction_client_cancel_stops_fallback(self):
        self.gateway.compaction_attempt_timeout=.7
        self.backend.behaviors={'route-e-first':'partial_then_disconnect'}
        body={'model':'switchyard-efficient','stream':True,'messages':[{'role':'user','content':COMPACTION_INSTRUCTION}]}
        connection=http.client.HTTPConnection('127.0.0.1',self.gateway.server_port,timeout=1)
        connection.request('POST','/v1/chat/completions',json.dumps(body),{'Content-Type':'application/json'})
        connection.close()
        self.assertTrue(self.recorded.wait(2))
        # Disconnect may be observed before starting the first candidate, or
        # during its stream. Neither case may launch a fallback candidate.
        self.assertIn(self.routes(), ([], ['route-e-first']))
        event=json.loads(self.log.read_text().splitlines()[-1])
        self.assertIn('client_disconnected',event['errors'])
        self.assertFalse(event['transport_succeeded'])

    def test_compaction_exact_marker_only_and_direct_stays_direct(self):
        self.assertFalse(is_compaction({'messages':[{'role':'user','content':'please compact'}]}))
        self.assertFalse(is_compaction({'messages':[{'role':'assistant','content':COMPACTION_INSTRUCTION}]}))
        self.assertFalse(is_compaction({'messages':[{'role':'user','content':COMPACTION_INSTRUCTION+'extra'}]}))
        self.backend.behaviors={'route-e-first':429}
        self.assertEqual(self.summary_request('e-first')[0],429)
        self.assertEqual(self.routes(),['route-e-first'])

    def test_image_diagnostic_reasons_and_nested_url(self):
        image = 'data:image/png;base64,' + base64.b64encode(b'\x89PNG\r\n\x1a\nTEST').decode()
        for block, expected in [
            ({'type':'input_image','image_url':{'type':'url','data':{'url':image}}}, None),
            ({'type':'image_url','image_url':{'url':'https://do-not-fetch.invalid/x'}}, 'image_not_embedded_or_unknown_shape'),
        ]:
            details = {}
            _, images, visual, unavailable = task_state({'messages':[{'role':'user','content':[block]}]}, details)
            self.assertTrue(visual)
            self.assertEqual(details.get('visual_unavailable_reason'), expected)
            self.assertEqual(unavailable, expected is not None)
            if expected is None:self.assertEqual(images,[image])
        details = {}
        state, samples, visual, unavailable = task_state({'messages':[{'role':'user','content':[{'type':'image_url','image_url':image}]*3}]}, details)
        self.assertFalse(unavailable)
        self.assertEqual(samples,[image,image])
        self.assertNotIn('visual_unavailable_reason', details)
        self.assertEqual(details['image_count'], 3)
        self.assertEqual(details['decision_image_count'], 2)
        meta=json.loads(state['evidence'][-1]['content'])
        self.assertEqual(meta['total_image_count'],3)
        self.assertEqual(meta['unseen_image_count'],1)

    def test_latest_two_images_to_decision_all_images_to_business(self):
        images=['data:image/png;base64,'+base64.b64encode(b'\x89PNG\r\n\x1a\n'+bytes([n])).decode() for n in range(4)]
        messages=[{'role':'user','content':[{'type':'text','text':'Compare the screenshots.'}]+[{'type':'image_url','image_url':{'url':v}} for v in images]}]
        before=json.dumps(messages)
        self.assertEqual(self.request('switchyard',messages=messages)[0],200)
        actual=self.decision.calls[-1]
        self.assertEqual(actual['images'],images[-2:])
        metadata=json.loads(actual['state']['evidence'][-1]['content'])
        self.assertEqual(metadata['total_image_count'],4)
        self.assertEqual(metadata['sample_image_count'],2)
        self.assertEqual(self.backend.calls[-1][1]['messages'],messages)
        self.assertEqual(json.dumps(messages),before)
        record=json.loads(self.log.read_text().splitlines()[-1])
        self.assertTrue(record['decision_called'])
        self.assertEqual(record['image_count'],4)
        self.assertEqual(record['decision_image_count'],2)

    def test_invalid_400_not_retried(self):
        self.backend.behaviors['route-e-first'] = 400
        self.assertEqual(self.request()[0], 400)
        self.assertEqual(self.routes(), ['route-e-first'])

    def test_upstream_errors_do_not_echo_credentials_or_headers(self):
        for model, behavior, status in [('switchyard', 400, 400), ('e-first', 401, 401),
                                        ('e-first', 429, 429), ('e-first', 503, 503),
                                        ('switchyard', 'lateerror', 200)]:
            self.backend.calls.clear()
            self.backend.behaviors = {'route-e-first': behavior}
            result, data = self.request(model, stream=True)
            self.assertEqual(result, status)
            self.assertEqual(self.routes(), ['route-e-first'])
            self.assertNotIn(b'SECRET_', data)
            self.assertNotIn('SECRET_', self.log.read_text())

    def test_auto_threshold_real_http_decision_and_failover(self):
        self.assertEqual(THRESHOLD, .1147787322531161)
        for p, expected in [(.01, 'route-e-first'), (.12, 'route-c-first')]:
            self.decision.probability = p
            self.assertEqual(self.request('switchyard')[0], 200)
            self.assertEqual(self.routes()[-1], expected)
        self.decision.fail = True
        self.assertEqual(self.request('switchyard')[0], 200)
        self.assertEqual(self.routes()[-1], 'route-c-first')
        self.assertIn('decision_unavailable', self.log.read_text())

    def test_policy_and_original_auto_are_independent(self):
        self.gateway.config['policy']['default_tier'] = 'efficient'
        self.decision.probability = .99
        choice = {'tier': 'efficient', 'source': 'fall_open', 'confidence': 0, 'image_count': 0}
        with patch.object(gateway_module.stage_policy, 'select', return_value=choice) as picker:
            with self.gateway.decision_lock, patch.object(gateway_module, 'task_state', side_effect=AssertionError):
                self.assertEqual(self.request('switchyard-policy', stream=True)[0], 200)
            self.assertEqual(self.decision.calls, [])
            self.assertEqual(self.request('switchyard', stream=True)[0], 200)
            self.assertEqual(picker.call_count, 1)
        self.assertEqual(len(self.decision.calls), 1)
        self.assertEqual(self.routes(), ['route-e-first', 'route-c-first'])
        policy, auto = map(json.loads, self.log.read_text().splitlines())
        self.assertEqual(policy['decision_status'], 'policy_fall_open')
        self.assertFalse(policy['decision_called'])
        self.assertIsNone(policy['decision_model'])
        self.assertIsNone(policy['probabilities'])
        self.assertNotIn('advisor', policy)
        self.assertEqual(auto['decision_status'], 'model_choice')
        self.assertTrue(auto['decision_called'])
        self.assertNotIn('SECRET_', self.log.read_text())

    def test_policy_uses_only_enabled_eligible_routes_and_bounded_fallback(self):
        cfg = self.gateway.config
        cfg['policy']['auto_cross_tier_fallback'] = True
        cfg['candidates'][0]['enabled'] = False
        cfg['candidates'][2]['input_modalities'] = ['text']
        self.backend.behaviors = {'route-e-second': 429}
        choice = {'tier': 'efficient', 'source': 'fall_open', 'confidence': 0, 'image_count': 1}
        with patch.object(gateway_module.stage_policy, 'select', return_value=choice):
            self.assertEqual(self.request('switchyard-policy')[0], 200)
            self.assertEqual(self.routes(), ['route-e-second', 'route-c-second'])
            self.assertTrue(json.loads(self.log.read_text().splitlines()[-1])['cross_tier_fallback'])
            cfg['policy']['auto_cross_tier_fallback'] = False
            self.backend.calls.clear()
            self.assertEqual(self.request('switchyard-policy')[0], 502)
            self.assertEqual(self.routes(), ['route-e-second'])
            cfg['policy']['auto_cross_tier_fallback'] = True
            cfg['policy']['max_total_attempts'] = 1
            self.backend.calls.clear()
            self.assertEqual(self.request('switchyard-policy')[0], 502)
            self.assertEqual(self.routes(), ['route-e-second'])
        self.assertEqual(self.decision.calls, [])

    def test_missing_policy_engine_never_silently_invokes_decision_service(self):
        with patch.object(gateway_module.stage_policy, 'BINARY', Path(self.temp) / 'missing'):
            with contextlib.closing(http.client.HTTPConnection('127.0.0.1', self.gateway.server_port, timeout=2)) as conn:
                conn.request('GET', '/v1/models')
                self.assertNotIn('switchyard-policy', [m['id'] for m in json.loads(conn.getresponse().read())['data']])
            status, data = self.request('switchyard-policy')
            self.assertEqual(status, 503)
            self.assertEqual(json.loads(data)['error']['code'], 'policy_unavailable')
            self.assertEqual(self.routes(), [])
            self.assertEqual(self.decision.calls, [])
            self.assertEqual(self.request('switchyard')[0], 200)

    @unittest.skipUnless(gateway_module.stage_policy.available(), 'build with bash bin/build-stage-policy.sh')
    def test_native_policy_all_protocols_and_no_replay_after_commit(self):
        self.gateway.config['policy'].update(default_tier='efficient', auto_cross_tier_fallback=True)
        self.gateway.decision_threshold = 0  # unrelated to the rule threshold
        self.gateway.decision_retry_at = time.monotonic() + 999
        self.assertEqual(self.request('switchyard-policy')[0], 200)
        self.assertEqual(self.summary_request('switchyard-policy')[0], 200)
        messages = [{'role': 'assistant', 'content': [{'type': 'tool_use', 'id': 'call1', 'name': 'bash', 'input': {}}]},
                    {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 'call1', 'content': 'MemoryError'}]}]
        self.assertEqual(self.request('switchyard-policy', '/v1/messages', messages=messages)[0], 200)
        self.assertEqual(self.backend.calls[-1][1]['messages'], messages)
        items = [{'type': 'function_call', 'call_id': 'call1', 'name': 'bash', 'arguments': '{}'},
                 {'type': 'function_call_output', 'call_id': 'call1', 'output': 'ECONNREFUSED'}]
        self.assertEqual(self.request('switchyard-policy', '/v1/responses', input=items, messages=None)[0], 200)
        self.assertEqual(self.backend.calls[-1][1]['input'], items)
        self.assertEqual(self.routes(), ['route-e-first', 'route-e-first', 'route-c-first', 'route-c-first'])
        self.backend.calls.clear()
        self.backend.behaviors = {'route-e-first': 'truncated'}
        status, data = self.request('switchyard-policy', stream=True)
        self.assertEqual(status, 200)
        self.assertIn(b'ONLY_A', data)
        self.assertEqual(self.routes(), ['route-e-first'])
        self.assertEqual(self.decision.calls, [])

    def test_scoring_state_tools_images_and_privacy(self):
        image = 'data:image/png;base64,' + base64.b64encode(b'\x89PNG\r\n\x1a\nTEST').decode()
        messages = [{'role': 'system', 'content': 'SECRET_SYSTEM'},
                    {'role': 'assistant', 'content': 'SECRET_REASONING'},
                    {'role': 'user', 'content': 'A' * 5000},
                    {'role': 'tool', 'content': [{'type': 'text', 'text': 'TOOL_EVIDENCE'}, {'type': 'image_url', 'image_url': {'url': image}}]}]
        self.assertEqual(self.request('switchyard', messages=messages)[0], 200)
        actual = self.decision.calls[-1]
        self.assertEqual(actual['images'], [image])
        encoded = json.dumps(actual['state'])
        self.assertLess(len(encoded), 2048)
        self.assertIn('TOOL_EVIDENCE', encoded)
        self.assertNotIn('SECRET_SYSTEM', encoded)
        self.assertNotIn('SECRET_REASONING', encoded)
        # Any remote image is not fetched; scoring is bypassed conservatively.
        messages[-1]['content'][-1]['image_url']['url'] = 'https://never-fetch.invalid/image.png'
        count = len(self.decision.calls)
        self.assertEqual(self.request('switchyard', messages=messages)[0], 200)
        self.assertEqual(len(self.decision.calls), count)
        self.assertEqual(self.routes()[-1], 'route-c-first')
        log = self.log.read_text()
        self.assertIn('visual_unavailable', log)
        for secret in ('SECRET_PROMPT', 'Bearer test', 'dummy', 'SECRET_SYSTEM', 'SECRET_REASONING', 'TOOL_EVIDENCE', image):
            self.assertNotIn(secret, log)

    def test_interrupted_candidate_is_demoted_for_later_requests(self):
        self.backend.behaviors['route-e-first'] = 'truncated'
        status, data = self.request(stream=True)
        self.assertEqual(status, 200)
        self.assertIn(b'ONLY_A', data)
        self.assertEqual(self.routes(), ['route-e-first'])
        # Demotion is keyed by candidate id, not by route.
        self.assertTrue(self.gateway.transport_demoted('e-first'))

        # The next request tries the healthy candidate first and still succeeds.
        self.backend.calls.clear()
        status, data = self.request(stream=True)
        self.assertEqual(status, 200)
        self.assertIn(b'OK', data)
        self.assertEqual(self.routes()[0], 'route-e-second')

        # After the TTL the demotion expires and the original order returns.
        self.gateway.transport_unhealthy_ttl = 0.0
        self.assertFalse(self.gateway.transport_demoted('e-first'))
        self.backend.behaviors.clear()
        self.backend.calls.clear()
        status, data = self.request(stream=True)
        self.assertEqual(status, 200)
        self.assertIn(b'OK', data)
        self.assertEqual(self.routes(), ['route-e-first'])

    def test_first_sse_error_rescues_before_headers(self):
        self.backend.behaviors['route-e-first'] = 'firsterror'
        status, data = self.request(stream=True)
        self.assertEqual(status, 200)
        self.assertIn(b'OK', data)
        self.assertNotIn(b'bad', data)
        self.assertEqual(self.routes(), ['route-e-first', 'route-e-second'])

    def test_after_first_output_no_retry_no_successful_done(self):
        for behavior in ('truncated', 'lateerror', 'missingfinish'):
            # Each iteration re-asserts the same-candidate invariant; cross-request
            # demotion of the interrupted candidate is covered separately below.
            self.gateway.transport_unhealthy.clear()
            self.backend.calls.clear()
            self.backend.behaviors['route-e-first'] = behavior
            status, data = self.request(stream=True)
            self.assertEqual(status, 200)
            self.assertIn(b'ONLY_A', data)
            self.assertIn(b'error', data)
            self.assertNotIn(b'[DONE]', data)
            self.assertEqual(self.routes(), ['route-e-first'])
            event = json.loads(self.log.read_text().splitlines()[-1])
            self.assertFalse(event['transport_succeeded'])

    def test_all_protocol_terminal_events(self):
        for path, terminal in [('/v1/chat/completions', b'[DONE]'), ('/v1/responses', b'response.completed'), ('/v1/messages', b'message_stop')]:
            status, data = self.request(path=path, stream=True)
            self.assertEqual(status, 200)
            self.assertIn(terminal, data)
            self.assertNotIn(b'upstream_interrupted', data)

    def test_completion_reason_allowlist_and_log(self):
        for reason in ('stop','length','tool_calls','content_filter'):
            self.assertEqual(completion_reason({'choices':[{'index':0,'finish_reason':reason}]}),reason)
        self.assertIsNone(completion_reason({'choices':[{'finish_reason':'arbitrary private text'}]}))
        self.assertEqual(completion_reason({'type':'response.completed','response':{'output':[{'type':'function_call'}]}}),'tool_calls')
        self.assertEqual(completion_reason({'type':'response.failed','response':{'error':{'message':'not logged'}}}),'failed')
        self.assertEqual(completion_reason({'type':'message_delta','delta':{'stop_reason':'tool_use'}}),'tool_use')
        self.assertEqual(self.request(stream=True)[0],200)
        event=json.loads(self.log.read_text().splitlines()[-1])
        self.assertEqual(event['attempts'][-1]['finish_reason'],'stop')

    def test_role_only_stall_falls_back_before_commit(self):
        # Morning failure: a candidate sends only a role/keep-alive frame then
        # stalls. That must not commit the request; next candidate serves it.
        self.backend.behaviors = {'route-e-first': 'role_then_stall'}
        status, data = self.request(stream=True)
        self.assertEqual(status, 200)
        self.assertIn(b'OK', data)
        self.assertEqual(self.routes(), ['route-e-first', 'route-e-second'])
        event = json.loads(self.log.read_text().splitlines()[-1])
        self.assertTrue(event['transport_succeeded'])

    def test_slow_live_stream_outlives_selection_budget(self):
        # Morning failure: long but healthy streams were killed at the 120s
        # selection budget. After commit only idle/absolute limits apply.
        self.gateway.total_timeout = .4
        # The fake backend paces frames at .2s; keep the inactivity watchdog well
        # clear of that so load cannot turn this into a timeout race.
        self.gateway.stream_idle_timeout = 1.0
        self.backend.behaviors = {'route-e-first': 'slow_stream'}
        start = time.monotonic()
        status, data = self.request(stream=True)
        self.assertEqual(status, 200)
        self.assertGreater(time.monotonic() - start, .4)
        self.assertIn(b'P5', data)
        self.assertIn(b'"finish_reason":"stop"', data)
        self.assertNotIn(b'upstream_interrupted', data)
        self.assertEqual(self.routes(), ['route-e-first'])
        event = json.loads(self.log.read_text().splitlines()[-1])
        self.assertTrue(event['transport_succeeded'])

    def test_committed_stream_idle_still_errors_without_fallback(self):
        self.backend.behaviors = {'route-e-first': 'content_then_stall'}
        status, data = self.request(stream=True)
        self.assertEqual(status, 200)
        self.assertIn(b'HALF', data)
        self.assertIn(b'upstream_interrupted', data)
        self.assertNotIn(b'[DONE]', data)
        self.assertEqual(self.routes(), ['route-e-first'])

    def budget_request(self, history=None, stream=True):
        messages = history or [{'role': 'system', 'content': 'SYSTEM_RULES'},
                               {'role': 'user', 'content': 'ORIGINAL_GOAL fix the gateway'},
                               {'role': 'assistant', 'content': 'checking', 'tool_calls': [{'id': 't1', 'type': 'function', 'function': {'name': 'read', 'arguments': '{"p":1}'}}]},
                               {'role': 'tool', 'tool_call_id': 't1', 'content': 'LATEST_ERROR traceback'}]
        return self.request('switchyard-synergy', stream=stream, messages=messages)

    def test_synergy_default_denies_advisor_even_with_a_path(self):
        self.decision.probability = .9
        self.gateway.advisor_transcript = Path(self.temp) / 'qa.jsonl'
        self.gateway.advisor_transcript_enabled = True
        with patch('probability_router.privacy.sanitize', side_effect=AssertionError) as sanitize:
            self.assertEqual(self.budget_request()[0], 200)
            sanitize.assert_not_called()
        self.assertEqual(self.routes(), ['route-e-first'])
        self.assertFalse(self.gateway.advisor_transcript.exists())
        self.assertEqual(json.loads(self.log.read_text())['advisor']['skipped'], 'advisor_disabled')

    def test_synergy_cannot_use_auto_fallback_or_change_forced_routes(self):
        self.backend.behaviors = {'route-e-first': 503, 'route-e-second': 429}
        for auto, synergy in ((True, False), (False, True)):
            self.gateway.config['policy']['auto_cross_tier_fallback'] = auto
            self.gateway.synergy_cross_tier_fallback = synergy
            for model, may_cross in [('switchyard', auto), ('switchyard-synergy', synergy),
                                     ('switchyard-efficient', False)]:
                self.backend.calls.clear()
                self.assertEqual(self.request(model)[0], 200 if may_cross else 502)
                self.assertEqual(self.routes(), ['route-e-first', 'route-e-second'] +
                                 (['route-c-first'] if may_cross else []))
        self.backend.calls.clear()
        self.backend.behaviors = {'route-c-first': 503, 'route-c-second': 503}
        self.assertEqual(self.request('switchyard-capable')[0], 502)
        self.assertEqual(self.routes(), ['route-c-first', 'route-c-second'])

    def test_synergy_cross_tier_never_bypasses_demoted_cheap_executors(self):
        self.gateway.synergy_cross_tier_fallback = True
        self.gateway.advisor_enabled = True
        self.decision.probability = .99
        self.gateway.mark_transport_interrupted('e-first')
        self.gateway.mark_transport_interrupted('e-second')
        self.backend.behaviors = {'route-e-first': 503, 'route-e-second': 429}
        self.assertEqual(self.budget_request()[0], 200)
        self.assertEqual(self.routes(), ['route-c-first', 'route-e-first', 'route-e-second', 'route-c-first'])
        self.assertIn('ADVICE:', str(self.backend.calls[1][1]))
        self.assertNotIn('ADVICE:', str(self.backend.calls[3][1]))
        self.assertIn('SYSTEM_RULES', str(self.backend.calls[3][1]))

    def test_synergy_decision_failure_and_cooldown_cannot_trigger_advisor(self):
        self.gateway.advisor_enabled = True
        self.gateway.advisor_transcript_enabled = True
        self.gateway.advisor_transcript = Path(self.temp) / 'qa.jsonl'
        self.decision.fail = True
        history = [{'role': 'assistant', 'content': 'I cannot complete this.'}]
        for mode in ('call_failed', 'cooldown_fallback', 'visual_bypass'):
            if mode == 'visual_bypass':
                history.append({'role': 'user', 'content': [{'type': 'image_url', 'image_url': 'https://example.invalid'}]})
            self.backend.calls.clear()
            self.assertEqual(self.budget_request(history)[0], 200)
            self.assertEqual(self.routes(), ['route-e-first'])
            event = json.loads(self.log.read_text().splitlines()[-1])
            self.assertEqual(event['decision_status'], mode)
            self.assertIsNone(event['consult_verdict'])
            self.assertEqual(event['advisor']['skipped'], 'decision_unavailable')
        self.assertFalse(self.gateway.advisor_transcript.exists())

    def test_synergy_without_eligible_cheap_executor_never_consults(self):
        self.gateway.advisor_enabled = True
        self.gateway.config['policy']['auto_cross_tier_fallback'] = True
        self.decision.probability = .99
        for c in self.gateway.config['candidates'][:2]:
            c['tool_calls'] = False
        for cross in (False, True):
            self.backend.calls.clear()
            self.gateway.synergy_cross_tier_fallback = cross
            result, _ = self.request('switchyard-synergy', tools=[{'type': 'function'}])
            self.assertEqual(result, 200 if cross else 502)
            self.assertEqual(self.routes(), ['route-c-first'] if cross else [])
            event = json.loads(self.log.read_text().splitlines()[-1])
            self.assertEqual(event['advisor']['skipped'], 'no_efficient_candidate')
            if cross:
                self.assertNotIn('reasoning_effort', self.backend.calls[0][1])

    def test_synergy_nonchat_and_summary_never_send_advice(self):
        self.gateway.advisor_enabled = True
        self.decision.probability = .99
        for path in ('/v1/messages', '/v1/responses'):
            self.assertEqual(self.request('switchyard-synergy', path)[0], 200)
        self.assertEqual(self.summary_request('switchyard-synergy')[0], 200)
        self.assertEqual(self.routes(), ['route-e-first'] * 3)

    def test_budget_decides_every_request_without_cadence(self):
        self.gateway.advisor_enabled = True
        self.gateway.advisor_gate.every = 1000
        self.gateway.advisor_gate.hourly_calls = 0
        self.gateway.advisor_gate.hourly_usd = 0
        for probability, expected in ((.01, 'not_needed'), (.9, 'advisor'), (.9, 'advisor'), (.01, 'not_needed')):
            self.decision.probability = probability
            self.backend.calls.clear()
            status, _ = self.budget_request()
            self.assertEqual(status, 200)
            event = json.loads(self.log.read_text().splitlines()[-1])
            self.assertEqual(event['consult_decision'], expected)
            self.assertEqual(event['decision_policy'], 'synergy_advisor_choice_v1')
            self.assertIsNone(event['decision_threshold'])
            self.assertEqual(self.routes(), ['route-c-first', 'route-e-first'] if expected == 'advisor' else ['route-e-first'])
        self.assertEqual(len(self.decision.calls), 4)
        self.assertIn('BEFORE the next executor step', self.decision.calls[0]['questions']['tier']['instructions'])

    def test_budget_advice_uses_compact_context_and_cheap_executes(self):
        self.decision.probability = .9
        self.gateway.advisor_enabled = True
        self.gateway.advisor_transcript = Path(self.temp) / 'transcript.jsonl'
        filler = [{'role': 'user', 'content': 'OLD_FILLER ' + 'x ' * 2500} for _ in range(40)]
        image = 'data:image/png;base64,' + base64.b64encode(b'\x89PNG\r\n\x1a\nTEST').decode()
        history = [{'role': 'system', 'content': 'SYSTEM_RULES'}, {'role': 'user', 'content': 'ORIGINAL_GOAL fix the gateway'}] + filler + [
            {'role': 'assistant', 'tool_calls': [{'function': {'arguments': 'SECRET_ARGUMENT'}}]},
            {'role': 'user', 'content': [{'type': 'text', 'text': 'LATEST_ERROR traceback'}, {'type': 'image_url', 'image_url': {'url': image}}]}]
        self.gateway.advisor_context_chars = 20000
        self.gateway.advisor_gate.every = 1
        status, data = self.budget_request(history)
        self.assertEqual(status, 200)
        self.assertEqual(self.routes(), ['route-c-first', 'route-e-first'])
        advisor_body = self.backend.calls[0][1]
        self.assertTrue(advisor_body['stream'], 'advisor streams so a stalled one hits the deadline')
        self.assertNotIn('tools', advisor_body)
        advisor_text = json.dumps(advisor_body)
        for needle in ('ORIGINAL_GOAL', 'LATEST_ERROR'):
            self.assertIn(needle, advisor_text)
        for needle in ('SYSTEM_RULES', 'base64', 'SECRET_ARGUMENT'):
            self.assertNotIn(needle, advisor_text)
        for _, _, headers in self.backend.calls:
            self.assertNotIn('Authorization', headers)
            self.assertNotIn('X-Api-Key', headers)
            self.assertNotIn('SECRET_', str(headers))
        self.assertFalse(self.gateway.advisor_transcript.exists())
        self.assertFalse(self.gateway.advisor_transcript.with_suffix('.jsonl.1').exists())
        self.assertLess(len(advisor_text), 26000)
        executor = self.backend.calls[1][1]
        self.assertEqual(executor['messages'][:-1], history)
        self.assertIn('ADVICE: inspect the failing step first.', executor['messages'][-1]['content'])
        event = json.loads(self.log.read_text().splitlines()[-1])
        self.assertEqual(event['consult_verdict'], 'capable')
        self.assertEqual(event['tier'], 'efficient')
        self.assertEqual(event['advisor']['used'], 'c-first')
        self.assertEqual(event['advisor']['attempts'][0]['usage']['prompt_tokens'], 500)
        self.assertEqual([a['candidate'] for a in event['attempts']], ['e-first'])
        self.assertTrue(event['transport_succeeded'])

    def test_budget_advisor_failure_never_blocks_answer(self):
        self.gateway.advisor_enabled = True
        self.decision.probability = .9
        self.backend.advisor_status = 503
        status, _ = self.budget_request()
        self.assertEqual(status, 200)
        self.assertEqual(self.routes(), ['route-c-first', 'route-c-second', 'route-e-first'])
        event = json.loads(self.log.read_text().splitlines()[-1])
        self.assertEqual(event['advisor']['skipped'], 'advisor_failed')
        self.assertNotIn('Advisory', json.dumps(self.backend.calls[-1][1]))
        # No hourly throttle: the next sampled request still tries an advisor.
        self.backend.advisor_status = 200
        self.gateway.advisor_gate.every = 1
        self.backend.calls.clear()
        status, _ = self.budget_request()
        self.assertEqual(status, 200)
        self.assertEqual(self.routes(), ['route-c-first', 'route-e-first'])
        event = json.loads(self.log.read_text().splitlines()[-1])
        self.assertEqual(event['advisor']['used'], 'c-first')

    def test_budget_give_up_is_evidence_not_a_forced_cadence_override(self):
        self.gateway.advisor_enabled = True
        history = [{'role': 'user', 'content': 'build the chart'},
                   {'role': 'assistant', 'content': '抱歉，我做不到。权限缺失。'},
                   {'role': 'user', 'content': 'try again'}]
        for probability, expected in ((.01, 'not_needed'), (.9, 'advisor')):
            self.decision.probability = probability
            self.backend.calls.clear()
            self.assertEqual(self.budget_request(history)[0], 200)
            event = json.loads(self.log.read_text().splitlines()[-1])
            self.assertEqual(event['consult_decision'], expected)
            self.assertIn('做不到', json.dumps(self.decision.calls[-1]['state'], ensure_ascii=False))

    def test_budget_transcript_contains_only_local_redaction_and_advice(self):
        self.gateway.advisor_enabled = True
        self.gateway.advisor_transcript_enabled = True
        self.decision.probability = .9
        self.gateway.advisor_transcript = Path(self.temp) / 'qa.jsonl'
        history = [{'role': 'system', 'content': 'PRIVATE_SYSTEM'},
                   {'role': 'user', 'content': 'Help person@example.invalid with this task'}]
        self.assertEqual(self.budget_request(history)[0], 200)
        event = json.loads(self.log.read_text().splitlines()[-1])
        transcript = json.loads(self.gateway.advisor_transcript.read_text())
        self.assertEqual(event['advisor']['transcript']['status'], 'recorded')
        self.assertEqual(transcript['decisionid'], event['decisionid'])
        self.assertEqual(transcript['messages'], self.backend.calls[0][1]['messages'])
        self.assertEqual(transcript['advice'], 'ADVICE: inspect the failing step first.')
        self.assertIn('[EMAIL_', json.dumps(transcript))
        self.assertEqual(self.backend.calls[1][1]['messages'][:-1], history)
        self.assertFalse({'request', 'original_messages', 'response_events', 'raw_response',
                          'raw_response_text', 'response_text'} & transcript.keys())
        for marker in ('PRIVATE_SYSTEM', 'person@example.invalid', 'SECRET_', 'PRIVATE_HEADER'):
            self.assertNotIn(marker, self.gateway.advisor_transcript.read_text())
            self.assertNotIn(marker, self.log.read_text())
        self.assertNotIn('ADVICE:', self.log.read_text())
        self.assertNotIn('with this task', self.log.read_text())
        self.assertGreater(event['advisor']['total_ms'], 0)

    def test_failed_advisor_attempts_record_only_safe_metrics(self):
        self.gateway.advisor_enabled = True
        self.gateway.advisor_transcript_enabled = True
        self.decision.probability = .9
        self.backend.advisor_status = 503
        self.gateway.advisor_transcript = Path(self.temp) / 'qa.jsonl'
        self.assertEqual(self.budget_request()[0], 200)
        self.assertFalse(self.gateway.advisor_transcript.exists())
        entries = json.loads(self.log.read_text())['advisor']['attempts']
        self.assertEqual(len(entries), 2)
        self.assertTrue(all(e['status'] == 503 for e in entries))
        self.assertNotIn('ORIGINAL_GOAL', self.log.read_text())

    def test_budget_transcript_failure_never_loses_advice(self):
        self.gateway.advisor_enabled = True
        self.gateway.advisor_transcript_enabled = True
        self.decision.probability = .9
        self.gateway.advisor_transcript = Path(self.temp) / 'missing-parent' / 'qa.jsonl'
        self.assertEqual(self.budget_request()[0], 200)
        event = json.loads(self.log.read_text().splitlines()[-1])
        self.assertEqual(event['advisor']['transcript']['status'], 'failed')
        self.assertIn('ADVICE:', self.backend.calls[-1][1]['messages'][-1]['content'])

    def test_budget_does_not_change_auto_entry(self):
        self.decision.probability = .9
        status, _ = self.request('switchyard', stream=True)
        self.assertEqual(status, 200)
        self.assertEqual(self.routes(), ['route-c-first'])
        event = json.loads(self.log.read_text().splitlines()[-1])
        self.assertNotIn('advisor', event)
        self.assertNotIn('consult_verdict', event)

    def test_timeout_rescues(self):
        self.backend.behaviors['route-e-first'] = 'timeout'
        start = time.monotonic()
        self.assertEqual(self.request()[0], 200)
        self.assertLess(time.monotonic()-start, .8)
        self.assertEqual(self.routes(), ['route-e-first', 'route-e-second'])

    def test_unsorted_pool_priorities_apply_to_executor_and_advisor(self):
        # Array order deliberately differs from priority order.
        self.capable_fixture([('third', 30), ('second', 20), ('fourth', 40), ('first', 10), ('fifth', 50)])
        expected = ['first', 'second', 'third', 'fourth', 'fifth']
        connection = http.client.HTTPConnection('127.0.0.1', self.gateway.server_port, timeout=3)
        connection.request('GET', '/health')
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        status = json.loads(response.read())
        connection.close()
        self.assertEqual(status['capable_order'], expected)
        self.assertEqual(status['advisor_order'], expected)
        self.assertEqual(self.routes(), [], 'health read must not call a model')
        self.assertEqual(self.request('switchyard-capable', stream=False)[0], 200)
        self.assertEqual(self.routes(), ['route-c-first'])

    def capable_fixture(self, fixture, extra=()):
        candidates = [
            {'id': name, 'route': 'route-c-' + name, 'model': name, 'tier': 'capable',
             'enabled': True, 'priority': priority, 'input_modalities': ['text', 'image'],
             'tool_calls': True, 'channel': 'fake', 'reference_price_model': name}
            for name, priority in fixture]
        self.gateway.config['candidates'] = list(extra) + candidates

    def test_capable_and_advisor_share_one_priority_order(self):
        order = [('first', 1), ('second', 10), ('third', 20), ('fourth', 30), ('fifth', 40)]
        self.capable_fixture(order)
        expected = [name for name, _ in order]
        connection = http.client.HTTPConnection('127.0.0.1', self.gateway.server_port, timeout=3)
        connection.request('GET', '/health')
        status = json.loads(connection.getresponse().read())
        connection.close()
        self.assertEqual(status['capable_order'], expected)
        self.assertEqual(status['advisor_order'], expected)
        self.assertEqual(self.request('switchyard-capable', stream=False)[0], 200)
        self.assertEqual(self.routes(), ['route-c-first'])
        # A failing first candidate falls through in the same order.
        self.backend.calls.clear()
        self.backend.behaviors['route-c-first'] = 429
        self.assertEqual(self.request('switchyard-capable', stream=False)[0], 200)
        self.assertEqual(self.routes(), ['route-c-first', 'route-c-second'])

    def test_synergy_advisor_follows_the_same_order(self):
        self.gateway.advisor_enabled = True
        efficient = [{'id': 'e-first', 'route': 'route-e-first', 'model': 'e-first', 'tier': 'efficient',
                      'enabled': True, 'priority': 0, 'input_modalities': ['text', 'image'],
                      'tool_calls': True, 'channel': 'fake', 'reference_price_model': 'e-first'}]
        self.capable_fixture([('first', 1), ('second', 10), ('third', 20), ('fourth', 30)], extra=efficient)
        self.decision.probability = .9
        status, _ = self.budget_request()
        self.assertEqual(status, 200)
        self.assertEqual(self.routes(), ['route-c-first', 'route-e-first'])
        event = json.loads(self.log.read_text().splitlines()[-1])
        self.assertEqual(event['advisor']['used'], 'first')

    def test_explicit_advisor_pin_still_overrides_pool_order(self):
        candidates = [{'id': 'pinned', 'priority': 30}, {'id': 'first', 'priority': 1}]
        self.assertEqual([c['id'] for c in gateway_module.advisor_order(candidates, ('pinned',))],
                         ['pinned', 'first'])
        self.assertEqual([c['id'] for c in gateway_module.advisor_order(candidates, None)],
                         ['first', 'pinned'])

    def automatic_pool(self, extra_capable=()):
        efficient = [{'id': 'e-' + name, 'route': 'route-e-' + name, 'model': 'e-' + name, 'tier': 'efficient',
                      'enabled': True, 'priority': priority, 'input_modalities': ['text', 'image'],
                      'tool_calls': True, 'channel': 'fake', 'reference_price_model': 'e-first'}
                     for name, priority in [('first', 1), ('second', 5), ('third', 10)]]
        capable = [('first', 1), ('second', 10), ('third', 20), ('fourth', 30), ('fifth', 40)] + list(extra_capable)
        self.capable_fixture(capable, extra=efficient)
        self.gateway.config['policy']['auto_cross_tier_fallback'] = True
        for candidate in self.gateway.config['candidates']:
            self.backend.behaviors[candidate['route']] = 429

    def test_automatic_entry_reaches_the_pool_tail(self):
        # An eight-attempt budget covers three efficient + five capable candidates.
        self.gateway.config['policy']['max_total_attempts'] = 8
        self.automatic_pool()
        self.assertEqual(self.request('switchyard', stream=False)[0], 502)
        self.assertEqual(self.routes(), ['route-e-first', 'route-e-second', 'route-e-third',
                                         'route-c-first', 'route-c-second', 'route-c-third',
                                         'route-c-fourth', 'route-c-fifth'])

    def test_budget_still_truncates_when_it_is_lower_than_the_pool(self):
        self.gateway.config['policy']['max_total_attempts'] = 4
        self.automatic_pool()
        self.assertEqual(self.request('switchyard', stream=False)[0], 502)
        self.assertEqual(self.routes(), ['route-e-first', 'route-e-second', 'route-e-third', 'route-c-first'])

    def test_tool_id_normalization_keeps_short_ids_untouched(self):
        short = 'call_' + 'a' * 59          # exactly 64
        body = {'messages': [
            {'role': 'assistant', 'id': 'msg_long' + 'z' * 80,
             'tool_calls': [{'id': short, 'type': 'function', 'function': {'name': 'read', 'arguments': '{}'}}]},
            {'role': 'tool', 'tool_call_id': short, 'content': 'ok'}]}
        self.assertIs(gateway_module.normalize_tool_ids(body), body)

    def test_tool_id_normalization_bounds_and_pairs_chat_ids(self):
        long_id = 'call_' + 'b' * 40 + '|fc_' + 'c' * 44
        self.assertGreater(len(long_id), 64)
        body = {'messages': [
            {'role': 'assistant', 'content': 'plan', 'tool_calls': [
                {'id': long_id, 'type': 'function',
                 'function': {'name': 'read', 'arguments': '{"path":"x"}'}}]},
            {'role': 'tool', 'tool_call_id': long_id, 'content': 'RESULT'}]}
        out = gateway_module.normalize_tool_ids(body)
        sent = out['messages'][0]['tool_calls'][0]['id']
        self.assertLessEqual(len(sent), 64)
        self.assertEqual(out['messages'][1]['tool_call_id'], sent)
        # The caller's object is untouched, and non-id fields are preserved.
        self.assertEqual(body['messages'][0]['tool_calls'][0]['id'], long_id)
        self.assertEqual(out['messages'][0]['tool_calls'][0]['function'],
                         {'name': 'read', 'arguments': '{"path":"x"}'})
        self.assertEqual(out['messages'][1]['content'], 'RESULT')
        # Deterministic across calls, and idempotent on already-normalized input.
        self.assertEqual(gateway_module.normalize_tool_ids(body)['messages'][0]['tool_calls'][0]['id'], sent)
        self.assertEqual(gateway_module.normalize_tool_ids(out)['messages'][1]['tool_call_id'], sent)

    def test_tool_id_normalization_handles_responses_and_anthropic_shapes(self):
        long_id = 'call_' + 'd' * 80
        responses_body = {'input': [
            {'type': 'function_call', 'call_id': long_id, 'name': 'read', 'arguments': '{}'},
            {'type': 'function_call_output', 'call_id': long_id, 'output': 'RESULT'},
            {'type': 'message', 'id': 'msg_' + 'e' * 80, 'role': 'user', 'content': []}]}
        out = gateway_module.normalize_tool_ids(responses_body)
        self.assertEqual(out['input'][0]['call_id'], out['input'][1]['call_id'])
        self.assertLessEqual(len(out['input'][0]['call_id']), 64)
        self.assertEqual(out['input'][2]['id'], 'msg_' + 'e' * 80)   # unrelated id kept

        anthropic_body = {'messages': [
            {'role': 'assistant', 'content': [
                {'type': 'text', 'text': 'plan'},
                {'type': 'tool_use', 'id': long_id, 'name': 'read', 'input': {'path': 'x'}}]},
            {'role': 'user', 'content': [
                {'type': 'tool_result', 'tool_use_id': long_id, 'content': 'RESULT'}]}]}
        out = gateway_module.normalize_tool_ids(anthropic_body)
        self.assertEqual(out['messages'][0]['content'][1]['id'],
                         out['messages'][1]['content'][0]['tool_use_id'])
        self.assertLessEqual(len(out['messages'][0]['content'][1]['id']), 64)
        self.assertEqual(out['messages'][0]['content'][0]['text'], 'plan')

    def test_tool_id_normalization_survives_odd_shapes_and_avoids_collisions(self):
        long_id = 'call_' + 'f' * 80
        preferred = 'call_' + __import__('hashlib').sha256(long_id.encode()).hexdigest()[:59]
        # A short id already equal to the preferred hash forces a distinct mapping.
        body = {'messages': [
            {'role': 'assistant', 'tool_calls': [{'id': long_id, 'function': {'name': 'read', 'arguments': '{}'}}]},
            {'role': 'user', 'content': 'x'},
            {'role': 'tool', 'tool_call_id': preferred, 'content': 'existing short id'}]}
        out = gateway_module.normalize_tool_ids(body)
        self.assertNotEqual(out['messages'][0]['tool_calls'][0]['id'], preferred)
        self.assertEqual(out['messages'][2]['tool_call_id'], preferred)
        # Non-list / non-dict payloads must not raise.
        for odd in ({'input': 'a string'}, {'messages': 'nope'}, {'input': [None, 1, 'x']},
                    {'messages': [{'tool_calls': 'not-a-list'}]}):
            self.assertEqual(gateway_module.normalize_tool_ids(odd), odd)

    def test_gateway_forwards_bounded_tool_ids_to_the_backend(self):
        long_id = 'call_' + 'g' * 40 + '|fc_' + 'h' * 44
        messages = [
            {'role': 'assistant', 'tool_calls': [
                {'id': long_id, 'type': 'function',
                 'function': {'name': 'read', 'arguments': '{"path":"x"}'}}]},
            {'role': 'tool', 'tool_call_id': long_id, 'content': 'RESULT'}]
        status, _ = self.request('switchyard-efficient', stream=False, messages=messages)
        self.assertEqual(status, 200)
        forwarded = self.backend.calls[0][1]
        sent = forwarded['messages'][0]['tool_calls'][0]['id']
        self.assertNotEqual(sent, long_id)
        self.assertLessEqual(len(sent), 64)
        self.assertEqual(forwarded['messages'][1]['tool_call_id'], sent)
        self.assertEqual(forwarded['model'], 'route-e-first')
        self.assertEqual(forwarded['messages'][1]['content'], 'RESULT')
        self.assertEqual(forwarded['messages'][0]['tool_calls'][0]['function']['arguments'],
                         '{"path":"x"}')

    def test_privacy_failure_skips_all_advisors_but_preserves_executor(self):
        from probability_router.privacy import PrivacyError
        self.decision.probability = .9
        self.gateway.advisor_enabled = True
        with patch('probability_router.privacy.sanitize', side_effect=PrivacyError('privacy_deadline_exceeded')):
            status, _ = self.budget_request()
        self.assertEqual(status, 200)
        self.assertEqual(self.routes(), ['route-e-first'])
        event = json.loads(self.log.read_text().splitlines()[-1])
        self.assertEqual(event['advisor']['skipped'], 'privacy_failed')
        self.assertEqual(event['advisor']['privacy']['reason'], 'privacy_deadline_exceeded')

    def test_disabled_or_unsuccessful_filter_cannot_send_or_save_the_prompt(self):
        self.gateway.advisor_enabled = True
        self.gateway.advisor_transcript_enabled = True
        self.gateway.advisor_transcript = Path(self.temp) / 'qa.jsonl'
        self.decision.probability = .9
        for enabled, status in [(False, 'disabled'), (True, 'disabled'), (True, 'failed')]:
            self.backend.calls.clear()
            self.gateway.advisor_privacy['enabled'] = enabled
            with patch('probability_router.privacy.sanitize', return_value=([], {'status': status})) as sanitize:
                self.assertEqual(self.budget_request()[0], 200)
                self.assertEqual(sanitize.called, enabled)
            self.assertEqual(self.routes(), ['route-e-first'])
            self.assertNotIn('ORIGINAL_GOAL', self.log.read_text())
            self.assertFalse(self.gateway.advisor_transcript.exists())

    def test_privacy_sanitized_prompt_is_sent_without_changing_executor(self):
        self.decision.probability = .9
        self.gateway.advisor_enabled = True
        original = [{'role': 'user', 'content': 'PRIVATE_PERSON needs help'}]
        sanitized = [{'role': 'system', 'content': 'Advisor instructions'},
                     {'role': 'user', 'content': '[PERSON_0001] needs help'}]
        with patch('probability_router.privacy.sanitize', return_value=(sanitized, {'status': 'sanitized', 'count': 1})):
            status, _ = self.budget_request(original)
        self.assertEqual(status, 200)
        self.assertEqual(self.routes(), ['route-c-first', 'route-e-first'])
        self.assertNotIn('PRIVATE_PERSON', json.dumps(self.backend.calls[0][1]))
        self.assertIn('[PERSON_0001]', json.dumps(self.backend.calls[0][1]))
        self.assertEqual(self.backend.calls[-1][1]['messages'][0], original[0])

    def test_health_models_and_request_bounds(self):
        connection = http.client.HTTPConnection('127.0.0.1', self.gateway.server_port, timeout=3)
        connection.request('GET', '/health')
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        health = json.loads(response.read())
        self.assertTrue(health['decision_ready'])
        self.assertEqual(health['policy_ready'], gateway_module.stage_policy.available())
        connection.close()
        connection = http.client.HTTPConnection('127.0.0.1', self.gateway.server_port, timeout=3)
        connection.request('GET', '/v1/models')
        response = connection.getresponse()
        ids = {entry['id'] for entry in json.loads(response.read())['data']}
        self.assertEqual('switchyard-policy' in ids, health['policy_ready'])
        self.assertTrue({'switchyard', 'switchyard-default', 'switchyard-synergy',
                         'switchyard-efficient', 'switchyard-capable', 'e-first', 'route-e-first'} <= ids)
        connection.close()
        connection = http.client.HTTPConnection('127.0.0.1', self.gateway.server_port, timeout=3)
        connection.putrequest('POST', '/v1/responses')
        connection.endheaders()
        response = connection.getresponse()
        self.assertEqual(response.status, 411)
        response.read()
        connection.close()


if __name__ == '__main__':
    unittest.main(verbosity=2)
