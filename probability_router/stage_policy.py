"""Isolated, signal-only Switchyard stage picker. Never dispatch a model here."""
import json
import os
from pathlib import Path
import subprocess
import time

from .core import strict_json

MODEL_ID = 'switchyard-policy'
BINARY = Path(__file__).resolve().parents[1] / '.runtime/bin/switchyard-stage-policy'
SOURCES = ('override', 'tests_passed', 'dimensions', 'fall_open')


class PickerUnavailable(Exception):
    """Build/runtime failure, distinct from a malformed wire request."""


def available():
    return BINARY.is_file() and os.access(BINARY, os.X_OK)


def select(path, body, default_tier, deadline):
    # The signal extractor only reads conversation messages. No auth headers,
    # tool definitions, inherited API keys, command-line prompts or temp files.
    field = 'input' if path == '/v1/responses' else 'messages'
    payload = json.dumps({'model': MODEL_ID, field: body.get(field, [])}, ensure_ascii=False,
                         separators=(',', ':'), allow_nan=False).encode('utf-8')
    remaining = min(5.0, deadline - time.monotonic())
    if remaining <= 0:
        raise PickerUnavailable
    try:
        result = subprocess.run([BINARY, path, default_tier], input=payload, env={},
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=remaining)
    except (OSError, subprocess.TimeoutExpired):
        raise PickerUnavailable from None
    if result.returncode == 2:
        raise ValueError('invalid_policy_request')
    if result.returncode or len(result.stdout) > 1024:
        raise PickerUnavailable
    try:
        decision = strict_json(result.stdout)
    except ValueError:
        raise PickerUnavailable from None
    if not isinstance(decision, dict):
        raise PickerUnavailable
    confidence = decision.get('confidence')
    count = decision.get('image_count')
    if (decision.get('tier') not in ('efficient', 'capable') or decision.get('source') not in SOURCES
            or type(count) is not int or count < 0 or (confidence is not None and
            (type(confidence) not in (int, float) or not 0 <= confidence <= 1))):
        raise PickerUnavailable
    return decision
