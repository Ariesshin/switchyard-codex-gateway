#!/usr/bin/env python3
"""Offline release guard regressions. All Git writes go to disposable fixtures."""

import contextlib
import io
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().with_name('check-release.py')
GUARD = runpy.run_path(str(SCRIPT))
MARKER = 'Q9' * 16
SYNTHETIC = 'sk-' + MARKER
IDENTITY = 'Fixture <fixture@example.org> 1700000000 +0000'


class PolicyTests(unittest.TestCase):
    def test_common_shapes(self):
        for prefix in ('sk-', 'sk-ant-', 'ghp_', 'github_pat_', 'AIza', 'AKIA',
                       'xoxb-', 'glpat-', 'hf_', 'Bearer ', 'Basic ', 'api_key=',
                       'client_secret: ', '"refresh_token": "', 'export APP_TOKEN='):
            value = prefix + MARKER + ('"' if prefix.endswith('"') else '')
            self.assertTrue('credential' in GUARD['categories'](value), prefix)
        for value in ('-----BEGIN ' + 'PRIVATE KEY-----', 'https://x:' + MARKER + '@example.org',
                      'eyJ' + MARKER + '.' + MARKER + '.' + MARKER):
            self.assertTrue('credential' in GUARD['categories'](value))

    def test_private_identifiers(self):
        cases = {
            'email': ['fixture@' + 'domain.dev'],
            'local-path': ['/' + 'Users/fixture', '/' + 'home/fixture', 'C:' + '\\Users\\fixture'],
            'internal-network': ['svc.' + 'internal', 'host.' + 'lan', 'vpn.' + 'domain.dev',
                                 '10.' + '1.2.3', '192.' + '168.1.2', '172.' + '16.1.2'],
            'staff-id': ['employee_id=' + '12345'],
        }
        for kind, values in cases.items():
            for value in values:
                self.assertTrue(kind in GUARD['categories'](value), kind)

    def test_narrow_placeholders_not_line_or_directory_exemptions(self):
        allowed = ['api_key="${API_KEY}"', 'APP_TOKEN=replace-me', '127.0.0.1',
                   'user@example.com', 'user@example.net', 'user@example.org',
                   'fixture@mail.test', 'fixture@unit.example', 'unit@invalid.invalid',
                   'noreply@github.com', '1+fixture@users.noreply.github.com',
                   'checksum = "' + 'a' * 64 + '"', 'commit = "' + 'b' * 40 + '"']
        for value in allowed:
            self.assertFalse(list(GUARD['categories'](value)))
            self.assertTrue('credential' in GUARD['categories'](value + ' ' + SYNTHETIC))
        self.assertTrue('email' in GUARD['categories']('x@example.org.' + 'dev'))

    def test_unscannable_data_blocks_release(self):
        for content in (b'\0', b'\xff', b'x' * (GUARD['MAX_LINE'] + 1),
                        b'x' * (GUARD['MAX_SIZE'] + 1),
                        b'version https://git-lfs.github.com/spec/v1\n'):
            self.assertTrue(list(GUARD['findings'](content)))

    def test_bad_paths_never_opened(self):
        names = ['.env', 'local/.env.development', 'logs/test.txt', '.runtime/test.json',
                 'credentials.json', 'auth.json', 'private/keys.txt', 'file.bak.md',
                 'data.sqlite', 'record.jsonl', 'backup/config.md', 'config.yaml',
                 'data.log.1', 'capture.bin', 'x\nname.md', '../file.py', 'path\\file.py']
        check = GUARD['Check']()
        with patch.dict(check.worktree.__globals__, git=lambda *args: b'',
                        read_candidate=self.fail), contextlib.redirect_stdout(io.StringIO()):
            check.worktree([(name,) for name in names])
        self.assertTrue(check.failed)
        for name in names:
            self.assertIsNotNone(GUARD['path_issue'](name))
        for name in ('native/Cargo.lock', 'native/LICENSE', 'native/NOTICE', 'native/Apache-2.0',
                     'examples/config.toml', 'docs/guide.md', 'patches/change.patch',
                     'scripts/check-no-secrets.sh', 'scripts/test-release-check.py'):
            self.assertIsNone(GUARD['path_issue'](name))


class RepositoryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='release-fixture-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.env = dict(PATH=os.environ['PATH'], HOME=str(self.root), LC_ALL='C',
                        GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_TERMINAL_PROMPT='0')
        self.git('init', '--quiet', '--template=', '--initial-branch=fixture')

    def git(self, *args, data=b''):
        result = subprocess.run(['git', '-c', 'core.hooksPath=' + os.devnull, *args],
                                cwd=self.root, env=self.env, input=data, capture_output=True)
        self.assertEqual(result.returncode, 0, 'fixture creation failed')
        return result.stdout.decode().strip()

    def stage(self, path, data, mode='100644'):
        oid = self.git('hash-object', '-w', '--stdin', data=data.encode())
        record = f'{mode} {oid}\t{path}\0'.encode()
        self.git('update-index', '-z', '--index-info', data=record)

    def save_tree(self, message='fixture', parent=None, identity=IDENTITY):
        lines = ['tree ' + self.git('write-tree')]
        if parent:
            lines.append('parent ' + parent)
        lines.extend(['author ' + identity, 'committer ' + identity, '', message, ''])
        oid = self.git('hash-object', '-w', '-t', 'commit', '--stdin', data='\n'.join(lines).encode())
        self.git('update-ref', 'refs/heads/fixture', oid)
        return oid

    def scan(self, *args, status=1, shell=False):
        command = (['bash', 'scripts/check-no-secrets.sh'] if shell else
                   [sys.executable, '-I', '-B', '-S', str(SCRIPT)])
        result = subprocess.run([*command, *args], cwd=self.root, env=self.env,
                                timeout=20, capture_output=True)
        self.assertEqual(result.returncode, status)
        self.assertFalse(result.stderr, 'unexpected stderr')
        output = result.stdout.decode('ascii')
        for forbidden in (MARKER, '@', str(self.root), '::', '\x1b'):
            self.assertTrue(forbidden not in output, 'unsafe diagnostic')
        if status == 0:
            self.assertFalse(output)
        return output

    def test_empty_and_ignored(self):
        self.scan(status=0)
        (self.root / '.gitignore').write_text('local-only/\n')
        (self.root / 'local-only').mkdir()
        (self.root / 'local-only' / 'data.txt').write_text(SYNTHETIC)
        self.scan(status=0)
        self.stage('local-only/data.txt', SYNTHETIC)
        self.assertIn('staged:local-only/data.txt:1:credential', self.scan('--staged'))

    def test_untracked_and_odd_names_are_safe(self):
        for name in ('docs guide.md', '--argument.md', 'x\n::error::.md', SYNTHETIC + '.md'):
            (self.root / name).write_text(SYNTHETIC)
        output = self.scan('--worktree')
        self.assertIn('worktree:docs guide.md:1:credential', output)
        self.assertIn('worktree:--argument.md:1:credential', output)
        self.assertEqual(output.count('sensitive-or-unsafe-name'), 2)

    def test_index_is_independent_of_disk_and_uses_the_supplied_index(self):
        self.env['GIT_INDEX_FILE'] = str(self.root / '.git' / 'temporary-index')
        self.stage('scripts/test-example.py', SYNTHETIC)
        (self.root / 'scripts').mkdir()
        (self.root / 'scripts/test-example.py').write_text('clean')
        index = Path(self.env['GIT_INDEX_FILE'])
        before = index.read_bytes(), index.stat().st_mtime_ns
        self.scan('--worktree', status=0)
        self.assertIn('staged:scripts/test-example.py:1:credential', self.scan())
        self.assertTrue(before == (index.read_bytes(), index.stat().st_mtime_ns))
        del self.env['GIT_INDEX_FILE']
        self.scan('--staged', status=0)

    def test_symlink_parent_hardlink_and_gitlink_are_not_followed(self):
        (self.root / '.gitignore').write_text('hidden/\n')
        target = self.root / 'hidden'
        target.mkdir()
        (target / 'data.md').write_text(SYNTHETIC)
        (self.root / 'docs').symlink_to('hidden', target_is_directory=True)
        (self.root / 'link.md').symlink_to('hidden/data.md')
        os.link(target / 'data.md', self.root / 'hard.md')
        self.stage('docs/data.md', 'clean')
        self.stage('link.md', 'hidden/data.md', '120000')
        self.stage('module.py', 'gitlink fixture', '160000')
        output = self.scan()
        self.assertNotIn('credential', output)
        for name in ('docs/data.md', 'link.md', 'hard.md'):
            self.assertIn(f'worktree:{name}:unsafe-or-unreadable', output)
        self.assertEqual(output.count('unsafe-mode'), 2)

    def test_reachable_deleted_paths_messages_tags_and_identities(self):
        self.stage('gone.txt', SYNTHETIC)
        self.stage('logs/removed.txt', 'not inspected')
        self.stage('link.md', '../outside', '120000')
        fixture = IDENTITY.replace('example.org', 'domain.' + 'dev')
        first = self.save_tree(SYNTHETIC, identity=fixture)
        self.git('read-tree', '--empty')
        self.save_tree(parent=first)
        tag = f'object {first}\ntype commit\ntag release\ntagger {IDENTITY}\n\n{SYNTHETIC}\n'
        oid = self.git('hash-object', '-w', '-t', 'tag', '--stdin', data=tag.encode())
        self.git('update-ref', 'refs/tags/release', oid)
        self.scan('--worktree', '--staged', status=0)
        output = self.scan('--history')
        for item in ('gone.txt:1:credential', 'logs/removed.txt:private-path', 'link.md:unsafe-mode',
                     'author:email', 'committer:email', 'commit-message:1:credential',
                     'tag-message:1:credential'):
            self.assertIn('history:' + item, output)

    def test_clean_wrapper_and_fail_closed(self):
        (self.root / 'scripts').mkdir()
        for name in ('check-release.py', 'check-no-secrets.sh'):
            shutil.copyfile(SCRIPT.with_name(name), self.root / 'scripts' / name)
        self.stage('docs/guide.md', 'example')
        oid = self.save_tree()
        self.scan(status=0, shell=True)
        self.assertIn('invalid-options', self.scan(SYNTHETIC, status=2, shell=True))
        (self.root / '.git/shallow').write_text(oid + '\n')
        self.assertIn('incomplete-check', self.scan('--history', status=2))
        self.env['GIT_INDEX_FILE'] = str(self.root / 'scripts' / SCRIPT.name)
        self.assertIn('incomplete-check', self.scan('--staged', status=2))


if __name__ == '__main__':
    unittest.main()
