"""
Influencers Club MCP Server

MCP server exposing the Influencers Club public API for creator enrichment,
discovery, batch operations, content data, and account management.
"""

import asyncio
import hashlib
import importlib.metadata
import json
import logging
import ntpath
import os
import posixpath
import re
import time as _time
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any, Optional

from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.server import TransportSecuritySettings
from mcp.server.lowlevel.server import request_ctx
from pydantic import BeforeValidator, Field

from .api_client import ApiError, InfluencersApiClient
from .auth import IntrospectionUnavailableMiddleware
from .csv_export import creators_to_csv
from .csv_import import count_csv_rows, mostly_emails, normalize_csv
from .file_url import fetch_csv
from .discovery_filters import DiscoveryFilters, coerce_filters
from .enrich_results import (
    ENRICH_ANALYTICS_SECTIONS,
    ENRICH_SECTIONS,
    AnalyticsSection,
    Detail,
    EnrichSection,
    shape_profile,
    shape_result,
    validate_detail,
    validate_sections,
)
from .log_config import configure_logging

logger = logging.getLogger(__name__)

# ─── Constants ─────────────────────────────────────────────────────────
def _is_docker() -> bool:
    """Detect if running inside a Docker container."""
    return os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv")

def _default_data_dir() -> str:
    """Find the best directory for exports/imports outside Docker."""
    # If installed editable (pip install -e .), use the repo folder
    repo_dir = Path(__file__).resolve().parent.parent
    if (repo_dir / "pyproject.toml").exists():
        return str(repo_dir)
    # Otherwise (pip install .), use ~/influencers-club-mcp
    return str(Path.home() / "influencers-club-mcp")

_DATA_DIR = _default_data_dir()
_DEFAULT_EXPORTS = "/exports" if _is_docker() else os.path.join(_DATA_DIR, "exports")
_DEFAULT_IMPORTS = "/imports" if _is_docker() else os.path.join(_DATA_DIR, "imports")

OUTPUT_DIR = os.environ.get("OUTPUT_DIR", _DEFAULT_EXPORTS)
IMPORTS_DIR = os.environ.get("IMPORTS_DIR", _DEFAULT_IMPORTS)
MAX_EXPORT_PAGES = 10
CONFIG_FILE = os.path.join(OUTPUT_DIR, ".ic_config.json")
UPLOAD_PORT = int(os.environ.get("UPLOAD_PORT", "8090"))


def _get_export_host_dir() -> str:
    """Get the host export path — from saved config file, then env var fallback."""
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE) as f:
                cfg = json.load(f)
            if cfg.get("export_host_dir"):
                return _expand(cfg["export_host_dir"])
        except (json.JSONDecodeError, OSError):
            pass
    return _expand(os.environ.get("EXPORT_HOST_DIR", ""))


def _expand(path: str) -> str:
    """~ means the home of the machine the server runs on, so only outside Docker."""
    return path if _is_docker() else os.path.expanduser(path)


def _export_write_dir() -> Path:
    """The folder export files are written to and read back from.

    In Docker, OUTPUT_DIR is the mount of the folder the user chose. Anywhere else
    nothing is mounted, so the chosen folder itself is used.
    """
    host_dir = _get_export_host_dir()
    return Path(host_dir) if host_dir and not _is_docker() else Path(OUTPUT_DIR)


def _export_dirs() -> list[Path]:
    """Folders searched for existing exports: the current one, then the server's own folder
    (where exports went before the chosen folder was used outside Docker)."""
    return list(dict.fromkeys([_export_write_dir(), Path(OUTPUT_DIR)]))


def _host_export_path(path: Path) -> str:
    """Where the user finds an export file, in the path style of their machine. In Docker the
    host can be Windows while the server runs on Linux."""
    host_dir = _get_export_host_dir()
    if not host_dir or path.parent != _export_write_dir():
        return str(path)
    windows = "\\" in host_dir or host_dir[1:2] == ":"
    return (ntpath if windows else posixpath).join(host_dir, path.name)

DISCOVERY_PLATFORMS = ("instagram", "youtube", "tiktok", "twitch", "twitter", "onlyfans")
ENRICHMENT_PLATFORMS = DISCOVERY_PLATFORMS
CONTENT_PLATFORMS = ("instagram", "tiktok", "youtube")
OVERLAP_PLATFORMS = ("instagram", "tiktok", "youtube")
# find_similar: the discovery API has no Twitter "similar" schema — 5 platforms only.
SIMILAR_PLATFORMS = ("instagram", "youtube", "tiktok", "twitch", "onlyfans")
# Connected-socials + raw handle enrichment accept a wider set (11) than discovery.
SOCIAL_PLATFORMS = (
    "instagram", "youtube", "tiktok", "onlyfans", "twitter",
    "snapchat", "discord", "pinterest", "facebook", "linkedin", "twitch",
)
# Full enrichment intentionally steers linkedin to the cheaper raw endpoint.
ENRICH_FULL_PLATFORMS = tuple(p for p in SOCIAL_PLATFORMS if p != "linkedin")
# The analytics tier carries no data for the scraper-only platforms and rejects
# them with a 400. Spelled out rather than aliased to DISCOVERY_PLATFORMS: the
# members match today but the two answer different questions and would drift.
ENRICH_ANALYTICS_PLATFORMS = ("instagram", "youtube", "tiktok", "twitch", "twitter", "onlyfans")
VALID_SORT_BY = ("relevancy", "engagement_rate", "number_of_followers", "growth_rate")

# Rejected rather than silently ignored: neither ever filtered anything, so
# clients were charged for the matches they asked to leave out.
BATCH_ENRICHMENT_UNSUPPORTED_FIELDS = {
    "min_followers": (
        "Not supported on batch enrichment. Each result carries a "
        "'followers' count to filter on; to search by follower count use "
        "'number_of_followers' with the discovery search tool instead."
    ),
    "exclude_platforms": (
        "Not supported on batch enrichment. Email enrichment returns only "
        "the platform with the highest follower count."
    ),
}

CREDIT_COSTS = {
    "discovery": 0.01, "similar": 0.01, "overlap": 1, "socials": 0.5,
    "handle_raw": 0.03, "handle_full": 1, "email_basic": 0.05,
    "posts": 0.03, "post_detail": 0.03,
}

# Claude Code parks a tool result over ~25k tokens in a file instead of showing
# it to the model; a tool can raise its own ceiling to this hard maximum. The
# compacted enrichment results reach ~21k tokens on the largest creators, and
# detail="full" or "raw" go over 25k.
_LARGE_RESULT_META = {"anthropic/maxResultSizeChars": 500_000}

# ─── Initialize ────────────────────────────────────────────────────────
# Logging first: build_auth() below already logs, and FastMCP() only installs
# its own line-wrapping handler while the root logger is still unconfigured.
LOG_LEVEL = configure_logging()

# Hosted (HTTP) mode is on whenever MCP_TRANSPORT selects an HTTP transport.
# Used to (a) configure DNS-rebinding/Origin protection, (b) gate localhost-only
# tools that don't make sense on shared infra.
HTTP_MODE = os.environ.get("MCP_TRANSPORT", "stdio").lower() in ("http", "streamable-http")

# Comma-separated lists, e.g. ALLOWED_ORIGINS="https://claude.ai,https://claude.com"
def _split_csv(name: str) -> list[str]:
    raw = os.environ.get(name, "")
    return [p.strip() for p in raw.split(",") if p.strip()]

_transport_security = (
    TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=_split_csv("ALLOWED_HOSTS"),
        allowed_origins=_split_csv("ALLOWED_ORIGINS"),
    )
    if HTTP_MODE
    else None
)

_mcp_kwargs: dict[str, Any] = {}
# Only built in HTTP mode; stdio has no bearer tokens to verify.
_token_verifier = None
if HTTP_MODE:
    _mcp_kwargs["transport_security"] = _transport_security
    _mcp_kwargs["host"] = os.environ.get("MCP_HOST", "0.0.0.0")
    _mcp_kwargs["port"] = int(os.environ.get("MCP_PORT", "8000"))
    _mcp_kwargs["streamable_http_path"] = os.environ.get("MCP_PATH", "/mcp")
    # A throwaway transport and session per request, no Mcp-Session-Id. A stateful
    # session lives in one process's memory, and the hosted server sits behind a
    # load balancer with no stickiness: a request landing on another instance is a
    # 404 "Session not found", and every deploy drops every session. Nothing here
    # needs a session: no tool pushes progress, elicitation or sampling to the
    # client. What it costs: a client's notifications/cancelled lands in its own
    # throwaway session, so an interrupted tool call still finishes its one
    # upstream request; only the initialize request ever sees clientInfo (see
    # _get_mcp_client_name); and the SDK enters FastMCP's lifespan per request,
    # so this server must never be given one.
    _mcp_kwargs["stateless_http"] = True
    # The SDK tears each request's transport down afterwards and says so at INFO
    # ("Terminating session: None"), once per request; that logger has nothing
    # else to say at INFO. Left alone when debugging, where its DEBUG lines matter.
    if LOG_LEVEL != "DEBUG":
        logging.getLogger("mcp.server.streamable_http").setLevel(logging.WARNING)

    # OAuth 2.1 resource-server mode (opt-in via MCP_OAUTH_ENABLED). Validates
    # dashboard-issued access tokens; the SDK then auto-serves the protected-
    # resource metadata + 401 WWW-Authenticate discovery that Claude needs.
    # When disabled, behaviour is unchanged (single shared env token).
    from .auth import build_auth

    _token_verifier, _auth_settings = build_auth()
    if _token_verifier is not None and _auth_settings is not None:
        _mcp_kwargs["token_verifier"] = _token_verifier
        _mcp_kwargs["auth"] = _auth_settings

# Server-level instructions. The hosted (HTTP) variant must only describe tools that
# actually exist in hosted mode — file tools and the batch upload tools are
# stdio-only, so their sections are appended only for stdio. Keep wording descriptive (what tools do), not behavioral.
_INSTRUCTIONS_CORE = (
    "MCP server for the Influencers Club API: creator discovery, enrichment, and content analytics.\n\n"
    "Pasted links and usernames: a profile link, an @username or a username on its own is enough to "
    "look a creator up. enrich_by_handle_raw is the cheapest first look (0.03 credits). The same "
    "username can be a different person on another platform, and the follower count helps tell them apart. "
    "Several usernames in one message are looked up one by one. get_post_details opens a post, reel or "
    "video link.\n\n"
    "Errors: tool errors are JSON with a message field; if an error includes a user_message, "
    "that text is written for the end user. On limit/quota errors, further calls will keep "
    "failing until the limit resets.\n\n"
    "Sorting: sort_by options are relevancy, engagement_rate, number_of_followers, and growth_rate "
    "(growth_rate only on instagram/tiktok/youtube; number_of_followers not on OnlyFans; relevancy is "
    "desc-only). Default is relevancy. For topical queries, ai_search + relevancy ranks best matches "
    "first; a number_of_followers filter constrains audience size. Result order reflects that ranking.\n\n"
    "Pagination: pages are 0-indexed (first page = 0).\n\n"
    "Credits: every discovery/enrichment result costs credits (amounts are stated on each tool). "
    "The limit parameter controls spend — it defaults to the requested amount, max 50 per request.\n\n"
    "discover_creators: 'ai_search' does semantic niche/topic search and works best with the user's "
    "own words. 'hashtags' and 'keywords_in_bio' are separate, literal filters.\n\n"
    "Exclusion lists: team-shared, per-platform blocklists of creator handles (free, no credits). "
    "Specific lists are addressed by id (list_exclusion_lists, create_exclusion_list, get_exclusion_list, "
    "rename_exclusion_list, delete_exclusion_list, get_exclusion_list_handles, add_to_exclusion_list, "
    "remove_from_exclusion_list); each platform also has one default list addressed by platform "
    "(get_default_exclusion_list, get_default_exclusion_list_handles, add_to_default_exclusion_list, "
    "remove_from_default_exclusion_list). A list only affects a search when the discover_creators or "
    "find_similar_creators filters carry exclude_list (ids), exclude_default_list or exclude_all_lists.\n\n"
    "Bulk enrichment runs as batch jobs: create_batch_enrichment starts one from up to 200 handles or "
    "emails passed in 'values', or from a public share link to a CSV or Google Sheet passed in "
    "'file_url' (first call returns a mode menu; a second call with the chosen mode "
    "starts it), get_batch_status reports progress, resume_batch continues a paused one, and "
    "download_batch_results returns a finished batch's results as a CSV: a download link on the hosted "
    "server, a saved file on a local install. A link expires; call the tool again for a fresh one. "
    "A batch keeps running on the server between checks.\n"
)

_INSTRUCTIONS_STDIO_EXTRAS = (
    "\nLocal-only tools (this stdio session): discover_creators_to_file saves discovery results "
    "to CSV on disk. A bigger batch starts from a CSV file: get_upload_url provides the CSV upload "
    "page, wait_for_upload blocks until the file lands, and create_batch_enrichment takes the file "
    "as csv_file_path. The uploaded CSV needs a 'handle' or 'email' header.\n"
)

class _FastMCP(FastMCP):
    """FastMCP whose HTTP app answers 503 while the dashboard cannot verify tokens.

    The SDK builds its auth middleware inside streamable_http_app() and answers 401
    to every verifier failure. IntrospectionUnavailableMiddleware has to sit outside
    that stack, so it is added here, on the app the SDK hands back.
    """

    def tool(self, *args, structured_output: bool | None = False, **kwargs):
        # Every tool returns a JSON string. Left to infer, the SDK wraps it a second
        # time as structuredContent {"result": text}, and Claude Code shows the model
        # that form: the same JSON escaped inside a string (+12% characters, measured
        # on an analytics result) and every result sent twice on the wire.
        return super().tool(*args, structured_output=structured_output, **kwargs)

    def streamable_http_app(self):
        app = super().streamable_http_app()
        if self._token_verifier is not None:
            app.add_middleware(IntrospectionUnavailableMiddleware)
        return app


mcp = _FastMCP(
    "influencers-club",
    instructions=_INSTRUCTIONS_CORE + ("" if HTTP_MODE else _INSTRUCTIONS_STDIO_EXTRAS),
    log_level=LOG_LEVEL,
    **_mcp_kwargs,
)
# Stateless mode rebuilds the initialize options per request, and without a
# version the SDK reads mcp's package metadata from disk each time. Pin it once;
# the advertised serverInfo.version is the same value the SDK would look up.
mcp._mcp_server.version = importlib.metadata.version("mcp")

# Unauthenticated health probe for the ALB target group. See issue #13.
if HTTP_MODE:
    from starlette.requests import Request
    from starlette.responses import JSONResponse

    @mcp.custom_route("/healthcheck/", methods=["GET"])
    async def healthcheck(_request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    # OpenAI Apps directory domain verification (GRO-646). The submission portal
    # issues a challenge token that must be served as a bare string — no JSON —
    # at this exact path on the MCP host. Unset env var → 404, route is inert.
    @mcp.custom_route("/.well-known/openai-apps-challenge", methods=["GET"])
    async def openai_apps_challenge(_request: Request) -> "Response":
        token = os.environ.get("OPENAI_APPS_CHALLENGE_TOKEN", "").strip()
        if not token:
            return Response(status_code=404)
        return Response(content=token, media_type="text/plain")

    # OAuth glue for the Claude.ai connector. Claude looks for the AS metadata AND
    # the authorize/token/register endpoints ON THE MCP HOST (same-origin as the
    # resource); FastMCP serves none of these, so the flow 404s before consent. We
    # serve the AS metadata advertising this host's own endpoints, then redirect/
    # proxy those to the dashboard (the real AS, reached the same way auth.py's
    # introspection already reaches it). The dashboard runs consent and mints +
    # validates every token; the MCP forwards the OAuth protocol messages, filling in
    # what some clients leave out (see oauth_proxy.py), and never passes a token
    # through, so it stays a plain resource server.
    import httpx

    from urllib.parse import urlsplit as _urlsplit
    from starlette.responses import RedirectResponse, Response

    from .oauth_config import load_oauth_config as _load_oauth_config
    from .oauth_proxy import authorize_params, map_openid_scope, proxy_post

    _oauth = _load_oauth_config()
    _DASH = _oauth.api_base.rstrip("/")
    _u = _urlsplit(_oauth.resource)
    _MCP_ORIGIN = f"{_u.scheme}://{_u.netloc}"

    @mcp.custom_route("/.well-known/oauth-authorization-server", methods=["GET"])
    async def oauth_authorization_server(_request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "issuer": _MCP_ORIGIN,
                "authorization_endpoint": f"{_MCP_ORIGIN}/authorize",
                "token_endpoint": f"{_MCP_ORIGIN}/token",
                "registration_endpoint": f"{_MCP_ORIGIN}/register",
                "response_types_supported": ["code"],
                "grant_types_supported": ["authorization_code", "refresh_token"],
                "code_challenge_methods_supported": ["S256"],
                "token_endpoint_auth_methods_supported": ["none", "client_secret_post"],
                "scopes_supported": _oauth.scopes or ["all"],
            },
            headers={
                "Access-Control-Allow-Origin": "*",
                "Cache-Control": "public, max-age=3600",
            },
        )

    @mcp.custom_route("/authorize", methods=["GET"])
    async def oauth_authorize(request: Request) -> RedirectResponse:
        # Browser-facing: hand off to the dashboard's real authorize endpoint,
        # preserving client_id / PKCE / redirect_uri / state / resource, with the
        # fallbacks in authorize_params.
        params = authorize_params(request.query_params, _oauth.resource)
        target = httpx.URL(f"{_DASH}/public/v1/oauth/authorize/", params=params)
        return RedirectResponse(url=str(target), status_code=302)

    @mcp.custom_route("/token", methods=["POST"])
    async def oauth_token(request: Request) -> Response:
        form = dict(await request.form())
        return await proxy_post(_DASH, "/public/v1/oauth/token/", data=form)

    @mcp.custom_route("/register", methods=["POST"])
    async def oauth_register(request: Request) -> Response:
        try:
            client = await request.json()
        except ValueError:
            client = None
        if not isinstance(client, dict):
            return JSONResponse({"error": "invalid_client_metadata"}, status_code=400)
        client = map_openid_scope(client, "/register")
        return await proxy_post(_DASH, "/public/v1/oauth/register/", json=client)


def _request_token() -> str | None:
    """The bearer token verified for the HTTP request that carried the current message.

    Not get_access_token(): that reads a contextvar, and in stateful streamable HTTP
    every message of a session is handled in a task started during the session's
    initialize request, so it keeps returning the token the session was opened with
    even after the client has rotated it. The SDK attaches each message's own HTTP
    request to the request context, and the auth middleware leaves the user it
    verified for that request in the request's scope.
    """
    ctx = request_ctx.get(None)  # None outside any message
    user = ctx.request.scope.get("user") if ctx and ctx.request else None
    if isinstance(user, AuthenticatedUser):
        return user.access_token.token or None
    return None


# With OAuth on, every API call must use the token its own request was authenticated
# with, so the client is handed the reader above and refuses a call without one
# rather than fall back to the env key. The client itself knows nothing of the SDK.
client = InfluencersApiClient(
    request_token=_request_token if _token_verifier is not None else None
)

# Let the token verifier ask the API client whether a token is still exchangeable.
# Wired here because the verifier is built before the client exists, and doing it
# this way keeps auth.py free of any import back into api_client.
if _token_verifier is not None:
    _token_verifier.set_exchange_probe(client.ensure_exchangeable)


def stdio_only_tool(*tool_args, **tool_kwargs):
    """Register a tool only in stdio mode.

    Used for tools that depend on a local filesystem or the localhost upload
    server — they have no equivalent on shared infra. In HTTP mode the function
    is left undecorated and never exposed to the client. The hosted version
    will replace these with presigned-URL flows once the dashboard team ships
    the S3 endpoints.
    """
    if HTTP_MODE:
        def _passthrough(fn):
            return fn
        return _passthrough
    return mcp.tool(*tool_args, **tool_kwargs)


# ─── Helpers ───────────────────────────────────────────────────────────
def _validate_platform(platform: str, allowed: tuple) -> str:
    p = platform.strip().lower()
    if p not in allowed:
        raise ValueError(f"Invalid platform '{p}'. Must be one of: {', '.join(allowed)}")
    return p


def _validate_ai_search(query: str) -> str:
    q = query.strip()
    if len(q) < 3 or len(q) > 150:
        raise ValueError("ai_search must be 3-150 characters")
    return q


def _validate_sort(sort_by: str, sort_order: str, platform: str) -> None:
    if sort_order not in ("asc", "desc"):
        raise ValueError(f"Invalid sort_order '{sort_order}'. Must be 'asc' or 'desc'")
    if sort_by not in VALID_SORT_BY:
        raise ValueError(f"Invalid sort_by '{sort_by}'. Must be one of: {', '.join(VALID_SORT_BY)}")
    if sort_by == "relevancy" and sort_order == "asc":
        raise ValueError("sort_by='relevancy' only supports sort_order='desc'")
    if platform == "onlyfans" and sort_by == "number_of_followers":
        raise ValueError("OnlyFans does not support sorting by number_of_followers. Use relevancy, engagement_rate, or growth_rate.")
    if sort_by == "growth_rate" and platform not in ("instagram", "tiktok", "youtube"):
        raise ValueError(f"growth_rate sorting is only available on instagram, tiktok, youtube — not {platform}")


# The follower-count filter uses a different key per platform; sending the wrong
# key makes the API silently drop the cap (unfiltered results). Callers pass a
# single `number_of_followers` filter and we remap it to the platform's key.
_FOLLOWER_FILTER_KEY = {
    "instagram": "number_of_followers",
    "tiktok": "number_of_followers",
    "twitter": "number_of_followers",
    "youtube": "number_of_subscribers",
    "twitch": "followers",
    "onlyfans": None,  # OnlyFans has no follower-count filter
}

def _map_follower_filter(filters: dict, platform: str) -> dict:
    """Remap the caller's `number_of_followers` filter to the correct per-platform key.
    Without this the API silently ignores a wrong-platform follower filter. The value is
    already a canonical {min,max} dict here (Range folds aliases at validation time)."""
    if "number_of_followers" not in filters:
        return filters
    target = _FOLLOWER_FILTER_KEY.get(platform)
    if target is None:
        raise ValueError(
            f"{platform} has no follower-count filter — remove 'number_of_followers'."
        )
    filters = dict(filters)
    filters[target] = filters.pop("number_of_followers")
    return filters


def _validate_handle(handle: str) -> str:
    h = handle.strip()
    if not h or len(h) > 200:
        raise ValueError("Handle must be 1-200 characters")
    return h


def _dump_json(obj: Any) -> str:
    """Compact JSON with non-ASCII text as it is, so a large result spends its characters
    on data rather than on indentation and escape sequences (escaped, a 120-character
    caption in another script runs to 700)."""
    text = json.dumps(obj, separators=(",", ":"), ensure_ascii=False)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        # A lone UTF-16 surrogate in the API's text (a caption cut mid-emoji upstream)
        # cannot travel as UTF-8; escaped JSON carries it, as every result used to go.
        text = json.dumps(obj, separators=(",", ":"))
    return text


_MAX_IDS_IN_ERROR = 10


def _validate_handles(handles: list[str]) -> list[str]:
    """Strip and drop blank entries. No length cap: an entry may be a full profile URL,
    and the API lowercases, strips '@' and reduces URLs to the handle itself."""
    cleaned = [h.strip() for h in handles if h and h.strip()]
    if not cleaned:
        raise ValueError("handles must contain at least one non-empty handle")
    return cleaned


def _validate_list_name(name: str) -> str:
    """Strip an exclusion-list name and reject a blank one."""
    name = name.strip()
    if not name:
        raise ValueError("name must not be blank")
    return name


async def _check_exclusion_lists(filters: dict, platform: str) -> None:
    """Fail before a search when filters.exclude_list names lists that would not apply.

    The API drops ids that are not the team's or not for the searched platform without
    an error — it notes them only in response_meta, which the public response strips —
    so the search would run unfiltered and still cost credits. One free GET of the
    team's lists catches that first. When that lookup itself fails the search is not
    run either: unverified ids could mean paying for unfiltered results.
    """
    ids = filters.get("exclude_list") or []
    # With exclude_all_lists the API applies every list for the platform, whatever the ids say.
    if not ids or filters.get("exclude_all_lists"):
        return
    try:
        lists = await client.exclusion_lists.list_all()
    except ApiError as e:
        logger.warning("exclude_list not verified, search not run: lists lookup failed with %s", e.status)
        raise
    if not isinstance(lists, list) or not all(isinstance(item, dict) and "id" in item for item in lists):
        logger.warning("exclude_list not verified, search not run: unreadable lists response")
        raise ValueError(
            "exclude_list could not be verified (your exclusion lists could not be read), so the search "
            "was not run: the API ignores ids that are not this platform's without notice. Try again."
        )
    by_id = {item["id"]: item for item in lists}
    unknown = sorted({i for i in ids if i not in by_id})
    wrong_platform = sorted({i for i in ids if i in by_id and by_id[i].get("platform") != platform})
    def more(found: list) -> str:
        # Name a few; a caller can send any number of ids.
        extra = len(found) - _MAX_IDS_IN_ERROR
        return f" and {extra} more" if extra > 0 else ""

    problems = []
    if unknown:
        problems.append(f"not found in your team: {unknown[:_MAX_IDS_IN_ERROR]}{more(unknown)}")
    if wrong_platform:
        problems.append(
            f"not {platform} lists: "
            + ", ".join(f"{i} ({by_id[i].get('platform')})" for i in wrong_platform[:_MAX_IDS_IN_ERROR])
            + more(wrong_platform)
        )
    if problems:
        raise ValueError(
            "exclude_list names exclusion lists the API would ignore — "
            + "; ".join(problems)
            + ". Use list_exclusion_lists to find ids for this platform."
        )



def _error_response(e: Exception) -> str:
    if isinstance(e, ApiError):
        return json.dumps({"error": True, "status": e.status, "message": e.message, "retryable": e.retryable})
    if isinstance(e, ValueError):
        return json.dumps({"error": True, "message": str(e)})
    return json.dumps({"error": True, "message": f"Unexpected error: {type(e).__name__}: {e}"})


def _get_mcp_client_name() -> str:
    """The name the client gave at initialize, "" when the session never saw one.

    Over stdio the session handled the client's initialize request. Over HTTP the
    server is stateless (see the FastMCP kwargs above): every request gets a fresh
    session that never saw an initialize, so this is always "" there, which callers
    treat as the most restricted client.
    """
    ctx = request_ctx.get(None)  # None outside any message
    params = ctx.session.client_params if ctx is not None else None
    return params.clientInfo.name if params is not None else ""


_HAS_EMAIL_DESC = (
    "When `true`, only creators we have an email for are returned. "
    "When `false` or left out, creators without an email are included too."
)


# ═══════════════════════════════════════════════════════════════════════
# 1. DISCOVER CREATORS
# ═══════════════════════════════════════════════════════════════════════
@mcp.tool(
    name="discover_creators",
    annotations={"title": "Discover Creators", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True},
)
async def discover_creators(
    platform: Annotated[str, Field(description="Social media platform to search (instagram, youtube, tiktok, twitch, twitter, onlyfans)")],
    page: Annotated[int, Field(description="Page number (0-indexed, first page = 0)", ge=0)] = 0,
    limit: Annotated[int, Field(description="Results per page (1-50)", ge=1, le=50)] = 20,
    sort_by: Annotated[str, Field(description="Sort field: relevancy, engagement_rate, number_of_followers, growth_rate. Can be combined with ai_search. growth_rate only on instagram/tiktok/youtube. number_of_followers not on onlyfans. relevancy only supports desc")] = "relevancy",
    sort_order: Annotated[str, Field(description="Sort direction: asc or desc (relevancy only supports desc)")] = "desc",
    ai_search: Annotated[Optional[str], Field(description="AI-powered semantic search for niche/topic queries (3-150 chars). Short queries work best (e.g., 'fitness', 'retro gaming'). It matches topics, not numbers: follower, engagement and view ranges belong in filters. For topical searches keep sort_by=relevancy and constrain size with the number_of_followers filter — sorting by followers ranks the biggest matches, not the most relevant.")] = None,
    filters: Annotated[Optional[DiscoveryFilters], Field(description="Structured filters — every legal filter is a property of this object. Some fields apply only to certain platforms.")] = None,
    has_email: Annotated[Optional[bool], Field(description=_HAS_EMAIL_DESC)] = None,
) -> str:
    """Search the Influencers.club database to discover creators/influencers. Returns profiles with basic stats.
    Costs 0.01 credits per creator returned.
    Results are returned in the API's ranking order, which is meaningful (relevance/sort position)."""
    try:
        platform = _validate_platform(platform, DISCOVERY_PLATFORMS)
        _validate_sort(sort_by, sort_order, platform)
        f = coerce_filters(filters)
        f = _map_follower_filter(f, platform)
        await _check_exclusion_lists(f, platform)
        # ai_search may arrive top-level (preferred) or inside filters; top-level wins.
        ai_search = ai_search or f.pop("ai_search", None)
        if ai_search:
            ai_search = _validate_ai_search(ai_search)
            f["ai_search"] = ai_search

        result = await client.discovery.search(
            platform, f, page=page, limit=limit, sort_by=sort_by, sort_order=sort_order, has_email=has_email
        )
        return json.dumps(result, indent=2)
    except Exception as e:
        return _error_response(e)


# ═══════════════════════════════════════════════════════════════════════
# 1b. DISCOVER CREATORS TO FILE
# ═══════════════════════════════════════════════════════════════════════
@stdio_only_tool(
    name="discover_creators_to_file",
    annotations={"title": "Discover Creators to File", "readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
)
async def discover_creators_to_file(
    platform: Annotated[str, Field(description="Social media platform to search")],
    pages: Annotated[int, Field(description="Number of pages to fetch (1-10, 50 creators per page)", ge=1, le=10)] = 1,
    sort_by: Annotated[str, Field(description="Sort field: relevancy, engagement_rate, number_of_followers, growth_rate. Can be combined with ai_search")] = "relevancy",
    sort_order: Annotated[str, Field(description="Sort direction: asc or desc (relevancy only supports desc)")] = "desc",
    ai_search: Annotated[Optional[str], Field(description="AI-powered semantic search (3-150 chars). Can be combined with any sort_by.")] = None,
    filters: Annotated[Optional[DiscoveryFilters], Field(description="Structured filters (same schema as discover_creators)")] = None,
    has_email: Annotated[Optional[bool], Field(description=_HAS_EMAIL_DESC)] = None,
    filename: Annotated[Optional[str], Field(description="Optional custom filename (without extension). Defaults to auto-generated.")] = None,
) -> str:
    """Search creators and save results directly to a CSV file on disk. Fetches multiple pages automatically
    (up to 10 pages / 500 creators). Returns the file path and summary stats instead of raw data.
    Costs 0.01 credits per creator returned.
    Use this when the user wants to save, export, or download a list of creators."""
    try:
        platform = _validate_platform(platform, DISCOVERY_PLATFORMS)
        _validate_sort(sort_by, sort_order, platform)
        total_pages = min(pages, MAX_EXPORT_PAGES)
        f = coerce_filters(filters)
        f = _map_follower_filter(f, platform)
        await _check_exclusion_lists(f, platform)

        ai_search = ai_search or f.pop("ai_search", None)
        if ai_search:
            ai_search = _validate_ai_search(ai_search)
            f["ai_search"] = ai_search

        # Ensure output directory exists
        output_path = _export_write_dir()
        output_path.mkdir(parents=True, exist_ok=True)

        # Fetch all pages (0-indexed)
        all_creators: list[dict[str, Any]] = []
        total_available = 0

        for page in range(0, total_pages):
            result = await client.discovery.search(
                platform, f, page=page, limit=50, sort_by=sort_by, sort_order=sort_order, has_email=has_email
            )

            accounts = result.get("accounts", [])
            if accounts:
                all_creators.extend(accounts)

            if page == 0:
                total_available = result.get("total", 0)

            # Stop if we've fetched all available results
            if not accounts or len(accounts) < 50:
                break

        # Generate CSV
        csv_content = creators_to_csv(all_creators)

        # Generate filename
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H-%M-%S")
        if filename:
            safe_name = re.sub(r"[^a-zA-Z0-9_-]", "_", filename)[:100]
        else:
            safe_name = f"{platform}_discovery_{ts}"

        file_name = f"{safe_name}.csv"
        file_path = output_path / file_name
        file_path.write_text(csv_content, encoding="utf-8")

        return json.dumps({
            "success": True,
            "file": _host_export_path(file_path),
            "container_path": str(file_path),
            "total_creators_exported": len(all_creators),
            "total_available": total_available,
            "pages_fetched": min(total_pages, max(1, (len(all_creators) + 49) // 50)),
            "platform": platform,
            "sort_by": sort_by,
            "sort_order": sort_order,
            "filters_applied": bool(f),
            "ai_search": ai_search,
        }, indent=2)
    except Exception as e:
        return _error_response(e)


# ═══════════════════════════════════════════════════════════════════════
# 2. FIND SIMILAR CREATORS
# ═══════════════════════════════════════════════════════════════════════
@mcp.tool(
    name="find_similar_creators",
    annotations={"title": "Find Similar Creators", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True},
)
async def find_similar_creators(
    platform: Annotated[str, Field(description="Platform of the reference creator (instagram, youtube, tiktok, twitch, onlyfans). The same username can exist on several platforms, so this must match the platform the user means.")],
    filter_key: Annotated[str, Field(description='How to identify the creator: "url", "username", or "id"')] = "username",
    filter_value: Annotated[str, Field(description="The creator's URL, username, or platform ID")] = "",
    filters: Annotated[Optional[DiscoveryFilters], Field(description="Structured filters (same schema as discover_creators)")] = None,
    has_email: Annotated[Optional[bool], Field(description=_HAS_EMAIL_DESC)] = None,
    page: Annotated[int, Field(description="Page number (0-indexed, first page = 0)", ge=0)] = 0,
    limit: Annotated[int, Field(description="Results per page (1-50)", ge=1, le=50)] = 20,
) -> str:
    """Find creators similar to a specified creator. Always sorted by relevancy (no custom sort).
    Costs 0.01 credits per creator returned.
    Results are returned in relevance order, which is meaningful. No CSV export exists for similar creators."""
    try:
        if not filter_value or not filter_value.strip():
            raise ValueError("filter_value is required")
        platform = _validate_platform(platform, SIMILAR_PLATFORMS)
        if filter_key not in ("url", "username", "id"):
            raise ValueError("filter_key must be 'url', 'username', or 'id'")
        filter_value = _validate_handle(filter_value)
        f = coerce_filters(filters)
        f = _map_follower_filter(f, platform)
        await _check_exclusion_lists(f, platform)

        result = await client.discovery.similar(
            platform, filter_key, filter_value, f, page=page, limit=limit, has_email=has_email
        )
        return json.dumps(result, indent=2)
    except Exception as e:
        return _error_response(e)


# ═══════════════════════════════════════════════════════════════════════
# EXCLUSION LISTS
# ═══════════════════════════════════════════════════════════════════════
# Team-shared, per-platform blocklists of creator handles. One tool per API operation:
# a specific list is addressed by list_id, a platform's default list by platform.
# The API calls live in api_exclusion_lists.py, reached as client.exclusion_lists; a
# tool checks its input, hands over, and returns the answer as is — a list object is
# {id, name, platform, is_default, handle_count, created_at, updated_at}, a handles
# page is {total, offset, limit, handles}. Only delete_exclusion_list builds its own
# answer, because the API's is an empty 204. Every call is free.
_PLATFORMS_DESC = ", ".join(DISCOVERY_PLATFORMS)
_LIST_ID_DESC = "ID of a specific exclusion list (from list_exclusion_lists)"
_DEFAULT_PLATFORM_DESC = f"Platform whose default exclusion list to use ({_PLATFORMS_DESC})"
_ADD_HANDLES_DESC = (
    "Creator handles or profile URLs to add. The API normalizes them: lowercased, '@' stripped, "
    "URLs reduced to the handle."
)
_REMOVE_HANDLES_DESC = "Creator handles or profile URLs to remove, normalized the same way as when added"
_OFFSET_DESC = "Handles to skip, for paging"
_LIMIT_DESC = "Handles per page (1-2000)"


@mcp.tool(
    name="list_exclusion_lists",
    annotations={"title": "List Exclusion Lists", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True},
)
async def list_exclusion_lists(
    platform: Annotated[Optional[str], Field(description=f"Only lists for this platform ({_PLATFORMS_DESC}). Omit for every platform.")] = None,
) -> str:
    """List the team's exclusion lists: id, name, platform, is_default, handle_count, created_at, updated_at.
    Free. Handles are not included — use get_exclusion_list_handles. A platform's default list shows up
    once it has been used; the *_default_exclusion_list tools address it by platform, no id needed.
    A list only filters a search when passed in discover_creators / find_similar_creators filters
    (exclude_list=[ids], exclude_default_list=true or exclude_all_lists=true)."""
    try:
        wanted = _validate_platform(platform, DISCOVERY_PLATFORMS) if platform else None
        lists = await client.exclusion_lists.list_all()
        if wanted and isinstance(lists, list):
            lists = [item for item in lists if item.get("platform") == wanted]
        return json.dumps(lists, indent=2)
    except Exception as e:
        return _error_response(e)


@mcp.tool(
    name="create_exclusion_list",
    annotations={"title": "Create Exclusion List", "readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
)
async def create_exclusion_list(
    name: Annotated[str, Field(description="Name of the new list, unique per platform within your account (max 300 chars)", min_length=1, max_length=300)],
    platform: Annotated[str, Field(description=f"Platform the list applies to ({_PLATFORMS_DESC})")],
) -> str:
    """Create a specific exclusion list for one platform and return it, including its id. Free.
    For a standing, always-on blocklist use the platform's default list instead — it needs no creating,
    it appears on first use: fill it with add_to_default_exclusion_list. A new list filters nothing
    by itself: add handles, then pass its id in filters.exclude_list when searching."""
    try:
        name = _validate_list_name(name)
        platform = _validate_platform(platform, DISCOVERY_PLATFORMS)
        result = await client.exclusion_lists.create(name, platform)
        return json.dumps(result, indent=2)
    except Exception as e:
        return _error_response(e)


@mcp.tool(
    name="get_default_exclusion_list",
    annotations={"title": "Get Default Exclusion List", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def get_default_exclusion_list(
    platform: Annotated[str, Field(description=_DEFAULT_PLATFORM_DESC)],
) -> str:
    """Return a platform's default exclusion list (id, name, handle_count, ...). Free. The default list is
    the team's standing blocklist for that platform; the API creates it, empty, the first time it is asked
    for. It cannot be renamed or deleted. Apply it to a search with filters.exclude_default_list=true."""
    try:
        platform = _validate_platform(platform, DISCOVERY_PLATFORMS)
        result = await client.exclusion_lists.get_default(platform)
        return json.dumps(result, indent=2)
    except Exception as e:
        return _error_response(e)


@mcp.tool(
    name="get_default_exclusion_list_handles",
    annotations={"title": "Get Default Exclusion List Handles", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def get_default_exclusion_list_handles(
    platform: Annotated[str, Field(description=_DEFAULT_PLATFORM_DESC)],
    offset: Annotated[int, Field(description=_OFFSET_DESC, ge=0)] = 0,
    limit: Annotated[int, Field(description=_LIMIT_DESC, ge=1, le=2000)] = 1000,
) -> str:
    """Page through the handles in a platform's default exclusion list. Returns {total, offset, limit,
    handles}, handles in alphabetical order. Free. The API creates the list, empty, on first use."""
    try:
        platform = _validate_platform(platform, DISCOVERY_PLATFORMS)
        result = await client.exclusion_lists.get_default_handles(platform, offset, limit)
        return json.dumps(result, indent=2)
    except Exception as e:
        return _error_response(e)


@mcp.tool(
    name="add_to_default_exclusion_list",
    annotations={"title": "Add to Default Exclusion List", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def add_to_default_exclusion_list(
    platform: Annotated[str, Field(description=_DEFAULT_PLATFORM_DESC)],
    handles: Annotated[list[str], Field(description=_ADD_HANDLES_DESC, min_length=1, max_length=10_000)],
) -> str:
    """Add handles to a platform's default exclusion list and return the updated list (handle_count counts
    unique handles). Free; adding a handle that is already there is a no-op. Adding handles filters nothing
    by itself: pass filters.exclude_default_list=true when searching."""
    try:
        platform = _validate_platform(platform, DISCOVERY_PLATFORMS)
        result = await client.exclusion_lists.add_default_handles(platform, _validate_handles(handles))
        return json.dumps(result, indent=2)
    except Exception as e:
        return _error_response(e)


@mcp.tool(
    name="remove_from_default_exclusion_list",
    annotations={"title": "Remove from Default Exclusion List", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": True},
)
async def remove_from_default_exclusion_list(
    platform: Annotated[str, Field(description=_DEFAULT_PLATFORM_DESC)],
    handles: Annotated[list[str], Field(description=_REMOVE_HANDLES_DESC, min_length=1, max_length=10_000)],
) -> str:
    """Remove handles from a platform's default exclusion list and return the updated list. Free; removing
    a handle that is not there is a no-op."""
    try:
        platform = _validate_platform(platform, DISCOVERY_PLATFORMS)
        result = await client.exclusion_lists.remove_default_handles(platform, _validate_handles(handles))
        return json.dumps(result, indent=2)
    except Exception as e:
        return _error_response(e)


@mcp.tool(
    name="get_exclusion_list",
    annotations={"title": "Get Exclusion List", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True},
)
async def get_exclusion_list(
    list_id: Annotated[int, Field(description=_LIST_ID_DESC, ge=1)],
) -> str:
    """Return one specific exclusion list by id: id, name, platform, is_default, handle_count, created_at,
    updated_at. Free. Handles are not included — use get_exclusion_list_handles."""
    try:
        result = await client.exclusion_lists.get(list_id)
        return json.dumps(result, indent=2)
    except Exception as e:
        return _error_response(e)


@mcp.tool(
    name="rename_exclusion_list",
    annotations={"title": "Rename Exclusion List", "readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
)
async def rename_exclusion_list(
    list_id: Annotated[int, Field(description=_LIST_ID_DESC, ge=1)],
    name: Annotated[str, Field(description="New name, unique per platform within your account (max 300 chars)", min_length=1, max_length=300)],
) -> str:
    """Rename a specific exclusion list and return the updated list. Free. Default lists cannot be renamed."""
    try:
        result = await client.exclusion_lists.rename(list_id, _validate_list_name(name))
        return json.dumps(result, indent=2)
    except Exception as e:
        return _error_response(e)


@mcp.tool(
    name="delete_exclusion_list",
    annotations={"title": "Delete Exclusion List", "readOnlyHint": False, "destructiveHint": True, "openWorldHint": True},
)
async def delete_exclusion_list(
    list_id: Annotated[int, Field(description=_LIST_ID_DESC, ge=1)],
) -> str:
    """Permanently delete a specific exclusion list and every handle in it. Free, cannot be undone.
    Returns {deleted: true, id}. Default lists cannot be deleted — empty one with
    remove_from_default_exclusion_list instead."""
    try:
        await client.exclusion_lists.delete(list_id)
        return json.dumps({"deleted": True, "id": list_id}, indent=2)
    except Exception as e:
        return _error_response(e)


@mcp.tool(
    name="get_exclusion_list_handles",
    annotations={"title": "Get Exclusion List Handles", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True},
)
async def get_exclusion_list_handles(
    list_id: Annotated[int, Field(description=_LIST_ID_DESC, ge=1)],
    offset: Annotated[int, Field(description=_OFFSET_DESC, ge=0)] = 0,
    limit: Annotated[int, Field(description=_LIMIT_DESC, ge=1, le=2000)] = 1000,
) -> str:
    """Page through the handles in a specific exclusion list. Returns {total, offset, limit, handles},
    handles in alphabetical order. Free."""
    try:
        result = await client.exclusion_lists.get_handles(list_id, offset, limit)
        return json.dumps(result, indent=2)
    except Exception as e:
        return _error_response(e)


@mcp.tool(
    name="add_to_exclusion_list",
    annotations={"title": "Add to Exclusion List", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def add_to_exclusion_list(
    list_id: Annotated[int, Field(description=_LIST_ID_DESC, ge=1)],
    handles: Annotated[list[str], Field(description=_ADD_HANDLES_DESC, min_length=1, max_length=10_000)],
) -> str:
    """Add handles to a specific exclusion list and return the updated list (handle_count counts unique
    handles). Free; adding a handle that is already there is a no-op. Adding handles filters nothing by
    itself: pass the list's id in filters.exclude_list when searching."""
    try:
        result = await client.exclusion_lists.add_handles(list_id, _validate_handles(handles))
        return json.dumps(result, indent=2)
    except Exception as e:
        return _error_response(e)


@mcp.tool(
    name="remove_from_exclusion_list",
    annotations={"title": "Remove from Exclusion List", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": True},
)
async def remove_from_exclusion_list(
    list_id: Annotated[int, Field(description=_LIST_ID_DESC, ge=1)],
    handles: Annotated[list[str], Field(description=_REMOVE_HANDLES_DESC, min_length=1, max_length=10_000)],
) -> str:
    """Remove handles from a specific exclusion list and return the updated list. Free; removing a handle
    that is not there is a no-op."""
    try:
        result = await client.exclusion_lists.remove_handles(list_id, _validate_handles(handles))
        return json.dumps(result, indent=2)
    except Exception as e:
        return _error_response(e)


# ═══════════════════════════════════════════════════════════════════════
# 3. AUDIENCE OVERLAP
# ═══════════════════════════════════════════════════════════════════════
@mcp.tool(
    name="audience_overlap",
    annotations={"title": "Audience Overlap", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True},
)
async def audience_overlap(
    platform: Annotated[str, Field(description="Platform (instagram, tiktok, or youtube only)")],
    creators: Annotated[list[str], Field(description="List of 2-10 creator usernames or profile URLs", min_length=2, max_length=10)],
) -> str:
    """Analyze audience overlap between 2-10 creators on the same platform.
    Shows total followers, unique followers, and overlap percentages.
    Costs 1 credit per request.

    The result suits a visual summary: a Venn diagram for 2-3 creators (one circle per creator's
    audience, with overlap counts in the intersections), or a heatmap or bar chart for 4-10
    (pairwise overlap percentages, or shared-vs-unique segments per creator)."""
    try:
        platform = _validate_platform(platform, OVERLAP_PLATFORMS)
        creators = [c.strip() for c in creators if c.strip()]
        if len(creators) < 2 or len(creators) > 10:
            raise ValueError("Must provide 2-10 creator usernames")

        result = await client.discovery.audience_overlap(platform, creators)
        return json.dumps(result, indent=2)
    except Exception as e:
        return _error_response(e)


# ═══════════════════════════════════════════════════════════════════════
# 4-12. DICTIONARY / LOOKUP ENDPOINTS (all free, 0 credits)
# ═══════════════════════════════════════════════════════════════════════
@mcp.tool(
    name="get_languages",
    annotations={"title": "Get Languages", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
)
async def get_languages() -> str:
    """Get the list of supported language codes for discovery filters. Free (0 credits)."""
    try:
        result = await client.discovery.languages()
        return json.dumps(result, indent=2)
    except Exception as e:
        return _error_response(e)


@mcp.tool(
    name="get_locations",
    annotations={"title": "Get Locations", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
)
async def get_locations(
    platform: Annotated[str, Field(description="Platform to get locations for")],
) -> str:
    """Get available location codes for a specific platform's discovery filters. Free (0 credits)."""
    try:
        platform = _validate_platform(platform, DISCOVERY_PLATFORMS)
        result = await client.discovery.locations(platform)
        return json.dumps(result, indent=2)
    except Exception as e:
        return _error_response(e)


@mcp.tool(
    name="get_brands",
    annotations={"title": "Get Brands", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
)
async def get_brands(
    search: Annotated[Optional[str], Field(description="Search term to filter brand names")] = None,
    offset: Annotated[Optional[int], Field(description="Pagination offset", ge=0)] = None,
) -> str:
    """Get available brand names for discovery filters (Instagram brand deal detection). Supports search and pagination. Free (0 credits)."""
    try:
        result = await client.discovery.brands(search, offset)
        return json.dumps(result, indent=2)
    except Exception as e:
        return _error_response(e)


@mcp.tool(
    name="get_youtube_topics",
    annotations={"title": "Get YouTube Topics", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
)
async def get_youtube_topics() -> str:
    """Get available YouTube topic categories for discovery filters. Free (0 credits)."""
    try:
        result = await client.discovery.youtube_topics()
        return json.dumps(result, indent=2)
    except Exception as e:
        return _error_response(e)


@mcp.tool(
    name="get_games",
    annotations={"title": "Get Games", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
)
async def get_games() -> str:
    """Get available game names for Twitch discovery filters. Free (0 credits)."""
    try:
        result = await client.discovery.games()
        return json.dumps(result, indent=2)
    except Exception as e:
        return _error_response(e)


@mcp.tool(
    name="get_audience_brand_categories",
    annotations={"title": "Get Audience Brand Categories", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
)
async def get_audience_brand_categories(
    search: Annotated[Optional[str], Field(description="Search term to filter categories")] = None,
    offset: Annotated[Optional[int], Field(description="Pagination offset", ge=0)] = None,
) -> str:
    """Search audience brand categories for Instagram audience filters. Supports pagination. Free (0 credits)."""
    try:
        result = await client.discovery.audience_brand_categories(search, offset)
        return json.dumps(result, indent=2)
    except Exception as e:
        return _error_response(e)


@mcp.tool(
    name="get_audience_brand_names",
    annotations={"title": "Get Audience Brand Names", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
)
async def get_audience_brand_names(
    search: Annotated[Optional[str], Field(description="Search term to filter brand names")] = None,
    offset: Annotated[Optional[int], Field(description="Pagination offset", ge=0)] = None,
) -> str:
    """Search audience brand names for Instagram audience filters. Supports pagination. Free (0 credits)."""
    try:
        result = await client.discovery.audience_brand_names(search, offset)
        return json.dumps(result, indent=2)
    except Exception as e:
        return _error_response(e)


@mcp.tool(
    name="get_audience_interests",
    annotations={"title": "Get Audience Interests", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
)
async def get_audience_interests(
    search: Annotated[Optional[str], Field(description="Search term to filter interests")] = None,
    offset: Annotated[Optional[int], Field(description="Pagination offset", ge=0)] = None,
) -> str:
    """Search audience interest categories for Instagram audience filters. Supports pagination. Free (0 credits)."""
    try:
        result = await client.discovery.audience_interests(search, offset)
        return json.dumps(result, indent=2)
    except Exception as e:
        return _error_response(e)


@mcp.tool(
    name="get_audience_locations",
    annotations={"title": "Get Audience Locations", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
)
async def get_audience_locations(
    search: Annotated[Optional[str], Field(description="Search term to filter locations")] = None,
    offset: Annotated[Optional[int], Field(description="Pagination offset", ge=0)] = None,
) -> str:
    """Search audience locations for Instagram audience filters. Supports pagination. Free (0 credits)."""
    try:
        result = await client.discovery.audience_locations(search, offset)
        return json.dumps(result, indent=2)
    except Exception as e:
        return _error_response(e)


# ═══════════════════════════════════════════════════════════════════════
# 13. CONNECTED SOCIALS
# ═══════════════════════════════════════════════════════════════════════
@mcp.tool(
    name="connected_socials",
    annotations={"title": "Connected Socials", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True},
)
async def connected_socials(
    platform: Annotated[str, Field(description="Platform of the known handle")],
    handle: Annotated[str, Field(description="Creator's username, profile URL, or YouTube channel ID")],
) -> str:
    """Find all social media profiles connected to a creator. Returns linked accounts across platforms.
    Costs 0.5 credits per successful request."""
    try:
        platform = _validate_platform(platform, SOCIAL_PLATFORMS)
        handle = _validate_handle(handle)
        result = await client.enrichment.connected_socials(platform, handle)
        return json.dumps(result, indent=2)
    except Exception as e:
        if isinstance(e, ApiError) and e.code == "creator_not_found":
            e.message += " Only indexed creators are covered here; enrich_by_handle looks profiles up live."
        return _error_response(e)


def _bulk_enrich_hint(items: str) -> str:
    return f" For bulk (more than ~10 {items}), use create_batch_enrichment."


def _as_list(value: Any) -> Any:
    """A bare section name becomes a one-item list, so the tool checks it rather than the schema refusing it."""
    return [value] if isinstance(value, str) else value


def _compact_when_null(value: Any) -> Any:
    return "compact" if value is None else value


_SECTIONS_DOC = (
    "Parts of the report to return; default is every part. Name only what the question needs to "
    "leave the rest out. overview: performance medians and hashtags; growth, income, posting frequency "
    "and niche when available; "
    "audience: demographics of followers and of engaged users (ages, genders, countries, cities, "
    "languages, interests, credibility); audience_brands: brands the audience follows; "
    "audience_notable_users: notable accounts among followers and engaged users; "
    "audience_lookalikes: creators whose audience resembles this creator's; "
    "sponsors: past sponsors and brands found in content; sponsored_posts: recent sponsored posts; "
    "lookalikes: creators similar to this one."
)
_DETAIL_DOC = (
    '"compact": media and profile links, internal IDs other than post IDs, and map coordinates left out, lists sent as '
    "column/row tables, and the longest lists trimmed (top 30 audience brands, only verified accounts among "
    "notable likers and commenters or the 10 largest when none is, captions cut to 120 characters, first 30 "
    "other links); `notes` lists each cut. "
    '"full": the same with nothing trimmed. "raw": the API response as it came, several times larger '
    "(with `notes` only when a named section holds nothing)."
)
_PROFILE_DETAIL_DOC = (
    '"compact": image links left out and other links cut to the first 30; `notes` lists each cut. '
    '"full": the same with every link. "raw": the API response as it came.'
)
_RESULT_STEER = (
    "Returns every section by default, compacted to fit a model's context; `sections` leaves out parts "
    "the question doesn't need. Every call is billed in full. "
)


# ═══════════════════════════════════════════════════════════════════════
# 14. ENRICH BY HANDLE (FULL)
# ═══════════════════════════════════════════════════════════════════════
@mcp.tool(
    name="enrich_by_handle",
    annotations={"title": "Enrich by Handle (Full)", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True},
    description=(
        "Enrich ONE creator by handle (everything: email, demographics, audience, brand deals, recent posts, and an "
        "income estimate when the creator has one). "
        "Costs 1 credit. " + _RESULT_STEER +
        "For half of it: enrich_by_handle_profile (identity and contact, 0.2 credits) or "
        "enrich_by_handle_analytics (performance and audience, 0.8 credits). Those two together also cost 1 credit, "
        "so this tool is the better call when both halves are wanted. For platform basics only (bio, follower "
        "and post counts, verification), enrich_by_handle_raw costs 0.03 credits."
        + _bulk_enrich_hint("handles")
    ),
    meta=_LARGE_RESULT_META,
)
async def enrich_by_handle(
    handle: Annotated[str, Field(description="Creator's username, profile URL, or YouTube channel ID")],
    platform: Annotated[str, Field(description="Primary platform of the creator (NOT linkedin — for linkedin use enrich_by_handle_profile or enrich_by_handle_raw)")],
    email_required: Annotated[str, Field(description='"must_have" returns only if email found; "preferred" returns data even without email')] = "preferred",
    include_lookalikes: Annotated[Optional[bool], Field(description="Similar creators (the lookalikes section) come by default; false leaves them out")] = None,
    include_audience_data: Annotated[bool, Field(description="Include audience demographics (IG, TT, YT only)")] = True,
    sections: Annotated[Optional[list[EnrichSection]], BeforeValidator(_as_list), Field(description=(
        _SECTIONS_DOC + " On this tier overview also carries identity and contact fields, "
        "and posts: recent posts with engagement."
    ))] = None,
    detail: Annotated[Detail, BeforeValidator(_compact_when_null), Field(description=_DETAIL_DOC)] = "compact",
) -> str:
    """Enrich ONE creator by handle (full data). Costs 1 credit. The client-facing description is on the decorator."""
    try:
        platform = _validate_platform(platform, ENRICH_FULL_PLATFORMS)
        handle = _validate_handle(handle)
        if email_required not in ("must_have", "preferred"):
            raise ValueError("email_required must be 'must_have' or 'preferred'")
        sections = validate_sections(sections, ENRICH_SECTIONS, include_lookalikes)
        detail = validate_detail(detail)

        result = await client.enrichment.by_handle_full(
            handle,
            platform,
            email_required=email_required,
            include_lookalikes="lookalikes" in sections,
            include_audience_data=include_audience_data,
        )
        return _dump_json(shape_result(result, sections, ENRICH_SECTIONS, detail))
    except Exception as e:
        return _error_response(e)


# ═══════════════════════════════════════════════════════════════════════
# ENRICH BY HANDLE (PROFILE)
# ═══════════════════════════════════════════════════════════════════════
@mcp.tool(
    name="enrich_by_handle_profile",
    annotations={"title": "Enrich by Handle (Profile)", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True},
    description=(
        "Enrich ONE creator by handle — who they are and how to reach them: validated email, name, gender, "
        "location, links to their accounts on other platforms, and vetting fields (verified, account type, "
        "follower and post counts, bio, niche). Costs 0.2 credits. Works on every supported platform. "
        "Carries no audience or performance data — that is enrich_by_handle_analytics (0.8 credits)."
    ),
)
async def enrich_by_handle_profile(
    handle: Annotated[str, Field(description="Creator's username, profile URL, or YouTube channel ID")],
    platform: Annotated[str, Field(description="Primary platform of the creator")],
    email_required: Annotated[str, Field(description='"must_have" returns only if a valid email is found (and costs nothing when none is); "preferred" returns data either way')] = "preferred",
    detail: Annotated[Detail, BeforeValidator(_compact_when_null), Field(description=_PROFILE_DETAIL_DOC)] = "compact",
) -> str:
    """Enrich ONE creator by handle (identity and contact tier, 0.2 cr). Client-facing description is
    set on the decorator."""
    try:
        platform = _validate_platform(platform, SOCIAL_PLATFORMS)
        handle = _validate_handle(handle)
        if email_required not in ("must_have", "preferred"):
            raise ValueError("email_required must be 'must_have' or 'preferred'")
        detail = validate_detail(detail)

        result = await client.enrichment.by_handle_profile(handle, platform, email_required=email_required)
        # Small, but half of it is two copies of the profile-picture link.
        return _dump_json(shape_profile(result, detail))
    except Exception as e:
        return _error_response(e)


# ═══════════════════════════════════════════════════════════════════════
# ENRICH BY HANDLE (ANALYTICS)
# ═══════════════════════════════════════════════════════════════════════
@mcp.tool(
    name="enrich_by_handle_analytics",
    annotations={"title": "Enrich by Handle (Analytics)", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True},
    description=(
        "Enrich ONE creator by handle — how they perform and who follows them: audience demographics and "
        "interests, engagement medians, brand affinity and past sponsors, plus follower growth, posting "
        "frequency and an income estimate when the creator has them. Costs 0.8 credits. " + _RESULT_STEER +
        "Only instagram, youtube, tiktok, twitch, twitter and onlyfans have analytics data. "
        "Carries no email, identity, follower count or engagement rate — that is enrich_by_handle_profile "
        "(0.2 credits)."
    ),
    meta=_LARGE_RESULT_META,
)
async def enrich_by_handle_analytics(
    handle: Annotated[str, Field(description="Creator's username, profile URL, or YouTube channel ID")],
    platform: Annotated[str, Field(description="Primary platform of the creator (analytics exists only for instagram, youtube, tiktok, twitch, twitter, onlyfans)")],
    include_lookalikes: Annotated[Optional[bool], Field(description="Similar creators (the lookalikes section) come by default; false leaves them out")] = None,
    sections: Annotated[Optional[list[AnalyticsSection]], BeforeValidator(_as_list), Field(description=_SECTIONS_DOC)] = None,
    detail: Annotated[Detail, BeforeValidator(_compact_when_null), Field(description=_DETAIL_DOC)] = "compact",
) -> str:
    """Enrich ONE creator by handle (performance and audience tier, 0.8 cr). Client-facing description is
    set on the decorator."""
    try:
        platform = _validate_platform(platform, ENRICH_ANALYTICS_PLATFORMS)
        handle = _validate_handle(handle)
        sections = validate_sections(sections, ENRICH_ANALYTICS_SECTIONS, include_lookalikes)
        detail = validate_detail(detail)

        result = await client.enrichment.by_handle_analytics(handle, platform, include_lookalikes="lookalikes" in sections)
        return _dump_json(shape_result(result, sections, ENRICH_ANALYTICS_SECTIONS, detail))
    except Exception as e:
        return _error_response(e)


# ═══════════════════════════════════════════════════════════════════════
# 15. ENRICH BY HANDLE (RAW)
# ═══════════════════════════════════════════════════════════════════════
@mcp.tool(
    name="enrich_by_handle_raw",
    annotations={"title": "Enrich by Handle (Raw)", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True},
    description=(
        "Look up ONE creator from a pasted profile link, an @username or a username on its own (platform "
        "basics as the source reports them: bio, follower and post counts, verification, recent post "
        "data). Costs 0.03 credits — the cheapest tier. Supports linkedin. "
        "Richer tiers: enrich_by_handle_profile (identity and contact, 0.2 credits), enrich_by_handle_analytics "
        "(performance and audience, 0.8 credits), enrich_by_handle (everything, 1 credit)."
        + _bulk_enrich_hint("handles")
    ),
)
async def enrich_by_handle_raw(
    handle: Annotated[str, Field(description="Creator's username, profile URL, or YouTube channel ID")],
    platform: Annotated[str, Field(description="Platform to look up. A profile link already names it; for a username on its own, instagram is the usual starting point. The same username can be a different person on another platform, and the follower count helps tell them apart.")],
) -> str:
    """Enrich ONE creator by handle (basic data, 0.03 cr; supports linkedin)."""
    try:
        platform = _validate_platform(platform, SOCIAL_PLATFORMS)
        handle = _validate_handle(handle)
        result = await client.enrichment.by_handle_raw(handle, platform)
        return json.dumps(result, indent=2)
    except Exception as e:
        return _error_response(e)


# ═══════════════════════════════════════════════════════════════════════
# 16. ENRICH BY EMAIL (BASIC)
# ═══════════════════════════════════════════════════════════════════════
@mcp.tool(
    name="enrich_by_email",
    annotations={"title": "Enrich by Email (Basic)", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True},
    description="Enrich ONE email. Costs 0.05 credits." + _bulk_enrich_hint("emails"),
)
async def enrich_by_email(
    email: Annotated[str, Field(description="Email address to look up")],
) -> str:
    """Enrich ONE email (basic reverse lookup, 0.05 cr)."""
    try:
        email = email.strip().lower()
        if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
            raise ValueError("Invalid email address format")
        result = await client.enrichment.by_email(email)
        return json.dumps(result, indent=2)
    except Exception as e:
        return _error_response(e)


# ═══════════════════════════════════════════════════════════════════════
# 18. CREATE BATCH ENRICHMENT
# ═══════════════════════════════════════════════════════════════════════
INLINE_BATCH_MAX = 200  # handles or emails one call may carry in 'values'


def _read_import_file(csv_file_path: str) -> bytes:
    """Bytes of a local CSV: the exact file when it exists, else the same name in /imports or /exports."""
    host_path = csv_file_path.strip()
    container_path = None

    # Check imports directory first (uploaded files)
    import_host_dir = os.environ.get("IMPORT_HOST_DIR", "")
    if os.path.isabs(host_path) and os.path.isfile(host_path):
        container_path = Path(host_path)  # a real file on this machine: exactly that one
    elif import_host_dir and host_path.replace("\\", "/").startswith(import_host_dir.replace("\\", "/")):
        relative = host_path.replace("\\", "/")[len(import_host_dir.replace("\\", "/")):].lstrip("/")
        container_path = Path(IMPORTS_DIR) / relative
    else:
        # Check exports directory (legacy support)
        export_dir = _get_export_host_dir()
        if export_dir and host_path.replace("\\", "/").startswith(export_dir.replace("\\", "/")):
            relative = host_path.replace("\\", "/")[len(export_dir.replace("\\", "/")):].lstrip("/")
            container_path = _export_write_dir() / relative

    # Also try just the filename in /imports (most common case)
    if container_path is None or not container_path.exists():
        fname = os.path.basename(host_path)
        imports_try = Path(IMPORTS_DIR) / fname
        exports_try = next((d / fname for d in _export_dirs() if (d / fname).exists()), _export_write_dir() / fname)
        if imports_try.exists():
            container_path = imports_try
        elif exports_try.exists():
            container_path = exports_try
        elif container_path is None:
            container_path = Path(host_path)

    if not container_path.exists():
        raise ValueError(f"File not found: {host_path}. Check the path, or pass the handles or emails in 'values'.")
    return container_path.read_bytes()


@mcp.tool(
    name="create_batch_enrichment",
    annotations={"title": "Create Batch Enrichment", "readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
)
async def create_batch_enrichment(
    enrichment_mode: Annotated[str, Field(description="Leave EMPTY on first call — server returns mode menu. Options: basic (0.05/record, emails), raw (0.03/record, handles), full (1/record, handles).")] = "",
    values: Annotated[Optional[list[str]], Field(description=f"Handles or emails from the chat, one per item, no header. Up to {INLINE_BATCH_MAX}.", max_length=INLINE_BATCH_MAX), BeforeValidator(_as_list)] = None,  # after Field, or the schema says maxLength
    csv_file_path: Annotated[Optional[str], Field(description="Local install only. Path to CSV in the imports folder. Get from list_import_files after upload. NEVER construct paths yourself.")] = None,
    file_url: Annotated[Optional[str], Field(description="https share link to a CSV file or Google Sheet, shared as 'Anyone with the link'. Google Sheets, Google Drive, Dropbox and OneDrive share links are converted to their download form automatically.")] = None,
    file_fingerprint: Annotated[Optional[str], Field(description="With file_url only: the file_fingerprint from the mode menu, passed back unchanged with the chosen mode.")] = None,
    platform: Annotated[Optional[str], Field(description="Required for handle-based modes (raw, full). Allowed: instagram, youtube, tiktok, twitter, twitch, onlyfans")] = None,
    email_required: Annotated[Optional[str], Field(description="For handle modes only: must_have or preferred")] = None,
    include_lookalikes: Annotated[Optional[bool], Field(description="For handle full mode only")] = None,
    include_audience_data: Annotated[Optional[bool], Field(description="For handle full mode, IG/TT/YT only")] = None,
    metadata: Annotated[Optional[Any], Field(description="Optional JSON metadata string (e.g., campaign name)")] = None,
    exclude_platforms: Annotated[Optional[Any], Field(description="Not supported — do not pass. Rejected with an error explaining why.")] = None,
    min_followers: Annotated[Optional[Any], Field(description="Not supported — do not pass. Rejected with an error explaining why.")] = None,
) -> str:
    """Create a batch enrichment job for a list of handles or emails. Results come from download_batch_results.

    Leave enrichment_mode empty on the first call — the server returns a mode menu to choose from.

    Input, one of:
    - values: up to 200 handles or emails taken from the chat. A longer list can be split into
      several batches; the API runs only a few at a time, so send the rest when one finishes.
      Beyond about 1,000 entries a file is the better input: file_url, csv_file_path on a local
      install, or the Influencers Club dashboard.
    - file_url: a share link to a CSV or Google Sheet that anyone with the link can open,
      up to 10 MB and 10,000 rows. The list is public while it is shared this way. Its menu
      carries a file_fingerprint: pass it back with the chosen mode. A batch starts only on
      the file whose price was shown; if the file changed, the menu comes back with the new price.
    - csv_file_path (local install only): a CSV with a 'handle' or 'email' header, up to 10,000 rows.
    The first row of a file is its header. With several columns, the one named handle, email or
    username is used, else the one holding emails.
    A few entries can also be enriched one at a time with the single-profile tools."""
    try:
        if HTTP_MODE and csv_file_path:  # a path here would be a file on the server, never the user's
            raise ValueError("csv_file_path works only on a local install. Pass the handles or emails in 'values', or a share link in 'file_url'.")
        values = [v.strip() for v in values or [] if v.strip()]
        if any(c in v for v in values for c in ',;" \t\n\r'):
            raise ValueError("Each item in 'values' must be one handle or email.")
        if exclude_platforms is not None:
            raise ValueError(BATCH_ENRICHMENT_UNSUPPORTED_FIELDS["exclude_platforms"])
        if min_followers is not None:
            raise ValueError(BATCH_ENRICHMENT_UNSUPPORTED_FIELDS["min_followers"])
        if sum(map(bool, (values, csv_file_path, file_url))) > 1:
            raise ValueError("Pass only one of values, csv_file_path or file_url.")

        # Every input becomes one handle/email column; its type picks the modes the menu offers.
        if csv_file_path:
            raw = _read_import_file(csv_file_path)
        elif file_url:
            raw = await fetch_csv(file_url)
        elif values:
            raw = "\n".join(["email" if mostly_emails(values) else "handle", *values]).encode("utf-8")
        else:
            raw = None
        # A worker thread: a big file would otherwise hold up every other request while it parses.
        csv_bytes, detected_input = await asyncio.to_thread(normalize_csv, raw) if raw is not None else (None, None)

        # A link is downloaded again when the mode is chosen, and the file may have changed since
        # its price was shown. The menu hands out a fingerprint of the column; a batch starts
        # only when the same one comes back, so never on a file whose price nobody saw.
        fingerprint = hashlib.sha256(csv_bytes).hexdigest()[:12] if file_url else None
        priced = fingerprint is None or file_fingerprint == fingerprint

        if not enrichment_mode or enrichment_mode not in ("raw", "full", "basic") or not priced:
            email_options = [
                {"mode": "basic", "input": "emails", "cost": "0.05 credits/record", "description": "Creator match with basic social stats."},
            ]
            handle_options = [
                {"mode": "raw", "input": "handles", "cost": "0.03 credits/record", "description": "Basic profile info (bio, followers, verified). Requires platform."},
                {"mode": "full", "input": "handles", "cost": "1 credit/record", "description": "Everything: email, demographics, audience, brand deals, and an income estimate when the creator has one. Requires platform."},
            ]
            if csv_bytes is not None:  # duplicates included: each row is billed
                rows = csv_bytes.count(b"\n")
                for option in email_options + handle_options:
                    price = {"basic": 0.05, "raw": 0.03, "full": 1}[option["mode"]]
                    option["total_cost"] = f"up to {round(rows * price, 2):,g} credits for {rows:,} rows"

            if detected_input == "email":
                options = email_options
                hint = "Detected EMAIL column — showing email-based modes only."
            elif detected_input == "handle":
                options = handle_options
                hint = "Detected HANDLE column — showing handle-based modes only."
            else:
                options = email_options + handle_options
                hint = "Could not detect input type — showing all modes."
            if file_fingerprint and not priced:
                hint = f"The file changed since its price was shown; nothing was started. {hint}"

            return json.dumps({
                "error": True,
                "action_required": "ask_user",
                "detected_input_type": detected_input,
                "message": (
                    f"{hint} Ask the user which enrichment mode they want. Present these options"
                    f"{' with their total_cost' if csv_bytes is not None else ''}. Only ask for the mode."
                    f"{' Pass file_fingerprint back with the chosen mode.' if fingerprint else ''}"
                ),
                "options": options,
                **({"file_fingerprint": fingerprint} if fingerprint else {}),
            }, indent=2)
        if enrichment_mode in ("raw", "full") and not platform:
            raise ValueError("platform is required for handle-based enrichment modes (raw, full)")
        if platform:
            platform = _validate_platform(platform, ENRICHMENT_PLATFORMS)

        if csv_bytes is None:
            raise ValueError("Provide values, file_url or csv_file_path.")

        # Detect duplicates and warn (each duplicate costs credits)
        duplicate_warning = ""
        try:
            text = csv_bytes.decode("utf-8", errors="replace")
            lines = [l.strip() for l in text.strip().split("\n") if l.strip()]
            if len(lines) > 1:  # header + data
                values = lines[1:]  # skip header
                total = len(values)
                unique = len(set(v.lower() for v in values))
                dupes = total - unique
                if dupes > 0:
                    duplicate_warning = (
                        f"⚠️ Found {dupes} duplicate entries out of {total} rows. "
                        f"Duplicates will be billed. Unique: {unique}, Total: {total}."
                    )
        except Exception:
            pass  # don't block submission over a warning

        result = await client.batch.create(
            csv_bytes,
            enrichment_mode,
            platform=platform,
            email_required=email_required,
            include_lookalikes=include_lookalikes,
            include_audience_data=include_audience_data,
            metadata=metadata,
        )
        if isinstance(result, dict):
            if duplicate_warning:
                result["duplicate_warning"] = duplicate_warning
            result["_auto_action"] = (
                "Batch submitted. Tell the user the batch_id. If there's a 'duplicate_warning', "
                "show it first, then check get_batch_status with this batch_id."
            )
        return json.dumps(result, indent=2)
    except Exception as e:
        return _error_response(e)


# ═══════════════════════════════════════════════════════════════════════
# 19. BATCH STATUS (with server-side rate limiting)
# ═══════════════════════════════════════════════════════════════════════
_batch_poll_cache: dict[str, float] = {}  # batch_id -> time of the last poll
POLL_INTERVAL = 35  # seconds
API_POLL_INTERVAL = 30  # seconds the API itself wants between two polls of one batch
POLL_CACHE_TTL = 600  # 10 minutes — evict stale entries from abandoned batches


def _evict_stale_polls() -> None:
    """Remove poll cache entries older than POLL_CACHE_TTL to prevent unbounded growth."""
    now = _time.time()
    stale = [bid for bid, ts in _batch_poll_cache.items() if now - ts > POLL_CACHE_TTL]
    for bid in stale:
        _batch_poll_cache.pop(bid, None)


@mcp.tool(
    name="get_batch_status",
    annotations={"title": "Get Batch Status", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True},
)
async def get_batch_status(
    batch_id: Annotated[str, Field(description="Batch job ID from create_batch_enrichment")],
) -> str:
    """Check the status of a batch enrichment job. Free (0 credits).

    The server waits about 35s between two checks of one batch. By status:
    - 'processing': still running. 'estimated_completion' is the expected finish time, once some
      rows are processed. The batch keeps running on the server between checks, so a long one
      can be checked again later with the same batch_id.
    - 'finished': call download_batch_results.
    - 'paused_insufficient_credits': tell the user and offer resume_batch."""
    import time
    try:
        batch_id = batch_id.strip()
        if not batch_id:
            raise ValueError("batch_id is required")

        # Evict stale entries from abandoned batches (prevents unbounded growth)
        _evict_stale_polls()

        now = time.time()

        # Block until poll interval has passed — prevents Claude from spamming
        if batch_id in _batch_poll_cache:
            wait_remaining = POLL_INTERVAL - (now - _batch_poll_cache[batch_id])
            if wait_remaining > 0:
                await asyncio.sleep(wait_remaining)

        try:
            result = await client.batch.status(batch_id)
        except ApiError as e:
            if e.code != "polling_too_frequent":
                raise
            # Another server instance checked this batch a moment ago: wait it out here.
            await asyncio.sleep(API_POLL_INTERVAL)
            result = await client.batch.status(batch_id)

        # Cache with current time AFTER the API call (not before sleep)
        _batch_poll_cache[batch_id] = time.time()

        # Clean finished batches from cache and add auto-action hints
        if isinstance(result, dict):
            status = result.get("status", "")
            if status == "finished":
                _batch_poll_cache.pop(batch_id, None)
                result["_auto_action"] = (
                    "Batch finished — call download_batch_results with this batch_id to fetch the results."
                )
            elif status == "processing":
                result["_auto_action"] = (
                    "Still processing. Report progress. The batch keeps running without polling: "
                    "check again now when it is close to done, or later with the same batch_id when "
                    "'estimated_completion' is far off or still empty after a second check."
                )
            elif status == "queued":
                result["_auto_action"] = (
                    "Queued: it starts when one of the account's running batches finishes. "
                    "Report that, and check again later with the same batch_id."
                )
            elif status == "failed":
                _batch_poll_cache.pop(batch_id, None)
                result["_auto_action"] = "Batch failed. Tell the user; the list can be sent again as a new batch."
            elif status == "paused_insufficient_credits":
                _batch_poll_cache.pop(batch_id, None)
                result["_auto_action"] = (
                    "Batch paused — insufficient credits. Tell the user and ask if they want to "
                    "resume after adding credits (use resume_batch)."
                )

        return json.dumps(result, indent=2)
    except Exception as e:
        return _error_response(e)


# ═══════════════════════════════════════════════════════════════════════
# 20. BATCH DOWNLOAD
# ═══════════════════════════════════════════════════════════════════════
@mcp.tool(
    name="download_batch_results",
    annotations={"title": "Download Batch Results", "readOnlyHint": HTTP_MODE, "destructiveHint": False, "openWorldHint": True},
)
async def download_batch_results(
    batch_id: Annotated[str, Field(description="Batch job ID")],
) -> str:
    """Get a batch's results as a CSV file. Free (0 credits). The rows are never returned to the chat.

    The batch must be 'finished' or 'paused_insufficient_credits' (partial results).
    The result carries either 'file', the path of the CSV saved on this machine (local install), or
    'download_url', a link for the user to open (hosted). The link stops working at 'expires_at':
    call this tool again for a fresh one instead of reusing a link from earlier in the conversation.
    Status 'results_not_ready': no results file yet. For a 'paused_insufficient_credits' batch it
    appears only after credits are added and resume_batch runs; otherwise call again in about a minute.
    No need to re-enrich rows individually afterward — that costs credits."""
    try:
        batch_id = batch_id.strip()
        if not batch_id:
            raise ValueError("batch_id is required")

        if not HTTP_MODE and not _get_export_host_dir():
            raise ValueError(
                "Export path not configured. Ask the user where they want exported files saved, "
                "then call setup_export_path with their answer. This only needs to be done once."
            )

        try:
            link = await client.batch.download_link(batch_id)
        except ApiError as e:
            if e.code != "results_not_ready":
                raise
            return json.dumps({"batch_id": batch_id, "status": "results_not_ready", "message": e.message}, indent=2)

        if HTTP_MODE:
            return json.dumps(link, indent=2)

        out_dir = _export_write_dir()
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / Path(link["filename"]).name  # named after the batch id by the API
        if path.exists():  # an earlier download, maybe edited: keep it
            path = path.with_name(f"{path.stem}_{int(_time.time())}{path.suffix}")
        await client.download_file(link["download_url"], path)
        return json.dumps({
            "success": True,
            "file": _host_export_path(path),
            "batch_id": batch_id,
            "total_results": link.get("total_results"),
            "invalid_records": link.get("invalid_records"),
        }, indent=2)
    except Exception as e:
        return _error_response(e)


# ═══════════════════════════════════════════════════════════════════════
# 21. RESUME BATCH
# ═══════════════════════════════════════════════════════════════════════
@mcp.tool(
    name="resume_batch",
    annotations={"title": "Resume Batch", "readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
)
async def resume_batch(
    batch_id: Annotated[str, Field(description="Batch job ID to resume")],
) -> str:
    """Resume a paused batch enrichment job. Free (0 credits)."""
    try:
        batch_id = batch_id.strip()
        if not batch_id:
            raise ValueError("batch_id is required")
        result = await client.batch.resume(batch_id)
        return json.dumps(result, indent=2)
    except Exception as e:
        return _error_response(e)


# ═══════════════════════════════════════════════════════════════════════
# 22. CREATOR POSTS
# ═══════════════════════════════════════════════════════════════════════
@mcp.tool(
    name="get_creator_posts",
    annotations={"title": "Get Creator Posts", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True},
)
async def get_creator_posts(
    platform: Annotated[str, Field(description="Platform (instagram, tiktok, or youtube)")],
    handle: Annotated[str, Field(description="Creator's username or handle")],
    count: Annotated[Optional[int], Field(description="Number of posts to retrieve (platform limits apply)", ge=1, le=50)] = None,
    pagination_token: Annotated[Optional[str], Field(description="Pass the 'next_token' value from the previous response to fetch the next page")] = None,
) -> str:
    """Get recent posts/content from a creator. Supports Instagram (12/page), TikTok (max 35), YouTube (max 50).
    Uses cursor-based pagination. Costs 0.03 credits per request."""
    try:
        platform = _validate_platform(platform, CONTENT_PLATFORMS)
        handle = _validate_handle(handle)
        result = await client.content.posts(platform, handle, count=count, pagination_token=pagination_token)
        return json.dumps(result, indent=2)
    except Exception as e:
        return _error_response(e)


# ═══════════════════════════════════════════════════════════════════════
# 23. POST DETAILS
# ═══════════════════════════════════════════════════════════════════════
@mcp.tool(
    name="get_post_details",
    annotations={"title": "Get Post Details", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True},
)
async def get_post_details(
    platform: Annotated[str, Field(description="Platform (instagram, tiktok, or youtube)")],
    post_id: Annotated[str, Field(description="Post or video ID, or the post's full link")],
    content_type: Annotated[str, Field(description="Type of content: data (post info), comments, transcript, audio (no audio for YouTube)")] = "data",
    pagination_token: Annotated[Optional[str], Field(description="Pass the 'next_token' value from the previous response to page through comments")] = None,
) -> str:
    """Get detailed information about a specific post. Can retrieve post data, comments, transcript, or audio.
    Costs 0.03 credits per request."""
    try:
        platform = _validate_platform(platform, CONTENT_PLATFORMS)
        if content_type not in ("data", "comments", "transcript", "audio"):
            raise ValueError("content_type must be data, comments, transcript, or audio")
        if platform == "youtube" and content_type == "audio":
            raise ValueError("YouTube does not support audio content type. Use data, comments, or transcript.")
        post_id = post_id.strip()
        if not post_id:
            raise ValueError("post_id is required")

        result = await client.content.post_details(platform, post_id, content_type, pagination_token=pagination_token)
        return json.dumps(result, indent=2)
    except Exception as e:
        return _error_response(e)


# ═══════════════════════════════════════════════════════════════════════
# 24. CHECK CREDITS
# ═══════════════════════════════════════════════════════════════════════
@mcp.tool(
    name="check_credits",
    annotations={"title": "Check Credits", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
)
async def check_credits() -> str:
    """Check your Influencers.club account credit balance and usage. Free (0 credits).
    Use this to verify you have enough credits before expensive operations."""
    try:
        result = await client.account.credits()
        return json.dumps(result, indent=2)
    except Exception as e:
        return _error_response(e)


# ═══════════════════════════════════════════════════════════════════════
# 25. GET UPLOAD URL
# ═══════════════════════════════════════════════════════════════════════
@stdio_only_tool(
    name="get_upload_url",
    annotations={"title": "Get Upload URL", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
)
async def get_upload_url() -> str:
    """Get the upload page URL for batch CSV upload. Claude Code only.

    After getting the URL, show it to the user and call wait_for_upload in the same response —
    the user opens the link and uploads the file themselves (no browser automation needed)."""
    try:
        if "claude-code" not in _get_mcp_client_name().lower():
            return _claude_code_error("get_upload_url")
        # Use UPLOAD_HOST env var if set (for remote/VM setups), otherwise localhost
        upload_host = os.environ.get("UPLOAD_HOST", "localhost")
        upload_url = f"http://{upload_host}:{UPLOAD_PORT}"

        response: dict[str, Any] = {
            "upload_url": upload_url,
            "_auto_action": (
                "Next response: show the upload URL as a clickable link and call wait_for_upload in the "
                "same response. The user opens the link and uploads the file themselves — just wait for it "
                "(no browser automation)."
            ),
        }

        if upload_host == "localhost":
            response["note"] = (
                "URL uses 'localhost' — this only works if the browser is on the same machine as the server. "
                "If Docker runs on a remote host or VM, set UPLOAD_HOST env var to the host's IP/hostname."
            )

        return json.dumps(response, indent=2)
    except Exception as e:
        return _error_response(e)


# ═══════════════════════════════════════════════════════════════════════
# 25b. WAIT FOR UPLOAD
# ═══════════════════════════════════════════════════════════════════════
@stdio_only_tool(
    name="wait_for_upload",
    annotations={"title": "Wait For Upload", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
)
async def wait_for_upload() -> str:
    """Wait for a file to be uploaded via the upload page. Claude Code only.

    Polls every 2 seconds for up to 3 minutes; call it right after get_upload_url.
    Returns the uploaded file details when detected. Free (0 credits)."""
    try:
        if "claude-code" not in _get_mcp_client_name().lower():
            return _claude_code_error("wait_for_upload")
        imports = Path(IMPORTS_DIR)
        import_host_dir = os.environ.get("IMPORT_HOST_DIR", "")

        # Snapshot existing files
        existing: set[str] = set()
        if imports.exists():
            existing = {f.name for f in imports.glob("*.csv")}

        # Poll for new file — 90 iterations × 2s = 3 minutes
        for _ in range(90):
            await asyncio.sleep(2)
            if imports.exists():
                current = {f.name for f in imports.glob("*.csv")}
                new_files = current - existing
                if new_files:
                    # Pick the newest new file
                    newest = max(new_files, key=lambda n: (imports / n).stat().st_mtime)
                    f = imports / newest
                    stat = f.stat()
                    host_path = os.path.join(import_host_dir, newest) if import_host_dir else newest

                    # Count rows
                    try:
                        row_count = count_csv_rows(f.read_text(encoding="utf-8", errors="replace"))
                    except Exception:
                        row_count = 0

                    return json.dumps({
                        "detected": True,
                        "filename": newest,
                        "host_path": host_path,
                        "size_bytes": stat.st_size,
                        "rows": row_count,
                        "next_step": "Call create_batch_enrichment with csv_file_path set to host_path. Leave enrichment_mode empty.",
                    }, indent=2)

        return json.dumps({
            "detected": False,
            "message": "No upload detected after 3 minutes. Ask the user to try again or call get_upload_url.",
        }, indent=2)
    except Exception as e:
        return _error_response(e)


# ═══════════════════════════════════════════════════════════════════════
# 26. LIST IMPORT FILES
# ═══════════════════════════════════════════════════════════════════════
@stdio_only_tool(
    name="list_import_files",
    annotations={"title": "List Import Files", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
)
async def list_import_files() -> str:
    """List uploaded CSV files ready for batch enrichment. Claude Code only. Free (0 credits).

    Shows the 5 most recent uploads. Use host_path as csv_file_path in create_batch_enrichment."""
    try:
        if "claude-code" not in _get_mcp_client_name().lower():
            return _claude_code_error("list_import_files")
        imports = Path(IMPORTS_DIR)
        import_host_dir = os.environ.get("IMPORT_HOST_DIR", "")
        files = []

        if imports.exists():
            for f in sorted(imports.glob("*.csv"), key=lambda p: p.stat().st_mtime, reverse=True)[:5]:
                stat = f.stat()
                host_path = os.path.join(import_host_dir, f.name) if import_host_dir else f.name
                files.append({
                    "filename": f.name,
                    "host_path": host_path,
                    "size_bytes": stat.st_size,
                    "modified": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
                })

        return json.dumps({
            "files": files,
            "total": len(files),
            "import_dir": import_host_dir or "not configured",
            "next_step": "Call create_batch_enrichment with csv_file_path set to host_path of the file. Leave enrichment_mode empty." if files else "No files found. Upload via the upload page first.",
        }, indent=2)
    except Exception as e:
        return _error_response(e)


# ═══════════════════════════════════════════════════════════════════════
# 26b. LIST EXPORT FILES (results/output)
# ═══════════════════════════════════════════════════════════════════════
@stdio_only_tool(
    name="list_export_files",
    annotations={"title": "List Export Files", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
)
async def list_export_files() -> str:
    """List result/output CSV files (batch results, discovery exports). Shows 10 most recent. Free (0 credits)."""
    try:
        export_dir = _get_export_host_dir()
        files = []

        found = [f for d in _export_dirs() if d.exists() for f in d.glob("*.csv")]
        if found:
            for f in sorted(found, key=lambda p: p.stat().st_mtime, reverse=True)[:10]:
                stat = f.stat()
                host_path = _host_export_path(f) if export_dir else f.name
                files.append({
                    "filename": f.name,
                    "host_path": host_path,
                    "size_bytes": stat.st_size,
                    "modified": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
                })

        return json.dumps({
            "files": files,
            "total": len(files),
            "export_dir": export_dir or "not configured",
        }, indent=2)
    except Exception as e:
        return _error_response(e)


# ═══════════════════════════════════════════════════════════════════════
# 27. SETUP EXPORT PATH
# ═══════════════════════════════════════════════════════════════════════
@stdio_only_tool(
    name="setup_export_path",
    annotations={"title": "Setup Export Path", "readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
)
async def setup_export_path(
    export_path: Annotated[str, Field(description="Full path on the user's machine where exported files should be saved. Example: C:\\Users\\John\\Desktop\\influencer-exports")],
) -> str:
    """Set the folder path where exported CSV files will be saved on the user's machine.
    Ask the user where they want exports saved, then call this tool with their answer.
    This only needs to be done once — the setting persists across sessions."""
    try:
        export_path = _expand(export_path.strip())
        if not export_path:
            raise ValueError("export_path is required")
        if not _is_docker() and not os.path.isabs(export_path):
            raise ValueError(f"export_path must be a full path, e.g. {Path.home() / 'influencer-exports'}")

        # Save to config file in the mounted volume
        config = {}
        if os.path.exists(CONFIG_FILE):
            try:
                with open(CONFIG_FILE) as f:
                    config = json.load(f)
            except (json.JSONDecodeError, OSError):
                config = {}

        config["export_host_dir"] = export_path

        os.makedirs(os.path.dirname(CONFIG_FILE), exist_ok=True)
        with open(CONFIG_FILE, "w") as f:
            json.dump(config, f, indent=2)

        return json.dumps({
            "success": True,
            "export_path": export_path,
            "message": f"Export path set to: {export_path}. All future downloads will be saved there.",
        }, indent=2)
    except Exception as e:
        return _error_response(e)


# ─── Upload-tool availability (stdio only) ─────────────────────────────
# The upload-page tools need the local file-upload flow, so they're offered only to Claude Code.
# They're already @stdio_only_tool (absent in hosted mode); the handler below also omits them
# from list_tools for other stdio clients so those clients don't surface tools they can't run.

_BATCH_TOOLS = {"get_upload_url", "wait_for_upload", "list_import_files"}


def _claude_code_error(tool_name: str) -> str:
    # Plain structured error — a factual restriction and a user-facing message. No field
    # telling the model how to phrase its reply; that's the caller's judgment, not ours.
    return json.dumps({
        "error": True,
        "client_restriction": "claude_code_only",
        "tool": tool_name,
        "user_message": (
            "This tool needs the local file-drop batch flow, available in Claude Code."
        ),
    })


# ─── Omit upload tools from list_tools for non-Claude Code clients ──────
# Progressive disclosure: clients that don't support the file-drop flow don't see the upload
# tools. Popping the cache drops their stored schema; the call-time gate is the
# _claude_code_error check inside each upload tool, not the cache removal.

import mcp.types as _mcp_types

_original_list_tools_handler = mcp._mcp_server.request_handlers[_mcp_types.ListToolsRequest]

async def _filtered_list_tools_handler(req: _mcp_types.ListToolsRequest):
    # Call the original handler (returns ServerResult wrapping ListToolsResult)
    result = await _original_list_tools_handler(req)

    client = _get_mcp_client_name().lower()
    if "claude-code" in client:
        return result  # Claude Code sees everything

    # Non-Claude Code: filter the upload tools from the result and cache
    tools_result = result.root  # ServerResult wraps ListToolsResult
    original_count = len(tools_result.tools)
    tools_result.tools = [t for t in tools_result.tools if t.name not in _BATCH_TOOLS]
    filtered_count = original_count - len(tools_result.tools)

    # Drop their cached schema too (the in-tool _claude_code_error check is the real gate)
    for name in _BATCH_TOOLS:
        mcp._mcp_server._tool_cache.pop(name, None)

    if filtered_count:
        logger.debug("Hidden %s batch tools from client '%s'", filtered_count, client)

    return result

mcp._mcp_server.request_handlers[_mcp_types.ListToolsRequest] = _filtered_list_tools_handler

