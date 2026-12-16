#!/usr/bin/env python3
"""Offline privacy regressions. No processor, socket, download, or production IO."""
import concurrent.futures
import copy
import fcntl
import importlib.util
import multiprocessing
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import stat
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from probability_router.privacy import (CHUNK_SIZE, MAX_RESPONSE_BYTES, PrivacyError,
                                        sanitize, validate_processor_url, _http_transport, _direct_http_transport)
from probability_router.privacy_store import MappingStore
from probability_router import privacy_store


def answer(entities=None, **extra):
    return {'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps(
        {'complete': True, 'entities': entities or [], **extra}, ensure_ascii=False)}}]}


def _held_init_lock(path, ready, release):
    fd = os.open(path, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        ready.set()
        release.wait(5)
    finally:
        os.close(fd)


def _held_sqlite_lock(path, ready, release):
    connection = sqlite3.connect(path)
    try:
        connection.execute('BEGIN EXCLUSIVE')
        ready.set()
        release.wait(5)
    finally:
        connection.rollback()
        connection.close()


def _stalled_transport_worker(pipe, url, payload, headers, expires, maximum):
    # Stand-in for a resolver/TLS call that ignores Python socket timeouts.
    time.sleep(5)
    pipe.send_bytes(b'0should-never-arrive')


class FakeProcessor:
    def __init__(self, names=None):
        self.calls = []
        self.names = names or {'张三': 'PERSON', 'Acme Corp': 'ORG', 'Alice': 'PERSON'}

    def __call__(self, url, payload, headers, timeout, limit):
        self.calls.append((url, copy.deepcopy(payload), dict(headers), timeout, limit))
        text = payload['messages'][-1]['content']
        entities = []
        for name, category in self.names.items():
            for match in re.finditer(re.escape(name), text):
                entities.append({'start': match.start(), 'end': match.end(), 'type': category, 'text': match.group()})
        return answer(entities)


class PrivacyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='privacy-offline-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.settings = {'enabled': True, 'processor_url': 'http://127.0.0.1:9123',
                         'trusted_origin': 'http://127.0.0.1:9123', 'model': 'offline',
                         'timeout_seconds': 15, 'review_with_startlux': False}
        # Any accidental actual network use is an immediate regression.
        self.network_guard = patch.object(socket, 'create_connection', side_effect=AssertionError('network forbidden'))
        self.network_guard.start()
        self.addCleanup(self.network_guard.stop)

    def run_sanitize(self, messages, processor=None, **kw):
        return sanitize(messages, self.settings, root=self.root,
                        transport=processor or FakeProcessor(), **kw)

    def assert_code(self, code, call):
        with self.assertRaises(PrivacyError) as caught:
            call()
        self.assertEqual(caught.exception.code, code)
        self.assertEqual(str(caught.exception), code)

    def test_exact_replacement_compounds_and_no_source_mutation(self):
        synthetic = 'sk-' + 'x' * 24
        phone = '130' + '0' * 8
        text = f'张三{phone}/a.b@example.com/Acme Corp/key={synthetic} 版本12345 数量42'
        messages = [{'role': 'user', 'content': text},
                    {'role': 'assistant', 'content': json.dumps({'tool_calls': [{'function': {'arguments': {'path': '/Alice/a.b@example.com'}}}]})}]
        before = copy.deepcopy(messages)
        processor = FakeProcessor()
        result, meta = self.run_sanitize(messages, processor)
        self.assertEqual(messages, before)
        output = result[0]['content']
        self.assertEqual(output, '[PERSON_0001][PHONE_0001]/[EMAIL_0001]/[ORG_0001]/key=[SECRET_0001] 版本12345 数量42')
        self.assertIn('/[PERSON_0002]/[EMAIL_0001]', result[1]['content'])
        self.assertEqual([item['role'] for item in result], ['user', 'assistant'])
        self.assertEqual(len(processor.calls), 2)  # No role/key protocol extraction.
        self.assertEqual(set(meta), {'status', 'count', 'categoryCounts', 'time'})
        self.assertEqual(meta['status'], 'sanitized')
        disk = b''.join(path.read_bytes() for path in (self.root / '.runtime/privacy').iterdir() if path.is_file())
        for value in ['张三', phone, 'a.b@example.com', 'Acme Corp', synthetic, 'Alice']:
            self.assertNotIn(value.encode('utf-8'), disk)
        wire = json.dumps(processor.calls, ensure_ascii=False)
        for secret in [phone, 'a.b@example.com', synthetic]:
            self.assertNotIn(secret, wire)
        for _, payload, headers, timeout, limit in processor.calls:
            self.assertFalse(payload['stream'])
            self.assertEqual(payload['temperature'], 0)
            self.assertEqual(payload['response_format'], {'type': 'json_object'})
            self.assertNotIn('Authorization', headers)
            self.assertGreater(timeout, 0)
            self.assertEqual(limit, MAX_RESPONSE_BYTES)

    def test_restart_spaces_alias_reset_and_safe_stats(self):
        store = MappingStore(self.root)
        first = store.get_token('a', 'PERSON', 'Alice')
        self.assertEqual(first, '[PERSON_0001]')
        self.assertEqual(MappingStore(self.root).get_token('a', 'PERSON', ' ALICE '), first)
        self.assertEqual(store.get_token('b', 'PERSON', 'Alice'), '[PERSON_0001]')
        self.assertEqual(store.alias('a', 'PERSON', ['Alice', 'Alicia']), first)
        self.assertEqual(store.get_token('a', 'PERSON', 'Alicia'), first)
        second = store.get_token('a', 'PERSON', 'Bob')
        self.assertNotEqual(first, second)
        self.assert_code('privacy_alias_conflict', lambda: store.alias('a', 'PERSON', ['Alice', 'Bob', 'Raw New Name']))
        stats = store.mapping_stats('a')
        self.assertEqual(stats['count'], 2)
        self.assertEqual(stats['aliasCount'], 3)
        self.assertNotIn('digest', json.dumps(stats))
        old_version = stats['versions']['a']
        self.assertNotEqual(store.reset_space('a'), old_version)
        self.assertEqual(store.get_token('a', 'PERSON', 'Alice'), '[PERSON_0003]')
        self.assertEqual(store.get_token('b', 'PERSON', 'Alice'), '[PERSON_0001]')
        disk = b''.join(path.read_bytes() for path in (self.root / '.runtime/privacy').iterdir() if path.is_file())
        for value in [b'Alice', b'ALICE', b'Alicia', b'Bob', b'Raw New Name']:
            self.assertNotIn(value, disk)
        self.assertEqual(stat.S_IMODE((self.root / '.runtime/privacy').stat().st_mode), 0o700)
        for path in (self.root / '.runtime/privacy').iterdir():
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_concurrent_initialization_and_number_allocation(self):
        def work(index):
            return MappingStore(self.root).get_token('parallel', 'PERSON', 'name-%d' % index)
        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as executor:
            values = list(executor.map(work, list(range(24)) * 2))
        self.assertEqual(len(set(values)), 24)
        self.assertEqual(set(values), {'[PERSON_%04d]' % i for i in range(1, 25)})
        self.assertEqual(values[:24], values[24:])

    def test_missing_or_replaced_key_and_corrupt_db(self):
        store = MappingStore(self.root)
        key = store.key_path.read_bytes()
        store.key_path.unlink()
        self.assert_code('privacy_store_key_missing', lambda: MappingStore(self.root))
        self.assertFalse(store.key_path.exists())
        store.key_path.write_bytes(b'z' * 32)
        store.key_path.chmod(0o600)
        self.assert_code('privacy_store_key_invalid', lambda: MappingStore(self.root))
        store.key_path.write_bytes(key)
        store.db_path.write_bytes(b'not a database')
        self.assert_code('privacy_store_unavailable', lambda: MappingStore(self.root))

    def test_symlinks_and_unsafe_permissions(self):
        runtime = self.root / '.runtime'
        runtime.mkdir(mode=0o700)
        target = self.root / 'other'
        target.mkdir(mode=0o700)
        (runtime / 'privacy').symlink_to(target, target_is_directory=True)
        self.assert_code('privacy_unsafe_store', lambda: MappingStore(self.root))
        (runtime / 'privacy').unlink()
        store = MappingStore(self.root)
        store.key_path.chmod(0o644)
        self.assert_code('privacy_unsafe_store', lambda: MappingStore(self.root))

    def test_store_rejects_symlinked_files(self):
        store = MappingStore(self.root)
        outside = self.root / 'outside'
        outside.write_bytes(store.key_path.read_bytes())
        outside.chmod(0o600)
        store.key_path.unlink()
        store.key_path.symlink_to(outside)
        self.assert_code('privacy_unsafe_store', lambda: MappingStore(self.root))

    def test_endpoint_validation(self):
        good = [('http://localhost:9123/v1', 'http://localhost:9123'),
                ('http://[::1]:9123/', 'http://[::1]:9123'),
                ('https://trusted.example/v1/chat/completions', 'https://trusted.example')]
        for url, origin in good:
            self.assertEqual(validate_processor_url(url, origin), origin + '/v1/chat/completions')
        bad = ['http://127.0.0.1:4000', 'http://localhost:4001', 'http://[::1]:4000', 'http://localhost:4010',
               'http://evil.example', 'https://' + 'user:pass@trusted.example',
               'https://trusted.example/?a=1', 'https://trusted.example/#x',
               'https://trusted.example/console', 'https://trusted.example/console/v1',
               'https://trusted.example/v1/chat/completions?', 'ftp://trusted.example',
               'https://trusted.example\\@evil.example', 'https://trusted.example/%63onsole']
        for url in bad:
            parsed = __import__('urllib.parse', fromlist=['urlsplit']).urlsplit(url)
            origin = parsed.scheme + '://' + parsed.netloc
            self.assert_code('privacy_untrusted_processor', lambda: validate_processor_url(url, origin))
        self.assert_code('privacy_untrusted_processor', lambda: validate_processor_url('https://trusted.example', 'https://other.example'))

    def test_invalid_processor_results_fail_closed(self):
        source = [{'role': 'user', 'content': 'private Alice'}]
        variants = [None, b'not json', {}, answer(complete=False), answer(uncertain=True),
                    answer(extra='rewritten prose'), answer([{'start': 0, 'end': 7, 'type': 'PERSON', 'text': 'WRONG'}]),
                    answer([{'start': -1, 'end': 7, 'type': 'PERSON', 'text': 'private'}]),
                    answer([{'start': True, 'end': 7, 'type': 'PERSON', 'text': 'rivate'}]),
                    answer([{'start': 0, 'end': 7, 'type': 'bad', 'text': 'private'}]),
                    {'choices': [{'finish_reason': 'length', 'message': {'content': '{}'}}]},
                    b'x' * (MAX_RESPONSE_BYTES + 1)]
        for response in variants:
            with self.subTest(response=str(type(response))):
                with self.assertRaises(PrivacyError) as caught:
                    self.run_sanitize(source, lambda *a: response)
                self.assertNotIn('Alice', str(caught.exception))
                self.assertEqual(source, [{'role': 'user', 'content': 'private Alice'}])

    def test_overlap_invalid_slices_and_placeholder_replacement(self):
        def overlap(url, payload, *args):
            text = payload['messages'][-1]['content']
            if text == 'abcde':
                return answer([{'start': 0, 'end': 3, 'type': 'PERSON', 'text': 'abc'},
                               {'start': 2, 'end': 5, 'type': 'ORG', 'text': 'cde'}])
            return answer()
        self.assert_code('privacy_conflicting_entities', lambda: self.run_sanitize([{'role': 'user', 'content': 'abcde'}], overlap))
        def remask(url, payload, *args):
            text = payload['messages'][-1]['content']
            if '[EMAIL_' in text:
                return answer([{'start': 0, 'end': len(text), 'type': 'PERSON', 'text': text}])
            return answer()
        self.assert_code('privacy_invalid_processor_response', lambda: self.run_sanitize([{'role': 'user', 'content': 'a@example.com'}], remask))

    def test_all_chunks_and_suffix_screened(self):
        text = 'x' * (CHUNK_SIZE * 3) + ' Alice END'
        seen = []
        fake = FakeProcessor()
        def processor(url, payload, *args):
            chunk = payload['messages'][-1]['content']
            seen.append(chunk)
            self.assertLessEqual(len(chunk), CHUNK_SIZE)
            return fake(url, payload, *args)
        result, _ = self.run_sanitize([{'role': 'user', 'content': text}], processor)
        self.assertTrue(any(chunk.endswith('Alice END') for chunk in seen))
        self.assertEqual(result[0]['content'], 'x' * (CHUNK_SIZE * 3) + ' [PERSON_0001] END')
        self.assertGreaterEqual(len(seen), 4)
        def fail_suffix(url, payload, *args):
            if payload['messages'][-1]['content'].endswith('Alice END'):
                return answer(complete=False)
            return answer()
        self.assert_code('privacy_invalid_processor_response', lambda: self.run_sanitize([{'role': 'user', 'content': text}], fail_suffix))

    def test_entity_at_chunk_boundary_fails_closed(self):
        text = 'x' * (CHUNK_SIZE - 2) + 'Alice and more'
        def boundary(url, payload, *args):
            chunk = payload['messages'][-1]['content']
            if chunk.endswith('Al'):
                return answer([{'start': len(chunk)-2, 'end': len(chunk), 'type': 'PERSON', 'text': 'Al'}])
            return answer()
        self.assert_code('privacy_chunk_boundary_entity', lambda: self.run_sanitize([{'role': 'user', 'content': text}], boundary))

    def test_deadline_and_total_budget(self):
        self.assert_code('privacy_deadline_exceeded', lambda: self.run_sanitize([{'role': 'user', 'content': 'Alice'}], deadline=time.monotonic()-1))
        tick = [100.0]
        def slow(url, payload, *args):
            tick[0] += 0.6
            return answer()
        settings = dict(self.settings, timeout_seconds=1)
        with patch('probability_router.privacy.time.monotonic', side_effect=lambda: tick[0]):
            self.assert_code('privacy_deadline_exceeded', lambda: sanitize(
                [{'role': 'user', 'content': 'x' * 6000}], settings, root=self.root, transport=slow))

    def test_review_required_rejects_failure_and_receives_sanitized_only(self):
        self.settings['review_with_startlux'] = True
        messages = [{'role': 'user', 'content': 'Alice a@example.com'}]
        self.assert_code('privacy_reviewer_required', lambda: self.run_sanitize(messages))
        self.assert_code('privacy_review_rejected', lambda: self.run_sanitize(messages, reviewer=lambda *a, **k: False))
        def reviewer(value, *, deadline):
            self.assertNotIn('Alice', json.dumps(value))
            self.assertNotIn('a@example.com', json.dumps(value))
            self.assertGreater(deadline, time.monotonic())
            value.clear()
            return True
        result, _ = self.run_sanitize(messages, reviewer=reviewer)
        self.assertTrue(result)
        def broken(*a, **k):
            raise RuntimeError('raw source should not escape')
        self.assert_code('privacy_review_failed', lambda: self.run_sanitize(messages, reviewer=broken))

    def test_auth_only_explicit_env_reference(self):
        processor = FakeProcessor()
        with patch.dict(os.environ, {'OPENAI_API_KEY': 'ambient', 'PRIVACY_TEST_KEY': 'mock'}):
            self.run_sanitize([{'role': 'user', 'content': 'hello'}], processor)
            self.assertNotIn('Authorization', processor.calls[-1][2])
            self.settings['api_key_env'] = 'PRIVACY_TEST_KEY'
            self.run_sanitize([{'role': 'user', 'content': 'hello'}], processor)
            self.assertEqual(processor.calls[-1][2]['Authorization'], 'Bearer mock')
        self.settings['api_key_env'] = 'MISSING_PRIVACY_TEST_ENV'
        self.assert_code('privacy_processor_key_missing', lambda: self.run_sanitize([{'role': 'user', 'content': 'hello'}]))

    def test_protocol_fields_preserved_and_unknown_fields_blocked(self):
        self.settings['api_key_env'] = ''
        processor = FakeProcessor({'system': 'PERSON', 'user': 'PERSON', 'role': 'PERSON', 'content': 'PERSON'})
        messages = [{'role': 'system', 'content': 'hello'},
                    {'role': 'user', 'content': [{'type': 'text', 'text': 'hello'}, {'type': 'input_text', 'text': 'world'}]}]
        result, _ = self.run_sanitize(messages, processor)
        self.assertEqual(result, messages)
        self.assertEqual([call[1]['messages'][-1]['content'] for call in processor.calls], ['hello', 'world'])
        self.assertNotIn('Authorization', processor.calls[0][2])
        for message in [{'role': 'user', 'content': 'safe', 'secret_extra': 'raw'},
                        {'role': 'Alice', 'content': 'safe'},
                        {'role': 'user', 'content': [{'type': 'image_url', 'image_url': 'raw'}]}]:
            self.assert_code('privacy_invalid_messages', lambda: self.run_sanitize([message]))

    def test_disabled_and_invalid_input(self):
        settings = {'enabled': False}
        source = [{'role': 'user', 'content': 'raw explicit disabled'}]
        result, meta = sanitize(source, settings, root=self.root)
        self.assertEqual(result, source)
        self.assertIsNot(result, source)
        self.assertEqual(meta['status'], 'disabled')
        self.assertFalse((self.root / '.runtime').exists())
        for value in [{'role': 'user', 'content': object()}, {'content': float('nan')}, {123: 'bad'}, {'content': '\ud800'}]:
            with self.assertRaises(PrivacyError):
                self.run_sanitize([value])

    def test_external_initialization_lock_obeys_deadline(self):
        store = MappingStore(self.root)
        context = multiprocessing.get_context('spawn')
        ready, release = context.Event(), context.Event()
        process = context.Process(target=_held_init_lock, args=(str(store.directory / 'store.lock'), ready, release))
        process.start()
        try:
            self.assertTrue(ready.wait(3))
            started = time.monotonic()
            self.assert_code('privacy_deadline_exceeded', lambda: MappingStore(self.root, deadline=started + 0.05))
            self.assertLess(time.monotonic() - started, 0.3)
        finally:
            release.set()
            process.join(3)
            if process.is_alive():
                process.kill()
                process.join()

    def test_external_sqlite_lock_obeys_remaining_deadline(self):
        store = MappingStore(self.root)
        context = multiprocessing.get_context('spawn')
        ready, release = context.Event(), context.Event()
        process = context.Process(target=_held_sqlite_lock, args=(str(store.db_path), ready, release))
        process.start()
        try:
            self.assertTrue(ready.wait(3))
            started = time.monotonic()
            self.assert_code('privacy_deadline_exceeded', lambda: MappingStore(self.root, deadline=started + 0.05))
            self.assertLess(time.monotonic() - started, 0.3)
        finally:
            release.set()
            process.join(3)
            if process.is_alive():
                process.kill()
                process.join()

    def test_sqlite_delayed_wakeup_spends_one_absolute_budget(self):
        store = MappingStore(self.root)
        blocker = sqlite3.connect(store.db_path)
        self.addCleanup(blocker.close)
        blocker.execute('BEGIN EXCLUSIVE')
        now, sleeps = [10.0], []
        def wake_late(seconds):
            sleeps.append(seconds)
            # The scheduler returns control after the original 50 ms deadline.
            now[0] += .060
        with patch.object(privacy_store, 'time') as clock:
            clock.monotonic.side_effect = lambda: now[0]
            clock.sleep.side_effect = wake_late
            self.assert_code('privacy_deadline_exceeded', lambda: MappingStore(self.root, deadline=10.050))
        self.assertEqual(sleeps, [.005])
        blocker.rollback()
        self.assertEqual(MappingStore(self.root).mapping_stats()['count'], 0)

    def test_transient_sqlite_lock_recovers_without_duplicate_write(self):
        store = MappingStore(self.root, deadline=time.monotonic() + 3)
        blocker = sqlite3.connect(store.db_path)
        self.addCleanup(blocker.close)
        blocker.execute('BEGIN EXCLUSIVE')
        with patch.object(privacy_store, 'time', wraps=time) as clock:
            clock.sleep.side_effect = lambda _: blocker.rollback()
            token = store.get_token('test', 'PERSON', 'Example')
        clock.sleep.assert_called_once()
        self.assertEqual(token, '[PERSON_0001]')
        self.assertEqual(store.mapping_stats()['count'], 1)

    def test_existing_store_all_operations_respect_expired_budget(self):
        store = MappingStore(self.root, deadline=time.monotonic() + 5)
        store.deadline = time.monotonic() - 1
        for operation in [lambda: store.get_token('a', 'PERSON', 'Alice'),
                          lambda: store.alias('a', 'PERSON', ['Alice']),
                          lambda: store.map_entities('a', []),
                          lambda: store.reset_space('a'), lambda: store.mapping_stats(),
                          lambda: store.space_version('a')]:
            self.assert_code('privacy_deadline_exceeded', operation)

    def test_reset_during_sanitize_never_returns_mixed_version(self):
        store = MappingStore(self.root)
        initial = store.space_version('default')
        processor = FakeProcessor()
        def reset_processor(*args):
            store.reset_space('default')
            return processor(*args)
        self.assert_code('privacy_space_changed', lambda: self.run_sanitize(
            [{'role': 'user', 'content': 'Alice a@example.com'}], reset_processor))
        self.assertNotEqual(store.space_version('default'), initial)

    def test_spawn_transport_kills_stalled_preconnect_worker(self):
        started = time.monotonic()
        with patch('probability_router.privacy._transport_worker', _stalled_transport_worker):
            self.assert_code('privacy_deadline_exceeded', lambda: _http_transport(
                'https://never-contact.example/v1/chat/completions', {}, {}, 0.1, 100))
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertFalse(multiprocessing.active_children())

    def test_store_rejects_raw_space_and_arbitrary_category(self):
        store = MappingStore(self.root)
        for space in ['真实公司', 'a@example.com', 'a/b', '', 'x' * 65]:
            self.assert_code('privacy_invalid_space', lambda: store.get_token(space, 'PERSON', 'Alice'))
        for category in ['ALICE', 'a@example.com', 'bad', '']:
            self.assert_code('privacy_invalid_entity_type', lambda: store.get_token('default', category, 'Alice'))
        self.assertEqual(store.mapping_stats()['count'], 0)

    def test_duplicate_messages_stable_tokens_and_occurrence_counts(self):
        processor = FakeProcessor()
        messages = [{'role': 'user', 'content': 'Alice a@example.com'}] * 2
        result, meta = self.run_sanitize(messages, processor)
        self.assertEqual(result[0], result[1])
        self.assertEqual(meta['count'], 4)
        self.assertEqual(meta['categoryCounts'], {'EMAIL': 2, 'PERSON': 2})
        self.assertEqual(len(processor.calls), 1)

    def test_live_store_refuses_key_loss_and_sidecar_symlink(self):
        store = MappingStore(self.root)
        key = store.key_path.read_bytes()
        store.key_path.unlink()
        self.assert_code('privacy_store_key_missing', lambda: store.get_token('a', 'PERSON', 'Alice'))
        store.key_path.write_bytes(key)
        store.key_path.chmod(0o600)
        outside = self.root / 'outside-sidecar'
        outside.write_text('sentinel')
        (store.directory / 'mappings.sqlite3-journal').symlink_to(outside)
        self.assert_code('privacy_unsafe_store', lambda: store.get_token('a', 'PERSON', 'Alice'))
        self.assertEqual(outside.read_text(), 'sentinel')

    def test_transport_enforces_streamed_body_limit(self):
        class Response:
            status = 200
            sent = False
            def getheader(self, key):
                return None
            def read1(self, size):
                return b'x' * size
        class Connection:
            sock = None
            def __init__(self, *a, **kw):
                pass
            def request(self, *a, **kw):
                pass
            def getresponse(self):
                return Response()
            def close(self):
                pass
        with patch('probability_router.privacy.http.client.HTTPConnection', Connection):
            self.assert_code('privacy_processor_response_too_large', lambda: _direct_http_transport(
                'http://127.0.0.1:9123/v1/chat/completions', {}, {}, 1, 100))

    def test_watchdog_retains_socket_after_connection_close_handoff(self):
        sockets = []
        class Sock:
            def __init__(self):
                self.shutdown_called = False
                sockets.append(self)
            def settimeout(self, value):
                pass
            def shutdown(self, how):
                self.shutdown_called = True
            def close(self):
                pass
        class Response:
            status = 200
            def getheader(self, name):
                return None
            def read1(self, size):
                return b''
        class Connection:
            def __init__(self, *a, **kw):
                self.sock = Sock()
            def request(self, *a, **kw):
                pass
            def getresponse(self):
                self.sock = None
                timers[0].callback()
                return Response()
            def close(self):
                pass
        timers = []
        class Timer:
            def __init__(self, timeout, callback):
                self.callback = callback
                timers.append(self)
            def start(self):
                pass
            def cancel(self):
                self.cancelled = True
        with patch('probability_router.privacy.http.client.HTTPConnection', Connection), patch('probability_router.privacy.threading.Timer', Timer):
            _direct_http_transport('http://127.0.0.1:9123/v1/chat/completions', {}, {}, 1, 100)
        self.assertTrue(sockets[0].shutdown_called)
        self.assertTrue(timers[0].cancelled)

    def test_transport_direct_no_proxy_redirect_or_oversized_body(self):
        class Response:
            status = 302
            def getheader(self, key):
                return None
        class Connection:
            instances = []
            sock = None
            def __init__(self, *a, **kw):
                self.instances.append(self)
                self.args = a
            def request(self, *a, **kw):
                self.request_args = a, kw
            def getresponse(self):
                return Response()
            def close(self):
                self.closed = True
        with patch('probability_router.privacy.http.client.HTTPConnection', Connection), patch.dict(os.environ, {'HTTP_PROXY': 'http://bad.invalid:9999'}):
            for status in (302, 400, 401, 403, 429, 500, 502, 503):
                Response.status = status
                self.assert_code('privacy_processor_http_' + str(status), lambda: _direct_http_transport(
                    'http://127.0.0.1:9123/v1/chat/completions', {}, {}, 1, 100))
        self.assertEqual(len(Connection.instances), 8)
        self.assertEqual(Connection.instances[0].args, ('127.0.0.1', 9123))
        self.assertTrue(Connection.instances[0].closed)


if __name__ == '__main__':
    unittest.main(verbosity=2)
