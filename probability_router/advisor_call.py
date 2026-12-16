"""Read one tool-free advisory response with a strict wall-clock deadline."""
import http.client
import json
import socket
import threading
import time


def read_advice(backend, route, messages, max_tokens, _authorization, deadline, attempt,
                frame_reader, frame_info, completion_reason, safe_usage, merge_usage):
    connection = http.client.HTTPConnection(*backend, timeout=max(.001, deadline-time.monotonic()))
    socket_ref = [None]
    def expire():
        try:
            sock = socket_ref[0] or connection.sock
            if sock:
                sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        connection.close()
    timer = threading.Timer(max(.001, deadline-time.monotonic()), expire)
    timer.daemon = True
    timer.start()
    response = None
    try:
        request = {'model': route, 'messages': messages, 'stream': True,
                   'stream_options': {'include_usage': True},
                   'max_tokens': max_tokens, 'reasoning_effort': 'low'}
        payload = json.dumps(request, ensure_ascii=False).encode()
        connection.request('POST', '/v1/chat/completions', payload,
                           {'Content-Type': 'application/json', 'Connection': 'close'})
        socket_ref[0] = connection.sock
        response = connection.getresponse()
        attempt['status'] = response.status
        if response.status != 200:
            attempt['error'] = 'advisor_unavailable'
            return None
        pieces, size, finish, terminal = [], 0, None, False
        if 'text/event-stream' not in response.getheader('Content-Type', ''):
            raw = response.read(256*1024+1)
            if len(raw) > 256*1024:
                raise ValueError('advisor_too_large')
            value = json.loads(raw)
            attempt['usage'] = safe_usage(value.get('usage'))
            choice = (value.get('choices') or [{}])[0]
            message = choice.get('message') or {}
            finish = completion_reason(value)
            attempt['finish_reason'] = finish
            if message.get('tool_calls') or message.get('function_call') or finish != 'stop':
                attempt['error'] = 'advisor_incomplete'
                return None
            advice = message.get('content')
            if not isinstance(advice, str) or not advice.strip():
                attempt['error'] = 'advisor_empty'
                return None
            return advice.strip()
        while not terminal:
            sock = socket_ref[0] or connection.sock
            if sock:
                sock.settimeout(max(.001, deadline-time.monotonic()))
            frame = frame_reader(response, deadline)
            if frame is None:
                raise ValueError('advisor_truncated')
            terminal, error, usage = frame_info(frame)
            attempt['usage'] = merge_usage(attempt.get('usage'), safe_usage(usage))
            if error:
                raise ValueError('advisor_stream_error')
            text = '\n'.join(line[5:].lstrip() for line in frame.decode().splitlines() if line.startswith('data:'))
            if not text or text == '[DONE]':
                continue
            value = json.loads(text)
            finish = completion_reason(value) or finish
            for choice in value.get('choices') or []:
                delta = choice.get('delta') or {}
                if delta.get('tool_calls') or delta.get('function_call'):
                    raise ValueError('advisor_tool_output')
                content = delta.get('content')
                if isinstance(content, str):
                    size += len(content.encode())
                    if size > 64*1024:
                        raise ValueError('advisor_too_large')
                    pieces.append(content)
        attempt['finish_reason'] = finish
        advice = ''.join(pieces).strip()
        if finish != 'stop' or not advice:
            attempt['error'] = 'advisor_incomplete' if finish != 'stop' else 'advisor_empty'
            return None
        return advice
    finally:
        timer.cancel()
        if response:
            response.close()
        connection.close()
