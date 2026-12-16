"""Opt-in local advisor question/answer persistence, never a request failure.

The caller configures an *existing* runtime parent directory. No directory is
created here. Pass the server's transcript lock to serialize its callers; a
module lock is used otherwise. Storage is one active file and one ``.1`` file,
each at most MAX_BYTES. This is thread synchronization, not a process lock.
"""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import stat
import threading

MAX_BYTES = 32 * 1024 * 1024
_LOCK = threading.Lock()


class _UnsafeTarget(Exception):
    pass


def _checked_target(path, parent):
    """Reject links/nonregular files and verify the exact canonical parent."""
    if path.parent.resolve(strict=True) != parent or path.name in ('', '.', '..'):
        raise _UnsafeTarget()
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise _UnsafeTarget()
    return info


def _publish(record, metadata):
    # Metadata contains no messages, advice, path, or exception text.
    if isinstance(record, dict) and isinstance(record.get('advisor'), dict):
        record['advisor']['transcript'] = metadata
    return metadata


def append_transcript(path, record, candidate, prompt, advice, lock=None):
    """Return/attach {status, decisionid, request_no, at, error?} metadata.

    ``record['advisor']['transcript']`` is updated if that advisor dict exists.
    ``messages`` retains the exact supplied prompt; ``prompt`` and
    ``question_context`` retain its last message content for compatible readers.
    Advice is retained verbatim. Failure codes are static and safe for the
    metadata decision log. Disabled persistence is explicit. Ordinary exceptions
    (including invalid input and lock/I/O errors) never escape into the request.
    """
    metadata = {'status': 'failed', 'decisionid': None, 'request_no': None, 'at': None}
    stage = 'transcript_invalid_record'
    try:
        metadata.update(decisionid=record.get('decisionid'),
                        request_no=record.get('synergy_request_no', record.get('request_no')),
                        at=datetime.now(timezone.utc).isoformat(timespec='microseconds'))
        if path is None or path == '':
            metadata['status'] = 'disabled'
            return _publish(record, metadata)
        stage = 'transcript_invalid_payload'
        payload = {'at': metadata['at'], 'decisionid': metadata['decisionid'],
                   'request_no': metadata['request_no'], 'model': candidate['id'],
                   'messages': prompt,
                   'prompt': prompt[-1]['content'] if prompt else '',
                   'question_context': prompt[-1]['content'] if prompt else '',
                   'advice': advice}
        advisor = record.get('advisor') or {}
        attempt = (advisor.get('attempts') or [{}])[-1]
        payload.update({'schema_version': 3, 'status': 'completed',
                        'attempt': {k: attempt.get(k) for k in ('status', 'latency_ms', 'finish_reason')},
                        'privacy': {k: (advisor.get('privacy') or {}).get(k) for k in ('status', 'count')}})
        encoded = (json.dumps(payload, ensure_ascii=False, allow_nan=False) + '\n').encode('utf-8')
        if len(encoded) > MAX_BYTES:
            metadata['error'] = 'transcript_record_too_large'
            return _publish(record, metadata)
        stage = 'transcript_io_failed'
        with _LOCK if lock is None else lock:
            requested = Path(path).absolute()
            parent = requested.parent.resolve(strict=True)
            target = parent / requested.name
            rotated = parent / (requested.name + '.1')
            active_stat = _checked_target(target, parent)
            rotated_stat = _checked_target(rotated, parent)
            if any(info is not None and info.st_size > MAX_BYTES for info in (active_stat, rotated_stat)):
                metadata['error'] = 'transcript_existing_file_too_large'
                return _publish(record, metadata)
            if rotated_stat is not None:
                os.chmod(rotated, 0o600, follow_symlinks=False)
            if active_stat is not None and active_stat.st_size + len(encoded) > MAX_BYTES:
                # Both exact absolute targets have been checked above. Verify
                # again immediately before replacing; do not follow file links.
                current = _checked_target(target, parent)
                _checked_target(rotated, parent)
                if (current.st_dev, current.st_ino) != (active_stat.st_dev, active_stat.st_ino):
                    raise _UnsafeTarget()
                os.chmod(target, 0o600, follow_symlinks=False)
                os.replace(target, rotated)
                active_stat = None
            flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0)
            fd = os.open(target, flags, 0o600)
            try:
                opened = os.fstat(fd)
                checked = _checked_target(target, parent)
                if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1 or checked is None:
                    raise _UnsafeTarget()
                if (opened.st_dev, opened.st_ino) != (checked.st_dev, checked.st_ino):
                    raise _UnsafeTarget()
                if active_stat is not None and (opened.st_dev, opened.st_ino) != (active_stat.st_dev, active_stat.st_ino):
                    raise _UnsafeTarget()
                if opened.st_size + len(encoded) > MAX_BYTES:
                    raise _UnsafeTarget()
                os.fchmod(fd, 0o600)
                try:
                    remaining = memoryview(encoded)
                    while remaining:
                        count = os.write(fd, remaining)
                        if count <= 0:
                            raise OSError()
                        remaining = remaining[count:]
                    os.fsync(fd)
                except Exception:
                    # Under the same thread lock, undo a partial local append so
                    # it cannot swallow the next valid JSONL record. A failed
                    # rollback is still only a persistence failure.
                    try:
                        os.ftruncate(fd, opened.st_size)
                    except OSError:
                        pass
                    raise
            finally:
                os.close(fd)
        metadata['status'] = 'recorded'
    except _UnsafeTarget:
        metadata['error'] = 'transcript_unsafe_target'
    except Exception:
        # Deliberately no exception str/repr: it may disclose paths or content.
        metadata['error'] = stage
    return _publish(record, metadata)
