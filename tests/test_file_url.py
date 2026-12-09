"""Batch input from a share link: link rewrites, the SSRF guard, download checks, one-column input."""

import asyncio
import ipaddress
import socket
import ssl

import httpcore
import pytest

from influencers_club_mcp import file_url
from influencers_club_mcp.csv_import import normalize_csv
from influencers_club_mcp.file_url import _blocked, fetch_csv, to_download_url


# ─── Share links ───────────────────────────────────────────────────────

@pytest.mark.parametrize("link, want", [
    ("https://docs.google.com/spreadsheets/d/AbC123/edit#gid=42",
     "https://docs.google.com/spreadsheets/d/AbC123/export?format=csv&gid=42"),
    ("https://docs.google.com/spreadsheets/d/AbC123/edit?usp=sharing&gid=7",
     "https://docs.google.com/spreadsheets/d/AbC123/export?format=csv&gid=7"),
    ("https://docs.google.com/spreadsheets/d/AbC123/edit?usp=sharing",
     "https://docs.google.com/spreadsheets/d/AbC123/export?format=csv"),
    ("https://docs.google.com/spreadsheets/u/1/d/AbC123/edit#gid=42",
     "https://docs.google.com/spreadsheets/d/AbC123/export?format=csv&gid=42"),
    ("https://docs.google.com/spreadsheets/d/e/2PACX-x/pubhtml",
     "https://docs.google.com/spreadsheets/d/e/2PACX-x/pubhtml"),
    ("https://drive.google.com/file/d/F1le/view?usp=sharing",
     "https://drive.google.com/uc?export=download&id=F1le"),
    ("https://www.dropbox.com/scl/fi/abc/list.csv?rlkey=k1&dl=0",
     "https://www.dropbox.com/scl/fi/abc/list.csv?rlkey=k1&dl=1"),
    ("https://contoso-my.sharepoint.com/:x:/g/personal/u/EAbc?e=xyz",
     "https://contoso-my.sharepoint.com/:x:/g/personal/u/EAbc?e=xyz&download=1"),
    ("  https://example.com/list.csv  ", "https://example.com/list.csv"),
])
def test_share_links_become_download_links(link, want):
    assert to_download_url(link) == want


# ─── Address guard ─────────────────────────────────────────────────────

@pytest.mark.parametrize("ip", ["127.0.0.1", "10.0.0.5", "172.16.0.1", "192.168.1.1", "169.254.169.254",
                                "0.0.0.0", "100.64.0.1", "::1", "fe80::1", "fd00::1", "::ffff:127.0.0.1",
                                "::ffff:169.254.169.254", "224.0.0.1"])
def test_private_and_local_addresses_are_blocked(ip):
    assert _blocked(ipaddress.ip_address(ip))


@pytest.mark.parametrize("ip", ["8.8.8.8", "142.250.180.14", "2606:4700:4700::1111"])
def test_public_addresses_pass(ip):
    assert not _blocked(ipaddress.ip_address(ip))


def _resolve_to(monkeypatch, *ips):
    async def getaddrinfo(host, port, **kw):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in ips]
    monkeypatch.setattr(file_url.anyio, "getaddrinfo", getaddrinfo)


@pytest.mark.parametrize("ips", [("127.0.0.1",), ("8.8.8.8", "10.0.0.1"), ()])
def test_backend_refuses_a_host_with_any_private_address(monkeypatch, ips):
    _resolve_to(monkeypatch, *ips)
    with pytest.raises(ValueError, match="private or local"):
        asyncio.run(file_url._PublicOnlyBackend().connect_tcp("evil.example", 443))


def test_backend_connects_to_the_checked_address(monkeypatch):
    """Connects to the address it checked, never resolves the name a second time."""
    _resolve_to(monkeypatch, "8.8.8.8")
    seen = []

    async def connect_tcp(host, port, *a):
        seen.append(host)
        return "stream"
    backend = file_url._PublicOnlyBackend()
    monkeypatch.setattr(backend._inner, "connect_tcp", connect_tcp)
    assert asyncio.run(backend.connect_tcp("good.example", 443)) == "stream"
    assert seen == ["8.8.8.8"]


def test_backend_tries_the_next_address_when_one_is_down(monkeypatch):
    _resolve_to(monkeypatch, "8.8.8.8", "8.8.4.4")
    seen = []

    async def connect_tcp(host, port, *a):
        seen.append(host)
        if host == "8.8.8.8":
            raise httpcore.ConnectError("refused")
        return "stream"
    backend = file_url._PublicOnlyBackend()
    monkeypatch.setattr(backend._inner, "connect_tcp", connect_tcp)
    assert asyncio.run(backend.connect_tcp("good.example", 443)) == "stream"
    assert seen == ["8.8.8.8", "8.8.4.4"]


# ─── Download ──────────────────────────────────────────────────────────

def _serve(monkeypatch, *responses: bytes, ips=("8.8.8.8",)) -> list[bytes]:
    """Each response answers one connection; the mock stream skips real TLS. Returns the requests sent."""
    _resolve_to(monkeypatch, *ips)
    queue, sent = list(responses), []

    class Stream(httpcore.AsyncMockStream):
        async def write(self, buffer, timeout=None):
            if buffer:  # the empty body of a GET
                sent.append(buffer)

    class Backend(httpcore.AsyncNetworkBackend):
        async def connect_tcp(self, host, port, *a, **kw):
            return Stream([queue.pop(0)])

        async def sleep(self, seconds):
            pass
    monkeypatch.setattr(file_url.httpcore, "AnyIOBackend", Backend)
    return sent


def _http(status: int, body: bytes = b"", **headers) -> bytes:
    head = {"Content-Length": str(len(body)), "Connection": "close", **{k.replace("_", "-"): v for k, v in headers.items()}}
    lines = [f"HTTP/1.1 {status} X"] + [f"{k}: {v}" for k, v in head.items()]
    return ("\r\n".join(lines) + "\r\n\r\n").encode() + body


def test_downloads_a_csv(monkeypatch):
    _serve(monkeypatch, _http(200, b"handle\nnike\n", Content_Type="text/csv"))
    assert asyncio.run(fetch_csv("https://files.example/list.csv")) == b"handle\nnike\n"


def test_follows_a_redirect(monkeypatch):
    _serve(monkeypatch, _http(302, Location="https://cdn.example/x.csv"), _http(200, b"email\na@x.com"))
    assert asyncio.run(fetch_csv("https://files.example/list.csv")) == b"email\na@x.com"


def test_a_redirect_to_a_share_host_gets_its_download_form(monkeypatch):
    sent = _serve(monkeypatch, _http(301, Location="https://onedrive.live.com/redir?resid=R1"), _http(200, b"handle\nnike"))
    assert asyncio.run(fetch_csv("https://1drv.ms/x/s!AbC")) == b"handle\nnike"
    assert sent[1].startswith(b"GET /redir?resid=R1&download=1 HTTP/1.1")


def test_spaces_and_accents_in_a_link_are_encoded(monkeypatch):
    sent = _serve(monkeypatch, _http(302, Location="/Créé 2.csv"), _http(200, b"handle\nnike"))  # raw UTF-8 on the wire
    assert asyncio.run(fetch_csv("https://files.example/My List é.csv")) == b"handle\nnike"
    assert sent[0].startswith(b"GET /My%20List%20%C3%A9.csv ") and sent[1].startswith(b"GET /Cr%C3%A9%C3%A9%202.csv ")


@pytest.mark.parametrize("error, message", [(httpcore.ReadError(""), "dropped during the download"),
                                            (ssl.SSLError(1, "bad record mac"), "secure connection")])
def test_a_broken_download_is_explained(monkeypatch, error, message):
    async def download(url):
        raise error
    monkeypatch.setattr(file_url, "_download", download)
    with pytest.raises(ValueError, match=message):
        asyncio.run(fetch_csv("https://files.example/list.csv"))


def test_a_redirect_to_a_private_address_is_refused(monkeypatch):
    """The second hop resolves to the metadata address and never gets a connection."""
    calls = iter([("8.8.8.8",), ("169.254.169.254",)])

    async def getaddrinfo(host, port, **kw):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in next(calls)]
    _serve(monkeypatch, _http(302, Location="https://rebind.example/"))
    monkeypatch.setattr(file_url.anyio, "getaddrinfo", getaddrinfo)
    with pytest.raises(ValueError, match="private or local"):
        asyncio.run(fetch_csv("https://files.example/list.csv"))


def test_a_redirect_to_http_is_refused(monkeypatch):
    _serve(monkeypatch, _http(302, Location="http://files.example/list.csv"))
    with pytest.raises(ValueError, match="https"):
        asyncio.run(fetch_csv("https://files.example/list.csv"))


def test_endless_redirects_stop(monkeypatch):
    _serve(monkeypatch, *[_http(302, Location="https://files.example/again")] * (file_url.MAX_REDIRECTS + 1))
    with pytest.raises(ValueError, match="redirected too many"):
        asyncio.run(fetch_csv("https://files.example/list.csv"))


@pytest.mark.parametrize("link", ["http://files.example/list.csv", "file:///etc/passwd", "ftp://x/y.csv", "https://"])
def test_only_https_links(link):
    with pytest.raises(ValueError, match="https"):
        asyncio.run(fetch_csv(link))


def test_a_web_page_means_the_link_is_not_public(monkeypatch):
    _serve(monkeypatch, _http(200, b"<!DOCTYPE html><html>Sign in</html>", Content_Type="text/html; charset=utf-8"))
    with pytest.raises(ValueError, match="Anyone with the link"):
        asyncio.run(fetch_csv("https://files.example/list.csv"))


def test_access_refused_explains_sharing(monkeypatch):
    _serve(monkeypatch, _http(403))
    with pytest.raises(ValueError, match="HTTP 403.*Anyone with the link"):
        asyncio.run(fetch_csv("https://files.example/list.csv"))


def test_an_excel_file_is_refused(monkeypatch):
    _serve(monkeypatch, _http(200, b"PK\x03\x04rest-of-zip"))
    with pytest.raises(ValueError, match="Excel"):
        asyncio.run(fetch_csv("https://files.example/list.xlsx"))


def test_a_large_file_is_refused(monkeypatch):
    monkeypatch.setattr(file_url, "MAX_BYTES", 10)
    _serve(monkeypatch, _http(200, b"handle\n" + b"x\n" * 20))
    with pytest.raises(ValueError, match="larger than"):
        asyncio.run(fetch_csv("https://files.example/list.csv"))


def test_the_link_itself_is_never_logged(monkeypatch, caplog):
    _serve(monkeypatch, _http(200, b"handle\nnike"))
    with caplog.at_level("INFO", logger=file_url.__name__):
        asyncio.run(fetch_csv("https://files.example/list.csv?secret=KEY"))
    assert "files.example" in caplog.text and "KEY" not in caplog.text


# ─── One column for every input ────────────────────────────────────────

@pytest.mark.parametrize("body, want", [
    (b"\xef\xbb\xbfhandle\r\nnike\r\n\r\nadidas\r\n", (b"handle\nnike\nadidas", "handle")),
    (b"handle\rnike\radidas\r", (b"handle\nnike\nadidas", "handle")),  # old Mac line endings
    (b"Emails\na@x.com", (b"email\na@x.com", "email")),
    (b"username,full_name,email\nann,Ann,a@x.com", (b"email\na@x.com", "email")),
    (b"username,full_name\nann,Ann\nbob,Bob", (b"handle\nann\nbob", "handle")),
    (b"list\na@x.com\nb@x.com", (b"email\na@x.com\nb@x.com", "email")),
    (b"handle;name\nnike;Nike\nadidas;Adidas", (b"handle\nnike\nadidas", "handle")),  # Excel in many locales
    (b"name\temail\nAnn\ta@x.com", (b"email\na@x.com", "email")),
    (b"\n\temail\nAnn\ta@x.com", (b"email\na@x.com", "email")),  # the first column has no name
    (b'"Name, Inc",handle,email\nAcme,nike,a@x.com', (b"handle\nnike", "handle")),
    ("username,bio\nnike,Coffee NYC\nadidas,\"two\nlines\"\npuma,ok".encode(), (b"handle\nnike\nadidas\npuma", "handle")),
    (b"a@x.com\nb@x.com", (b"email\na@x.com\nb@x.com", "email")),  # no header: the first row is a value
    (b"@nike\n@adidas", (b"handle\n@nike\n@adidas", "handle")),
])
def test_input_becomes_one_named_column(body, want):
    assert normalize_csv(body) == want


@pytest.mark.parametrize("body, error", [
    (b"\xff\xfeh\x00", "UTF-8"), (b"handle\n", "data row"), (b"", "data row"),
    (b"name,instagram\nNike Inc,nike", "none is named"),
    (b'name,email\nAnn,"a@x.com, b@x.com"', "Row 2 holds more than one value"),
    (b"email\na@x.com\nb@x.com, c@x.com", "Row 3 holds more than one value"),
    (b'username,bio\nnike,"5ft tall\n' + b"u1,x\n" * 50, "Row 2 can't be read as CSV"),
    (b"username,email\nann,\nbob,", "'email' column is empty"),
    (b"handle\n" + b"x\n" * 10_001, "more than 10,000 rows"),
    (b"x@y.com\n" * 10_001, "more than 10,000 rows"),
], ids=lambda v: repr(v[:40]))
def test_bad_input_is_explained(body, error):
    with pytest.raises(ValueError, match=error):
        normalize_csv(body)


@pytest.mark.parametrize("value", [b'=HYPERLINK("https://x.example")', b"+1+1", b"-2+3", b"\t=1+1",
                                   b'"=cmd|calc"', b"@SUM(A1:A2)", b"nike(1)"])
def test_spreadsheet_formulas_are_refused(value):
    with pytest.raises(ValueError, match="Row 4 looks like a spreadsheet formula"):  # the spreadsheet's row
        normalize_csv(b"handle\nnike\n\n" + value)


def test_handles_with_at_and_emails_with_plus_pass():
    assert normalize_csv(b"handle\n@nike\nnike.run_club")[0] == b"handle\n@nike\nnike.run_club"
    assert normalize_csv(b"email\nann+promo@x.com")[0] == b"email\nann+promo@x.com"
