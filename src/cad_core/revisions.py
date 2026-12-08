"""Reading the version history cad-hand keeps next to each drawing it writes. cad-eye reads it
(to show and compare earlier revisions) without cad-hand installed; cad-hand's history.py adds
the writing.

    plan.dxf
    .cad-hand/plan.dxf/
        log.jsonl        one line per revision, only ever appended
        r0000.dxf        the file as cad-hand first found it (r0000.dwg when it started from a DWG)
        r0001.dxf.gz     each later revision, whole, gzip-compressed
        lock             locked (by the operating system) while a write is under way

The format is described in cad-hand-mcp's docs/history-format.md.
"""

from __future__ import annotations

import gzip
import hashlib
import json
from pathlib import Path

FORMAT = 1  # the newest history format this code reads (and cad-hand writes)
FOLDER = ".cad-hand"


class HistoryError(Exception):
    pass


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def of(path: str | Path) -> Revisions:
    """The history a path belongs to: its own, or for a DWG that of the DXF of the same name
    (cad-hand writes a DWG's edits there; the DWG itself is revision 0)."""
    p = Path(path).expanduser().resolve()
    return Revisions(p.with_suffix(".dxf") if p.suffix.lower() == ".dwg" else p)


def row(entry: dict) -> dict:
    """A revision as a listing shows it: number, kind, time, message and how much changed."""
    out = {k: entry[k] for k in ("rev", "kind", "time", "message", "restored", "source") if k in entry}
    ch = entry.get("changes") or {}
    if ch:
        out |= {"added": ch.get("added_count"), "removed": ch.get("removed_count"), "changed": ch.get("changed_count")}
    return out


class Revisions:
    """The history of one drawing (the file cad-hand writes, always a .dxf), read only."""

    def __init__(self, drawing: Path):
        self.drawing = Path(drawing).resolve()
        self.folder = self.drawing.parent / FOLDER / self.drawing.name
        self.log = self.folder / "log.jsonl"

    def exists(self) -> bool:
        return self.log.is_file()

    def revisions(self) -> list[dict]:
        if not self.log.is_file():
            return []
        out = []
        for n, line in enumerate(self.log.read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                raise HistoryError(f"{self.log}: line {n} is not a revision") from None
            if not isinstance(entry, dict) or not isinstance(entry.get("rev"), int):
                raise HistoryError(f"{self.log}: line {n} is not a revision")
            fmt = entry.get("format", 1)
            if not isinstance(fmt, int) or fmt > FORMAT:
                raise HistoryError(f"the history of {self.drawing.name} was written by a newer cad-hand (history "
                                   f"format {fmt}; this reads format {FORMAT} and earlier): update to read it")
            out.append(entry)
        return out

    def head(self) -> dict | None:
        revs = self.revisions()
        return revs[-1] if revs else None

    def entry(self, rev: int) -> dict:
        found = next((r for r in self.revisions() if r["rev"] == rev), None)
        if found is None:
            raise HistoryError(f"{self.drawing.name} has no revision {rev}")
        return found

    def read(self, rev: int) -> bytes:
        entry = self.entry(rev)
        name = entry.get("file")
        if not isinstance(name, str) or not name or Path(name).name != name or name in (".", ".."):
            raise HistoryError(f"revision {rev} of {self.drawing.name} names no file of its history folder")
        path = self.folder / name
        data = path.read_bytes()
        if path.suffix == ".gz":
            data = gzip.decompress(data)
        if sha256(data) != entry["sha256"]:
            raise HistoryError(f"revision {rev} of {self.drawing.name} ({entry['file']}) does not match its "
                               "checksum; the history folder was changed")
        return data

    def current(self) -> bytes | None:
        return self.drawing.read_bytes() if self.drawing.is_file() else None
