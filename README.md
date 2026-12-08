# cad-eye-mcp

**Two MCP servers that let an AI work on CAD drawings the way a person does.**

- **cad-eye** is a CAD viewer the AI operates itself. Instead of being handed one flat
  screenshot, it opens a drawing and then zooms, pans, clicks on objects, toggles layers and
  measures, looking at the result after every step. It can compare two revisions and walk
  through what changed, region by region. It reads **DXF**, **DWG** and PCB **Gerber /
  Excellon** files (single files, folders or zips).
- **cad-hand** (new in 2.0) creates and edits DXF drawings with CADCraft's 400+ AutoCAD-style
  commands. Nothing reaches the file until the AI commits. A commit writes only what the edit
  changed, keeps every other byte of the file, and is written only after three checks pass.
  Every version is kept next to the drawing.

Chinese (Taiwan, Hong Kong/Macau, Mainland), Japanese and English text all render with the right
glyphs.

Each server is a download of its own and works without the other. When an AI client runs both,
they find each other and shake hands by themselves, with nothing to set up
([how they work together](#cad-eye-and-cad-hand-together)).

Keeping reading and writing in two servers is deliberate:

- **Safe to give to any AI.** cad-eye writes nothing but its own cache of converted files. Saving,
  exporting, plotting, autosave and every other command that writes is refused or switched off.
  Reviewing a drawing never puts it at risk, so a client can let cad-eye work without confirming
  each step. Write access comes only with cad-hand, and only if you add it.
- **Edits checked by a tool that did not make them.** Once cad-hand has changed a drawing, cad-eye
  compares the result with the revision before (`compare(revision=n)`) and reports anything it
  cannot show (`check`).
- **Fewer tools when only reading.** Reviewing, measuring and comparing need no editing tools, so
  a model that only has to read a drawing is not handed any.

[繁體中文說明](README.zh-TW.md)

![The AI's screen: rulers in drawing units, a grid, the clicked Japanese text and an MTEXT outlined in magenta, a minimap and a status bar](docs/screenshot.png)

## cad-eye: what the AI gets

Every action returns the **new screen** (PNG) plus a short JSON state:

- **Coordinate rulers** (top and left) in drawing units and a light grid, so positions can be
  read straight off the image.
- **Selection highlights** in magenta, with a ring around objects too small to see.
- **Markers and measurement lines** in orange.
- A **minimap** of the whole drawing with the current view when zoomed in.
- A **status bar** with the visible range, units per pixel, zoom, visible layers and the selection.
- When comparing revisions, the drawing is dimmed and the differences drawn over it: **added** in
  green, **removed** in red, **changed** in blue with the old version in thin red, each group in a
  numbered region box.

Tools accept positions as `px` (pixels of the image the AI was just shown) or `world` (drawing
units), so the AI can point at what it sees.

| Tool | What it does |
|---|---|
| `open_drawing` | Open a DXF, DWG, Gerber/drill file, folder or zip and show all of it |
| `look` | Show the current screen again |
| `zoom` / `zoom_window` / `zoom_extents` / `zoom_to` | Wheel-style zoom around a point, zoom to a rectangle, to everything, or to given entities |
| `pan` / `back` | Move the view; return to the previous view |
| `click` | Select what is under a point and get its exact data (type, layer, coordinates, text, block attributes, length...) plus nearby alternatives |
| `select_window` / `select` / `clear` | Box-select (with type/layer filters), select by handle, clear |
| `inspect` | Every DXF attribute of entities, effective colour, bounding box, length/area, block content (also for entities of a compared baseline) |
| `find` | Find text (labels, reference designators, attributes) or entity types, then jump to them |
| `measure` | Distances, angles and area between points, or an entity's length/area |
| `layers` | List layers; show, hide or isolate them |
| `layout` | Switch between model space and paper-space layouts (sheets with title blocks, viewports, notes, tables); clicks and measurements inside a viewport reach the part behind it |
| `compare` | Compare the open drawing with another revision (DXF, DWG or Gerber), or with a revision cad-hand keeps (`revision=n`): what was added, removed, moved or edited, grouped into numbered regions to visit one by one |
| `history` | The revisions cad-hand keeps of a drawing; `open_drawing(revision=n)` shows one |
| `check` | Completeness and integrity report: what of the file is not on screen and why (entities that cannot be drawn, entities the engine could not read, missing xrefs and image files, hidden layers, other layouts, audit problems, unconverted Gerber data), with the problems marked on the drawing |
| `mark` | Put labelled markers on the drawing to point out findings |
| `screen_settings` | Screen size, grid, minimap, CJK glyph region |
| `cad_command` | Run CADCraft's 400+ AutoCAD-style commands for inquiries (list, dist, area, massprop...) and display changes (draw order); a command that changes the drawing is undone, one that writes a file is refused |

cad-eye never modifies a file. When the open file changes on disk (for example, cad-hand commits
an edit), the next screen's state says so and names the new revision.

## cad-hand: creating and editing drawings

An edit goes like this:

1. `open_drawing` opens a DXF or DWG, or `new_drawing` starts an empty one.
2. `run_command` runs CADCraft commands with JSON parameters, for example
   `move {handles:["1F"], delta:[5,0]}` or `layer.new {name:"Walls", color:"red"}`.
   `find_commands` gives the ids and their parameters. `undo` and `redo` are commands too.
3. `look` shows the drawing with the pending edits, and `preview` lists what a commit would
   write.
4. `commit` writes the edit with a message, or `discard` drops it.

| Tool | What it does |
|---|---|
| `open_drawing` / `new_drawing` | Open a DXF or DWG to edit, or start a new drawing at a path that does not exist yet |
| `drawing_info` | Counts, extents, layers, blocks, layouts and styles of the drawing as edited, plus the session: file, revision, pending commands |
| `find_commands` | Find CADCraft commands by part of their id, label or alias, with their JSON parameters |
| `run_command` | Run a command on the drawing; the edit stays pending until commit. Commands that open, read or write files are refused |
| `entities` / `find_text` | Entities with handles and geometry (by type, layer, window or selection), and texts with their handles |
| `look` | A picture of the drawing as edited, whole or a window |
| `preview` | What a commit would add, remove and change, without writing |
| `commit` | Write the pending edits if every check passes, and record a revision |
| `discard` | Drop the pending edits |
| `history` / `restore` | List the revisions; write an earlier one back, as a new revision |

### What a commit writes

CADCraft can save a drawing itself, but it writes the whole file again from what it read: records
it does not read are left out, and the rest come out in its own form. cad-hand writes the edit
into the original file instead. It works out which records the edit added, removed or changed,
puts exactly those into the file, and leaves every other record as it was, byte for byte. A
change of draw order goes into the file's draw-order table, so other readers draw the new order
too.

Nothing is written unless three checks pass:

1. Every record the edit left alone is in the written file with the same bytes, in the same
   order.
2. CADCraft reads the written file back as the drawing it edited.
3. [ezdxf](https://github.com/mozman/ezdxf), which shares no code with CADCraft, compares the
   written file with the original and finds no change beyond the ones the edit declared, and no
   new structural errors.

If a check fails, nothing is written, the edits stay pending and the reason is given.
[docs/write-benchmark.md](docs/write-benchmark.md) runs the same edits on 13 files both ways,
through CADCraft's own save and through cad-hand, and counts what each keeps.

Some drawings can only be written whole, as CADCraft saves them:

- **A DWG** is written as the DXF of the same name next to it. The DWG itself is never changed.
  What CADCraft says it left out reading the DWG (objects of types it does not keep, records it
  could not read) is shown on opening as `left_out_of_dwg` and kept with the first revision.
  A DWG of AutoCAD R12 or earlier is refused, since CADCraft would read it as empty.
- **A new drawing** has no original to keep.
- **A file CADCraft saves in another version** (R12, R14, some exports such as I-DEAS) is written
  whole only when the commit says `upgrade=true`. Revision 0 keeps the file as it was, and the
  revision lists the kinds of records the whole write left out.

### Every version is kept

Each drawing cad-hand writes gets a `.cad-hand/<file name>/` folder next to it. Revision 0 is the
file as cad-hand first found it, and each commit adds one. A revision records:

- the message;
- the commands that made it;
- what changed;
- the checks;
- the CADCraft and cad-hand versions.

If another program saved the drawing since cad-hand last wrote it, the next commit first records
the file as it found it, so nothing is lost. A drawing changed on disk while an edit is pending is
never overwritten. `restore` writes an earlier revision back as a new one; nothing is ever removed
from the history. The format is plain files (a JSON-lines log and gzipped DXF), described in
[docs/history-format.md](docs/history-format.md).

### cad-eye and cad-hand together

Each server works alone: cad-eye reads the revisions cad-hand keeps (its own copy of the reader,
not cad-hand's code), and cad-hand needs no viewer. When both run in the same AI client, they
find each other as they start, whichever starts first, and check that they speak the same
handshake version and history format. The AI then sees the other server in their answers:

- cad-eye's `open_drawing` says `paired`: cad-hand's version, which drawing it is editing, and,
  when that is the drawing on screen, how many of its commands are not committed yet (the file
  on screen does not have them).
- cad-hand's `open_drawing` says whether cad-eye is showing that drawing.
- After each commit or restore, cad-hand tells cad-eye. Its answer comes back in the commit's
  reply under `cad_eye`: whether cad-eye is showing the drawing, and how to look at the change
  there.

With that, the AI can check its own edits with the viewer:

- `open_drawing` reports the drawing's history: how many revisions it has, which one the file is,
  and whether it was changed outside cad-hand. If cad-hand commits while the drawing is open,
  the next screen says so.
- `compare(revision=n)` compares the file with a revision, entity by entity.
- `open_drawing(path, revision=n)` shows an old revision.

When the two disagree, they say what to update: a server that speaks no handshake version of the
other's, or reads an older history format than the other writes, is named in `paired`. Running
alone is no news: without the other server the answers say nothing about it. Each self-check
(`--check`) says whether the other is running and whether the handshake succeeded.

## Install

Take the server you want from the [Releases](https://github.com/trajis-tech/cad-eye-mcp/releases)
page, or both:

| Download | What it does |
|---|---|
| `cad-eye-<version>.zip` | the viewer: looks at DXF, DWG and Gerber files and compares revisions; never changes a file |
| `cad-hand-<version>.zip` | the editor: creates and edits DXF drawings, keeping every version |

Unzip each into a folder of its own and run the installer in it (below). Each folder holds one
server with everything it needs; neither needs the other. `SHA256SUMS` on the same page lists the
checksums of the zips. To have both in one folder instead, clone the repository: its installer
sets up both.

```sh
git clone https://github.com/trajis-tech/cad-eye-mcp.git
cd cad-eye-mcp
```

The installer puts everything into `runtime/` inside the folder: a portable Python, the Python
packages that server needs, the CADCraft engine and CJK fonts. It does not touch your system
Python, PATH, registry or system fonts. Every download is pinned and checked against a SHA-256 in
[`runtime.lock.json`](runtime.lock.json). To uninstall, delete the folder.

**Windows** (PowerShell):

```powershell
powershell -ExecutionPolicy Bypass -File install.ps1
```

**Linux / macOS**:

```sh
./install.sh
```

Download size is about 150 MB per folder. The installer ends with a self-check of the server
in the folder (cad-hand's makes one edit in its own work folder and runs it through all three
checks) and prints the lines to register it.

## Connect your MCP client

Both servers speak MCP over stdio. Each folder has its server's command: `cad-eye-mcp.cmd` or
`cad-hand-mcp.cmd` on Windows, `cad-eye-mcp` or `cad-hand-mcp` on Linux/macOS. Add cad-hand only
if the AI should be able to write drawings.

**Claude Code**

```sh
claude mcp add cad-eye -- "/path/to/cad-eye-2.0.0/cad-eye-mcp"       # Windows: ...\cad-eye-mcp.cmd
claude mcp add cad-hand -- "/path/to/cad-hand-2.0.0/cad-hand-mcp"    # Windows: ...\cad-hand-mcp.cmd
```

**Claude Desktop, Cursor, VS Code and other clients** (JSON config):

```json
{
  "mcpServers": {
    "cad-eye": { "command": "C:\\path\\to\\cad-eye-2.0.0\\cad-eye-mcp.cmd" },
    "cad-hand": { "command": "C:\\path\\to\\cad-hand-2.0.0\\cad-hand-mcp.cmd" }
  }
}
```

Enabled together, the two pair up by themselves (see
[cad-eye and cad-hand together](#cad-eye-and-cad-hand-together)); there is nothing more to set up.

Then ask, for example: *"Open D:\\boards\\rev3.zip and check whether any trace on the top
copper passes closer than 0.2 mm to the mounting holes."* or *"In D:\\plans\\floor2.dxf, move
the door on the north wall 600 mm east, commit it, then compare with the revision before to
check that nothing else changed."*

## How it works

```
AI client ──MCP──▶ cad-eye (Python) ──MCP──▶ cadcraft-cli mcp (headless CADCraft)
                     │  view state, rulers, picking,          opens DXF/DWG, layer state,
                     │  highlights, minimap, measuring        renders PNG of a window
                     └─ ezdxf: exact entity data, geometry for picking and highlighting
                        gerbonara: Gerber/Excellon → layered DXF

AI client ──MCP──▶ cad-hand (Python) ──MCP──▶ cadcraft-cli mcp (its own CADCraft session)
                     │  splices the edit into the file,       runs the commands, saves the
                     │  keeps the history                     drawing before and after the edit
                     └─ ezdxf: checks the written file independently
```

The two servers share only `src/cad_core` (the CADCraft client, ezdxf reading, comparing, the
history reader and the pairing below), which each download carries a copy of.

### How the two servers find each other

- Each running server holds a slot in a folder of the user's: `%LOCALAPPDATA%\cad-mcp\peers` on
  Windows, `~/Library/Caches/cad-mcp/peers` on macOS, `~/.cache/cad-mcp/peers` on Linux (only
  what every MCP client passes on to a server, so a self-check in a terminal looks in the same
  place). The slot is a file the operating system keeps locked while
  the server runs, so a server that ends, even by a crash, frees it; nothing is ever deleted.
  Next to it is the server's card: name, version, the handshake versions it speaks, the history
  format it reads, its process and AI client, and the port and token of its listener.
- The listener takes connections on `127.0.0.1` only, and answers only messages that carry the
  token from its card, which only the same user can read. On Linux and macOS the folder is
  `0700`. Cards name their computer, so a home folder shared over the network does not pair
  servers on different computers.
- A server that starts greets the live servers of the other kind (`hello`); they answer
  `welcome`, with the newest handshake version both speak, or `incompatible`, with what to
  update. Both know each other from then on. A server whose slot is freed is forgotten at the
  next answer.
- Servers started by the same AI client say `same_client`; that client's server comes first when
  several are running (two clients open at once each start their own pair).
- `CAD_MCP_PEERS` sets another folder, or `off` keeps a server out of it.

### The viewer

The rest of this section is about cad-eye; cad-hand is described [above](#cad-hand-creating-and-editing-drawings).

- [CADCraft](https://github.com/storytold/cadcraft) is the view engine. It renders a window of the
  drawing (about 0.1 to 0.4 s per frame even on 200,000-entity boards), keeps layer visibility and
  reads DWG.
- [ezdxf](https://github.com/mozman/ezdxf) reads the same DXF. Both engines keep the original
  handles, so a pixel click maps to an exact entity. For DWG files, CADCraft writes a DXF copy to
  the cache for ezdxf.
- Gerber and drill files are converted with [gerbonara](https://gitlab.com/gerbolyze/gerbonara)
  into filled DXF geometry, one DXF layer per PCB layer (`F.Cu`, `B.Cu`, `In1.Cu`, `F.SilkS`,
  `Edge.Cuts`, `Drill.PTH`...). Mask, paste and bottom silkscreen start hidden. Conversions are
  cached.
- Entity types CADCraft does not model get stand-ins: custom objects of AutoCAD Mechanical, Civil
  3D and similar applications (proxy entities) show their proxy graphics, the fallback drawing
  AutoCAD itself shows without the application; arc and large radial dimensions show their
  dimension geometry; ACIS solids with flat faces and meshes show a wireframe. Each part of a
  stand-in can be clicked and measured, and reports the original object under `drawn_for`.
  CADCraft draws some of these objects itself, as one object its queries do not find; there the
  stand-ins replace its drawing, so nothing is drawn twice. Anything left undrawn is listed under
  `not_drawn` when the drawing opens.
- Tables (`ACAD_TABLE`) can be clicked and searched; `inspect` returns their cell text row by row.
- Old DXF files without entity handles (R12 writers such as I-DEAS or CAM tools) are copied by
  CADCraft first, so both engines number the entities the same way. Files that write handles in
  lowercase are read with them in uppercase, as CADCraft reports them.
- DWG files of AutoCAD R12 or earlier are refused with the reason: CADCraft reads DWG from R13
  on, and would show one this old as an empty drawing. Save it as DXF or a newer DWG first.
- External references are loaded when the referenced files sit next to the drawing; missing ones
  are listed when the drawing opens.
- On a sheet, a click inside a viewport is mapped through the viewport's scale and rotation to
  model space, so the AI gets the part's own entity (and `measure` the model-space distance).
- `compare` matches entities by content rather than by handle: type, layer, attributes and
  geometry within a tolerance. Files re-saved or exported by another program, which renumbers the
  handles, still compare entity by entity. Unmatched entities are paired up as edits when they
  share a handle, have the same shape elsewhere (moved) or overlap (edited in place). Each change
  says what differs: `moved` by how much, or old and new values (a radius, a text, an attribute,
  a block definition). Paper-space layouts are compared too, and two Gerber revisions of a board
  compare layer by layer.

### What is not on screen

A viewer that silently leaves things out invites wrong answers ("there is no hole there").
Whenever part of the file cannot be shown, the status bar says so, `open_drawing` says so, and
`check` reports it. The report starts with a verdict (complete / complete with stand-ins /
incomplete), followed by findings:

- **Not drawn:** entities that cannot be drawn, grouped by reason, with their handles (which
  `inspect` still reads). For example: a custom object saved with empty proxy graphics, an ACIS
  solid with curved faces, ACIS data that cannot be parsed.
- **Not read by the engine:** entities in the file that the engine could not read at all. For
  a DXF, the exact entities, found by matching the handles of both readers; for a DWG, the
  count only.
- **Missing files:** external references and image or underlay files that are not there.
- **Hidden on purpose:** entities on layers that are off or frozen, entities flagged
  invisible, layers frozen in viewports, and drawable content in other layouts.
- **Problems in the file:** what the engine's audit finds, without changing anything (zero-length
  lines, missing layers or blocks), and whether the DXF had to be recovered.
- **PCB sets:** Gerber objects that could not be converted, files not recognised as a layer,
  and where negative polarity is approximated.

Problems with a position are marked on the drawing.

### Compared with CADCraft's own MCP server

CADCraft has an MCP server of its own, so it is fair to ask what this layer adds.
[docs/benchmark.md](docs/benchmark.md) runs the same tasks through both on the same files and
shows what each returned. Generated by `scripts/bench_native.py`, it includes:

- Gerber boards (CADCraft cannot open them).
- Sheets of AutoCAD Mechanical assemblies (CADCraft draws the drawing views as one object that a
  query at one of its lines does not find; cad-eye draws the same views as 2,683 parts, each of
  which can be clicked).
- Arc dimension values, and text inside tables.
- Naming the entity the engine could not read (CADCraft reports only a count).
- Clicks and measurements through a 1:2 viewport.
- Revision comparisons: CADCraft's own compare describes every change as "geometry" and, once
  the handles are renumbered, reports most edits as delete plus add.

Where both return the same data, it says so.

### CJK text

The runtime includes Noto Sans CJK, one font collection that covers Traditional Chinese, Hong Kong
characters (HKSCS), Simplified Chinese and Japanese. On open, the server looks at the drawing's
text and picks the matching glyph forms (TC, HK, SC or JP). Set it yourself with
`screen_settings(cjk=...)` or the `CAD_EYE_CJK` environment variable. Text styles that name fonts
you do not have (SHX big fonts such as `chineset.shx`, `mingliu.ttc`, `simsun.ttc`...) still
render: missing characters come from the bundled font.

### Settings

| Environment variable | Meaning |
|---|---|
| `CAD_EYE_CJK` | `tc`, `hk`, `sc` or `jp`: fixed glyph region (turns off auto-detection) |
| `CAD_EYE_CADCRAFT` | Use this `cadcraft-cli` binary instead of the bundled one (both servers) |
| `CAD_EYE_RUNTIME` | Use a runtime folder other than `./runtime` (both servers) |
| `CAD_EYE_CACHE` | Cache folder for converted Gerber/DWG files and cad-hand's work files (default: system temp) |
| `CAD_MCP_PEERS` | Folder where cad-eye and cad-hand find each other (both must use the same one), or `off` to keep a server out of it |

## Limitations

- cad-eye is read-only by design: nothing is saved. Editing is cad-hand's.
- cad-hand writes DXF only: the edits of a DWG go to the DXF of the same name. It edits through
  CADCraft's commands, so it can do what CADCraft can. When CADCraft itself gets an edit wrong,
  the checks refuse to write it. Two known cases are purging a table's block that is still in use
  and copying multi-column MTEXT.
- A cad-hand commit reads the file several times: CADCraft and ezdxf each read the result, and
  ezdxf also reads the original. On a 200,000-entity drawing (48 MB) a commit takes 70 to 85 s;
  on ordinary drawings, under a second.
- Viewports on a sheet are clickable when they show a plan view (looking straight down); 3D views
  are drawn but not clickable. Box selection and `find` work on the sheet's own entities; switch
  to `Model` for the part. If model space has nothing to draw, the first layout opens instead.
- `compare` needs both versions in the same coordinate system. Identical copies of a shape (holes,
  pads) that were removed in one place and added in another are reported as moved. Two files
  from different CAD programs can differ in how they write the same thing; raise `tolerance` or
  read the listed attributes when a "change" looks cosmetic. Comparing two 200,000-entity
  boards takes about 30 to 40 s.
- Proxy graphics are what the authoring application chose to save: 3D-only objects (such as
  AutoCAD Mechanical parts) have none and stay invisible. ACIS solids with curved faces need a
  modeling kernel and are not drawn; wireframes of the others are plan views with hidden edges.
- DWG goes through CADCraft. Objects it cannot read yet are skipped (see its
  [file-format parity](https://github.com/storytold/cadcraft/blob/main/docs/file-format-parity.md));
  `check` reports how many, but for a DWG it cannot tell which.
- Gerber "clear" (negative) polarity is drawn in a near-background colour on a `<layer>.clear`
  layer rather than cut out.
- Text boxes used for clicking and highlighting are estimated, and lean wide for CJK text.
- The first open of a large Gerber set converts it, which takes a while (about 20 s for a
  200,000-entity board); later opens use the cache and take a few seconds.
- On very large drawings the first `click`/`inspect` waits for ezdxf to finish reading the file
  (about 15 s for 200,000 entities). Rendering does not wait.
- Tested on Windows x64 and Linux x64; the test suite also passes on macOS (Apple Silicon) in CI.
  Windows ARM, Linux ARM and Intel Mac builds are pinned but untested.

## Development

```sh
runtime/python/python -I scripts/fetch_samples.py           # sample DXF/DWG/Gerber files into samples/
runtime/python/python -I -m unittest discover -s tests      # tests (Linux/macOS: runtime/python/bin/python3)
runtime/python/python -I scripts/try_tools.py scenario.json out/   # drive the server like a client
```

`scenario.json` is a list of `[tool, {arguments}]` pairs. Every returned screen is saved to `out/`.

`scripts/build_release.py` builds the two downloads into `dist/`: `cad-eye-<version>.zip`,
`cad-hand-<version>.zip` and `SHA256SUMS`. Each zip holds `src/cad_core`, its own server and
launchers, the installers, and `requirements.txt` without the lines tagged for the other server.
`tests/test_release.py` unpacks both into folders of their own and runs them from there: each
must import, check itself and work with the other's packages blocked, and the two must pair up.
CI also installs each zip alone, with its own installer, on Windows, Linux and macOS.

`tests/test_samples.py` runs fixed checks on the fetched samples and writes open and compare times
to `samples/regress-timings.json`, flagging anything slower than 10 s. Without the samples, those
checks are skipped. The samples cover:

- mechanical drawings
- sheets with tables and scaled viewports
- proxy objects with xrefs
- ACIS solids
- a 200,000+ entity board and its previous revision

`scripts/bench_native.py` regenerates [docs/benchmark.md](docs/benchmark.md) (add `--large` for the
board revisions), and `scripts/bench_write.py` regenerates
[docs/write-benchmark.md](docs/write-benchmark.md) (add `--large` for a generated
200,000-entity drawing).

## License

MIT. Third-party components and their licenses are listed in
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
