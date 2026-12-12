"""Port of tau-ai/src/utils/provider-retry.ts: SDK-style retry with abortable backoff."""

from __future__ import annotations

import random
import threading
import time
from typing import Callable, Optional

DEFAULT_MAX_RETRY_DELAY_MS = 60_000


class ProviderError(Exception):
    """HTTP error carrying status and headers, like the SDK errors this mirrors."""

    def __init__(self, message: str, status: Optional[int] = None, headers: Optional[dict] = None):
        super().__init__(message)
        self.status = status
        self.headers = headers or {}


def _is_retryable_provider_error(error: ProviderError) -> bool:
    headers = error.headers or {}
    lowered = {k.lower(): v for k, v in headers.items()}
    should_retry = lowered.get("x-should-retry")
    if should_retry == "true":
        return True
    if should_retry == "false":
        return False
    if error.status is None:
        return True
    return error.status in (408, 409, 429) or error.status >= 500


def _validate_server_retry_delay_ms(delay_ms: float, max_retry_delay_ms, provider_error_message: str) -> float:
    max_delay_ms = DEFAULT_MAX_RETRY_DELAY_MS if max_retry_delay_ms is None else max_retry_delay_ms
    if max_delay_ms > 0 and delay_ms > max_delay_ms:
        raise ValueError(
            f"Server requested {int(-(-delay_ms // 1000))}s retry delay "
            f"(max: {int(-(-max_delay_ms // 1000))}s). {provider_error_message}"
        )
    return delay_ms


def _get_retry_delay_ms(error: ProviderError, retry_index: int, max_retry_delay_ms) -> float:
    headers = {k.lower(): v for k, v in (error.headers or {}).items()}
    retry_after_ms = headers.get("retry-after-ms")
    if retry_after_ms:
        try:
            value = float(retry_after_ms)
            return _validate_server_retry_delay_ms(value, max_retry_delay_ms, str(error))
        except ValueError:
            pass
    retry_after = headers.get("retry-after")
    if retry_after:
        try:
            seconds = float(retry_after)
            delay_ms = seconds * 1000
        except ValueError:
            delay_ms = float("nan")
        if delay_ms == delay_ms:  # not NaN
            return _validate_server_retry_delay_ms(delay_ms, max_retry_delay_ms, str(error))
    exponential_delay = min(0.5 * 2**retry_index, 8) * 1000
    return exponential_delay * (1 - random.random() * 0.25)


class _AbortableSleep:
    def __init__(self):
        self._event = threading.Event()

    def install(self, signal) -> None:
        if signal is None:
            return
        if signal.aborted:
            return
        signal.addEventListener(lambda: self._event.set())

    def sleep(self, ms: float, signal) -> None:
        if signal is not None and signal.aborted:
            from .event_stream import AbortError

            raise AbortError("Request aborted")
        if ms > 0:
            time.sleep(ms / 1000)
        if signal is not None and signal.aborted:
            from .event_stream import AbortError

            raise AbortError("Request aborted")


def retry_provider_request(
    request: Callable,
    max_retries: Optional[int] = None,
    max_retry_delay_ms=None,
    signal=None,
    no_retry_statuses=None,
    on_error_response=None,
):
    """Runs `request()` with SDK-style retries. `request` is called synchronously."""
    from .event_stream import AbortError

    retries_remaining = max_retries if max_retries is not None else 0
    sleeper = _AbortableSleep()
    sleeper.install(signal)
    while True:
        try:
            return request()
        except Exception as error:
            if signal is not None and signal.aborted:
                raise AbortError("Request aborted")
            if isinstance(error, ProviderError) and error.status is not None:
                if on_error_response is not None:
                    on_error_response({"status": error.status, "headers": error.headers or {}})
            if retries_remaining <= 0 or not isinstance(error, ProviderError) or not _is_retryable_provider_error(error):
                raise
            if error.status is not None and no_retry_statuses and error.status in no_retry_statuses:
                raise
            retry_index = (max_retries or 0) - retries_remaining
            retries_remaining -= 1
            sleeper.sleep(_get_retry_delay_ms(error, retry_index, max_retry_delay_ms), signal)