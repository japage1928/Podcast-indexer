"""A small HTTP client on the standard library -- no third-party dependency.

Does the four things this project actually needs: conditional GET (so a resync
of an unchanged feed transfers nothing), gzip, bounded retries with backoff,
and a hard size cap.

Everything that fetches takes a `transport` argument typed loosely as "has a
.get()", which is what lets the tests run the whole pipeline offline.
"""

from __future__ import annotations

import gzip
import io
import time
import urllib.error
import urllib.request
import zlib
from dataclasses import dataclass, field
from typing import Dict, Optional

from ..config import USER_AGENT

MAX_BYTES = 64 * 1024 * 1024


class HttpError(Exception):
    """Non-retryable HTTP or network failure."""

    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


@dataclass
class HttpResponse:
    url: str
    status: int
    body: bytes = b""
    headers: Dict[str, str] = field(default_factory=dict)

    @property
    def not_modified(self) -> bool:
        return self.status == 304

    @property
    def etag(self) -> Optional[str]:
        return self.headers.get("etag")

    @property
    def last_modified(self) -> Optional[str]:
        return self.headers.get("last-modified")

    @property
    def content_type(self) -> Optional[str]:
        return self.headers.get("content-type")

    def text(self) -> str:
        charset = "utf-8"
        ctype = self.content_type or ""
        if "charset=" in ctype:
            charset = ctype.split("charset=", 1)[1].split(";", 1)[0].strip().strip('"')
        try:
            return self.body.decode(charset, errors="replace")
        except LookupError:
            return self.body.decode("utf-8", errors="replace")


class HttpClient:
    def __init__(
        self,
        user_agent: str = USER_AGENT,
        timeout: float = 30.0,
        max_bytes: int = MAX_BYTES,
        retries: int = 3,
        backoff: float = 1.0,
    ):
        self.user_agent = user_agent
        self.timeout = timeout
        self.max_bytes = max_bytes
        self.retries = retries
        self.backoff = backoff
        self._opener = urllib.request.build_opener()

    def get(
        self,
        url: str,
        etag: Optional[str] = None,
        last_modified: Optional[str] = None,
        accept: Optional[str] = None,
    ) -> HttpResponse:
        headers = {
            "User-Agent": self.user_agent,
            "Accept-Encoding": "gzip, deflate",
        }
        if accept:
            headers["Accept"] = accept
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified

        last_error: Optional[Exception] = None
        for attempt in range(self.retries + 1):
            try:
                request = urllib.request.Request(url, headers=headers, method="GET")
                with self._opener.open(request, timeout=self.timeout) as response:
                    raw = self._read_capped(response)
                    meta = _lower_headers(response)
                    return HttpResponse(
                        url=response.geturl(),
                        status=getattr(response, "status", 200) or 200,
                        body=_decompress(raw, meta.get("content-encoding")),
                        headers=meta,
                    )
            except urllib.error.HTTPError as exc:
                if exc.code == 304:
                    return HttpResponse(url=url, status=304, headers=_lower_headers(exc))
                if exc.code in (408, 425, 429) or 500 <= exc.code < 600:
                    last_error = exc
                    if attempt < self.retries:
                        time.sleep(self._delay(attempt, exc))
                        continue
                raise HttpError("HTTP %d for %s" % (exc.code, url), status=exc.code) from exc
            except (urllib.error.URLError, OSError) as exc:
                last_error = exc
                if attempt < self.retries:
                    time.sleep(self.backoff * (2 ** attempt))
                    continue
                raise HttpError("network error for %s: %s" % (url, exc)) from exc

        raise HttpError("giving up on %s: %s" % (url, last_error))

    def _delay(self, attempt: int, exc: urllib.error.HTTPError) -> float:
        retry_after = exc.headers.get("Retry-After") if exc.headers else None
        if retry_after:
            try:
                return min(60.0, float(retry_after))
            except ValueError:
                pass
        return self.backoff * (2 ** attempt)

    def _read_capped(self, response) -> bytes:
        buffer = io.BytesIO()
        while True:
            piece = response.read(65536)
            if not piece:
                break
            buffer.write(piece)
            if buffer.tell() > self.max_bytes:
                raise HttpError("response larger than %d bytes" % self.max_bytes)
        return buffer.getvalue()


def _lower_headers(response) -> Dict[str, str]:
    headers = getattr(response, "headers", None)
    if not headers:
        return {}
    return {str(k).lower(): str(v) for k, v in headers.items()}


def _decompress(data: bytes, encoding: Optional[str]) -> bytes:
    if not data or not encoding:
        return data
    encoding = encoding.lower().strip()
    try:
        if encoding == "gzip":
            return gzip.decompress(data)
        if encoding == "deflate":
            try:
                return zlib.decompress(data)
            except zlib.error:
                return zlib.decompress(data, -zlib.MAX_WBITS)
    except (OSError, zlib.error):
        return data
    return data
