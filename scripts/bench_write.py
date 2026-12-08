"""Measure what cad-hand's writer keeps that CADCraft's own save does not, and write
docs/write-benchmark.md. Each row makes one edit through CADCraft, then compares two ways of
writing it: CADCraft's save of the edited drawing, and cad-hand's splice of the same edit into
the original file (with its three checks). Nothing is scored by hand.

    runtime/python/python -I scripts/fetch_samples.py      # the public test drawings
    runtime/python/python -I scripts/bench_write.py         # add --large for a 200,000-entity drawing
"""

from __future__ import annotations

import contextlib
import io
import platform
import random
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from cad_core.cadcraft import CadCraft  # noqa: E402
from cad_hand import __version__, checks, splice  # noqa: E402

SAMPLES = ROOT / "samples"
FILES = [  # (path, what it is)
    (SAMPLES / "dxf/apartment.dxf", "CADCraft example apartment"),
    (SAMPLES / "dxf/ezdxf_uncommon.dxf", "ezdxf uncommon entities (proxies, fields, ACIS data)"),
    (SAMPLES / "dxf/ezdxf_acad_table.dxf", "ezdxf table with block references"),
    (SAMPLES / "dxf/ezdxf_3dsolids.dxf", "ezdxf 3D solids"),
    (SAMPLES / "dxf/ezdxf_dimension_in_block.dxf", "ezdxf dimensions in blocks"),
    (SAMPLES / "dxf/ezdxf_attribs.dxf", "ezdxf inserts with attributes"),
    (SAMPLES / "dxf/ezdxf_xclip.dxf", "ezdxf clipped block references"),
    (SAMPLES / "dxf/ezdxf_hatches.dxf", "ezdxf hatches"),
    (SAMPLES / "dxf/ezdxf_mtext_columns.dxf", "ezdxf MTEXT columns (R2018)"),
    (SAMPLES / "pcb-dxf/kicad_oracle_all_layers.dxf", "KiCad board export (R12-style header)"),
    (ROOT / "tests/fixtures/cjk_mixed.dxf", "cad-eye fixture, CJK text"),
    (ROOT / "tests/fixtures/sheet_layout.dxf", "cad-eye fixture, sheet with viewports"),
    (SAMPLES / "mech/nist_chopper_bowl.dxf", "NIST I-DEAS export"),
]
ROWS: list[dict] = []


# ---- edits: each runs on the open drawing; False when the drawing has nothing to run it on ----
def e_move(cc, rows):
    if not rows:
        return False
    cc.execute("move", {"handles": [rows[0]["handle"]], "delta": [5, 0]})


def e_erase(cc, rows):
    if len(rows) < 2:
        return False
    cc.execute("erase", {"handles": [e["handle"] for e in rows[::2]]})


def e_add(cc, rows):
    cc.execute("line", {"points": [[0, 0], [100, 50]]})
    cc.execute("circle", {"center": [10, 10], "radius": 3})
    cc.execute("arc", {"center": [0, 0], "radius": 7, "start": 10, "end": 120})
    cc.execute("pline", {"vertices": [[0, 0], [10, 0], {"p": [10, 10], "bulge": 0.4}, [0, 10]], "closed": True})
    cc.execute("spline", {"fit": [[0, 0], [5, 4], [10, 0], [15, 3]]})
    cc.execute("text", {"at": [0, -10], "text": "cad-hand 文字", "height": 2.5})


def e_rename(cc, rows):
    layers = sorted({e.get("layer") for e in rows if e.get("layer") not in (None, "0")})
    if not layers:
        return False
    cc.execute("layer.set", {"name": layers[0], "newName": layers[0] + "_RENAMED"})


def e_block(cc, rows):
    if len(rows) < 3:
        return False
    cc.execute("block", {"name": "HAND_BLOCK", "base": [0, 0], "handles": [e["handle"] for e in rows[:3]]})
    cc.execute("insert", {"name": "HAND_BLOCK", "at": [200, 200], "rotation": 30})


def e_order(cc, rows):
    if len(rows) < 2:
        return False
    cc.execute("draworder", {"handles": [rows[-1]["handle"]], "order": "back"})


EDITS = [("move one entity", e_move), ("erase every other entity", e_erase), ("add six entities", e_add),
         ("rename a layer", e_rename), ("make a block of three, insert it", e_block),
         ("send one entity to the back", e_order)]


def ents(cc) -> list[dict]:
    r = cc.call("query_entities", {"limit": 1_000_000}).json()
    return r.get("entities", r) if isinstance(r, dict) else r


def raw(d: splice.Dxf, r: splice.Rec) -> bytes:
    return d.nl.join(d.lines[2 * r.first:2 * r.last])


def kept(original: bytes, out: bytes, touched: set[str]) -> tuple[int, int, Counter]:
    """Of the original's records the edit left alone: how many the output has byte for byte,
    how many in all, and what kinds the output does not have at all."""
    od, xd = splice.Dxf(original), splice.Dxf(out)
    splice.align_anon(xd, od)
    left = [r for r in od.recs if r.key not in touched and r.type not in ("SECTION", "ENDSEC", "EOF")]
    same = sum(1 for r in left if r.key in xd.by_key and raw(od, r) == raw(xd, xd.by_key[r.key]))
    return same, len(left), Counter(r.type for r in left if r.key not in xd.by_key)


def run(cc: CadCraft, path: Path, label: str, tmp: Path) -> None:
    for name, edit in EDITS:
        cc.call("open", {"path": str(path)})
        base, theirs, result = (tmp / f"{path.stem}.{edit.__name__}.{x}.dxf" for x in ("base", "theirs", "result"))
        cc.call("save", {"path": str(base)})
        rows = ents(cc)
        if edit(cc, rows) is False:
            continue
        t = time.perf_counter()
        cc.call("save", {"path": str(theirs)})
        save_s = time.perf_counter() - t
        t = time.perf_counter()
        o = checks.write(cc, path, base, theirs, result)
        write_s = time.perf_counter() - t
        row = {"file": label, "edit": name, "save_s": save_s, "write_s": write_s, "outcome": o}
        O = path.read_bytes()
        if o.report is not None:
            touched = {k for k, _t, _h in o.report.added + o.report.removed + o.report.changed}
            row["cc"] = kept(O, theirs.read_bytes(), touched)
            row["hand"] = kept(O, o.data, touched)
            try:
                row["cc_undeclared"] = checks.declared(path, theirs, o.report)[0]
            except splice.SpliceError:
                row["cc_undeclared"] = None
            if path.stat().st_size < 20_000_000:  # ezdxf reads each file twice more
                try:
                    row["cc_order"] = not checks.draw_order(theirs, theirs, base, path)
                except Exception:  # noqa: BLE001 - ezdxf cannot read CADCraft's save
                    row["cc_order"] = None
                row["hand_order"] = not checks.draw_order(result, theirs, base, path)
        ROWS.append(row)
        print(f"- {label}: {name}: " + (f"refused ({o.refused[:90]})" if o.report is None else
              f"CADCraft save keeps {row['cc'][0]}/{row['cc'][1]} as they were, cad-hand {row['hand'][0]}/"
              f"{row['hand'][1]}; checks {'pass' if o.ok else 'FAIL: ' + o.why()[:80]}; seconds "
              + ", ".join(f"{k} {v:.1f}" for k, v in o.seconds.items())), flush=True)


def large(tmp: Path, n: int = 200_000) -> Path:
    import ezdxf
    random.seed(1)
    doc = ezdxf.new("R2018", setup=True)
    for i in range(20):
        doc.layers.add(f"L{i:02d}", color=i % 7 + 1)
    blk = doc.blocks.new("PART")
    blk.add_circle((0, 0), 2)
    blk.add_line((-2, 0), (2, 0))
    blk.add_attdef("TAG", (0, -3), height=0.5)
    msp = doc.modelspace()
    for i in range(n):
        x, y = random.uniform(0, 10000), random.uniform(0, 10000)
        la = {"layer": f"L{i % 20:02d}"}
        k = i % 10
        if k < 4:
            msp.add_line((x, y), (x + random.uniform(-50, 50), y + random.uniform(-50, 50)), dxfattribs=la)
        elif k < 6:
            msp.add_lwpolyline([(x, y), (x + 10, y), (x + 10, y + 5), (x, y + 5)], close=True, dxfattribs=la)
        elif k == 6:
            msp.add_circle((x, y), random.uniform(1, 20), dxfattribs=la)
        elif k == 7:
            msp.add_arc((x, y), random.uniform(1, 20), 0, 120, dxfattribs=la)
        elif k == 8:
            msp.add_text(f"T{i}", dxfattribs={**la, "insert": (x, y), "height": 2.5})
        else:
            msp.add_blockref("PART", (x, y), dxfattribs=la).add_auto_attribs({"TAG": f"P{i}"})
    path = tmp / "large_200k.dxf"
    doc.saveas(path)
    return path


def lost_text(c: Counter) -> str:
    if not c:
        return "0"
    return f"{sum(c.values())} (" + ", ".join(f"{t} {n}" for t, n in c.most_common(4)) + \
        (", ..." if len(c) > 4 else "") + ")"


def main() -> int:
    big = "--large" in sys.argv
    cc = CadCraft(timeout=3600)
    try:
        with tempfile.TemporaryDirectory() as t, contextlib.redirect_stderr(io.StringIO()):
            tmp = Path(t)
            for path, label in FILES:
                if not path.exists():
                    print(f"  (skipped: {path.relative_to(ROOT)} not fetched)")
                    continue
                run(cc, path, label, tmp)
            if big:
                global EDITS
                EDITS = EDITS[:3]
                run(cc, large(tmp), "generated, 200,000 entities (ezdxf)", tmp)
    finally:
        cc.close()

    done = [r for r in ROWS if "cc" in r]
    refused = [r for r in ROWS if "cc" not in r]
    left = sum(r["cc"][1] for r in done)
    cc_same = sum(r["cc"][0] for r in done)
    hand_same = sum(r["hand"][0] for r in done)
    cc_lost = sum(sum(r["cc"][2].values()) for r in done)
    hand_lost = sum(sum(r["hand"][2].values()) for r in done)
    passed = sum(1 for r in done if r["outcome"].ok)
    lines = [
        "# cad-hand's writer vs CADCraft's own save",
        "",
        "cad-hand makes its edits with [CADCraft](https://github.com/storytold/cadcraft). CADCraft can save "
        "the edited drawing itself, but it writes the whole file again from what it read: records it does not "
        "read are left out, and the rest come out in its own form. cad-hand instead splices the edit into the "
        "original file, and writes it only when three checks pass (every record the edit left alone keeps its "
        "bytes; CADCraft reads the result as the state it edited; ezdxf, which shares no code with either, "
        "finds no change that was not declared). This page runs the same edits both ways. It is generated "
        "by `scripts/bench_write.py`; rerun it to check.",
        "",
        f"cad-hand {__version__}, {platform.system()} {platform.machine()}, {time.strftime('%Y-%m-%d')}. "
        "Files come from `scripts/fetch_samples.py` and `tests/fixtures`.",
        "",
        "## In total",
        "",
        f"- {len(done)} edits written both ways, on {len({r['file'] for r in done})} files; "
        f"{passed} of them passed cad-hand's checks.",
        f"- Records the edits left alone: {left:,}. CADCraft's save keeps {cc_same:,} of them byte for byte "
        f"and leaves out {cc_lost:,}; cad-hand keeps {hand_same:,} byte for byte and leaves out {hand_lost:,}.",
        f"- ezdxf draws the edited order in CADCraft's save for {sum(1 for r in done if r.get('cc_order'))} "
        f"of {sum(1 for r in done if 'cc_order' in r)} edits, and in cad-hand's for "
        f"{sum(1 for r in done if r.get('hand_order'))} (CADCraft keeps draw order only as the order of the "
        "file and writes no draw-order table; cad-hand writes one when the edit changed the order).",
        f"- {len(refused)} edits cad-hand refused to write, each with its reason (below).",
        "",
        "## Each edit",
        "",
        "| File | Edit | Left alone | Same bytes: CADCraft save / cad-hand | Left out: CADCraft save / cad-hand | "
        "ezdxf sees undeclared changes: CADCraft save / cad-hand | ezdxf draws the edited order: CADCraft save / "
        "cad-hand | cad-hand checks | Time: CADCraft save / cad-hand write |",
        "|---|---|---|---|---|---|---|---|---|",
    ]

    def yes(v) -> str:
        return "-" if v is None else ("yes" if v else "**no**")
    for r in done:
        o = r["outcome"]
        und = r["cc_undeclared"]
        cells = [r["file"], r["edit"], f"{r['cc'][1]:,}", f"{r['cc'][0]:,} / {r['hand'][0]:,}",
                 f"{lost_text(r['cc'][2])} / {lost_text(r['hand'][2])}",
                 f"{'cannot read it' if und is None else len(und)} / {len(o.undeclared)}",
                 f"{yes(r.get('cc_order'))} / {yes(r.get('hand_order'))}",
                 "pass" + (" (second pass)" if o.second_pass else "") if o.ok else "FAIL: " + o.why()[:120],
                 f"{r['save_s']:.2f} s / {r['write_s']:.2f} s (splice {o.seconds.get('splice', 0) * 1000:.0f} ms)"]
        lines.append("| " + " | ".join(c.replace("|", "\\|") for c in cells) + " |")
    if refused:
        lines += ["", "## Refused", "", "| File | Edit | Why |", "|---|---|---|"]
        for r in refused:
            lines.append("| " + " | ".join(c.replace("|", "\\|") for c in (r["file"], r["edit"],
                                                                            r["outcome"].refused)) + " |")
    lines += [
        "",
        "## What the columns mean",
        "",
        "- **Left alone**: records of the original (entities, table entries, blocks, objects, classes) that the "
        "edit did not add, remove or change.",
        "- **Same bytes**: of those, how many the written file has exactly as the original had them.",
        "- **Left out**: of those, how many the written file does not have at all, by type.",
        "- **ezdxf sees undeclared changes**: entities whose geometry or properties ezdxf's diff finds changed "
        "between the original and CADCraft's save, that the edit did not touch. cad-hand's own number is part "
        "of its checks, and is 0 when they pass.",
        "- **ezdxf draws the edited order**: whether ezdxf, reading the file (with its SORTENTSTABLE, if any), "
        "draws each layout's entities in the order CADCraft holds after the edit.",
        "- **Time**: CADCraft's save of the edit, and cad-hand's whole write: the splice, CADCraft reading the "
        "result back (check 2), and ezdxf reading both files (check 3).",
        "",
    ]
    out = ROOT / "docs" / "write-benchmark.md"
    out.write_text("\n".join(lines), encoding="utf-8")
    print(f"\nwrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
