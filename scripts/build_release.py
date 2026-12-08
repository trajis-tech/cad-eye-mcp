"""Build the download of the server this repository holds (cad-eye in cad-eye-mcp, cad-hand in
cad-hand-mcp; the two repositories keep this script the same): a zip that installs and runs
without the other server.

    python scripts/build_release.py                    into dist/
    python scripts/build_release.py --out some/folder

The zip holds one folder, <product>-<version>/, with the shared code (src/cad_core), the
server's own package and launchers, the installers, the runtime pins and requirements.txt.
Shell scripts get LF endings and the executable bit, .cmd and .ps1 files CRLF, whatever the
checkout did to them. SHA256SUMS lists
the zip. Set SOURCE_DATE_EPOCH to date the files in the zip (the release uses its commit's time).
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import sys
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

COMMON = ["LICENSE", "THIRD_PARTY_NOTICES.md", "README.md", "README.zh-TW.md", "install.ps1", "install.sh",
          "runtime.lock.json", "requirements.txt", "scripts/install_runtime.py", "src/cad_core"]
PRODUCTS = {
    "cad-eye": {"package": "cad_eye_mcp", "files": ["src/cad_eye_mcp", "cad-eye-mcp", "cad-eye-mcp.cmd"]},
    "cad-hand": {"package": "cad_hand", "files": ["src/cad_hand", "cad-hand-mcp", "cad-hand-mcp.cmd",
                                                  "docs/history-format.md"]},
}
EXECUTABLE = {"install.sh", "cad-eye-mcp", "cad-hand-mcp"}
LF = (".py", ".sh", ".md", ".json", ".txt", "")  # "" : the sh launchers, which have no suffix
CRLF = (".cmd", ".ps1")


def present() -> list[str]:
    """The servers this repository holds."""
    return [p for p, d in PRODUCTS.items() if (ROOT / "src" / d["package"] / "__init__.py").is_file()]


def version(product: str) -> str:
    init = (ROOT / "src" / PRODUCTS[product]["package"] / "__init__.py").read_text(encoding="utf-8")
    return re.search(r'__version__\s*=\s*"([^"]+)"', init).group(1)


def files(product: str) -> list[str]:
    """The files of a download, relative to the repository, in a fixed order."""
    out = []
    for item in COMMON + PRODUCTS[product]["files"]:
        path = ROOT / item
        if path.is_dir():
            out += sorted(p.relative_to(ROOT).as_posix() for p in path.rglob("*")
                          if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc")
        elif path.is_file():
            out.append(item)
        else:
            raise SystemExit(f"{item} is missing")
    return out


def content(rel: str) -> bytes:
    data = (ROOT / rel).read_bytes()
    suffix = Path(rel).suffix.lower()
    if suffix in CRLF:
        return data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    if suffix in LF:
        return data.replace(b"\r\n", b"\n")
    return data


def build(product: str, out: Path) -> Path:
    ver = version(product)
    top = f"{product}-{ver}"
    out.mkdir(parents=True, exist_ok=True)
    target = out / f"{top}.zip"
    part = target.with_name(target.name + ".part")
    stamp = time.localtime(int(os.environ.get("SOURCE_DATE_EPOCH", time.time())))[:6]
    with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for rel in files(product):
            info = zipfile.ZipInfo(f"{top}/{rel}", date_time=max(stamp, (1980, 1, 1, 0, 0, 0)))
            info.create_system = 3  # Unix, so that unzip keeps the modes below
            mode = 0o755 if Path(rel).name in EXECUTABLE else 0o644
            info.external_attr = (0o100000 | mode) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, content(rel))
    os.replace(part, target)
    return target


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--product", choices=[*present(), "all"], default="all")
    ap.add_argument("--out", type=Path, default=ROOT / "dist")
    args = ap.parse_args()
    if not present():
        raise SystemExit(f"no server in {ROOT / 'src'}")
    built = [build(p, args.out) for p in (present() if args.product == "all" else [args.product])]
    sums = args.out / "SHA256SUMS"
    lines = {}
    if sums.exists():
        for line in sums.read_text(encoding="utf-8").splitlines():
            if "  " in line:
                digest, name = line.split("  ", 1)
                lines[name] = digest
    for z in built:
        lines[z.name] = hashlib.sha256(z.read_bytes()).hexdigest()
        print(f"{z}  ({z.stat().st_size // 1024} KiB)")
    sums.write_text("".join(f"{d}  {n}\n" for n, d in sorted(lines.items())), encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
