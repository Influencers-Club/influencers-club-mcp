"""
Handle/email detection for batch enrichment input.
Shared by the upload page and create_batch_enrichment (inline values, file path, file URL).
"""

import csv
import io
import re

VALID_HEADERS = ("email", "handle", "emails", "handles")
MAX_ROWS = 10_000  # the batch API refuses more
TOO_MANY_ROWS = f"The file has more than {MAX_ROWS:,} rows, the most one batch takes. Split it into several files."
ONE_VALUE = "Row {row} holds more than one value. Put one handle or email per row and try again."


def _clean(value: str) -> str:
    return value.strip().replace('"', "").replace("'", "")


def _is_email(value: str) -> bool:
    """Text before the @ and no slash, so @john.doe and tiktok.com/@john.doe stay handles."""
    return bool(re.fullmatch(r"[^@\s/]+@[^@\s/]+\.[^@\s/]+", value))


def mostly_emails(values: list[str]) -> bool:
    """True when more than half of the values look like email addresses."""
    return sum(1 for v in values if _is_email(v)) > len(values) / 2


def count_csv_rows(text: str) -> int:
    """Count data rows in CSV text (excluding header)."""
    lines = [line for line in text.strip().split("\n") if line.strip()]
    return max(0, len(lines) - 1)


def _read_rows(text: str) -> list[tuple[int, list[str]]]:
    """The non-blank rows of CSV text, each with the line it starts on.

    The delimiter is the one the first line uses most: Excel saves CSV with semicolons in many
    locales, and .tsv files use tabs. Raises ValueError for a row that is not valid CSV, such as
    a quote that never closes, and for more rows than one batch takes.
    """
    # The first line with anything on it, as it is: a .tsv can start with a tab (an unnamed first column).
    first = next((m[0] for m in re.finditer(r"[^\r\n]+", text) if m[0].strip()), "")
    delimiter = max(",;\t", key=re.sub(r'"[^"]*"', "", first).count)  # a comma on a tie, and for a single column
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)  # any line ending
    rows, line = [], 1
    try:
        for row in reader:
            if any(cell.strip() for cell in row):
                rows.append((line, row))
                if len(rows) > MAX_ROWS + 1:  # stops reading a huge file early
                    raise ValueError(TOO_MANY_ROWS)
            line = reader.line_num + 1
    except csv.Error as e:  # strict, so a stray quote fails here instead of swallowing the rows after it
        raise ValueError(f"Row {line} can't be read as CSV ({e}). Check it for a stray quote.") from None
    return rows


def _pick_column(rows: list[tuple[int, list[str]]]) -> tuple[str, list[tuple[int, str]]]:
    """The handle/email column of parsed rows: ("email" or "handle", [(row, value), ...]).

    With several columns, the first one named email(s)/handle(s) (or username, the handle
    column of our own discovery export) is kept; failing that, the column whose first five
    values are mostly emails (the one with the most wins). With neither, it raises ValueError
    rather than guess: enriching the wrong column bills the user for nothing.

    A single column named email(s)/handle(s) keeps that type; any other gets it from its first
    five values. The first row is the header, unless a single column starts with a value: an
    email, an @handle or a link.
    """
    header = [_clean(cell).lower() for cell in rows[0][1]]
    data = rows[1:]
    col = next((i for i, name in enumerate(header) if name in VALID_HEADERS), None)
    if col is not None:
        detected_type = "email" if header[col].startswith("email") else "handle"
    elif len(header) == 1:
        col, first = 0, rows[0][1][0].strip()
        if _is_email(first) or first.startswith("@") or "/" in first:
            data = rows  # no header: the first row is a value too
        sample = [v for _, row in data[:5] if (v := _clean(row[0]))]
        detected_type = "email" if mostly_emails(sample) else "handle"
    elif "username" in header:
        col, detected_type = header.index("username"), "handle"
    else:
        detected_type, best = "email", 0
        for i in range(len(header)):
            sample = [v for _, row in data[:5] if i < len(row) and (v := _clean(row[i]))]
            count = sum(map(_is_email, sample))
            if count > len(sample) / 2 and count > best:
                col, best = i, count
        if col is None:
            raise ValueError(
                "The file has several columns but none is named 'handle' or 'email', and none "
                "holds emails. Name the column with the handles 'handle' (or the one with "
                "emails 'email') and try again."
            )

    if len(header) == 1:  # a second cell means a row holds several values, e.g. a@x.com, b@x.com
        for line, row in data:
            if any(cell.strip() for cell in row[1:]):
                raise ValueError(ONE_VALUE.format(row=line))
    values = [(line, row[col].strip()) for line, row in data if col < len(row) and _clean(row[col])]
    if not values and len(header) > 1:
        raise ValueError(f"The '{rows[0][1][col].strip()}' column is empty. Remove it, or name the "
                         "column to enrich 'handle' or 'email', and try again.")
    return detected_type, values


def normalize_csv(body: bytes) -> tuple[bytes, str]:
    """Batch input bytes as one column under an 'email' or 'handle' header.

    Returns (csv bytes, "email" or "handle"). Raises ValueError, with a message for the user,
    for text that is not UTF-8 or not valid CSV, no values, more rows than one batch takes, or
    a value that is not one handle or email (several in one cell, or a spreadsheet formula).
    """
    try:
        text = body.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError("The file is not valid UTF-8 text. Save it as CSV (UTF-8).") from None
    rows = _read_rows(text)
    detected_type, values = _pick_column(rows) if rows else ("handle", [])
    if not values:
        raise ValueError("The CSV needs a header and at least one data row.")
    if len(values) > MAX_ROWS:
        raise ValueError(TOO_MANY_ROWS)
    for row, value in values:
        # Results echo each value back, so a formula would run when the user opens them in a spreadsheet.
        # A leading @ stays allowed: handles start with it, and @SUM(...) has a bracket.
        if _clean(value).startswith(("=", "+", "-")) or "(" in value:
            raise ValueError(
                f"Row {row} looks like a spreadsheet formula (it starts with =, + or -, or holds a "
                "bracket). Handles and emails never do. Remove it and try again."
            )
        if any(c in value for c in ',;"\t\r\n'):  # would break the one-column file the API reads
            raise ValueError(ONE_VALUE.format(row=row))
    return "\n".join([detected_type] + [v for _, v in values]).encode("utf-8"), detected_type
