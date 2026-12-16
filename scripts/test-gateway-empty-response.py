#!/usr/bin/env python3
"""Offline semantic completion regression: real ephemeral loopback HTTP servers.

No credentials, production traffic, deployed backend or service restarts.
Run: python3 -B scripts/test-gateway-empty-response.py
"""
import contextlib
import http.client
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from probability_router.gateway import Gateway
from probability_router.loopback import ThreadingLoopbackServer

CHAT = '/v1/chat/completions'
RESPONSES = '/v1/responses'
MESSAGES = '/v1/messages'
PATHS = (CHAT, RESPONSES, MESSAGES)


def sse(value):
    return b'data: ' + json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode() + b'\n\n'


def chat(delta=None, finish=None):
    choice = {'index': 0, 'delta': delta or {}}
    if finish:
        choice['finish_reason'] = finish
    return sse({'choices': [choice]})


def terminal(path, finish='stop'):
    if path == CHAT:
        return chat(finish=finish) + b'data: [DONE]\n\n'
    if path == RESPONSES:
        return sse({'type': 'response.completed', 'response': {'status': 'completed'}})
    return sse({'type': 'message_delta', 'delta': {'stop_reason': 'end_turn'}}) + sse({'type': 'message_stop'})


def text(path, content='ANSWER 中文🙂'):
    if path == CHAT:
        return chat({'content': content})
    if path == RESPONSES:
        return sse({'type': 'response.output_text.delta', 'delta': content})
    return sse({'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'text_delta', 'text': content}})


def reasoning(path):
    if path == CHAT:
        return chat({'reasoning_content': 'REAL_REASONING', 'reasoning': 'REAL_REASONING_2'})
    if path == RESPONSES:
        return sse({'type': 'response.reasoning_summary_text.delta', 'delta': 'REAL_REASONING'})
    return sse({'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'thinking_delta', 'thinking': 'REAL_REASONING'}})


def tool_parts(path):
    if path == CHAT:
        return [chat({'tool_calls': [{'index': 0, 'id': 'call_1', 'type': 'function', 'function': {'name': 'read', 'arguments': ''}}]}),
                chat({'tool_calls': [{'index': 0, 'function': {'arguments': '{"path":'}}]}),
                chat({'tool_calls': [{'index': 0, 'function': {'arguments': '"file"}'}}]})]
    if path == RESPONSES:
        return [sse({'type': 'response.output_item.added', 'output_index': 0, 'item': {'type': 'function_call', 'id': 'fc_1', 'call_id': 'call_1', 'name': 'read', 'arguments': ''}}),
                sse({'type': 'response.function_call_arguments.delta', 'output_index': 0, 'delta': '{"path":'}),
                sse({'type': 'response.function_call_arguments.delta', 'output_index': 0, 'delta': '"file"}'})]
    return [sse({'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'tool_use', 'id': 'call_1', 'name': 'read', 'input': {}}}),
            sse({'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'input_json_delta', 'partial_json': '{"path":'}}),
            sse({'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'input_json_delta', 'partial_json': '"file"}'}})]


def json_body(path, mode):
    if path == CHAT:
        message = {'role': 'assistant', 'content': None, 'reasoning_content': 'REAL_REASONING'}
        if mode == 'text':
            message['content'] = 'ANSWER'
        if mode == 'tool':
            message['tool_calls'] = [{'id': 'call_1', 'type': 'function', 'function': {'name': 'read', 'arguments': '{}'}}]
        return {'choices': [{'index': 0, 'message': message, 'finish_reason': 'tool_calls' if mode == 'tool' else 'stop'}]}
    if path == RESPONSES:
        output = [{'type': 'reasoning', 'summary': [{'type': 'summary_text', 'text': 'REAL_REASONING'}]}]
        if mode == 'text':
            output.append({'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': 'ANSWER'}]})
        if mode == 'tool':
            output.append({'type': 'function_call', 'call_id': 'call_1', 'name': 'read', 'arguments': '{}'})
        return {'status': 'completed', 'output': output}
    content = [{'type': 'thinking', 'thinking': 'REAL_REASONING', 'signature': 'PRESERVE_SIGNATURE'}]
    if mode == 'text':
        content.append({'type': 'text', 'text': 'ANSWER'})
    if mode == 'tool':
        content.append({'type': 'tool_use', 'id': 'call_1', 'name': 'read', 'input': {}})
    return {'type': 'message', 'role': 'assistant', 'content': content, 'stop_reason': 'tool_use' if mode == 'tool' else 'end_turn'}


@contextlib.contextmanager
def serving(server):
    thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(2)


class Backend(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *_):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.server.calls.append(body)
        data = self.server.first if body['model'] == 'first' else self.server.second
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream' if body['stream'] else 'application/json')
        self.send_header('Connection', 'close')
        if self.server.chunked:
            self.send_header('Transfer-Encoding', 'chunked')
        self.end_headers()
        self.close_connection = True
        try:
            # Exercise fragmented network reads including multibyte UTF-8.
            if self.server.chunked:
                self.wfile.write(('%x\r\n' % len(data)).encode() + data + b'\r\n')
                # Deliberately omit the zero-length final HTTP chunk.
            else:
                for index in range(0, len(data), 7):
                    self.wfile.write(data[index:index + 7])
                    self.wfile.flush()
        except OSError:
            pass


class EmptyResponseRegression(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        temp = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.backend = self.stack.enter_context(serving(ThreadingLoopbackServer(('127.0.0.1', 0), Backend)))
        self.backend.calls = []
        self.backend.chunked = False
        candidates = [{'id': name, 'route': name, 'model': name, 'tier': 'efficient', 'priority': i,
                       'enabled': True, 'input_modalities': ['text'], 'tool_calls': True,
                       'channel': 'offline', 'reference_price_model': name} for i, name in enumerate(('first', 'second'))]
        config = {'policy': {'total_deadline_seconds': 5, 'max_total_attempts': 2}, 'candidates': candidates}
        self.gateway = self.stack.enter_context(serving(Gateway(('127.0.0.1', 0), config,
            backend='http://127.0.0.1:' + str(self.backend.server_port), decision_log=Path(temp) / 'decisions.jsonl',
            first_byte_timeout=2, total_timeout=5, stream_idle_timeout=2)))
        self.recorded = threading.Event()
        self.record = None
        def record(value):
            self.record = value
            self.recorded.set()
        self.gateway.record = record

    def request(self, first, path=CHAT, stream=True, model='switchyard-efficient', second=None):
        # Each case must start from the configured candidate order. Production
        # deliberately demotes a candidate after a committed-stream interrupt for
        # 180s, so shared state would otherwise reorder later cases in this file.
        self.gateway.transport_unhealthy.clear()
        self.backend.first = first
        self.backend.second = second if second is not None else (text(path, 'RESCUED') + terminal(path) if stream else json.dumps(json_body(path, 'text')).encode())
        self.backend.calls.clear()
        self.recorded.clear()
        body = {'model': model, 'stream': stream, 'messages': [{'role': 'assistant', 'reasoning_content': 'HISTORY_REASONING', 'content': 'Prior'}],
                'tools': [{'type': 'function', 'function': {'name': 'read'}}], 'reasoning_effort': 'high'}
        connection = http.client.HTTPConnection('127.0.0.1', self.gateway.server_port, timeout=4)
        try:
            connection.request('POST', path, json.dumps(body), {'Content-Type': 'application/json'})
            response = connection.getresponse()
            data = response.read()
            self.assertTrue(self.recorded.wait(2))
            for forwarded in self.backend.calls:
                self.assertEqual({**forwarded, 'model': model}, body)
            return response.status, data
        finally:
            connection.close()

    def routes(self):
        return [body['model'] for body in self.backend.calls]

    def test_empty_role_usage_reasoning_and_whitespace_relay_before_delivery(self):
        for path in PATHS:
            for prefix in (b'', reasoning(path), sse({'usage': {'output_tokens': 5}}), text(path, ' \n\t')):
                with self.subTest(path=path, prefix=prefix):
                    status, data = self.request(prefix + terminal(path), path)
                    self.assertEqual(status, 200)
                    self.assertIn(b'RESCUED', data)
                    self.assertNotIn(b'REAL_REASONING', data)
                    self.assertEqual(self.routes(), ['first', 'second'])
                    self.assertEqual(self.record['attempts'][0]['error'], 'empty_response')
                    self.assertTrue(self.record['transport_succeeded'])
        status, data = self.request(chat({'role': 'assistant', 'content': '', 'tool_calls': []}) + terminal(CHAT))
        self.assertIn(b'RESCUED', data)
        self.assertEqual(self.routes(), ['first', 'second'])

    def test_text_and_real_reasoning_are_byte_preserved(self):
        for path in PATHS:
            original = reasoning(path) + text(path) + terminal(path)
            with self.subTest(path=path):
                status, data = self.request(original, path)
                self.assertEqual((status, data), (200, original))
                self.assertEqual(self.routes(), ['first'])
                self.assertTrue(self.record['transport_succeeded'])

    def test_fragmented_tool_calls_are_byte_preserved(self):
        for path in PATHS:
            original = reasoning(path) + b''.join(tool_parts(path)) + terminal(path, 'tool_calls')
            with self.subTest(path=path):
                status, data = self.request(original, path)
                self.assertEqual((status, data), (200, original))
                self.assertEqual(self.routes(), ['first'])
                self.assertTrue(self.record['transport_succeeded'])

    def test_incomplete_frames_and_disconnect_before_delivery_can_relay(self):
        for prefix in (b'', reasoning(CHAT), chat({'role': 'assistant'})):
            for tail in (b'', b'data: {"choices":', b'data: [DONE]'):
                with self.subTest(prefix=prefix, tail=tail):
                    status, data = self.request(prefix + tail)
                    self.assertEqual(status, 200)
                    self.assertIn(b'RESCUED', data)
                    self.assertNotIn(b'REAL_REASONING', data)
                    self.assertEqual(self.routes(), ['first', 'second'])

    def test_partial_text_or_tool_delivery_never_switches_or_synthesizes_done(self):
        for path in PATHS:
            for prefix in (text(path), tool_parts(path)[0]):
                for tail in (b'', b'data: {"broken":'):
                    with self.subTest(path=path, prefix=prefix, tail=tail):
                        status, data = self.request(prefix + tail, path)
                        self.assertEqual(status, 200)
                        self.assertTrue(data.startswith(prefix))
                        self.assertIn(b'upstream_interrupted', data)
                        self.assertNotIn(b'RESCUED', data)
                        self.assertNotIn(terminal(path), data)
                        self.assertEqual(self.routes(), ['first'])
                        self.assertFalse(self.record['transport_succeeded'])

    def test_missing_finish_and_malformed_tool_finish_are_not_success(self):
        for original in (text(CHAT) + b'data: [DONE]\n\n', b''.join(tool_parts(CHAT)[:2]) + terminal(CHAT, 'tool_calls')):
            status, data = self.request(original)
            self.assertEqual(status, 200)
            self.assertIn(b'upstream_interrupted', data)
            self.assertNotIn(b'[DONE]', data)
            self.assertEqual(self.routes(), ['first'])
            self.assertFalse(self.record['transport_succeeded'])

    def test_orphan_tool_arguments_do_not_count_as_effective_call(self):
        original = chat({'tool_calls': [{'index': 0, 'function': {'arguments': '{}'}}]}) + terminal(CHAT, 'tool_calls')
        status, data = self.request(original)
        self.assertIn(b'RESCUED', data)
        self.assertEqual(self.routes(), ['first', 'second'])

    def test_nonstream_empty_relay_and_valid_text_tool_preservation(self):
        for path in PATHS:
            for mode in ('empty', 'text', 'tool'):
                original = json.dumps(json_body(path, mode)).encode()
                with self.subTest(path=path, mode=mode):
                    status, data = self.request(original, path, stream=False)
                    self.assertEqual(status, 200)
                    self.assertEqual(self.routes(), ['first', 'second'] if mode == 'empty' else ['first'])
                    if mode != 'empty':
                        self.assertEqual(data, original)
                    else:
                        self.assertEqual(self.record['attempts'][0]['error'], 'empty_response')
                    self.assertTrue(self.record['transport_succeeded'])

    def test_direct_empty_and_exhausted_pool_are_errors(self):
        for model, expected in (('first', ['first']), ('switchyard-efficient', ['first', 'second'])):
            status, data = self.request(terminal(CHAT), model=model, second=terminal(CHAT))
            self.assertEqual(status, 502)
            self.assertIn(b'candidate_pool_exhausted', data)
            self.assertNotIn(b'[DONE]', data)
            self.assertEqual(self.routes(), expected)
            self.assertFalse(self.record['transport_succeeded'])
            self.assertFalse(self.record['output_started'])

    def test_usage_from_precommit_reasoning_is_retained_in_log(self):
        original = sse({'choices': [], 'usage': {'prompt_tokens': 12}}) + reasoning(CHAT) + text(CHAT) + terminal(CHAT)
        status, data = self.request(original)
        self.assertEqual(data, original)
        self.assertEqual(self.record['attempts'][0]['usage']['prompt_tokens'], 12)

    def test_chunked_disconnect_after_partial_output_never_relay(self):
        self.backend.chunked = True
        status, data = self.request(text(CHAT))
        self.assertEqual(status, 200)
        self.assertIn(b'upstream_interrupted', data)
        self.assertNotIn(b'[DONE]', data)
        self.assertEqual(self.routes(), ['first'])
        self.assertFalse(self.record['transport_succeeded'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
