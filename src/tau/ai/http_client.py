"""Minimal stdlib HTTP client for provider requests, with SSE streaming and abort.

Replaces the OpenAI SDK's fetch layer. Only the pieces tau-ai's provider
adapters need: JSON POST, SSE streaming reads, response headers, abort.
"""

from __future__ import annotations

import http.client
import json
import socket
import ssl
from typing import Callable, Optional
from urllib.parse import urlparse

from .event_stream import AbortError


class HttpResponse:
    def __init__(self, status: int, headers: dict, raw):
        self.status = status
        self.headers = headers
        self._raw = raw

    def read(self) -> bytes:
        return self._raw.read()


def _normalize_headers(headers: dict) -> list:
    return [(k, v) for k, v in headers.items() if v is not None]


def request(
    method: str,
    url: str,
    headers: Optional[dict] = None,
    body=None,
    signal=None,
    timeout_ms: Optional[int] = None,
):
    """Perform a request and return HttpResponse with the full body read."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"unsupported URL scheme: {parsed.scheme}")
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query

    headers = dict(headers or {})
    if body is not None and "Content-Type" not in headers and "content-type" not in {k.lower() for k in headers}:
        headers["Content-Type"] = "application/json"
    payload = body if isinstance(body, (bytes, str)) else json.dumps(body)
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
        headers["Content-Length"] = str(len(payload))

    timeout = (timeout_ms / 1000) if timeout_ms else None
    conn = _connect(parsed, timeout)
    try:
        conn.request(method, path, body=payload, headers=headers)
        response = conn.getresponse()
        raw_headers = {k: v for k, v in response.getheaders()}
        data = response.read()
        return HttpResponse(response.status, raw_headers, _BytesIO(data))
    finally:
        conn.close()


class _BytesIO:
    def __init__(self, data: bytes):
        self._data = data
        self._pos = 0

    def read(self, n: int = -1) -> bytes:
        if n is None or n < 0:
            chunk = self._data[self._pos:]
            self._pos = len(self._data)
            return chunk
        chunk = self._data[self._pos:self._pos + n]
        self._pos += len(chunk)
        return chunk


class _CountedSendMixin:
    """Counts bytes handed to the socket so upload progress can be reported."""

    _on_upload = None

    def send(self, data):
        callback = self._on_upload
        if callback is not None:
            try:
                callback(len(data))
            except Exception:
                pass
        return super().send(data)


class _CountedHTTPConnection(_CountedSendMixin, http.client.HTTPConnection):
    pass


class _CountedHTTPSConnection(_CountedSendMixin, http.client.HTTPSConnection):
    pass


def _connect(parsed, timeout):
    if parsed.scheme == "https":
        context = ssl.create_default_context()
        conn = http.client.HTTPSConnection(parsed.hostname, parsed.port, timeout=timeout, context=context)
    else:
        conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=timeout)
    return conn


class StreamedRequest:
    """A streaming POST: yields decoded SSE events as bytes arrive.

    Usage:
        sr = StreamedRequest(...)
        for event in sr.events():
            ...
    Aborting the signal closes the socket, which interrupts the blocking read.
    """

    def __init__(
        self, url: str, headers: dict, body, signal=None, timeout_ms: Optional[int] = None,
        on_upload=None, on_receive=None,
    ):
        self._url = url
        self._headers = dict(headers)
        self._body = body if isinstance(body, (bytes, str)) else json.dumps(body)
        if isinstance(self._body, str):
            self._body = self._body.encode("utf-8")
        self._signal = signal
        self._timeout_ms = timeout_ms
        self._on_upload = on_upload
        self._on_receive = on_receive
        self._conn = None
        self._response = None

    def open(self):
        if getattr(self, "_opened", False):
            return
        self._opened = True
        from .sse import SseDecoder

        parsed = urlparse(self._url)
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        headers = dict(self._headers)
        headers["Content-Type"] = "application/json"
        headers["Accept"] = "text/event-stream"
        headers["Content-Length"] = str(len(self._body))

        if parsed.scheme == "https":
            context = ssl.create_default_context()
            self._conn = _CountedHTTPSConnection(
                parsed.hostname, parsed.port, timeout=(self._timeout_ms / 1000) if self._timeout_ms else None,
                context=context,
            )
        else:
            self._conn = _CountedHTTPConnection(
                parsed.hostname, parsed.port, timeout=(self._timeout_ms / 1000) if self._timeout_ms else None
            )
        self._conn._on_upload = self._on_upload
        if self._signal is not None:
            self._signal.addEventListener(self._close_socket)
        self._conn.request("POST", path, body=self._body, headers=headers)
        self._response = self._conn.getresponse()
        status = self._response.status
        resp_headers = {k: v for k, v in self._response.getheaders()}
        if status >= 400:
            body_text = ""
            try:
                body_text = self._response.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            self.close()
            from .provider_retry import ProviderError

            raise ProviderError(body_text or f"HTTP {status}", status=status, headers=resp_headers)
        self._decoder = SseDecoder()

    def _close_socket(self):
        try:
            if self._conn is not None:
                self._conn.close()
        except Exception:
            pass

    def events(self):
        """Yield ServerSentEvent objects; raises AbortError when the signal fires mid-stream.
        open() is idempotent; the adapter may call it eagerly to observe the HTTP status."""
        self.open()
        try:
            while True:
                if self._signal is not None and self._signal.aborted:
                    raise AbortError("Request was aborted")
                try:
                    chunk = self._response.read1(65536) if hasattr(self._response, "read1") else self._response.read(1)
                except (ConnectionResetError, ssl.SSLEOFError, OSError) as error:
                    if self._signal is not None and self._signal.aborted:
                        raise AbortError("Request was aborted")
                    raise
                if self._on_receive is not None and chunk:
                    self._on_receive(len(chunk))
                if not chunk:
                    break
                for event in self._decoder.push(chunk):
                    yield event
            for event in self._decoder.end():
                yield event
        finally:
            self.close()

    def status_and_headers(self):
        return self._response.status, {k: v for k, v in self._response.getheaders()}

    def close(self):
        if self._signal is not None:
            self._signal.removeEventListener(self._close_socket)
        try:
            if self._conn is not None:
                self._conn.close()
        except Exception:
            pass