"""Network capture: glob matching, SSRF rejection, caps, and Playwright scrape."""

from __future__ import annotations

import json
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

import main
import network_capture
from network_capture import (
    MAX_BODY_BYTES,
    MAX_MATCHED_RESPONSES,
    MAX_TOTAL_BYTES,
    NetworkCollector,
    NetworkPatternError,
    assemble_captured_response,
    url_matches_pattern,
    validate_network_patterns,
)

PAGE_HTML = """<!DOCTYPE html>
<html>
<head><title>Product catalogue</title></head>
<body>
<article>
<h1>Product catalogue</h1>
<p>This catalogue page lists warehouse products for buyers and loads prices from the background product API after the document is ready.</p>
<p>Shoppers can compare stock, pack size, and delivery windows without leaving the listing. The page is long enough for markdown extraction.</p>
</article>
<script>
fetch('/api/products?page=1').then(r => r.json());
fetch('/api/secret').then(r => r.json());
var xhr = new XMLHttpRequest();
xhr.open('GET', '/api/inventory');
xhr.send();
</script>
</body>
</html>
"""


def _insert_key(credits: int = 100) -> str:
    key = f"td_sk_test_{secrets.token_hex(8)}"
    with main.get_db() as conn:
        conn.execute(
            "INSERT INTO api_keys (key_hash, key_prefix, credits_remaining, created_at, is_active) VALUES (?, ?, ?, ?, 1)",
            (main.hash_key(key), main.get_key_prefix(key), credits, "2026-01-01T00:00:00+00:00"),
        )
        conn.commit()
    return key


class _CatalogueHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def do_GET(self):
        if self.path.startswith("/api/products"):
            body = json.dumps({"items": [{"id": 1, "name": "Widget", "price": 9.5}]}).encode()
            self._send(200, "application/json", body)
            return
        if self.path.startswith("/api/inventory"):
            body = json.dumps({"sku": "WID-1", "stock": 12}).encode()
            self._send(200, "application/json", body)
            return
        if self.path.startswith("/api/secret"):
            body = json.dumps({"token": "should-not-be-captured"}).encode()
            self._send(200, "application/json", body)
            return
        if self.path.startswith("/logo.png"):
            self._send(200, "image/png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
            return
        self._send(200, "text/html; charset=utf-8", PAGE_HTML.encode())

    def _send(self, status, content_type, body):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Set-Cookie", "session=secret-cookie")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def catalogue_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _CatalogueHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    try:
        yield f"http://{host}:{port}"
    finally:
        server.shutdown()
        server.server_close()


def test_glob_matches_wildcard_and_is_case_insensitive_on_host():
    pattern = "https://API.Example.COM/v1/products*"
    assert url_matches_pattern("https://api.example.com/v1/products?page=1", pattern)
    assert url_matches_pattern("https://api.example.com/v1/products/42", pattern)
    assert not url_matches_pattern("https://api.example.com/v1/orders", pattern)
    assert not url_matches_pattern("https://cdn.example.com/v1/products", pattern)


def test_validate_accepts_public_patterns():
    urls = validate_network_patterns(["https://api.example.com/v1/products*"])
    assert urls == ["https://api.example.com/v1/products*"]


@pytest.mark.parametrize(
    "pattern",
    [
        "ftp://api.example.com/v1/products*",
        "file:///etc/passwd",
        "https://127.0.0.1/api*",
        "http://localhost/api*",
        "https://10.0.0.8/internal*",
        "https://192.168.1.20/api*",
        "https://169.254.169.254/latest/meta-data*",
        "https://[::1]/api*",
        "https://metadata.google.internal/*",
        "https://user:pass@api.example.com/v1/*",
        "https://*.example.com/v1/*",
        "not-a-url",
    ],
)
def test_validate_rejects_ssrf_and_invalid_patterns(pattern):
    with pytest.raises(NetworkPatternError):
        validate_network_patterns([pattern])


def test_validate_rejects_empty_and_too_many_patterns():
    with pytest.raises(NetworkPatternError):
        validate_network_patterns([])
    with pytest.raises(NetworkPatternError):
        validate_network_patterns([f"https://api.example.com/{i}*" for i in range(11)])


def test_scrape_request_rejects_private_network_patterns():
    with pytest.raises(ValidationError):
        main.ScrapeRequest(
            url="https://example.com",
            network={"urls": ["http://127.0.0.1/api*"]},
        )


def test_assemble_parses_json_and_skips_binary():
    json_entry, counted, truncated = assemble_captured_response(
        url="https://api.example.com/v1/products",
        method="GET",
        status=200,
        content_type="application/json",
        body=b'{"ok": true}',
        remaining_total=MAX_TOTAL_BYTES,
    )
    assert truncated is False
    assert counted == len(b'{"ok": true}')
    assert json_entry["json"] == {"ok": True}
    assert "body" not in json_entry
    assert "headers" not in json_entry
    assert "cookie" not in json.dumps(json_entry).lower()

    binary_entry, _, _ = assemble_captured_response(
        url="https://cdn.example.com/logo.png",
        method="GET",
        status=200,
        content_type="image/png",
        body=b"\x89PNG\r\n\x1a\n\x00\x00",
        remaining_total=MAX_TOTAL_BYTES,
    )
    assert "json" not in binary_entry
    assert "body" not in binary_entry


def test_assemble_enforces_body_and_total_caps():
    oversized = b"a" * (MAX_BODY_BYTES + 1)
    entry, counted, truncated = assemble_captured_response(
        url="https://api.example.com/v1/products",
        method="GET",
        status=200,
        content_type="text/plain",
        body=oversized,
        remaining_total=MAX_TOTAL_BYTES,
    )
    assert truncated is True
    assert counted == 0
    assert "body" not in entry

    entry, counted, truncated = assemble_captured_response(
        url="https://api.example.com/v1/products",
        method="GET",
        status=200,
        content_type="text/plain",
        body=b"hello",
        remaining_total=4,
    )
    assert entry is None
    assert truncated is True
    assert counted == 0


class _FakeRequest:
    def __init__(self, method="GET"):
        self.method = method


class _FakeResponse:
    def __init__(self, url, body, content_type="application/json", status=200, method="GET"):
        self.url = url
        self.status = status
        self.headers = {"content-type": content_type, "set-cookie": "session=secret"}
        self.request = _FakeRequest(method)
        self._body = body

    async def body(self):
        return self._body


@pytest.mark.asyncio
async def test_collector_caps_matched_responses_and_sets_truncated():
    collector = NetworkCollector(["https://api.example.com/v1/products*"])
    for index in range(MAX_MATCHED_RESPONSES + 3):
        collector.on_response(
            _FakeResponse(
                f"https://api.example.com/v1/products?i={index}",
                json.dumps({"i": index}).encode(),
            )
        )
    collector.on_response(
        _FakeResponse("https://api.example.com/v1/orders", b'{"nope": true}')
    )
    result = await collector.finish()
    assert len(result["responses"]) == MAX_MATCHED_RESPONSES
    assert result["truncated"] is True
    assert all("orders" not in item["url"] for item in result["responses"])
    assert all("set-cookie" not in json.dumps(item).lower() for item in result["responses"])
    assert all(item["method"] == "GET" for item in result["responses"])


@pytest.mark.asyncio
async def test_collector_enforces_total_byte_cap():
    collector = NetworkCollector(["https://api.example.com/v1/blob*"])
    chunk = b"x" * (MAX_BODY_BYTES)
    # Five 2 MiB bodies would exceed the 8 MiB total cap.
    for index in range(5):
        collector.on_response(
            _FakeResponse(
                f"https://api.example.com/v1/blob/{index}",
                chunk,
                content_type="text/plain",
            )
        )
    result = await collector.finish()
    captured_bytes = sum(len(item.get("body", "")) for item in result["responses"])
    assert captured_bytes <= MAX_TOTAL_BYTES
    assert result["truncated"] is True
    assert len(result["responses"]) < 5


def test_scrape_without_network_stays_backwards_compatible(monkeypatch):
    monkeypatch.setattr(main, "_fetch_static", lambda url: (PAGE_HTML, None))
    response = TestClient(main.app).post(
        "/scrape",
        json={"url": "https://example.com/products", "js_render": False},
        headers={"Authorization": f"Bearer {_insert_key()}"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert "network" not in body
    assert body["status"] == "success"
    assert "Product catalogue" in body["content"] or "catalogue" in body["content"].lower()


def test_v1_scrape_rejects_private_patterns_after_auth():
    response = TestClient(main.app).post(
        "/v1/scrape",
        json={
            "url": "https://example.com/products",
            "network": {"urls": ["http://169.254.169.254/latest*"]},
        },
        headers={"Authorization": f"Bearer {_insert_key()}"},
    )
    assert response.status_code == 422
    assert "private" in response.text.lower() or "internal" in response.text.lower() or "network" in response.text.lower()


def test_playwright_scrape_captures_matching_responses_only(monkeypatch, catalogue_server):
    origin = catalogue_server
    monkeypatch.setattr(network_capture, "host_is_blocked", lambda host: False)

    response = TestClient(main.app).post(
        "/v1/scrape",
        json={
            "url": f"{origin}/page",
            "js_render": True,
            "network": {"urls": [f"{origin}/api/products*", f"{origin}/api/inventory*"]},
        },
        headers={"Authorization": f"Bearer {_insert_key()}"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "success"
    assert body["js_rendered"] is True
    captured = body["network"]["responses"]
    urls = [item["url"] for item in captured]
    assert any("/api/products" in url for url in urls)
    assert any("/api/inventory" in url for url in urls)
    assert all("/api/secret" not in url for url in urls)
    products = next(item for item in captured if "/api/products" in item["url"])
    assert products["method"] == "GET"
    assert products["status"] == 200
    assert products["json"]["items"][0]["name"] == "Widget"
    dumped = json.dumps(body["network"])
    assert "secret-cookie" not in dumped
    assert "should-not-be-captured" not in dumped
    assert "set-cookie" not in dumped.lower()
    assert "authorization" not in dumped.lower()
    assert body["network"]["truncated"] is False


def test_playwright_scrape_alias_on_legacy_path(monkeypatch, catalogue_server):
    origin = catalogue_server
    monkeypatch.setattr(network_capture, "host_is_blocked", lambda host: False)
    response = TestClient(main.app).post(
        "/scrape",
        json={
            "url": f"{origin}/page",
            "network": {"urls": [f"{origin}/api/products*"]},
        },
        headers={"Authorization": f"Bearer {_insert_key()}"},
    )
    assert response.status_code == 200, response.text
    urls = [item["url"] for item in response.json()["network"]["responses"]]
    assert any("/api/products" in url for url in urls)
    assert all("/api/secret" not in url for url in urls)
