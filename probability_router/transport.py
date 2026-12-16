"""Bounded local estimator transport: no proxies, redirects, auth, or fallback."""

import http.client
import ipaddress
import io
import math
import socket
import time
from urllib.parse import urlsplit

from .core import ContractError, MAX_RESPONSE_BYTES, strict_json


def validate_endpoint(endpoint):
    try:
        if not isinstance(endpoint, str) or len(endpoint) > 256:
            raise ValueError
        if any(ord(c) <= 32 or ord(c) >= 127 for c in endpoint):
            raise ValueError
        parsed = urlsplit(endpoint)
        if (parsed.scheme != "http" or parsed.username is not None or
                parsed.password is not None or parsed.path not in ("", "/") or
                parsed.query or parsed.fragment):
            raise ValueError
        host = parsed.hostname
        port = 80 if parsed.port is None else parsed.port
        if not 1 <= port <= 65535:
            raise ValueError
        if host == "localhost":
            host = "127.0.0.1"  # Never consult DNS or /etc/hosts.
        address = ipaddress.ip_address(host)
        if not address.is_loopback or (address.version == 6 and address != ipaddress.IPv6Address("::1")):
            raise ValueError
        return host, port
    except (TypeError, ValueError):
        raise ContractError("endpoint_must_be_plain_http_loopback") from None


def validate_timeout(timeout):
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 120:
        raise ContractError("timeout_must_be_finite_between_zero_and_120")
    return timeout


class _DeadlineReader(io.RawIOBase):
    def __init__(self, sock, deadline):
        super().__init__()
        self.sock, self.deadline = sock, deadline
        # makefile owns the socket reference, including Connection: close responses.
        self.raw = sock.makefile("rb", buffering=0)

    def readable(self):
        return True

    def readinto(self, buffer):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        self.sock.settimeout(remaining)
        return self.raw.readinto(buffer)

    def close(self):
        try:
            self.raw.close()
        finally:
            super().close()


class _DeadlineSocket:
    def __init__(self, sock, deadline):
        self.sock, self.deadline = sock, deadline

    def __getattr__(self, name):
        return getattr(self.sock, name)

    def makefile(self, mode):
        return io.BufferedReader(_DeadlineReader(self.sock, self.deadline))

    def sendall(self, data):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        self.sock.settimeout(remaining)
        self.sock.sendall(data)


class _DeadlineConnection(http.client.HTTPConnection):
    def __init__(self, host, port, timeout, deadline):
        super().__init__(host, port, timeout=timeout)
        self.deadline = deadline

    def connect(self):
        super().connect()
        self.sock = _DeadlineSocket(self.sock, self.deadline)


def post_request(endpoint, payload, timeout):
    host, port = validate_endpoint(endpoint)
    validate_timeout(timeout)
    deadline = time.monotonic() + timeout
    connection = _DeadlineConnection(host, port, timeout, deadline)
    response = None
    try:
        connection.request("POST", "/v1/systemone", body=payload, headers={
            "Content-Type": "application/json", "Accept": "application/json",
            "Connection": "close",
        })
        response = connection.getresponse()
        if response.status != 200:
            # Retain a bounded, non-sensitive status for routing diagnostics.
            raise ContractError(f"estimator_http_{response.status}")
        content_type = response.getheader("Content-Type", "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            raise ContractError("estimator_invalid_content_type")
        length = response.getheader("Content-Length")
        if length is not None:
            try:
                length = int(length)
            except ValueError:
                raise ContractError("estimator_invalid_content_length") from None
            if not 0 <= length <= MAX_RESPONSE_BYTES:
                raise ContractError("estimator_response_too_large")
        body = bytearray()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            # The deadline-aware reader also covers status and header reads.
            chunk = response.read1(min(8192, MAX_RESPONSE_BYTES + 1 - len(body)))
            if not chunk:
                break
            body.extend(chunk)
            if len(body) > MAX_RESPONSE_BYTES:
                raise ContractError("estimator_response_too_large")
        if time.monotonic() > deadline:
            raise TimeoutError
        if length is not None and len(body) != length:
            raise ContractError("estimator_truncated_response")
        try:
            text = body.decode("utf-8")
        except UnicodeError:
            raise ContractError("estimator_invalid_encoding") from None
        return strict_json(text)
    except (TimeoutError, socket.timeout):
        raise ContractError("estimator_timeout") from None
    except (OSError, http.client.HTTPException):
        raise ContractError("estimator_unavailable_or_transport_error") from None
    finally:
        if response is not None:
            response.close()
        connection.close()
