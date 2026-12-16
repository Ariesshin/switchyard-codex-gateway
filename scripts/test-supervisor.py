#!/usr/bin/env python3
"""Isolated lifecycle tests: fake executables, disposable files and ephemeral loopback ports."""
import json
import os
import shlex
import socket
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler
from pathlib import Path
import shutil
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from probability_router import supervisor
from probability_router.loopback import LoopbackHTTPServer


# All three stand-ins reject ambient credentials and check the CLI they actually received.
SERVICE = '''
import json, os, sys
from pathlib import Path
from http.server import BaseHTTPRequestHandler
from loopback import LoopbackHTTPServer
role = sys.argv[1]
args = sys.argv[2:]
root = Path.cwd()
assert 'SUPERVISOR_PARENT_ONLY' not in os.environ
assert os.environ['HOME'] == str(root / '.runtime')
assert 'TEST_ONLY_PRIVATE_VALUE' not in repr(args)
assert ('SY_PROVIDER_000' in os.environ) == (role == 'backend')
if role == 'decision':
    if args == ['--check']:
        (root / 'checked').touch()
        sys.exit(1 if (root / 'not-installed').exists() else 0)
    assert (root / 'checked').exists()
    port = int(args[0])
    data = {'status': 'ok', 'model': 'startlux-2b-instant-local'}
elif role == 'backend':
    assert os.environ['SY_PROVIDER_000'] == 'TEST_ONLY_PRIVATE_VALUE'
    config = Path(args[args.index('--config')+1])
    if '--dry-run' in args:
        print('TEST_ONLY_PRIVATE_VALUE', file=sys.stderr)
        (config.parent / 'inspected').touch()
        sys.exit(1 if config.read_text() == 'reject' else 0)
    assert (config.parent / 'inspected').is_file()
    assert args[args.index('--host')+1] == '127.0.0.1'
    port = int(args[args.index('--port')+1])
    data = {'status': 'ok'}
else:
    cli = dict(zip(args[::2], args[1::2]))
    port = int(cli['--port'])
    assert cli['--backend'].startswith('http://127.0.0.1:')
    assert cli['--decision-endpoint'].startswith('http://127.0.0.1:')
    assert Path(cli['--decision-log']) == root / 'logs/decisions.jsonl'
    assert Path(cli['--advisor-state']) == root / '.runtime/synergy-advisor.json'
    runtime = json.loads(Path(cli['--runtime-config']).read_text())
    assert ('--advisor-transcript' in cli) == runtime['advisor_transcript_enabled']
    if '--advisor-transcript' in cli:
        assert Path(cli['--advisor-transcript']) == root / '.runtime/synergy-advisor-transcript.jsonl'
    if Path(cli['--pools']).read_text() == 'crash':
        print('TEST_ONLY_PRIVATE_VALUE', file=sys.stderr)
        sys.exit(1)
    data = dict(config_revision=cli['--deployment-revision'], edition=cli['--edition'],
                backend_ready=True, policy_ready=True, decision_ready=cli['--edition']=='full',
                ready=True, runtime={'unexpected': 'TEST_ONLY_PRIVATE_VALUE'})

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        assert self.path == '/health'
        patch = root / 'override'
        payload = dict(data)
        if role == 'gateway' and patch.exists():
            payload.update(json.loads(patch.read_text()))
        body = json.dumps(payload).encode()
        self.send_response(200 if payload.get('ready', True) else 503)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

LoopbackHTTPServer(('127.0.0.1', port), Handler).serve_forever()
'''


class External(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.probes += 1
        self.send_response(200)
        self.end_headers()
        self.wfile.write(self.server.body)


def ports():
    sockets = [socket.socket() for _ in range(3)]
    try:
        for sock in sockets:
            sock.bind(('127.0.0.1', 0))
        return [sock.getsockname()[1] for sock in sockets]
    finally:
        for sock in sockets:
            sock.close()


class Lifecycle(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        shutil.copyfile(ROOT / 'probability_router/loopback.py', self.root / 'loopback.py')
        os.environ['SUPERVISOR_PARENT_ONLY'] = 'TEST_ONLY_PRIVATE_VALUE'
        self.addCleanup(os.environ.pop, 'SUPERVISOR_PARENT_ONLY')
        command = '#!/bin/sh\nexec ' + shlex.quote(sys.executable) + ' -B service.py '
        for path, content in (
                ('service.py', SERVICE),
                ('.runtime/bin/switchyard-server-fidelity', command + 'backend "$@"\n'),
                ('.runtime/bin/switchyard-stage-policy', '#!/bin/sh\nread -r sample && '
                 '[ -z "$SY_PROVIDER_000" ] && [ "$2" = efficient ] && [ -n "$sample" ]\n'),
                ('bin/run-decision-model.sh', command + 'decision "$@"\n'),
                ('probability_router/__init__.py', ''),
                ('probability_router/gateway.py', "import sys\nsys.argv.insert(1, 'gateway')\nimport service\n")):
            file = self.root / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(content)
            file.chmod(0o700)
        self.gateway, self.backend, self.decision = ports()
        self.manager = supervisor.Supervisor(self.root, self.gateway, self.backend)
        self.addCleanup(self.manager.close)

    def listener(self, port):
        server = LoopbackHTTPServer(('127.0.0.1', port), External)
        server.probes = 0
        server.body = b'{"status":"ok"}'
        thread = threading.Thread(target=server.serve_forever, args=(.02,), daemon=True)
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        thread.start()
        return server

    def spec(self, version, edition='lite', managed=False, transcript=False):
        revision = version * 64
        path = self.root / '.runtime/deployments' / revision
        path.mkdir(parents=True)
        spec = dict(revision=revision, edition=edition, decision_endpoint=f'http://127.0.0.1:{self.decision}',
                    managed_decision=managed, routes=path / 'routes.toml', pools=path / 'candidate-pools.toml',
                    runtime=path / 'runtime.json', env={'SY_PROVIDER_000': 'TEST_ONLY_PRIVATE_VALUE'})
        spec['routes'].write_text('')
        spec['pools'].write_text('')
        spec['runtime'].write_text(json.dumps({'advisor_transcript_enabled': transcript}))
        return spec

    def test_lite_does_not_touch_decision_and_only_projects_safe_fields(self):
        service = self.listener(self.decision)
        spec = self.spec('a', managed=True)
        self.assertIsNone(self.manager.health())
        expected = dict(edition='lite', config_revision=spec['revision'], ready=True,
                        backend_ready=True, policy_ready=True, decision_ready=False)
        self.assertEqual(self.manager.apply(spec), expected)
        active = self.manager._active
        self.assertEqual(self.manager.apply(spec), expected)
        self.assertIs(active, self.manager._active)
        self.assertEqual(self.manager.health(), expected)
        self.assertFalse((self.root / 'checked').exists())
        self.assertEqual(service.probes, 0)
        self.manager.close()
        self.manager.close()
        self.assertIsNotNone(active.gateway.poll())
        self.assertIsNotNone(active.backend.poll())
        self.assertIsNone(self.manager.health())

    def test_bad_health_or_dead_owned_children_never_mark_ready(self):
        self.manager.apply(self.spec('a'))
        override = self.root / 'override'
        for data in ({'config_revision': 'b' * 64}, {'edition': 'full'}, {'policy_ready': 'TEST_ONLY_PRIVATE_VALUE'}):
            override.write_text(json.dumps(data))
            self.assertIsNone(self.manager.health())
        for data in ({'policy_ready': False}, {'backend_ready': False}, {'ready': False}):
            override.write_text(json.dumps(data))
            self.assertFalse(self.manager.health()['ready'])
        override.write_text('{}')
        self.manager._active.backend.terminate()
        self.manager._active.backend.wait(timeout=2)
        self.assertFalse(self.manager.health()['ready'])
        self.manager._active.gateway.terminate()
        self.manager._active.gateway.wait(timeout=2)
        foreign = self.listener(self.gateway)
        self.assertIsNone(self.manager.health())
        self.assertEqual(foreign.probes, 0)

    def test_stop_rearms_but_close_is_permanent(self):
        spec = self.spec('a', 'full', managed=True)
        expected = self.manager.apply(spec)
        old = self.manager._active
        self.manager.stop()
        self.manager.stop()
        self.assertIsNone(self.manager.health())
        for child in (old.gateway, old.backend, old.decision):
            self.assertIsNotNone(child.poll())
        self.assertEqual(self.manager.apply(spec), expected)
        self.manager.close()
        with self.assertRaises(RuntimeError):
            self.manager.apply(spec)

    def test_conflicts_and_external_decision_are_not_adopted(self):
        foreign = self.listener(self.gateway)
        with self.assertRaises(RuntimeError):
            self.manager.apply(self.spec('a'))
        self.manager.close()
        self.assertIsNone(self.manager.health())
        self.assertEqual(foreign.probes, 0)
        self.assertGreaterEqual(foreign.fileno(), 0)

    def test_preflight_keeps_old_version_and_failed_launch_restores_it(self):
        old = self.spec('a')
        expected = self.manager.apply(old)
        active = self.manager._active
        old['env'].clear()  # Rollback must use a private snapshot, not the caller's dictionary.
        invalid = self.spec('b')
        invalid['routes'].write_text('reject')
        with self.assertRaises(RuntimeError) as error:
            self.manager.apply(invalid)
        self.assertNotIn('TEST_ONLY_PRIVATE_VALUE', str(error.exception))
        self.assertIs(self.manager._active, active)
        broken = self.spec('c')
        broken['pools'].write_text('crash')
        with self.assertRaisesRegex(RuntimeError, '已恢复'):
            self.manager.apply(broken)
        self.assertIsNotNone(active.gateway.poll())
        self.assertEqual(self.manager.health(), expected)

    def test_full_external_and_managed_conflict(self):
        service = self.listener(self.decision)
        external = self.spec('a', 'full', transcript=True)
        self.assertTrue(self.manager.apply(external)['decision_ready'])
        self.assertGreater(service.probes, 0)
        self.assertFalse((self.root / 'checked').exists())
        with self.assertRaises(RuntimeError):
            self.manager.apply(self.spec('b', 'full', managed=True))
        self.assertEqual(self.manager.health()['config_revision'], external['revision'])
        self.manager.close()
        self.assertGreaterEqual(service.fileno(), 0)

    def test_managed_warm_reuse_rollback_and_shutdown(self):
        self.manager.apply(self.spec('a', 'full', managed=True))
        child = self.manager._active.decision
        self.assertIsNone(child.poll())
        self.manager.apply(self.spec('b', 'full', managed=True))
        self.assertIs(self.manager._active.decision, child)
        broken = self.spec('c', 'lite')
        broken['pools'].write_text('crash')
        with self.assertRaisesRegex(RuntimeError, '已恢复'):
            self.manager.apply(broken)
        self.assertIs(self.manager._active.decision, child)
        self.manager.apply(self.spec('d'))
        self.assertIsNotNone(child.poll())

    def test_dependency_and_decision_checks_precede_shutdown(self):
        expected = self.manager.apply(self.spec('a'))
        service = self.listener(self.decision)
        service.body = b'{"status":"unavailable"}'
        with self.assertRaises(RuntimeError):
            self.manager.apply(self.spec('b', 'full'))
        self.assertEqual(self.manager.health(), expected)
        (self.root / '.runtime/bin/switchyard-stage-policy').chmod(0o600)
        with self.assertRaises(RuntimeError):
            self.manager.apply(self.spec('c'))
        self.assertEqual(self.manager.health()['config_revision'], expected['config_revision'])
        self.assertFalse(self.manager.health()['ready'])

    def test_failed_native_and_model_preflight_leave_gateway_running(self):
        self.manager.apply(self.spec('a'))
        active = self.manager._active
        (self.root / 'not-installed').touch()
        with self.assertRaisesRegex(RuntimeError, '未安装'):
            self.manager.apply(self.spec('b', 'full', managed=True))
        self.assertIs(self.manager._active, active)
        (self.root / '.runtime/bin/switchyard-stage-policy').write_text('#!/bin/sh\nexit 2\n')
        with self.assertRaisesRegex(RuntimeError, '规则引擎'):
            self.manager.apply(self.spec('c'))
        self.assertIs(self.manager._active, active)

    def test_invalid_specs_never_start_children(self):
        spec = self.spec('a')
        with patch.object(supervisor.subprocess, 'Popen') as popen:
            for change in ({'revision': 'a'}, {'edition': 'debug'}, {'decision_endpoint': 'http://example.invalid:1234'},
                           {'managed_decision': 1}, {'env': {'PATH': 'TEST_ONLY_PRIVATE_VALUE'}},
                           {'env': {'SY_PROVIDER_000': 'a\x00b'}}, {'routes': self.root / 'service.py'}):
                with self.assertRaises(ValueError) as error:
                    self.manager.apply({**spec, **change})
                self.assertNotIn('TEST_ONLY_PRIVATE_VALUE', str(error.exception))
            popen.assert_not_called()


if __name__ == '__main__':
    unittest.main(verbosity=2)
