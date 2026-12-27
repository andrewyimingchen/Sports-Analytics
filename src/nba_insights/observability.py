"""Optional error tracking (Sentry), off unless ``SENTRY_DSN`` is set.

Install with ``uv sync --extra monitoring``. Events carry no personal data:
query strings (which can hold player names), cookies, and auth headers
(``X-API-Key``, ``Authorization``) are stripped before sending, matching the
central handler's rule of logging method and path only. Sentry 3 collects
request details, stack-frame variables, and more unless told not to, so
:data:`DATA_COLLECTION` turns every category off. Frame variables matter most:
they hold the raw request, API key included, where ``scrub_event`` can't reach.
"""

from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sentry_sdk._types import DataCollectionUserOptions

logger = logging.getLogger(__name__)

_SENSITIVE_HEADERS = {"authorization", "cookie", "x-api-key", "proxy-authorization"}
_enabled = False

# Every category Sentry can collect, all off. An omitted one defaults to on, so
# a test fails if an upgrade adds a category that isn't listed here.
DATA_COLLECTION: DataCollectionUserOptions = {
    "user_info": False,
    "cookies": {"mode": "off"},
    "http_headers": {"request": {"mode": "off"}},
    "http_bodies": [],
    "url_query_params": {"mode": "off"},
    "graphql": {"document": False, "variables": False},
    "gen_ai": {"inputs": False, "outputs": False},
    "mcp": {"inputs": False, "outputs": False},
    "database_query_data": False,
    "queues": False,
    "stack_frame_variables": False,
    "frame_context_lines": 5,  # our own source code, not request data
}


def scrub_event(event: Any, hint: Any = None) -> Any:
    """Drop query strings, cookies, and auth headers from a Sentry event."""
    request = event.get("request")
    if isinstance(request, dict):
        request.pop("query_string", None)
        request.pop("cookies", None)
        request.pop("data", None)
        if isinstance(request.get("url"), str):
            request["url"] = request["url"].split("?", 1)[0]
        headers = request.get("headers")
        if isinstance(headers, dict):
            request["headers"] = {
                key: value
                for key, value in headers.items()
                if key.lower() not in _SENSITIVE_HEADERS
            }
    return event


def init_error_tracking() -> bool:
    """Start Sentry when ``SENTRY_DSN`` is set and the extra is installed."""
    global _enabled
    dsn = os.environ.get("SENTRY_DSN")
    if not dsn:
        return False
    try:
        import sentry_sdk
    except ImportError:
        logger.warning("SENTRY_DSN is set but sentry-sdk is missing: uv sync --extra monitoring")
        return False
    sentry_sdk.init(
        dsn=dsn,
        environment=os.environ.get("SENTRY_ENVIRONMENT", "production"),
        release=os.environ.get("SENTRY_RELEASE"),
        data_collection=DATA_COLLECTION,
        traces_sample_rate=float(os.environ.get("SENTRY_TRACES_SAMPLE_RATE", "0")),
        before_send=scrub_event,
    )
    _enabled = True
    logger.info("error tracking enabled")
    return True


def capture_exception(error: BaseException) -> None:
    """Report an unexpected exception (no-op unless error tracking is on)."""
    if not _enabled:
        return
    import sentry_sdk

    sentry_sdk.capture_exception(error)
