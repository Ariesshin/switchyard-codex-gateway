"""Explicit local-only advisor transcript projection. Never reconstruct missing text."""
import json
import os
from pathlib import Path
import stat

READ_BUDGET = 8 * 1024 * 1024
MAX_RECORD = 1024 * 1024


def read_logs(root, limit=30):
    base = Path(root).resolve() / '.runtime'
    files = [base / 'synergy-advisor-transcript.jsonl', base / 'synergy-advisor-transcript.jsonl.1']
    rows, warnings = [], []
    for path in files:
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or path.parent.resolve() != base:
            warnings.append('日志文件不是安全的普通文件，已拒绝读取。')
            continue
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
            with os.fdopen(fd, 'rb') as source:
                opened = os.fstat(source.fileno())
                if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                    raise OSError()
                start = max(0, opened.st_size - READ_BUDGET)
                source.seek(start)
                data = source.read(READ_BUDGET)
                lines = data.splitlines()
                if start:
                    lines = lines[1:]
                    warnings.append('仅扫描最近 8 MiB；更早记录仍保留在本机轮转文件中。')
            for line in reversed(lines):
                if len(rows) >= limit:
                    break
                if len(line) > MAX_RECORD:
                    warnings.append('一条记录超过页面读取上限，未显示。')
                    continue
                try:
                    d = json.loads(line)
                    if (not isinstance(d, dict) or d.get('schema_version') != 3
                            or d.get('status') != 'completed' or not d.get('decisionid')
                            or (d.get('privacy') or {}).get('status') != 'sanitized'):
                        continue
                    msgs = d.get('messages')
                    if not isinstance(msgs, list) or any(not isinstance(m, dict) or set(m) != {'role', 'content'}
                                                        or not isinstance(m['content'], str) for m in msgs):
                        continue
                    advice = d.get('advice')
                    if not isinstance(advice, str):
                        advice = None
                    row = {k: d.get(k) for k in ('at', 'decisionid', 'request_no', 'model')}
                    row.update({'messages': msgs, 'advice': advice,
                        'status': d['status'],
                        'inputAvailable': msgs is not None,
                        'outputAvailable': isinstance(advice, str) and bool(advice),
                        'attempt': {k: (d.get('attempt') or {}).get(k) for k in ('status', 'error', 'latency_ms', 'finish_reason')},
                        'privacy': {k: (d.get('privacy') or {}).get(k) for k in ('status', 'count', 'reason')}})
                    rows.append(row)
                except (ValueError, AttributeError, TypeError):
                    continue
        except OSError:
            warnings.append('部分顾问日志暂不可读。')
    if not rows:
        warnings.append('暂无已记录顾问输入输出。未调用、隐私拦截或旧版未记录的内容不能补建。')
    if rows:
        warnings.append('摘录和回复仍可能含有敏感信息，请谨慎复制。')
    return {'entries': rows, 'warnings': list(dict.fromkeys(warnings)), 'limit': limit}
