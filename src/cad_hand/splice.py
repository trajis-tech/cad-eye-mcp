"""Write an edit computed by CADCraft into the original DXF, touching only what the edit touched.

CADCraft computes edits, but its DXF writer drops what it does not model and renumbers every
table entry, block and object on each save, so cad-hand never ships the file CADCraft writes.
Instead it compares two saves from the same CADCraft session, one from before the edits
(base) and one after them (theirs), and applies the difference to the original file (ours):

- a record the edits did not touch keeps its original bytes;
- a touched record is merged part by part (head, subclass, XDATA of one application, reactor
  list, dictionary entries, header variable): a part the edits did not change keeps the
  original's tags, so data CADCraft does not read survives the edit;
- a record the edits added keeps the handle CADCraft gave it when that handle is free.

Records are matched across the three files by keys that CADCraft's renumbering does not
change: entities by handle, table entries by name, blocks by name (anonymous blocks by the
entity that uses them), objects by their path through dictionaries.

When something cannot be written without guessing (a touched record cad-hand cannot find in
the original, a pointer to something that is not there), splice() raises SpliceError and
nothing is written.
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from itertools import compress
from operator import ne

POINTERS = frozenset(range(320, 370)) | frozenset(range(390, 400)) | frozenset((480, 481, 1005))
# Pointers an entity may simply leave out: then the default applies (material, visual style, plot style).
OPTIONAL_POINTERS = frozenset((347, 348, 390))
BLOCK_REFS = frozenset(("INSERT", "DIMENSION", "ARC_DIMENSION", "LARGE_RADIAL_DIMENSION", "ACAD_TABLE"))
CHILDREN = frozenset(("VERTEX", "ATTRIB", "SEQEND"))
DICTIONARIES = frozenset(("DICTIONARY", "ACDBDICTIONARYWDFLT"))
# Header variables a writer computes rather than the drawing stating them: extents, times, the
# handle seed, and where the screen was when it saved.
DERIVED_VARS = frozenset((b"$EXTMIN", b"$EXTMAX", b"$TDUPDATE", b"$TDUUPDATE", b"$TDINDWG", b"$TDUSRTIMER",
                          b"$HANDSEED", b"$LASTSAVEDBY", b"$VIEWCTR", b"$VIEWSIZE"))
FLOAT_CODES = frozenset(range(10, 60)) | frozenset(range(110, 150)) | frozenset(range(210, 240)) | \
    frozenset(range(460, 470)) | frozenset(range(1010, 1060))
# Table entries other records refer to by name; a rename is followed into every reference.
TEXT_TYPES = frozenset(("TEXT", "MTEXT", "ATTRIB", "ATTDEF"))
DIM_TYPES = frozenset(("DIMENSION", "ARC_DIMENSION", "LARGE_RADIAL_DIMENSION", "LEADER", "TOLERANCE"))
RENAMEABLE = frozenset(("LAYER", "LTYPE", "STYLE", "DIMSTYLE", "BLOCK_RECORD"))
# Objects holding a list of handles (code 330) after a count (code 90).
COUNTED_LISTS = frozenset(("FIELDLIST", "IDBUFFER"))
HEADER_NAMES = {b"$CLAYER": "LAYER", b"$CELTYPE": "LTYPE", b"$TEXTSTYLE": "STYLE", b"$DIMSTYLE": "DIMSTYLE",
                b"$DIMTXSTY": "STYLE", b"$DIMBLK": "BLOCK_RECORD", b"$DIMBLK1": "BLOCK_RECORD",
                b"$DIMBLK2": "BLOCK_RECORD", b"$DIMLDRBLK": "BLOCK_RECORD"}


def name_table(r: "Rec", code: int, var: bytes | None = None) -> str | None:
    """The table whose entry this tag names, if it refers to one by name."""
    if r.type == "SECTION":
        return HEADER_NAMES.get(var) if var is not None and code != 9 else None
    if r.is_entity:
        if code == 8:
            return "LAYER"
        if code == 6:
            return "LTYPE"
        if code == 7 and r.type in TEXT_TYPES:
            return "STYLE"
        if code == 3 and r.type in DIM_TYPES:
            return "DIMSTYLE"
        if code == 2 and r.type == "INSERT":
            return "BLOCK_RECORD"
    elif r.type == "LAYER" and code == 6:
        return "LTYPE"
    return None


def same(a: tuple, b: tuple, rel: float = 1e-9) -> bool:
    """Two canonical forms say the same, allowing for floats that differ in their last digits."""
    if a == b:
        return True
    if len(a) != len(b):
        return False
    for (c1, v1), (c2, v2) in zip(a, b):
        if c1 != c2:
            return False
        if v1 == v2:
            continue
        if c1 in FLOAT_CODES and isinstance(v1, bytes) and isinstance(v2, bytes):
            try:
                if math.isclose(float(v1), float(v2), rel_tol=rel, abs_tol=1e-12):
                    continue
            except ValueError:
                pass
        return False
    return True
NOT_ENTITIES = frozenset(("SECTION", "ENDSEC", "TABLE", "ENDTAB", "EOF", "BLOCK", "ENDBLK", "CLASS"))
CODEPAGES = {f"ANSI_{n}": f"cp{n}" for n in (874, 932, 949, 1250, 1251, 1252, 1253, 1254, 1255, 1256, 1257, 1258)}
CODEPAGES.update({"ANSI_936": "gbk", "ANSI_950": "cp950", "ANSI_1361": "johab", "BIG5": "cp950", "GB2312": "gbk",
                  "KSC5601": "cp949", "JOHAB": "johab", "MACINTOSH": "mac_roman",
                  **{f"DOS{n}": f"cp{n}" for n in (437, 850, 852, 855, 857, 860, 861, 863, 864, 865, 869, 932)}})


class SpliceError(Exception):
    """The edit cannot be written without losing or guessing something; nothing was written."""


def _h(v: bytes) -> str:
    return v.strip().decode("latin-1").upper()


ENGINE_APP = b"CADCRAFT"  # CADCraft's own XDATA (its record of dimension associations): not part of the drawing


def _private(key: str) -> bool:
    """CADCraft's own bookkeeping (its handle seed, its application id), not part of the drawing."""
    return key.startswith("ROOT/CADCRAFT_") or key == "T:APPID:CADCRAFT"


def _drop_engine_xdata(tags: list) -> list:
    """The tags without the XDATA CADCraft keeps for itself."""
    out, skip = [], False
    for t in tags:
        if t[0] == 1001:
            skip = (t[2] if len(t) > 2 else t[1]).strip() == ENGINE_APP
        if not skip:
            out.append(t)
    return out


def _is_hex(h: str) -> bool:
    try:
        int(h, 16)
        return True
    except ValueError:
        return False


class Rec:
    """One record: the tags from a code-0 tag up to the next one."""

    __slots__ = ("type", "first", "last", "section", "handle", "owner", "name", "xdict", "entries",
                 "ptr340", "label", "table", "block", "parent", "children", "key", "index", "is_entity")

    def __init__(self, typ: str, first: int, last: int, index: int, section: str | None = None):
        self.type, self.first, self.last, self.index = typ, first, last, index
        self.section = section
        self.is_entity = section in ("ENTITIES", "BLOCKS") and typ not in NOT_ENTITIES
        self.handle = self.owner = self.name = self.xdict = None
        self.ptr340 = self.label = self.table = self.block = self.parent = self.key = None
        self.entries: list[tuple[str, str]] = []
        self.children: list[Rec] = []

    def __repr__(self) -> str:
        return f"<{self.type} {self.handle} {self.key}>"


class Dxf:
    """An ASCII DXF split into records, with every record's raw lines kept as they are."""

    def __init__(self, data: bytes, label: str = "drawing"):
        self.label = label
        if data.startswith(b"AutoCAD Binary DXF"):
            raise SpliceError(f"{label} is a binary DXF; cad-hand writes ASCII DXF only")
        self.nl = b"\r\n" if b"\r\n" in data[:65536] else b"\n"
        lines = data.split(self.nl)
        n = len(lines) - 1
        codes = self._codes(lines, n, label)
        i = 2 * len(codes)
        self.lines, self.codes, self.vals = lines, codes, lines[1:i:2]
        self.end_line = i  # lines from here on (after EOF) are kept as they are
        self.right = lines[0][:1] == b" " if lines else True  # codes right-aligned ("  0") or not
        self.version, self.encoding, self.handseed = "AC1009", "cp1252", 0
        self.recs: list[Rec] = []
        self.anon_hints: dict[str, str] = {}  # anonymous block name -> key suffix (see align_anon)
        self._parse()
        self._keys()

    @staticmethod
    def _codes(lines: list[bytes], n: int, label: str) -> list[int]:
        """The group codes up to and including the EOF record."""
        try:
            codes = list(map(int, lines[0:n:2]))
        except ValueError:
            codes = None  # something that is not a code: find where, the slow way
        if codes is not None:
            vals = lines[1:n:2]
            j = 0
            while True:  # the first EOF record ends the drawing
                try:
                    j = vals.index(b"EOF", j)
                except ValueError:
                    break
                if codes[j] == 0:
                    return codes[:j + 1]
                j += 1
            if not any(c == 0 and v.strip() == b"EOF" for c, v in zip(codes, vals)):
                return codes
        out: list[int] = []
        i = 0
        while i < n:
            try:
                c = int(lines[i])
            except ValueError:
                raise SpliceError(f"{label}: line {i + 1} should be a group code") from None
            out.append(c)
            i += 2
            if c == 0 and lines[i - 1].strip() == b"EOF":
                break
        return out

    def rekey(self, anon_hints: dict[str, str]) -> None:
        """Key the records again, with these anonymous blocks keyed as given."""
        self.anon_hints = anon_hints
        for r in self.recs:
            r.key = None
        self._keys()

    def anon_blocks(self) -> dict[str, tuple[str, tuple]]:
        """Each anonymous block's key suffix -> (its name, the handles of its entities)."""
        ents: dict[str, list] = defaultdict(list)
        for r in self.recs:
            if r.is_entity and r.section == "BLOCKS" and r.parent is None and r.block:
                ents[r.block].append(r.handle)
        out = {}
        for r in self.recs:
            if r.type == "BLOCK" and r.key and r.key.startswith("BLK:ANON"):
                out[r.key[4:]] = (r.block or "", tuple(ents.get(r.block or "", ())))
        return out

    def text(self, v: bytes) -> str:
        return v.strip().decode(self.encoding, "surrogateescape")

    # ---- parsing -----------------------------------------------------------------------
    def _parse(self) -> None:
        codes, vals = self.codes, self.vals
        zero: list[int] = []
        i = 0
        try:
            while True:
                i = codes.index(0, i)
                zero.append(i)
                i += 1
        except ValueError:
            pass
        self.preamble = zero[0] if zero else len(codes)
        section = table = block = None
        parent: Rec | None = None
        for k, s in enumerate(zero):
            e = zero[k + 1] if k + 1 < len(zero) else len(codes)
            r = Rec(vals[s].strip().decode("latin-1"), s, e, len(self.recs), section)
            self.recs.append(r)
            if r.type == "SECTION":
                section = r.name = vals[s + 1].strip().decode("latin-1") if e > s + 1 and codes[s + 1] == 2 else ""
                r.section = section
                if section == "HEADER":
                    self._header(r)
                continue
            sub, group, entry = None, False, None
            is_dict = r.type in DICTIONARIES
            # an entity that names no block needs only its head (handle, owner, extension dictionary)
            head_only = r.is_entity and r.type not in BLOCK_REFS
            for j in range(s + 1, e):
                c = codes[j]
                if head_only and (c == 100 or c == 1001):
                    break
                if c == 102:
                    v = vals[j].strip()
                    group = v.startswith(b"{")
                    if v == b"{ACAD_XDICTIONARY" and j + 1 < e and codes[j + 1] == 360:
                        r.xdict = _h(vals[j + 1])
                    continue
                if group:
                    continue
                if c == 5 or c == 105:
                    if r.handle is None:
                        r.handle = _h(vals[j])
                elif c == 330:
                    if sub is None and r.owner is None:
                        r.owner = _h(vals[j])
                elif c == 100:
                    sub = vals[j].strip()
                elif c == 2:
                    if r.name is None:
                        r.name = self.text(vals[j])
                elif is_dict and c == 3:
                    entry = self.text(vals[j])
                elif is_dict and c in (350, 360) and entry is not None:
                    r.entries.append((entry, _h(vals[j])))
                    entry = None
                elif c == 340 and r.ptr340 is None:
                    r.ptr340 = _h(vals[j])
                elif (c == 1 and (sub == b"AcDbLayout" or r.type == "CLASS")) or (c == 300 and r.type == "SCALE"):
                    if r.label is None:
                        r.label = self.text(vals[j])
            if r.type == "ENDSEC":
                section = table = block = None
            elif r.type == "TABLE":
                table = r.table = (r.name or "").upper()
            elif r.type == "ENDTAB":
                r.table, table = table, None
            elif section == "TABLES":
                r.table = table
            elif r.type == "BLOCK":
                block = r.block = (r.name or "").upper()
            elif r.type == "ENDBLK":
                r.block, block = block, None
            if r.is_entity:
                if section == "BLOCKS":
                    r.block = block
                if r.type in CHILDREN and parent is not None:
                    r.parent = parent
                    parent.children.append(r)
                    if r.type == "SEQEND":
                        parent = None
                else:
                    parent = r if r.type in ("POLYLINE", "INSERT") else None

    def _header(self, r: Rec) -> None:
        codes, vals = self.codes, self.vals
        name = None
        for j in range(r.first + 2, r.last):
            if codes[j] == 9:
                name = vals[j].strip()
            elif name == b"$ACADVER":
                self.version = vals[j].strip().decode("latin-1")
            elif name == b"$DWGCODEPAGE":
                self.encoding = CODEPAGES.get(vals[j].strip().decode("latin-1").upper(), "cp1252")
            elif name == b"$HANDSEED":
                self.handseed = int(vals[j].strip() or b"0", 16)
        if self.version >= "AC1021":
            self.encoding = "utf-8"

    # ---- keys --------------------------------------------------------------------------
    def _keys(self) -> None:
        self.by_handle: dict[str, Rec] = {}
        for r in self.recs:
            if r.handle and r.type != "SECTION":
                self.by_handle.setdefault(r.handle, r)
        refs: dict[str, Rec] = {}
        for r in self.recs:
            if r.is_entity and r.type in BLOCK_REFS and r.name and r.name.startswith("*"):
                refs.setdefault(r.name.upper(), r)
        block_entities: dict[str, list[Rec]] = defaultdict(list)
        for r in self.recs:
            if r.is_entity and r.parent is None and r.section == "BLOCKS":
                block_entities[r.block].append(r)
        position = {id(r): i for rs in block_entities.values() for i, r in enumerate(rs)}
        suffixes: dict[str, str] = {}
        busy: set[str] = set()
        brs = {(r.name or "").upper(): r for r in self.recs if r.type == "BLOCK_RECORD"}

        def suffix(name: str) -> str:
            name = name.upper()
            if name in suffixes:
                return suffixes[name]
            if name == "*MODEL_SPACE" or not name.startswith("*"):
                out = name
            elif name.startswith("*PAPER_SPACE"):
                br = brs.get(name)
                layout = self.by_handle.get(br.ptr340) if br is not None and br.ptr340 else None
                out = f"LAYOUT:{layout.label.upper()}" if layout is not None and layout.label else name
            elif name in self.anon_hints:
                out = self.anon_hints[name]
            elif name in busy or name not in refs:
                out = f"ANON?:{name}"
            else:
                busy.add(name)
                out = f"ANON({entity_key(refs[name])})"
                busy.discard(name)
            suffixes[name] = out
            return out

        def entity_key(r: Rec) -> str:
            if r.key is not None:
                return r.key
            if r.parent is not None:
                k = f"{entity_key(r.parent)}/{r.parent.children.index(r)}"
            elif r.section == "BLOCKS" and r.block and r.block.startswith("*") and \
                    r.block != "*MODEL_SPACE" and not r.block.startswith("*PAPER_SPACE"):
                k = f"{suffix(r.block)}#{position[id(r)]}"
            elif r.handle:
                k = f"H:{r.handle}"
            else:
                k = f"E?:{r.section}:{r.index}"
            r.key = k
            return k

        self.block_suffix = suffix
        self.suffixes = suffixes
        taken: Counter = Counter()

        def give(r: Rec, k: str) -> None:
            taken[k] += 1
            r.key = k if taken[k] == 1 else f"{k}#dup{taken[k] - 1}"

        for r in self.recs:
            t = r.type
            if r.is_entity:
                give(r, entity_key(r))
            elif t == "SECTION":
                give(r, f"SEC:{r.name}")
            elif t == "ENDSEC":
                give(r, f"ENDSEC:{r.section}")
            elif t == "EOF":
                give(r, "EOF")
            elif t == "CLASS":
                give(r, f"CLASS:{r.label}")
            elif t == "TABLE":
                give(r, f"TABLE:{r.table}")
            elif t == "ENDTAB":
                give(r, f"ENDTAB:{r.table}")
            elif t == "BLOCK_RECORD":
                give(r, f"BR:{suffix(r.name or '')}")
            elif t == "BLOCK":
                give(r, f"BLK:{suffix(r.name or '')}")
            elif t == "ENDBLK":
                give(r, f"EBLK:{suffix(r.block or '')}")
            elif r.section == "TABLES":
                give(r, f"T:{r.table}:{(r.name or '').upper()}")
        # objects: by their path through dictionaries, or as the extension dictionary of their owner
        todo = [r for r in self.recs if r.key is not None and r.xdict]
        root = next((r for r in self.recs if r.section == "OBJECTS" and r.type in DICTIONARIES), None)
        if root is not None and root.key is None:
            give(root, "ROOT")
            todo.append(root)
        while todo:
            r = todo.pop()
            if r.xdict:
                x = self.by_handle.get(r.xdict)
                if x is not None and x.key is None:
                    give(x, f"{r.key}.XD")
                    todo.append(x)
            for name, h in r.entries:
                c = self.by_handle.get(h)
                if c is None or c.key is not None:
                    continue
                give(c, f"{r.key}/{(c.label if c.type == 'SCALE' and c.label else name).upper()}")
                todo.append(c)
        # ACDSDATA has no handles: a schema is known by its name, a record by its schema and the
        # object whose data it holds
        for r in self.recs:
            if r.key is None and r.section == "ACDSDATA" and r.type in ("ACDSSCHEMA", "ACDSRECORD"):
                first = {}
                for j in range(r.first + 1, r.last):
                    if self.codes[j] == 101:
                        break
                    first.setdefault(self.codes[j], self.vals[j].strip())
                if r.type == "ACDSSCHEMA":
                    give(r, f"ACDSSCHEMA:{self.text(first.get(1, b''))}")
                else:
                    target = self.by_handle.get(_h(first.get(320, b"0")))
                    what = target.key if target is not None else f"?{_h(first.get(320, b'0'))}"
                    give(r, f"ACDS:{first.get(90, b'').decode('latin-1')}:{what}")
        for r in self.recs:
            if r.key is None:
                owner = self.by_handle.get(r.owner or "")
                give(r, f"OBJ?:{r.type}:{owner.key if owner is not None else r.owner}")
        self.by_key = {r.key: r for r in self.recs}
        self.key_of = {h: r.key for h, r in self.by_handle.items()}

    # ---- tags --------------------------------------------------------------------------
    def tags(self, r: Rec) -> list[tuple]:
        """The record's tags as (code, canonical value, raw value, raw code line): handles in
        canonical values are replaced by keys."""
        out: list[tuple] = []
        head = True
        header = r.type == "SECTION"
        names = r.type in BLOCK_REFS or r.type == "BLOCK_RECORD"
        lines = self.lines
        for j in range(r.first, r.last):
            c, v = self.codes[j], self.vals[j]
            if c == 100 or c == 1001:
                head = False
            if header and c == 5:
                cv: object = "SEED"
            elif c in POINTERS or (c == 5 and not head):
                h = _h(v)
                cv = "0" if h == "0" else self.key_of.get(h, f"?{h}")
            elif (c == 5 or c == 105) and head:
                cv = "SELF"
            elif ((names and c == 2) or (r.type == "BLOCK" and c in (2, 3))) and v.strip().startswith(b"*"):
                cv = "@" + self.block_suffix(self.text(v))
            else:
                cv = v
            out.append((c, cv, v, lines[2 * j]))
        return out

    def cform(self, r: Rec, derived: bool = True) -> tuple:
        """What a record says, independent of handles and of dictionary entry order (and, with
        derived=False, of header variables a writer computes)."""
        tags = _drop_engine_xdata(self.tags(r))
        if not derived and r.type == "SECTION":  # the variables a drawing states, as a set
            segs = [(k, s, e) for k, s, e in segments(tags, "SECTION") if k[0] != "VAR" or k[1] not in DERIVED_VARS]
            segs.sort(key=lambda x: x[0][1] if x[0][0] == "VAR" else b"")
            tags = [tags[0]] + [x for _k, s, e in segs for x in tags[s:e]]
        ct = [(c, cv) for c, cv, _v, _l in tags]
        if r.type in DICTIONARIES:
            entries = sorted((str(ct[i + 1][1]), ct[i + 1][0]) for i in range(len(ct) - 1)
                             if ct[i][0] == 3 and ct[i + 1][0] in (350, 360))
            ct = [t for t in ct if t[0] not in (3, 350, 360)] + entries
        return tuple(ct)


# ---- merging ---------------------------------------------------------------------------
@dataclass
class Item:
    """One tag of a written record: copied from ours or taken from theirs."""

    src: str        # "O" (ours: written as it was) or "T" (theirs: handles mapped, text transcoded)
    code: int
    cval: object    # canonical value (keys for pointers)
    raw: bytes      # raw value line in its source file
    cline: bytes    # raw code line in its source file


def _items(src: str, tags) -> list[Item]:
    return [Item(src, *t) for t in tags]


def _v(seq) -> list[tuple]:
    return [(t[0], t[1]) for t in seq]


def segments(tags: list[tuple], typ: str) -> list[tuple[tuple, int, int]]:
    """Split a record's tags (index 0 is the code-0 tag) into parts that merge independently."""
    segs: list[tuple[tuple, int, int]] = []
    seen: Counter = Counter()
    key: tuple = ("HEAD", 0)
    start, i, n, head = 1, 1, len(tags), True

    def close(end: int) -> None:
        if end > start:
            segs.append((key, start, end))

    while i < n:
        c, v = tags[i][0], tags[i][2].strip()
        if c == 102 and head and v.startswith(b"{"):
            close(i)
            j = i + 1
            while j < n and not (tags[j][0] == 102 and tags[j][2].strip() == b"}"):
                j += 1
            segs.append((("APP", v), i, min(j + 1, n)))
            seen["HEAD"] += 1
            key, i = ("HEAD", seen["HEAD"]), min(j + 1, n)
            start = i
            continue
        if c == 100:
            close(i)
            head, key, start = False, ("SUB", v, seen[v]), i
            seen[v] += 1
        elif c == 1001:
            close(i)
            head, key, start = False, ("XD", v), i
        elif c == 9 and typ == "SECTION":
            close(i)
            key, start = ("VAR", v), i
        i += 1
    close(n)
    return segs


def _seq_merge(o, b, t, out: list[Item]) -> None:
    """Apply the edit base -> theirs of one part to ours. The edit is the alignment of the two
    code sequences (difflib): changed values, tags inserted, tags deleted. Each base tag is
    found in ours by its code and occurrence, so tags only ours has (CADCraft never read
    them) stay where they are."""
    occ: Counter = Counter()
    opos: dict[tuple[int, int], int] = {}
    for k, x in enumerate(o):
        opos[(x[0], occ[x[0]])] = k
        occ[x[0]] += 1
    occ.clear()
    bmap: list[int | None] = []
    for x in b:
        bmap.append(opos.get((x[0], occ[x[0]])))
        occ[x[0]] += 1

    def anchor(i: int) -> int:  # ours' index of the last base tag before i that ours has
        for j in range(i - 1, -1, -1):
            if bmap[j] is not None:
                return bmap[j]
        return -1
    repl: dict[int, Item | None] = {}
    inserts: dict[int, list[Item]] = defaultdict(list)
    sm = SequenceMatcher(None, [x[0] for x in b], [x[0] for x in t], autojunk=False)
    for op, i1, i2, j1, j2 in sm.get_opcodes():
        if op == "equal":
            for i, j in zip(range(i1, i2), range(j1, j2)):
                if b[i][1] != t[j][1]:
                    if bmap[i] is not None:
                        repl[bmap[i]] = Item("T", *t[j])
                    else:
                        inserts[anchor(i)].append(Item("T", *t[j]))
            continue
        for i in range(i1, i2):
            if bmap[i] is not None:
                repl[bmap[i]] = None
        inserts[anchor(i1)].extend(Item("T", *t[j]) for j in range(j1, j2))
    out.extend(inserts[-1])
    for k, x in enumerate(o):
        if k in repl:
            if repl[k] is not None:
                out.append(repl[k])
        else:
            out.append(Item("O", *x))
        out.extend(inserts[k])


def _entries_merge(o, b, t, out: list[Item], lead: frozenset, follow: frozenset | None) -> None:
    """Merge a part made of entries (a lead tag, optionally followed by one tag; keyed by the
    pointer they hold): entries the edit removed go, entries it added come at the end, the
    remaining tags merge by value."""
    def split(seq):
        fixed, entries, order, i = [], {}, [], 0
        while i < len(seq):
            c = seq[i][0]
            if c in lead and follow is not None and i + 1 < len(seq) and seq[i + 1][0] in follow:
                k = (str(seq[i + 1][1]), seq[i + 1][0]) if c == 3 else (str(seq[i][1]), c)
                entries[k], i = seq[i:i + 2], i + 2
                order.append(k)
            elif c in lead and follow is None:
                k = (str(seq[i][1]), c)
                entries[k], i = seq[i:i + 1], i + 1
                order.append(k)
            else:
                fixed.append(seq[i])
                i += 1
        return fixed, entries, order
    of, oe, oorder = split(o)
    bf, be, _ = split(b)
    tf, te, torder = split(t)
    _seq_merge(of, bf, tf, out)
    for k in oorder:
        if k in be and k not in te:
            continue  # removed by the edit
        if k in be and k in te and _v(be[k]) != _v(te[k]):
            out.extend(_items("T", te[k]))
        else:
            out.extend(_items("O", oe[k]))
    for k in torder:
        if k not in be and k not in oe:
            out.extend(_items("T", te[k]))


ENTRY_PARTS = {
    ("APP", b"{ACAD_REACTORS"): (frozenset((330,)), None),
    ("SUB", b"AcDbDictionary"): (frozenset((3,)), frozenset((350, 360))),
    ("SUB", b"AcDbGroup"): (frozenset((340,)), None),
    ("SUB", b"AcDbSortentsTable"): (frozenset((331,)), frozenset((5,))),
}


def merge(o: list[tuple], b: list[tuple], t: list[tuple], typ: str, notes: list[str],
          prefer: bool = False) -> list[Item]:
    """Three-way merge of one record (tag lists as Dxf.tags gives them). With prefer, each part
    the edit changed is taken from theirs whole, dropping tags of ours CADCraft never read
    there (for a record whose merge CADCraft did not read back as it wrote it)."""
    items = [Item("O", *o[0])]
    os_, bs, ts = (segments(x, typ) for x in (o, b, t))
    om = {k: o[s:e] for k, s, e in os_}
    bm = {k: b[s:e] for k, s, e in bs}
    tm = {k: t[s:e] for k, s, e in ts}
    # ours' order, with parts only theirs has after the part that precedes them in theirs
    order = [k for k, _s, _e in os_]
    for i, (k, _s, _e) in enumerate(ts):
        if k not in om:
            prev = next((ts[j][0] for j in range(i - 1, -1, -1) if ts[j][0] in order), None)
            order.insert(order.index(prev) + 1 if prev is not None else 0, k)
    for k in order:
        ok_, bk, tk = om.get(k), bm.get(k), tm.get(k)
        bv = _v(bk) if bk is not None else None
        tv = _v(tk) if tk is not None else None
        if bv == tv:
            if ok_ is not None:
                items.extend(_items("O", ok_))
        elif tk is None:
            pass  # the edit removed this part
        elif ok_ is None or bk is None or prefer:
            if ok_ is not None:
                notes.append(f"{_name(k)} taken from CADCraft" if prefer else
                             f"{_name(k)} replaced; CADCraft had not read the original's")
            items.extend(_items("T", tk))
        elif k[:2] in ENTRY_PARTS:
            _entries_merge(ok_, bk, tk, items, *ENTRY_PARTS[k[:2]])
        else:
            _seq_merge(ok_, bk, tk, items)
    return items


def _name(k: tuple) -> str:
    v = k[1].decode("latin-1") if len(k) > 1 and isinstance(k[1], bytes) else ""
    return {"SUB": f"subclass {v}", "XD": f"XDATA of {v}", "APP": f"group {v}",
            "VAR": f"header variable {v}"}.get(k[0], "record head")


# ---- splicing --------------------------------------------------------------------------
@dataclass
class Report:
    added: list[tuple[str, str, str]] = field(default_factory=list)     # (key, type, handle in the result)
    removed: list[tuple[str, str, str]] = field(default_factory=list)   # (key, type, handle in the original)
    changed: list[tuple[str, str, str]] = field(default_factory=list)   # (key, type, handle)
    notes: list[str] = field(default_factory=list)
    untouched: int = 0
    handseed: str = ""

    def handles(self, which: str = "added removed changed") -> set[str]:
        return {h for w in which.split() for _k, _t, h in getattr(self, w) if h}


class Splicer:
    def __init__(self, ours: bytes, base: bytes, theirs: bytes, prefer: set[str] | frozenset = frozenset()):
        self.O = Dxf(ours, "the original")
        self.B = Dxf(base, "CADCraft's save before the edit")
        self.T = Dxf(theirs, "CADCraft's save after the edit")
        if not (self.O.version == self.B.version == self.T.version):
            raise SpliceError(f"the original is {self.O.version} and CADCraft saves it as {self.T.version}, so the "
                              "original's records cannot be kept as they are; the drawing can only be "
                              f"written whole as {self.T.version} (an upgrade)")
        align_anon(self.B, self.O)
        align_anon(self.T, self.B)
        self.prefer = prefer  # keys whose changed parts are taken from theirs whole (see splice())
        self.report = Report()
        self.anon: dict[str, str] = {}
        self.synth: dict[str, str] = {}  # records the splice makes itself (key -> type): draw order tables

    def run(self) -> bytes:
        O, B, T, rep = self.O, self.B, self.T, self.report
        bk, tk, ok = B.by_key, T.by_key, O.by_key
        added = [k for k in tk if k not in bk and not _private(k)]
        removed = [k for k in bk if k not in tk and not _private(k)]
        changed = self._changed()
        # CADCraft writes a CLASS for each type in use: ours keeps its classes and only gains new ones
        added = [k for k in added if not (k.startswith("CLASS:") and k in ok)]
        removed = [k for k in removed if not k.startswith("CLASS:")]
        changed = [k for k in changed if not k.startswith("CLASS:")]
        # renamed table entries: the same record (it keeps its handle and what CADCraft did not
        # read), and every reference to the old name follows, also in records CADCraft never read
        self.subs = self._renames(added, removed, changed)
        if self.subs:
            changed = [k for k in changed if not self._only_renamed(bk[k], tk[k])]
        # an anonymous block whose content the edit touched is written again as a whole
        dirty = {k.rsplit("#", 1)[0] for k in added + removed + changed if k.startswith("ANON") and "#" in k}
        drop = {k for s in dirty for k in ok if k.startswith(s + "#")}
        fresh = {k for s in dirty for k in tk if k.startswith(s + "#")}
        # records written anew in place of ours: their type or their container changed
        moved: set[str] = set()
        made: set[str] = set()  # made by CADCraft when it read the file, then changed by the edit
        for k in changed:
            if k in fresh:
                continue
            if k not in ok:
                if tk[k].is_entity:
                    raise SpliceError(f"the edit changed {tk[k].type} {k}, which is not in the original "
                                      "(CADCraft gave it another handle when it read the file)")
                made.add(k)
                rep.notes.append(f"{tk[k].type} {k}: CADCraft made it when reading the file and the edit "
                                 "changed it, so it is written")
                continue
            if ok[k].type != tk[k].type or (tk[k].is_entity and self._container(B, bk[k]) != self._container(T, tk[k])):
                moved.add(k)
        for k in list(moved):  # children go with their parent
            moved.update(c.key for c in tk[k].children)
            drop.update(c.key for c in ok[k].children)
        for k in added:
            if k in ok and k not in fresh:
                raise SpliceError(f"the edit added {tk[k].type} {k}, which the original already has "
                                  "(CADCraft had not read the original's)")
        # keys of ours (removed, or written anew) and keys of theirs (new) are separate spaces:
        # an anonymous block written again has the same keys on both sides
        gone = {k for k in removed if k in ok} | drop
        for k in list(gone):
            gone.update(c.key for c in ok[k].children)
        gone_all = gone | {k for k in moved if k in ok}
        new = [k for k in tk if (k in fresh or k in moved or k in made or (k in added and k not in fresh))]
        # merge what the edit changed in place
        out_rec: dict[str, list[Item]] = {}
        for k in changed:
            if k in moved or k in fresh or k not in ok:
                continue
            notes: list[str] = []
            out_rec[k] = merge(O.tags(ok[k]), _drop_engine_xdata(B.tags(bk[k])), _drop_engine_xdata(T.tags(tk[k])),
                               ok[k].type, notes, k in self.prefer)
            rep.changed.append((k, ok[k].type, ok[k].handle or ""))
            rep.notes.extend(f"{ok[k].type} {ok[k].handle}: {n}" for n in notes)
        # what the written records point to and ours lacks (a table style CADCraft made, say)
        pulled = self._pull(new, out_rec, gone_all)
        if pulled:
            tpos = {r.key: r.index for r in T.recs}
            new = sorted(set(new) | set(pulled), key=tpos.__getitem__)
        self.handles = self._allocate(new, fresh)
        new_items = {k: _items("T", _drop_engine_xdata(T.tags(tk[k]))) for k in new}
        for k in new:
            if k in ok and k in moved:
                rep.changed.append((k, tk[k].type, ok[k].handle or ""))
            else:
                rep.added.append((k, tk[k].type, self.handles.get(k, "")))
        for k in sorted(gone):
            rep.removed.append((k, ok[k].type, ok[k].handle or ""))
        gone_h = {ok[k].handle for k in gone if ok[k].handle}
        if gone_h:
            self._cascade(gone, gone_all, gone_h, out_rec)
        if self.subs:
            self._propagate(out_rec, gone_all)
        # place the new records: after the record before them in theirs, in the same container
        after: dict[tuple, list[str]] = defaultdict(list)
        before: dict[tuple, list[str]] = defaultdict(list)
        old = set(ok) - gone_all
        placed: set[str] = set()
        for k in new:
            anchor, where = self._place(k, old, placed)
            (after if where == "after" else before)[anchor].append(k)
            placed.add(k)
        self._draw_order(dirty, gone_all, out_rec, new_items, before)
        self._recount(new, gone_all, out_rec)
        return self._render(out_rec, new_items, after, before, gone_all)

    # ---- draw order ----------------------------------------------------------------------
    def _draw_order(self, dirty: set[str], gone_all: set[str], out_rec: dict[str, list[Item]],
                    new_items: dict[str, list[Item]], before: dict[tuple, list[str]]) -> None:
        """CADCraft keeps draw order as the order of the entities in its file: it reads a
        SORTENTSTABLE and writes none. Where the edit changed that order (draworder, hatchtoback,
        a new entity anywhere but on top), the original gets it the way AutoCAD keeps it, in the
        container's SORTENTSTABLE (made if there is none); the entities stay where they are."""
        O, B, T = self.O, self.B, self.T

        def order(doc: Dxf) -> dict[str, list[str]]:
            by: dict[str, list[str]] = defaultdict(list)
            for r in doc.recs:
                if r.is_entity and r.parent is None:
                    c = self._container(doc, r)
                    if c[0] == "OWNER":
                        by[c[1]].append(r.key)
            return by
        bo, to = order(B), order(T)
        for br_key, tkeys in to.items():
            br = O.by_key.get(br_key)
            if br is None or br.type != "BLOCK_RECORD" or br_key in gone_all or br_key[3:] in dirty:
                continue  # a container that is new or written again whole is in theirs' order already
            bkeys = bo.get(br_key, [])
            bset, tset = set(bkeys), set(tkeys)
            if [k for k in bkeys if k in tset] == [k for k in tkeys if k in bset] and tset <= bset:
                continue  # nothing new here, and the same order: ours draws as it did
            keys = [k for k in tkeys if k in self.handles]
            if self._drawn_as(br, keys, gone_all) != keys:
                self._sort_table(br, keys, out_rec, new_items, before)

    def _drawn_as(self, br: Rec, keys: list[str], gone_all: set[str]) -> list[str]:
        """The order the result draws these entities of br in, without a new table: by sort
        handle (ours' SORTENTSTABLE for entities it lists, their own handle for the rest), then
        by place in the file (a new entity goes after the one before it in theirs)."""
        O = self.O
        sort: dict[str, int] = {}
        tab = O.by_key.get(f"{br.key}.XD/ACAD_SORTENTS")
        if tab is not None and tab.type == "SORTENTSTABLE":
            tags = O.tags(tab)
            for i in range(len(tags) - 1):
                if tags[i][0] == 331 and tags[i + 1][0] == 5 and _is_hex(_h(tags[i + 1][2])):
                    sort[tags[i][1]] = int(_h(tags[i + 1][2]), 16)
        pos: dict[str, float] = {}
        last, step = -1.0, 0.0
        for k in keys:
            r = O.by_key.get(k)
            if r is not None and k not in gone_all:
                last, step = float(r.index), 0.0
                pos[k] = last
            else:
                step += 1e-6
                pos[k] = last + 0.5 + step
        return sorted(keys, key=lambda k: (sort.get(k, int(self.handles[k], 16)), pos[k]))

    def _sort_table(self, br: Rec, keys: list[str], out_rec: dict[str, list[Item]],
                    new_items: dict[str, list[Item]], before: dict[tuple, list[str]]) -> None:
        """Write br's SORTENTSTABLE so that its entities draw in the order of keys: each takes
        as sort handle the handle at its place in the sorted handles of all of them, and is
        listed when that is not its own."""
        O, rep = self.O, self.report
        code = (lambda c: f"{c:>3}".encode()) if O.right else (lambda c: str(c).encode())

        def item(c: int, v: str) -> Item:
            return Item("O", c, v.encode(), v.encode(), code(c))
        hs = [self.handles[k] for k in keys]
        pairs: list[Item] = []
        for h, s in zip(hs, sorted(int(h, 16) for h in hs)):
            if int(h, 16) != s:
                pairs += [item(331, h), item(5, f"{s:X}")]
        tkey = f"{br.key}.XD/ACAD_SORTENTS"
        tab = O.by_key.get(tkey)
        if tab is not None and tab.type == "SORTENTSTABLE":
            items = out_rec.get(tkey) or _items("O", O.tags(tab))
            i = next((i for i, it in enumerate(items) if it.code == 100), len(items) - 1)
            if i + 1 < len(items) and items[i + 1].code == 330:
                i += 1  # the block record it sorts
            out_rec[tkey] = items[:i + 1] + pairs + [it for it in items[i + 1:] if it.code >= 1000]
            self._changed_note(tkey, tab, "draw order written")
            return
        if not pairs:
            return
        if "ENDSEC:OBJECTS" not in O.by_key:
            raise SpliceError("the edit changed the draw order, and the original has no OBJECTS section to keep it in")
        th = self._new_handle()
        xd = O.by_handle.get(br.xdict or "")
        if xd is not None and xd.type in DICTIONARIES:
            items = out_rec.get(xd.key) or _items("O", O.tags(xd))
            j = next((i for i, it in enumerate(items) if it.code == 1001), len(items))
            out_rec[xd.key] = items[:j] + [item(3, "ACAD_SORTENTS"), item(360, th)] + items[j:]
            self._changed_note(xd.key, xd, "draw order table added to it")
            dh = xd.handle
        else:
            dh = self._new_handle()
            items = out_rec.get(br.key) or _items("O", O.tags(br))
            j = next(i for i, it in enumerate(items) if it.code in (5, 105)) + 1
            while j < len(items) and items[j].code == 102 and items[j].raw.strip().startswith(b"{"):
                while j < len(items) and not (items[j].code == 102 and items[j].raw.strip() == b"}"):
                    j += 1
                j += 1
            out_rec[br.key] = items[:j] + [item(102, "{ACAD_XDICTIONARY"), item(360, dh), item(102, "}")] + items[j:]
            self._changed_note(br.key, br, "extension dictionary added for its draw order")
            dkey = f"{br.key}.XD"
            new_items[dkey] = [item(0, "DICTIONARY"), item(5, dh), item(330, br.handle), item(100, "AcDbDictionary"),
                               item(280, "1"), item(281, "1"), item(3, "ACAD_SORTENTS"), item(360, th)]
            self.synth[dkey] = "DICTIONARY"
            before[("O", "ENDSEC:OBJECTS")].append(dkey)
            rep.added.append((dkey, "DICTIONARY", dh))
        new_items[tkey] = [item(0, "SORTENTSTABLE"), item(5, th), item(102, "{ACAD_REACTORS"), item(330, dh),
                           item(102, "}"), item(330, dh), item(100, "AcDbSortentsTable"), item(330, br.handle)] + pairs
        self.synth[tkey] = "SORTENTSTABLE"
        before[("O", "ENDSEC:OBJECTS")].append(tkey)
        rep.added.append((tkey, "SORTENTSTABLE", th))

    def _new_handle(self) -> str:
        h = self.next_handle
        self.next_handle += 1
        return f"{h:X}"

    def _changed_note(self, k: str, r: Rec, note: str) -> None:
        if all(x != k for x, _t, _h in self.report.changed):
            self.report.changed.append((k, r.type, r.handle or ""))
        self.report.notes.append(f"{r.type} {r.handle}: {note}")

    def _changed(self) -> list[str]:
        """Keys of records both of CADCraft's saves have, that the edit changed. Both are written
        by the same writer, so a record with the same bytes in both is unchanged, unless it names
        a handle or an anonymous block that stands for something else in the other save (CADCraft
        writes handles and names with no spaces around them, so they are found as they are)."""
        B, T = self.B, self.T
        moved: set[bytes] = set()
        for h in B.key_of.keys() | T.key_of.keys():
            if B.key_of.get(h) != T.key_of.get(h):
                moved.update((h.encode("latin-1"), h.lower().encode("latin-1")))
        for name in B.suffixes.keys() | T.suffixes.keys():
            if B.suffixes.get(name) != T.suffixes.get(name):
                moved.update((name.encode("utf-8", "surrogateescape"), name.lower().encode("utf-8", "surrogateescape")))
        out = []
        for k, t in T.by_key.items():
            b = B.by_key.get(k)
            if b is None or _private(k):
                continue
            if self._same_bytes(b, t, moved):
                continue
            if B.cform(b) != T.cform(t):
                out.append(k)
        return out

    def _same_bytes(self, b: Rec, t: Rec, moved: set[bytes]) -> bool:
        """b (of base) and t (of theirs) have the same lines, but for pointers to the same
        record under another handle (CADCraft numbers tables and objects again on each save);
        and no line they share names a handle or block that stands for something else in each."""
        B, T = self.B, self.T
        bl, tl = B.lines[2 * b.first:2 * b.last], T.lines[2 * t.first:2 * t.last]
        if len(bl) != len(tl):
            return False
        diffs = list(compress(range(len(bl)), map(ne, bl, tl)))
        hit = moved.intersection(B.vals[b.first:b.last])
        if hit:
            vals, differ = B.vals[b.first:b.last], {i >> 1 for i in diffs}
            for v in hit:
                j = vals.index(v)
                while True:
                    if j not in differ:
                        return False
                    try:
                        j = vals.index(v, j + 1)
                    except ValueError:
                        break
        for i in diffs:
            if not i & 1:
                return False  # a code differs
            j = i >> 1
            c = B.codes[b.first + j]
            if c == 5 or c == 105:
                head = B.codes[b.first:b.first + j]
                if b.type == "SECTION" or not (100 in head or 1001 in head):
                    continue  # the record's own handle
            elif c not in POINTERS:
                return False
            hb, ht = _h(bl[i]), _h(tl[i])
            if B.key_of.get(hb, "?" + hb) != T.key_of.get(ht, "?" + ht) or hb == "0" or ht == "0":
                return False
        return True

    def _pull(self, new: list[str], out_rec: dict[str, list[Item]], gone_all: set[str]) -> list[str]:
        """Records of theirs that what is written points to and ours does not have: written too,
        each with an entry in its dictionary when that dictionary is ours."""
        O, T, rep = self.O, self.T, self.report
        have = (set(O.by_key) - gone_all) | set(new)
        todo: list[tuple[int, object]] = []
        for k in new:
            todo += [(c, cv) for c, cv, _r, _l in _drop_engine_xdata(T.tags(T.by_key[k]))]
        for items in out_rec.values():
            todo += [(it.code, it.cval) for it in items if it.src == "T"]
        pulled: list[str] = []
        while todo:
            c, cv = todo.pop()
            if c not in POINTERS or c in OPTIONAL_POINTERS or not isinstance(cv, str) or cv in have \
                    or cv == "0" or cv not in T.by_key:
                continue
            r = T.by_key[cv]
            if r.is_entity:
                continue  # an entity ours lacks: left for _value to refuse
            have.add(cv)
            pulled.append(cv)
            todo += [(c2, cv2) for c2, cv2, _r, _l in T.tags(r)]
            owner = T.by_key.get(T.key_of.get(r.owner or "", ""))
            if owner is None or owner.key not in O.by_key or owner.key in gone_all or owner.type not in DICTIONARIES:
                continue
            tags = T.tags(owner)
            entry = next(((tags[i], tags[i + 1]) for i in range(len(tags) - 1)
                          if tags[i][0] == 3 and tags[i + 1][0] in (350, 360) and tags[i + 1][1] == cv), None)
            if entry is None:
                continue
            items = out_rec.get(owner.key) or _items("O", O.tags(O.by_key[owner.key]))
            at = next((i for i, it in enumerate(items) if it.code == 1001), len(items))
            out_rec[owner.key] = items[:at] + [Item("T", *entry[0]), Item("T", *entry[1])] + items[at:]
            if all(k != owner.key for k, _t, _h in rep.changed):
                rep.changed.append((owner.key, owner.type, O.by_key[owner.key].handle or ""))
        if pulled:
            rep.notes.append(f"also written, because what the edit wrote points to them: "
                             f"{', '.join(T.by_key[k].type + ' ' + k for k in pulled[:6])}"
                             + (f" and {len(pulled) - 6} more" if len(pulled) > 6 else ""))
        return pulled

    def _recount(self, new: list[str], gone_all: set[str], out_rec: dict[str, list[Item]]) -> None:
        """A table that gained or lost entries states its new count (code 70 of its head)."""
        O, T = self.O, self.T
        touched = {O.by_key[k].table for k in gone_all if O.by_key[k].section == "TABLES"} | \
            {T.by_key[k].table for k in new if T.by_key[k].section == "TABLES"}
        for table in touched - {None}:
            head = O.by_key.get(f"TABLE:{table}")
            if head is None or head.key in gone_all:
                continue
            n = sum(1 for r in O.recs if r.table == table and r.type not in ("TABLE", "ENDTAB")
                    and r.key not in gone_all) + \
                sum(1 for k in new if T.by_key[k].table == table and T.by_key[k].type not in ("TABLE", "ENDTAB")
                    and not (k in O.by_key and k not in gone_all))
            items = out_rec.get(head.key) or _items("O", O.tags(head))
            i = next((i for i, it in enumerate(items) if it.code == 70), None)
            if i is None or items[i].raw.strip() == str(n).encode():
                continue
            raw = items[i].raw
            width = len(raw) if raw[:1] == b" " else 0
            items = items[:i] + [Item("O", 70, None, str(n).rjust(width).encode(), items[i].cline)] + items[i + 1:]
            out_rec[head.key] = items
            if all(k != head.key for k, _t, _h in self.report.changed):
                self.report.changed.append((head.key, "TABLE", head.handle or ""))

    # ---- renames -----------------------------------------------------------------------
    def _renames(self, added: list[str], removed: list[str], changed: list[str]) -> dict[str, dict[str, str]]:
        """Pair table entries the edit removed with ones it added where that is a rename, and
        key theirs as ours. Returns {table: {OLD NAME: new name}}."""
        B, T = self.B, self.T
        rm: dict[str, list[str]] = defaultdict(list)
        ad: dict[str, list[str]] = defaultdict(list)
        for k in removed:
            r = B.by_key[k]
            if r.type in RENAMEABLE and r.section == "TABLES" and r.name and not r.name.startswith("*"):
                rm[r.type].append(k)
        for k in added:
            r = T.by_key[k]
            if r.type in RENAMEABLE and r.section == "TABLES" and r.name and not r.name.startswith("*"):
                ad[r.type].append(k)
        subs: dict[str, dict[str, str]] = {}
        for typ, olds in rm.items():
            news = ad.get(typ, [])
            if len(olds) != len(news):
                continue
            for kx, ky in zip(olds, news):
                b, t = B.by_key[kx], T.by_key[ky]
                if not self._is_rename(typ, b, t):
                    continue
                subs.setdefault(typ, {})[b.name.upper()] = t.name
                pairs = [(ky, kx)]
                if typ == "BLOCK_RECORD":
                    pairs += [(f"{p}{ky[3:]}", f"{p}{kx[3:]}") for p in ("BLK:", "EBLK:")]
                for new, old in pairs:
                    for k in [k for k in T.by_key if k == new or k.startswith((new + ".", new + "/"))]:
                        moved = old + k[len(new):]
                        r = T.by_key.pop(k)
                        r.key = moved
                        T.by_key[moved] = r
                        if r.handle:
                            T.key_of[r.handle] = moved
                        if k in added:
                            added.remove(k)
                        if moved in removed:
                            removed.remove(moved)
                        if moved in B.by_key and moved not in changed and \
                                B.cform(B.by_key[moved]) != T.cform(r):
                            changed.append(moved)
        if subs:  # pointers to the re-keyed records now read as in base: compare again
            changed[:] = [k for k in changed if k in B.by_key and k in T.by_key and
                          B.cform(B.by_key[k]) != T.cform(T.by_key[k])]
        return subs

    def _is_rename(self, typ: str, b: Rec, t: Rec) -> bool:
        """b (base) became t (theirs): what referred to b by name refers to t, or nothing refers
        to it and the two say the same apart from the name."""
        B, T = self.B, self.T
        old, new = b.name.upper(), t.name.upper()
        for r in B.recs:
            if not r.is_entity:
                continue
            for c, v in zip(B.codes[r.first:r.last], B.vals[r.first:r.last]):
                if name_table(r, c) == typ and B.text(v).upper() == old:
                    tr = T.by_key.get(r.key)
                    return tr is not None and any(
                        name_table(tr, c2) == typ and T.text(v2).upper() == new
                        for c2, v2 in zip(T.codes[tr.first:tr.last], T.vals[tr.first:tr.last]))
        return [x for x in B.cform(b) if x[0] != 2] == [x for x in T.cform(t) if x[0] != 2]

    def _only_renamed(self, b: Rec, t: Rec) -> bool:
        """b and t differ only in names that were renamed (ours gets those by propagation)."""
        bt, tt = self.B.tags(b), self.T.tags(t)
        if len(bt) != len(tt):
            return False
        var = None
        for (c1, v1, r1, _l1), (c2, v2, r2, _l2) in zip(bt, tt):
            if c1 != c2:
                return False
            if b.type == "SECTION" and c1 == 9:
                var = r1.strip()
            if v1 == v2:
                continue
            table = name_table(b, c1, var)
            if table is None or self.subs.get(table, {}).get(self.B.text(r1).upper()) != self.T.text(r2):
                return False
        return True

    def _propagate(self, out_rec: dict[str, list[Item]], gone_all: set[str]) -> None:
        """Write the new names into every reference to a renamed entry that ours still has."""
        O, rep = self.O, self.report
        olds = {old for m in self.subs.values() for old in m}
        for r in O.recs:
            if r.key in gone_all:
                continue
            items = out_rec.get(r.key)
            if items is None:
                if not any(c in (2, 3, 6, 7, 8) and O.text(v).upper() in olds
                           for c, v in zip(O.codes[r.first:r.last], O.vals[r.first:r.last])):
                    continue
                items = _items("O", O.tags(r))
            var, hit, out = None, False, []
            for it in items:
                if r.type == "SECTION" and it.code == 9:
                    var = it.raw.strip()
                table = name_table(r, it.code, var)
                if table and it.src == "O":
                    new = self.subs.get(table, {}).get(O.text(it.raw).upper())
                    if new is not None:
                        it = Item("O", it.code, it.cval, new.encode(O.encoding, "surrogateescape"), it.cline)
                        hit = True
                out.append(it)
            if hit:
                out_rec[r.key] = out
                if all(k != r.key for k, _t, _x in rep.changed):
                    rep.changed.append((r.key, r.type, r.handle or ""))

    def _allocate(self, new: list[str], fresh: set[str]) -> dict[str, str]:
        """Handles in the result for every key that has one: ours, then new ones for what the
        edit added (the handle CADCraft gave an added entity when that one is free)."""
        O, T = self.O, self.T
        handles = {k: r.handle for k, r in O.by_key.items() if r.handle and k not in fresh}
        used = {int(h, 16) for h in O.by_handle if _is_hex(h)}
        nxt = max(O.handseed, max(used, default=0) + 1)
        rest = []
        for k in new:  # first the handles CADCraft gave added entities, which the AI has seen
            r = T.by_key[k]
            if k in handles or r.handle is None:
                continue
            want = int(r.handle, 16) if r.is_entity and k.startswith("H:") and _is_hex(r.handle) else None
            if want is not None and want not in used:
                used.add(want)
                handles[k] = f"{want:X}"
            else:
                rest.append(k)
        for k in rest:
            while nxt in used:
                nxt += 1
            used.add(nxt)
            handles[k] = f"{nxt:X}"
        self.next_handle = max(nxt, max(used, default=0) + 1)
        return handles

    @staticmethod
    def _container(doc: Dxf, r: Rec) -> tuple:
        if r.parent is not None:
            return ("PARENT", r.parent.key)
        if r.is_entity:
            owner = doc.by_handle.get(r.owner or "")
            if owner is not None and owner.type == "BLOCK_RECORD":
                return ("OWNER", owner.key)
            if r.section == "BLOCKS":
                return ("OWNER", f"BR:{doc.block_suffix(r.block or '')}")
            return ("OWNER", "BR:*MODEL_SPACE")
        if r.type in ("BLOCK", "ENDBLK"):
            return ("BLOCKS",)
        if r.section == "TABLES":
            return ("TABLE", r.table)
        return (r.section,)

    def _place(self, k: str, old: set[str], placed: set[str]) -> tuple[tuple, str]:
        T, O = self.T, self.O
        r = T.by_key[k]
        cont = self._container(T, r)
        for i in range(r.index - 1, -1, -1):
            p = T.recs[i]
            if cont[0] == "PARENT" and p.key == cont[1]:
                return self._anchor(p.key, old, placed, last_child=False), "after"
            if cont[0] == "OWNER" and p.type == "BLOCK" and cont[1] == f"BR:{T.block_suffix(p.name or '')}":
                return self._anchor(p.key, old, placed, last_child=False), "after"
            if (p.key in old or p.key in placed) and self._container(T, p) == cont:
                return self._anchor(p.key, old, placed), "after"
        # nothing before it in its container: the end of the container in ours
        if cont[0] == "TABLE":
            return ("O", f"ENDTAB:{cont[1]}"), "before"
        if cont[0] == "OWNER":
            suf = cont[1][3:]
            br = O.by_key.get(cont[1])
            if suf == "*MODEL_SPACE" or (br is not None and (br.name or "").upper() == "*PAPER_SPACE"):
                if "ENDSEC:ENTITIES" in O.by_key:
                    return ("O", "ENDSEC:ENTITIES"), "before"
            if f"EBLK:{suf}" in old:
                return ("O", f"EBLK:{suf}"), "before"
            if f"EBLK:{suf}" in placed:
                return ("N", f"EBLK:{suf}"), "before"
        elif cont == ("BLOCKS",):
            return ("O", "ENDSEC:BLOCKS"), "before"
        elif cont[0] != "PARENT" and f"ENDSEC:{cont[0]}" in O.by_key:
            return ("O", f"ENDSEC:{cont[0]}"), "before"
        elif cont == ("CLASSES",) and "SEC:TABLES" in O.by_key:
            return ("CLS", ""), "before"  # ours has no CLASSES section: one is written before TABLES
        raise SpliceError(f"cannot find where the new {r.type} {k} goes")

    def _anchor(self, k: str, old: set[str], placed: set[str], last_child: bool = True) -> tuple:
        """The record to insert after: k, or the last of its children (a new record must not
        come between a POLYLINE or INSERT and its VERTEX/ATTRIB/SEQEND)."""
        side = "N" if k in placed else "O"
        if last_child:
            doc = self.T if side == "N" else self.O
            r = doc.by_key.get(k)
            kids = [c.key for c in r.children] if r is not None else []
            if side == "O":
                kids += [c.key for c in self.T.by_key[k].children if c.key in placed] if k in self.T.by_key else []
            for c in reversed(kids):
                if c in placed:
                    return ("N", c)
                if c in old:
                    return ("O", c)
        return (side, k)

    def _cascade(self, gone: set[str], gone_all: set[str], gone_h: set[str], out_rec: dict[str, list[Item]]) -> None:
        """Remove what the original owned under removed records, and pointers left dangling."""
        O, rep = self.O, self.report
        grew = True
        while grew:
            grew = False
            for r in O.recs:
                if r.key in gone_all or r.owner not in gone_h or r.key in out_rec:
                    continue
                gone.add(r.key)
                gone_all.add(r.key)
                if r.handle:
                    gone_h.add(r.handle)
                rep.removed.append((r.key, r.type, r.handle or ""))
                grew = True
        for r in O.recs:
            if r.key in gone_all:
                continue
            items = out_rec.get(r.key)
            if items is None:
                if not any(c in POINTERS and _h(v) in gone_h
                           for c, v in zip(O.codes[r.first:r.last], O.vals[r.first:r.last])):
                    continue
                items = _items("O", O.tags(r))
            fixed = self._unlink(r, items, gone_h)
            if fixed is None:
                continue
            if fixed == "remove":
                gone.add(r.key)
                gone_all.add(r.key)
                if r.handle:
                    gone_h.add(r.handle)
                rep.removed.append((r.key, r.type, r.handle or ""))
                continue
            out_rec[r.key] = fixed
            if all(k != r.key for k, _t, _x in rep.changed):
                rep.changed.append((r.key, r.type, r.handle or ""))
                rep.notes.append(f"{r.type} {r.handle}: pointers to removed records taken out")

    @staticmethod
    def _unlink(r: Rec, items: list[Item], gone_h: set[str]):
        out: list[Item] = []
        hit, group, head, i = False, None, True, 0
        while i < len(items):
            it = items[i]
            if it.code == 102:
                v = it.raw.strip()
                group = v if v.startswith(b"{") else None
            elif it.code in (100, 1001):
                head = False
            if not (it.src == "O" and it.code in POINTERS and _h(it.raw) in gone_h):
                out.append(it)
                i += 1
                continue
            hit = True
            if (group is not None and group != b"{ACAD_XDICTIONARY") or (r.type == "GROUP" and it.code == 340) \
                    or (r.type == "TABLE" and it.code == 340):
                i += 1  # a reference in a list the application keeps (reactors, BLKREFS, members)
            elif r.type in DICTIONARIES and it.code in (350, 360) and out and out[-1].code == 3:
                out.pop()
                i += 1
            elif r.type == "SORTENTSTABLE" and it.code == 331:
                i += 2 if i + 1 < len(items) and items[i + 1].code == 5 else 1
            elif r.type in COUNTED_LISTS and it.code == 330 and not head:
                i += 1
            elif r.type in ("DIMASSOC", "ACDSRECORD") or (it.code == 330 and head and group is None):
                return "remove"  # an association to it, or the ACIS data of a removed solid
            else:
                raise SpliceError(f"{r.type} {r.handle} still points (code {it.code}) to {_h(it.raw)}, "
                                  "which the edit removed")
        if not hit:
            return None
        if r.type in COUNTED_LISTS:  # the count before the list (code 90) follows the list
            body = next((i for i, it in enumerate(out) if it.code == 100), len(out))
            n = sum(1 for it in out[body:] if it.code == 330)
            out = [Item("O", 90, None, str(n).encode(), it.cline) if it.code == 90 else it for it in out]
        # a group left empty goes too ("102 {NAME" followed by "102 }")
        return [it for i, it in enumerate(out)
                if not (it.code == 102 and it.raw.strip().startswith(b"{") and i + 1 < len(out)
                        and out[i + 1].code == 102 and out[i + 1].raw.strip() == b"}")
                and not (it.code == 102 and it.raw.strip() == b"}" and i > 0 and out[i - 1].code == 102
                         and out[i - 1].raw.strip().startswith(b"{"))]

    # ---- output ------------------------------------------------------------------------
    def _value(self, it: Item, k: str, typ: str) -> bytes | None:
        O, T = self.O, self.T
        if it.src == "O":
            if it.cval == "SEED":
                return f"{self.next_handle:X}".encode()
            return it.raw
        cv = it.cval
        if cv == "SELF":
            h = self.handles.get(k)
            return h.encode() if h else None
        if cv == "SEED":
            return f"{self.next_handle:X}".encode()
        if it.code in POINTERS or (it.code == 5 and isinstance(cv, str)):
            if cv == "0":
                return b"0"
            h = self.handles.get(cv)
            if h is not None:
                return h.encode()
            if it.code == 5 and cv.startswith("?"):
                return it.raw  # a sort handle, not a pointer
            if it.code in OPTIONAL_POINTERS:
                self.report.notes.append(f"{typ} {self.handles.get(k)}: optional pointer {it.code} to {cv} "
                                         "left out (the original has no such object)")
                return None
            raise SpliceError(f"the edit wrote a {typ} that points (code {it.code}) to {cv}, "
                              "which the original does not have")
        if isinstance(cv, str) and cv.startswith("@"):
            return self._block_name(cv[1:]).encode(O.encoding, "surrogateescape")
        if O.encoding == T.encoding:
            return it.raw
        return _transcode(it.raw, T.encoding, O.encoding)

    def _block_name(self, suffix: str) -> str:
        """Name in the result of the block with this key suffix: ours, or a new free one."""
        br = self.O.by_key.get(f"BR:{suffix}")
        if br is not None and br.name:
            return br.name
        if suffix in self.anon:
            return self.anon[suffix]
        if not hasattr(self, "_names"):
            self._names = {(r.name or "").upper() for r in self.O.recs if r.type == "BLOCK_RECORD"}
        tr = self.T.by_key.get(f"BR:{suffix}") or self.T.by_key.get(f"BLK:{suffix}")
        if tr is None or not tr.name:
            raise SpliceError(f"cannot name the new block {suffix}")
        name = tr.name
        if name.upper() in self._names and name.startswith("*"):
            kind = name[:2].upper()
            n = 1 + max([int(x[2:]) for x in self._names if x.startswith(kind) and x[2:].isdigit()] or [0])
            name = f"{kind}{n}"
        self._names.add(name.upper())
        self.anon[suffix] = name
        return name

    def _lines(self, k: str, items: list[Item], typ: str) -> list[bytes]:
        out: list[bytes] = []
        right = self.O.right
        for it in items:
            v = self._value(it, k, typ)
            if v is None:
                continue
            if it.src == "O":
                out.append(it.cline)
            else:
                out.append((f"{it.code:>3}" if right else str(it.code)).encode())
            out.append(v)
        return out

    def _render(self, out_rec, new_items, after, before, gone_all) -> bytes:
        O, T, rep = self.O, self.T, self.report
        L = O.lines
        out: list[bytes] = list(L[:2 * O.preamble])

        def emit(side: str, k: str) -> None:
            for x in before.get((side, k), ()):
                emit("N", x)
            if side == "N":
                out.extend(self._lines(k, new_items[k], self.synth.get(k) or T.by_key[k].type))
            else:
                r = O.by_key[k]
                if k in gone_all:
                    pass
                elif k in out_rec:
                    out.extend(self._lines(k, out_rec[k], r.type))
                elif r.type == "SECTION" and r.name == "HEADER":
                    out.extend(self._header(r))
                else:
                    out.extend(L[2 * r.first:2 * r.last])
                    rep.untouched += 1
            for x in after.get((side, k), ()):
                emit("N", x)

        code = (lambda c: f"{c:>3}".encode()) if O.right else (lambda c: str(c).encode())
        for r in O.recs:
            if r.key == "SEC:TABLES" and before.get(("CLS", "")):
                out.extend([code(0), b"SECTION", code(2), b"CLASSES"])
                for x in before[("CLS", "")]:
                    emit("N", x)
                out.extend([code(0), b"ENDSEC"])
            emit("O", r.key)
        out.extend(L[O.end_line:])
        if not rep.handseed:
            rep.handseed = f"{self.next_handle:X}"
        return O.nl.join(out)

    def _header(self, r: Rec) -> list[bytes]:
        """The header as it was, with $HANDSEED raised if the edit used handles beyond it."""
        O = self.O
        seg = O.lines[2 * r.first:2 * r.last]
        for j in range(r.first, r.last - 1):
            if O.codes[j] == 9 and O.vals[j].strip() == b"$HANDSEED":
                i = 2 * (j + 1 - r.first) + 1
                if int(seg[i].strip() or b"0", 16) < self.next_handle:
                    seg = seg[:i] + [f"{self.next_handle:X}".encode()] + seg[i + 1:]
                self.report.handseed = seg[i].strip().decode()
                return seg
        self.report.untouched += 1
        return seg


def _transcode(raw: bytes, src: str, dst: str) -> bytes:
    text = raw.decode(src, "surrogateescape")
    try:
        return text.encode(dst, "surrogateescape")
    except UnicodeEncodeError:
        return "".join(ch if _encodable(ch, dst) else f"\\U+{ord(ch):04X}" for ch in text).encode(dst)


def _encodable(ch: str, enc: str) -> bool:
    try:
        ch.encode(enc)
        return True
    except UnicodeEncodeError:
        return False


def align_anon(doc: Dxf, ref: Dxf) -> None:
    """An anonymous block is keyed by the entity that uses it, so its key moves when that
    entity goes (an erased dynamic block reference leaves its *U block unused) or another one
    comes first. Where doc and ref each have an anonymous block the other has no key for, and
    both hold the same entities (CADCraft keeps the handles of what is in a *U block), doc's
    block takes ref's key."""
    mine, theirs = doc.anon_blocks(), ref.anon_blocks()
    by_sig: dict[tuple, list[str]] = defaultdict(list)
    for suffix, (_name, sig) in theirs.items():
        if suffix not in mine and sig and all(sig):
            by_sig[sig].append(suffix)
    hints = {}
    for suffix, (name, sig) in mine.items():
        if suffix not in theirs and len(by_sig.get(sig, ())) == 1:
            hints[name] = by_sig[sig][0]
    if hints:
        doc.rekey({**doc.anon_hints, **hints})


def splice(ours: bytes, base: bytes, theirs: bytes, prefer: set[str] | frozenset = frozenset()
           ) -> tuple[bytes, Report]:
    """The original file with the edit (base -> theirs) applied, and what was done. Keys in
    prefer take each part the edit changed from theirs whole: for records where keeping tags
    CADCraft never read made the merge say something else than CADCraft (an MTEXT whose
    direction vector would override the rotation the edit set, say)."""
    s = Splicer(ours, base, theirs, prefer)
    return s.run(), s.report


def compare_views(theirs_view: Dxf, result_view: Dxf, base: Dxf, original: Dxf) -> list[tuple]:
    """Check 2: CADCraft reading the result says the same as CADCraft reading its own save of
    the edit (both read back from file, so what CADCraft holds only in a session cannot count).
    Left out: CLASS records and table counts (they follow what is in the file), CADCraft's own
    bookkeeping, and records CADCraft made when it first read the file that the result rightly
    does not have. Returns (what, key, type, ...) for each record that differs."""
    bad: list[tuple] = []
    align_anon(result_view, theirs_view)

    def form(d: Dxf, r: Rec) -> tuple:
        f = d.cform(r, derived=False)
        if r.type == "TABLE":
            return tuple(x for x in f if x[0] != 70)
        if r.type in COUNTED_LISTS:  # CADCraft keeps a null entry for each object it did not read
            return tuple(x for x in f if x[0] != 90 and x != (330, "0"))
        return f
    for k in theirs_view.by_key.keys() | result_view.by_key.keys():
        if _private(k) or k.startswith("CLASS:"):
            continue
        a, b = theirs_view.by_key.get(k), result_view.by_key.get(k)
        if a is not None and b is not None:
            fa, fb = form(theirs_view, a), form(result_view, b)
            if not same(fa, fb):
                i = next((i for i, (x, y) in enumerate(zip(fa, fb)) if x != y), min(len(fa), len(fb)))
                bad.append(("differs", k, a.type, fa[i:i + 2], fb[i:i + 2]))
        elif a is not None:
            if not (k in base.by_key and k not in original.by_key):
                bad.append(("missing from the result", k, a.type))
        else:
            bad.append(("only in the result", k, b.type))
    # draw order: CADCraft writes each container's entities in the order it draws them
    def order(d: Dxf) -> dict[str, list[str]]:
        by: dict[str, list[str]] = defaultdict(list)
        for r in d.recs:
            if r.is_entity and r.parent is None:
                c = Splicer._container(d, r)
                by[c[1]].append(r.key)
        return by
    ta, ra = order(theirs_view), order(result_view)
    for c, keys in ta.items():
        both = set(keys) & set(ra.get(c, ()))
        if [k for k in keys if k in both] != [k for k in ra.get(c, ()) if k in both]:
            bad.append(("draw order differs", c, "BLOCK_RECORD"))
    return bad


def linked(*docs: Dxf) -> dict[str, set[str]]:
    """Handles that readers take as parts of one object: a POLYLINE or INSERT with its VERTEX,
    ATTRIB and SEQEND records, and an MTEXT with the column MTEXTs and border polylines its
    ACAD XDATA names. Each handle maps to every handle of its object, across all docs given:
    a diff that reports the object changed is explained by a change to any of its parts."""
    parent: dict[str, str] = {}

    def find(h: str) -> str:
        while parent.get(h, h) != h:
            h = parent[h]
        return h

    def join(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra
    for d in docs:
        for r in d.recs:
            if not r.handle or not r.is_entity:
                continue
            parent.setdefault(r.handle, r.handle)
            if r.parent is not None and r.parent.handle:
                parent.setdefault(r.parent.handle, r.parent.handle)
                join(r.parent.handle, r.handle)
            if r.type == "MTEXT":
                app = None
                for c, _cv, v, _l in d.tags(r):
                    if c == 1001:
                        app = v.strip()
                    elif c == 1005 and app == b"ACAD" and _h(v) != "0":
                        parent.setdefault(_h(v), _h(v))
                        join(r.handle, _h(v))
    groups: dict[str, set[str]] = defaultdict(set)
    for h in parent:
        groups[find(h)].add(h)
    return {h: groups[find(h)] for h in parent}
