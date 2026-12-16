"""Strict JSON and bounded routing-state validation."""

import json
import math

MAX_INPUT_BYTES = 65536
MAX_RESPONSE_BYTES = 65536
MAX_TEXT_CHARS = 20000
PHASES = ("planning", "implementation", "verification", "blocked")


class ContractError(ValueError):
    """A static safe code; never include user content in an error."""


def _fail(code):
    raise ContractError(code)


def strict_json(data):
    def constant(_):
        _fail("nonfinite_json_number")

    def finite(raw):
        value = float(raw)
        if not math.isfinite(value):
            _fail("nonfinite_json_number")
        return value

    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                _fail("duplicate_json_key")
            result[key] = value
        return result

    try:
        return json.loads(data, parse_constant=constant, parse_float=finite, object_pairs_hook=pairs)
    except (ValueError, UnicodeError, RecursionError) as exc:
        if isinstance(exc, ContractError):
            raise
        _fail("invalid_json")


def _keys(value, required, optional=()):
    if not isinstance(value, dict) or not set(required) <= value.keys():
        _fail("missing_or_invalid_fields")
    if value.keys() - set(required) - set(optional):
        _fail("unknown_fields")


def _text(value, maximum):
    if not isinstance(value, str) or not value.strip():
        _fail("invalid_text")
    if len(value) > maximum:
        _fail("text_too_long")
    if any(ord(c) < 32 and c not in "\n\r\t" for c in value):
        _fail("invalid_text_control")
    # Reject invalid Unicode scalars instead of crashing during request serialization.
    try:
        value.encode("utf-8")
    except UnicodeError:
        _fail("invalid_text_encoding")
    return len(value)


def validate_state(state):
    """Reject rather than truncate; supplied truncation must be explicitly false."""
    _keys(state, ("goal", "acceptance", "phase", "evidence"), ("truncated",))
    if "truncated" in state and state["truncated"] is not False:
        _fail("truncated_state")
    total = _text(state["goal"], 4000)
    if not isinstance(state["phase"], str) or state["phase"] not in PHASES:
        _fail("invalid_phase")
    acceptance = state["acceptance"]
    if not isinstance(acceptance, list) or not 1 <= len(acceptance) <= 12:
        _fail("invalid_acceptance_count")
    total += sum(_text(item, 1000) for item in acceptance)
    evidence = state["evidence"]
    if not isinstance(evidence, list) or len(evidence) > 20:
        _fail("invalid_evidence_count")
    for item in evidence:
        _keys(item, ("kind", "content"), ("truncated",))
        if "truncated" in item and item["truncated"] is not False:
            _fail("truncated_evidence")
        total += _text(item["kind"], 64) + _text(item["content"], 4000)
    if total > MAX_TEXT_CHARS:
        _fail("state_text_budget_exceeded")
    try:
        encoded = json.dumps(state, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (ValueError, UnicodeError, RecursionError):
        _fail("invalid_state_encoding")
    if len(encoded) > MAX_INPUT_BYTES:
        _fail("state_byte_budget_exceeded")
    return state
