"""Explicit summary-call recognition and bounded summary validation."""

COMPACTION_INSTRUCTION = (
    'Summarize this conversation for a handoff. Preserve the goal, constraints, '
    'decisions, work completed, unresolved questions and the next action. '
    'Return only the summary. Do not call tools.'
)


def is_compaction(body):
    messages = body.get('messages', body.get('input'))
    if not isinstance(messages, list) or not messages:
        return False
    last = messages[-1]
    if not isinstance(last, dict) or last.get('role') != 'user':
        return False
    text = last.get('content')
    if isinstance(text, list):
        if not all(isinstance(b, dict) and b.get('type') in ('text', 'input_text') and isinstance(b.get('text'), str) for b in text):
            return False
        text = ''.join(b['text'] for b in text)
    return text == COMPACTION_INSTRUCTION


def stream_content(value):
    """Return generated text/reasoning presence and tool use, not metadata."""
    generated = False
    visible = False
    tools = False
    for c in value.get('choices') or []:
        delta = c.get('delta') or {}
        visible |= bool(delta.get('content'))
        generated |= bool(delta.get('content') or delta.get('reasoning_content') or delta.get('reasoning'))
        tools |= bool(delta.get('tool_calls') or delta.get('function_call'))
    kind = value.get('type')
    if kind in ('response.output_text.delta', 'response.reasoning_summary_text.delta', 'response.reasoning_text.delta'):
        generated |= bool(value.get('delta'))
        visible |= kind == 'response.output_text.delta' and bool(value.get('delta'))
    delta = value.get('delta') or {}
    if kind == 'content_block_delta':
        generated |= bool(delta.get('text') or delta.get('thinking'))
        visible |= delta.get('type') == 'text_delta' and bool(delta.get('text'))
    tools |= kind in ('response.function_call_arguments.delta', 'response.function_call_arguments.done')
    if kind in ('response.output_item.added', 'response.output_item.done'):
        tools |= (value.get('item') or {}).get('type') == 'function_call'
    if kind == 'content_block_start':
        tools |= (value.get('content_block') or {}).get('type') == 'tool_use'
    return generated, visible, tools
