"""Version history of the drawings cad-hand writes, kept next to each drawing.

    plan.dxf
    .cad-hand/plan.dxf/
        log.jsonl        one line per revision, only ever appended
        r0000.dxf        the file as cad-hand first found it (r0000.dwg when it started from a DWG)
        r0001.dxf.gz     each later revision, whole, gzip-compressed
        lock             locked (by the operating system) while a write is under way

A revision is one of:
- original: the bytes before cad-hand's first write (from the drawing, or from the DWG it was
  made from);
- commit: an edit cad-hand wrote, with the commands that made it, what it changed and what the
  checks found;
- outside: the drawing as found before a write when it no longer matched the last revision
  (someone saved it in another program); kept so that nothing is lost;
- restore: an earlier revision written back. History is never rewritten: a restore is a new
  revision.

The format is described in docs/history-format.md. Reading is in cad_core/revisions.py.
"""

from __future__ import annotations

import datetime as dt
import gzip
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path

from cad_core.oslock import try_lock, unlock
from cad_core.revisions import FOLDER, FORMAT, HistoryError, Revisions, row, sha256

__all__ = ["FOLDER", "FORMAT", "History", "HistoryError", "of", "row", "sha256"]

LOCK_WAIT_S = 10.0


def _now() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def _write_atomic(path: Path, data: bytes) -> None:
    """Write data to path so that path holds either the old bytes or all the new ones."""
    tmp = path.with_name(f".{path.name}.cad-hand-tmp")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def of(path: str | Path) -> History:
    """The history a path belongs to: its own, or for a DWG that of the DXF of the same name
    (cad-hand writes a DWG's edits there; the DWG itself is revision 0)."""
    p = Path(path).expanduser().resolve()
    return History(p.with_suffix(".dxf") if p.suffix.lower() == ".dwg" else p)


class History(Revisions):
    """The history of one drawing: the file cad-hand writes (always a .dxf). Reading is
    cad_core.revisions' (cad-eye reads the same folders); this adds the writing."""

    # ---- writing ---------------------------------------------------------------------------
    @contextmanager
    def lock(self):
        """Only one write at a time. The operating system holds the lock on a file next to the
        log and lets it go when the write ends, also when the process ends without finishing."""
        self.folder.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.folder / "lock", os.O_RDWR | os.O_CREAT)
        try:
            end = time.monotonic() + LOCK_WAIT_S
            while not try_lock(fd):
                if time.monotonic() > end:
                    raise HistoryError(f"{self.drawing.name} is being written by another cad-hand")
                time.sleep(0.1)
            try:
                os.ftruncate(fd, 0)
                os.write(fd, f"{os.getpid()} {_now()}\n".encode())
                yield
            finally:
                unlock(fd)
        finally:
            os.close(fd)

    def _append(self, fields: dict, data: bytes, store_as: str) -> dict:
        """Store data, then add its line to the log (a revision exists once its line does)."""
        revs = self.revisions()
        rev = revs[-1]["rev"] + 1 if revs else 0
        name = f"r{rev:04d}{store_as}"
        _write_atomic(self.folder / name, gzip.compress(data, 6) if name.endswith(".gz") else data)
        entry = {"format": FORMAT, "rev": rev, "parent": revs[-1]["rev"] if revs else None, "time": _now(),
                 **fields, "file": name, "sha256": sha256(data), "size": len(data)}
        with open(self.log, "a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n")
            f.flush()
            os.fsync(f.fileno())
        return entry

    def start(self, source: Path | None = None) -> dict:
        """Record the original (r0000): the drawing as it is, or the DWG it is made from. When
        the history has begun already, returns its last revision."""
        head = self.head()
        if head is not None:
            return head
        src = Path(source).resolve() if source else self.drawing
        if src != self.drawing and self.drawing.exists():
            raise HistoryError(f"{self.drawing.name} exists already and has no cad-hand history; "
                               f"open it instead of {src.name}")
        if not src.is_file():
            raise HistoryError(f"{src} not found")
        with self.lock():
            if self.head() is not None:
                return self.head()
            return self._append({"kind": "original", "source": src.name}, src.read_bytes(),
                                src.suffix.lower() or ".bin")

    def start_new(self) -> dict:
        """Begin the history of a drawing cad-hand creates: r0000 is empty."""
        head = self.head()
        if head is not None:
            return head
        if self.drawing.exists():
            raise HistoryError(f"{self.drawing.name} exists already")
        with self.lock():
            return self._append({"kind": "original", "source": None}, b"", ".dxf")

    def _outside(self) -> dict | None:
        head = self.head()
        data = self.current()
        if head is None or data is None or sha256(data) == head["sha256"]:
            return None
        return self._append({"kind": "outside", "message": "changed outside cad-hand"}, data, ".dxf.gz")

    def outside(self) -> dict | None:
        """If the drawing is not what the last revision holds (it was saved in another program),
        record it as it is now, so that a later write can be undone back to it."""
        with self.lock():
            return self._outside()

    def commit(self, data: bytes, fields: dict, made_on: str) -> dict:
        """Write data to the drawing and record it as a revision. made_on: the sha256 of the
        bytes the edit was made on; if the drawing is not those bytes any more (another program
        saved it meanwhile), nothing is written."""
        with self.lock():
            now = self.current()
            if (sha256(now) if now is not None else None) != made_on:
                raise HistoryError(f"{self.drawing.name} changed on disk while the edit was made; nothing "
                                   "was written (open it again and redo the edit)")
            self._outside()
            stored = self._append({"kind": "commit", **fields}, data, ".dxf.gz")
            _write_atomic(self.drawing, data)
            return stored

    def restore(self, rev: int, message: str = "") -> dict:
        """Write revision rev back to the drawing, as a new revision."""
        entry = self.entry(rev)
        if entry["kind"] == "original" and entry.get("source") is None:
            raise HistoryError(f"revision {rev} is the empty start of this new drawing")
        if entry["kind"] == "original" and entry.get("source") != self.drawing.name:
            raise HistoryError(f"revision {rev} is {entry.get('source')}, which this drawing was made from; "
                               "cad-hand writes DXF only")
        data = self.read(rev)
        with self.lock():
            self._outside()
            stored = self._append({"kind": "restore", "restored": rev,
                                   "message": message or f"back to r{rev:04d}"}, data, ".dxf.gz")
            _write_atomic(self.drawing, data)
            return stored
