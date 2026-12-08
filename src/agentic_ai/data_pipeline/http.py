import time

import httpx

TIMEOUT = 30.0
MIN_INTERVAL = 0.125  # seconds between requests; SEC allows at most 10 per second
MAX_RETRIES = 4
RETRY_STATUSES = {429, 500, 502, 503, 504}

_client: httpx.Client | None = None
_last_request = 0.0


def _get_client() -> httpx.Client:
    global _client
    if _client is None:
        _client = httpx.Client(timeout=TIMEOUT, follow_redirects=True)
    return _client


def get(url: str, params: dict | None = None, headers: dict | None = None) -> httpx.Response:
    """GET with throttling and exponential backoff on rate limits, server errors and
    dropped connections."""
    global _last_request
    for attempt in range(MAX_RETRIES + 1):
        wait = MIN_INTERVAL - (time.monotonic() - _last_request)
        if wait > 0:
            time.sleep(wait)
        _last_request = time.monotonic()
        try:
            resp = _get_client().get(url, params=params, headers=headers)
        except httpx.TransportError:
            if attempt == MAX_RETRIES:
                raise
        else:
            if resp.status_code not in RETRY_STATUSES or attempt == MAX_RETRIES:
                resp.raise_for_status()
                return resp
        time.sleep(2**attempt)
    raise AssertionError("unreachable")


def describe_error(e: Exception) -> str:
    # Never include the request URL: it may contain an API key in the query string.
    if isinstance(e, httpx.HTTPStatusError):
        return f"HTTP {e.response.status_code}"
    if isinstance(e, httpx.HTTPError):
        return type(e).__name__
    return f"{type(e).__name__}: {e}"
