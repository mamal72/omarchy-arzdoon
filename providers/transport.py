"""Bound the time and body size of a canonical HTTPS provider refresh."""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from concurrent.futures import Future
from threading import Thread
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .base import MAX_RESPONSE_BYTES, ProviderSnapshot


class RejectRedirects(HTTPRedirectHandler):
    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


def read_page(url: str, deadline: float) -> str:
    request = Request(
        url,
        headers={"Accept": "text/html", "User-Agent": "Arzdoon/1.0", "Cache-Control": "no-cache"},
    )
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("price request timed out")
    try:
        response = build_opener(RejectRedirects()).open(request, timeout=remaining)
    except HTTPError as exc:
        # Close immediately, including when a redirect supplies an intermediate body.
        exc.close()
        raise

    with response:
        charset = response.headers.get_content_charset() or "utf-8"
        body = bytearray()
        while True:
            if time.monotonic() >= deadline:
                raise TimeoutError("price request timed out")
            chunk = response.read1(min(64 * 1024, MAX_RESPONSE_BYTES + 1 - len(body)))
            if not chunk:
                return body.decode(charset, errors="replace")
            body.extend(chunk)
            if len(body) > MAX_RESPONSE_BYTES:
                raise ValueError("response is too large")


def fetch_page(
    url: str, parse: Callable[[str], ProviderSnapshot], timeout: float
) -> ProviderSnapshot:
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be positive and finite")
    deadline = time.monotonic() + timeout
    result: Future[ProviderSnapshot] = Future()

    def fetch() -> None:
        try:
            result.set_result(parse(read_page(url, deadline)))
        except Exception as exc:
            result.set_exception(exc)

    # Socket timeouts measure inactivity. The caller also needs a wall-clock deadline
    # covering DNS, headers, body and parsing. This worker has no access to the cache.
    Thread(target=fetch, daemon=True).start()
    try:
        return result.result(timeout=max(0, deadline - time.monotonic()))
    except TimeoutError as exc:
        raise TimeoutError("price request timed out") from exc
