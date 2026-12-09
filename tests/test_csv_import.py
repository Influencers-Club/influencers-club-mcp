"""Handle/email detection shared by the upload page and create_batch_enrichment."""

import io

import pytest

from influencers_club_mcp import upload_server
from influencers_club_mcp.csv_import import count_csv_rows, mostly_emails, normalize_csv


# ─── Several columns ───────────────────────────────────────────────────

def test_a_named_column_wins():
    assert normalize_csv(b"name,Email,handle\nAnn,a@x.com,@ann") == (b"email\na@x.com", "email")


def test_unnamed_columns_pick_the_one_with_most_emails():
    body = b"a,b,c\na@x.com,b@x.com,nope\nnope,c@x.com,d@x.com\ne@x.com,f@x.com,g@x.com"
    assert normalize_csv(body) == (b"email\nb@x.com\nc@x.com\nf@x.com", "email")


def test_without_a_named_or_email_column_nothing_is_guessed():
    with pytest.raises(ValueError, match="none is named 'handle' or 'email'"):
        normalize_csv(b"who,notes\n@ann,hi\n@bob,")


def test_username_is_the_handle_column_of_our_own_export():
    body = b"username,full_name,contact\nnike,Nike,a@x.com\nbob,Bob,b@x.com"
    assert normalize_csv(body) == (b"handle\nnike\nbob", "handle")
    body = b"full_name,username,email\nNike,nike,a@x.com"
    assert normalize_csv(body) == (b"email\na@x.com", "email")  # a named column still wins


def test_values_are_read_as_csv():
    assert normalize_csv(b'handle,note\n"@ann","hi, there"\n,x\n"@bob",y') == (b"handle\n@ann\n@bob", "handle")


# ─── One column ────────────────────────────────────────────────────────

@pytest.mark.parametrize("header, kind", [(b"email", "email"), (b"Emails", "email"), (b'"handle"', "handle"),
                                          (b"HANDLES", "handle")])
def test_a_named_single_column_keeps_its_type(header, kind):
    assert normalize_csv(header + b"\n@ann") == (kind.encode() + b"\n@ann", kind)


def test_an_unnamed_first_line_is_replaced_by_the_header():
    assert normalize_csv(b"username\n@ann\n@bob") == (b"handle\n@ann\n@bob", "handle")


def test_type_follows_the_first_five_values():
    assert normalize_csv(b"list\n@a\n@b\nc@x.com\nd@x.com\ne@x.com\n@f\n@g")[1] == "email"


def test_quote_only_values_are_skipped():
    assert normalize_csv(b"list\n''\n\"\"\na@x.com") == (b"email\na@x.com", "email")


def test_no_values_to_guess_from_is_an_error():
    with pytest.raises(ValueError, match="at least one data row"):
        normalize_csv(b"list\n\"\"\n''")


# ─── Helpers ───────────────────────────────────────────────────────────

def test_mostly_emails_needs_more_than_half():
    assert mostly_emails(["a@x.com", "b@x.com", "@c"])
    assert not mostly_emails(["a@x.com", "@c"])
    assert not mostly_emails(["user@localhost"])
    assert not mostly_emails(["@john.doe", "tiktok.com/@jane.doe"])
    assert not mostly_emails([])


@pytest.mark.parametrize("text, rows", [
    ("", 0),
    ("email", 0),
    ("email\na@x.com\n\n  \nb@x.com\n", 2),
    ("email\r\na@x.com\r\nb@x.com\r\n", 2),
])
def test_count_csv_rows(text, rows):
    assert count_csv_rows(text) == rows


# ─── Callers ───────────────────────────────────────────────────────────

class _Upload(upload_server.UploadHandler):
    """The upload handler without a socket: request body in, JSON reply captured."""

    def __init__(self, body: bytes):
        self.headers = {"Content-Length": str(len(body)), "X-Filename": "list.csv"}
        self.rfile = io.BytesIO(body)

    def _send_json(self, code, data):
        self.reply = (code, data)


def test_upload_page_takes_the_first_line_as_the_header(tmp_path, monkeypatch):
    monkeypatch.setattr(upload_server, "IMPORTS_DIR", str(tmp_path))
    handler = _Upload(b"username\nann\nbob\n")
    handler._handle_upload()
    code, reply = handler.reply
    assert (code, reply["rows"], reply["detected_type"]) == (200, 2, "handle")
    assert (tmp_path / "list.csv").read_bytes() == b"handle\nann\nbob"
