"""
Tests for client-side request pacing and 429 retry.

The public edge in front of Immich answers 429 once a source IP passes
300 requests in 10s. The client paces every request through a shared
limiter and retries 429 with backoff, honoring Retry-After.

To run these tests:

    pytest tests/test_rate_limiting.py -v
"""
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

import pytest

# Add src directory to Python path for imports
sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import immich_client
from immich_client import ImmichClient, _RateLimiter, _build_retry


class TestRateLimiter:
    def test_spaces_calls_by_interval(self):
        clock = {"now": 100.0}
        sleeps = []

        def fake_sleep(seconds):
            sleeps.append(seconds)
            clock["now"] += seconds

        with patch.object(immich_client.time, "monotonic", side_effect=lambda: clock["now"]), \
             patch.object(immich_client.time, "sleep", side_effect=fake_sleep):
            limiter = _RateLimiter(4.0)  # 0.25s apart
            for _ in range(4):
                limiter.wait()

        assert sleeps == pytest.approx([0.25, 0.25, 0.25])

    def test_zero_disables(self):
        with patch.object(immich_client.time, "sleep") as sleep:
            limiter = _RateLimiter(0)
            for _ in range(10):
                limiter.wait()
        sleep.assert_not_called()

    def test_every_request_waits_on_limiter(self):
        client = ImmichClient("https://immich.test/api", "k", max_requests_per_second=0)
        adapter = client.session.get_adapter("https://immich.test/api")
        with patch.object(client._rate_limiter, "wait") as wait, \
             patch("requests.adapters.HTTPAdapter.send", return_value="resp") as send:
            assert adapter.send("req") == "resp"
        wait.assert_called_once()
        send.assert_called_once()


class TestRetryPolicy:
    def test_retries_429_for_all_methods(self):
        retry = _build_retry()
        for method in ("GET", "POST", "PUT", "PATCH", "DELETE"):
            assert retry.is_retry(method, 429)

    def test_does_not_retry_other_errors(self):
        retry = _build_retry()
        for status in (400, 401, 404, 500, 502, 503):
            assert not retry.is_retry("POST", status)
        assert retry.connect == 0
        assert retry.read == 0

    def test_honors_retry_after_and_gives_back_final_response(self):
        retry = _build_retry()
        assert retry.respect_retry_after_header is True
        assert retry.raise_on_status is False
        assert retry.status == 5


class _FlakyHandler(BaseHTTPRequestHandler):
    """Answers 429 (Retry-After: 0) for the first N POSTs, then 200."""

    failures_left = 0
    calls = 0

    def do_POST(self):  # noqa: N802
        type(self).calls += 1
        length = int(self.headers.get("Content-Length", 0))
        self.rfile.read(length)
        if type(self).failures_left > 0:
            type(self).failures_left -= 1
            body = b"429 Too Many Requests"
            self.send_response(429)
            self.send_header("Retry-After", "0")
        else:
            body = b'{"assets": {"count": 1, "items": [{"id": "a1", "type": "IMAGE"}], "nextPage": null, "nextCursor": null}}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def flaky_server():
    _FlakyHandler.calls = 0
    server = HTTPServer(("127.0.0.1", 0), _FlakyHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


def _fast_client(base):
    """Real client with backoff zeroed so the test does not sleep."""
    client = ImmichClient(base, "k", max_requests_per_second=0)
    for adapter in client.session.adapters.values():
        adapter.max_retries.backoff_factor = 0
    return client


class TestRetryEndToEnd:
    """Loopback-only: a real requests session against a local stub server."""

    def test_search_recovers_after_429s(self, flaky_server):
        _FlakyHandler.failures_left = 2
        base = f"http://127.0.0.1:{flaky_server.server_port}/api"
        client = _fast_client(base)

        assert client.search_assets(taken_after="2026-01-01T00:00:00.000Z") == {"a1"}
        assert _FlakyHandler.calls == 3

    def test_raises_http_error_when_retries_exhausted(self, flaky_server):
        import requests

        _FlakyHandler.failures_left = 100
        base = f"http://127.0.0.1:{flaky_server.server_port}/api"
        client = _fast_client(base)

        with pytest.raises(requests.exceptions.HTTPError, match="429"):
            client.search_assets(taken_after="2026-01-01T00:00:00.000Z")
        assert _FlakyHandler.calls == 6  # 1 attempt + 5 retries
