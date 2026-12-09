"""Utility helpers."""

import sys


def utf8_stdio() -> None:
    """Write stdout/stderr as UTF-8 whatever the locale (cp949 on a Korean Windows PC).

    The harness prints emoji, Korean review text and engine output; with a pipe or file as stdout the
    locale codec raised UnicodeEncodeError on the first such print. A stream without reconfigure
    (a test's StringIO) is left alone.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure:
            reconfigure(encoding="utf-8", errors="replace")

def add(a: int, b: int) -> int:
    """Add two numbers."""
    return a + b

