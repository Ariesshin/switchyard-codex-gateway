"""Local pseudonym mapping. Only keyed digests, never source values, reach disk."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
import unicodedata
import uuid


class PrivacyError(Exception):
    """A safe, static error code; deliberately never includes source/HTTP text."""
    def __init__(self, code):
        self.code = code
        super().__init__(code)


ENTITY_TYPES = frozenset({'PERSON', 'ORG', 'LOCATION', 'EMAIL', 'PHONE', 'SECRET', 'IDENTIFIER'})


def _category(value):
    if not isinstance(value, str) or value not in ENTITY_TYPES:
        raise PrivacyError('privacy_invalid_entity_type')
    return value


def _space(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', value):
        raise PrivacyError('privacy_invalid_space')
    return value


def _normalized(category, value):
    if not isinstance(value, str) or not value or len(value) > 100000:
        raise PrivacyError('privacy_invalid_entity')
    value = unicodedata.normalize('NFKC', value).strip()
    if not value:
        raise PrivacyError('privacy_invalid_entity')
    if category == 'PHONE':
        return re.sub(r'[^0-9+]', '', value)
    if category in ('EMAIL', 'PERSON', 'ORG', 'LOCATION'):
        return ' '.join(value.casefold().split())
    return value


class _BudgetConnection(sqlite3.Connection):
    """Refresh lock budgets before every statement, not once per connection."""
    budget = None

    def begin_mapping(self):
        # SQLite's default busy handler counts requested sleep intervals, not
        # elapsed time. A delayed wakeup must consume the *same* lock budget.
        # Only retry setup statements, never a write or an in-flight transaction.
        expires = time.monotonic() + 5.0  # independent cap for callers with no deadline
        super().execute('PRAGMA busy_timeout=0')
        for statement in ('PRAGMA foreign_keys=ON', 'PRAGMA journal_mode=DELETE',
                          'PRAGMA synchronous=FULL', 'BEGIN IMMEDIATE'):
            while True:
                self.budget()
                if time.monotonic() >= expires:
                    raise PrivacyError('privacy_store_unavailable')
                try:
                    super().execute(statement)
                    break
                except sqlite3.OperationalError as error:
                    if (getattr(error, 'sqlite_errorcode', 0) & 0xff) != sqlite3.SQLITE_BUSY:
                        raise
                    remaining = min(self.budget(), expires - time.monotonic())
                    if remaining > 0:
                        time.sleep(min(.005, remaining))
        self.budget()

    def _prepare(self):
        remaining = self.budget()
        # Round up a millisecond so a lock timeout cannot precede our deadline
        # solely because SQLite's busy_timeout is integer-valued.
        super().execute('PRAGMA busy_timeout=%d' % max(1, math.ceil(min(5.0, remaining) * 1000)))

    def execute(self, *args, **kwargs):
        self._prepare()
        return super().execute(*args, **kwargs)

    def executemany(self, *args, **kwargs):
        self._prepare()
        return super().executemany(*args, **kwargs)

    def executescript(self, *args, **kwargs):
        self._prepare()
        return super().executescript(*args, **kwargs)

    def commit(self):
        self._prepare()
        return super().commit()


class MappingStore:
    """MappingStore(repository_root, deadline=None); uses .runtime/privacy only.

    deadline, when supplied, is one absolute monotonic budget for initialization
    and every later operation. No blocking flock; SQLite lock waits consume only
    remaining time. Without a deadline lock acquisition is bounded to 5 seconds.

    get_token(space, type, original) -> str
    map_entities(space, [{type, text}, ...]) -> list[str] (one transaction)
    alias(space, type, values) -> str; conflicting existing aliases fail closed.
    reset_space(space) -> new opaque version (does not reuse old token numbers).
    mapping_stats(space=None) -> counts/versions only, no keyed digests or values.
    """
    def __init__(self, root, deadline=None):
        if deadline is not None and (type(deadline) not in (int, float) or not math.isfinite(deadline)):
            raise PrivacyError('privacy_invalid_deadline')
        self.deadline = deadline
        self._remaining()
        try:
            self.root = Path(root).absolute()
            if self.root.resolve(strict=True) != self.root:
                raise PrivacyError('privacy_unsafe_store')
            self._directory(self.root, private=False)
            runtime = self.root / '.runtime'
            self._directory(runtime, private=False, create=True)
            self.directory = runtime / 'privacy'
            self._directory(self.directory, private=True, create=True)
            self.db_path = self.directory / 'mappings.sqlite3'
            self.key_path = self.directory / 'hmac.key'
            lock_path = self.directory / 'store.lock'
            fd = self._open_private(lock_path, os.O_RDWR | os.O_CREAT)
            try:
                self._acquire_lock(fd)
                self._remaining()
                self._initializing = True
                try:
                    self._initialize()
                finally:
                    self._initializing = False
            finally:
                os.close(fd)
        except PrivacyError:
            raise
        except Exception:
            raise PrivacyError('privacy_store_unavailable') from None

    def _acquire_lock(self, fd):
        expires = min(self.deadline, time.monotonic() + 5) if self.deadline is not None else time.monotonic() + 5
        while True:
            self._remaining()
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                remaining = expires - time.monotonic()
                if remaining <= 0:
                    self._remaining()
                    raise PrivacyError('privacy_store_unavailable')
                time.sleep(min(0.005, remaining))

    def _remaining(self):
        if self.deadline is None:
            return 5.0
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise PrivacyError('privacy_deadline_exceeded')
        return remaining

    @staticmethod
    def _directory(path, private, create=False):
        if create:
            try:
                path.mkdir(mode=0o700)
            except FileExistsError:
                pass
        info = path.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & (0o077 if private else 0o022)):
            raise PrivacyError('privacy_unsafe_store')

    @staticmethod
    def _check_file(path):
        try:
            info = path.lstat()
        except FileNotFoundError:
            return None
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise PrivacyError('privacy_unsafe_store')
        return info

    @classmethod
    def _open_private(cls, path, flags):
        before = cls._check_file(path)
        fd = os.open(path, flags | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        try:
            opened = os.fstat(fd)
            after = cls._check_file(path)
            if (after is None or (opened.st_dev, opened.st_ino) != (after.st_dev, after.st_ino)
                    or (before is not None and (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino))):
                raise PrivacyError('privacy_unsafe_store')
        except Exception:
            os.close(fd)
            raise
        return fd

    def _initialize(self):
        self._remaining()
        existed = self._check_file(self.db_path) is not None
        key_exists = self._check_file(self.key_path) is not None
        if existed and not key_exists:
            raise PrivacyError('privacy_store_key_missing')
        if not key_exists:
            fd = self._open_private(self.key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
            try:
                key = os.urandom(32)
                if os.write(fd, key) != len(key):
                    raise PrivacyError('privacy_store_unavailable')
                os.fsync(fd)
            finally:
                os.close(fd)
        fd = self._open_private(self.key_path, os.O_RDONLY)
        try:
            self._key = os.read(fd, 33)
        finally:
            os.close(fd)
        if len(self._key) != 32:
            raise PrivacyError('privacy_store_key_invalid')
        if not existed:
            fd = self._open_private(self.db_path, os.O_RDWR | os.O_CREAT | os.O_EXCL)
            os.close(fd)
        with self._connection() as conn:
            if existed:
                if conn.execute('PRAGMA quick_check').fetchone() != ('ok',):
                    raise PrivacyError('privacy_store_corrupt')
                rows = dict(conn.execute('SELECT name, value FROM metadata'))
                if rows != {'schema': '1', 'key_id': hmac.new(self._key, b'privacy-store-key-id', hashlib.sha256).hexdigest()}:
                    raise PrivacyError('privacy_store_key_invalid')
            else:
                conn.executescript('''
                    CREATE TABLE metadata(name TEXT PRIMARY KEY, value TEXT NOT NULL);
                    CREATE TABLE spaces(space TEXT PRIMARY KEY, version TEXT NOT NULL);
                    CREATE TABLE counters(space TEXT, category TEXT, number INTEGER NOT NULL,
                        PRIMARY KEY(space, category));
                    CREATE TABLE tokens(id TEXT PRIMARY KEY, space TEXT NOT NULL,
                        category TEXT NOT NULL, token TEXT NOT NULL, version TEXT NOT NULL,
                        created REAL NOT NULL, UNIQUE(space, category, token));
                    CREATE TABLE mappings(digest TEXT PRIMARY KEY, space TEXT NOT NULL,
                        category TEXT NOT NULL, token_id TEXT NOT NULL REFERENCES tokens(id),
                        version TEXT NOT NULL, created REAL NOT NULL);
                ''')
                conn.executemany('INSERT INTO metadata VALUES (?, ?)', [
                    ('schema', '1'), ('key_id', hmac.new(self._key, b'privacy-store-key-id', hashlib.sha256).hexdigest())])

    @contextmanager
    def _connection(self):
        conn = None
        lock_fd = None
        try:
            self._remaining()
            if not getattr(self, '_initializing', False):
                lock_fd = self._open_private(self.directory / 'store.lock', os.O_RDWR)
                self._acquire_lock(lock_fd)
            if self.root.resolve(strict=True) != self.root:
                raise PrivacyError('privacy_unsafe_store')
            self._directory(self.root, private=False)
            self._directory(self.root / '.runtime', private=False)
            self._directory(self.directory, private=True)
            for name in ('mappings.sqlite3', 'mappings.sqlite3-journal', 'mappings.sqlite3-wal', 'mappings.sqlite3-shm', 'hmac.key'):
                self._check_file(self.directory / name)
            if self._check_file(self.db_path) is None:
                raise PrivacyError('privacy_store_unavailable')
            if self._check_file(self.key_path) is None:
                raise PrivacyError('privacy_store_key_missing')
            fd = self._open_private(self.key_path, os.O_RDONLY)
            try:
                if not hmac.compare_digest(os.read(fd, 33), self._key):
                    raise PrivacyError('privacy_store_key_invalid')
            finally:
                os.close(fd)
            conn = sqlite3.connect(str(self.db_path), timeout=0,
                                   isolation_level=None, factory=_BudgetConnection)
            conn.budget = self._remaining
            conn.set_progress_handler(lambda: int(self.deadline is not None and time.monotonic() >= self.deadline), 100)
            conn.begin_mapping()
            yield conn
            self._remaining()
            conn.commit()
            self._remaining()
        except PrivacyError:
            if conn is not None:
                conn.rollback()
            raise
        except Exception:
            if conn is not None:
                conn.rollback()
            self._remaining()
            raise PrivacyError('privacy_store_unavailable') from None
        finally:
            if conn is not None:
                conn.close()
            if lock_fd is not None:
                os.close(lock_fd)

    @staticmethod
    def _version(conn, space):
        conn.execute('INSERT OR IGNORE INTO spaces VALUES (?, ?)', (space, uuid.uuid4().hex))
        return conn.execute('SELECT version FROM spaces WHERE space=?', (space,)).fetchone()[0]

    def _digest(self, space, version, category, original):
        self._remaining()
        payload = json.dumps([space, version, category, _normalized(category, original)], ensure_ascii=False, separators=(',', ':')).encode()
        return hmac.new(self._key, payload, hashlib.sha256).hexdigest()

    def _alias(self, conn, space, category, values):
        version = self._version(conn, space)
        digests = list(dict.fromkeys(self._digest(space, version, category, value) for value in values))
        if not digests:
            raise PrivacyError('privacy_invalid_entity')
        found = set()
        for digest in digests:
            row = conn.execute('SELECT token_id FROM mappings WHERE digest=?', (digest,)).fetchone()
            if row:
                found.add(row[0])
        if len(found) > 1:
            raise PrivacyError('privacy_alias_conflict')
        if found:
            token_id = found.pop()
            token = conn.execute('SELECT token FROM tokens WHERE id=?', (token_id,)).fetchone()[0]
        else:
            conn.execute('INSERT OR IGNORE INTO counters VALUES (?, ?, 0)', (space, category))
            conn.execute('UPDATE counters SET number=number+1 WHERE space=? AND category=?', (space, category))
            number = conn.execute('SELECT number FROM counters WHERE space=? AND category=?', (space, category)).fetchone()[0]
            token_id, token = uuid.uuid4().hex, '[%s_%04d]' % (category, number)
            conn.execute('INSERT INTO tokens VALUES (?, ?, ?, ?, ?, ?)', (token_id, space, category, token, version, time.time()))
        for digest in digests:
            conn.execute('INSERT OR IGNORE INTO mappings VALUES (?, ?, ?, ?, ?, ?)', (digest, space, category, token_id, version, time.time()))
        return token

    def get_token(self, space, entity_type, original):
        return self.alias(space, entity_type, [original])

    def alias(self, space, entity_type, values):
        _space(space)
        _category(entity_type)
        if not isinstance(values, (list, tuple)) or not values:
            raise PrivacyError('privacy_invalid_entity')
        with self._connection() as conn:
            return self._alias(conn, space, entity_type, values)

    def map_entities(self, space, entities):
        _space(space)
        if not isinstance(entities, (list, tuple)):
            raise PrivacyError('privacy_invalid_entity')
        with self._connection() as conn:
            result = []
            for entity in entities:
                if not isinstance(entity, dict):
                    raise PrivacyError('privacy_invalid_entity')
                category = _category(entity.get('type'))
                result.append(self._alias(conn, space, category, [entity.get('text')]))
            return result

    def space_version(self, space):
        """Get/create the opaque current version for coherent request snapshots."""
        self._remaining()
        _space(space)
        with self._connection() as conn:
            return self._version(conn, space)

    def reset_space(self, space):
        _space(space)
        version = uuid.uuid4().hex
        with self._connection() as conn:
            conn.execute('DELETE FROM mappings WHERE space=?', (space,))
            conn.execute('DELETE FROM tokens WHERE space=?', (space,))
            conn.execute('INSERT INTO spaces VALUES (?, ?) ON CONFLICT(space) DO UPDATE SET version=excluded.version', (space, version))
        return version

    def mapping_stats(self, space=None):
        if space is not None:
            _space(space)
        with self._connection() as conn:
            where, args = (' WHERE space=?', (space,)) if space is not None else ('', ())
            counts = dict(conn.execute('SELECT category, count(*) FROM tokens' + where + ' GROUP BY category', args))
            versions = dict(conn.execute('SELECT space, version FROM spaces' + where, args))
            total = conn.execute('SELECT count(*) FROM mappings' + where, args).fetchone()[0]
        return {'count': sum(counts.values()), 'aliasCount': total, 'categoryCounts': counts, 'versions': versions}
