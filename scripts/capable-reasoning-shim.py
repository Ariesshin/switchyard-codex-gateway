#!/usr/bin/env python3
"""在 CLIProxyAPI 前面补齐 reasoning_content 的本地垫片。

为什么需要它
------------
capable 层的上游是 Codex，它不产出 reasoning_content（各种 reasoning 参数下实测都为空）。
客户端因此把这一轮的 assistant 消息存成「没有 reasoning」。而 efficient 层的
deepseek-v4.1-flash 是思考模型，它对**以工具结果结尾的续轮**有一条硬要求：
发出工具调用的那条 assistant 消息必须带上 reasoning_content。于是「capable 轮之后紧跟
一次被路由到 efficient 的工具续轮」就会 400：

    The `reasoning_content` in the thinking mode must be passed back to the API.

本垫片夹在 Switchyard 和 CLIProxyAPI 之间，只做一件事：把响应里空的 reasoning_content
填成一个占位值（默认 "0"），让客户端有值可存、可回传。请求方向原样透传，不做改动。

    ./scripts/capable-reasoning-shim.py                       # 127.0.0.1:8318 -> 127.0.0.1:8317
    ./scripts/capable-reasoning-shim.py --port 8318 --upstream http://127.0.0.1:8317

routes.toml 里 [llm_clients.cliproxy] 的 base_url 要指向本垫片（默认 8318），
由 launchd 代理 com.local.capable-shim 常驻。只依赖 Python 3 标准库。
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# 占位值：只要求非空，上游就会接受回传。想换成别的字符串改这里即可。
PLACEHOLDER = "0"

HOP_BY_HOP = {"host", "content-length", "connection", "keep-alive",
              "transfer-encoding", "te", "trailer", "upgrade", "proxy-authorization"}


def patch_message(payload: bytes) -> bytes:
    """非流式响应：把空的 reasoning_content 填上占位值。"""
    try:
        data = json.loads(payload)
    except Exception:
        return payload
    if not isinstance(data, dict):
        return payload
    changed = False
    for choice in data.get("choices") or []:
        msg = choice.get("message") if isinstance(choice, dict) else None
        if isinstance(msg, dict) and not msg.get("reasoning_content"):
            msg["reasoning_content"] = PLACEHOLDER
            changed = True
    return json.dumps(data, ensure_ascii=False).encode() if changed else payload


def patch_stream_line(line: bytes) -> bytes:
    """流式响应：在首个带 delta 的分片里补一个 reasoning_content。"""
    if not line.startswith(b"data:"):
        return line
    raw = line[5:].strip()
    if not raw or raw == b"[DONE]":
        return line
    try:
        data = json.loads(raw)
    except Exception:
        return line
    if not isinstance(data, dict):
        return line
    for choice in data.get("choices") or []:
        delta = choice.get("delta") if isinstance(choice, dict) else None
        if isinstance(delta, dict) and not delta.get("reasoning_content"):
            delta["reasoning_content"] = PLACEHOLDER
            return b"data: " + json.dumps(data, ensure_ascii=False).encode() + b"\n"
    return line


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    upstream = "http://127.0.0.1:8317"

    def log_message(self, fmt, *args):
        # 静默：访问日志交给 launchd 重定向，不额外刷屏
        pass

    def _handle(self, method: str) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None

        req = urllib.request.Request(self.upstream + self.path, data=body, method=method)
        for key, value in self.headers.items():
            if key.lower() not in HOP_BY_HOP:
                req.add_header(key, value)

        try:
            resp = urllib.request.urlopen(req, timeout=900)
        except urllib.error.HTTPError as exc:
            resp = exc
        except Exception as exc:
            self.send_error(502, f"upstream unreachable: {exc}")
            return

        ctype = resp.headers.get("Content-Type", "")

        if "text/event-stream" in ctype:
            self.send_response(resp.status)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            injected = False
            try:
                for line in resp:
                    if not injected and line.startswith(b"data:"):
                        patched = patch_stream_line(line)
                        injected = patched != line
                        line = patched
                    self.wfile.write(line)
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            return

        data = resp.read()
        if "json" in ctype or self.path.endswith("/chat/completions"):
            data = patch_message(data)
        self.send_response(resp.status)
        self.send_header("Content-Type", ctype or "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if method != "HEAD":
            self.wfile.write(data)

    def do_GET(self):    self._handle("GET")
    def do_POST(self):   self._handle("POST")
    def do_PUT(self):    self._handle("PUT")
    def do_DELETE(self): self._handle("DELETE")
    def do_HEAD(self):   self._handle("HEAD")


def main() -> int:
    ap = argparse.ArgumentParser(description="CLIProxyAPI reasoning_content 垫片")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8318, help="监听端口（routes.toml 指向它）")
    ap.add_argument("--upstream", default="http://127.0.0.1:8317", help="CLIProxyAPI 地址")
    args = ap.parse_args()

    Handler.upstream = args.upstream.rstrip("/")
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"capable reasoning shim: {args.host}:{args.port} -> {Handler.upstream}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
