"""Where the stray prints of libraries go while a server's stdout carries the MCP connection: to
the log (stderr), and nowhere if the log cannot be written. A client may stop reading a server's
stderr or close it; a library's debug print must not then fail the work it is part of (gerbonara
prints from inside the expansion of some Gerber pads, which were lost when that print failed)."""

from __future__ import annotations

import contextlib
import io
import sys


class _ToLog(io.TextIOBase):
    def writable(self) -> bool:
        return True

    def write(self, s: str) -> int:
        try:
            sys.stderr.write(s)
        except (OSError, ValueError, AttributeError):  # closed, broken or absent log
            pass
        return len(s)

    def flush(self) -> None:
        try:
            sys.stderr.flush()
        except (OSError, ValueError, AttributeError):
            pass


def stray_output() -> contextlib.AbstractContextManager:
    """Send what is printed to stdout meanwhile to the log, never failing."""
    return contextlib.redirect_stdout(_ToLog())
