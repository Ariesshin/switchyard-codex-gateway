"""Bounded, metadata-only projection of local model attempts for the console."""
import os
from pathlib import Path
import stat

from .core import strict_json
from .pricing import ReferencePrices
from .production_stats import normalized


def _events(path, count):
    try:
        if path.parent.resolve() != path.parent:
            return
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as f:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
                return
            limit = 1024 * 1024
            start = max(0, info.st_size - limit)
            f.seek(start)
            lines = f.read(limit).splitlines()
        if start:
            lines = lines[1:]
    except OSError:
        return
    for line in reversed(lines[-count:]):
        try:
            event = strict_json(line)
        except ValueError:
            continue
        if isinstance(event, dict) and isinstance(event.get('attempts'), list):
            yield event


def _project(row, fields):
    return {k: row[k] for k in fields if k in row and type(row[k]) in (str, int, float, bool, type(None))}


def recent(root, count=60):
    prices = ReferencePrices(strict_json((Path(__file__).resolve().parents[1] / 'reference-prices.json').read_bytes()))
    rows = []
    totals = {'requests': 0, 'known_cost_usd': None, 'unknown_attempts': 0,
              'input_tokens': None, 'output_tokens': None, 'cache_read': None}
    for d in _events(root / 'logs/decisions.jsonl', count):
        row = _project(d, ('timestamp', 'requestmodel', 'request_alias', 'request_kind', 'tier', 'selectedtier',
                           'cross_tier_fallback', 'decision_status', 'decision_error', 'decision_called',
                           'transport_succeeded', 'total_latency_ms', 'routing_latency_ms', 'consult_decision'))
        row['errors'] = [x for x in d['errors'] if isinstance(x, str)] if isinstance(d.get('errors'), list) else []
        advisor = d.get('advisor') if isinstance(d.get('advisor'), dict) else {}
        row['advisor'] = _project(advisor, ('requested', 'used', 'skipped', 'total_ms'))
        privacy = advisor.get('privacy')
        row['advisor']['privacy'] = (_project(privacy, ('status', 'reason', 'count')) if isinstance(privacy, dict)
                                      else {'status': 'not_called'})
        row['attempts'] = []
        extra = advisor.get('attempts')
        for attempt in (extra if isinstance(extra, list) else []) + d['attempts']:
            if not isinstance(attempt, dict):
                continue
            row['attempts'].append(_project(attempt, ('candidate', 'model', 'role', 'status', 'error', 'latency_ms')))
            usage = normalized(attempt.get('usage'))
            for field, key in [('input_total', 'input_tokens'), ('output_counted', 'output_tokens'), ('cache_read', 'cache_read')]:
                if usage and type(usage.get(field)) is int:
                    totals[key] = (totals[key] or 0) + usage[field]
            try:
                usd = prices.cost_attempt({'model_id': attempt.get('reference_price_model'), 'usage': usage})['cost']
            except (ValueError, TypeError, ArithmeticError):
                usd = None
            if usd is None:
                totals['unknown_attempts'] += 1
            else:
                totals['known_cost_usd'] = (totals['known_cost_usd'] or 0) + usd
        rows.append(row)
    totals['requests'] = len(rows)
    return rows, totals
