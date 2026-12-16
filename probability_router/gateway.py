"""Loopback HTTP integration adapter. No tool execution or response splicing."""
import argparse
import copy
import datetime
import hashlib
import http.client
import json
import os
import re
import select
import socket
import threading
import time
import tomllib
import uuid
from http.server import BaseHTTPRequestHandler
from pathlib import Path

from . import advisor_budget, advisor_call, advisor_choice, advisor_transcript, direct_choice, pools
from .core import strict_json
from .compaction import is_compaction, stream_content
from .images import validate_images
from .loopback import ThreadingLoopbackServer
from .transport import validate_endpoint
from . import runtime_config, stage_policy
from .runtime_config import DECISION_ROUTE, DEFAULT_ALIAS, FULL_ONLY_ROUTES, LITE_ROUTES, ROUTES, SYNERGY_MODEL

THRESHOLD = 0.1147787322531161
DECISION_QUEUE_WAIT = 2.0
DECISION_BUSY_WAIT = 1.0
DECISION_RECOVERY_DELAY = 15.0
AUTO_ROUTES = (DECISION_ROUTE, stage_policy.MODEL_ID)
ADVISOR_SYSTEM = (
    'You are a senior engineering advisor. A cheaper model is executing this task with tools and the full '
    'history; you see only a compact excerpt. Diagnose the current blocker or decision and give concise, '
    'concrete next steps the executor should take. Do not call tools. Do not restate the context. If the '
    'excerpt is insufficient, say exactly what the executor must inspect next.')
MAX_REQUEST = 32 * 1024 * 1024
MAX_FRAME = 256 * 1024
# Responses/Chat reject a tool call_id longer than this.
TOOL_ID_LIMIT = 64
PATHS = {'/v1/chat/completions', '/v1/responses', '/v1/messages'}


def _tool_id_fields(message):
    """Yield the values a message uses for tool correlation only."""
    if not isinstance(message, dict):
        return
    if isinstance(message.get('tool_call_id'), str):
        yield message['tool_call_id']
    calls = message.get('tool_calls')
    for call in calls if isinstance(calls, list) else []:
        if isinstance(call, dict) and isinstance(call.get('id'), str):
            yield call['id']
    content = message.get('content')
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get('type') == 'tool_use' and isinstance(block.get('id'), str):
                yield block['id']
            elif block.get('type') == 'tool_result' and isinstance(block.get('tool_use_id'), str):
                yield block['tool_use_id']


def _response_item_call_id(item):
    if not isinstance(item, dict):
        return None
    if item.get('type') not in ('function_call', 'function_call_output'):
        return None
    value = item.get('call_id')
    return value if isinstance(value, str) else None


def normalize_tool_ids(body):
    """Bound tool-correlation ids to the provider's 64-character limit.

    Clients sometimes build compound ids (``call_id|item_id``) that exceed the
    Responses/Chat wire limit. The ids only need to agree inside one request, so
    each over-long tool id is replaced by a stable hash — the same replacement
    for the call and every matching output. Short ids, message ids, reasoning
    ids, content and arguments are untouched, and the input object is never
    mutated. The mapping never collides with an id already present.
    """
    if not isinstance(body, dict):
        return body
    messages = body.get('messages')
    messages = messages if isinstance(messages, list) else []
    items = body.get('input')
    items = items if isinstance(items, list) else []
    used = set()
    long_ids = set()
    for message in messages:
        for value in _tool_id_fields(message):
            used.add(value)
            long_ids.add(value)
    for item in items:
        value = _response_item_call_id(item)
        if value is not None:
            used.add(value)
            long_ids.add(value)
    if not any(len(value) > TOOL_ID_LIMIT for value in long_ids):
        return body

    mapping = {}

    def shrink(value):
        if not isinstance(value, str) or len(value) <= TOOL_ID_LIMIT:
            return value
        if value in mapping:
            return mapping[value]
        attempt = 0
        while True:
            seed = value if attempt == 0 else value + '#' + str(attempt)
            candidate = 'call_' + hashlib.sha256(seed.encode('utf-8')).hexdigest()[:TOOL_ID_LIMIT - 5]
            if candidate not in used:
                break
            attempt += 1
        mapping[value] = candidate
        used.add(candidate)
        return candidate

    normalized = copy.deepcopy(body)
    out_messages = normalized.get('messages')
    out_messages = out_messages if isinstance(out_messages, list) else []
    out_items = normalized.get('input')
    out_items = out_items if isinstance(out_items, list) else []
    for message in out_messages:
        if not isinstance(message, dict):
            continue
        if isinstance(message.get('tool_call_id'), str):
            message['tool_call_id'] = shrink(message['tool_call_id'])
        calls = message.get('tool_calls')
        for call in calls if isinstance(calls, list) else []:
            if isinstance(call, dict) and isinstance(call.get('id'), str):
                call['id'] = shrink(call['id'])
        content = message.get('content')
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get('type') == 'tool_use' and isinstance(block.get('id'), str):
                    block['id'] = shrink(block['id'])
                elif block.get('type') == 'tool_result' and isinstance(block.get('tool_use_id'), str):
                    block['tool_use_id'] = shrink(block['tool_use_id'])
    for item in out_items:
        if _response_item_call_id(item) is not None:
            item['call_id'] = shrink(item['call_id'])
    return normalized


def task_state(body, diagnostics=None):
    """Only user/tool evidence enters scoring; never system or private reasoning."""
    diagnostics = {} if diagnostics is None else diagnostics
    texts, goals, images = [], [], []
    visual = False

    def content(value):
        nonlocal visual
        if isinstance(value, str):
            return value
        if not isinstance(value, list):
            return ''
        result = []
        for block in value:
            if not isinstance(block, dict):
                continue
            kind = block.get('type', '')
            if kind in ('text', 'input_text', 'output_text') and isinstance(block.get('text'), str):
                result.append(block['text'])
            elif kind in ('image', 'image_url', 'input_image'):
                visual = True
                image = block.get('image_url', block.get('url'))
                if isinstance(image, dict):
                    if image.get('type') == 'url' and isinstance(image.get('data'), dict):
                        image = image['data']
                    image = image.get('url')
                source = block.get('source', {})
                if isinstance(source, dict) and source.get('type') == 'base64':
                    image = 'data:' + str(source.get('media_type', '')) + ';base64,' + str(source.get('data', ''))
                if isinstance(image, str) and image.startswith('data:'):
                    images.append(image)
                else:
                    images.append(None)
            elif kind == 'tool_result':
                result.append(content(block.get('content')))
        return '\n'.join(result)

    messages = body.get('messages', body.get('input', []))
    if isinstance(messages, str):
        messages = [{'role': 'user', 'content': messages}]
    if not isinstance(messages, list):
        messages = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = message.get('role')
        if message.get('type') == 'function_call_output':
            role = 'tool'
        if role not in ('user', 'tool'):
            continue
        text = content(message.get('content', message.get('output', '')))
        text = ''.join(c for c in text if ord(c) >= 32 or c in '\n\t\r').strip()
        if text:
            texts.append(text)
            if role == 'user':
                user_content = message.get('content')
                # Anthropic tool results have role=user but are not new goals.
                if isinstance(user_content, list):
                    goal_text = content([block for block in user_content if isinstance(block, dict)
                                         and block.get('type') in ('text', 'input_text')]).strip()
                else:
                    goal_text = text
                if goal_text:
                    goals.append(goal_text)
    goal = (goals[-1] if goals else 'Continue the user task using the available evidence.')[:800]
    recent = '\n'.join(texts[-6:])[-850:]
    state = {'goal': goal, 'acceptance': ['Satisfy the user request accurately; respect stated constraints.'],
             'phase': 'implementation', 'evidence': ([{'kind': 'recent_user_tool_evidence', 'content': recent}] if recent else [])}
    unavailable = False
    total_images = len(images)
    diagnostics['image_count'] = total_images
    diagnostics['decision_image_policy'] = 'latest_two_with_total_count' if visual else 'text_only'
    # Snapshot-only selection; never modify the original business request.
    images = images[-2:]
    if visual:
        reason = None
        if any(image is None for image in images):
            reason = 'image_not_embedded_or_unknown_shape'
        else:
            try:
                validate_images(images)
            except ValueError as exc:
                known = {'invalid_image_count','invalid_image_payload','image_must_be_embedded','unsupported_image_format'}
                reason = str(exc) if str(exc) in known else 'image_validation_failed'
        if reason:
            unavailable = True
            diagnostics['visual_unavailable_reason'] = reason
            images = []
        state['evidence'].append({'kind': 'image_sampling_metadata', 'content': json.dumps({
            'total_image_count': total_images,
            'sample_image_count': len(images),
            'unseen_image_count': total_images - len(images),
            'coverage': 'Latest two; rest unseen. Count is not difficulty.'
        }, ensure_ascii=False)})
    diagnostics['decision_image_count'] = len(images)
    diagnostics['unseen_image_count'] = total_images - len(images)
    return state, images, visual, unavailable


def frame_info(frame):
    event, data = '', []
    for line in frame.decode('utf-8', errors='strict').splitlines():
        if line.startswith('event:'):
            event = line[6:].strip()
        elif line.startswith('data:'):
            data.append(line[5:].lstrip())
    text = '\n'.join(data)
    if not text:
        return False, False, None
    if text == '[DONE]':
        return True, False, None
    value = json.loads(text)
    if not isinstance(value, dict):
        raise ValueError('invalid_sse_data')
    kind = value.get('type', event)
    error = bool(value.get('error')) or kind in ('error', 'response.failed', 'response.incomplete') or event == 'error'
    terminal = error or kind in ('message_stop', 'response.completed') or event in ('message_stop', 'response.completed')
    usage = value.get('usage')
    if not isinstance(usage, dict):
        for key in ('message', 'response'):
            nested = value.get(key)
            if isinstance(nested, dict) and isinstance(nested.get('usage'), dict):
                usage = nested['usage']; break
    return terminal, error, usage


def completion_reason(value):
    """Allowlisted native completion semantics only; never free provider text."""
    if not isinstance(value, dict):
        return None
    for choice in value.get('choices') or []:
        if isinstance(choice, dict) and choice.get('index', 0) == 0:
            reason = choice.get('finish_reason')
            if reason in ('stop', 'length', 'tool_calls', 'function_call', 'content_filter'):
                return reason
    delta = value.get('delta') or {}
    reason = value.get('stop_reason') or (delta.get('stop_reason') if isinstance(delta, dict) else None)
    if reason in ('end_turn', 'stop_sequence', 'tool_use', 'max_tokens', 'refusal', 'pause_turn'):
        return reason
    kind = value.get('type')
    response = value.get('response') if isinstance(value.get('response'), dict) else value
    if kind == 'response.failed' or response.get('status') == 'failed':
        return 'failed'
    if kind == 'response.incomplete' or response.get('status') == 'incomplete':
        details = response.get('incomplete_details') or {}
        reason = details.get('reason') if isinstance(details, dict) else None
        return reason if reason in ('max_output_tokens', 'content_filter') else 'incomplete'
    if kind == 'response.completed' or response.get('status') == 'completed':
        return 'tool_calls' if any(isinstance(item, dict) and item.get('type') == 'function_call' for item in response.get('output') or []) else 'stop'
    return None


def record_completion(frame, attempt):
    text = '\n'.join(line[5:].lstrip() for line in frame.decode('utf-8').splitlines() if line.startswith('data:'))
    if text and text != '[DONE]':
        reason = completion_reason(strict_json(text))
        if reason:
            attempt['finish_reason'] = reason


ADVISOR_PREFERENCE = None


def advisor_order(candidates, prefer=ADVISOR_PREFERENCE):
    """Advice follows the capable pool order unless an explicit pin is given.

    One ordering keeps execution and consultation consistent: whichever capable
    model the pool would execute first is also asked for advice first. An
    explicit preference tuple still pins specific candidates ahead of the rest.
    """
    if not prefer:
        return sorted(candidates, key=lambda c: (c['priority'], c['id']))
    rank = {name: index for index, name in enumerate(prefer)}
    return sorted(candidates, key=lambda c: (rank.get(c['id'], len(rank)), c['priority']))


def summary_request(record):
    return record.get('request_kind') == 'compaction'


# The cheap executor giving up is the cheapest signal that it is out of its
# depth. Only the latest assistant turn counts, and only explicit refusals.
GIVE_UP_PHRASES = ('做不到', '无法完成', '无法实现', '无法处理', '我不能', '没法完成', '超出我的能力', '我无法',
                   "i can't", 'i cannot', 'i am unable', "i'm unable", 'unable to complete', 'not able to')


def executor_gave_up(body):
    messages = body.get('messages')
    if not isinstance(messages, list):
        return False
    for message in reversed(messages):
        if isinstance(message, dict) and message.get('role') == 'assistant':
            text = message_text(message).lower()[:4000]
            return any(p in text for p in GIVE_UP_PHRASES)
    return False


def message_text(message):
    """Visible text only. Never include images, reasoning or tool arguments."""
    content = message.get('content')
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        text = '\n'.join(b['text'] for b in content if isinstance(b, dict) and
                         b.get('type') in ('text', 'input_text') and isinstance(b.get('text'), str))
    else:
        text = ''
    return text.strip()


def advisor_messages(body, budget_chars):
    """Build a compact text excerpt for local filtering, not a history copy."""
    messages = [m for m in body.get('messages') or [] if isinstance(m, dict)
                and m.get('role') in ('user', 'assistant', 'tool')]
    first_goal = next((message_text(m) for m in messages if m['role'] == 'user'), '')
    parts = []
    if first_goal:
        parts.append('## Original request\n' + first_goal[:min(6000, budget_chars // 4)])
    used = sum(len(p) for p in parts)
    tail = []
    for m in reversed(messages):
        text = message_text(m)
        if not text:
            continue
        text = text[:6000]
        entry = f"[{m['role']}] {text}"
        if used + len(entry) > budget_chars:
            break
        tail.append(entry)
        used += len(entry)
    parts.append('## Most recent conversation (oldest first)\n' + '\n\n'.join(reversed(tail)))
    return [{'role': 'system', 'content': ADVISOR_SYSTEM},
            {'role': 'user', 'content': '\n\n'.join(parts) + '\n\nGive your advice for the next step.'}]


def insert_advice(body, advice):
    """Append advice as a final user-role note; original history untouched."""
    note = ('[Advisory note from a senior model, based on a compact excerpt. Use it as guidance; '
            'verify against the full context before acting.]\n' + advice)
    return {**body, 'messages': list(body.get('messages') or []) + [{'role': 'user', 'content': note}]}


def visible_text(value):
    """Reasoning, metadata and whitespace alone are not an assistant answer."""
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, list):
        return any(isinstance(b, dict) and b.get('type') in ('text', 'output_text')
                   and visible_text(b.get('text')) for b in value)
    return False


class ResponseContent:
    """Observe output without rewriting it; retain fragmented tool identities.

    A named, identified tool start commits the stream even before its arguments
    finish: once those bytes are delivered, switching models would splice calls.
    Empty tool arrays/deltas and orphan argument fragments do not commit it.
    """
    def __init__(self):
        self.visible = False
        self.tools = {}

    @property
    def committed(self):
        return self.visible or any(self.identified(key, tool) for key, tool in self.tools.items())

    @staticmethod
    def identified(key, tool):
        return bool(tool.get('name', '').strip() and
                    (tool.get('id', '').strip() or key == 'legacy'))

    @property
    def usable(self):
        if self.visible:
            return True
        for key, tool in self.tools.items():
            if not self.identified(key, tool):
                continue
            arguments = tool.get('arguments')
            if isinstance(arguments, str):
                try:
                    arguments = strict_json(arguments)
                except ValueError:
                    continue
            if isinstance(arguments, dict):
                return True
        return False

    def tool(self, key, value, legacy=False, snapshot=False):
        if not isinstance(value, dict):
            return
        target = self.tools.setdefault('legacy' if legacy else key, {})
        fn = value.get('function', value)
        if not isinstance(fn, dict):
            return
        for field, part in (('id', value.get('call_id') or value.get('id')), ('name', fn.get('name'))):
            if isinstance(part, str) and part:
                target[field] = part if snapshot else target.get(field, '') + part
        arguments = fn.get('arguments', value.get('input'))
        if isinstance(arguments, (str, dict)):
            previous = target.get('arguments')
            target['arguments'] = (previous + arguments if not snapshot and isinstance(previous, str)
                                   and isinstance(arguments, str) else arguments)

    def observe(self, value):
        if not isinstance(value, dict):
            raise ValueError('invalid_response_body')
        for choice in value.get('choices') or []:
            if not isinstance(choice, dict) or choice.get('index', 0) != 0:
                continue
            message = choice.get('delta', choice.get('message')) or {}
            if not isinstance(message, dict):
                raise ValueError('invalid_response_body')
            self.visible |= visible_text(message.get('content')) or visible_text(message.get('refusal'))
            for index, call in enumerate(message.get('tool_calls') or []):
                if isinstance(call, dict) and call.get('type', 'function') == 'function':
                    self.tool(('chat', call.get('index', index)), call, snapshot='message' in choice)
            if message.get('function_call'):
                self.tool('legacy', message['function_call'], legacy=True, snapshot='message' in choice)
        kind = value.get('type')
        if kind in ('response.output_text.delta', 'response.refusal.delta'):
            self.visible |= visible_text(value.get('delta'))
        if kind == 'content_block_delta':
            delta = value.get('delta') or {}
            if isinstance(delta, dict) and delta.get('type') == 'text_delta':
                self.visible |= visible_text(delta.get('text'))
            elif isinstance(delta, dict) and delta.get('type') == 'input_json_delta':
                self.tool(('messages', value.get('index', 0)), {'arguments': delta.get('partial_json')})
        if kind in ('response.function_call_arguments.delta', 'response.function_call_arguments.done'):
            self.tool(('responses', value.get('output_index', 0)),
                      {'arguments': value.get('delta') if kind.endswith('.delta') else value.get('arguments')},
                      snapshot=kind.endswith('.done'))
        if kind == 'content_block_start':
            self.block(value.get('content_block'), ('messages', value.get('index', 0)))
        if kind in ('response.output_item.added', 'response.output_item.done'):
            self.block(value.get('item'), ('responses', value.get('output_index', 0)))
        if kind in ('response.content_part.added', 'response.content_part.done'):
            self.block(value.get('part'), ('responses-part', value.get('output_index', 0)))
        response = value.get('response') if isinstance(value.get('response'), dict) else value
        for index, item in enumerate(response.get('output') or []):
            self.block(item, ('responses', index))
        for index, block in enumerate(value.get('content') or []):
            self.block(block, ('messages', index))

    def block(self, block, key):
        if not isinstance(block, dict):
            return
        kind = block.get('type')
        if kind in ('text', 'output_text'):
            self.visible |= visible_text(block.get('text'))
        elif kind == 'refusal':
            self.visible |= visible_text(block.get('refusal'))
        elif kind in ('tool_use', 'function_call'):
            self.tool(key, block, snapshot=True)
        elif kind == 'message':
            for index, part in enumerate(block.get('content') or []):
                self.block(part, (key, index))


def committed_frame(frame, content=None):
    """Buffer reasoning/lifecycle frames until useful output, preserving bytes."""
    text = '\n'.join(line[5:].lstrip() for line in frame.decode('utf-8').splitlines() if line.startswith('data:'))
    content = content if content is not None else ResponseContent()
    if text and text != '[DONE]':
        content.observe(strict_json(text))
    return content.committed


def chat_finished(frame, finished=False):
    """Require a real choice-0 finish_reason before forwarding Chat [DONE]."""
    data = '\n'.join(line[5:].lstrip() for line in frame.decode('utf-8').splitlines() if line.startswith('data:'))
    if data == '[DONE]':
        if not finished:
            raise ValueError('missing_finish_reason')
    elif data:
        value = json.loads(data)
        for choice in value.get('choices', []):
            if choice.get('index', 0) == 0 and choice.get('finish_reason') in ('stop', 'length', 'tool_calls', 'function_call', 'content_filter'):
                finished = True
    return finished


def next_frame(response, deadline):
    frame = bytearray()
    while True:
        if time.monotonic() >= deadline:
            raise TimeoutError
        byte = response.read1(1)
        if not byte:
            if frame:
                raise ValueError('incomplete_sse_frame')
            return None
        frame.extend(byte)
        if len(frame) > MAX_FRAME:
            raise ValueError('sse_frame_too_large')
        if frame.endswith(b'\n\n') or frame.endswith(b'\r\n\r\n') or frame.endswith(b'\r\r'):
            return bytes(frame)


def safe_usage(value):
    if not isinstance(value, dict):
        return None
    allowed = {'input_tokens','output_tokens','total_tokens','prompt_tokens','completion_tokens',
               'cache_read_input_tokens','cache_creation_input_tokens','prompt_cache_hit_tokens',
               'prompt_cache_miss_tokens','reasoning_tokens','cached_tokens','cache_write_tokens',
               'cached_creation_tokens','cache_creation_tokens','ephemeral_5m_input_tokens',
               'ephemeral_1h_input_tokens','input_tokens_details','output_tokens_details',
               'prompt_tokens_details','completion_tokens_details','cache_creation'}
    result = {}
    for key, number in value.items():
        if key not in allowed: continue
        if type(number) is int and number >= 0: result[key] = number
        elif isinstance(number, dict): result[key] = safe_usage(number)
    return result


def merge_usage(previous, update):
    if not update: return previous
    result = dict(previous or {})
    for key, value in update.items():
        result[key] = merge_usage(result.get(key), value) if isinstance(value, dict) else value
    return result


class Gateway(ThreadingLoopbackServer):
    def __init__(self, address, config, backend='http://127.0.0.1:4001',
                 decision_endpoint='http://127.0.0.1:8321', decision_log='logs/decisions.jsonl',
                 first_byte_timeout=60, total_timeout=300, decision_timeout=30,
                 decision_model=None, compaction_timeout=420,
                 compaction_first_output_timeout=120, compaction_attempt_timeout=360,
                 stream_idle_timeout=270, advisor_context_chars=60000,
                 advisor_max_tokens=2000, advisor_timeout=45, advisor_state=None, advisor_transcript=None,
                 advisor_every=7, advisor_hourly_calls=12, advisor_hourly_usd=3.0,
                 advisor_prefer=ADVISOR_PREFERENCE, edition='full', default_route=stage_policy.MODEL_ID,
                 advisor_enabled=False, synergy_cross_tier_fallback=False, advisor_transcript_enabled=False):
        if edition not in ('lite', 'full'):
            raise ValueError('invalid_edition')
        if default_route not in ROUTES:
            raise ValueError('invalid_runtime_default_route')
        if edition == 'lite' and default_route in FULL_ONLY_ROUTES:
            raise ValueError('default_route_unavailable_in_lite')
        if not all(type(value) is bool for value in (advisor_enabled, synergy_cross_tier_fallback,
                                                     advisor_transcript_enabled)):
            raise ValueError('invalid_advisor_flags')
        self.edition = edition
        self.default_route = default_route
        self.advisor_enabled = advisor_enabled
        self.synergy_cross_tier_fallback = synergy_cross_tier_fallback
        self.advisor_transcript_enabled = advisor_transcript_enabled
        self.config = pools.load(config) if isinstance(config, (str, Path)) else config
        names = {*ROUTES, DEFAULT_ALIAS}
        for candidate in self.config['candidates']:
            keys = {candidate['id'], candidate['route']}
            if names & keys:
                raise ValueError('ambiguous_or_reserved_candidate_alias')
            names.update(keys)
        self.backend = validate_endpoint(backend)
        if edition == 'full':
            validate_endpoint(decision_endpoint)
        self.decision_endpoint = decision_endpoint
        self.decision_model = decision_model or 'unspecified'
        self.decision_log = Path(decision_log)
        self.log_lock = threading.Lock()
        self.decision_lock = threading.Lock()
        self.decision_retry_at = 0.0
        # Transient per-candidate transport health. A stream that aborts after
        # output was committed cannot be retried for the current request, so the
        # candidate is demoted briefly instead of letting the caller's retries
        # hit the same broken upstream again.
        self.transport_unhealthy = {}
        self.transport_unhealthy_ttl = 180.0
        self.transport_health_lock = threading.Lock()
        self.first_byte_timeout = first_byte_timeout
        # Selection deadline (before any output is committed) honours the pool
        # config; the hard ceiling stays under a 300s client idle watchdog.
        self.total_timeout = min(total_timeout, self.config['policy']['total_deadline_seconds'], 285)
        # Once output has started, the stream is bounded by inactivity and a
        # long absolute ceiling instead of the candidate-selection budget.
        # Models may think silently for minutes after first output; stay just
        # under the client idle watchdog instead of cutting early.
        self.stream_idle_timeout = min(stream_idle_timeout, 285)
        self.stream_total_timeout = 900
        self.decision_timeout = decision_timeout
        self.decision_threshold = THRESHOLD
        self.config_revision = None
        # Summary-only profile: a long history can need minutes of generation,
        # and the caller waits the whole time. These ceilings stay below the
        # caller's own stream idle watchdog (raised for this provider).
        self.compaction_timeout = min(compaction_timeout, 420)
        self.compaction_first_output_timeout = min(compaction_first_output_timeout, 120)
        # Leave room for a fallback candidate after an early failure.
        self.compaction_attempt_timeout = min(compaction_attempt_timeout, 360)
        # Synergy uses a dedicated consultation choice on each request.
        # Legacy cadence/hourly constructor arguments do not gate consultations.
        self.advisor_context_chars = advisor_context_chars
        self.advisor_max_tokens = advisor_max_tokens
        self.advisor_timeout = advisor_timeout
        self.advisor_privacy = dict(runtime_config.PRIVACY_DEFAULTS)
        self.privacy_root = Path(__file__).resolve().parents[1]
        self.advisor_transcript = Path(advisor_transcript) if advisor_transcript else None
        self.advisor_transcript_lock = threading.Lock()
        # None means "follow the capable pool order"; a tuple pins candidates.
        self.advisor_prefer = tuple(advisor_prefer) if advisor_prefer else None
        self.advisor_gate = advisor_budget.AdvisorGate(
            advisor_state if edition == 'full' and advisor_enabled else None,
            every=advisor_every, hourly_calls=advisor_hourly_calls,
            hourly_usd=advisor_hourly_usd)
        super().__init__(address, Handler)

    def mark_transport_interrupted(self, candidate_id):
        with self.transport_health_lock:
            self.transport_unhealthy[candidate_id] = time.monotonic()

    def transport_demoted(self, candidate_id):
        with self.transport_health_lock:
            started = self.transport_unhealthy.get(candidate_id)
            if started is None:
                return False
            if time.monotonic() - started > self.transport_unhealthy_ttl:
                self.transport_unhealthy.pop(candidate_id, None)
                return False
            return True

    def record(self, record):
        try:
            with self.log_lock:
                self.decision_log.parent.mkdir(parents=True, exist_ok=True)
                with open(self.decision_log, 'a', encoding='utf-8', opener=lambda path, flags:
                        os.open(path, flags | getattr(os, 'O_NOFOLLOW', 0), 0o600)) as output:
                    output.write(json.dumps(record, allow_nan=False) + '\n')
        except (OSError, ValueError):
            # Never spill prompts/credentials through a default HTTP exception log.
            pass

    def handle_error(self, request, client_address):
        # HTTP parser/handler exceptions can include untrusted wire text. Only
        # the structured per-request diagnostics above are safe for service logs.
        pass


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *_):
        pass

    def json_reply(self, status, value):
        data = json.dumps(value).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Connection', 'close')
        self.end_headers()
        self.close_connection = True
        self.wfile.write(data)

    def error_reply(self, status, code):
        self.json_reply(status, {'error': {'type': 'gateway_error', 'code': code, 'message': code}})

    def do_GET(self):
        if self.path == '/v1/models':
            modes = LITE_ROUTES if self.server.edition == 'lite' else ROUTES
            ids = [DEFAULT_ALIAS] + [mode for mode in modes
                                     if mode != stage_policy.MODEL_ID or stage_policy.available()]
            for candidate in self.server.config['candidates']:
                if candidate['enabled']:
                    ids.extend([candidate['id'], candidate['route']])
            self.json_reply(200, {'object': 'list', 'data': [{'id': name, 'object': 'model', 'owned_by': 'switchyard'} for name in dict.fromkeys(ids)]})
        elif self.path == '/health':
            def probe(address, path):
                connection = http.client.HTTPConnection(*address, timeout=2)
                try:
                    connection.request('GET', path, headers={'Connection': 'close'})
                    response = connection.getresponse()
                    return 200 <= response.status < 300
                except (OSError, http.client.HTTPException):
                    return False
                finally:
                    connection.close()
            backend = probe(self.server.backend, '/health')
            full = self.server.edition == 'full'
            decision = full and probe(validate_endpoint(self.server.decision_endpoint), '/health')
            ready = backend and (decision or not full)
            capable = sorted([c for c in self.server.config['candidates']
                              if c['enabled'] and c['tier'] == 'capable'], key=lambda c: c['priority'])
            self.json_reply(200 if ready else 503,
                            {'edition': self.server.edition, 'ready': ready,
                             'backend_ready': backend, 'decision_ready': decision,
                             'policy_ready': backend and stage_policy.available(),
                             'capable_order': [c['id'] for c in capable],
                             'advisor_order': [c['id'] for c in advisor_order(capable, self.server.advisor_prefer)],
                             'config_revision': self.server.config_revision,
                             'runtime': runtime_config.effective(self.server),
                             'privacy_processor_ready': self.server.advisor_privacy.get('local_only') is True})
        else:
            self.error_reply(404, 'not_found')

    def do_POST(self):
        if self.path not in PATHS:
            self.error_reply(404, 'not_found')
            return
        if self.headers.get('Transfer-Encoding') or len(self.headers.get_all('Content-Length', [])) != 1:
            self.error_reply(411, 'content_length_required')
            return
        try:
            length = int(self.headers['Content-Length'])
        except ValueError:
            self.error_reply(400, 'invalid_content_length')
            return
        if not 0 < length <= MAX_REQUEST:
            self.error_reply(413, 'request_too_large')
            return
        self.connection.settimeout(self.server.first_byte_timeout)
        try:
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError
            body = strict_json(raw)
            del raw
            if not isinstance(body, dict) or not isinstance(body.get('model'), str):
                raise ValueError
        except (ValueError, OSError, RecursionError):
            self.error_reply(400, 'invalid_request')
            return
        started = time.monotonic()
        summary = is_compaction(body)
        deadline = started + (self.server.compaction_timeout if summary else self.server.total_timeout)
        record = {'request_kind': 'compaction' if summary else 'conversation',
                  'timeout_budget_ms': round((deadline-started)*1000), 'delivery_mode': 'atomic' if summary else 'stream',
                  'timestamp': datetime.datetime.now(datetime.timezone.utc).isoformat(),
                  'decisionid': uuid.uuid4().hex, 'requestmodel': None, 'tier': None,
                  'selectedcandidate': None, 'probabilities': None, 'attempts': [],
                  'output_started': False, 'transport_succeeded': False, 'errors': []}
        try:
            self.route(body, record, deadline, length)
        except (BrokenPipeError, ConnectionResetError):
            record['errors'].append('client_disconnected')
        except (OSError, ValueError, TypeError, AttributeError, OverflowError, RecursionError, http.client.HTTPException):
            record['errors'].append('gateway_transport_error')
            if not record['output_started']:
                self.error_reply(502, 'gateway_transport_error')
            else:
                self.stream_error('upstream_interrupted')
        finally:
            record['total_latency_ms'] = round((time.monotonic() - started) * 1000, 3)
            self.server.record(record)
            self.close_connection = True

    def route(self, body, record, deadline, body_bytes):
        model = body['model']
        if model == DEFAULT_ALIAS:
            record['request_alias'] = DEFAULT_ALIAS
            model = self.server.default_route
        record.update(decision_called=False, decision_status='not_applicable')
        if model in FULL_ONLY_ROUTES and self.server.edition != 'full':
            record.update(requestmodel=model, decision_status='model_unavailable_in_lite')
            record['errors'].append('model_unavailable_in_lite')
            self.error_reply(400, 'model_unavailable_in_lite')
            return
        config = self.server.config
        enabled = [c for c in config['candidates'] if c['enabled']]
        direct = None if model in ROUTES else next((c for c in enabled if model in (c['id'], c['route'])), None)
        if not direct and model not in ROUTES:
            record['errors'].append('unknown_model')
            self.error_reply(400, 'unknown_model')
            return
        record['requestmodel'] = model  # Only operator-defined public identifiers.
        prepared_at = time.monotonic()
        if model == stage_policy.MODEL_ID:
            # Pick a tier only. Sending the legacy backend route to 4001 would
            # bypass enabled candidates, transport health, and fallback budgets.
            record.update(decision_model=None, decision_threshold=None, decision_policy='stage_router_0.2.0')
            try:
                pick = stage_policy.select(self.path, body, config['policy']['default_tier'], deadline)
            except (ValueError, stage_policy.PickerUnavailable) as exc:
                invalid = isinstance(exc, ValueError)
                code = 'invalid_policy_request' if invalid else 'policy_unavailable'
                record['decision_status'] = code
                record['errors'].append(code)
                self.error_reply(400 if invalid else 503, code)
                return
            count = pick['image_count']
            visual, images = count > 0, []
            record.update(decision_status='policy_' + pick['source'], policy_confidence=pick['confidence'],
                          image_count=count, decision_image_count=0, unseen_image_count=count,
                          decision_image_policy='not_applicable', state_prepare_ms=0)
            routing_started = prepared_at
        else:
            image_diagnostics = {}
            state, images, visual, unavailable = task_state(body, image_diagnostics)
            record['state_prepare_ms'] = round((time.monotonic() - prepared_at) * 1000, 3)
            record.update(image_diagnostics)
            record['decision_model'] = self.server.decision_model if model in FULL_ONLY_ROUTES else None
            record['decision_threshold'] = self.server.decision_threshold if model == DECISION_ROUTE else None
            routing_started = time.monotonic()
        record['input_shape'] = {'body_bytes': body_bytes,
                                 'message_count': len(body.get('messages', body.get('input', []))) if isinstance(body.get('messages', body.get('input', [])), list) else 1,
                                 'has_images': visual, 'decision_images': len(images)}
        needs_tools = bool(body.get('tools') or body.get('functions'))
        executor_body = body
        if direct:
            tier, candidates = direct['tier'], [direct]
        else:
            if model == SYNERGY_MODEL:
                decision_state = dict(state)
                decision_state['evidence'] = list(state['evidence'])
                for message in reversed(body.get('messages') or []):
                    if isinstance(message, dict) and message.get('role') == 'assistant':
                        text = message_text(message)
                        if text:
                            decision_state['evidence'].append({'kind': 'latest_executor_state', 'content': text[-2000:]})
                        break
                tier = self.decide(decision_state, images, unavailable, record, deadline, consultation=True)
            elif model == DECISION_ROUTE:
                tier = self.decide(state, images, unavailable, record, deadline)
            elif model == stage_policy.MODEL_ID:
                tier = pick['tier']
            else:
                tier = model.removeprefix('switchyard-')
            # Both automatic modes share the same candidate filters and budgets.
            eligible = [c for c in enabled
                        if (not visual or 'image' in c['input_modalities'])
                        and (not needs_tools or c['tool_calls'])]
            if model == SYNERGY_MODEL:
                # A fallback tier from a failed scorer is never advice consent.
                # Cheap executors keep the exact history prefix for prompt caching.
                verdict = tier if record['decision_status'] == 'model_choice' else None
                record['consult_verdict'] = verdict
                record['routing_latency_ms'] = round((time.monotonic() - routing_started) * 1000, 3)
                if summary_request(record):
                    record['consult_decision'] = 'not_applicable'
                elif verdict is None:
                    record['consult_decision'] = 'skipped'
                    record['advisor'] = {'requested': False, 'skipped': 'decision_unavailable'}
                elif verdict == 'capable':
                    record['consult_decision'] = 'advisor'
                    record['consult_trigger'] = 'executor_gave_up' if executor_gave_up(body) else 'advisor_choice'
                    advisor_started = time.monotonic()
                    executor_body = self.consult_advisor(body, record, deadline, eligible)
                    record['advisor']['total_ms'] = round((time.monotonic() - advisor_started) * 1000, 3)
                    if not record['advisor'].get('requested'):
                        record['consult_decision'] = 'skipped'
                else:
                    record['consult_decision'] = 'not_needed'
                tier = 'efficient'
            candidates = sorted([c for c in eligible if c['tier'] == tier], key=lambda c: c['priority'])
            allow_cross = ((model in AUTO_ROUTES and config['policy'].get('auto_cross_tier_fallback') is True) or
                           (model == SYNERGY_MODEL and self.server.synergy_cross_tier_fallback is True))
            if allow_cross:
                candidates += sorted([c for c in eligible if c['tier'] != tier], key=lambda c: c['priority'])
        # Transport health can reorder a tier, never turn a fallback into a
        # first-choice full-context upgrade while cheap executors are present.
        candidates.sort(key=lambda c: (c['tier'] != tier, self.server.transport_demoted(c['id'])))
        candidates = candidates[:config['policy']['max_total_attempts']]
        record['tier'] = tier
        if 'routing_latency_ms' not in record:
            record['routing_latency_ms'] = round((time.monotonic() - routing_started) * 1000, 3)
        record['selectedtier'] = None
        record['cross_tier_fallback'] = False
        # Each fallback uses the same tool IDs. Normalize the outbound copy
        # once before changing the model field for each candidate.
        outbound = normalize_tool_ids(executor_body)
        # One attempt per candidate. Never stack retries on a caller's retries.
        for candidate in candidates:
            if time.monotonic() >= deadline or record['output_started']:
                break
            if record.get('request_kind') == 'compaction' and select.select([self.connection], [], [], 0)[0] and self.connection.recv(1, socket.MSG_PEEK) == b'':
                record['errors'].append('client_disconnected')
                return
            if candidate['tier'] != tier and executor_body is not body:
                # A separately authorized full-context fallback is not a cheap
                # executor. It receives the original request without advice.
                outbound = normalize_tool_ids(body)
                executor_body = body
            if self.attempt_candidate(candidate, outbound, record, deadline, direct) == 'done':
                return
        exhausted_code = 'compaction_unavailable' if record.get('request_kind') == 'compaction' else 'candidate_pool_exhausted'
        self.error_reply(502, exhausted_code)
        record['errors'].append(exhausted_code)

    def decide(self, state, images, unavailable, record, deadline, consultation=False):
        """One local model decision, shared by the auto and synergy entries."""
        record['decision_policy'] = advisor_choice.POLICY if consultation else direct_choice.POLICY
        if consultation:
            record['decision_threshold'] = None
        if unavailable:
            record['decision_status'] = 'visual_bypass'
            record['errors'].append('visual_unavailable')
            return 'capable'
        try:
            queued = time.monotonic()
            # A slow/failed decision must leave time for business execution.
            decision_deadline = min(deadline - min(5, max(0, deadline - queued) / 4),
                                    queued + self.server.decision_timeout)
            queue_wait = max(0, min(DECISION_QUEUE_WAIT, decision_deadline - queued))
            acquired = self.server.decision_lock.acquire(timeout=queue_wait)
            record['decision_queue_ms'] = round((time.monotonic() - queued) * 1000, 3)
            if not acquired:
                raise TimeoutError('decision_queue_timeout')
            try:
                remaining = decision_deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError('decision_queue_timeout')
                call_started = time.monotonic()
                if call_started < self.server.decision_retry_at:
                    record['decision_status'] = 'cooldown_fallback'
                    record['decision_error'] = 'decision_recently_unavailable'
                    record['errors'].append('decision_unavailable')
                    return 'capable'
                record['decision_called'] = True
                busy_until = None
                try:
                    while True:
                        remaining = decision_deadline - time.monotonic()
                        if remaining <= 0:
                            raise TimeoutError('decision_timeout')
                        try:
                            choice = (advisor_choice if consultation else direct_choice).evaluate(
                                state, endpoint=self.server.decision_endpoint,
                                timeout=remaining, images=images or None)
                            break
                        except ValueError as exc:
                            # A timed-out predecessor can still occupy the only
                            # model slot. Give that slot a short chance to clear.
                            if str(exc) != 'estimator_http_429':
                                raise
                            now = time.monotonic()
                            if busy_until is None:
                                busy_until = min(decision_deadline, now + DECISION_BUSY_WAIT)
                            if busy_until - now < .5:
                                raise
                            record['decision_busy_retries'] = record.get('decision_busy_retries', 0) + 1
                            time.sleep(.5)
                except (ValueError, OSError, http.client.HTTPException) as exc:
                    detail = str(exc)
                    if detail in ('estimator_timeout', 'decision_timeout', 'estimator_http_429',
                                  'estimator_unavailable_or_transport_error') or detail.startswith('estimator_http_5'):
                        self.server.decision_retry_at = time.monotonic() + DECISION_RECOVERY_DELAY
                    raise
                finally:
                    record['decision_call_ms'] = round((time.monotonic() - call_started) * 1000, 3)
            finally:
                self.server.decision_lock.release()
            probabilities = choice['raw_probabilities']
            record['decision_status'] = 'model_choice'
            record['probabilities'] = probabilities
            if consultation:
                return choice['suggested_action']
            return 'capable' if probabilities['capable'] >= self.server.decision_threshold else 'efficient'
        except (ValueError, OSError, TypeError, OverflowError, RecursionError, http.client.HTTPException, KeyError) as exc:
            record['decision_status'] = 'call_failed' if record['decision_called'] else 'queue_timeout'
            detail = str(exc)
            if detail in ('estimator_timeout', 'decision_timeout', 'decision_queue_timeout',
                          'estimator_unavailable_or_transport_error') or (detail.startswith('estimator_http_') and detail[15:].isdigit() and len(detail[15:]) == 3):
                record['decision_error'] = detail
            else:
                record['decision_error'] = 'invalid_decision_response'
            record['errors'].append('decision_unavailable')
            return 'capable'

    def consult_advisor(self, body, record, deadline, eligible):
        """Ask the capable tier for advice on a compact context; never execute.

        Returns the business body with the advice appended as one extra
        message for the cheap executor. On any failure, budget exhaustion or
        non-chat protocol the original body is returned unchanged, so the cheap
        model still answers and nothing is lost.
        """
        info = {'requested': False}
        record['advisor'] = info
        if self.server.edition != 'full' or self.server.advisor_enabled is not True:
            info['skipped'] = 'advisor_disabled'
            return body
        if self.path != '/v1/chat/completions' or not isinstance(body.get('messages'), list):
            info['skipped'] = 'protocol'
            return body
        if not any(c['tier'] == 'efficient' for c in eligible):
            info['skipped'] = 'no_efficient_candidate'
            return body
        advisors = advisor_order([c for c in eligible if c['tier'] == 'capable'],
                                 self.server.advisor_prefer)
        if not advisors:
            info['skipped'] = 'no_capable_candidate'
            return body
        started = time.monotonic()
        # Filtering, lock queueing and all advisor fallbacks share one deadline.
        limit = min(started + (deadline - started) / 2, started + self.server.advisor_timeout)
        try:
            from .privacy import sanitize, PrivacyError
            settings = runtime_config.validate_privacy(self.server.advisor_privacy)
            if not settings['enabled']:
                info['privacy'] = {'status': 'disabled'}
                info['skipped'] = 'privacy_disabled'
                return body
            prompt, metadata = sanitize(
                advisor_messages(body, self.server.advisor_context_chars), settings,
                space=settings['default_space'], deadline=min(limit, started + settings['timeout_seconds']),
                root=self.server.privacy_root)
            if metadata.get('status') != 'sanitized':
                raise PrivacyError('privacy_failed')
            info['privacy'] = metadata
            info['context_chars'] = sum(len(m['content']) for m in prompt)
            usd = advisor_budget.reserve_usd(prompt, self.server.advisor_max_tokens)
        except Exception as exc:
            # Do not leak exception text or proceed with an unfiltered excerpt.
            code = getattr(exc, 'code', None)
            if code not in ('privacy_deadline_exceeded', 'privacy_input_too_large', 'privacy_invalid_messages',
                            'privacy_store_unavailable', 'privacy_unsafe_store', 'privacy_space_changed',
                            'privacy_store_key_missing', 'privacy_store_key_invalid', 'privacy_store_corrupt'):
                code = 'privacy_failed'
            info.update(privacy={'status': 'failed', 'reason': code}, skipped='privacy_failed')
            return body
        info['hourly_ceiling_usd'] = usd
        for candidate in advisors:
            if time.monotonic() >= limit:
                break
            try:
                if 'synergy_request_no' not in record:
                    record['synergy_request_no'] = self.server.advisor_gate.request()
                _, refusal = self.server.advisor_gate.reserve(candidate['id'], usd)
            except (OSError, ValueError, KeyError, TypeError):
                info['skipped'] = 'advisor_ledger_unavailable'
                break
            if refusal:
                info['skipped'] = refusal
                break
            if time.monotonic() >= limit:
                break
            info['requested'] = True
            attempt = {'candidate': candidate['id'], 'model': candidate['model'], 'channel': candidate['channel'],
                       'reference_price_model': candidate['reference_price_model'], 'tier': 'capable',
                       'usage': None, 'status': None, 'role': 'advisor', 'ceiling_usd': usd}
            info.setdefault('attempts', []).append(attempt)
            t0 = time.monotonic()
            try:
                advice = advisor_call.read_advice(
                    self.server.backend, candidate['route'], prompt, self.server.advisor_max_tokens,
                    '', limit, attempt, next_frame, frame_info, completion_reason, safe_usage, merge_usage)
                if advice:
                    advice.encode('utf-8')
            except (OSError, ValueError, http.client.HTTPException, AttributeError, TypeError,
                    KeyError, IndexError, RecursionError, OverflowError):
                advice = None
                attempt['error'] = attempt.get('error') or 'advisor_unavailable'
            finally:
                attempt['latency_ms'] = round((time.monotonic() - t0) * 1000, 3)
            if advice:
                info['used'] = candidate['id']
                info['advice_chars'] = len(advice)
                # Only a successful sanitized exchange can be persisted. A path
                # or an enabled advisor alone is not transcript consent.
                if self.server.advisor_transcript_enabled is True and self.server.advisor_transcript:
                    advisor_transcript.append_transcript(
                        self.server.advisor_transcript, record, candidate, prompt, advice,
                        lock=self.server.advisor_transcript_lock)
                else:
                    info['transcript'] = {'status': 'disabled'}
                return insert_advice(body, advice)
        info['skipped'] = info.get('skipped') or 'advisor_failed'
        return body

    def attempt_candidate(self, candidate, outbound, record, deadline, direct):
        """Run one upstream attempt for one candidate.

        Returns 'done' once a response is committed to the client and 'retry'
        when the caller may move on to the next candidate. Output already sent
        is never replayed; the deadline is the only other stop condition.
        """
        record['selectedcandidate'] = candidate['id']
        attempt = {'candidate': candidate['id'], 'model': candidate['model'],
                   'channel': candidate['channel'], 'reference_price_model': candidate['reference_price_model'],
                   'tier': candidate['tier'], 'usage': None, 'status': None}
        record['attempts'].append(attempt)
        record['selectedtier'] = candidate['tier']
        if candidate['tier'] != record['tier']:
            record['cross_tier_fallback'] = True
        attempt_started = time.monotonic()
        summary = record.get('request_kind') == 'compaction'
        if summary:
            deadline = min(deadline, attempt_started + self.server.compaction_attempt_timeout)
            attempt['budget_ms'] = round((deadline-attempt_started)*1000)
        first_output_deadline = min(deadline, attempt_started + self.server.compaction_first_output_timeout) if summary else deadline
        connection = http.client.HTTPConnection(*self.server.backend,
                                                timeout=min(self.server.compaction_first_output_timeout if summary else self.server.first_byte_timeout, first_output_deadline-time.monotonic()))
        upstream_socket = [None]
        response = None
        def expire():
            try:
                sock = upstream_socket[0] or connection.sock
                if sock:
                    sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            connection.close()
        timer = threading.Timer(max(.001, deadline-time.monotonic()), expire)
        timer.daemon = True
        timer.start()
        try:
            payload = json.dumps({**outbound, 'model': candidate['route']}, ensure_ascii=False, allow_nan=False).encode()
            # The local backend owns credentials. Never relay a client header
            # collection (auth, cookies, extension headers or opaque identities).
            headers = {'Content-Type': 'application/json', 'Content-Length': str(len(payload)),
                       'Connection': 'close', 'Accept-Encoding': 'identity'}
            version = self.headers.get('Anthropic-Version', '')
            if self.path == '/v1/messages' and re.fullmatch(r'\d{4}-\d{2}-\d{2}', version):
                headers['Anthropic-Version'] = version
            connection.request('POST', self.path, body=payload, headers=headers)
            upstream_socket[0] = connection.sock
            response = connection.getresponse()
            attempt['headers_ms'] = round((time.monotonic() - attempt_started) * 1000, 3)
            attempt['status'] = response.status
            if not 200 <= response.status < 300:
                retryable = response.status in (401, 403, 408, 429) or response.status >= 500
                attempt['error'] = 'candidate_unavailable' if retryable else 'candidate_rejected'
                if retryable and not direct:
                    return 'retry'
                # Preserve actionable status codes, never vendor text, redirect
                # targets, cookies or headers which may echo backend secrets.
                record['output_started'] = True
                record['errors'].append(attempt['error'])
                self.error_reply(response.status if 400 <= response.status < 600 else 502, attempt['error'])
                return 'done'
            streaming = 'text/event-stream' in response.getheader('Content-Type', '').lower()
            if streaming:
                if summary:
                    return self.buffer_compaction(response, connection, upstream_socket, attempt, record, deadline, first_output_deadline, direct)
                # Before commitment only: wait at most first_byte_timeout for
                # real model content. Role/keep-alive frames do not commit.
                first_deadline = min(deadline, attempt_started + self.server.first_byte_timeout)
                pending = bytearray()
                finished = False
                content = ResponseContent()
                progress = False
                while True:
                    # Real reasoning is progress, not an answer. Keep it with
                    # this candidate while relay is still safe, then flush it
                    # by the normal first-output budget instead of killing a
                    # legitimately long reasoning phase.
                    read_deadline = (min(deadline, time.monotonic() + self.server.stream_idle_timeout)
                                     if progress else first_deadline)
                    sock = upstream_socket[0] or connection.sock
                    if sock:
                        sock.settimeout(max(.001, read_deadline - time.monotonic()))
                    frame = next_frame(response, read_deadline)
                    if frame is None:
                        raise ValueError('empty_stream')
                    pending.extend(frame)
                    terminal, error, usage = frame_info(frame)
                    record_completion(frame, attempt)
                    if self.path == '/v1/chat/completions':
                        finished = chat_finished(frame, finished)
                    if error:
                        raise ValueError('first_event_error')
                    attempt['usage'] = merge_usage(attempt.get('usage'), safe_usage(usage))
                    committed = committed_frame(frame, content)
                    if terminal and not content.usable:
                        raise ValueError('empty_response')
                    if not progress:
                        data = '\n'.join(line[5:].lstrip() for line in frame.decode('utf-8').splitlines() if line.startswith('data:'))
                        progress = bool(data and data != '[DONE]' and stream_content(strict_json(data))[0])
                        if progress or committed:
                            attempt['first_progress_ms'] = round((time.monotonic() - attempt_started) * 1000, 3)
                    if len(pending) > MAX_FRAME and not progress:
                        raise ValueError('first_event_too_large')
                    if committed or (progress and (len(pending) > MAX_FRAME or time.monotonic() >= first_deadline)):
                        break
                # Output is committed: replace the selection timer with an
                # inactivity watchdog plus a long absolute ceiling.
                timer.cancel()
                stream_deadline = time.monotonic() + self.server.stream_total_timeout
                self.forward_headers(response, None)
                record['output_started'] = True
                self.wfile.write(pending)
                self.wfile.flush()
                attempt['first_output_ms'] = round((time.monotonic() - attempt_started) * 1000, 3)
                attempt['usage'] = merge_usage(attempt.get('usage'), safe_usage(usage))
                try:
                    while not terminal:
                        sock = upstream_socket[0] or connection.sock
                        if sock:
                            sock.settimeout(max(.001, min(self.server.stream_idle_timeout, stream_deadline - time.monotonic())))
                        frame = next_frame(response, stream_deadline)
                        if frame is None:
                            raise ValueError('truncated_stream')
                        terminal, error, usage = frame_info(frame)
                        record_completion(frame, attempt)
                        if error:
                            attempt['error'] = 'upstream_inband_error'
                            record['errors'].append('upstream_inband_error')
                            self.stream_error('upstream_inband_error')
                            return 'done'
                        if self.path == '/v1/chat/completions':
                            finished = chat_finished(frame, finished)
                        committed_frame(frame, content)
                        if terminal and not error and not content.usable:
                            raise ValueError('empty_response')
                        self.wfile.write(frame)
                        self.wfile.flush()
                        if usage:
                            attempt['usage'] = merge_usage(attempt.get('usage'), safe_usage(usage))
                    record['transport_succeeded'] = not bool(attempt.get('error'))
                    return 'done'
                except (OSError, ValueError, TypeError, AttributeError, RecursionError, http.client.HTTPException) as exc:
                    code = 'missing_finish_reason' if str(exc) == 'missing_finish_reason' else 'stream_interrupted'
                    attempt['error'] = code
                    record['transport_succeeded'] = False
                    record['errors'].append(code)
                    self.server.mark_transport_interrupted(candidate['id'])
                    self.stream_error('upstream_interrupted')
                    return 'done'
            data = response.read(MAX_REQUEST + 1)
            if len(data) > MAX_REQUEST:
                raise ValueError('response_too_large')
            if response.length not in (None, 0):
                raise ValueError('truncated_response')
            # A nonstream HTTP 200 error object is not a successful completion.
            value = strict_json(data)
            if not isinstance(value, dict) or value.get('error'):
                raise ValueError('upstream_error_body')
            attempt['usage'] = safe_usage(value.get('usage'))
            reason = completion_reason(value)
            if reason:
                attempt['finish_reason'] = reason
            if reason in ('failed', 'incomplete', 'max_output_tokens') or value.get('status') in ('failed', 'incomplete'):
                raise ValueError('incomplete_response')
            content = ResponseContent()
            content.observe(value)
            if not content.usable:
                raise ValueError('empty_response')
            if summary and (content.tools or not content.visible or reason not in ('stop', 'end_turn', 'stop_sequence')):
                raise ValueError('incomplete_response')
            self.forward_headers(response, len(data))
            record['output_started'] = True
            self.wfile.write(data)
            record['transport_succeeded'] = True
            return 'done'
        except (OSError, ValueError, TypeError, AttributeError, RecursionError, http.client.HTTPException) as exc:
            code = str(exc) if str(exc) in ('empty_response', 'empty_stream', 'incomplete_response',
                'incomplete_sse_frame', 'missing_finish_reason') else None
            attempt['error'] = attempt.get('error') or code or ('compaction_candidate_interrupted' if summary else 'upstream_unavailable')
            if record['output_started']:
                self.server.mark_transport_interrupted(candidate['id'])
                raise
            return 'retry'
        finally:
            timer.cancel()
            attempt['latency_ms'] = round((time.monotonic() - attempt_started) * 1000, 3)
            if response is not None:
                response.close()
            connection.close()

    def buffer_compaction(self, response, connection, socket_ref, attempt, record, deadline, first_deadline, direct):
        """Summary-only transaction: never expose failed candidate output."""
        pending = bytearray()
        finished = generated = visible = False
        reason = None
        while True:
            active_deadline = deadline if generated else first_deadline
            sock = socket_ref[0] or connection.sock
            if sock:
                sock.settimeout(max(.001, active_deadline-time.monotonic()))
            # No response bytes have been sent, so ordinary write failure cannot
            # reveal cancellation. Detect client EOF without consuming a body.
            if select.select([self.connection], [], [], 0)[0] and self.connection.recv(1, socket.MSG_PEEK) == b'':
                attempt['error'] = 'client_disconnected'
                record['errors'].append('client_disconnected')
                return 'done'
            frame = next_frame(response, active_deadline)
            if frame is None:
                attempt['error'] = 'compaction_truncated'
                return 'retry'
            pending.extend(frame)
            if len(pending) > MAX_FRAME * 32:  # 8 MiB total, held only in memory
                attempt['error'] = 'compaction_response_too_large'
                return 'retry'
            terminal, error, usage = frame_info(frame)
            record_completion(frame, attempt)
            if usage:
                attempt['usage'] = merge_usage(attempt.get('usage'), safe_usage(usage))
            if error:
                attempt['error'] = 'compaction_upstream_error'
                return 'retry'
            if self.path == '/v1/chat/completions':
                finished = chat_finished(frame, finished)
            text = '\n'.join(line[5:].lstrip() for line in frame.decode('utf-8').splitlines() if line.startswith('data:'))
            if text and text != '[DONE]':
                value = strict_json(text)
                new_generated, new_visible, tools = stream_content(value)
                generated |= new_generated
                visible |= new_visible
                if tools:
                    attempt['error'] = 'compaction_tool_output'
                    return 'retry'
            reason = attempt.get('finish_reason', reason)
            if terminal:
                break
        # A terminal frame alone is not a usable checkpoint; truncated/filtered
        # summaries and tool finishes never replace the original history.
        if not visible or reason not in ('stop', 'end_turn', 'stop_sequence'):
            attempt['error'] = 'compaction_incomplete_summary'
            return 'retry'
        self.forward_headers(response, len(pending))
        record['output_started'] = True
        self.wfile.write(pending)
        self.wfile.flush()
        record['transport_succeeded'] = True
        return 'done'

    def forward_headers(self, response, length):
        self.send_response(response.status)
        streaming = 'text/event-stream' in response.getheader('Content-Type', '').lower()
        self.send_header('Content-Type', 'text/event-stream' if streaming else 'application/json')
        if length is not None:
            self.send_header('Content-Length', str(length))
        self.send_header('Connection', 'close')
        self.end_headers()

    def stream_error(self, code):
        # Emit a fixed, explicit transport error rather than provider text.
        error = {'type': 'error', 'error': {'type': 'gateway_error', 'code': code,
                 'message': 'upstream connection interrupted (' + code + ')'}}
        # All three protocols accept an explicit error event; never synthesize DONE.
        try:
            self.wfile.write(b'event: error\ndata: ' + json.dumps(error).encode() + b'\n\n')
            self.wfile.flush()
        except OSError:
            pass


def main(argv=None):
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=4000)
    parser.add_argument('--edition', choices=('lite', 'full'), default='lite')
    parser.add_argument('--deployment-revision', metavar='HEX', help='Supervisor deployment fingerprint')
    parser.add_argument('--backend', default='http://127.0.0.1:4001')
    parser.add_argument('--decision-endpoint', default='http://127.0.0.1:8321')
    parser.add_argument('--pools', default=str(root / 'config' / 'candidate-pools.toml'))
    parser.add_argument('--decision-log', default=str(root / 'logs' / 'decisions.jsonl'))
    parser.add_argument('--decision-config', type=Path, help='Optional Full decision model metadata (TOML)')
    parser.add_argument('--runtime-config', type=Path, default=root / 'router-runtime.local.json')
    parser.add_argument('--advisor-state', default=None, help='协同模式顾问调用账本（持久化）')
    parser.add_argument('--advisor-transcript', default=None, help='脱敏顾问问答的本地路径（还需显式启用转录）')
    args = parser.parse_args(argv)
    if args.deployment_revision is not None and not re.fullmatch(r'[a-fA-F0-9]{1,128}', args.deployment_revision):
        parser.error('--deployment-revision must be 1–128 hexadecimal digits')
    decision_model = None
    try:
        if args.edition == 'full' and args.decision_config:
            with args.decision_config.open('rb') as source:
                decision_model = tomllib.load(source)['model']['repository'].split('/')[-1]
        runtime = runtime_config.load(args.runtime_config)
        if args.edition == 'lite' and runtime['default_route'] in FULL_ONLY_ROUTES:
            parser.error('default_route_unavailable_in_lite')
        server = Gateway(('127.0.0.1', args.port), args.pools, args.backend, args.decision_endpoint,
                         args.decision_log, edition=args.edition, decision_model=decision_model,
                         advisor_state=args.advisor_state, advisor_transcript=args.advisor_transcript,
                         **runtime_config.kwargs(runtime))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
        parser.error('gateway startup failed; check local settings, file permissions and port')
    runtime_config.apply_extra(server, runtime)
    server.config_revision = args.deployment_revision or runtime_config.revision(server.config, runtime_config.effective(server))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == '__main__':
    main()
