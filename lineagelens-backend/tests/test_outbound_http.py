"""open_http refuses non-http(s) URLs before urllib can follow them."""

from urllib import request as url_request

import pytest

from app.core.outbound_http import open_http
from app.services import embedding_service, witness_service


@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://example.com/x", "http:///no-host", "gopher://h/"])
def test_open_http_rejects_non_http_urls(url):
    with pytest.raises(ValueError):
        open_http(url_request.Request(url), timeout=1)


def test_open_http_allows_https(monkeypatch):
    seen = {}
    monkeypatch.setattr(url_request, "urlopen", lambda req, timeout: seen.setdefault("url", req.full_url))
    assert open_http(url_request.Request("https://tsa.example.com/ts"), timeout=1) == "https://tsa.example.com/ts"


def test_tsa_with_file_url_fails_closed_without_reading_the_file():
    receipt = witness_service.RFC3161TSABackend()._publish_sync("ab" * 32, "file:///etc/passwd")
    assert receipt.status == witness_service.STATUS_FAILED


def test_embedding_with_file_url_returns_none():
    assert embedding_service._call_embedding_sync("x", 8, "file:///etc/passwd", "k", "m") is None
