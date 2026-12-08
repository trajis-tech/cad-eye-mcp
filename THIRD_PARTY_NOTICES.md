# Third-party components

cad-eye-mcp's own code (the cad-eye and cad-hand servers) is MIT-licensed. The installers
download these components into `runtime/`; none of them is stored in this repository. Versions
and SHA-256 checksums are pinned in [`runtime.lock.json`](runtime.lock.json) and
[`requirements.txt`](requirements.txt). A folder with one server downloads only what that server
uses.

| Component | Used for | Server | License |
|---|---|---|---|
| [CADCraft](https://github.com/storytold/cadcraft) (`cadcraft-cli`) | CAD engine: opens DXF/DWG, layer state, rendering; runs cad-hand's edit commands | both | MIT OR Apache-2.0; bundled fonts under the SIL OFL (see its `ATTRIBUTION.md`) |
| [python-build-standalone](https://github.com/astral-sh/python-build-standalone) | Private CPython interpreter | both | Python Software Foundation License (+ licenses of bundled libraries) |
| [Noto Sans CJK](https://github.com/notofonts/noto-cjk) | Chinese/Japanese glyphs (TC, HK, SC, JP faces) | both | SIL Open Font License 1.1 |
| [ezdxf](https://github.com/mozman/ezdxf) | DXF parsing, entity details, geometry; cad-hand's independent check of each write | both | MIT |
| [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) | MCP server | both | MIT |
| [NumPy](https://github.com/numpy/numpy) | Geometry math | both | BSD-3-Clause |
| [gerbonara](https://gitlab.com/gerbolyze/gerbonara) | Gerber / Excellon parsing | cad-eye | Apache-2.0 |
| [Pillow](https://github.com/python-pillow/Pillow) | Frame composition | cad-eye | MIT-CMU (HPND) |

`scripts/fetch_samples.py` downloads sample drawings for testing into `samples/`. They keep
their own licenses (several are GPL or CC BY-SA) and are not part of this project; the list with
sources is written to `samples/SOURCES.tsv`.
