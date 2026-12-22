import logging
import urllib.error
import urllib.request
from typing import Literal

MAX_BODY_BYTES = 100_000
TRUNCATION_PREFIX = "[...truncated...]\n"
DEFAULT_TIMEOUT_SECONDS = 10.0

HealthcheckEvent = Literal["start", "success", "fail"]

logger = logging.getLogger(__name__)


def _encode_body(body: str) -> bytes:
    encoded = body.encode("utf-8")
    if len(encoded) <= MAX_BODY_BYTES:
        return encoded

    prefix = TRUNCATION_PREFIX.encode("utf-8")
    tail_budget = MAX_BODY_BYTES - len(prefix)
    # Decode with errors="ignore" so slicing inside a multibyte character never emits invalid UTF-8.
    tail = encoded[-tail_budget:].decode("utf-8", errors="ignore").encode("utf-8")
    return prefix + tail


def _build_url(base_url: str, event: HealthcheckEvent) -> str:
    base = base_url.rstrip("/")
    if event == "success":
        return base
    return f"{base}/{event}"


def ping(
    base_url: str | None,
    event: HealthcheckEvent = "success",
    *,
    body: str | None = None,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
) -> None:
    if not base_url:
        return

    url = _build_url(base_url, event)
    data = _encode_body(body) if body is not None else b""
    request = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={"Content-Type": "text/plain; charset=utf-8"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout_seconds):
            pass
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        logger.warning("Healthcheck %s ping failed: %s", event, exc)
    else:
        logger.debug("Healthcheck %s ping sent", event)
