"""Outbound HTTP for operator-configured endpoints (TSA, Rekor, witness, embeddings).

``urllib.request.urlopen`` also honours ``file://``, ``ftp://`` and custom
schemes. These URLs come from settings rather than requests, but a typo or a
compromised config must still never turn into a local file read.
"""

from __future__ import annotations

from urllib import request as url_request
from urllib.parse import urlsplit

_ALLOWED_SCHEMES = frozenset({"http", "https"})


def open_http(req: url_request.Request, *, timeout: float):
    """``urlopen`` restricted to http(s) URLs with a host."""
    parts = urlsplit(req.full_url)
    if parts.scheme.lower() not in _ALLOWED_SCHEMES or not parts.netloc:
        raise ValueError(f"refusing non-http(s) URL: {parts.scheme or '?'}://…")
    return url_request.urlopen(req, timeout=timeout)  # noqa: S310 - scheme checked above
