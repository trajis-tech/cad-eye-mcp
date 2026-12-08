# cad-hand history format (version 1)

cad-hand keeps every version of a drawing it writes, next to the drawing. The format is plain
files, so the history can be read, copied and backed up without cad-hand.

## Where

```
plan.dxf                      the drawing; cad-hand writes it on each commit
.cad-hand/
  plan.dxf/                   the history of plan.dxf
    log.jsonl                 one line per revision, appended, never rewritten
    r0000.dxf                 the file as cad-hand first found it
    r0001.dxf.gz              revision 1, the whole file, gzip-compressed
    r0002.dxf.gz              ...
    lock                      locked by the operating system while a write is under way
```

cad-hand writes DXF only. When it starts from a DWG (`part.dwg`), it writes `part.dxf` next to
it and never touches the DWG. That history belongs to `part.dxf`, and its `r0000.dwg` holds the
DWG's bytes. If `part.dxf` already exists without a history, cad-hand refuses rather than
overwrite it.

## Revisions

Each line of `log.jsonl` is one JSON object:

| Field | Meaning |
|---|---|
| `format` | 1 |
| `rev` | 0, 1, 2, ... in order |
| `parent` | the revision before it (`null` for 0) |
| `time` | local time with offset, ISO 8601 |
| `kind` | `original`, `commit`, `outside` or `restore` (below) |
| `file` | the stored bytes, in the same folder |
| `sha256`, `size` | of the bytes as written to the drawing (before compression) |
| `source` | `original` only: the file the history started from |
| `message` | what was done, in words |
| `restored` | `restore` only: the revision written back |

A `commit` also records how the edit was made and what checked it:

| Field | Meaning |
|---|---|
| `commands` | the CADCraft commands the edit ran, with their parameters |
| `changes` | `added`, `removed`, `changed`: `[type, handle]` for each record the splice wrote |
| `checks` | what each check found (`untouched`, `view`, `declared`, `draw_order`) |
| `notes` | what the splice did beyond copying (pointers taken out, draw order written...) |
| `engine` | the CADCraft and cad-hand versions that made it |
| `written_whole` | only when the drawing was written whole as CADCraft saves it, and why (from a DWG, a new drawing, an upgrade to the version CADCraft writes) |
| `left_out` | only for a whole write over a DXF: the kinds of records of the file before it that the write does not have, with their counts |
| `left_out_of_dwg` | only for the first write made from a DWG, when CADCraft reported leaving something out while reading it: its messages, as it gave them (objects of types it does not keep, records it could not read) |

The kinds:

- **original**: the bytes before cad-hand's first write.
- **commit**: an edit cad-hand wrote after all its checks passed.
- **outside**: before each write, cad-hand compares the drawing with the last revision. If
  another program saved it in between, that file is stored first as an `outside` revision, so
  every version that was ever on disk can be restored.
- **restore**: an earlier revision written back to the drawing. History is never rewritten,
  so a restore is a new revision, and it can be undone like any other.

## Writing

A write takes the lock and then checks that the drawing still has the bytes the edit was made
on. If another program saved it while the edit was made, nothing is written. If those checks
pass, cad-hand stores the revision file, appends its line to `log.jsonl`, and only then
replaces the drawing. Every file is written to a temporary name and renamed over the old one,
so each file is either the old version or the new one, never partly written. A revision exists
once its line is in the log.

## Reading

Revision files are stored whole, so any one can be read without the others: `r0000.*` as is,
the rest with gzip. cad-hand checks every file it reads against the `sha256` in the log, and
refuses one that does not match. The `r0000.dxf` of a drawing cad-hand created is empty (size
0): there was no file before the first commit.

A `file` that is not a plain name in the history folder (`../plan.dxf`, a path) is refused.

cad-eye reads the same folders and never writes them. Its `history` tool lists the revisions,
and `open_drawing(revision=n)` and `compare(revision=n)` read revision `n` from a copy in its own
cache, named by the revision's checksum. The reading code is in `src/cad_core/revisions.py`,
which both downloads carry, so cad-eye reads histories without cad-hand installed.

## Versions

`format` is the version of this layout. A reader refuses a history with a line of a newer
`format` than it knows, and says which program to update, rather than read it wrongly; cad-hand
also refuses to add to one. A newer cad-hand keeps reading every older format. When cad-eye and
cad-hand run together, each tells the other the newest format it reads, and the one behind is
named in their answers.
