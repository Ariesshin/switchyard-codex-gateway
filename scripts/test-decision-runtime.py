#!/usr/bin/env python3
"""Standard-library tests: fake installer, miniature snapshot, no server or MLX."""
from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from decision_runtime import __main__ as runtime, download, settings


class EntryPoints(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / 'copy with spaces'
        self.bin = self.root / 'bin'
        self.bin.mkdir(parents=True)
        for name in ('setup-decision-model.sh', 'run-decision-model.sh'):
            shutil.copyfile(ROOT / 'bin' / name, self.bin / name)
        self.executable(self.bin / 'uname', 'if [ "$1" = -s ]; then echo "$PLATFORM"; else echo arm64; fi')
        # A test must never create a real venv, install packages, or run a model.
        self.executable(self.bin / 'python3', 'exit 91')
        self.executable(self.bin / 'git', 'exit 92')

    @staticmethod
    def executable(path, body):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('#!/bin/sh\n' + body + '\n', encoding='utf-8')
        path.chmod(0o700)

    def script(self, command, *args, platform='Darwin'):
        return subprocess.run(['/bin/bash', self.bin / f'{command}-decision-model.sh', *args],
                              env={'PATH': f'{self.bin}:/usr/bin:/bin', 'PLATFORM': platform,
                                   'HOME': str(self.root), 'UNRELATED': 'sentinel'},
                              cwd=self.root.parent, capture_output=True, text=True, timeout=5)

    def test_setup_and_downloader_both_require_exact_opt_in(self):
        for args in ([], ['--personal'], ['--personal-evaluation', '--extra']):
            result = self.script('setup', *args)
            self.assertEqual(result.returncode, 2)
            self.assertIn('CC BY-NC 4.0', result.stderr)
            with self.assertRaisesRegex(SystemExit, 'CC BY-NC 4.0'):
                download.main(args)
        self.assertFalse((self.root / '.runtime').exists())

    def test_no_install_or_start_on_unsupported_hosts(self):
        for command, arg in (('setup', '--personal-evaluation'), ('run', '--check')):
            result = self.script(command, arg, platform='Linux')
            self.assertEqual(result.returncode, 1)
            self.assertIn('external loopback System One', result.stderr)
        self.assertFalse((self.root / '.runtime').exists())
        with patch.object(sys, 'platform', 'darwin'), patch.object(settings.platform, 'machine', return_value='x86_64'):
            with self.assertRaisesRegex(SystemExit, 'Apple Silicon'):
                settings.require_host()

    def test_installer_forwards_consent_and_only_runs_a_probe(self):
        model = settings.load_settings()['model']
        engine = f"startlux-decide @ git+{model['engine_repository']}@{model['engine_revision']}"
        self.executable(self.bin / 'python3',
                        'if [ "$1" = -EsB ]; then printf "%s\\n" "' + engine + '"; fi')
        self.executable(self.root / '.runtime/startlux-venv/bin/python',
                        'test "$HOME" = "$PWD/.runtime" && test -z "$UNRELATED" || exit 94\n'
                        'printf "%s\\n" "$*" >> "$PWD/steps"')
        result = self.script('setup', '--personal-evaluation')
        self.assertEqual(result.returncode, 0, result.stderr)
        steps = (self.root / 'steps').read_text(encoding='utf-8').splitlines()
        self.assertTrue(any(line.endswith('install -r requirements-decision.txt') for line in steps))
        self.assertTrue(any(line.endswith(engine) for line in steps))
        self.assertTrue(steps[-3].endswith(' check'))
        self.assertEqual(steps[-2:], ['-EsB -m decision_runtime.download --personal-evaluation',
                                     '-EsB -m decision_runtime --check-installed'])

    def test_supervisor_contract_is_foreground_offline_and_port_only(self):
        self.assertNotEqual(self.script('run', '--check').returncode, 0)
        self.executable(self.root / '.runtime/startlux-venv/bin/python',
                        'test "$HF_HUB_OFFLINE:$TRANSFORMERS_OFFLINE:$UNRELATED" = 1:1: || exit 93\n'
                        'test "$HOME" = "$PWD/.runtime" || exit 94\n'
                        'printf "%s\\n" "$@"')
        for args, expected in (([], ['--port', '8321']), (['9021'], ['--port', '9021']),
                               (['--check'], ['--check-installed'])):
            result = self.script('run', *args)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.splitlines(), ['-EsB', '-m', 'decision_runtime', *expected])
        for args in ([''], ['0'], ['1023'], ['65536'], ['8321+1'], ['--host'], ['8321', 'extra']):
            self.assertEqual(self.script('run', *args).returncode, 2)


class Runtime(unittest.TestCase):
    def test_configuration_and_bounds(self):
        config = settings.load_settings()
        self.assertEqual(config['model']['license'], 'CC-BY-NC-4.0')
        self.assertEqual(config['model']['engine_license'], 'Apache-2.0')
        self.assertEqual(config['server']['port'], 8321)
        self.assertNotIn('evaluation', config)
        serving = runtime.serve_args(settings.load_settings(port=9001), Path('model'))
        self.assertIn('--host 127.0.0.1 --port 9001', ' '.join(serving))
        self.assertNotIn('--request-log', serving)
        self.assertNotIn('--no-images', serving)
        config['memory']['text_only'] = True
        self.assertIn('--no-images', runtime.serve_args(config, Path('model')))
        for port in (True, 1023, 65536):
            with self.assertRaises(ValueError):
                settings.load_settings(port=port)
        original = (ROOT / 'decision-model.toml').read_text(encoding='utf-8')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'test.toml'
            for old, new in (('127.0.0.1', 'localhost'), ('max_inflight = 1', 'max_inflight = true'),
                             ('max_images = 2', 'max_images = 3'), ('cache_mib = 64', 'cache_mib = -1'),
                             ('CC-BY-NC-4.0', 'other'), (config['model']['revision'], 'main'),
                             (config['model']['folder'], '../outside'), ('github.com', 'example.invalid')):
                path.write_text(original.replace(old, new), encoding='utf-8')
                with self.subTest(setting=old), self.assertRaises(ValueError):
                    settings.load_settings(path)

    def test_engine_commit_and_dependencies_are_checked(self):
        model = settings.load_settings()['model']
        origin = {'url': model['engine_repository'], 'vcs_info': {'vcs': 'git', 'commit_id': model['engine_revision']}}
        dist = SimpleNamespace(version=model['engine_version'], read_text=lambda _: json.dumps(origin))
        pins = dict(line.split('==') for line in (ROOT / 'requirements-decision.txt').read_text().splitlines()
                    if line and not line.startswith('#'))
        with (patch.object(settings, 'require_venv'), patch.object(settings.os, 'access', return_value=True),
              patch.object(settings.metadata, 'distribution', return_value=dist),
              patch.object(settings.metadata, 'version', side_effect=pins.__getitem__)):
            settings.verify_engine(model)
            pins['mlx'] = 'other'
            with self.assertRaisesRegex(ValueError, 'mlx=='):
                settings.verify_engine(model)
            origin['vcs_info']['commit_id'] = 'other'
            with self.assertRaisesRegex(ValueError, 'pinned public Git'):
                settings.verify_engine(model)

    def test_request_bounds(self):
        body = {'state': {'text': 'example'}, 'questions': {'tier': {'type': 'choice'}}}
        runtime.validate_request(body, 2)
        for bad in (None, {}, {**body, 'questions': dict.fromkeys('abcd')},
                    {**body, 'state': '文' * 22000}, {**body, 'images': ['x', 'y', 'z']}):
            with self.assertRaises(ValueError):
                runtime.validate_request(bad, 2)
        with self.assertRaises(ValueError):
            runtime.validate_request({**body, 'images': ['x']}, 0)

    def test_installation_probe_never_loads_inference(self):
        with (patch.object(runtime, 'require_host'), patch.object(runtime, 'require_consent') as consent,
              patch.object(runtime, 'verify_engine') as engine, patch.object(runtime, 'verify_model') as verify,
              patch.object(runtime, 'install_bounded_backend', side_effect=AssertionError('unexpected load')),
              redirect_stdout(io.StringIO()) as output):
            runtime.main(['--check-installed'])
            self.assertTrue(json.loads(output.getvalue())['personal_evaluation'])
            consent.assert_called_once()
            engine.assert_called_once()
            self.assertFalse(verify.call_args.kwargs['full'])
            verify.side_effect = ValueError('bad digest')
            with self.assertRaisesRegex(SystemExit, 'bad digest'):
                runtime.main([])
            self.assertTrue(verify.call_args.kwargs['full'])

    def test_anonymous_pinned_download_and_consent_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            marker = root / '.runtime/receipt.json'
            config = settings.load_settings()
            model = config['model']
            model.update(weight_bytes=3, weight_sha256=hashlib.sha256(b'abc').hexdigest(),
                         metadata_sha256={'decision_config.json': hashlib.sha256(b'{}').hexdigest()})
            folder = root / model['folder']
            weight = folder / model['weight_file']

            def fake_snapshot(repo, **kwargs):
                self.assertEqual(repo, model['repository'])
                self.assertEqual(kwargs['revision'], model['revision'])
                self.assertEqual(kwargs['endpoint'], 'https://huggingface.co')
                self.assertIs(kwargs['token'], False)
                self.assertEqual(set(kwargs['allow_patterns']), {'decision_config.json', 'model.safetensors'})
                self.assertEqual(kwargs['local_dir'], str(folder))
                self.assertNotIn('HF_TOKEN', os.environ)
                if not weight.exists():
                    weight.write_bytes(b'bad')
                (folder / 'decision_config.json').write_bytes(b'{}')

            hub = SimpleNamespace(snapshot_download=Mock(side_effect=fake_snapshot))
            with (patch.object(settings, 'ROOT', root), patch.object(settings, 'RECEIPT', marker),
                  patch.object(download, 'RECEIPT', marker), patch.object(download, 'require_host'),
                  patch.object(download, 'verify_engine'), patch.object(download, 'load_settings', return_value=config),
                  patch.object(shutil, 'disk_usage', return_value=SimpleNamespace(free=6 * 1024**3)),
                  patch.dict(sys.modules, {'huggingface_hub': hub}), patch.object(os, 'environ', {'HF_TOKEN': 'unused'}),
                  redirect_stdout(io.StringIO())):
                with self.assertRaisesRegex(ValueError, 'SHA-256'):
                    download.main(['--personal-evaluation'])
                self.assertFalse(marker.exists())
                with self.assertRaises(ValueError):
                    settings.require_consent(model)
                weight.write_bytes(b'abc')
                download.main(['--personal-evaluation'])
                settings.require_consent(model)
                self.assertEqual(marker.stat().st_mode & 0o077, 0)
                self.assertEqual(json.loads(marker.read_text())['license'], 'CC-BY-NC-4.0')
                with self.assertRaises(ValueError):
                    settings.require_consent({**model, 'revision': 'different'})
                marker.write_text('{}')
                with self.assertRaises(ValueError):
                    settings.require_consent(model)
                (folder / 'decision_config.json').write_bytes(b'[]')
                with self.assertRaisesRegex(ValueError, 'SHA-256'):
                    settings.verify_model(model, full=False)
                (folder / 'extra.safetensors').write_bytes(b'')
                with self.assertRaisesRegex(ValueError, 'Unexpected file'):
                    settings.verify_model(model, full=True)


if __name__ == '__main__':
    unittest.main(verbosity=2)
