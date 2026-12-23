"""Bounded retries and keep-alive for public, clear HLS. No browser state or authorization replay."""

from __future__ import annotations

import http.client
import threading
import time
from email.utils import parsedate_to_datetime
from urllib.error import HTTPError
from urllib.parse import urlsplit

_current = threading.local()


def retry(fn, attempts=3):
    for n in range(attempts):
        try:
            return fn()
        except (OSError, http.client.HTTPException) as exc:
            if getattr(exc, "_part_exhausted", False):
                raise
            delay = 2**n
            if isinstance(exc, HTTPError):
                if exc.code != 429 and not (500 <= exc.code < 600):
                    raise
                value = (exc.headers or {}).get("Retry-After")
                if value:
                    try:
                        seconds = (
                            int(value)
                            if value.strip().isdigit()
                            else parsedate_to_datetime(value).timestamp() - time.time()
                        )
                        if seconds > 60:
                            raise exc
                        delay = max(delay, seconds)
                    except (TypeError, ValueError, OverflowError):
                        raise exc from None
                exc.close()
            if n + 1 == attempts:
                raise
            time.sleep(delay)


def close():
    previous = getattr(_current, "connection", None)
    if previous:
        previous[1].close()
    _current.connection = None


def _part(url, limit):
    from . import media

    p = urlsplit(url)
    if p.scheme != "https" or p.port not in (None, 443) or p.username is not None or not p.hostname:
        with media.stream(url) as r:
            data = r.read(limit + 1)
            if (
                not data
                or len(data) > limit
                or int(r.headers.get("Content-Length", len(data))) != len(data)
            ):
                raise OSError("分片不完整")
            return data, r.geturl()
    conn = getattr(_current, "connection", None)
    if not conn or conn[0] != p.hostname or conn[1].sock is None:
        close()
        media.check_url(url)
        conn = (p.hostname, http.client.HTTPSConnection(p.hostname, timeout=25))
        _current.connection = conn
    try:
        path = (p.path or "/") + ("?" + p.query if p.query else "")
        conn[1].request(
            "GET", path, headers={"User-Agent": "DramaLocator/1.0", "Accept-Encoding": "identity"}
        )
        with conn[1].getresponse() as res:
            if res.status in (301, 302, 303, 307, 308):
                close()
                with media.stream(url) as redirected:
                    data = redirected.read(limit + 1)
                    if (
                        not data
                        or len(data) > limit
                        or int(redirected.headers.get("Content-Length", len(data))) != len(data)
                    ):
                        raise OSError("分片不完整")
                    return data, redirected.geturl()
            if res.status != 200:
                raise HTTPError(url, res.status, "HLS 获取失败", res.headers, None)
            data = res.read(limit + 1)
            if (
                len(data) > limit
                or not data
                or int(res.headers.get("Content-Length", len(data))) != len(data)
            ):
                raise OSError("分片不完整")
            return data, url
    except BaseException:
        close()
        raise


def part(url, limit):
    try:
        return retry(lambda: _part(url, limit))
    except (OSError, http.client.HTTPException) as exc:
        # Do not restart an entire playlist after exhausting the per-segment budget.
        exc._part_exhausted = True
        raise
