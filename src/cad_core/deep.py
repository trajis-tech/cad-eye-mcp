"""Exact drawing data from ezdxf: entity details, geometry for highlighting and picking,
lengths and areas. CADCraft keeps the original DXF handles, so both engines share them."""

from __future__ import annotations

import io
import math
import mmap
import re
import threading
import unicodedata
from pathlib import Path
from typing import Any, Iterable

import ezdxf
import numpy as np
from ezdxf import bbox as ezbbox
from ezdxf import path as ezpath
from ezdxf.document import Drawing
from ezdxf.entities import DXFGraphic
from ezdxf.filemanagement import dxf_file_info
from ezdxf.lldxf.encoding import decode_dxf_unicode
from ezdxf.lldxf.validator import is_binary_dxf_file
from ezdxf.tools.text import fast_plain_mtext

from .geom import BBox, Point

UNIT_NAMES = {0: "unitless", 1: "in", 2: "ft", 3: "mi", 4: "mm", 5: "cm", 6: "m", 7: "km",
              8: "µin", 9: "mil", 10: "yd", 11: "Å", 12: "nm", 13: "µm", 14: "dm",
              15: "dam", 16: "hm", 17: "Gm", 18: "AU", 19: "ly", 20: "pc"}
INFINITE = {"XLINE", "RAY"}
TEXTUAL = {"TEXT", "MTEXT", "ATTRIB", "ATTDEF"}
TABLE = "ACAD_TABLE"  # ezdxf reads tables as tag storage, not as graphic entities
FLATTEN = 64  # segments per full circle when flattening curves for picking/highlighting


class Cancelled(Exception):
    """Reading a DXF was given up (another drawing was opened meanwhile)."""


class _Stoppable(io.RawIOBase):
    """A file that gives up once `cancel` is set. The flag is looked at whenever the buffered
    text stream on top asks for the next block (1 MB), so reading lines costs nothing extra."""

    def __init__(self, path: Path, cancel: threading.Event) -> None:
        self._raw, self._cancel = open(path, "rb", buffering=0), cancel

    def readable(self) -> bool:
        return True

    def readinto(self, b) -> int:
        if self._cancel.is_set():
            raise Cancelled
        return self._raw.readinto(b)

    def close(self) -> None:
        self._raw.close()
        super().close()


def load(path: Path, cancel: threading.Event | None = None) -> tuple[Drawing, list[str]]:
    """Read a DXF, falling back to ezdxf's recover mode for damaged files. Setting `cancel`
    makes a read in progress give up (ASCII DXF, by far the common kind; binary DXF and
    recovery read to the end)."""
    try:
        if cancel is None or is_binary_dxf_file(str(path)):
            return ezdxf.readfile(path), []
        info = dxf_file_info(str(path))  # the encoding, as ezdxf.readfile finds it
        with io.TextIOWrapper(io.BufferedReader(_Stoppable(path, cancel), 1 << 20), encoding=info.encoding,
                              errors="surrogateescape") as fp:
            doc = ezdxf.read(fp)
        doc.filename = str(path)
        return doc, []
    except ezdxf.DXFStructureError:
        from ezdxf import recover

        doc, auditor = recover.readfile(path)
        return doc, [f"recovered damaged DXF ({len(auditor.fixes)} fixes, {len(auditor.errors)} errors)"]


def has_handles(path: Path) -> bool:
    """Whether a DXF numbers its entities ($HANDSEED in the header). Old R12 writers (I-DEAS,
    many CAM tools) leave handles out, and then every reader invents its own."""
    with open(path, "rb") as f:
        if f.seek(0, 2) == 0:
            return False
        with mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as m:
            end = m.find(b"ENDSEC")
            return m.find(b"$HANDSEED", 0, end if end >= 0 else len(m)) >= 0


# group codes whose value is a handle: the entity's own (5, 105), pointers to others (320-369,
# 390-399, 480-481) and handles in extended data (1005)
HANDLE_CODES = frozenset({5, 105, 480, 481, 1005} | set(range(320, 370)) | set(range(390, 400)))
_LOWER_HANDLE = re.compile(rb"\n[ \t]*5[ \t]*\r?\n[ \t]*[0-9A-Fa-f]*[a-f][0-9A-Fa-f]*[ \t]*\r?\n")


def lowercase_handles(path: Path) -> bool:
    """Whether a text DXF writes handles in lowercase hex (some exporters do). CADCraft reads
    them as uppercase and ezdxf as written, so the two would name the same entity differently."""
    with open(path, "rb") as f:
        if f.seek(0, 2) == 0:
            return False
        with mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as m:
            return not m[:22].startswith(b"AutoCAD Binary DXF") and _LOWER_HANDLE.search(m) is not None


def upper_handles(src: Path, dst: Path) -> None:
    """Copy a text DXF with every handle, and every pointer to one, in uppercase hex."""
    lines = src.read_bytes().splitlines(keepends=True)
    out = bytearray()
    for i in range(0, len(lines) - 1, 2):
        code, value = lines[i], lines[i + 1]
        try:
            handle = int(code) in HANDLE_CODES
        except ValueError:
            handle = False
        out += code
        out += value.upper() if handle else value
    if len(lines) % 2:
        out += lines[-1]
    part = dst.with_name(dst.name + ".part")
    part.write_bytes(out)
    part.replace(dst)


def units(doc: Drawing) -> str:
    return UNIT_NAMES.get(doc.header.get("$INSUNITS", 0), "unitless")


def extents(entities: Iterable[DXFGraphic]) -> BBox | None:
    """Extents ignoring infinite lines (XLINE/RAY), which otherwise blow the view up, and entities
    whose geometry cannot be computed (e.g. damaged proxy graphics)."""
    entities = [e for e in entities if e.dxftype() not in INFINITE]
    try:
        box = ezbbox.extents(entities, fast=True)
    except Exception:  # noqa: BLE001 - one bad entity; measure the rest one by one
        box = ezbbox.BoundingBox()
        for e in entities:
            try:
                one = ezbbox.extents([e], fast=True)
            except Exception:  # noqa: BLE001
                continue
            if one.has_data:
                box.extend([one.extmin, one.extmax])
    if not box.has_data:
        return None
    return (box.extmin.x, box.extmin.y), (box.extmax.x, box.extmax.y)


def entity_bbox(e: DXFGraphic) -> BBox | None:
    if e.dxftype() == TABLE:
        try:
            return extents(e.virtual_entities())
        except Exception:  # noqa: BLE001
            return None
    if e.dxftype() in TEXTUAL:
        box = text_box(e)
        if box is not None:
            return (float(box[:, 0].min()), float(box[:, 1].min())), (float(box[:, 0].max()), float(box[:, 1].max()))
    return extents([e])


def _em_width(s: str) -> float:
    """Text advance in multiples of the text height. CAD text height is the capital height, so
    a full-width CJK glyph advances about 1.1-1.5 h depending on the font (measured: Noto Sans
    CJK ~1.1, MingLiU/MS Gothic ~1.5); we take the wide end so a click on any part of the text
    still hits it."""
    return sum(1.5 if unicodedata.east_asian_width(ch) in ("W", "F") else 0.75 if ch == " " else 0.8
               for ch in s)


_HEIGHT_CODE = re.compile(r"\\H([0-9.]+)(x?);")


def _paragraph_heights(raw: str, base: float) -> list[float]:
    """Largest text height in each MTEXT paragraph, following inline \\H codes (\\H2x; scales
    the current height, \\H5; sets it). Brace scoping is ignored: this is an estimate."""
    out, cur = [], base
    for para in raw.split("\\P"):
        tallest = cur
        for m in _HEIGHT_CODE.finditer(para):
            try:
                v = float(m.group(1))
            except ValueError:
                continue
            cur = cur * v if m.group(2) else v
            tallest = max(tallest, cur)
        out.append(tallest)
    return out


def _wrapped_lines(line: str, h: float, column: float) -> int:
    """Lines a paragraph takes when word-wrapped at `column` (CJK text without spaces wraps
    anywhere, which the character-width bound covers)."""
    space = _em_width(" ") * h
    n, cur = 1, 0.0
    for word in line.split(" "):
        ww = _em_width(word) * h
        if cur and cur + space + ww > column:
            n, cur = n + 1, ww
        else:
            cur += (space if cur else 0.0) + ww
    return max(n, math.ceil(_em_width(line) * h / column))


# TEXT alignment (halign, valign) -> fraction of width / height to shift the box by
_H_SHIFT = {0: 0.0, 1: -0.5, 2: -1.0, 3: 0.0, 4: -0.5, 5: 0.0}
_V_SHIFT = {0: 0.0, 1: -0.2, 2: -0.5, 3: -1.0}
# MTEXT attachment point 1..9 -> (x shift, y shift) as fractions of the box
_MTEXT_SHIFT = {1: (0, -1), 2: (-0.5, -1), 3: (-1, -1), 4: (0, -0.5), 5: (-0.5, -0.5), 6: (-1, -0.5),
                7: (0, 0), 8: (-0.5, 0), 9: (-1, 0)}


def text_box(e: DXFGraphic) -> np.ndarray | None:
    """Closed outline of a TEXT/ATTRIB/MTEXT, estimated with CJK-aware character widths
    (ezdxf's own estimate assumes narrow glyphs and cuts Chinese/Japanese text short)."""
    dx = e.dxf
    try:
        if e.dxftype() == "MTEXT":
            lines = plain(e).split("\n") or [""]
            heights = _paragraph_heights(e.text, dx.char_height)
            if len(heights) != len(lines):
                heights = [dx.char_height] * len(lines)
            widths = [_em_width(l) * h for l, h in zip(lines, heights)]
            w = max(widths)
            column = dx.get("width", 0.0)
            counts = [1] * len(lines)
            if column > 0 and w > column:  # paragraphs wrap at the column width
                w = column
                counts = [_wrapped_lines(l, h, column) for l, h in zip(lines, heights)]
            # AutoCAD's default line pitch is 5/3 of the character height
            pitch = 5 / 3 * dx.get("line_spacing_factor", 1.0)
            total_h = sum(n * h * pitch for n, h in zip(counts, heights)) - heights[-1] * (pitch - 1)
            sx, sy = _MTEXT_SHIFT.get(dx.attachment_point, (0, -1))
            origin = dx.insert
            angle = math.radians(dx.get("rotation", 0.0))
            if dx.hasattr("text_direction"):
                angle = math.atan2(dx.text_direction.y, dx.text_direction.x)
            local = [(sx * w, sy * total_h), ((sx + 1) * w, sy * total_h),
                     ((sx + 1) * w, (sy + 1) * total_h), (sx * w, (sy + 1) * total_h)]
        else:
            text = plain(e)
            h = dx.height
            w = _em_width(text) * h * dx.get("width", 1.0)
            halign, valign = dx.get("halign", 0), dx.get("valign", 0)
            align_point = halign != 0 or valign != 0
            origin = dx.align_point if align_point and dx.hasattr("align_point") else dx.insert
            if halign in (3, 5):  # ALIGNED / FIT stretch between insert and align point
                origin = dx.insert
                w = max(w, dx.insert.distance(dx.align_point)) if dx.hasattr("align_point") else w
            angle = math.radians(dx.get("rotation", 0.0))
            x0 = _H_SHIFT.get(halign, 0.0) * w
            y0 = _V_SHIFT.get(valign, 0.0) * h - (0.2 * h if valign == 0 else 0)
            local = [(x0, y0), (x0 + w, y0), (x0 + w, y0 + 1.2 * h), (x0, y0 + 1.2 * h)]
    except Exception:  # noqa: BLE001
        return None
    c, s = math.cos(angle), math.sin(angle)
    pts = [(origin.x + x * c - y * s, origin.y + x * s + y * c) for x, y in local]
    return np.asarray(pts + pts[:1])


def layer_table(doc: Drawing) -> list[dict[str, Any]]:
    counts: dict[str, int] = {}
    for e in doc.modelspace():
        counts[e.dxf.layer] = counts.get(e.dxf.layer, 0) + 1
    rows = []
    for layer in doc.layers:
        name = layer.dxf.name
        rows.append({
            "name": name,
            "entities": counts.get(name, 0),
            "color": abs(layer.dxf.color),
            "on": layer.is_on(),
            "frozen": layer.is_frozen(),
            "locked": layer.is_locked(),
            "linetype": layer.dxf.linetype,
        })
    return rows


# -- descriptions ------------------------------------------------------------------------
def _pt(v) -> list[float]:
    return [round(float(v[0]), 6), round(float(v[1]), 6)]


_STACK = re.compile(r"\\S([^;#^/]*)([#^/])([^;]*);")


def _unstack(m: re.Match) -> str:
    """An MTEXT stack as it reads: \\S1#2; is the fraction 1/2, \\S+0.1^-0.2; a tolerance."""
    top, bottom = m.group(1).strip(), m.group(3).strip()
    return f" {top} {bottom}" if m.group(2) == "^" else f" {top}/{bottom}"


def plain(e: DXFGraphic) -> str:
    """Text of a TEXT/ATTRIB/MTEXT without formatting codes, stacked fractions written out
    (ezdxf runs 2\\S1#2; together as "21#2"). DXF files before R2007 store non-ASCII
    characters as \\U+XXXX escapes, which ezdxf leaves in place."""
    if e.dxftype() == "MTEXT" and "\\S" in e.text:
        s = fast_plain_mtext(_STACK.sub(_unstack, e.text))
    else:
        s = e.plain_text() if hasattr(e, "plain_text") else e.dxf.text
    return decode_dxf_unicode(s) if "\\U+" in s else s


def _text_of(e: DXFGraphic) -> str | None:
    t = e.dxftype()
    if t in ("TEXT", "ATTRIB", "ATTDEF", "MTEXT"):
        return plain(e)
    if t == "MULTILEADER" and e.context.mtext is not None:
        return decode_dxf_unicode(e.context.mtext.default_content)
    return None


def _center(e: DXFGraphic) -> list[float]:
    """Centre of a circle/arc in drawing coordinates. Arcs on a tilted plane (3D views, exploded
    proxy graphics) store it in their own coordinate system, and show as ellipses."""
    return _pt(e.ocs().to_wcs(e.dxf.center))


def dynamic_block(e: DXFGraphic) -> str | None:
    """The dynamic block a reference to an anonymous block (*U...) shows a state of: AutoCAD
    stores each state as its own anonymous block, which points back to the definition."""
    doc = e.doc
    name = e.dxf.get("name", "")
    if doc is None or not name.startswith("*"):
        return None
    block = doc.blocks.get(name)
    record = block.block_record if block is not None else None
    if record is None or not record.has_xdata("AcDbBlockRepBTag"):
        return None
    for code, value in record.get_xdata("AcDbBlockRepBTag"):
        if code == 1005:
            owner = doc.entitydb.get(str(value).upper()) or doc.entitydb.get(str(value).lower())
            if owner is not None and owner.dxftype() == "BLOCK_RECORD":
                return owner.dxf.name
    return None


def summary(e: DXFGraphic) -> dict[str, Any]:
    """One-line description of an entity: what a person would read off the Properties panel."""
    t = e.dxftype()
    d: dict[str, Any] = {"handle": e.dxf.handle, "type": t, "layer": e.dxf.layer}
    dx = e.dxf
    try:
        if t == "LINE":
            d.update(start=_pt(dx.start), end=_pt(dx.end), length=round(dx.start.distance(dx.end), 6))
        elif t == "CIRCLE":
            d.update(center=_center(e), radius=dx.radius, diameter=2 * dx.radius)
        elif t == "ARC":
            d.update(center=_center(e), radius=dx.radius, start_angle=dx.start_angle, end_angle=dx.end_angle)
        elif t == "LWPOLYLINE":
            d.update(vertices=len(e), closed=e.closed)
            if dx.const_width:
                d["width"] = dx.const_width
        elif t == "INSERT":
            d.update(block=dx.name, insert=_pt(dx.insert), rotation=dx.rotation,
                     scale=[dx.xscale, dx.yscale])
            dynamic = dynamic_block(e)
            if dynamic:
                d["dynamic_block"] = dynamic
            atts = {a.dxf.tag: a.dxf.text for a in e.attribs}
            if atts:
                d["attributes"] = atts
        elif t in ("DIMENSION", "ARC_DIMENSION", "LARGE_RADIAL_DIMENSION"):
            d["text"] = dx.text or "<>"
            try:  # ezdxf cannot measure every dimension type (e.g. large radial / jogged)
                if t == "ARC_DIMENSION":  # ezdxf gives the angle; the dimension shows the arc length
                    raise ValueError
                m = e.get_measurement()
                d["measurement"] = round(float(m), 6) if isinstance(m, (int, float)) else _pt(m)
            except Exception:  # noqa: BLE001
                if dx.hasattr("actual_measurement"):
                    d["measurement"] = round(dx.actual_measurement, 6)
        elif t == "HATCH":
            d.update(pattern=dx.pattern_name, solid=bool(dx.solid_fill), boundaries=len(e.paths))
        elif t == "POINT":
            d.update(location=_pt(dx.location))
        elif t == TABLE:
            rows = table_rows(e)
            # writers often leave the row/column counts at 0; count the cells drawn instead
            d.update(insert=_pt(dx.insert), rows=dx.n_rows or len(rows),
                     cols=dx.n_cols or max((len(r) for r in rows), default=0))
            if rows:
                d["title"] = " | ".join(rows[0])
        txt = _text_of(e)
        if txt is not None:
            d["text"] = txt
            if dx.hasattr("insert"):
                d["insert"] = _pt(dx.insert)
            for key in ("height", "char_height"):
                if dx.is_supported(key) and dx.hasattr(key):
                    d["height"] = dx.get(key)
                    break
    except Exception as ex:  # noqa: BLE001 - descriptions are best effort
        d["note"] = f"partial: {ex}"
    return d


def detail(doc: Drawing, e: DXFGraphic) -> dict[str, Any]:
    d = summary(e)
    attribs = e.dxf.all_existing_dxf_attribs()
    d["dxf"] = {k: (_pt(v) if hasattr(v, "x") else v) for k, v in attribs.items()
                if k not in ("handle", "owner")}
    layer = doc.layers.get(e.dxf.layer) if doc.layers.has_entry(e.dxf.layer) else None
    color = e.dxf.color
    d["color"] = "ByLayer" if color == 256 else "ByBlock" if color == 0 else color
    if layer is not None and color == 256:
        d["effective_color"] = abs(layer.dxf.color)
    bb = entity_bbox(e)
    if bb:
        d["bbox"] = [list(map(lambda v: round(v, 6), bb[0])), list(map(lambda v: round(v, 6), bb[1]))]
    m = measure_entity(e)
    if m:
        d.update(m)
    if e.dxftype() == TABLE:
        d["cells"] = [" | ".join(r) for r in table_rows(e)]
    if e.dxftype() == "INSERT":
        block = doc.blocks.get(e.dxf.name)
        if block is not None:
            kinds: dict[str, int] = {}
            for be in block:
                kinds[be.dxftype()] = kinds.get(be.dxftype(), 0) + 1
            d["block_content"] = kinds
    if e.xdata:
        d["xdata_apps"] = list(e.xdata.data.keys())
    return d


# -- geometry ----------------------------------------------------------------------------
def polylines(e: DXFGraphic, depth: int = 0) -> list[np.ndarray]:
    """World-space polylines (N x 2 arrays) that trace an entity, for picking and highlighting.
    Text-like entities return their bounding box outline."""
    t = e.dxftype()
    if t in INFINITE:
        return []
    if t in ("INSERT", "DIMENSION", "MULTILEADER", "LEADER", TABLE) and depth < 4:
        out: list[np.ndarray] = []
        try:
            for ve in e.virtual_entities():
                out.extend(polylines(ve, depth + 1))
        except Exception:  # noqa: BLE001
            pass
        if t == "INSERT":
            for a in e.attribs:
                out.extend(polylines(a, depth + 1))
        if out:
            return out
    if t not in TEXTUAL:
        try:
            p = ezpath.make_path(e)
            pts = [(v.x, v.y) for v in p.flattening(distance=_flat_tol(e))]
            if len(pts) >= 2:
                return [np.asarray(pts)]
            if len(pts) == 1:
                return [np.asarray(pts * 2)]
        except (TypeError, ValueError, ezdxf.DXFError):
            pass
        except Exception:  # noqa: BLE001
            pass
        if t == "HATCH" or t == "MPOLYGON":
            try:
                return [np.asarray([(v.x, v.y) for v in p.flattening(_flat_tol(e))])
                        for p in ezpath.from_hatch(e) if len(p)]
            except Exception:  # noqa: BLE001
                pass
    if t in TEXTUAL:
        box = text_box(e)
        if box is not None:
            return [box]
    bb = entity_bbox(e)
    if bb is None:
        return []
    (x0, y0), (x1, y1) = bb
    return [np.asarray([(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)])]


def _flat_tol(e: DXFGraphic) -> float:
    bb = entity_bbox(e)
    if not bb:
        return 0.01
    size = max(bb[1][0] - bb[0][0], bb[1][1] - bb[0][1], 1e-9)
    return max(size / 500.0, 1e-9)


def _seg_distance(p: Point, pts: np.ndarray) -> float:
    if len(pts) == 1:
        return float(np.hypot(*(pts[0] - p)))
    a, b = pts[:-1], pts[1:]
    ab = b - a
    ap = np.asarray(p) - a
    denom = (ab ** 2).sum(axis=1)
    t = np.clip(np.where(denom > 0, (ap * ab).sum(axis=1) / np.where(denom > 0, denom, 1), 0), 0, 1)
    closest = a + ab * t[:, None]
    return float(np.hypot(*(closest - p).T).min())


def _inside(p: Point, pts: np.ndarray) -> bool:
    x, y = p
    xs, ys = pts[:, 0], pts[:, 1]
    xj, yj = np.roll(xs, 1), np.roll(ys, 1)
    cond = ((ys > y) != (yj > y)) & (x < (xj - xs) * (y - ys) / np.where(yj - ys == 0, 1e-30, yj - ys) + xs)
    return bool(cond.sum() % 2)


def distance(e: DXFGraphic, p: Point) -> float:
    """Distance from a point to what is drawn. Filled shapes and text count as solid."""
    t = e.dxftype()
    if t == TABLE:  # a click anywhere on a table, cell interiors included, hits it
        bb = entity_bbox(e)
        if bb and bb[0][0] <= p[0] <= bb[1][0] and bb[0][1] <= p[1] <= bb[1][1]:
            return 0.0
    shapes = polylines(e)
    if not shapes:
        return math.inf
    filled = t in TEXTUAL or t in ("SOLID", "TRACE", "WIPEOUT") or (t == "HATCH" and e.dxf.solid_fill) \
        or (t == "LWPOLYLINE" and e.dxf.const_width > 0)
    best = min(_seg_distance(p, s) for s in shapes)
    if filled and any(_inside(p, s) for s in shapes if len(s) >= 3):
        return 0.0
    if t == "LWPOLYLINE" and e.dxf.const_width > 0:
        best = max(0.0, best - e.dxf.const_width / 2)
    return best


def measure_entity(e: DXFGraphic) -> dict[str, float]:
    t = e.dxftype()
    out: dict[str, float] = {}
    try:
        if t == "CIRCLE":
            r = e.dxf.radius
            return {"length": round(2 * math.pi * r, 6), "area": round(math.pi * r * r, 6)}
        if t in ("LINE", "ARC", "LWPOLYLINE", "POLYLINE", "SPLINE", "ELLIPSE"):
            p = ezpath.make_path(e)
            pts = np.asarray([(v.x, v.y) for v in p.flattening(distance=_flat_tol(e) / 10)])
            if len(pts) >= 2:
                out["length"] = round(float(np.hypot(*np.diff(pts, axis=0).T).sum()), 6)
            closed = (t == "LWPOLYLINE" and e.closed) or (t == "POLYLINE" and e.is_closed) \
                or (t == "ELLIPSE" and abs(e.dxf.end_param - e.dxf.start_param) >= 2 * math.pi - 1e-9)
            if closed and len(pts) >= 3:
                out["area"] = round(polygon_area(pts), 6)
        if t == "HATCH":
            area = 0.0
            for p in ezpath.from_hatch(e):
                pts = np.asarray([(v.x, v.y) for v in p.flattening(_flat_tol(e) / 10)])
                if len(pts) >= 3:
                    area += polygon_area(pts)
            out["boundary_area_sum"] = round(area, 6)
    except Exception:  # noqa: BLE001
        pass
    return out


def polygon_area(pts: np.ndarray) -> float:
    x, y = pts[:, 0], pts[:, 1]
    return float(abs(np.dot(x, np.roll(y, -1)) - np.dot(y, np.roll(x, -1))) / 2)


def entity_by_handle(doc: Drawing, handle: str) -> DXFGraphic | None:
    e = doc.entitydb.get(handle.upper()) or doc.entitydb.get(handle.lower())
    return e if (isinstance(e, DXFGraphic) or (e is not None and e.dxftype() == TABLE)) and e.is_alive else None


# CADCraft's display names (as in entity_counts) and common aliases -> DXF types
_TYPE_ALIASES = {
    "2dsolid": {"SOLID"}, "3dface": {"3DFACE"}, "3dpolyline": {"POLYLINE"}, "3dsolid": {"3DSOLID"},
    "attributedefinition": {"ATTDEF"}, "attribute": {"ATTRIB"}, "blockreference": {"INSERT"},
    "block": {"INSERT"}, "multileader": {"MULTILEADER"}, "mleader": {"MULTILEADER"},
    "polyline": {"LWPOLYLINE", "POLYLINE"}, "proxy": {"ACAD_PROXY_ENTITY"}, "table": {TABLE},
    "dimension": {"DIMENSION", "ARC_DIMENSION"},
}


def type_matches(e, name: str) -> bool:
    """Whether an entity is of the type a person or CADCraft calls `name` (any case, spaces and
    underscores ignored): "Block Reference", "INSERT", "Proxy", "ACAD_PROXY_ENTITY"..."""
    key = name.lower().replace(" ", "").replace("_", "")
    t = e.dxftype()
    return key == t.lower().replace("_", "") or t in _TYPE_ALIASES.get(key, ())


def table_rows(e) -> list[list[str]]:
    """Cell texts of an ACAD_TABLE, top row first, read from its drawn MTEXT cells (empty cells
    are not drawn, so short rows have gaps closed up)."""
    try:
        cells = [v for v in e.virtual_entities() if v.dxftype() == "MTEXT"]
    except Exception:  # noqa: BLE001
        return []
    cells.sort(key=lambda m: (-m.dxf.insert.y, m.dxf.insert.x))
    rows: list[list[str]] = []
    row_y = None
    for m in cells:
        y, tol = m.dxf.insert.y, m.dxf.get("char_height", 1.0) * 0.5
        if row_y is None or abs(y - row_y) > tol:
            rows.append([])
            row_y = y
        rows[-1].append(plain(m).replace("\n", " "))
    return rows


def plan_viewports(doc: Drawing, layout: str) -> Iterable[Any]:
    """Viewports of a paper-space layout that show model space as a plan view (looking down the
    z axis), which maps paper to model coordinates by scale, rotation and offset."""
    for vp in space(doc, layout).query("VIEWPORT"):
        dx = vp.dxf
        if dx.get("id", 0) == 1 or dx.get("status", 1) <= 0:
            continue  # the sheet itself, or switched off
        direction = dx.get("view_direction_vector", (0, 0, 1))
        if abs(direction[0]) > 1e-9 or abs(direction[1]) > 1e-9 or direction[2] <= 0:
            continue
        yield vp


def viewport_at(doc: Drawing, layout: str, p: Point):
    """The plan viewport that shows model space at paper point `p` (the smallest one if several
    overlap), or None."""
    best, best_area = None, math.inf
    for vp in plan_viewports(doc, layout):
        dx = vp.dxf
        w, h = dx.width, dx.height
        if abs(p[0] - dx.center.x) <= w / 2 and abs(p[1] - dx.center.y) <= h / 2 and w * h < best_area:
            best, best_area = vp, w * h
    return best


def box_through(bb: BBox, m: np.ndarray) -> BBox:
    """A model-space box as the paper-space box it covers through a viewport (matrix `m`)."""
    corners = transform(np.asarray([bb[0], (bb[1][0], bb[0][1]), bb[1], (bb[0][0], bb[1][1])]), m)
    (x0, y0), (x1, y1) = corners.min(axis=0), corners.max(axis=0)
    return (float(x0), float(y0)), (float(x1), float(y1))


def model_to_paper(vp) -> np.ndarray:
    """3x3 matrix taking model-space [x, y, 1] rows to paper space through a viewport."""
    m = vp.get_transformation_matrix()
    r = [list(row) for row in m.rows()]
    return np.asarray([[r[0][0], r[0][1], 0], [r[1][0], r[1][1], 0], [r[3][0], r[3][1], 1]])


def transform(pts: np.ndarray, m: np.ndarray) -> np.ndarray:
    return (np.c_[pts[:, :2], np.ones(len(pts))] @ m)[:, :2]


def viewport_box(vp) -> BBox:
    c, w, h = vp.dxf.center, vp.dxf.width, vp.dxf.height
    return (c.x - w / 2, c.y - h / 2), (c.x + w / 2, c.y + h / 2)


def clip(pts: np.ndarray, box: BBox) -> list[np.ndarray]:
    """Parts of a polyline inside a rectangle (Liang-Barsky on every segment)."""
    (x0, y0), (x1, y1) = box
    parts: list[list] = []
    cur: list = []
    for (ax, ay), (bx, by) in zip(pts[:-1], pts[1:]):
        dx, dy = bx - ax, by - ay
        t0, t1 = 0.0, 1.0
        for pq, qq in ((-dx, ax - x0), (dx, x1 - ax), (-dy, ay - y0), (dy, y1 - ay)):
            if pq == 0:
                if qq < 0:
                    t0, t1 = 1.0, 0.0
                    break
                continue
            t = qq / pq
            if pq < 0:
                t0 = max(t0, t)
            else:
                t1 = min(t1, t)
        if t0 > t1:
            if cur:
                parts.append(cur)
                cur = []
            continue
        a, b = (ax + t0 * dx, ay + t0 * dy), (ax + t1 * dx, ay + t1 * dy)
        if not cur or cur[-1] != a:
            if cur:
                parts.append(cur)
            cur = [a]
        cur.append(b)
        if t1 < 1.0:
            parts.append(cur)
            cur = []
    if cur:
        parts.append(cur)
    return [np.asarray(c) for c in parts if len(c) >= 2]


def space(doc: Drawing, layout: str = "Model"):
    """Model space, or the paper-space layout of that name."""
    return doc.modelspace() if layout.lower() == "model" else doc.layouts.get(layout)


# -- the text a screen shows ---------------------------------------------------------------
# A row of screen_texts: (handle, layers, text, height, (x0, y0, x1, y1)). The handle is what a
# click selects (the block reference, dimension, leader or table the text belongs to); every
# layer of the row must be visible for the text to show; the height is in drawing units.
TextRow = tuple[str, tuple[str, ...], str, float, tuple[float, float, float, float]]
_TEXT_HOSTS = ("DIMENSION", "ARC_DIMENSION", "LARGE_RADIAL_DIMENSION", "MULTILEADER")
_BLOCK_DEPTH = 6  # nested block references followed this deep


def _one_line(s: str) -> str:
    """Text as it reads: runs of spaces closed up, columns set with tabs (a parts list in an
    MTEXT) separated by " | ", empty lines dropped, line breaks kept."""
    lines = (" | ".join(" ".join(col.split()) for col in line.split("\t") if col.strip())
             for line in s.replace("\r", "").split("\n"))
    return "\n".join(line for line in lines if line)


def _height(e: DXFGraphic) -> float:
    if e.dxftype() == "MTEXT":
        return max(_paragraph_heights(e.text, e.dxf.char_height) or [e.dxf.char_height])
    return float(e.dxf.get("height", 0.0))


def _shown(e: DXFGraphic) -> bool:
    if e.dxf.get("invisible", 0):
        return False
    return not (e.dxftype() == "ATTRIB" and e.is_invisible)


def layer_in(layer: str, parent: str | None) -> str:
    """The layer an entity in a block shows on: layer 0 takes the block reference's layer."""
    return parent if layer == "0" and parent else layer


def block_layers(doc: Drawing, name: str, memo: dict[str, frozenset[str]]) -> frozenset[str]:
    """Layers a block draws on, nested blocks included; "0" stands for the layer of the block
    reference (what is on layer 0 in a block shows on the reference's layer)."""
    if name not in memo:
        memo[name] = frozenset()  # a block that contains itself ends here
        blk = doc.blocks.get(name)
        out: set[str] = set()
        for e in blk if blk is not None else ():
            if e.dxftype() == "ATTDEF" or not _shown(e):
                continue
            layer = e.dxf.layer
            out.add(layer)
            if e.dxftype() == "INSERT":
                out |= {layer_in(inner, layer) for inner in block_layers(doc, e.dxf.name, memo)}
                out |= {layer_in(a.dxf.layer, layer) for a in e.attribs if _shown(a)}
        memo[name] = frozenset(out)
    return memo[name]


def _bulged_box(xs, ys, bulges, closed: bool, pad: float) -> tuple[float, float, float, float]:
    """A box around a polyline whose segments may be arcs (bulge: tan of a quarter of the
    arc's angle): an arc stays within its sagitta, |bulge| x half the chord, of its chord's box.
    Plain Python: most polylines have two to five vertices, too few for numpy to pay."""
    x0, y0, x1, y1 = min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad
    n = len(xs)
    if n > 1 and any(bulges):
        for i in range(n if closed else n - 1):
            b = bulges[i]
            if b:
                j = (i + 1) % n
                s = abs(b) * math.hypot(xs[j] - xs[i], ys[j] - ys[i]) / 2 + pad
                x0, x1 = min(x0, min(xs[i], xs[j]) - s), max(x1, max(xs[i], xs[j]) + s)
                y0, y1 = min(y0, min(ys[i], ys[j]) - s), max(y1, max(ys[i], ys[j]) + s)
    return x0, y0, x1, y1


def _quick_box(e: DXFGraphic, k: str) -> tuple[float, float, float, float] | None:
    """A box around the simplest entities drawn flat (it may be a little larger than what they
    draw: an arc's whole circle), read straight from their data; None for the rest, which
    ezdxf's bounding box measures (some thousand times slower: a board has 200 000 tracks)."""
    if k not in ("LWPOLYLINE", "LINE", "CIRCLE", "ARC", "POINT", "SOLID", "TRACE", "HATCH"):
        return None
    ex = e.dxf.get("extrusion")
    if ex is not None and (abs(ex[0]) > 1e-9 or abs(ex[1]) > 1e-9 or ex[2] <= 0):
        return None  # drawn in a tilted or mirrored plane
    if k == "LWPOLYLINE":
        v = e.lwpoints.values.reshape(-1).tolist()  # x y start-width end-width bulge, vertex after vertex
        if not v:
            return None
        w = max(max(v[2::5]), max(v[3::5]), e.dxf.get("const_width", 0) or 0) / 2
        return _bulged_box(v[0::5], v[1::5], v[4::5], e.closed, w)
    if k == "HATCH":
        boxes = []
        for path in e.paths:
            if hasattr(path, "vertices"):  # a polyline path: x y bulge
                v = path.vertices
                if len(v):
                    boxes.append(_bulged_box([p[0] for p in v], [p[1] for p in v], [p[2] for p in v], True, 0.0))
                continue
            for edge in path.edges:
                t = type(edge).__name__
                if t == "LineEdge":
                    (ax, ay), (bx, by) = (edge.start.x, edge.start.y), (edge.end.x, edge.end.y)
                    boxes.append((min(ax, bx), min(ay, by), max(ax, bx), max(ay, by)))
                elif t == "ArcEdge":
                    x, y, r = edge.center.x, edge.center.y, abs(edge.radius)
                    boxes.append((x - r, y - r, x + r, y + r))
                elif t == "EllipseEdge":
                    x, y, r = edge.center.x, edge.center.y, math.hypot(edge.major_axis.x, edge.major_axis.y)
                    boxes.append((x - r, y - r, x + r, y + r))
                else:  # a spline lies within its control points (or runs through its fit points)
                    pts = [(p.x, p.y) for p in [*edge.control_points, *edge.fit_points]]
                    if not pts:
                        return None
                    boxes.append((min(p[0] for p in pts), min(p[1] for p in pts),
                                  max(p[0] for p in pts), max(p[1] for p in pts)))
        if not boxes:
            return None
        b = np.asarray(boxes, dtype=float)
        return float(b[:, 0].min()), float(b[:, 1].min()), float(b[:, 2].max()), float(b[:, 3].max())
    if k == "LINE":
        (ax, ay, _), (bx, by, _) = e.dxf.start, e.dxf.end
        return min(ax, bx), min(ay, by), max(ax, bx), max(ay, by)
    if k in ("CIRCLE", "ARC"):
        (x, y, _), r = e.dxf.center, abs(e.dxf.radius)
        return x - r, y - r, x + r, y + r
    if k == "POINT":
        x, y, _ = e.dxf.location
        return x, y, x, y
    pts = [e.dxf.get(n) for n in ("vtx0", "vtx1", "vtx2", "vtx3")]
    xs = [p[0] for p in pts if p is not None]
    ys = [p[1] for p in pts if p is not None]
    return min(xs), min(ys), max(xs), max(ys)


def layer_boxes(doc: Drawing, layout: str = "Model", skip: frozenset[str] | set[str] = frozenset(),
                cancel: threading.Event | None = None
                ) -> tuple[np.ndarray, list[tuple[str, ...]], list[str]]:
    """The box of every object a space draws (x0, y0, x1, y1 rows), the layers each shows on
    (its own, and for a block reference each layer its block draws on) and its handle. Objects
    in `skip`, flagged invisible, or without a box (nothing drawn, infinite lines) are left out."""
    cache = ezbbox.Cache()
    memo: dict[str, frozenset[str]] = {}
    boxes: list[tuple[float, float, float, float]] = []
    shows: list[tuple[str, ...]] = []
    handles: list[str] = []
    for i, e in enumerate(space(doc, layout)):
        if cancel is not None and not i % 500 and cancel.is_set():
            raise Cancelled
        k = e.dxftype()
        if e.dxf.handle in skip or k in INFINITE or not _shown(e):
            continue
        try:
            box = _quick_box(e, k)
            if box is not None:
                bb = ((box[0], box[1]), (box[2], box[3]))
            elif k in TEXTUAL or k == TABLE:
                bb = entity_bbox(e)
            else:
                one = ezbbox.extents([e], fast=True, cache=cache)
                bb = ((one.extmin.x, one.extmin.y), (one.extmax.x, one.extmax.y)) if one.has_data else None
        except Exception:  # noqa: BLE001 - geometry ezdxf cannot compute: not counted
            continue
        if bb is None:
            continue
        layer = e.dxf.layer
        here = {layer}
        if k == "INSERT":
            here |= {layer_in(inner, layer) for inner in block_layers(doc, e.dxf.name, memo)}
            here |= {layer_in(a.dxf.layer, layer) for a in e.attribs if _shown(a)}
        boxes.append((bb[0][0], bb[0][1], bb[1][0], bb[1][1]))
        shows.append(tuple(sorted(here)))
        handles.append(e.dxf.handle)
    return np.asarray(boxes, dtype=float).reshape(-1, 4), shows, handles


# What an object draws on a layer, to tell whether it crosses a box: its lines (N x 2 arrays)
# and the areas it fills (each a list of rings, filled by the even-odd rule). outline() gives
# None when that is not known (geometry ezdxf cannot trace, or too much of it): its box stands in.
Outline = tuple[list[np.ndarray], list[list[np.ndarray]]]
OUTLINE_POINTS = 50_000  # points an outline is traced with at most
_EXPLODED = ("INSERT", "LEADER", "MLINE", TABLE, *_TEXT_HOSTS)


def outline(e: DXFGraphic) -> dict[str, Outline] | None:
    """What an object draws, by the layer each part shows on: a block reference's parts on
    their own layers (layer 0 in the block: the reference's), anything else all on its own."""
    parts: dict[str, tuple[list[np.ndarray], list[list[np.ndarray]]]] = {}
    budget = [OUTLINE_POINTS]

    class TooBig(Exception):
        pass

    def keep(layer: str, rings: list[np.ndarray], filled: bool) -> None:
        budget[0] -= sum(len(r) for r in rings)
        if budget[0] < 0:
            raise TooBig
        lines, fills = parts.setdefault(layer, ([], []))
        lines.extend(rings)
        if filled:
            fills.append([r for r in rings if len(r) >= 3])

    def walk(x: DXFGraphic, depth: int, layer: str) -> bool:
        k = x.dxftype()
        if k in INFINITE or not _shown(x):
            return True
        if k in _EXPLODED:
            if depth >= _BLOCK_DEPTH or (k == "INSERT" and x.mcount > 1):
                return False
            split = k == "INSERT"  # a block's parts show on their layers; a dimension's on its own
            for v in x.virtual_entities():
                if not walk(v, depth + 1, layer_in(v.dxf.layer, layer) if split else layer):
                    return False
            if k == "INSERT":
                return all(walk(a, depth + 1, layer_in(a.dxf.layer, layer)) for a in x.attribs)
            return True
        if k in TEXTUAL:
            box = text_box(x)
            if box is None:
                return False
            keep(layer, [box], True)
            return True
        if k in ("POINT", "SHAPE"):
            bb = entity_bbox(x)
            if bb is None:
                return False
            keep(layer, [np.asarray([bb[0], bb[1]])], False)
            return True
        # anything else ezdxf traces as a path (3D solids, meshes and the like it does not: their box stands in)
        paths = list(ezpath.from_hatch(x)) if k in ("HATCH", "MPOLYGON") else [ezpath.make_path(x)]
        tol = _flat_tol(x)
        rings = [r for r in (np.asarray([(v.x, v.y) for v in sub.flattening(distance=tol)]).reshape(-1, 2)
                             for p in paths for sub in p.sub_paths()) if len(r)]
        if not rings:
            return False
        filled = k in ("SOLID", "TRACE", "WIPEOUT", "IMAGE", "HATCH", "MPOLYGON") \
            or (k == "LWPOLYLINE" and x.dxf.const_width > 0)
        keep(layer, rings, filled)
        return True

    try:
        return parts if walk(e, 0, e.dxf.layer) else None
    except Exception:  # noqa: BLE001 - too big, or geometry ezdxf cannot trace: the box stands in
        return None


def crosses(shape: Outline, box: BBox) -> bool:
    """Whether what an outline draws shows in a box: a line passes through it, or the box lies
    in a filled area."""
    lines, fills = shape
    (x0, y0), (x1, y1) = box
    corners = np.asarray([(x0, y0), (x1, y0), (x1, y1), (x0, y1)])
    for pts in lines:
        if ((pts[:, 0] >= x0) & (pts[:, 0] <= x1) & (pts[:, 1] >= y0) & (pts[:, 1] <= y1)).any():
            return True
        a, b = pts[:-1], pts[1:]
        near = ((np.minimum(a[:, 0], b[:, 0]) <= x1) & (np.maximum(a[:, 0], b[:, 0]) >= x0)
                & (np.minimum(a[:, 1], b[:, 1]) <= y1) & (np.maximum(a[:, 1], b[:, 1]) >= y0))
        if not near.any():
            continue
        a, b = a[near], b[near]
        d = b - a
        # the segment's line has corners of the box on both sides (or through one): it crosses
        side = d[:, None, 0] * (corners[None, :, 1] - a[:, None, 1]) - d[:, None, 1] * (corners[None, :, 0] - a[:, None, 0])
        if ((side.min(axis=1) <= 0) & (side.max(axis=1) >= 0)).any():
            return True
    centre = ((x0 + x1) / 2, (y0 + y1) / 2)
    for rings in fills:
        if rings and sum(_inside(centre, r) for r in rings) % 2:
            return True
    return False


def screen_texts(doc: Drawing, layout: str = "Model", cancel: threading.Event | None = None) -> list[TextRow]:
    """Every text a space draws, where it is drawn: TEXT and MTEXT, block attributes, the fixed
    text inside blocks (title blocks, tags; nested blocks too), dimension values, multileader
    text, and tables one row at a time (cells joined with " | ")."""
    rows: list[TextRow] = []
    has_text: dict[str, bool] = {}

    def block_has_text(name: str) -> bool:
        if name not in has_text:
            has_text[name] = False  # a block that contains itself ends here
            blk = doc.blocks.get(name)
            if blk is not None:
                has_text[name] = any(
                    e.dxftype() in ("TEXT", "MTEXT", TABLE, *_TEXT_HOSTS)
                    or (e.dxftype() == "INSERT" and (bool(e.attribs) or block_has_text(e.dxf.name)))
                    for e in blk)
        return has_text[name]

    def add(e: DXFGraphic, handle: str, layers: tuple[str, ...]) -> None:
        if not _shown(e):
            return
        text = _one_line(_text_of(e) or "")
        if not text:
            return
        bb = entity_bbox(e)
        if bb is None:
            return
        (x0, y0), (x1, y1) = bb
        rows.append((handle, layers, text, _height(e), (x0, y0, x1, y1)))

    def table(e: DXFGraphic, handle: str, layers: tuple[str, ...]) -> None:
        try:
            cells = [v for v in e.virtual_entities() if v.dxftype() == "MTEXT"]
        except Exception:  # noqa: BLE001
            return
        cells.sort(key=lambda m: (-m.dxf.insert.y, m.dxf.insert.x))
        line: list[DXFGraphic] = []

        def flush() -> None:
            parts = [t for t in (_one_line(plain(m)).replace("\n", " ") for m in line) if t]
            boxes = [b for b in (entity_bbox(m) for m in line) if b]
            if parts and boxes:
                rows.append((handle, layers, " | ".join(parts), max(m.dxf.char_height for m in line),
                             (min(b[0][0] for b in boxes), min(b[0][1] for b in boxes),
                              max(b[1][0] for b in boxes), max(b[1][1] for b in boxes))))

        for m in cells:
            if line and abs(m.dxf.insert.y - line[0].dxf.insert.y) > m.dxf.char_height * 0.5:
                flush()
                line = []
            line.append(m)
        if line:
            flush()

    def host(e: DXFGraphic, handle: str, layers: tuple[str, ...], layer: str) -> None:
        """Text a dimension or multileader draws (its value as shown, overrides included)."""
        try:
            parts = list(e.virtual_entities())
        except Exception:  # noqa: BLE001
            return
        for v in parts:
            if v.dxftype() in ("TEXT", "MTEXT"):
                vl = layer_in(v.dxf.layer, layer)
                add(v, handle, layers if vl in layers else layers + (vl,))

    def block(ref: DXFGraphic, handle: str, layers: tuple[str, ...], layer: str, depth: int) -> None:
        if depth > _BLOCK_DEPTH or not block_has_text(ref.dxf.name):
            return
        try:
            refs = list(ref.multi_insert()) if ref.mcount > 1 else [ref]
            parts = [v for r in refs for v in r.virtual_entities()]
        except Exception:  # noqa: BLE001 - e.g. a block scaled unevenly that ezdxf cannot transform
            return
        for v in parts:
            if not _shown(v):
                continue
            vl = layer_in(v.dxf.layer, layer)
            here = layers if vl in layers else layers + (vl,)
            k = v.dxftype()
            if k in ("TEXT", "MTEXT"):
                add(v, handle, here)
            elif k == "INSERT":
                for a in v.attribs:
                    al = layer_in(a.dxf.layer, vl)
                    add(a, handle, here if al in here else here + (al,))
                block(v, handle, here, vl, depth + 1)
            elif k in _TEXT_HOSTS:
                host(v, handle, here, vl)
            elif k == TABLE:
                table(v, handle, here)

    for i, e in enumerate(space(doc, layout)):
        if cancel is not None and not i % 500 and cancel.is_set():
            raise Cancelled
        if not _shown(e):
            continue
        k, layer = e.dxftype(), e.dxf.layer
        if k in ("TEXT", "MTEXT"):
            add(e, e.dxf.handle, (layer,))
        elif k == "INSERT":
            for a in e.attribs:  # attributes are entities of their own: a click selects them
                al = layer_in(a.dxf.layer, layer)
                add(a, a.dxf.handle, (layer,) if al == layer else (layer, al))
            block(e, e.dxf.handle, (layer,), layer, 0)
        elif k in _TEXT_HOSTS:
            host(e, e.dxf.handle, (layer,), layer)
        elif k == TABLE:
            table(e, e.dxf.handle, (layer,))
    return rows
