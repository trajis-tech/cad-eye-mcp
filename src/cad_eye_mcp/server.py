"""MCP tools: an AI-operated, headless CAD viewer for DXF, DWG and Gerber/Excellon files."""

from __future__ import annotations

import functools
import json
import math
from typing import Annotated, Any, Literal

import numpy as np
from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from cad_core import deep
from cad_core import peers as peer_link
from cad_core.cadcraft import CadCraftError

from . import __version__
from .session import SCREENS, Session, ViewerError
from .view import normalize_box

INSTRUCTIONS = """\
cad-eye is a CAD viewer you operate yourself, like a person at a screen. Open a drawing, then
look at it, zoom, pan, click on things and toggle layers. Every action returns the new screen as an
image plus a JSON state.

How to read the screen: the image has coordinate rulers (top and left) in drawing units, a light
grid at the ruler ticks, a status bar at the bottom, and a minimap (top-right) when zoomed in.
Selected entities are outlined in magenta; tiny ones get a magenta ring. Orange crosses are markers.

Coordinates: tools take `coords="px"` (pixels of the last image you were shown, origin top-left
of the whole image) or `coords="world"` (drawing units, y up, as on the rulers). Prefer world
coordinates read from the rulers when you need precision.

The state comes with each screen. `layers` is the state of every layer: the visible ones on
screen (with how many objects and their colour, so you can tell which layer you are looking
at), the visible ones with nothing in view, and the hidden ones. `text` is the text on screen
read from the drawing itself, not from pixels: each row gives the text, where it is (px of this
image), how tall it is drawn (px), its layer and its handle; dimension values, attributes, text
in blocks and leaders, table rows, and on a sheet the text seen through its viewports. Text
drawn under 8 px high cannot be read from the image: read it from this list rather than zooming
in only to read it. The list keeps the tallest texts when not all fit, and says so. When the
text or layers are what the screen before gave, they say same_as_previous_screen instead of
repeating it; look gives them in full. find searches the same text, the whole sheet or drawing.

Good habits: start from the overview, zoom into regions before judging small geometry (pads,
profiles, how parts meet), click an object to get its exact data instead of estimating from
pixels, and isolate layers when a region is crowded. If your model reads high-resolution
images (Claude 4.7 and later), screen_settings(resolution="high") gives a sharper screen. If the drawing has paper-space layouts (see the notes
from open_drawing), switch to them with layout: sheets, title blocks and drawing views are often
there rather than in model space; clicking or measuring inside a viewport there reaches the
model-space part behind it, at the viewport's scale. Not everything in a file can always be
drawn (custom objects, some 3D solids, missing xrefs): the status bar says so, and check tells
what is missing, where and why, so run check before concluding that something is absent. To
review a revision, open the new version and call compare
with the old one: differences are drawn in colour and grouped into numbered regions to visit
one by one. Drawings edited with cad-hand keep their revisions: open_drawing reports them,
history lists them, compare(revision=n) compares with one and open_drawing(revision=n) shows
one. If the file changes on disk while it is open (e.g. cad-hand commits), the state says so.
Files are never modified.

cad-eye works alone. When cad-hand runs too, the two find each other by themselves: open_drawing
says so (paired: the version, and whether cad-hand is editing this drawing with edits not
committed yet, which the file on screen does not have), and cad-hand tells cad-eye of each
commit."""

mcp = MCPServer(name="cad-eye", title="cad-eye CAD viewer", version=__version__, instructions=INSTRUCTIONS)
session = Session()
peers: peer_link.Peers | None = None  # cad-hand, if it runs: start_peers() (tests leave it off)

Coords = Annotated[Literal["px", "world"], Field(description="'px' = pixels of the last image, 'world' = drawing units")]
VIEW_TOOL = ToolAnnotations(readOnlyHint=True, idempotentHint=False, openWorldHint=False)
READ_TOOL = ToolAnnotations(readOnlyHint=True, idempotentHint=True, openWorldHint=False)


def _shown() -> tuple[Any, Any]:
    """The file on screen and the revision of it shown, if any (read without the session's
    lock, on the listener's thread)."""
    d = session.d
    if d is None:
        return None, None
    return d.home or d.source, d.revision


def _describe() -> dict:
    shown, revision = _shown()
    out: dict[str, Any] = {"showing": str(shown) if shown else None}
    if revision is not None:
        out["revision"] = revision
    return out


def _on_event(event: str, data: dict) -> dict:
    """cad-hand wrote a revision: answer whether this cad-eye shows that drawing. The screen
    tells the change itself (the file on disk is checked with each screen)."""
    if event != "committed":
        return {"showing": False, "note": f"cad-eye {__version__} does not know the event {event!r}"}
    shown, revision = _shown()
    out: dict[str, Any] = {"showing": peer_link.same_file(shown, data.get("drawing"))}
    if out["showing"] and revision is not None:
        out["showing_revision"] = revision
    return out


def start_peers() -> None:
    """Join the rendezvous, so that a cad-hand running too finds this cad-eye."""
    global peers
    if peer_link.enabled():
        peers = peer_link.Peers("cad-eye", __version__, describe=_describe, on_event=_on_event).start()


def _paired(drawing: Any) -> dict | None:
    """cad-hand, if it runs: its version, the handshake, and what it is editing."""
    if peers is None:
        return None
    try:
        out = peers.summary()
        if out and out.get("connected"):
            best = peers.best()
            about = (peers.ask_status(best) if best is not None else None) or {}
            if "editing" in about:
                out["editing"] = about["editing"]
                if peer_link.same_file(about["editing"], drawing):
                    out["edits_this_drawing"] = True
                    pending = about.get("pending_commands") or 0
                    if pending:
                        out["pending_commands"] = pending
                        out["note"] = (f"cad-hand has run {pending} commands on this drawing that are not committed "
                                       "yet: the file on screen does not have them (cad-hand's look shows them)")
        return out
    except Exception as e:  # noqa: BLE001 - the pairing never fails a tool
        return {"with": "cad-hand", "connected": False, "note": f"{type(e).__name__}: {e}"}


def _screen(extra: dict | None = None, brief: bool = True) -> list:
    """The screen after a tool: text and layer lists the screen before gave unchanged are not
    given again (look gives them in full)."""
    png, state = session.frame(extra, brief)
    return [Image(data=png, format="png"), state]


def _guard(fn):
    """Report failures to the AI with their message (the SDK would hide other exceptions as
    internal errors)."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except (ViewerError, CadCraftError, ValueError, FileNotFoundError, KeyError) as e:
            raise ToolError(str(e)) from None
        except ToolError:
            raise
        except Exception as e:  # noqa: BLE001 - e.g. an unreadable entity in the drawing
            raise ToolError(f"{type(e).__name__}: {e}") from None

    return wrapper


@mcp.tool(annotations=VIEW_TOOL, structured_output=False)
@_guard
def open_drawing(
    path: Annotated[str, Field(description="Absolute path to a .dxf or .dwg file, a Gerber/Excellon file, "
                                           "a folder of Gerber files, or a .zip of them")],
    revision: Annotated[int | None, Field(description="Open this revision of the drawing that cad-hand keeps "
                                                      "(see history) instead of the file as it is now")] = None,
) -> list:
    """Open a drawing and show the whole of it. Replaces the drawing open before."""
    d = session.open(path, revision)
    info: dict[str, Any] = {
        "opened": d.kind,
        "entity_counts": d.counts,
        "extents": [list(d.extents[0]), list(d.extents[1])],
    }
    if not session.layer_list:  # else the screen's own state gives every layer's
        info["layers"] = [l["name"] for l in d.layers]
    if d.gerber_summary:
        info["pcb_layers"] = d.gerber_summary["layers"]
        info["hint"] = "PCB layers are DXF layers; mask/paste/bottom silk start hidden (see layers)."
    if d.unsupported:
        info["not_drawn"] = d.unsupported
    if d.engine_skipped:
        info["not_read_by_engine"] = d.engine_skipped
    if d.notes:
        info["notes"] = d.notes
    if d.hand:
        info["cad_hand"] = d.hand
    paired = _paired(d.home or d.source)
    if paired:
        info["paired"] = paired
    if d.unsupported or d.engine_skipped or d.missing_xrefs:
        info["check"] = "Part of this file is not on screen: run check for what, where and why."
    return _screen(info)


@mcp.tool(annotations=VIEW_TOOL, structured_output=False)
@_guard
def look() -> list:
    """Show the current screen again (after changing options, or to refresh your view), with
    the text and layer lists in full."""
    return _screen(brief=False)


@mcp.tool(annotations=VIEW_TOOL, structured_output=False)
@_guard
def zoom(
    factor: Annotated[float, Field(description="> 1 zooms in (2 = twice as close), < 1 zooms out")] = 2.0,
    x: Annotated[float | None, Field(description="Point that stays fixed on screen; default: view centre")] = None,
    y: float | None = None,
    coords: Coords = "px",
) -> list:
    """Zoom in or out around a point, like the mouse wheel over that spot."""
    at = session.point(x, y, coords) if x is not None and y is not None else None
    session.zoom(factor, at)
    return _screen()


@mcp.tool(annotations=VIEW_TOOL, structured_output=False)
@_guard
def zoom_window(x0: float, y0: float, x1: float, y1: float, coords: Coords = "px") -> list:
    """Zoom so a rectangle (two opposite corners) fills the screen, like a zoom-window drag."""
    session.zoom_window(session.point(x0, y0, coords), session.point(x1, y1, coords))
    return _screen()


@mcp.tool(annotations=VIEW_TOOL, structured_output=False)
@_guard
def zoom_extents() -> list:
    """Show the whole drawing."""
    session.zoom_extents()
    return _screen()


@mcp.tool(annotations=VIEW_TOOL, structured_output=False)
@_guard
def zoom_to(
    handles: Annotated[list[str] | None, Field(description="Entity handles; default: the current selection")] = None,
    margin: Annotated[float, Field(description="Space around the objects, as a fraction of their size")] = 0.3,
) -> list:
    """Frame specific entities (e.g. results of find, or the selection)."""
    hs = handles or session.drawing.selection
    if not hs:
        raise ValueError("Nothing to zoom to: pass handles or select something first.")
    box = session.zoom_to(hs, margin)
    return _screen({"framed": [list(box[0]), list(box[1])]})


@mcp.tool(annotations=VIEW_TOOL, structured_output=False)
@_guard
def pan(
    direction: Annotated[Literal["left", "right", "up", "down"] | None,
                         Field(description="Move the view this way by `amount` screens")] = None,
    amount: Annotated[float, Field(description="Fraction of the screen to move for `direction`")] = 0.5,
    dx: Annotated[float | None, Field(description="Or move the view by dx, dy (in `coords` units)")] = None,
    dy: float | None = None,
    coords: Coords = "px",
) -> list:
    """Move the view without changing zoom. 'right' shows what is to the right of the screen."""
    v = session.drawing.view
    if direction:
        step_x, step_y = v.width * amount, v.height * amount
        ddx, ddy = {"left": (-step_x, 0), "right": (step_x, 0), "up": (0, step_y), "down": (0, -step_y)}[direction]
    elif dx is not None or dy is not None:
        ddx, ddy = dx or 0.0, dy or 0.0
        if coords == "px":  # dragging the view by pixels moves it the other way in y
            ddx, ddy = ddx * v.scale, -ddy * v.scale
    else:
        raise ValueError("Give a direction, or dx/dy.")
    session.pan(ddx, ddy)
    return _screen()


@mcp.tool(annotations=VIEW_TOOL, structured_output=False)
@_guard
def back() -> list:
    """Return to the previous view (zoom previous)."""
    moved = session.back()
    return _screen(None if moved else {"note": "no earlier view"})


@mcp.tool(annotations=VIEW_TOOL, structured_output=False)
@_guard
def click(
    x: float,
    y: float,
    coords: Coords = "px",
    add: Annotated[bool, Field(description="Add to the selection instead of replacing it")] = False,
    tolerance_px: Annotated[float, Field(description="Pick box half-size in screen pixels")] = 6,
) -> list:
    """Click on the drawing: select the object under the point and report exactly what it is
    (type, layer, coordinates, text, block attributes, size...). Nearby alternatives are listed;
    select one with select(handles=[...]) if the pick was not the one you wanted."""
    p = session.point(x, y, coords)
    ranked = session.pick(p, tolerance_px)
    d = session.drawing
    changes =session.changes_at(p, tolerance_px * d.view.scale)
    if not ranked:
        if not add:
            d.selection = []
        out = {"clicked_at": [round(p[0], 6), round(p[1], 6)], "picked": None,
               "note": "nothing visible within the pick box; zoom in or raise tolerance_px"}
        if changes:
            out["changes_here"] = changes
            out["note"] = "only a removed entity of the baseline is here (see changes_here)"
        return _screen(out)
    best = ranked[0][0]
    d.selection = (d.selection + [best]) if add and best not in d.selection else [best]
    picked = session.describe([best], full=True)[0]
    through = session.through_viewport(best, p)
    if through:
        picked["through_viewport"] = through
    alts = []
    for h, dist in ranked[1:8]:
        s = session.describe([h])[0]
        s["distance"] = None if math.isinf(dist) else round(dist, 6)
        alts.append(s)
    out = {"clicked_at": [round(p[0], 6), round(p[1], 6)], "picked": picked, "also_here": alts}
    if changes:
        out["changes_here"] = changes
    return _screen(out)


@mcp.tool(annotations=VIEW_TOOL, structured_output=False)
@_guard
def select_window(
    x0: float, y0: float, x1: float, y1: float,
    coords: Coords = "px",
    crossing: Annotated[bool, Field(description="True: touching the box counts; False: must be fully inside")] = True,
    type: Annotated[str | None, Field(description="Only this entity type, e.g. Line, Circle, Text, Polyline, Insert")] = None,
    layer: str | None = None,
) -> list:
    """Box-select visible objects and summarise what is inside (counts by type and layer)."""
    box = normalize_box(session.point(x0, y0, coords), session.point(x1, y1, coords))
    hs = session.candidates(box, crossing=crossing, type_=type, layer=layer)
    d = session.drawing
    d.selection = hs
    session.annotate(boxes=[box])
    by_type: dict[str, int] = {}
    by_layer: dict[str, int] = {}
    items = session.describe(hs[:40])
    for s in session.describe(hs[:2000]):
        by_type[s.get("type", "?")] = by_type.get(s.get("type", "?"), 0) + 1
        by_layer[s.get("layer", "?")] = by_layer.get(s.get("layer", "?"), 0) + 1
    return _screen({"selected": len(hs), "by_type": by_type, "by_layer": by_layer, "first": items})


@mcp.tool(annotations=VIEW_TOOL, structured_output=False)
@_guard
def select(
    handles: Annotated[list[str], Field(description="Entity handles to select (replaces the selection)")],
) -> list:
    """Select entities by handle and highlight them. On a sheet, model-space entities are
    highlighted where a viewport shows them."""
    d = session.drawing
    d.selection = [h.upper() for h in handles]
    extra: dict[str, Any] = {"selected": session.describe(d.selection[:40])}
    elsewhere = session.not_on_screen(d.selection[:40])
    if elsewhere:
        extra["not_on_this_screen"] = elsewhere
    return _screen(extra)


@mcp.tool(annotations=VIEW_TOOL, structured_output=False)
@_guard
def clear() -> list:
    """Clear the selection, markers and boxes."""
    session.drawing.selection = []
    session.annotate()
    return _screen()


@mcp.tool(annotations=READ_TOOL, structured_output=False)
@_guard
def inspect(
    handles: Annotated[list[str] | None, Field(description="Entity handles; default: the selection")] = None,
    baseline: Annotated[bool, Field(description="Look the handles up in the baseline drawing of the "
                                                "current comparison (baseline_handle values)")] = False,
) -> str:
    """Full data of entities: every DXF attribute, effective colour, bounding box, length/area,
    block content and attributes. Text only, no image."""
    hs = handles or ([] if baseline else session.drawing.selection)
    if not hs:
        raise ValueError("Nothing to inspect: pass handles or select something first.")
    rows = session.describe_baseline(hs[:25]) if baseline else session.describe(hs[:25], full=True)
    return json.dumps(rows, ensure_ascii=False, indent=1, default=str)


@mcp.tool(annotations=VIEW_TOOL, structured_output=False)
@_guard
def find(
    text: Annotated[str | None, Field(description="Find texts/attributes containing this (any case)")] = None,
    type: Annotated[str | None, Field(description="Or find entities of this type, e.g. Circle, Insert, Dimension")] = None,
    layer: str | None = None,
    in_view: Annotated[bool, Field(description="Only search the current view")] = False,
    show: Annotated[bool, Field(description="Select the results and zoom to them")] = True,
    limit: int = 50,
) -> list:
    """Search the drawing for text (labels, reference designators, notes) or for entity types,
    then optionally jump to and highlight the results."""
    d = session.drawing
    window = [list(d.view.window[0]), list(d.view.window[1])] if in_view else None
    results: list[dict] = []
    if text:
        found = session.find_text(text, layer, in_view, limit) if d.kind != "gerber" else None
        if found is not None:
            extra, shown = found
            if show and shown:
                session.show_found(shown)
            return _screen(extra)
        # ezdxf cannot read the file: the engine searches the text it has
        args: dict[str, Any] = {"contains": text, "limit": limit}
        if layer:
            args["layer"] = layer
        if window:
            args["window"] = window
        res = session.cc.call("find_text", args).json() or {}
        for t in res.get("texts", res.get("entities", [])):
            results.append({k: t.get(k) for k in ("handle", "text", "at", "layer", "height") if k in t})
        total = res.get("count", len(results))
    elif type or layer:
        hs = session.find_type(type, layer, d.view.window if in_view else None, limit)
        results = session.describe(hs[:limit])
        total = len(hs)
    else:
        raise ValueError("Give text, type or layer to search for.")
    extra: dict[str, Any] = {"found": total, "results": results[:limit]}
    if text and not total and d.kind == "gerber":
        extra["note"] = ("Gerber files hold no text entities: silkscreen labels are plain geometry. "
                         "Read them from the image instead (zoom in on the silkscreen layers).")
    handles = [r["handle"] for r in results if r.get("handle")]
    if show and handles:
        session.annotate()
        d.selection = handles
        try:
            session.zoom_to(handles, margin=0.4)
        except ViewerError:
            pass
    return _screen(extra)


@mcp.tool(annotations=VIEW_TOOL, structured_output=False)
@_guard
def measure(
    points: Annotated[list[list[float]] | None, Field(description="Two or more points [[x,y], ...]")] = None,
    coords: Coords = "world",
    handle: Annotated[str | None, Field(description="Or measure an entity: length, area, radius")] = None,
) -> list:
    """Measure distances (segment lengths, dx/dy, angles, total) between points, the area if three
    or more points are given, or an entity's length/area. Points are marked on screen."""
    d = session.drawing
    if handle:
        doc = session.doc()
        e = deep.entity_by_handle(doc, handle) if doc is not None else None
        if e is None:
            raise ValueError(f"Unknown handle {handle}")
        d.selection = [e.dxf.handle]
        return _screen({"measure": {**deep.summary(e), **deep.measure_entity(e)}})
    if not points or len(points) < 2:
        raise ValueError("Give at least two points, or a handle.")
    pts = [session.point(p[0], p[1], coords) for p in points]
    segs, total = [], 0.0
    for (ax, ay), (bx, by) in zip(pts, pts[1:]):
        dist = math.hypot(bx - ax, by - ay)
        total += dist
        segs.append({"from": [round(ax, 6), round(ay, 6)], "to": [round(bx, 6), round(by, 6)],
                     "distance": round(dist, 6), "dx": round(bx - ax, 6), "dy": round(by - ay, 6),
                     "angle_deg": round(math.degrees(math.atan2(by - ay, bx - ax)), 4)})
    out: dict[str, Any] = {"segments": segs, "total": round(total, 6), "units": d.units}
    if len(pts) >= 3:
        out["area_closed"] = round(deep.polygon_area(np.asarray(pts)), 6)
    model = session.to_model(pts)
    if model is not None:  # all points inside one viewport: the same measure on the part itself
        vp, mpts = model
        mlen = [math.dist(a, b) for a, b in zip(mpts, mpts[1:])]
        out["model_space"] = {"viewport": vp.dxf.handle, "paper_units_per_model_unit": round(vp.get_scale(), 6),
                              "points": [[round(x, 6), round(y, 6)] for x, y in mpts],
                              "distances": [round(v, 6) for v in mlen], "total": round(sum(mlen), 6),
                              "units": d.model_units}
        if len(mpts) >= 3:
            out["model_space"]["area_closed"] = round(deep.polygon_area(np.asarray(mpts)), 6)
    session.annotate(markers=[(p, f"P{i + 1}") for i, p in enumerate(pts)], lines=[pts])
    return _screen({"measure": out})


@mcp.tool(annotations=VIEW_TOOL, structured_output=False)
@_guard
def layers(
    action: Annotated[Literal["list", "show", "hide", "isolate", "show_all"],
                      Field(description="list: table of layers; isolate: show only `names`")] = "list",
    names: Annotated[list[str] | None, Field(description="Layer names for show/hide/isolate")] = None,
) -> list | str:
    """List layers (visibility, colour, entity count) or change which layers are shown."""
    if action == "list":
        return json.dumps(session.layer_rows(), ensure_ascii=False, indent=1)
    if action != "show_all" and not names:
        raise ValueError("Give layer names.")
    changed = session.set_layers(action, names or [])
    return _screen({"changed_layers": changed[:50]})


@mcp.tool(annotations=VIEW_TOOL, structured_output=False)
@_guard
def layout(
    name: Annotated[str | None, Field(description="'Model' or a paper-space layout name; omit to list them")] = None,
) -> list | str:
    """Switch between model space and paper-space layouts (sheets with title blocks, drawing views
    through viewports, notes and parts lists), or list the layouts."""
    d = session.drawing
    if not name:
        return json.dumps({"current": d.layout, "layouts": ["Model"] + d.layouts}, ensure_ascii=False)
    session.set_layout(name)
    d = session.drawing
    extra: dict[str, Any] = {"layout": d.layout, "units": d.units, "entity_counts": d.counts,
                             "extents": [list(d.extents[0]), list(d.extents[1])]}
    if d.counts.get("Viewport"):
        extra["hint"] = ("Viewports show model space through a window. Clicking inside one picks the model "
                         "entity (reported with through_viewport), and measuring inside one also gives "
                         "model-space distances. Box selection and find work on the sheet only.")
    return _screen(extra)


@mcp.tool(annotations=VIEW_TOOL, structured_output=False)
@_guard
def check(
    show: Annotated[bool, Field(description="Mark the problems that have a position in the current view's "
                                            "space (orange markers with a box)")] = True,
) -> list:
    """Completeness and integrity report: what of the file the screen does not show, and why.
    Lists entities that cannot be drawn (with the reason and their handles), entities the engine
    could not read, external references and images whose files are missing, hidden layers,
    invisible entities, layers frozen in viewports, content in other layouts, problems in the
    file's structure (audit, nothing is changed) and, for PCBs, Gerber objects or files that
    were not converted. Starts with a verdict; run it before concluding that something is
    absent from a drawing."""
    report, marks = session.check()
    if show and marks:
        session.annotate(markers=[(p, label) for p, label, _ in marks], boxes=[b for _, _, b in marks if b])
    return _screen({"check": report})


@mcp.tool(annotations=VIEW_TOOL, structured_output=False)
@_guard
def compare(
    baseline: Annotated[str | None, Field(description="Absolute path of the other version to compare the "
                                                      "open drawing with, usually the previous revision "
                                                      "(DXF, DWG, or Gerber file/folder/zip)")] = None,
    revision: Annotated[int | None, Field(description="Compare with this revision that cad-hand keeps of the "
                                                      "open drawing (or of baseline, if given); see history")] = None,
    region: Annotated[int | None, Field(description="Zoom to this numbered region of the current "
                                                    "comparison and list its changes")] = None,
    tolerance: Annotated[float | None, Field(description="Coordinates closer than this (drawing units) "
                                                         "count as equal; default 1e-7 of the drawing size")] = None,
    clear: Annotated[bool, Field(description="End the comparison and show the drawing normally")] = False,
) -> list:
    """Compare the open drawing with another version of it, like a drawing-compare tool. The
    drawing is dimmed and the differences drawn over it: added entities green, removed ones red
    (drawn from the baseline), changed ones blue with their old version in thin red. Changes are
    grouped into numbered regions (#1, #2... on screen); call compare(region=n) to zoom to one and
    read exactly what changed (moved by, old -> new attribute values, edited text, block
    definitions). Entities are matched by content, so files re-saved by other programs compare too.
    For a drawing cad-hand edits, revision=n compares with the revision it keeps."""
    d = session.drawing
    if clear:
        session.clear_comparison()
        return _screen({"compare": "cleared"})
    if baseline or revision is not None:
        session.compare(baseline, tolerance, revision)
        session.zoom_extents()
        return _screen({"compare": session.comparison_summary()})
    if region is not None:
        return _screen({"compare_region": session.goto_region(region)})
    if d.comparison is None:
        raise ValueError("Give the baseline path of the version to compare with.")
    return _screen({"compare": session.comparison_summary()})


@mcp.tool(annotations=READ_TOOL, structured_output=False)
@_guard
def history(
    path: Annotated[str | None, Field(description="Another drawing's path; default: the open drawing")] = None,
    limit: int = 30,
) -> str:
    """The revisions cad-hand keeps of a drawing, newest last: number, kind (original, commit,
    outside, restore), time, message and how much changed. Open one with
    open_drawing(revision=n), or compare with one with compare(revision=n)."""
    return json.dumps(session.history(path, limit), ensure_ascii=False, indent=1)


@mcp.tool(annotations=VIEW_TOOL, structured_output=False)
@_guard
def mark(
    points: Annotated[list[list[float]], Field(description="Points [[x,y], ...] to mark")],
    labels: list[str] | None = None,
    coords: Coords = "world",
    add: Annotated[bool, Field(description="Keep the markers and measurement lines already shown")] = False,
) -> list:
    """Put labelled orange markers on the drawing (e.g. to point out findings), then show it."""
    labels = labels or []
    d = session.drawing
    new = [(session.point(p[0], p[1], coords), labels[i] if i < len(labels) else "") for i, p in enumerate(points)]
    if add:
        session.annotate(markers=d.markers + new, boxes=d.boxes, lines=d.lines)
    else:
        session.annotate(markers=new)
    return _screen()


@mcp.tool(annotations=VIEW_TOOL, structured_output=False)
@_guard
def screen_settings(
    resolution: Annotated[Literal["standard", "high"] | None,
                          Field(description="standard: 1372x896 image, which every model reads at full size. "
                                            "high: 2380x1540 (1.7x as sharp, 3x the image tokens), only for "
                                            "models that read high-resolution images (Claude 4.7 and later): "
                                            "another model shrinks it, which puts px coordinates off")] = None,
    width_px: Annotated[int | None, Field(description="Drawing area width in px (from 320); the image is kept "
                                                      "within what high-resolution models read unshrunk")] = None,
    height_px: Annotated[int | None, Field(description="Drawing area height in px (from 240)")] = None,
    text_list: Annotated[int | None, Field(description="How many texts each screen lists (default 60; 0: none)",
                                           ge=0, le=500)] = None,
    layer_list: Annotated[bool | None, Field(description="Give the state of every layer with each screen "
                                                         "(default on; off: only the hidden ones)")] = None,
    grid: bool | None = None,
    minimap: bool | None = None,
    cjk: Annotated[Literal["tc", "hk", "sc", "jp"] | None,
                   Field(description="Glyph forms for CJK text: tc Taiwan, hk Hong Kong/Macau, "
                                     "sc Mainland China, jp Japan. Chosen automatically on open.")] = None,
) -> list:
    """Change the screen: resolution or size, what each screen lists (texts, layers), grid lines,
    minimap, CJK glyph region."""
    if cjk:
        session.set_cjk(cjk)
    if resolution:
        session.resize(*SCREENS[resolution])
    if width_px or height_px:
        w, h = session.size
        session.resize(width_px or w, height_px or h)
    if text_list is not None:
        session.text_list = text_list
    if layer_list is not None:
        session.layer_list = layer_list
    if grid is not None:
        session.grid = grid
    if minimap is not None:
        session.minimap = minimap
    return _screen()


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False),
          structured_output=False)
@_guard
def cad_command(
    command: Annotated[str, Field(description="CADCraft command id, e.g. list, dist, area, id, "
                                              "massprop, count, layiso, draworder")],
    params: Annotated[dict | None, Field(description="JSON parameters of the command")] = None,
) -> str:
    """Run a CADCraft command directly (its catalog has 400+ AutoCAD-style commands). Use for
    inquiries the other tools do not cover, and for display changes such as draw order. A
    command that changes the drawing itself is undone and refused (cad-eye only reads), and
    any command that writes or opens a file is refused."""
    return json.dumps(session.command(command, params), ensure_ascii=False, indent=1, default=str)
