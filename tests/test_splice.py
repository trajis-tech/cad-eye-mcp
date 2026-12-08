"""The splice writer on its own: base and theirs come from ezdxf here, so each test controls
exactly what the "engine" read and changed (no CADCraft needed)."""

import io
import unittest

import ezdxf

from cad_hand import splice


def dxf_bytes(doc) -> bytes:
    s = io.StringIO()
    doc.write(s)
    return s.getvalue().encode(doc.output_encoding)


def records(data: bytes) -> dict[str, bytes]:
    d = splice.Dxf(data)
    return {r.key: d.nl.join(d.lines[2 * r.first:2 * r.last]) for r in d.recs}


def drawing():
    doc = ezdxf.new("R2018")
    doc.layers.add("WALLS", color=1)
    doc.appids.add("CAD_HAND_TEST")
    msp = doc.modelspace()
    a = msp.add_line((0, 0), (10, 0), dxfattribs={"layer": "WALLS"})
    b = msp.add_line((0, 5), (10, 5), dxfattribs={"layer": "WALLS"})
    c = msp.add_circle((5, 5), 2)
    return doc, msp, a, b, c


class SpliceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # ezdxf stamps the time into every file it writes; here base and theirs must differ by the edit only
        cls._fixed = ezdxf.options.write_fixed_meta_data_for_testing
        ezdxf.options.write_fixed_meta_data_for_testing = True

    @classmethod
    def tearDownClass(cls):
        ezdxf.options.write_fixed_meta_data_for_testing = cls._fixed

    def test_untouched_records_keep_their_bytes_and_unread_data_survives(self):
        doc, msp, a, b, c = drawing()
        a.set_xdata("CAD_HAND_TEST", [(1000, "kept"), (1040, 3.5)])
        ours = dxf_bytes(doc)
        a.discard_xdata("CAD_HAND_TEST")  # the engine does not read it
        base = dxf_bytes(doc)
        a.dxf.end = (20, 3)
        theirs = dxf_bytes(doc)
        out, rep = splice.splice(ours, base, theirs)
        self.assertEqual([k for k, _t, _h in rep.changed], [f"H:{a.dxf.handle}"])
        before, after = records(ours), records(out)
        for k, raw in before.items():
            if k not in (f"H:{a.dxf.handle}",):
                self.assertEqual(after[k], raw, k)
        line = ezdxf.read(io.StringIO(out.decode())).entitydb[a.dxf.handle]
        self.assertEqual(tuple(line.dxf.end)[:2], (20, 3))
        self.assertEqual(line.get_xdata("CAD_HAND_TEST"), [(1000, "kept"), (1040, 3.5)])

    def test_added_entities_keep_the_engine_handle_and_raise_the_seed(self):
        doc, msp, *_ = drawing()
        ours = base = dxf_bytes(doc)
        new = msp.add_lwpolyline([(0, 0), (3, 4), (6, 0)], dxfattribs={"layer": "WALLS"})
        theirs = dxf_bytes(doc)
        out, rep = splice.splice(ours, base, theirs)
        self.assertIn(("LWPOLYLINE", new.dxf.handle), [(t, h) for _k, t, h in rep.added])
        got = ezdxf.read(io.StringIO(out.decode()))
        self.assertEqual(got.entitydb[new.dxf.handle].dxftype(), "LWPOLYLINE")
        self.assertGreater(int(got.header["$HANDSEED"], 16), int(new.dxf.handle, 16))
        self.assertEqual(len(got.audit().errors), 0)

    def test_dictionary_entries_the_engine_did_not_read_stay(self):
        doc, msp, a, b, c = drawing()
        doc.groups.new("UNREAD").extend([c])
        ours = dxf_bytes(doc)
        doc.groups.delete("UNREAD")
        base = dxf_bytes(doc)
        doc.groups.new("ADDED").extend([a, b])
        theirs = dxf_bytes(doc)
        out, _rep = splice.splice(ours, base, theirs)
        got = ezdxf.read(io.StringIO(out.decode()))
        self.assertEqual(sorted(name for name, _g in got.groups), ["ADDED", "UNREAD"])

    def test_rename_reaches_records_the_engine_did_not_read(self):
        doc, msp, a, b, c = drawing()
        hidden = msp.add_point((1, 1), dxfattribs={"layer": "WALLS"})
        hidden_handle = hidden.dxf.handle
        ours = dxf_bytes(doc)
        msp.delete_entity(hidden)  # the engine does not read it
        base = dxf_bytes(doc)
        doc.layers.get("WALLS").rename("PARTITIONS")
        theirs = dxf_bytes(doc)
        out, rep = splice.splice(ours, base, theirs)
        got = ezdxf.read(io.StringIO(out.decode()))
        self.assertIn("PARTITIONS", got.layers)
        self.assertNotIn("WALLS", got.layers)
        self.assertEqual(got.layers.get("PARTITIONS").dxf.handle, doc.layers.get("PARTITIONS").dxf.handle)
        self.assertEqual(got.entitydb[hidden_handle].dxf.layer, "PARTITIONS")
        self.assertEqual(got.entitydb[a.dxf.handle].dxf.layer, "PARTITIONS")
        self.assertFalse(rep.added)

    def test_erase_takes_pointers_to_it_out_of_unread_records(self):
        doc, msp, a, b, c = drawing()
        doc.groups.new("UNREAD").extend([a, c])
        ours = dxf_bytes(doc)
        doc.groups.delete("UNREAD")
        for e in (a, c):  # the engine read neither the group nor the reactors pointing to it
            for h in list(e.get_reactors()):
                e.discard_reactor_handle(h)
        base = dxf_bytes(doc)
        erased = c.dxf.handle
        msp.delete_entity(c)
        theirs = dxf_bytes(doc)
        out, rep = splice.splice(ours, base, theirs)
        got = ezdxf.read(io.StringIO(out.decode()))
        self.assertIsNone(got.entitydb.get(erased))
        group = got.groups.get("UNREAD")
        self.assertEqual([e.dxf.handle for e in group], [a.dxf.handle])
        self.assertEqual(len(got.audit().errors), 0)

    def test_unknown_changed_entity_is_refused(self):
        doc, msp, a, b, c = drawing()
        ours = dxf_bytes(doc)
        extra = msp.add_line((0, 0), (1, 1))
        base = dxf_bytes(doc)  # the engine has an entity the original does not
        extra.dxf.end = (2, 2)
        theirs = dxf_bytes(doc)
        with self.assertRaises(splice.SpliceError):
            splice.splice(ours, base, theirs)

    def test_nothing_changed_gives_the_same_bytes(self):
        doc, *_ = drawing()
        ours = dxf_bytes(doc)
        out, rep = splice.splice(ours, ours, ours)
        self.assertEqual(out, ours)
        self.assertFalse(rep.added or rep.removed or rep.changed)

    def test_binary_dxf_is_refused(self):
        with self.assertRaises(splice.SpliceError):
            splice.Dxf(b"AutoCAD Binary DXF\r\n\x1a\x00rest")

    def test_records_pointing_to_a_renumbered_record_are_not_changed(self):
        # CADCraft numbers tables and objects again on each save: every entity's owner handle
        # changes between its two saves while saying the same thing
        doc, msp, a, b, c = drawing()
        ours = base = dxf_bytes(doc)
        a.dxf.end = (20, 3)
        theirs = dxf_bytes(doc)
        old = msp.block_record_handle.encode()
        lines = theirs.split(b"\n")
        theirs = b"\n".join(b"FFF0" + x[len(old):] if x.rstrip(b"\r") == old else x for x in lines)
        self.assertNotEqual(theirs.count(b"FFF0"), 0)
        out, rep = splice.splice(ours, base, theirs)
        self.assertEqual([k for k, _t, _h in rep.changed], [f"H:{a.dxf.handle}"])
        self.assertFalse(rep.added or rep.removed)
        self.assertEqual(len(ezdxf.read(io.StringIO(out.decode())).audit().errors), 0)

    def test_an_anonymous_block_left_unused_keeps_its_records(self):
        doc, msp, *_ = drawing()
        blk = doc.blocks.new_anonymous_block("U")
        blk.add_line((0, 0), (1, 1))
        blk.add_circle((0, 0), 1)
        ref = msp.add_blockref(blk.name, (5, 5))
        handle = ref.dxf.handle
        ours = base = dxf_bytes(doc)
        msp.delete_entity(ref)  # its block stays, used by nothing
        theirs = dxf_bytes(doc)
        out, rep = splice.splice(ours, base, theirs)
        self.assertEqual([(t, h) for _k, t, h in rep.removed], [("INSERT", handle)])
        self.assertFalse(rep.added)
        before, after = splice.Dxf(ours), splice.Dxf(out)
        splice.align_anon(after, before)
        for r in before.recs:
            if r.key.startswith(("BLK:ANON", "EBLK:ANON", "ANON")):
                self.assertEqual(after.nl.join(after.lines[2 * after.by_key[r.key].first:2 * after.by_key[r.key].last]),
                                 before.nl.join(before.lines[2 * r.first:2 * r.last]), r.key)

    def test_acds_records_are_known_by_what_they_hold(self):
        text = "\n".join(["0", "SECTION", "2", "ENTITIES", "0", "3DSOLID", "5", "2A", "0", "ENDSEC",
                          "0", "SECTION", "2", "ACDSDATA", "70", "2", "71", "2",
                          "0", "ACDSSCHEMA", "90", "0", "1", "AcDb3DSolid_ASM_Data", "2", "AcDbDs::ID", "280", "10",
                          "0", "ACDSRECORD", "90", "0", "2", "AcDbDs::ID", "280", "10", "320", "2A",
                          "2", "ASM_Data", "280", "15", "94", "0",
                          "0", "ENDSEC", "0", "EOF", ""])
        d = splice.Dxf(text.encode())
        self.assertEqual(sorted(r.key for r in d.recs if r.type.startswith("ACDS")),
                         ["ACDS:0:H:2A", "ACDSSCHEMA:AcDb3DSolid_ASM_Data"])

    def test_lines_after_eof_are_not_records(self):
        doc, *_ = drawing()
        data = dxf_bytes(doc)
        d = splice.Dxf(data + b"not a drawing\n")
        self.assertEqual(d.recs[-1].type, "EOF")
        self.assertEqual(len(d.recs), len(splice.Dxf(data).recs))

    def test_vertices_count_as_part_of_their_polyline(self):
        doc, msp, *_ = drawing()
        p = msp.add_polyline2d([(0, 0), (1, 0), (1, 1)])
        groups = splice.linked(splice.Dxf(dxf_bytes(doc)))
        vertex = p.vertices[1].dxf.handle
        self.assertIn(p.dxf.handle, groups[vertex])
        self.assertIn(p.seqend.dxf.handle, groups[p.dxf.handle])

    def test_draw_order_goes_into_a_sort_table_and_records_stay_in_place(self):
        # CADCraft writes no SORTENTSTABLE: it lists a container's entities in drawing order
        from ezdxf import reorder
        doc, msp, a, b, c = drawing()
        ours = base = dxf_bytes(doc)
        d = splice.Dxf(base)
        ra, rc = d.by_key[f"H:{a.dxf.handle}"], d.by_key[f"H:{c.dxf.handle}"]
        lines = d.lines
        moved = lines[2 * rc.first:2 * rc.last]  # c to the back: before a
        rest = lines[:2 * rc.first] + lines[2 * rc.last:]
        at = 2 * ra.first
        theirs = d.nl.join(rest[:at] + moved + rest[at:])
        out, rep = splice.splice(ours, base, theirs)
        self.assertIn("SORTENTSTABLE", [t for _k, t, _h in rep.added])
        got = ezdxf.read(io.StringIO(out.decode()))
        m = got.modelspace()
        drawn = [e.dxf.handle for e in reorder.ascending(m, m.get_redraw_order())]
        self.assertEqual(drawn, [c.dxf.handle, a.dxf.handle, b.dxf.handle])
        self.assertEqual([e.dxf.handle for e in m], [a.dxf.handle, b.dxf.handle, c.dxf.handle])  # file order kept
        self.assertEqual(len(got.audit().errors), 0)

    def test_floats_differing_in_the_last_digits_are_the_same(self):
        self.assertTrue(splice.same(((10, b"-4.490128060534577"),), ((10, b"-4.490128060534578"),)))
        self.assertFalse(splice.same(((10, b"-4.49"),), ((10, b"-4.50"),)))
        self.assertFalse(splice.same(((1, b"1.0"),), ((1, b"1.00"),)))  # text, not a number


if __name__ == "__main__":
    unittest.main()
