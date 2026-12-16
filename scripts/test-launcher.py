#!/usr/bin/env python3
"""Exercise copied entry points with stub builders and an inert console only."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
NOTICES = (
    'bin/install-agents.sh', 'bin/uninstall-agents.sh', 'bin/status.sh',
    'bin/logs.sh', 'bin/stop.sh', 'bin/restart.sh', 'bin/config-hints.sh',
    'scripts/init-secrets.sh',
)
BUILDERS = ('build-fidelity-backend', 'build-stage-policy', 'setup-decision-model')
LITE = [f'{name}|0|' for name in BUILDERS[:2]]
FULL = [*LITE, 'setup-decision-model|1|--personal-evaluation']


class Launcher(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.root = self.home / 'fresh checkout'
        tools = self.home / 'tools'
        tools.mkdir()
        for cmd in ('bash', 'dirname', 'cat'):
            (tools / cmd).symlink_to(shutil.which(cmd))
        (tools / 'python3').symlink_to(sys.executable)
        self.trace = self.home / 'calls'
        # No inherited login hooks, real HOME, browser, network helpers or build tools.
        self.env = {'HOME': str(self.home), 'PATH': str(tools), 'TRACE': str(self.trace)}
        for name in ('install.sh', 'start.sh', 'bin/start.sh', *NOTICES):
            dest = self.root / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / name, dest)
        (self.root / '.env').write_text('echo STALE_ENV >&2; exit 98\n')
        for name in BUILDERS:
            # Non-executable on purpose: installers must invoke these using Bash.
            (self.root / 'bin' / f'{name}.sh').write_text(
                'name=${0##*/}; name=${name%.sh}\n'
                'printf "%s|%s|%s\\n" "$name" "$#" "$*" >> "$TRACE"\n'
                '[[ ${FAIL_AT:-} != "$name" ]] || exit 17\n'
            )
        package = self.root / 'probability_router'
        package.mkdir()
        (package / '__init__.py').touch()
        (package / 'console.py').write_text(
            'import json, os, sys\n'
            'print(json.dumps([os.getpid(), os.getcwd(), os.umask(0o077), sys.orig_argv[1:]]))\n'
            'sys.exit(23)\n'
        )

    def invoke(self, entry, *args, code=0, calls=()):
        self.trace.write_text('')
        with subprocess.Popen([self.root / entry, *args], cwd=self.home, env=self.env,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              stdin=subprocess.DEVNULL, text=True) as child:
            try:
                output, _ = child.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.communicate()
                raise
        self.assertNotIn('STALE_ENV', output)
        self.assertEqual(child.returncode, code, output)
        self.assertEqual(self.trace.read_text().splitlines(), list(calls))
        return child.pid, output

    def test_install_modes(self):
        self.invoke('install.sh', calls=LITE)
        self.invoke('install.sh', '--lite', calls=LITE)
        self.invoke('install.sh', '--full', '--personal-evaluation', calls=FULL)
        self.invoke('install.sh', '--personal-evaluation', '--full', calls=FULL)
        self.invoke('install.sh', '--help')
        _, output = self.invoke('install.sh', '--web-only')
        self.assertIn('./start.sh --no-autostart', output)

    def test_reject_before_any_build(self):
        _, output = self.invoke('install.sh', '--full', code=2)
        self.assertIn('--personal-evaluation', output)
        self.assertIn('non-commercial', output)
        for args in [('--personal-evaluation',), ('--lite', '--personal-evaluation'),
                     ('--full', '--personal-evaluation', '--web-only'), ('--lite', '--lite'),
                     ('--web-only', '--lite'), ('--full', '--personal-evaluation', '--unknown')]:
            with self.subTest(args=args):
                self.invoke('install.sh', *args, code=2)

    def test_builder_failure_stops_install(self):
        for index, name in enumerate(BUILDERS):
            with self.subTest(builder=name):
                self.env['FAIL_AT'] = name
                self.invoke('install.sh', '--full', '--personal-evaluation',
                            code=17, calls=FULL[:index + 1])

    def test_python_preflight_failure(self):
        old = self.home / 'old'
        old.mkdir()
        python = old / 'python3'
        python.write_text('#!/bin/bash\nexit 1\n')
        python.chmod(0o700)
        self.env['PATH'] = str(old) + os.pathsep + self.env['PATH']
        for entry in ('install.sh', 'start.sh', 'bin/start.sh'):
            _, output = self.invoke(entry, code=1)
            self.assertIn('Python 3.11+', output)

    def test_foreground_exec_and_exact_arguments(self):
        self.env.update(PYTHONHOME=str(self.home), PYTHONSAFEPATH='1')
        opts = ['--port', '14010', '--gateway-port', '14000', '--backend-port',
                '14001', '--no-browser', '--no-autostart', 'literal * argument']
        for entry in ('start.sh', 'bin/start.sh'):
            for args in ([], opts):
                with self.subTest(entry=entry, args=args):
                    pid, output = self.invoke(entry, *args, code=23)
                    self.assertEqual(json.loads(output), [pid, str(self.root), 0o077,
                                     ['-B', '-m', 'probability_router.console', *args]])
        self.assertFalse((self.root / 'probability_router/__pycache__').exists())

    def test_legacy_commands_only_explain_migration(self):
        for entry in NOTICES:
            with self.subTest(entry=entry):
                _, output = self.invoke(entry, code=0 if entry == 'bin/config-hints.sh' else 2)
                self.assertIn('docs/upgrade.md', output)
        self.assertEqual((self.root / '.env').read_text(), 'echo STALE_ENV >&2; exit 98\n')
        self.assertFalse((self.root / '.runtime').exists())


if __name__ == '__main__':
    unittest.main(verbosity=2)
