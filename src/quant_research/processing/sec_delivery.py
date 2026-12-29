"""Exact SEC delivery-only variation shared by source authentication and interpretation."""

import re

# SEC rotates the opaque delivery namespace; neither path changes nor this
# empty terminal tag authorize changes to any other retained source byte,
# including issuer comments following the closing HTML tag.
_TERMINAL_DELIVERY_SCRIPT = re.compile(
    rb'<script type="text/javascript"  src="/[A-Za-z0-9_-]+'
    rb'(?:/[A-Za-z0-9_-]+)*"></script>'
    rb"(?=(?i:</body>)[ \t\r\n]*"
    rb"(?:(?i:<body)[^<>\r\n]{0,1024}>[ \t\r\n]*"
    rb"(?i:<br[ \t]*/?>)?[ \t\r\n]*(?i:</body>)[ \t\r\n]*){0,8}"
    rb"(?i:</html>)[ \t\r\n]*"
    rb"(?:<!--(?:[^-]|-(?!->))*+-->[ \t\r\n]*)*"
    rb"(?:</TEXT>[ \t\r\n]*</DOCUMENT>[ \t\r\n]*)?\Z)"
)


def primary_document_content(body: bytes, form: str, filename: str) -> bytes:
    """Unwrap one declared primary without ignoring visible content around TEXT."""
    envelope = re.fullmatch(
        rb"\s*<DOCUMENT>\s*<TYPE>[ \t]*"
        + re.escape(form.encode())
        + rb"[ \t]*\r?\n<SEQUENCE>[ \t]*1[ \t]*\r?\n<FILENAME>[ \t]*"
        + re.escape(filename.encode())
        + rb"[ \t]*\r?\n(?:<DESCRIPTION>[^<>\r\n]*\r?\n)?<TEXT>[ \t]*\r?\n"
        + rb"(.*)</TEXT>\s*</DOCUMENT>\s*",
        body,
        re.S,
    )
    if envelope is None or re.search(rb"</?DOCUMENT\s*>", envelope[1], re.I):
        raise ValueError("primary document envelope differs")
    return envelope[1]
