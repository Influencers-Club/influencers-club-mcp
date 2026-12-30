"""
Download a batch input file from a share link, guarded against SSRF.

The hosted server fetches whatever URL a user gives it, so every connection is
checked: https only, and every address the host resolves to must be public. The
check runs inside the network backend, on the address the socket actually connects
to, so a DNS answer that changes between check and connect (rebinding) cannot slip
through. Redirects are followed by hand and each hop goes through the same check.
"""

import asyncio
import ipaddress
import logging
import re
import socket
import ssl
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import anyio
import certifi
import httpcore
import httpx

logger = logging.getLogger(__name__)

MAX_BYTES = 10 * 1024 * 1024  # the batch API refuses larger files
MAX_REDIRECTS = 5
TIMEOUTS = {"connect": 10.0, "read": 20.0, "write": 10.0, "pool": 10.0}
# Covers DNS and a server that drips bytes. The call that starts the batch downloads the file
# again first, so this stays well under the 60 s many MCP clients wait: a client that gives up
# and retries would otherwise leave a billed batch it never heard of.
TOTAL_TIMEOUT = 25.0

SHARE_HINT = "Set the file's sharing to 'Anyone with the link' and try again."
NOT_PUBLIC = ("The link returned a web page instead of a file. Check that the file is shared as 'Anyone "
              "with the link'. If it is, share a direct download link to the CSV file instead.")


def _blocked(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return not ip.is_global or ip.is_multicast


class _PublicOnlyBackend(httpcore.AsyncNetworkBackend):
    """Connects only when every address of the host is public, then to one of those addresses."""

    def __init__(self) -> None:
        self._inner = httpcore.AnyIOBackend()

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        infos = await anyio.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        ips = list(dict.fromkeys(ipaddress.ip_address(info[4][0]) for info in infos))
        if not ips or any(_blocked(ip) for ip in ips):
            raise ValueError("The link points to a private or local address, which is not allowed.")
        # Each address in turn, as a normal client does when one is down. TLS still verifies the
        # certificate against the URL's host name (httpcore passes it as SNI).
        for ip in ips[:-1]:
            try:
                return await self._inner.connect_tcp(str(ip), port, timeout, local_address, socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout):
                pass
        return await self._inner.connect_tcp(str(ips[-1]), port, timeout, local_address, socket_options)

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def to_download_url(url: str) -> str:
    """Rewrite a Google Sheets, Google Drive, Dropbox or OneDrive share link to its direct-download form."""
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower()
    query = dict(parse_qsl(parts.query))

    # /u/1/ appears when several Google accounts are signed in
    if host == "docs.google.com" and (m := re.match(r"/spreadsheets(?:/u/\d+)?/d/([^/]+)", parts.path)):
        if m[1] != "e":  # /d/e/… is a published-to-web link, left as it is
            gid = query.get("gid") or dict(parse_qsl(parts.fragment)).get("gid")
            export = {"format": "csv", **({"gid": gid} if gid else {})}
            return urlunsplit(("https", host, f"/spreadsheets/d/{m[1]}/export", urlencode(export), ""))
    elif host == "drive.google.com" and (m := re.match(r"/file(?:/u/\d+)?/d/([^/]+)", parts.path)):
        return urlunsplit(("https", host, "/uc", urlencode({"export": "download", "id": m[1]}), ""))
    elif host in ("dropbox.com", "www.dropbox.com"):
        return urlunsplit(parts._replace(query=urlencode({**query, "dl": "1"})))
    elif host == "onedrive.live.com" or host.endswith(".sharepoint.com"):
        return urlunsplit(parts._replace(query=urlencode({**query, "download": "1"})))
    return url.strip()


def _checked(url: str) -> str:
    """The https link, percent-encoded as a browser sends it: httpcore sends a URL as it is."""
    try:
        url = str(httpx.URL(url))
    except httpx.InvalidURL:
        url = ""
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise ValueError("file_url must be a valid https:// link.")
    return url


async def _download(url: str) -> bytes:
    ssl_context = ssl.create_default_context(cafile=certifi.where())
    async with httpcore.AsyncConnectionPool(ssl_context=ssl_context, network_backend=_PublicOnlyBackend()) as pool:
        for _ in range(MAX_REDIRECTS + 1):
            async with pool.stream("GET", url, headers=[(b"User-Agent", b"influencers-club-mcp")],
                                   extensions={"timeout": TIMEOUTS}) as resp:
                headers = {k.decode().lower(): v.decode("utf-8", "replace") for k, v in resp.headers}
                if resp.status in (301, 302, 303, 307, 308) and "location" in headers:
                    location = urljoin(url, headers["location"])
                    if urlsplit(location).hostname != urlsplit(url).hostname:  # 1drv.ms sends on to onedrive.live.com
                        location = to_download_url(location)
                    url = _checked(location)
                    continue
                if resp.status in (401, 403):
                    raise ValueError(f"The link refused access (HTTP {resp.status}). {SHARE_HINT}")
                if resp.status != 200:
                    raise ValueError(f"Could not download the file (HTTP {resp.status}). Check the link.")
                if int(headers.get("content-length") or 0) > MAX_BYTES:
                    raise ValueError(f"The file is larger than {MAX_BYTES // (1024 * 1024)} MB.")
                body = bytearray()
                async for chunk in resp.aiter_stream():
                    body += chunk
                    if len(body) > MAX_BYTES:
                        raise ValueError(f"The file is larger than {MAX_BYTES // (1024 * 1024)} MB.")
                if "text/html" in headers.get("content-type", "") or bytes(body[:200]).lstrip().lower().startswith((b"<!doctype html", b"<html")):
                    raise ValueError(NOT_PUBLIC)
                if body.startswith(b"PK\x03\x04"):
                    raise ValueError("The link points to an Excel or other zipped file, not a CSV. "
                                     "Share a .csv file, or for Google Sheets share the sheet itself.")
                return bytes(body)
    raise ValueError("The link redirected too many times.")


async def fetch_csv(url: str) -> bytes:
    """The raw bytes behind a share link. Raises ValueError with a user-facing message."""
    url = _checked(to_download_url(url))
    try:
        body = await asyncio.wait_for(_download(url), TOTAL_TIMEOUT)
    except asyncio.TimeoutError:
        raise ValueError("Downloading the file took too long. Try again, or check the link.") from None
    except httpcore.ConnectError:
        raise ValueError("Could not connect to the link's server. Check the link.") from None
    except httpcore.TimeoutException:
        raise ValueError("Downloading the file took too long. Try again, or check the link.") from None
    except httpcore.ProtocolError:
        raise ValueError("The link's server sent an invalid response. Check the link.") from None
    except httpcore.NetworkError:  # ReadError, WriteError: the connection dropped mid-download
        raise ValueError("The connection to the link's server dropped during the download. Try again.") from None
    except ssl.SSLError:  # after the handshake httpcore passes TLS errors on unwrapped
        raise ValueError("The secure connection to the link's server failed. Try again, or check the link.") from None
    except OSError:  # the host name does not resolve
        raise ValueError("Could not find the link's server. Check the link.") from None
    # Only the host: share links carry access keys.
    logger.info("Batch input downloaded from %s (%d bytes)", urlsplit(url).hostname, len(body))
    return body
