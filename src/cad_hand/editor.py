"""cad-hand's editor: one drawing at a time, edited with CADCraft's commands in a CADCraft
session, and written to disk only by commit.

A commit saves CADCraft's state after the edits (theirs) next to its save from before them
(base), splices the difference into the drawing file (splice.py), runs the checks (checks.py),
and only when they pass writes the drawing and records the revision in its history
(history.py). A drawing cad-hand cannot splice into (a DWG, a version CADCraft saves as
another, a new drawing) is written whole as CADCraft saves it: from a DWG and for a new
drawing that is the only way, for another version only when asked (upgrade).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from cad_core import guard, paths
from cad_core.cadcraft import CadCraft, CadCraftError, old_dwg
from cad_core.oslock import try_lock, unlock

from . import __version__, checks, history, splice
from .history import History, HistoryError, sha256

KEEP = 2000  # entries of each change list a revision keeps (the counts are always whole)
INFO_LIST = 200  # names a drawing summary lists of each kind (layers, blocks...)


class EditError(Exception):
    pass


def _work_folder() -> tuple[Path, int]:
    """A folder in the cache for this editor's saves: the first one no running editor holds.
    Its files are overwritten, so the cache keeps one folder per editor running at once."""
    root = paths.cache_dir() / "cad-hand"
    for n in range(256):
        folder = root / f"work{n}"
        folder.mkdir(parents=True, exist_ok=True)
        fd = os.open(folder / "in-use", os.O_RDWR | os.O_CREAT)
        if try_lock(fd):
            return folder, fd
        os.close(fd)
    raise EditError("256 cad-hand editors are running already")


class Editor:
    def __init__(self, engine: CadCraft | None = None):
        self.cc = engine or CadCraft()
        self.cc.on_restart = self._engine_restarted
        self.work, self._work_fd = _work_folder()
        self.notice: str | None = None  # told with the next answer (the engine restarted...)
        self.drawing: Path | None = None  # the .dxf cad-hand writes
        self.opened: Path | None = None  # the file CADCraft read: the drawing, or the DWG it is made from
        self.metric = False  # a new drawing's units
        self.history: History | None = None
        self.made_on: str | None = None  # sha256 of the drawing when opened (None: not written yet)
        self.whole: str | None = None  # why the drawing can only be written whole, if so
        self.upgrade_needed = False  # whole because CADCraft saves another version than the file's
        self.dwg_left_out: list[str] = []  # what CADCraft says it left out reading the DWG opened
        self.commands: list[list[Any]] = []
        self._aliases: dict[str, str] | None = None

    # ---- the drawing -----------------------------------------------------------------------
    def open(self, path: str | Path) -> dict:
        """Open a DXF or DWG to edit. A DWG is written as the DXF of the same name."""
        self._no_pending("open another drawing")
        p = Path(path).expanduser().resolve()
        if p.suffix.lower() not in (".dxf", ".dwg"):
            raise EditError("cad-hand edits DXF and DWG drawings")
        target = p.with_suffix(".dxf") if p.suffix.lower() == ".dwg" else p
        hist = History(target)
        if p != target and not hist.exists() and target.exists():
            raise EditError(f"{target.name} exists already: open it instead (cad-hand writes a DWG as the DXF "
                            "of the same name, and does not overwrite one it did not write)")
        source = target if (p == target or hist.exists()) else p
        if not source.is_file():
            raise EditError(f"{source} not found")
        too_old = old_dwg(source) if source.suffix.lower() == ".dwg" else None
        if too_old:
            raise EditError(too_old)
        opened = self._engine_open(source)
        self.drawing, self.opened, self.history = target, source, hist
        self.made_on = sha256(target.read_bytes()) if target.exists() else None
        self.whole, self.upgrade_needed = None, False
        self.dwg_left_out = ([w for w in opened.get("warnings", []) if "left out" in w]
                             if source.suffix.lower() == ".dwg" else [])
        self._save_base()
        self._how_written(source)
        return self.status()

    def new(self, path: str | Path, metric: bool = False) -> dict:
        """Start a new drawing, to be written to path (a .dxf that does not exist yet)."""
        self._no_pending("start a new drawing")
        p = Path(path).expanduser().resolve()
        if p.suffix.lower() != ".dxf":
            raise EditError("a new drawing is written as a .dxf")
        if p.exists() or History(p).exists():
            raise EditError(f"{p.name} exists already: open it, or choose another name")
        if not p.parent.is_dir():
            raise EditError(f"{p.parent} is not a folder")
        self.metric = metric
        self._engine_new()
        self.drawing, self.opened, self.history = p, None, History(p)
        self.made_on, self.whole, self.upgrade_needed = None, "a new drawing: written whole", False
        self._save_base()
        return self.status()

    def status(self) -> dict:
        self._need_drawing()
        head = self.history.head()
        out = {"drawing": str(self.drawing), "opened": str(self.opened) if self.opened else None,
               "revision": head["rev"] if head else None, "revisions": len(self.history.revisions()),
               "pending_commands": len(self.commands), "last_commands": self.commands[-10:],
               "written_whole": self.whole, "needs_upgrade": self.upgrade_needed}
        if self.dwg_left_out:
            out["left_out_of_dwg"] = self.dwg_left_out  # the DXF written from it will not have these
        return self.told(out)

    def info(self) -> dict:
        """The drawing in the session as it is now: counts, extents, layers, blocks, layouts,
        styles, the current layer and space, the selection and the last undo steps."""
        self._need_drawing()
        d = self.cc.call("inspect_drawing", {}).json() or {}
        out: dict[str, Any] = {k: d.get(k) for k in ("entityCount", "counts", "extents", "space", "currentLayer",
                                                     "layouts", "selection", "readNotes", "skipped") if d.get(k)}
        for k in ("layers", "blocks", "textStyles", "dimStyles", "linetypes"):
            items = d.get(k) or []
            out[k] = items[:INFO_LIST]
            if len(items) > INFO_LIST:
                out[f"{k}_count"] = len(items)
        if d.get("undo"):
            out["undo"] = d["undo"][:10]
        return {"session": self.status(), "drawing": out}

    def find_commands(self, text: str, limit: int = 25) -> dict:
        """CADCraft's commands whose id, label or alias contains text, with their parameters;
        those cad-hand does not run are left out."""
        rows = self.cc.call("list_commands", {"filter": text} if text else {}).json() or []
        out, refused = [], 0
        for c in rows:
            if not c.get("enabled", True):
                continue
            if guard.file_access(c["id"], c["id"].lower(), {}):
                refused += 1
                continue
            out.append({k: c[k] for k in ("id", "label", "aliases", "params") if c.get(k)})
        res: dict[str, Any] = {"found": len(out), "commands": out[:limit]}
        if refused:
            res["not_run_here"] = (f"{refused} more that open, read or write files (cad-hand writes only with "
                                   "commit and opens drawings with open_drawing)")
        return res

    def look(self, window: list[list[float]] | None = None, width: int | None = None,
             height: int | None = None, background: str | None = None) -> bytes:
        """CADCraft's picture of the drawing in the session, pending edits included."""
        self._need_drawing()
        args: dict[str, Any] = {}
        if window:
            args["window"] = window
        if width:
            args["width"] = width
        if height:
            args["height"] = height
        if background:
            args["background"] = background
        res = self.cc.call("render", args)
        if not res.images:
            raise EditError("CADCraft drew no picture: " + " ".join(res.texts))
        return res.images[0]

    # ---- editing ---------------------------------------------------------------------------
    def run(self, command: str, params: dict | None = None) -> Any:
        """Run a CADCraft command on the drawing in the session. Nothing reaches the file
        before commit."""
        self._need_drawing()
        params = params or {}
        cid = self._command_id(command)
        why = guard.file_access(command, cid, params)
        if why:
            raise EditError(f"{why} cad-hand writes the drawing only with commit, and opens drawings with "
                            "open_drawing.")
        result = self.cc.execute(command, params)
        self.commands.append([command, params])
        return result

    def query(self, tool: str, params: dict | None = None) -> Any:
        """CADCraft's read-only tools: query_entities, inspect_drawing, find_text, list_commands."""
        if tool not in ("query_entities", "inspect_drawing", "find_text", "list_commands"):
            raise EditError(f"{tool} is not a read-only CADCraft tool")
        self._need_drawing()
        return self.cc.call(tool, params or {}).json()

    def preview(self) -> dict:
        """What a commit would write now, without the checks and without writing."""
        self._need_drawing()
        theirs = self._save("theirs.dxf")
        original = self._base if self.whole else self.drawing
        if not self.whole:
            self._same_on_disk()
        try:
            _data, rep = splice.splice(original.read_bytes(), self._base.read_bytes(), theirs.read_bytes())
        except splice.SpliceError as e:
            return {"would_write": False, "why": str(e)}
        return {"would_write": True, "written_whole": self.whole,
                **({"left_out_of_dwg": self.dwg_left_out} if self.dwg_left_out else {}), **_changes(rep, 50)}

    def discard(self) -> dict:
        """Drop the edits made since the last commit (or since open)."""
        self._need_drawing()
        if self.opened is None:
            self._engine_new()
        else:
            self._engine_open(self.opened)
        dropped, self.commands = len(self.commands), []
        return {"discarded_commands": dropped, **self.status()}

    def commit(self, message: str, upgrade: bool = False) -> dict:
        """Write the edits to the drawing and record them as a revision, if every check passes."""
        self._need_drawing()
        if not self.commands:
            raise EditError("nothing to commit: no command changed the drawing since it was opened or committed")
        if self.upgrade_needed and not upgrade:
            raise EditError(f"{self.whole}. Commit with upgrade=true to write it so; revision 0 keeps the file as "
                            "it was.")
        if not self.whole:
            self._same_on_disk()
        theirs = self._save("theirs.dxf")
        result = self.work / "result.dxf"
        original = self._base if self.whole else self.drawing
        out = checks.write(self.cc, original, self._base, theirs, result)
        if out.report is not None and not (out.report.added or out.report.removed or out.report.changed):
            self.commands = []
            raise EditError("the commands run since the drawing was opened or last committed changed nothing in it: "
                            "nothing to commit")
        if not out.ok:
            raise EditError(f"not written, the edits are still pending (discard drops them): {out.why()}")
        hist = self.history
        if not hist.exists():
            if self.opened is None:
                hist.start_new()
            else:
                hist.start(self.opened)
        lost = _left_out(self.opened, self._base) if self.whole and self.opened is not None else None
        fields = {"message": message, "commands": self.commands, "changes": _changes(out.report, KEEP),
                  "checks": {"untouched": "ok",
                             "view": "ok" if not out.second_pass else
                             f"ok on a second pass, {len(out.second_pass)} records written as CADCraft saves them",
                             "declared": f"ok ({out.diff_entities} entities changed, as declared)",
                             **({"draw_order": "ok"} if out.order_checked else {})},
                  "notes": out.report.notes[:200],
                  "engine": {"cad-hand": __version__, "cadcraft": paths.locked_version("cadcraft")}}
        dwg_lost = self.dwg_left_out if self.whole else []
        if self.whole:
            fields["written_whole"] = self.whole
            if lost:
                fields["left_out"] = lost
            if dwg_lost:
                fields["left_out_of_dwg"] = dwg_lost
        try:
            entry = hist.commit(out.data, fields, made_on=self.made_on)
        except HistoryError as e:
            raise EditError(str(e)) from None
        # go on from the file as written, as CADCraft reads it
        self._engine_open(self.drawing)
        self.opened, self.made_on, self.whole, self.upgrade_needed = self.drawing, entry["sha256"], None, False
        self.dwg_left_out = []
        self.commands = []
        self._save_base()
        return {"revision": entry["rev"], "drawing": str(self.drawing), **_changes(out.report, 50),
                "notes": out.report.notes[:20], **({"left_out": lost} if lost else {}),
                **({"left_out_of_dwg": dwg_lost} if dwg_lost else {}),
                "seconds": {k: round(v, 2) for k, v in out.seconds.items()}}

    # ---- history ---------------------------------------------------------------------------
    def log(self, limit: int = 50, path: str | Path | None = None) -> list[dict]:
        """The last revisions of the drawing being edited, or of the drawing at path."""
        if path is not None:
            hist = history.of(path)
        else:
            self._need_drawing()
            hist = self.history
        return [history.row(r) for r in hist.revisions()[-limit:]]

    def restore(self, rev: int, message: str = "") -> dict:
        self._need_drawing()
        self._no_pending("restore a revision")
        try:
            entry = self.history.restore(rev, message)
        except HistoryError as e:
            raise EditError(str(e)) from None
        self._engine_open(self.drawing)
        self.opened, self.made_on = self.drawing, entry["sha256"]
        self._save_base()
        self._how_written(self.drawing)  # an earlier revision may be a version only written whole
        out: dict[str, Any] = {"revision": entry["rev"], "restored": rev}
        if self.whole:
            out |= {"written_whole": self.whole, "needs_upgrade": self.upgrade_needed}
        return out

    def close(self) -> None:
        self.cc.close()
        if self._work_fd is not None:
            try:
                unlock(self._work_fd)
            except OSError:
                pass
            os.close(self._work_fd)
            self._work_fd = None

    # ---- inside ----------------------------------------------------------------------------
    @property
    def _base(self) -> Path:
        return self.work / "base.dxf"

    def _save(self, name: str) -> Path:
        path = self.work / name
        self.cc.call("save", {"path": str(path)})
        return path

    def _save_base(self) -> None:
        self._save("base.dxf")
        self.commands = []

    def _engine_open(self, path: Path) -> dict:
        opened = self.cc.call("open", {"path": str(path)}).json() or {}
        opened = opened if isinstance(opened, dict) else {}
        self._close_others(opened)
        return opened

    def _engine_new(self) -> None:
        opened = self.cc.call("new_drawing", {"metric": self.metric}).json() or {}
        self._close_others(opened)

    def _engine_restarted(self) -> None:
        """CADCraft stopped or hung and runs again, empty: bring back the drawing and run the
        commands since the last commit again."""
        if self.drawing is None:
            return
        if self.opened is None:
            self._engine_new()
        else:
            self._engine_open(self.opened)
        commands, self.commands = self.commands, []
        self._save("base.dxf")
        for i, (command, params) in enumerate(commands):
            try:
                self.cc.execute(command, params)
            except CadCraftError as e:
                self.notice = (f"CADCraft stopped and was started again. The drawing was read again and "
                               f"{i} of the {len(commands)} commands since the last commit ran again; "
                               f"'{command}' failed this time ({e}), so it and the ones after it were dropped.")
                return
            self.commands.append([command, params])
        if commands:
            self.notice = (f"CADCraft stopped and was started again. The drawing was read again and the "
                           f"{len(commands)} commands since the last commit ran again.")

    def told(self, out: dict) -> dict:
        if self.notice:
            out["notice"], self.notice = self.notice, None
        return out

    def _close_others(self, opened: dict) -> None:
        """CADCraft keeps every drawing it opened, the new one last: close the others, and keep
        autosave off (nothing reaches a file but through commit)."""
        for _ in range(int((opened if isinstance(opened, dict) else {}).get("index") or 1) - 1):
            self.cc.execute("close", {"index": 1})
        self.cc.execute("setvar", {"name": "SAVETIME", "value": 0})

    def _command_id(self, command: str) -> str:
        if self._aliases is None:
            self._aliases = guard.aliases(self.cc.call("list_commands", {}).json() or [])
        name = command.strip().lower()
        return self._aliases.get(name) or self._aliases.get(name.lstrip("-_.")) or name

    def _need_drawing(self) -> None:
        if self.drawing is None:
            raise EditError("no drawing: open one with open_drawing, or start one with new_drawing")

    def _no_pending(self, what: str) -> None:
        if self.commands:
            n = len(self.commands)
            raise EditError(f"{n} command{' is' if n == 1 else 's are'} not committed: commit or discard "
                            f"{'it' if n == 1 else 'them'} before you {what}")

    def _how_written(self, source: Path) -> None:
        """Whether the next commit can splice into the drawing, or must write it whole, and
        why. source is the file CADCraft read (the drawing, or the DWG it is made from); its
        save of it (base) must be made first."""
        self.whole, self.upgrade_needed = None, False
        if source.suffix.lower() == ".dwg":
            self.whole = f"made from {source.name}: written whole, as CADCraft saves it"
            return
        try:
            version = splice.Dxf(source.read_bytes(), source.name).version
        except splice.SpliceError as e:
            self.whole, self.upgrade_needed = f"{e}: can only be written whole", True
            return
        saved = splice.Dxf(self._base.read_bytes()).version
        if version != saved:
            self.whole = f"the file is {version} and CADCraft saves it as {saved}: written whole as {saved}"
            self.upgrade_needed = True

    def _same_on_disk(self) -> None:
        now = self.drawing.read_bytes() if self.drawing.exists() else None
        if (sha256(now) if now is not None else None) != self.made_on:
            raise EditError(f"{self.drawing.name} changed on disk since it was opened (saved in another program?): "
                            "discard the edits and open it again")


def _changes(rep: splice.Report, keep: int) -> dict:
    out: dict[str, Any] = {}
    for name in ("added", "removed", "changed"):
        items = getattr(rep, name)
        out[f"{name}_count"] = len(items)
        out[name] = [["HEADER", ""] if k == "SEC:HEADER" else [t, h] for k, t, h in items[:keep]]
    return out


def _left_out(original: Path, base: Path) -> dict | None:
    """Kinds of records of the original that CADCraft's save does not have (a whole write)."""
    if original.suffix.lower() != ".dxf":
        return None
    try:
        od, bd = splice.Dxf(original.read_bytes()), splice.Dxf(base.read_bytes())
    except splice.SpliceError:
        return None
    # a file before 2000 has no layouts, so its paper space is keyed by name; saved as 2000 it
    # has one and is keyed by that layout: the same block, not one left out
    sheets = any(k.startswith("BR:LAYOUT:") for k in bd.by_key)
    gone: dict[str, int] = {}
    for r in od.recs:
        if r.key in bd.by_key or r.type in ("SECTION", "ENDSEC", "EOF"):
            continue
        if sheets and r.key in ("BR:*PAPER_SPACE", "BLK:*PAPER_SPACE", "EBLK:*PAPER_SPACE"):
            continue
        gone[r.type] = gone.get(r.type, 0) + 1
    return gone or None
