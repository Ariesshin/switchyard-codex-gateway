#!/usr/bin/env python3
"""Read-only release check. Run from the repository root with Python 3.11+.

By default check tracked and non-ignored new files, the entire index, and all
reachable history. --worktree, --staged and --history can select any subset.
Exit 0: clean; 1: findings; 2: invalid request or incomplete check. Never
print input lines, link targets, identities, Git diagnostics or absolute paths.
"""

import os
import re
import stat
import subprocess
import sys

MAX_SIZE = 8 * 1024 * 1024
MAX_LINE = 64 * 1024
SOURCES = {'.py', '.sh', '.js', '.css', '.html', '.rs', '.toml', '.patch', '.md',
           '.txt', '.json', '.yml', '.yaml', '.plist'}
SPECIAL = {'.gitignore', '.gitattributes', '.editorconfig', 'Cargo.lock', 'LICENSE',
           'LICENSE-APACHE', 'LICENSE-MIT', 'Apache-2.0', 'NOTICE', 'COPYING'}
TEMPLATES = {'.env.example', 'cliproxyapi/config.yaml.example'}
PRIVATE_DIRS = {'.git', '.runtime', '.cache', '.config', '.ssh', '.aws', '.venv',
                'venv', 'target', 'node_modules', '__pycache__', 'runtime', 'log',
                'logs', 'backups', 'backup', 'sessions', 'transcripts', 'captures',
                'dumps', 'credentials', 'secrets', 'private', 'history', 'recordings',
                'traces', 'runs', 'snapshots', 'archives', 'exports', '.learnings'}
PRIVATE_FILE = re.compile(
    r'(?:^|[._-])(?:auth|credentials?|secrets?|cookies?|tokens?|local|private|bak\d*|backups?|old|'
    r'orig|save|swp|tmp|dumps?|recordings?|snapshots?|transcripts?|sessions?|traces?|journal|'
    r'logs?\d*|jsonl|ndjson|pid|db|sqlite\d*|pem|p12|pfx|keys?)(?:[._-]|$)')
PUBLIC_SOURCES = {
    'scripts/check-no-secrets.sh', 'scripts/init-secrets.sh', 'bin/route-log.sh', 'bin/logs.sh',
    'scripts/test-privacy-local.py', 'scripts/test-route-log.py',
    'scripts/test-advisor-log.py', 'scripts/test-advisor-transcript.py',
    'probability_router/route_log.py', 'probability_router/advisor_log.py',
    'probability_router/advisor_transcript.py', 'launchd/com.local.capable-shim.plist',
    'launchd/com.local.cliproxyapi.plist', 'launchd/com.local.switchyard.plist',
}

# Match actual credential shapes, not variable names or bare provider prefixes.
TOKEN = re.compile(
    r'(?:sk-[A-Za-z0-9_-]{16,}|(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}|'
    r'AIza[\w-]{24,}|(?:AKIA|ASIA)[0-9A-Z]{16}|gh[pousr]_[A-Za-z0-9]{20,}|'
    r'(?:github_pat_|glpat-|hf_|npm_|xox[baprs]-)[\w-]{16,}|'
    r'eyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]{8,}|-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----|'
    r'(?i:\b(?:bearer|basic)[ \t]+[a-z0-9_./+=~-]{12,})|'
    r'[a-zA-Z][a-zA-Z0-9+.-]{0,15}://[^\s/:@]{1,128}:[^\s/@]{1,256}@)', re.ASCII)
ASSIGNMENT = re.compile(
    r'''(?ix)(?<![\w])(?:[\w-]{1,50}[_-])?(?:api[_-]?key|access[_-]?key|'''
    r'''secret[_-]?key|client[_-]?secret|refresh[_-]?token|access[_-]?token|'''
    r'''auth[_-]?token|token|password|passwd|secret)\b["']?\s*[:=]\s*'''
    r'''(?:["']([^\s"'$<>]{8,})["']|([a-z0-9_+./=-]{12,})(?=\s*(?:[&,;#}"'\]]|$)))''')
PLACEHOLDER = re.compile(r'(?i)(?:redacted|\*+|changeme|replace[-_]me|your[-_](?:api[-_]key|token)|null|undefined)')
HOME = re.compile(r'(?i)(?:/(?:users|home|root|var/folders|volumes)/|[a-z]:[\\/]+users[\\/]+)[\w.-]+')
EMAIL = re.compile(r'[\w.%+\[\]-]{1,80}@(?:[\w-]+(?:\.[\w-]+)+)')
INTERNAL = re.compile(
    r'(?i)(?:\b[\w-]{1,63}\.(?:internal|corp|local|intra|intranet|lan|private)(?![\w.-])|'
    r'\b(?:intranet|corp|internal|sso|vpn)\.(?:[\w-]{1,63}\.)+[a-z]{2,63}\b|'
    r'\b(?:10\.\d{1,3}|192\.168|172\.(?:1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}\b)')
STAFF = re.compile(r'''(?i)\b(?:employee|staff)[_-]?(?:id|number|no)\b["']?\s*[:=]\s*["']?[a-z]*\d{4,}''')


def public_email(address):
    domain = address.lower().rpartition('@')[2]
    return (address.lower() == 'noreply@github.com' or domain in {
        'users.noreply.github.com', 'example.com', 'example.net', 'example.org'
    } or domain.endswith(('.test', '.invalid', '.example')))


def categories(line):
    if TOKEN.search(line) or any(not PLACEHOLDER.fullmatch(m[1] or m[2])
                                 for m in ASSIGNMENT.finditer(line)):
        yield 'credential'
    if HOME.search(line):
        yield 'local-path'
    if '@' in line and any(not public_email(m[0]) for m in EMAIL.finditer(line)):
        yield 'email'
    if INTERNAL.search(line):
        yield 'internal-network'
    if STAFF.search(line):
        yield 'staff-id'


def findings(data):
    if len(data) > MAX_SIZE:
        yield 0, 'oversized'
        return
    try:
        text = data.decode('utf-8')
    except UnicodeError:
        yield 0, 'binary'
        return
    if '\0' in text:
        yield 0, 'binary'
        return
    if text.startswith('version https://git-lfs.github.com/spec/v1'):
        yield 0, 'external-content'
        return
    for number, line in enumerate(text.splitlines(), 1):
        if len(line) > MAX_LINE:
            yield number, 'oversized-line'
            continue
        for kind in categories(line):
            yield number, kind


def path_issue(path):
    parts = path.lower().split('/')
    if (any(p in ('', '.', '..') for p in parts) or '\\' in path
            or not path.isprintable() or any(categories('/' + path))):
        return 'sensitive-or-unsafe-name'
    if path in TEMPLATES or path in PUBLIC_SOURCES:
        return None
    name = parts[-1]
    if any(p in PRIVATE_DIRS or p.startswith('.env') for p in parts):
        return 'private-path'
    if (name in {'config.yaml', 'config.yml', 'config.json', 'settings.json', 'auth.json',
                 'routing.json', 'history.json', 'requests.json', 'responses.json'}
            or PRIVATE_FILE.search(name)):
        return 'private-path'
    if path.split('/')[-1] not in SPECIAL and os.path.splitext(name)[1] not in SOURCES:
        return 'unsupported-file'
    return None


def report(scope, path, kind, line=0):
    # A filename can itself contain a token, address or CI command.
    if (not re.fullmatch(r'[a-zA-Z0-9_./ -]{1,240}', path)
            or any(categories('/' + path)) or kind == 'sensitive-or-unsafe-name'
            or re.search(r'[A-Za-z0-9]{32}', path)):
        path = '[path]'
    location = f'{path}:{line}' if line else path
    print(f'{scope}:{location}:{kind}')


def git(*args):
    # Use local objects only. No shell, optional locks, hooks, fsmonitor, user
    # config, replace refs, or credential prompts. Respect a temporary index.
    env = {k: os.environ[k] for k in ('PATH', 'GIT_INDEX_FILE') if k in os.environ}
    env.update(LC_ALL='C', GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
               GIT_NO_LAZY_FETCH='1', GIT_TERMINAL_PROMPT='0', GIT_GRAFT_FILE=os.devnull)
    return subprocess.run([
        'git', '--no-optional-locks', '--no-replace-objects', '-c', 'core.fsmonitor=false',
        '-c', 'core.hooksPath=' + os.devnull, '-c', 'core.excludesFile=' + os.devnull,
        '-c', 'protocol.allow=never', *args,
    ], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, check=True).stdout


def entries(raw):
    # Both ls-files --stage and ls-tree -r have three fields before the tab.
    for record in raw.split(b'\0'):
        if record:
            header, path = record.split(b'\t', 1)
            yield os.fsdecode(path), *header.decode('ascii').split()


def read_candidate(path):
    # Never resolve a link, even in a tracked directory replaced after checkout.
    parts = path.split('/')
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    parent = os.open('.', flags | os.O_DIRECTORY)
    try:
        for part in parts[:-1]:
            child = os.open(part, flags | os.O_DIRECTORY, dir_fd=parent)
            os.close(parent)
            parent = child
        before = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise ValueError
        fd = os.open(parts[-1], flags, dir_fd=parent)
        with os.fdopen(fd, 'rb') as source:
            after = os.fstat(fd)
            if not os.path.samestat(before, after) or after.st_nlink != 1:
                raise ValueError
            return source.read(MAX_SIZE + 1)
    finally:
        os.close(parent)


class Check:
    def __init__(self):
        self.failed = False
        self.seen = set()
        self.blobs = {}

    def flag(self, scope, path, kind, line=0):
        self.failed = True
        report(scope, path, kind, line)

    def worktree(self, index):
        tracked = {p for p, *_ in index}
        new = git('ls-files', '-z', '--others', '--exclude-standard').split(b'\0')
        for path in sorted(tracked | {os.fsdecode(p) for p in new if p}):
            issue = path_issue(path)
            if issue:
                self.flag('worktree', path, issue)
                continue
            try:
                data = read_candidate(path)
            except FileNotFoundError:
                if path not in tracked:  # An unstaged deletion is not a candidate.
                    self.flag('worktree', path, 'unreadable')
                continue
            except (OSError, ValueError):
                self.flag('worktree', path, 'unsafe-or-unreadable')
                continue
            for line, kind in findings(data):
                self.flag('worktree', path, kind, line)

    def snapshot(self, scope, path, mode, oid):
        key = scope, path, mode, oid
        if key in self.seen:
            return
        self.seen.add(key)
        issue = path_issue(path)
        if issue:
            self.flag(scope, path, issue)
        elif mode not in ('100644', '100755'):
            self.flag(scope, path, 'unsafe-mode')
        else:
            if oid not in self.blobs:
                if int(git('cat-file', '-s', oid)) > MAX_SIZE:
                    self.blobs[oid] = [(0, 'oversized')]
                else:
                    self.blobs[oid] = list(findings(git('cat-file', 'blob', oid)))
            for line, kind in self.blobs[oid]:
                self.flag(scope, path, kind, line)

    def metadata(self, oid, obj_type):
        if int(git('cat-file', '-s', oid)) > MAX_SIZE:
            self.flag('history', obj_type, 'oversized')
            return
        data = git('cat-file', obj_type, oid)
        headers, _, message = data.partition(b'\n\n')
        for header in headers.splitlines():
            label, _, value = header.partition(b' ')
            if label not in (b'author', b'committer', b'tagger', b'tag'):
                continue
            field = label.decode('ascii')
            if label != b'tag':
                address = re.search(rb'<([^<>]+)>\s+\d+\s+[+-]\d{4}$', value)
                if not address or not public_email(address[1].decode('utf-8')):
                    self.flag('history', field, 'email')
                    continue
            for line, kind in findings(value):
                self.flag('history', field, kind, line)
        for line, kind in findings(message):
            self.flag('history', obj_type + '-message', kind, line)
        if obj_type == 'tag':
            target = dict(line.split(b' ', 1) for line in headers.splitlines()[:2])
            if target[b'type'] == b'tag':
                self.metadata(target[b'object'].decode('ascii'), 'tag')
            elif target[b'type'] != b'commit':
                self.flag('history', 'tag', 'non-commit-reference')

    def history(self):
        if git('rev-parse', '--is-shallow-repository').strip() != b'false':
            raise ValueError
        refs = git('for-each-ref', '--format=%(objectname) %(objecttype) %(refname)')
        for ref in refs.splitlines():
            oid, kind, name = ref.split(b' ', 2)
            for line, issue in findings(name):
                self.flag('history', 'reference', issue, line)
            if kind == b'tag':
                self.metadata(oid.decode('ascii'), 'tag')
            elif kind != b'commit':
                self.flag('history', 'reference', 'non-commit-reference')
        for oid in git('rev-list', '--all').decode('ascii').splitlines():
            self.metadata(oid, 'commit')
            tree = git('ls-tree', '-rz', '--full-tree', oid)
            for path, mode, _kind, blob in entries(tree):
                self.snapshot('history', path, mode, blob)


def main(args):
    options = {'--worktree', '--staged', '--history'}
    if args == ['--help']:
        print(__doc__)
        return 0
    if not set(args) <= options:
        report('repository', '.', 'invalid-options')
        return 2
    scopes = set(args) or options
    check = Check()
    try:
        if git('rev-parse', '--show-prefix').strip():
            raise ValueError
        if scopes & {'--worktree', '--staged'}:
            index = list(entries(git('ls-files', '-z', '--stage')))
            if '--worktree' in scopes:
                check.worktree(index)
            if '--staged' in scopes:
                for path, mode, oid, stage in index:
                    if stage != '0':
                        check.flag('staged', path, 'unmerged')
                    else:
                        check.snapshot('staged', path, mode, oid)
        if '--history' in scopes:
            check.history()
    except (OSError, ValueError, KeyError, RecursionError, subprocess.SubprocessError):
        report('repository', '.', 'incomplete-check')
        return 2
    return int(check.failed)


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
