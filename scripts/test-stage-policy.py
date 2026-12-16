#!/usr/bin/env python3
"""Offline checks for the native stage picker. Build with bash bin/build-stage-policy.sh."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
BINARY = ROOT / '.runtime/bin/switchyard-stage-policy'
sys.path.insert(0, str(ROOT))
from probability_router import stage_policy


def pick(messages, default='efficient'):
    return stage_policy.select('/v1/chat/completions', {'messages': messages}, default, time.monotonic() + 5)


class StagePolicy(unittest.TestCase):
    def test_first_release_fixtures(self):
        with tempfile.TemporaryDirectory(dir=ROOT / '.runtime') as tmp:
            subprocess.run([sys.executable, '-B', str(ROOT / 'scripts/gen-routing-fixtures.py'), tmp],
                           check=True, stdout=subprocess.DEVNULL)
            for case, tier, source in [('simple', 'efficient', 'fall_open'), ('settled', 'efficient', 'tests_passed'),
                                       ('complex_a', 'capable', 'dimensions'), ('complex_b', 'capable', 'override')]:
                with self.subTest(case=case):
                    body = json.loads((Path(tmp) / f'req_{case}.json').read_text())
                    self.assertEqual(body['model'], 'switchyard-policy')
                    result = pick(body['messages'])
                    self.assertEqual((result['tier'], result['source']), (tier, source))

    def test_all_wire_formats_decode_tool_text_and_images(self):
        image = 'https://never-fetch.invalid/image'
        text = 'out of memory: TEST_ONLY_PAYLOAD'
        cases = {
            '/v1/chat/completions': {'messages': [
                {'role': 'assistant', 'tool_calls': [{'type': 'function', 'id': 't',
                    'function': {'name': 'read', 'arguments': '{}'}}]},
                {'role': 'tool', 'tool_call_id': 't', 'content': [
                    {'type': 'text', 'text': text}, {'type': 'image_url', 'image_url': {'url': image}}]},
            ]},
            '/v1/responses': {'input': [
                {'type': 'function_call', 'call_id': 't', 'name': 'read', 'arguments': '{}'},
                {'type': 'function_call_output', 'call_id': 't', 'output': [
                    {'type': 'input_text', 'text': text}, {'type': 'input_image', 'image_url': image}]},
            ]},
            '/v1/messages': {'messages': [
                {'role': 'assistant', 'content': [{'type': 'tool_use', 'id': 't', 'name': 'read', 'input': {}}]},
                {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 't', 'content': [
                    {'type': 'text', 'text': text}, {'type': 'image', 'source': {'type': 'url', 'url': image}}]}]},
            ]},
        }
        for path, body in cases.items():
            with self.subTest(path=path):
                request = json.dumps({'model': 'switchyard-policy', **body}).encode()
                run = subprocess.run([BINARY, path, 'efficient'], env={}, input=request,
                                     capture_output=True, timeout=5, check=True)
                self.assertEqual(run.stderr, b'')
                self.assertEqual(json.loads(run.stdout), {'tier': 'capable', 'source': 'override',
                                                         'image_count': 1, 'confidence': 1.0})

    def test_responses_shorthand_message(self):
        image = {'type': 'input_image', 'image_url': 'https://never-fetch.invalid/image'}
        for item in [{'role': 'user', 'content': [image]}, {'type': 'message', 'role': 'user', 'content': [image]}]:
            with self.subTest(explicit_type='type' in item):
                request = json.dumps({'model': 'switchyard-policy', 'input': [item]}).encode()
                result = subprocess.check_output([BINARY, '/v1/responses', 'capable'],
                                                 env={}, input=request, timeout=5)
                self.assertEqual(json.loads(result), {'tier': 'capable', 'source': 'fall_open',
                                                      'image_count': 1, 'confidence': 0.0})

    def test_invalid_arguments_and_input_have_no_output(self):
        chat = '/v1/chat/completions'
        body = b'{"model":"switchyard-policy","messages":[{"role":"user","content":"test"}]}'
        for args, data in [(['/bad-path', 'efficient'], body), ([chat, 'bad-tier'], body),
                           ([chat, 'efficient', 'extra'], body), ([chat, 'efficient'], b'{')]:
            with self.subTest(args=args):
                result = subprocess.run([BINARY, *args], env={}, input=data, capture_output=True, timeout=5)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (2, b'', b''))

    def test_only_recent_results_and_no_prompt_error_matching(self):
        def result(n, text):
            return {'role': 'tool', 'tool_call_id': str(n), 'content': text}
        prompt = {'role': 'user', 'content': 'Explain out of memory and AssertionError'}
        self.assertEqual(pick([prompt])['tier'], 'efficient')
        self.assertEqual(pick([prompt], 'capable')['tier'], 'capable')
        msgs = [prompt, result(1, 'out of memory'), result(2, 'ok'), result(3, 'ok')]
        self.assertEqual(pick(msgs)['tier'], 'capable')
        self.assertEqual(pick(msgs + [result(4, 'ok')])['tier'], 'efficient')
        weak = pick([prompt, result(1, 'AssertionError')])
        self.assertEqual(weak['source'], 'fall_open')
        self.assertAlmostEqual(weak['confidence'], .462117, places=5)

    def test_input_boundary_and_nontext_content(self):
        messages = [{'role': 'user', 'content': [{'type': 'image_url', 'image_url': {'url': 'https://never-fetch.invalid/a'}}]}]
        self.assertEqual(pick(messages)['image_count'], 1)
        with self.assertRaises(ValueError):
            pick([{'role': 'invalid_role', 'content': 'x'}])
        with self.assertRaises(stage_policy.PickerUnavailable):
            stage_policy.select('/v1/messages', {}, 'efficient', time.monotonic() - 1)
        with patch.object(subprocess, 'run', side_effect=subprocess.TimeoutExpired('picker', 1)) as run:
            with self.assertRaises(stage_policy.PickerUnavailable):
                pick([{'role': 'user', 'content': 'PRIVATE_SENTINEL'}])
            self.assertEqual(run.call_args.kwargs['env'], {})
            self.assertNotIn('PRIVATE_SENTINEL', str(run.call_args.args))


if __name__ == '__main__':
    unittest.main(verbosity=2)
