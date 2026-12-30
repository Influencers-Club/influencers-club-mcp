"""
HTTP client for the Influencers.club API.
Handles authentication, rate limiting, timeouts, error normalization,
credential redaction, and debug logging to stderr.

The endpoints of each API area live in their own module (api_discovery.py,
api_enrichment.py, api_batch.py, api_content.py, api_account.py,
api_exclusion_lists.py) and hang off the client:
``client.discovery.search(...)``, ``client.account.credits()``.
"""

import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Callable, NamedTuple

import httpx
from cachetools import TLRUCache

from .api_account import AccountApi
from .api_batch import BatchApi
from .api_content import ContentApi
from .api_discovery import DiscoveryApi
from .api_enrichment import EnrichmentApi
from .api_exclusion_lists import ExclusionListsApi
from .auth import invalidate_cached_token
from .oauth_config import load_oauth_config

DEFAULT_TIMEOUT = 30.0
BATCH_TIMEOUT = 60.0
MAX_RETRY_WAIT = 600  # seconds
RATE_LIMIT = 300  # requests per minute
RATE_WINDOW = 60.0  # seconds
# Upper bound on cached token exchanges. Each entry lapses at its own deadline and
# lapsed entries are dropped whenever a live one is stored; the bound caps the rest.
EXCHANGE_CACHE_MAXSIZE = 10_000

_BEARER_RE = re.compile(r"Bearer\s+\S+")


def _sanitize(text: str) -> str:
    """Redact Bearer tokens from error messages."""
    return _BEARER_RE.sub("Bearer [REDACTED]", text)


logger = logging.getLogger(__name__)
# httpx logs every request URL at INFO; a presigned link is a credential until it expires.
logging.getLogger("httpx").addFilter(lambda record: "Signature=" not in record.getMessage())


def _flatten_error(value: Any) -> str:
    """One readable line from a DRF error value.

    Non-field errors arrive as a list of strings, field errors as
    {"name": ["This field is required."]}, possibly nested per filter.
    """
    if isinstance(value, list):
        return "; ".join(_flatten_error(v) for v in value)
    if isinstance(value, dict):
        return "; ".join(f"{k}: {_flatten_error(v)}" for k, v in value.items())
    return str(value)


class RateLimitError(Exception):
    """Raised when client-side rate limit is exceeded."""
    pass


class ApiError(Exception):
    """Structured API error with status code and retryability."""

    def __init__(
        self, status: int, message: str, retryable: bool = False, code: str = "", retry_after: int | None = None
    ):
        self.status = status
        self.code = code  # the API's error_code slug, "" when it sent none
        self.retry_after = retry_after  # seconds the API said to wait, None when it gave none
        self.message = _sanitize(message)
        self.retryable = retryable
        super().__init__(self.message)


class _SlidingWindowRateLimiter:
    """Sliding window rate limiter to stay under API limits."""

    def __init__(self, max_per_window: int, window_seconds: float):
        self._max = max_per_window
        self._window = window_seconds
        self._timestamps: list[float] = []

    def check(self) -> None:
        now = time.time()
        cutoff = now - self._window
        self._timestamps = [t for t in self._timestamps if t > cutoff]
        if len(self._timestamps) >= self._max:
            raise RateLimitError(
                f"Client-side rate limit reached ({self._max} requests per {self._window}s). "
                "Please wait before making more requests."
            )
        self._timestamps.append(now)


class _ExchangedToken(NamedTuple):
    """A dashboard token from token exchange and how long the dashboard said it lives."""

    access_token: str
    expires_in: int


def _reuse_until(_user_token: str, exchanged: _ExchangedToken, now: float) -> float:
    """When a cached exchange lapses: 30 s before the dashboard token expires, so we
    never send a just-expired one. TLRUCache calls this as the entry is stored."""
    return now + exchanged.expires_in - 30


class InfluencersApiClient:
    """Async HTTP client for the Influencers.club API.

    Token resolution is per-request to support both modes:
      - stdio (single-tenant): token comes from INFLUENCERS_CLUB_API_KEY env var
      - HTTP (multi-tenant, OAuth): the server passes ``request_token``, which
        returns the token verified for the HTTP request that carried the current
        message; the client exchanges that and never falls back to the env key.
    """

    def __init__(self, *, request_token: Callable[[], str | None] | None = None) -> None:
        env_key = os.environ.get("INFLUENCERS_CLUB_API_KEY", "").strip()
        if env_key.startswith("Bearer "):
            env_key = env_key[7:].strip()
        self._env_api_key = env_key  # may be empty in HTTP mode
        # OAuth (HTTP) mode: how the server finds the token the current call's own
        # request was authenticated with. None in stdio and in HTTP without OAuth.
        self._request_token = request_token

        # OAuth (HTTP) mode: the dashboard base + confidential client come from the
        # shared resolver, so introspection (auth), token-exchange and API calls
        # always target the same host with the same credentials.
        _oauth = load_oauth_config()
        self._base_url = _oauth.api_base
        self._oauth_client_id = _oauth.client_id
        self._oauth_client_secret = _oauth.client_secret
        # Per-subject-token cache of exchanged dashboard tokens: user_token ->
        # _ExchangedToken, each entry lapsing shortly before its token expires.
        self._exchange_cache = TLRUCache(
            maxsize=EXCHANGE_CACHE_MAXSIZE, ttu=_reuse_until, timer=time.time
        )

        max_rate = int(os.environ.get("MAX_CALLS_PER_MINUTE", str(RATE_LIMIT)))
        self._rate_limiter = _SlidingWindowRateLimiter(max_rate, RATE_WINDOW)
        self._client: httpx.AsyncClient | None = None

        # Endpoint groups, one module per API area. Each sends through get/post/
        # patch/delete below, so auth, rate limiting and error handling stay here.
        self.discovery = DiscoveryApi(self)
        self.enrichment = EnrichmentApi(self)
        self.batch = BatchApi(self)
        self.content = ContentApi(self)
        self.account = AccountApi(self)
        self.exclusion_lists = ExclusionListsApi(self)

    async def _resolve_token(self) -> str:
        """Resolve the bearer token to send to the dashboard API.

        OAuth (HTTP) mode: the token on the request that carried this call is the
        user's MCP-audience token; per RFC 8693 we MUST NOT forward it to the API.
        Instead we exchange it (as a confidential client) for a separate
        dashboard-audience token and send that. A call with no authenticated
        request behind it is refused, never served with another credential.
        stdio mode: the single env API key.
        """
        if self._request_token is not None:
            user_token = self._request_token()
            if not user_token:
                logger.error("no authenticated request behind this call; refusing it")
                raise ApiError(
                    401, "No authenticated request for this call; re-authenticate."
                )
            return await self._exchange_token(user_token)
        if self._env_api_key:
            return self._env_api_key
        raise ApiError(
            401,
            "No bearer token available — provide INFLUENCERS_CLUB_API_KEY (stdio) "
            "or authenticate via OAuth (HTTP).",
        )

    async def ensure_exchangeable(self, user_token: str) -> bool:
        """Whether this subject token can still be exchanged for a dashboard token.

        Called from the auth layer before a tool runs, so that a token the
        dashboard has already deactivated is refused with a 401 the client renews
        from — instead of being admitted and then failing inside the tool, where
        the user sees it.

        Returns False ONLY when the dashboard definitively rejects the token
        (_exchange_token raises 401 on invalid_grant). Any other failure — network,
        timeout, 5xx, misconfiguration — returns True, so a wobble upstream can
        never turn into a mass logout here.
        """
        try:
            await self._exchange_token(user_token)
            return True
        except ApiError as e:
            return e.status != 401
        except Exception:
            return True

    async def _exchange_token(self, user_token: str) -> str:
        """Exchange the user's MCP-audience token for a dashboard-audience token
        (RFC 8693 token exchange), authenticating as the MCP confidential client.
        Cached per user token until shortly before the exchanged token expires."""
        cached = self._exchange_cache.get(user_token)
        if cached is not None:
            return cached.access_token
        if not self._oauth_client_id or not self._oauth_client_secret:
            raise ApiError(
                500,
                "OAuth client credentials not configured (MCP_OAUTH_CLIENT_ID / "
                "MCP_OAUTH_CLIENT_SECRET) — cannot exchange the user token.",
            )
        client = await self._get_client()
        try:
            resp = await client.post(
                "/public/v1/oauth/token/",
                data={
                    "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
                    "client_id": self._oauth_client_id,
                    "client_secret": self._oauth_client_secret,
                    "subject_token": user_token,
                    "subject_token_type": "urn:ietf:params:oauth:token-type:access_token",
                },
                timeout=DEFAULT_TIMEOUT,
            )
            if 400 <= resp.status_code < 500:
                # The dashboard returns an OAuth error code in the body
                # (invalid_grant vs invalid_scope vs invalid_request), all as 400.
                # raise_for_status() drops it, leaving the failures
                # indistinguishable in the logs — surface it before raising.
                # 4xx only: these bodies are fixed OAuth error strings, whereas a
                # 5xx on a DEBUG=True env renders a traceback whose locals hold the
                # subject token and client secret.
                logger.warning(
                    "token-exchange %s: %s", resp.status_code, _sanitize(resp.text[:300])
                )
                if "invalid_grant" in resp.text:
                    # The dashboard will not exchange this subject token, which means
                    # it is no longer active there — almost always because the user
                    # refreshed and the previous access token was deactivated, while
                    # our admission cache still vouches for it. Drop the cache entry
                    # so the next request re-introspects and gets the authoritative
                    # answer, and report 401 rather than the upstream 400: 400 reads
                    # as a permanent tool failure and strands the session until the
                    # user re-authorizes by hand, whereas 401 is the signal to renew.
                    self._exchange_cache.pop(user_token, None)
                    evicted = invalidate_cached_token(user_token)
                    logger.warning(
                        "token-exchange rejected the subject token; cleared "
                        "admission cache (hit=%s) and signalling re-auth",
                        evicted,
                    )
                    raise ApiError(
                        401,
                        "Access token is no longer valid upstream; re-authenticate.",
                    )
            resp.raise_for_status()
            payload = resp.json()
        except Exception as e:
            raise self._handle_error(e) from e
        dash_token = payload.get("access_token")
        if not dash_token:
            raise ApiError(502, "Token exchange returned no access_token.")
        # Stored with its lifetime; _reuse_until turns that into the deadline. A
        # token already inside the 30 s margin is simply not cached.
        self._exchange_cache[user_token] = _ExchangedToken(
            dash_token, int(payload.get("expires_in") or 0)
        )
        return dash_token

    async def _get_client(self) -> httpx.AsyncClient:
        """Return a shared AsyncClient, creating it lazily on first use."""
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                base_url=self._base_url,
                headers={"Accept": "application/json"},
                timeout=DEFAULT_TIMEOUT,
            )
        return self._client

    async def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {await self._resolve_token()}",
            "Accept": "application/json",
        }

    def _handle_error(self, e: Exception) -> ApiError:
        """Normalize exceptions into ApiError with credential redaction."""
        if isinstance(e, ApiError):
            return e
        if isinstance(e, httpx.HTTPStatusError):
            status = e.response.status_code
            code, retry_after = "", None
            try:
                body = e.response.json()
                msg = None
                if isinstance(body, dict):
                    code = str(body.get("error_code") or "")
                    wait = body.get("retry_after")
                    retry_after = wait if isinstance(wait, (int, float)) else None
                    msg = (body.get("message") or body.get("detail") or body.get("error")
                           or body.get("response_meta", {}).get("error_message"))
                if isinstance(msg, (list, dict)):
                    msg = _flatten_error(msg)
                if not msg:
                    # No recognized message key (e.g. DRF field-error dicts like
                    # {"filters": {"engagement_percent": [...]}} or list bodies) —
                    # include the body itself so the caller sees what was rejected.
                    msg = f"API error {status}: {_sanitize(json.dumps(body, ensure_ascii=False)[:300])}"
            except Exception:
                msg = f"API error {status}: {_sanitize(e.response.text[:200])}"
            # A limit is worth a retry only when the API names a short wait: a used-up
            # allowance names none, and the daily limit names the rest of the day.
            retryable = status >= 500 or (retry_after is not None and retry_after <= MAX_RETRY_WAIT)
            return ApiError(status, str(msg), retryable=retryable, code=code, retry_after=retry_after)
        if isinstance(e, httpx.TimeoutException):
            return ApiError(408, "Request timed out", retryable=True)
        if isinstance(e, RateLimitError):
            return ApiError(429, str(e), retryable=True)
        return ApiError(0, _sanitize(str(e)), retryable=False)

    async def get(
        self, path: str, params: dict[str, str] | None = None, timeout: float = DEFAULT_TIMEOUT
    ) -> Any:
        """Make a GET request."""
        logger.info("GET %s params=%s", path, params)
        client = await self._get_client()
        try:
            # Inside the try so RateLimitError normalizes to ApiError(429, retryable=True)
            self._rate_limiter.check()
            resp = await client.get(
                path,
                params=params,
                headers=await self._headers(),
                timeout=timeout,
            )
            logger.info("GET %s -> %s", path, resp.status_code)
            resp.raise_for_status()
            content_type = resp.headers.get("content-type", "")
            if "application/json" in content_type:
                return resp.json()
            return resp.text
        except Exception as e:
            raise self._handle_error(e) from e

    async def _send_json(
        self, method: str, path: str, body: dict[str, Any] | None, timeout: float
    ) -> Any:
        """Send a request with an optional JSON body. A 204 (no content) yields None."""
        logger.info("%s %s", method, path)
        client = await self._get_client()
        try:
            self._rate_limiter.check()
            headers = await self._headers()
            if body is not None:
                headers["Content-Type"] = "application/json"
            resp = await client.request(method, path, json=body, headers=headers, timeout=timeout)
            logger.info("%s %s -> %s", method, path, resp.status_code)
            resp.raise_for_status()
            if resp.status_code == 204:
                return None
            return resp.json()
        except Exception as e:
            raise self._handle_error(e) from e

    async def post(self, path: str, body: dict[str, Any], timeout: float = DEFAULT_TIMEOUT) -> Any:
        """Make a POST request with JSON body."""
        return await self._send_json("POST", path, body, timeout)

    async def patch(self, path: str, body: dict[str, Any], timeout: float = DEFAULT_TIMEOUT) -> Any:
        """Make a PATCH request with JSON body."""
        return await self._send_json("PATCH", path, body, timeout)

    async def delete(
        self, path: str, body: dict[str, Any] | None = None, timeout: float = DEFAULT_TIMEOUT
    ) -> Any:
        """Make a DELETE request, with a JSON body where the endpoint takes one."""
        return await self._send_json("DELETE", path, body, timeout)

    async def download_file(self, url: str, path: Path, timeout: float = BATCH_TIMEOUT) -> None:
        """Stream a presigned link to ``path``. The link signs itself, so no API credentials go with it."""
        client = await self._get_client()
        try:
            async with client.stream("GET", url, timeout=timeout) as resp:
                resp.raise_for_status()
                with open(path, "wb") as fh:
                    async for chunk in resp.aiter_bytes():
                        fh.write(chunk)
        except BaseException as e:  # also a cancelled download
            path.unlink(missing_ok=True)  # no half-written file left behind
            if isinstance(e, httpx.HTTPError):
                # httpx puts the URL in its message; a signed link must not reach the chat.
                raise ApiError(502, f"Downloading the results file failed ({type(e).__name__})", retryable=True) from None
            raise

    async def post_multipart(
        self, path: str, files: dict, data: dict[str, str], timeout: float = BATCH_TIMEOUT
    ) -> Any:
        """Make a POST request with multipart/form-data (for batch uploads)."""
        logger.info("POST %s (multipart) mode=%s", path, data.get("enrichment_mode", "?"))
        client = await self._get_client()
        try:
            self._rate_limiter.check()
            resp = await client.post(
                path,
                files=files,
                data=data,
                headers=await self._headers(),
                timeout=timeout,
            )
            logger.info("POST %s -> %s", path, resp.status_code)
            resp.raise_for_status()
            return resp.json()
        except Exception as e:
            error = self._handle_error(e)
            # A timeout or a 5xx on the POST itself: the API may have started the batch
            # before its answer was lost, and a second batch is charged as well.
            if not isinstance(e, ApiError) and (error.status == 408 or error.status >= 500):
                error.retryable = False
                error.message += " (the batch may already be running: ask the user before sending it again)"
            raise error from e
