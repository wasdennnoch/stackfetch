import urllib.error
import urllib.request
from unittest.mock import MagicMock

import pytest

from app import healthchecks
from app.healthchecks import MAX_BODY_BYTES, TRUNCATION_PREFIX, HealthcheckEvent, ping


def test_ping_noop_when_url_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    urlopen = MagicMock()
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)

    ping(None, "start")
    ping("", "fail", body="boom")

    urlopen.assert_not_called()


@pytest.mark.parametrize(
    ("base_url", "event", "expected_url"),
    [
        ("https://hc-ping.com/abc", "start", "https://hc-ping.com/abc/start"),
        ("https://hc-ping.com/abc/", "start", "https://hc-ping.com/abc/start"),
        ("https://hc-ping.com/abc", "success", "https://hc-ping.com/abc"),
        ("https://hc-ping.com/abc/", "success", "https://hc-ping.com/abc"),
        ("https://hc-ping.com/abc", "fail", "https://hc-ping.com/abc/fail"),
        ("https://hc-ping.com/abc/", "fail", "https://hc-ping.com/abc/fail"),
    ],
)
def test_ping_builds_expected_post_request(
    monkeypatch: pytest.MonkeyPatch,
    base_url: str,
    event: HealthcheckEvent,
    expected_url: str,
) -> None:
    captured: dict[str, urllib.request.Request] = {}

    class FakeResponse:
        def __enter__(self) -> None:
            return None

        def __exit__(self, *_args: object) -> None:
            return None

    def fake_urlopen(request: urllib.request.Request, timeout: float) -> FakeResponse:
        captured["request"] = request
        assert timeout == 5.0
        return FakeResponse()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    body = "build failed" if event == "fail" else None
    ping(base_url, event, body=body, timeout_seconds=5.0)

    req = captured["request"]
    assert req.full_url == expected_url
    assert req.get_method() == "POST"
    assert req.get_header("Content-type") == "text/plain; charset=utf-8"
    assert req.data == (b"build failed" if body else b"")


def test_ping_truncates_large_body_keeping_tail(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, bytes] = {}

    class FakeResponse:
        def __enter__(self) -> None:
            return None

        def __exit__(self, *_args: object) -> None:
            return None

    def fake_urlopen(request: urllib.request.Request, timeout: float) -> FakeResponse:
        assert isinstance(request.data, bytes)
        captured["data"] = request.data
        return FakeResponse()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    long_body = ("a" * MAX_BODY_BYTES) + "é" + "FINAL_ERROR"
    ping("https://hc-ping.com/abc", "fail", body=long_body)

    data = captured["data"]
    assert len(data) <= MAX_BODY_BYTES
    assert data.startswith(TRUNCATION_PREFIX.encode("utf-8"))
    assert data.endswith(b"FINAL_ERROR")
    # Ensure slicing never produces invalid UTF-8 bytes.
    data.decode("utf-8")


@pytest.mark.parametrize(
    "error",
    [
        urllib.error.URLError("dns failed"),
        TimeoutError("timed out"),
        OSError("network unreachable"),
    ],
)
def test_ping_swallows_network_errors(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
) -> None:
    monkeypatch.setattr(urllib.request, "urlopen", MagicMock(side_effect=error))

    with caplog.at_level("WARNING", logger=healthchecks.logger.name):
        ping("https://hc-ping.com/secret-uuid", "fail", body="boom")

    assert "Healthcheck fail ping failed" in caplog.text
    assert "secret-uuid" not in caplog.text
