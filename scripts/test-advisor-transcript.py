#!/usr/bin/env python3
"""Temporary-only transcript persistence tests; no real conversation output."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from probability_router import advisor_transcript as helper


class AdvisorTranscript(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.path = self.root / 'transcript.jsonl'
        self.record = {'decisionid': 'test-decision', 'synergy_request_no': 42, 'advisor': {'used': 'test-model'}}
        self.messages = [{'role': 'system', 'content': 'synthetic rules\n  keep spacing'},
                         {'role': 'user', 'content': 'synthetic question\n\n  preserve\tindent'}]
        self.advice = ' synthetic answer\n\n  preserve\tindent\n'

    def append(self, **kwargs):
        return helper.append_transcript(kwargs.get('path', self.path), kwargs.get('record', self.record),
                                        kwargs.get('candidate', {'id': 'test-model'}),
                                        kwargs.get('prompt', self.messages), kwargs.get('advice', self.advice),
                                        kwargs.get('lock'))

    def test_exact_payload_correlation_timestamp_and_permissions(self):
        before = datetime.now(timezone.utc)
        result = self.append(lock=threading.Lock())
        after = datetime.now(timezone.utc)
        self.assertEqual(result['status'], 'recorded')
        self.assertEqual(result['decisionid'], 'test-decision')
        self.assertEqual(result['request_no'], 42)
        self.assertIs(self.record['advisor']['transcript'], result)
        stamp = datetime.fromisoformat(result['at'])
        self.assertLessEqual(before, stamp)
        self.assertLessEqual(stamp, after)
        self.assertEqual(len(result['at'].split('.')[1].split('+')[0]), 6)
        payload = json.loads(self.path.read_text())
        self.assertEqual(payload['messages'], self.messages)
        self.assertEqual(payload['prompt'], self.messages[-1]['content'])
        self.assertEqual(payload['question_context'], self.messages[-1]['content'])
        self.assertEqual(payload['advice'], self.advice)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        os.chmod(self.path, 0o644)
        self.assertEqual(self.append()['status'], 'recorded')
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(len(self.path.read_text().splitlines()), 2)

    def test_disabled_and_missing_parent_no_directory_created(self):
        self.assertEqual(self.append(path=None)['status'], 'disabled')
        missing = self.root / 'unconfigured' / 'transcript.jsonl'
        result = self.append(path=missing)
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['error'], 'transcript_io_failed')
        self.assertFalse(missing.parent.exists())

    def test_invalid_payload_and_private_errors_are_static(self):
        result = self.append(candidate={})
        self.assertEqual(result['error'], 'transcript_invalid_payload')
        with patch.object(helper.os, 'open', side_effect=PermissionError('PRIVATE synthetic secret path')):
            result = self.append()
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['error'], 'transcript_io_failed')
        self.assertNotIn('PRIVATE', json.dumps(self.record))
        self.assertFalse(self.path.exists())
        self.assertEqual(self.append(record=None)['error'], 'transcript_invalid_record')
        result = self.append(advice=float('nan'))
        self.assertEqual(result['error'], 'transcript_invalid_payload')

    def test_rotation_is_bounded_and_private(self):
        self.assertEqual(self.append()['status'], 'recorded')
        old = self.path.read_bytes()
        with patch.object(helper, 'MAX_BYTES', len(old) + 1):
            os.chmod(self.path, 0o644)
            self.assertEqual(self.append()['status'], 'recorded')
            rotated = self.path.with_name(self.path.name + '.1')
            self.assertEqual(rotated.read_bytes(), old)
            self.assertEqual(stat.S_IMODE(rotated.stat().st_mode), 0o600)
            self.assertLessEqual(self.path.stat().st_size, helper.MAX_BYTES)
            self.assertLessEqual(rotated.stat().st_size, helper.MAX_BYTES)
            self.assertEqual(self.append(advice='x' * 2000)['error'], 'transcript_record_too_large')
            self.assertEqual(len(list(self.root.iterdir())), 2)

    def test_unsafe_active_and_rotation_targets_are_rejected(self):
        other = self.root / 'other'
        other.write_text('synthetic untouched')
        self.path.symlink_to(other)
        self.assertEqual(self.append()['error'], 'transcript_unsafe_target')
        self.assertEqual(other.read_text(), 'synthetic untouched')
        safe = self.root / 'safe.jsonl'
        rotated = safe.with_name(safe.name + '.1')
        rotated.symlink_to(other)
        self.assertEqual(self.append(path=safe)['error'], 'transcript_unsafe_target')
        self.assertFalse(safe.exists())
        directory = self.root / 'directory'
        directory.mkdir()
        self.assertEqual(self.append(path=directory)['error'], 'transcript_unsafe_target')
        linked = self.root / 'linked'
        os.link(other, linked)
        self.assertEqual(self.append(path=linked)['error'], 'transcript_unsafe_target')

    def test_partial_write_failure_rolls_back_without_private_error(self):
        self.assertEqual(self.append()['status'], 'recorded')
        original = self.path.read_bytes()
        real_write = helper.os.write
        count = 0
        def write(fd, data):
            nonlocal count
            count += 1
            if count == 1:
                return real_write(fd, data[:11])
            raise OSError('PRIVATE synthetic message')
        with patch.object(helper.os, 'write', side_effect=write):
            self.assertEqual(self.append()['error'], 'transcript_io_failed')
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(self.append()['status'], 'recorded')
        self.assertEqual(len(self.path.read_text().splitlines()), 2)

    def test_concurrent_actual_appends_with_default_and_supplied_lock(self):
        for supplied in (None, threading.Lock()):
            path = self.root / ('default.jsonl' if supplied is None else 'supplied.jsonl')
            def work(n):
                record = {'decisionid': f'synthetic-{n}', 'synergy_request_no': n, 'advisor': {}}
                return helper.append_transcript(path, record, {'id': 'test'}, self.messages, self.advice, supplied)
            with ThreadPoolExecutor(max_workers=12) as pool:
                results = list(pool.map(work, range(100)))
            self.assertTrue(all(r['status'] == 'recorded' for r in results))
            records = [json.loads(line) for line in path.read_text().splitlines()]
            self.assertEqual(len(records), 100)
            self.assertEqual({r['request_no'] for r in records}, set(range(100)))
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)


if __name__ == '__main__':
    unittest.main(verbosity=2)
