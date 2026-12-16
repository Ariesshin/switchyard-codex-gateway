"""Validated local router controls; no endpoints, credentials, or executable input."""
import copy
import hashlib
import json
import math
import re
from pathlib import Path

from . import stage_policy

DEFAULT_ALIAS = 'switchyard-default'
DECISION_ROUTE = 'switchyard'
SYNERGY_MODEL = 'switchyard-synergy'
LITE_ROUTES = (stage_policy.MODEL_ID, 'switchyard-efficient', 'switchyard-capable')
FULL_ONLY_ROUTES = (DECISION_ROUTE, SYNERGY_MODEL)
ROUTES = (*LITE_ROUTES, *FULL_ONLY_ROUTES)

PRIVACY_DEFAULTS = {
    'enabled': True, 'local_only': True, 'processor_url': '', 'model': '', 'api_key_env': '',
    'trusted_origin': '', 'review_with_startlux': False, 'timeout_seconds': 15,
    'default_space': 'default',
}


def validate_privacy(value):
    if not isinstance(value, dict) or set(value) - set(PRIVACY_DEFAULTS):
        raise ValueError('invalid_advisor_privacy')
    p = {**PRIVACY_DEFAULTS, **value}
    for key in ('enabled', 'local_only', 'review_with_startlux'):
        if type(p[key]) is not bool:
            raise ValueError('invalid_privacy_' + key)
    # Keep the schema round-trippable, but never configure a processor, key
    # lookup or model review from a public runtime file (even when disabled).
    if not p['local_only'] or p['review_with_startlux'] or any(
            p[key] != '' for key in ('processor_url', 'model', 'api_key_env', 'trusted_origin')):
        raise ValueError('privacy_requires_local_rules_only')
    if not isinstance(p['default_space'], str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', p['default_space']):
        raise ValueError('privacy_space_must_be_an_opaque_identifier')
    if type(p['timeout_seconds']) not in (int, float) or not 1 <= p['timeout_seconds'] <= 60:
        raise ValueError('invalid_privacy_timeout')
    return p


DEFAULTS = {
    'default_route': stage_policy.MODEL_ID, 'advisor_enabled': False,
    'synergy_cross_tier_fallback': False, 'advisor_transcript_enabled': False,
    'decision_threshold': 0.1147787322531161, 'decision_timeout': 30,
    'first_byte_timeout': 60, 'stream_idle_timeout': 270, 'stream_total_timeout': 900,
    'compaction_timeout': 420, 'compaction_first_output_timeout': 120,
    'compaction_attempt_timeout': 360, 'advisor_timeout': 45,
    'advisor_context_chars': 60000, 'advisor_max_tokens': 2000,
    'transport_unhealthy_ttl': 180, 'advisor_prefer': None,
    'advisor_privacy': PRIVACY_DEFAULTS,
}
BOUNDS = {
    'decision_threshold': (0, 1), 'decision_timeout': (1, 120),
    'first_byte_timeout': (1, 285), 'stream_idle_timeout': (1, 285),
    'stream_total_timeout': (1, 3600), 'compaction_timeout': (1, 420),
    'compaction_first_output_timeout': (1, 120), 'compaction_attempt_timeout': (1, 360),
    'advisor_timeout': (1, 120), 'advisor_context_chars': (1000, 60000),
    'advisor_max_tokens': (128, 8000), 'transport_unhealthy_ttl': (0, 3600),
}


def validate(value):
    if not isinstance(value, dict) or set(value) - set(DEFAULTS):
        raise ValueError('invalid_runtime_fields')
    out = {**copy.deepcopy(DEFAULTS), **value}
    if out['default_route'] not in ROUTES:
        raise ValueError('invalid_runtime_default_route')
    for key in ('advisor_enabled', 'synergy_cross_tier_fallback', 'advisor_transcript_enabled'):
        if type(out[key]) is not bool:
            raise ValueError('invalid_runtime_' + key)
    out['advisor_privacy'] = validate_privacy(out['advisor_privacy'])
    for key, (lo, hi) in BOUNDS.items():
        n = out[key]
        if type(n) not in (int, float) or not lo <= n <= hi or not math.isfinite(n):
            raise ValueError('invalid_runtime_' + key)
    for key in ('advisor_context_chars', 'advisor_max_tokens'):
        if type(out[key]) is not int:
            raise ValueError('invalid_runtime_' + key)
    order = out['advisor_prefer']
    if order is not None and (not isinstance(order, list) or len(order) > 32 or
        any(not isinstance(v, str) or not v or len(v) > 128 for v in order) or len(order) != len(set(order))):
        raise ValueError('invalid_advisor_prefer')
    if order == []:
        out['advisor_prefer'] = None
    # Local filtering shares the advisor's absolute deadline. A shorter advisor
    # timeout simply shortens the filter budget; there is no remote processor.
    if out['compaction_first_output_timeout'] > out['compaction_attempt_timeout'] or out['compaction_attempt_timeout'] > out['compaction_timeout']:
        raise ValueError('compaction_deadlines_must_be_ordered')
    if out['first_byte_timeout'] > out['stream_total_timeout']:
        raise ValueError('stream_deadlines_must_be_ordered')
    return out


def load(path):
    p = Path(path)
    return validate(json.loads(p.read_text()) if p.exists() else {})


def revision(config, runtime):
    return hashlib.sha256(json.dumps({'config': config, 'runtime': runtime}, sort_keys=True,
                                    ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def kwargs(runtime):
    return {k: v for k, v in runtime.items() if k not in
            ('decision_threshold', 'stream_total_timeout', 'transport_unhealthy_ttl', 'advisor_privacy')}


def apply_extra(server, runtime):
    server.decision_threshold = runtime['decision_threshold']
    server.stream_total_timeout = runtime['stream_total_timeout']
    server.transport_unhealthy_ttl = runtime['transport_unhealthy_ttl']
    server.advisor_privacy = copy.deepcopy(runtime['advisor_privacy'])


def effective(server):
    result = {k: getattr(server, k) for k in DEFAULTS if k != 'advisor_prefer'}
    result['advisor_prefer'] = list(server.advisor_prefer) if server.advisor_prefer else None
    return result
