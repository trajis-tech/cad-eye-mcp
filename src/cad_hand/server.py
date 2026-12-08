"""MCP tools: create and edit DXF drawings with CADCraft's commands, written only by checked
commits that keep every version."""

from __future__ import annotations

import functools
import json
import threading
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from cad_core import peers as peer_link
from cad_core.cadcraft import CadCraftError

from . import __version__
from .editor import EditError, Editor
from .history import HistoryError
from .splice import SpliceError

INSTRUCTIONS = """\
cad-hand creates and edits DXF drawings with CADCraft's AutoCAD-style commands, and keeps every
version it writes. Open a drawing with open_drawing (a DWG is written as the DXF of the same
name; the DWG itself is never changed) or start one with new_drawing.

Edit with run_command: CADCraft commands with JSON parameters, e.g. line {points:[[0,0],[10,0]]},
move {handles:["1F"], delta:[5,0]}, layer.new {name:"Walls", color:"red"}. find_commands gives
the ids and parameters. Entities are named by handle: get them from entities or find_text, or
from what a command returns. undo and redo are commands too. look shows the drawing as it is
now, pending edits included.

Nothing reaches the file until commit. commit writes only what the commands changed and keeps
every other byte of the file, and writes nothing unless three checks pass: the records the edit
left alone are unchanged, CADCraft reads the written file as the drawing it edited, and ezdxf
(which shares no code with CADCraft) finds no change beyond the declared ones. When a check fails
the edits stay pending: discard drops them. preview tells what a commit would write.

Each commit is a revision in the .cad-hand folder next to the drawing; revision 0 is the file as
cad-hand first found it. history lists them and restore brings one back as a new revision. If the
file was changed by another program since cad-hand wrote it, the next commit records that first.
To check an edit by eye, open the drawing in cad-eye and compare it with the revision before
(cad-eye's compare takes a revision number). Commit often, with a message that says what and why.

cad-hand works alone. When cad-eye runs too, the two find each other by themselves: open_drawing
says so (paired: the version and whether cad-eye shows this drawing), and each commit or restore
is told to cad-eye; its answer (cad_eye) says whether cad-eye is showing the drawing, and how to
see the change there."""

mcp = MCPServer(name="cad-hand", title="cad-hand CAD editor", version=__version__, instructions=INSTRUCTIONS)
_lock = threading.RLock()  # one tool at a time: the editor and its CADCraft session are not shared
_editor: Editor | None = None
peers: peer_link.Peers | None = None  # cad-eye, if it runs: start_peers() (tests leave it off)

READ = ToolAnnotations(readOnlyHint=True, idempotentHint=True, openWorldHint=False)
SESSION = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)
DROP = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False)
# a commit or restore writes the drawing file; the version before stays in its history
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)
Window = Annotated[list[list[float]] | None, Field(description="[[x0,y0],[x1,y1]] in drawing units")]
MAX_TEXT = 60_000  # characters of a command's result returned whole


def editor() -> Editor:
    global _editor
    if _editor is None:
        _editor = Editor()
    return _editor


def _describe() -> dict:
    """What this cad-hand is doing, for cad-eye (asked on the listener's thread: reads only)."""
    ed = _editor
    if ed is None or ed.drawing is None:
        return {"editing": None}
    return {"editing": str(ed.drawing), "pending_commands": len(ed.commands)}


def start_peers() -> None:
    """Join the rendezvous, so that a cad-eye running too finds this cad-hand."""
    global peers
    if peer_link.enabled():
        peers = peer_link.Peers("cad-hand", __version__, describe=_describe).start()


def _paired(drawing: Any = None) -> dict | None:
    """cad-eye, if it runs: its version, the handshake, and what it shows."""
    if peers is None:
        return None
    try:
        out = peers.summary()
        if out and out.get("connected"):
            best = peers.best()
            about = (peers.ask_status(best) if best is not None else None) or {}
            if "showing" in about:
                out["showing"] = about["showing"]
                if drawing is not None:
                    out["shows_this_drawing"] = peer_link.same_file(about["showing"], drawing)
        return out
    except Exception as e:  # noqa: BLE001 - the pairing never fails a tool
        return {"with": "cad-eye", "connected": False, "note": f"{type(e).__name__}: {e}"}


def _tell_eye(ed: Editor, rev: int) -> dict | None:
    """Tell each cad-eye running that revision rev of the drawing was written, and sum up what
    they answered. Never fails the commit: it is written already."""
    if peers is None:
        return None
    try:
        entry = ed.history.entry(rev)
        acks = peers.tell("committed", {"drawing": str(ed.drawing), "rev": rev, "kind": entry.get("kind"),
                                        "parent": entry.get("parent"), "message": entry.get("message"),
                                        "sha256": entry.get("sha256")})
    except Exception as e:  # noqa: BLE001
        return {"note": f"cad-eye was not told ({type(e).__name__}: {e})"}
    if not acks:
        return None
    showing = [a for a in acks if a.get("showing")]
    out: dict[str, Any] = {"told": len(acks), "showing_this_drawing": bool(showing)}
    if showing:
        parent = entry.get("parent")
        out["hint"] = (f"cad-eye shows this drawing: open_drawing there again to see revision {rev}"
                       + (f", then compare(revision={parent}) shows what it changed" if parent is not None else ""))
    notes = [a["note"] for a in acks if a.get("note")]
    if notes:
        out["notes"] = notes
    return out


def _guard(fn):
    """One tool at a time, and failures reported with their message (the SDK would hide other
    exceptions as internal errors)."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _lock:
            try:
                return fn(*args, **kwargs)
            except (EditError, HistoryError, SpliceError, CadCraftError, ValueError, FileNotFoundError, KeyError) as e:
                raise ToolError(str(e)) from None
            except ToolError:
                raise
            except Exception as e:  # noqa: BLE001
                raise ToolError(f"{type(e).__name__}: {e}") from None

    return wrapper


def _json(out: Any) -> str:
    if isinstance(out, dict) and _editor is not None:
        out = _editor.told(out)
    text = json.dumps(out, ensure_ascii=False, indent=1, default=str)
    if len(text) > MAX_TEXT:
        text = text[:MAX_TEXT] + f"\n... ({len(text) - MAX_TEXT} more characters left out: ask for less, e.g. with limit)"
    return text


@mcp.tool(annotations=SESSION, structured_output=False)
@_guard
def open_drawing(
    path: Annotated[str, Field(description="Absolute path of a .dxf, or of a .dwg (written as the .dxf of the "
                                           "same name)")],
) -> str:
    """Open a drawing to edit. Replaces the drawing open before, which must have no pending
    edits (commit or discard them first)."""
    ed = editor()
    out = ed.open(path)
    out["drawing_info"] = ed.info()["drawing"]
    paired = _paired(ed.drawing)
    if paired:
        out["paired"] = paired
    return _json(out)


@mcp.tool(annotations=SESSION, structured_output=False)
@_guard
def new_drawing(
    path: Annotated[str, Field(description="Absolute path of the .dxf to write on the first commit; it must "
                                           "not exist yet")],
    metric: Annotated[bool, Field(description="Millimetres (metric template) instead of inches")] = False,
) -> str:
    """Start a new, empty drawing. It is written to path on the first commit."""
    out = editor().new(path, metric)
    paired = _paired()
    if paired:
        out["paired"] = paired
    return _json(out)


@mcp.tool(annotations=READ, structured_output=False)
@_guard
def drawing_info() -> str:
    """The drawing being edited, pending edits included: entity counts, extents, layers, blocks,
    layouts, styles, current layer and space, selection, last undo steps; and the session: file,
    revision, pending commands, how it will be written."""
    return _json(editor().info())


@mcp.tool(annotations=READ, structured_output=False)
@_guard
def find_commands(
    text: Annotated[str, Field(description="Part of a command id, label or alias, e.g. 'fillet', 'dim', "
                                           "'layer', 'text'")],
    limit: int = 25,
) -> str:
    """Find CADCraft commands to run with run_command: id, label, aliases and their JSON
    parameters."""
    return _json(editor().find_commands(text, limit))


@mcp.tool(annotations=SESSION, structured_output=False)
@_guard
def run_command(
    command: Annotated[str, Field(description="CADCraft command id, e.g. line, circle, move, copy, erase, "
                                              "layer.new, text, dimlinear, hatch, block, insert, undo")],
    params: Annotated[dict | None, Field(description="The command's JSON parameters (see find_commands)")] = None,
) -> str:
    """Run a CADCraft command on the drawing. The edit is pending until commit; commands that
    open, read or write files are refused."""
    ed = editor()
    result = ed.run(command, params)
    return _json({"result": result, "pending_commands": len(ed.commands)})


@mcp.tool(annotations=READ, structured_output=False)
@_guard
def entities(
    type: Annotated[str | None, Field(description="Entity type: Line, Circle, Arc, Polyline, Text, MText, "
                                                  "Insert, Dimension, Hatch...")] = None,
    layer: str | None = None,
    window: Window = None,
    crossing: Annotated[bool, Field(description="With window: True also takes what crosses its edge")] = True,
    selected: Annotated[bool, Field(description="Only the current selection")] = False,
    limit: int = 100,
    offset: int = 0,
) -> str:
    """Entities of the drawing being edited, with handles and geometry, filtered by type, layer,
    window or selection. count is all matches; page with offset."""
    args: dict[str, Any] = {"limit": limit, "offset": offset}
    if type:
        args["type"] = type
    if layer:
        args["layer"] = layer
    if window:
        args["window"], args["crossing"] = window, crossing
    if selected:
        args["selected"] = True
    return _json(editor().query("query_entities", args))


@mcp.tool(annotations=READ, structured_output=False)
@_guard
def find_text(
    contains: Annotated[str | None, Field(description="Texts containing this (any case)")] = None,
    layer: str | None = None,
    window: Window = None,
    limit: int = 50,
    offset: int = 0,
) -> str:
    """Texts of the drawing being edited (TEXT, MTEXT, attributes, multileaders) with their
    handle, insertion point, height, style and layer."""
    args: dict[str, Any] = {"limit": limit, "offset": offset}
    if contains:
        args["contains"] = contains
    if layer:
        args["layer"] = layer
    if window:
        args["window"] = window
    return _json(editor().query("find_text", args))


@mcp.tool(annotations=READ, structured_output=False)
@_guard
def look(
    window: Window = None,
    width: Annotated[int | None, Field(description="Picture width in pixels")] = None,
    height: Annotated[int | None, Field(description="Picture height in pixels")] = None,
    background: Annotated[Literal["dark", "white", "paper"] | None, Field(description="Default dark")] = None,
) -> list:
    """Picture of the drawing being edited, pending edits included: all of it, or a window."""
    ed = editor()
    png = ed.look(window, width, height, background)
    return [Image(data=png, format="png"), _json({"pending_commands": len(ed.commands)})]


@mcp.tool(annotations=READ, structured_output=False)
@_guard
def preview() -> str:
    """What a commit would write now: the records it would add, remove and change. Runs no
    checks and writes nothing."""
    return _json(editor().preview())


@mcp.tool(annotations=WRITE, structured_output=False)
@_guard
def commit(
    message: Annotated[str, Field(description="What the edit does and why; kept in the history")],
    upgrade: Annotated[bool, Field(description="Allow writing the drawing whole in the version CADCraft saves "
                                               "(only when the drawing needs it: drawing_info says so)")] = False,
) -> str:
    """Write the pending edits to the drawing file, if every check passes, and record them as a
    new revision. On a failed check nothing is written and the edits stay pending."""
    ed = editor()
    out = ed.commit(message, upgrade)
    told = _tell_eye(ed, out["revision"])
    if told:
        out["cad_eye"] = told
    return _json(out)


@mcp.tool(annotations=DROP, structured_output=False)
@_guard
def discard() -> str:
    """Drop the pending edits: the drawing goes back to what was last committed (or opened)."""
    return _json(editor().discard())


@mcp.tool(annotations=READ, structured_output=False)
@_guard
def history(
    path: Annotated[str | None, Field(description="Another drawing's path; default: the one being edited")] = None,
    limit: int = 50,
) -> str:
    """The revisions of a drawing, newest last: number, kind (original, commit, outside,
    restore), time, message and how much changed."""
    ed = editor()
    revisions = ed.log(limit, path)
    return _json({"drawing": path or (str(ed.drawing) if ed.drawing else None), "revisions": revisions})


@mcp.tool(annotations=WRITE, structured_output=False)
@_guard
def restore(
    revision: Annotated[int, Field(description="The revision to bring back (see history)")],
    message: Annotated[str, Field(description="Why")] = "",
) -> str:
    """Write an earlier revision back to the drawing file, as a new revision (nothing is
    removed from the history)."""
    ed = editor()
    out = ed.restore(revision, message)
    told = _tell_eye(ed, out["revision"])
    if told:
        out["cad_eye"] = told
    return _json(out)
