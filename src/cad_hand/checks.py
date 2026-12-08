"""The checks every write passes before cad-hand lets it reach the drawing.

1. untouched: every record the edit did not touch keeps its bytes and its place, and so does
   every header variable the edit did not change.
2. view: CADCraft reads the result as the state it edited (its save of the edit and the result,
   both read back from file).
3. declared: ezdxf, which shares no code with CADCraft or the splice, finds no change the
   splice did not declare, and finds no more faults in the result than in the original.

write() runs the splice and the checks; a record that fails check 2 is spliced again taking
the changed parts from CADCraft whole (see splice.splice).
"""

from __future__ import annotations

import contextlib
import io
import math
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

import ezdxf

from . import splice

_ANON = re.compile(r"^(?:BLK:|BR:|EBLK:)?ANON\((.*)\)(?:#.*)?$")  # key of what an anonymous block's user is


@dataclass
class Outcome:
    data: bytes | None = None
    report: splice.Report | None = None
    refused: str | None = None
    untouched: list[str] = field(default_factory=list)  # check 1: what moved or changed
    view: list[tuple] = field(default_factory=list)  # check 2: what CADCraft reads differently
    undeclared: list[str] = field(default_factory=list)  # check 3: handles ezdxf saw change
    diff_entities: int = 0  # check 3: entities ezdxf saw change
    order: list[str] = field(default_factory=list)  # check 3: where ezdxf draws in another order
    order_checked: bool = False  # the draw order was checked (the edit wrote a SORTENTSTABLE)
    audit: tuple[int, int] = (0, 0)  # ezdxf audit errors: original, result
    second_pass: list[str] = field(default_factory=list)
    seconds: dict[str, float] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.refused is None and not (self.untouched or self.view or self.undeclared or self.order) \
            and self.audit[1] <= self.audit[0]

    def why(self) -> str:
        if self.refused:
            return self.refused
        out = []
        if self.untouched:
            out.append(f"records the edit did not touch changed: {', '.join(self.untouched[:5])}")
        if self.view:
            out.append("CADCraft reads the result differently: "
                       + "; ".join(f"{b[0]} {b[2]} {b[1]}" for b in self.view[:5]))
        if self.undeclared:
            out.append(f"ezdxf sees changes nobody declared: {', '.join(self.undeclared[:5])}")
        if self.order:
            out.append(f"ezdxf draws in another order than CADCraft: {', '.join(self.order[:5])}")
        if self.audit[1] > self.audit[0]:
            out.append(f"ezdxf finds {self.audit[1]} faults in the result, {self.audit[0]} in the original")
        return "; ".join(out)


def _raw(d: splice.Dxf, r: splice.Rec) -> bytes:
    return d.nl.join(d.lines[2 * r.first:2 * r.last])


def _vars(d: splice.Dxf, canonical: bool) -> dict[bytes, object]:
    r = d.by_key.get("SEC:HEADER")
    if r is None:
        return {}
    tags = d.tags(r)
    out: dict[bytes, object] = {}
    for k, s, e in splice.segments(tags, "SECTION"):
        if k[0] == "VAR":
            out[k[1]] = tuple((c, cv) for c, cv, _v, _l in tags[s:e]) if canonical else \
                b"".join(line + v for _c, _cv, v, line in tags[s:e])
    return out


def untouched(od: splice.Dxf, bd: splice.Dxf, td: splice.Dxf, rd: splice.Dxf, rep: splice.Report) -> list[str]:
    """Check 1: keys of records (and header variables) the edit left alone that differ between
    the original (od) and the result (rd); bd and td are CADCraft's saves before and after."""
    splice.align_anon(rd, od)
    touched = {k for k, _t, _h in rep.added + rep.removed + rep.changed}
    bad = [r.key for r in od.recs if r.key not in touched and r.key != "SEC:HEADER"
           and (r.key not in rd.by_key or _raw(od, r) != _raw(rd, rd.by_key[r.key]))]
    keep = [r.key for r in od.recs if r.key not in touched]
    kept = set(keep)
    if [r.key for r in rd.recs if r.key in kept] != keep and not bad:
        bad.append("(the order of untouched records)")
    # header variables: those the edit did not change keep their bytes
    bv, tv = _vars(bd, True), _vars(td, True)
    ov, rv = _vars(od, False), _vars(rd, False)
    for name, raw in ov.items():
        if name in splice.DERIVED_VARS or bv.get(name) != tv.get(name):
            continue
        if rv.get(name) != raw:
            bad.append(f"header {name.decode('latin-1')}")
    return bad


def _as_read(cc, src: Path, dst: Path) -> None:
    """Save to dst what CADCraft reads in src, in a document of its own that is closed again:
    the drawing being edited stays as it is, and stays the active one."""
    opened = cc.call("open", {"path": str(src)}).json() or {}
    index = int(opened.get("index") or 0) if isinstance(opened, dict) else 0
    try:
        cc.call("save", {"path": str(dst)})
    finally:
        if index > 1:
            cc.execute("close", {"index": index})
            cc.execute("document.switch", {"index": index - 1})


def view(cc, theirs: Path, result: Path, bd: splice.Dxf, od: splice.Dxf) -> list[tuple]:
    """Check 2. cc is the CADCraft session that made the edit."""
    tview = theirs.with_suffix(".view.dxf")
    if not tview.exists() or tview.stat().st_mtime < theirs.stat().st_mtime:
        _as_read(cc, theirs, tview)
    rview = result.with_suffix(".view.dxf")
    _as_read(cc, result, rview)
    return splice.compare_views(splice.Dxf(tview.read_bytes()), splice.Dxf(rview.read_bytes()), bd, od)


def declared(original: Path, result: Path, rep: splice.Report, od: splice.Dxf | None = None,
             rd: splice.Dxf | None = None) -> tuple[list[str], int, tuple[int, int]]:
    """Check 3: (handles ezdxf saw change that were not declared, entities it saw change,
    audit errors in the original and the result). od and rd are the two files already split,
    if they are at hand. Raises splice.SpliceError when ezdxf cannot read the result."""
    from cad_core import deep, diff
    with contextlib.redirect_stdout(io.StringIO()):
        old, _ = deep.load(original)
        try:
            new, _ = deep.load(result)
        except Exception as e:  # noqa: BLE001 - any failure to read is the finding
            raise splice.SpliceError(f"ezdxf cannot read the result ({type(e).__name__}: {e})") from None
    box = deep.extents(old.modelspace()) or ((0, 0), (1, 1))
    (x0, y0), (x1, y1) = box[0][:2], box[1][:2]
    changes, _same = diff.compare(new, old, max(math.hypot(x1 - x0, y1 - y0) * 1e-9, 1e-12))
    # handles are hex, so their case says nothing: the splice reads them in uppercase, ezdxf as
    # the file writes them (some exporters write lowercase)
    seen = {(c.handle or c.baseline_handle or "").upper() for c in changes}
    od = od or splice.Dxf(original.read_bytes())
    rd = rd or splice.Dxf(result.read_bytes())
    said = {h.upper() for _k, _t, h in rep.added + rep.removed + rep.changed if h}
    # a change inside an anonymous block shows as a change of the entity that uses it (a
    # dimension whose geometry block was drawn again)
    for k, _t, _h in rep.added + rep.removed + rep.changed:
        while (m := _ANON.match(k)) is not None:
            k = m.group(1)
            r = od.by_key.get(k) or rd.by_key.get(k)
            if r is not None and r.handle:
                said.add(r.handle.upper())
    groups = {h.upper(): {x.upper() for x in xs} for h, xs in splice.linked(od, rd).items()}
    said |= {x for h in said for x in groups.get(h, ())}
    return sorted(seen - said), len(seen), (len(old.audit().errors), len(new.audit().errors))


def draw_order(result: Path, theirs: Path, base: Path | None = None, original: Path | None = None) -> list[str]:
    """Check 3, draw order: the layouts and named blocks whose entities ezdxf draws (by their
    SORTENTSTABLE) in another order in the result than the edit left them in. CADCraft writes no
    SORTENTSTABLE; it lists each container's entities in drawing order, so where the edit added
    entities or reordered them that order is theirs. Where it did neither (base and theirs list
    the same order), and base and original are given, it is the order ezdxf draws the original
    in: an original without a SORTENTSTABLE whose entities are not in handle order is drawn by
    handle, and an edit elsewhere must not change that."""
    from ezdxf import reorder

    def orders(path: Path, drawn: bool) -> dict[str, list[str]]:
        doc, out = ezdxf.readfile(path), {}
        spaces = [(f"layout {x.name}", x) for x in doc.layouts] + \
            [(f"block {b.name}", b) for b in doc.blocks if not b.name.startswith("*")]
        for name, space in spaces:
            seq = reorder.ascending(space, space.get_redraw_order()) if drawn else space
            out[name] = [e.dxf.handle for e in seq]
        return out
    with contextlib.redirect_stdout(io.StringIO()):
        mine, cc = orders(result, True), orders(theirs, False)
        before, was = (orders(base, False), orders(original, True)) if base and original else ({}, {})
    bad = []
    for name, hs in cc.items():
        want, b = hs, before.get(name)
        if b is not None and name in was:
            now = set(hs)
            if now <= set(b) and [h for h in b if h in now] == hs:  # the edit left this order alone
                want = [h for h in was[name] if h in now]
        both = set(want) & set(mine.get(name, ()))
        if [h for h in want if h in both] != [h for h in mine.get(name, ()) if h in both]:
            bad.append(name)
    return bad


def write(cc, original: Path, base: Path, theirs: Path, result: Path) -> Outcome:
    """Splice CADCraft's edit (its saves base and theirs) into original, write the result to
    result and check it. The result is only good when the outcome is ok."""
    out = Outcome()
    O, B, T = original.read_bytes(), base.read_bytes(), theirs.read_bytes()
    t0 = time.perf_counter()
    try:
        s = splice.Splicer(O, B, T)
        data, rep = s.run(), s.report
    except splice.SpliceError as e:
        out.refused = str(e)
        return out
    out.seconds["splice"] = time.perf_counter() - t0
    result.write_bytes(data)
    t0 = time.perf_counter()
    bad = view(cc, theirs, result, s.B, s.O)
    if bad:
        out.second_pass = sorted({b[1] for b in bad})
        try:
            s = splice.Splicer(O, B, T, set(out.second_pass))
            data, rep = s.run(), s.report
        except splice.SpliceError as e:
            out.refused = f"(second pass) {e}"
            return out
        result.write_bytes(data)
        bad = view(cc, theirs, result, s.B, s.O)
    out.seconds["check 2"] = time.perf_counter() - t0
    out.data, out.report, out.view = data, rep, bad
    t0 = time.perf_counter()
    rd = splice.Dxf(data, "the result")
    out.untouched = untouched(s.O, s.B, s.T, rd, rep)
    out.seconds["check 1"] = time.perf_counter() - t0
    t0 = time.perf_counter()
    try:
        out.undeclared, out.diff_entities, out.audit = declared(original, result, rep, s.O, rd)
        if any(t == "SORTENTSTABLE" for _k, t, _h in rep.added + rep.changed):
            out.order = draw_order(result, theirs, base, original)
            out.order_checked = True
    except splice.SpliceError as e:
        try:
            with contextlib.redirect_stdout(io.StringIO()):  # stdout may be the MCP connection
                ezdxf.readfile(theirs)
            own = "CADCraft's own save reads fine"
        except Exception:  # noqa: BLE001
            own = "CADCraft's own save fails the same way"
        out.refused = f"{e}; {own}"
    out.seconds["check 3"] = time.perf_counter() - t0
    return out
