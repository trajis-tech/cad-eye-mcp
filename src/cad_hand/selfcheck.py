"""`python -m cad_hand --check`: verify the runtime without starting the MCP server. Besides
the packages and CADCraft, it makes one edit and writes it through the splice and all three
checks, in cad-hand's own work folder (no drawing of yours is touched)."""

from __future__ import annotations

import subprocess
import sys
from importlib import metadata

from cad_core import paths, peers

from . import __version__


def run() -> int:
    ok = True

    def report(name: str, good: bool, detail: str) -> None:
        nonlocal ok
        ok &= good
        print(f"  [{'ok' if good else 'FAIL'}] {name}: {detail}")

    print(f"cad-hand {__version__} on {paths.platform_key()}, Python {sys.version.split()[0]}")
    for mod in ("mcp", "ezdxf", "numpy"):
        try:
            __import__(mod)
            report(mod, True, metadata.version(mod))
        except Exception as e:  # noqa: BLE001
            report(mod, False, str(e))
    try:
        exe = paths.cadcraft_exe()
        out = subprocess.run([str(exe), "--version"], capture_output=True, text=True,
                             env=paths.cadcraft_env(), timeout=60)
        report("cadcraft", out.returncode == 0, out.stdout.strip() or out.stderr.strip())
    except Exception as e:  # noqa: BLE001
        report("cadcraft", False, str(e))
        return 1
    try:
        from . import checks
        from .editor import Editor

        ed = Editor()
        try:
            ed._engine_new()
            base = ed._save("base.dxf")
            ed.cc.execute("line", {"points": [[0, 0], [10, 5]]})
            theirs = ed._save("theirs.dxf")
            o = checks.write(ed.cc, base, base, theirs, ed.work / "result.dxf")
            added = len(o.report.added) if o.report else 0
            report("write", o.ok and added > 0, "a line added; the three checks pass" if o.ok else o.why())
        finally:
            ed.close()
    except Exception as e:  # noqa: BLE001
        report("write", False, f"{type(e).__name__}: {e}")
    for label, text in peers.check_lines("cad-hand"):
        print(f"  [{label}] {text}")
    return 0 if ok else 1
