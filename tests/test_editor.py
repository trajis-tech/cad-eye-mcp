"""cad-hand's editor with the real CADCraft: commits reach the file and the history, and nothing
else does."""

import io
import re
import shutil
import tempfile
import unittest
from pathlib import Path

import ezdxf

from cad_hand.editor import Editor, EditError
from cad_hand.history import History

FIXTURES = Path(__file__).parent / "fixtures"
SAMPLES = Path(__file__).parents[1] / "samples"


class EditorTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ed = Editor()

    @classmethod
    def tearDownClass(cls):
        cls.ed.close()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.dxf = self.dir / "sheet.dxf"
        shutil.copyfile(FIXTURES / "sheet_layout.dxf", self.dxf)

    def tearDown(self):
        if self.ed.commands:
            self.ed.discard()
        self._tmp.cleanup()

    def first(self) -> str:
        return self.ed.query("query_entities", {"limit": 1})["entities"][0]["handle"]

    def test_a_commit_writes_the_edit_and_keeps_the_original(self):
        before = self.dxf.read_bytes()
        self.ed.open(self.dxf)
        h = self.first()
        self.ed.run("move", {"handles": [h], "delta": [5, 0]})
        self.assertEqual(self.dxf.read_bytes(), before)  # nothing before commit
        out = self.ed.commit("move one entity")
        self.assertEqual(out["revision"], 1)
        self.assertNotEqual(self.dxf.read_bytes(), before)
        hist = History(self.dxf)
        self.assertEqual(hist.read(0), before)
        self.assertEqual(hist.read(1), self.dxf.read_bytes())
        self.assertEqual(hist.revisions()[1]["commands"], [["move", {"handles": [h], "delta": [5, 0]}]])
        self.assertEqual(len(ezdxf.read(io.StringIO(self.dxf.read_text(encoding="utf-8"))).audit().errors), 0)

    def test_commands_that_touch_files_are_refused(self):
        self.ed.open(self.dxf)
        for cmd, params in (("save", {}), ("saveas", {"path": "x.dxf"}), ("open", {"path": "x.dxf"}),
                            ("insert", {"file": "x.dxf"}), ("setvar", {"name": "SAVETIME", "value": 5})):
            with self.assertRaises(EditError, msg=cmd):
                self.ed.run(cmd, params)
        self.assertEqual(self.ed.commands, [])

    def test_discard_drops_the_edits(self):
        before = self.dxf.read_bytes()
        self.ed.open(self.dxf)
        self.ed.run("circle", {"center": [0, 0], "radius": 3})
        self.assertEqual(self.ed.discard()["discarded_commands"], 1)
        with self.assertRaises(EditError):
            self.ed.commit("nothing")
        self.assertEqual(self.dxf.read_bytes(), before)

    def test_a_drawing_saved_elsewhere_meanwhile_is_not_overwritten(self):
        self.ed.open(self.dxf)
        self.ed.run("move", {"handles": [self.first()], "delta": [1, 0]})
        self.dxf.write_bytes(self.dxf.read_bytes() + b"\n")  # another program saved it
        with self.assertRaises(EditError):
            self.ed.commit("move")
        self.assertTrue(self.dxf.read_bytes().endswith(b"\n\n") or self.dxf.read_bytes().endswith(b"\r\n\n"))

    def test_restore_writes_an_earlier_revision_as_a_new_one(self):
        before = self.dxf.read_bytes()
        self.ed.open(self.dxf)
        self.ed.run("erase", {"handles": [self.first()]})
        self.ed.commit("erase")
        out = self.ed.restore(0)
        self.assertEqual((out["revision"], out["restored"]), (2, 0))
        self.assertEqual(self.dxf.read_bytes(), before)

    def test_a_new_drawing(self):
        path = self.dir / "fresh.dxf"
        self.ed.new(path)
        self.ed.run("line", {"points": [[0, 0], [10, 10]]})
        self.ed.commit("first line")
        doc = ezdxf.readfile(path)
        self.assertEqual([e.dxftype() for e in doc.modelspace()], ["LINE"])
        self.assertEqual([r["kind"] for r in History(path).revisions()], ["original", "commit"])

    def test_a_revision_names_the_checks_that_ran(self):
        self.ed.open(self.dxf)
        rows = self.ed.query("query_entities", {"limit": 10})["entities"]
        self.ed.run("move", {"handles": [rows[0]["handle"]], "delta": [1, 0]})
        self.ed.commit("move")
        self.ed.run("draworder", {"handles": [rows[-1]["handle"]], "order": "back"})
        self.ed.commit("to the back")
        moved, ordered = History(self.dxf).revisions()[1:]
        self.assertEqual(set(moved["checks"]), {"untouched", "view", "declared"})
        self.assertEqual(ordered["checks"]["draw_order"], "ok")

    def test_commands_that_change_nothing_are_not_committed(self):
        before = self.dxf.read_bytes()
        self.ed.open(self.dxf)
        self.ed.run("move", {"handles": [self.first()], "delta": [3, 0]})
        self.ed.run("undo", {})
        with self.assertRaisesRegex(EditError, "changed nothing"):
            self.ed.commit("nothing really")
        self.assertEqual(self.ed.commands, [])
        self.assertEqual(self.dxf.read_bytes(), before)
        self.assertFalse(History(self.dxf).exists())

    def test_pending_commands_run_again_when_the_engine_restarts(self):
        self.ed.open(self.dxf)
        h = self.first()
        self.ed.run("move", {"handles": [h], "delta": [4, 0]})
        self.ed.cc._proc.kill()  # CADCraft stops
        self.ed.cc._proc.wait()
        out = self.ed.commit("move after a restart")
        self.assertEqual(out["revision"], 1)
        self.assertEqual([c for c in out["changed"] if c[0] != "HEADER"], [["LWPOLYLINE", h]])  # and the extents
        self.assertIn("ran again", self.ed.status().get("notice", ""))

    @unittest.skipUnless((SAMPLES / "dwg/example_2000.dwg").exists(), "samples not fetched")
    def test_a_dwg_is_written_as_the_dxf_of_the_same_name(self):
        dwg = self.dir / "ex.dwg"
        shutil.copyfile(SAMPLES / "dwg/example_2000.dwg", dwg)
        before = dwg.read_bytes()
        opened = self.ed.open(dwg)
        # CADCraft does not keep the DWG's DATATABLE object: said on opening and kept with the revision
        self.assertIn("DATATABLE", " ".join(opened.get("left_out_of_dwg", [])))
        self.ed.run("move", {"handles": [self.first()], "delta": [1, 1]})
        done = self.ed.commit("move")
        self.assertIn("DATATABLE", " ".join(done.get("left_out_of_dwg", [])))
        self.assertEqual(dwg.read_bytes(), before)
        self.assertTrue((self.dir / "ex.dxf").is_file())
        hist = History(self.dir / "ex.dxf")
        self.assertEqual(hist.read(0), before)
        self.assertIn("DATATABLE", " ".join(hist.entry(1).get("left_out_of_dwg", [])))
        self.assertNotIn("left_out_of_dwg", self.ed.status(), "the DXF written is what is open now")

    def test_upgrading_a_file_without_layouts_keeps_its_paper_space(self):
        # before 2000 a paper space block record has no layout: keyed by its name in the file,
        # by its layout in CADCraft's save, and still the same block
        r14 = self.dir / "r14.dxf"
        doc = ezdxf.new("R2000")
        doc.modelspace().add_line((0, 0), (10, 0))
        doc.saveas(r14)
        text = r14.read_text(encoding="utf-8").replace("$ACADVER\n  1\nAC1015", "$ACADVER\n  1\nAC1014")
        text, n = re.subn(r"(AcDbBlockTableRecord\n  2\n\*PAPER_SPACE\n)340\n[0-9A-F]+\n", r"\1", text, flags=re.I)
        self.assertEqual(n, 1)
        r14.write_text(text, encoding="utf-8")
        self.assertIn("AC1014", self.ed.open(r14)["written_whole"])
        self.ed.run("move", {"handles": [self.first()], "delta": [1, 0]})
        done = self.ed.commit("move", upgrade=True)
        self.assertFalse({"BLOCK_RECORD", "BLOCK", "ENDBLK"} & set(done.get("left_out") or {}), done.get("left_out"))

    def test_restoring_a_revision_of_an_older_version_asks_for_the_upgrade_again(self):
        r14 = self.dir / "r14.dxf"
        doc = ezdxf.new("R2000")
        doc.modelspace().add_line((0, 0), (10, 0))
        doc.saveas(r14)
        text = r14.read_text(encoding="utf-8").replace("$ACADVER\n  1\nAC1015", "$ACADVER\n  1\nAC1014")
        r14.write_text(text, encoding="utf-8")
        self.ed.open(r14)
        self.ed.run("move", {"handles": [self.first()], "delta": [1, 0]})
        self.ed.commit("move", upgrade=True)
        self.assertFalse(self.ed.status()["needs_upgrade"])  # the file is CADCraft's version now
        back = self.ed.restore(0)
        self.assertTrue(back["needs_upgrade"])  # revision 0 is AC1014 again
        self.assertIn("AC1014", back["written_whole"])
        self.ed.run("move", {"handles": [self.first()], "delta": [1, 0]})
        with self.assertRaisesRegex(EditError, "upgrade=true"):
            self.ed.commit("move again")
        self.assertEqual(self.ed.commit("move again", upgrade=True)["revision"], 3)

    def test_a_file_that_writes_its_handles_in_lowercase(self):
        # some exporters do; CADCraft and the splice read handles in uppercase, ezdxf as written
        doc = ezdxf.new("R2018")
        for i in range(40):
            doc.modelspace().add_line((i, 0), (i, 10))
        path = self.dir / "lower.dxf"
        doc.saveas(path)
        lines = path.read_text(encoding="utf-8").splitlines()
        for i in range(0, len(lines) - 1, 2):
            if int(lines[i]) in {5, 105, 330, 340, 350, 360}:
                lines[i + 1] = lines[i + 1].lower()
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.ed.open(path)
        rows = self.ed.query("query_entities", {"type": "Line", "limit": 40})["entities"]
        h = next(r["handle"] for r in rows if re.search("[A-F]", r["handle"]))
        self.ed.run("move", {"handles": [h], "delta": [0, 5]})
        self.ed.run("circle", {"center": [5, 5], "radius": 2})
        out = self.ed.commit("move a line, add a circle")
        self.assertEqual([c for c in out["changed"] if c[0] != "HEADER"], [["LINE", h]])
        self.assertEqual([c[0] for c in out["added"]], ["CIRCLE"])
        written = ezdxf.readfile(path)
        self.assertEqual([e.dxf.handle for e in written.modelspace() if e.dxftype() == "LINE" and e.dxf.start.y == 5],
                         [h.lower()])  # the file keeps its own spelling of the handles it had
        self.assertEqual(len(written.audit().errors), 0)

    def test_moving_an_entity_exactly_onto_an_identical_one(self):
        # check 3 must name the entity that moved, not the copy it now covers
        doc = ezdxf.new("R2018")
        for i in range(30):
            doc.modelspace().add_line((i, 0), (i, 10))
        path = self.dir / "lines.dxf"
        doc.saveas(path)
        self.ed.open(path)
        rows = sorted(self.ed.query("query_entities", {"type": "Line", "limit": 40})["entities"],
                      key=lambda r: int(r["handle"], 16))  # made left to right: x = 0, 1, 2...
        for i, dx in ((10, 3), (20, 1), (2, 7)):
            h = rows[i]["handle"]
            self.ed.run("move", {"handles": [h], "delta": [dx, 0]})
            out = self.ed.commit(f"move {h} onto the line {dx} to the right")
            self.assertEqual([c for c in out["changed"] if c[0] != "HEADER"], [["LINE", h]])
        # and erasing one of two lines that lie on each other
        self.ed.run("erase", {"handles": [rows[13]["handle"]]})
        out = self.ed.commit("erase a duplicate")
        self.assertEqual(out["removed"], [["LINE", rows[13]["handle"]]])

    def test_a_dwg_older_than_r13_is_refused(self):
        dwg = self.dir / "old.dwg"
        dwg.write_bytes(b"AC1009" + bytes(4000))
        with self.assertRaises(EditError) as caught:
            self.ed.open(dwg)
        self.assertIn("R12", str(caught.exception))
        self.assertFalse((self.dir / "old.dxf").exists())


if __name__ == "__main__":
    unittest.main()
