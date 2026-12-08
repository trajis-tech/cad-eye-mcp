"""cad-hand's version history: what is stored, and that nothing on disk is ever lost."""

import json
import tempfile
import unittest
from pathlib import Path

from cad_hand import history
from cad_hand.history import History, HistoryError, sha256


class HistoryTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.dxf = self.dir / "plan.dxf"
        self.dxf.write_bytes(b"original")

    def tearDown(self):
        self._tmp.cleanup()

    def test_commits_are_kept_whole_and_the_drawing_is_written(self):
        h = History(self.dxf)
        r0 = h.start()
        self.assertEqual((r0["rev"], r0["kind"], r0["file"]), (0, "original", "r0000.dxf"))
        r1 = h.commit(b"first edit", {"message": "move a line", "commands": [["move", {"delta": [5, 0]}]]},
                      made_on=sha256(b"original"))
        r2 = h.commit(b"second edit", {"message": "erase"}, made_on=sha256(b"first edit"))
        self.assertEqual(self.dxf.read_bytes(), b"second edit")
        self.assertEqual([r["rev"] for r in h.revisions()], [0, 1, 2])
        self.assertEqual((r1["parent"], r2["parent"]), (0, 1))
        self.assertEqual(h.read(0), b"original")
        self.assertEqual(h.read(1), b"first edit")
        self.assertTrue((h.folder / "r0001.dxf.gz").is_file())
        line = json.loads((h.folder / "log.jsonl").read_text(encoding="utf-8").splitlines()[1])
        self.assertEqual(line["commands"], [["move", {"delta": [5, 0]}]])

    def test_a_change_made_in_another_program_is_kept_before_the_next_write(self):
        h = History(self.dxf)
        h.start()
        h.commit(b"edit", {}, made_on=sha256(b"original"))
        self.dxf.write_bytes(b"saved in AutoCAD")
        r = h.commit(b"edit on it", {}, made_on=sha256(b"saved in AutoCAD"))
        kinds = [x["kind"] for x in h.revisions()]
        self.assertEqual(kinds, ["original", "commit", "outside", "commit"])
        self.assertEqual(h.read(2), b"saved in AutoCAD")
        self.assertEqual(r["parent"], 2)

    def test_nothing_is_written_when_the_drawing_changed_during_the_edit(self):
        h = History(self.dxf)
        h.start()
        self.dxf.write_bytes(b"saved meanwhile")
        with self.assertRaises(HistoryError):
            h.commit(b"edit", {}, made_on=sha256(b"original"))
        self.assertEqual(self.dxf.read_bytes(), b"saved meanwhile")
        self.assertEqual(len(h.revisions()), 1)

    def test_restore_is_a_new_revision(self):
        h = History(self.dxf)
        h.start()
        h.commit(b"edit", {}, made_on=sha256(b"original"))
        r = h.restore(0)
        self.assertEqual((r["rev"], r["kind"], r["restored"]), (2, "restore", 0))
        self.assertEqual(self.dxf.read_bytes(), b"original")
        self.assertEqual(h.read(1), b"edit")

    def test_from_a_dwg_the_history_belongs_to_the_dxf_and_the_dwg_is_untouched(self):
        dwg = self.dir / "part.dwg"
        dwg.write_bytes(b"AC1032 binary")
        h = History(self.dir / "part.dxf")
        r0 = h.start(dwg)
        self.assertEqual((r0["file"], r0["source"]), ("r0000.dwg", "part.dwg"))
        h.commit(b"0\nSECTION", {}, made_on=None)
        self.assertEqual((self.dir / "part.dxf").read_bytes(), b"0\nSECTION")
        self.assertEqual(dwg.read_bytes(), b"AC1032 binary")
        with self.assertRaises(HistoryError):
            h.restore(0)

    def test_an_existing_dxf_without_history_is_not_overwritten_from_its_dwg(self):
        (self.dir / "plan.dwg").write_bytes(b"dwg")
        with self.assertRaises(HistoryError):
            History(self.dxf).start(self.dir / "plan.dwg")

    def test_a_changed_revision_file_is_noticed(self):
        h = History(self.dxf)
        h.start()
        (h.folder / "r0000.dxf").write_bytes(b"tampered")
        with self.assertRaises(HistoryError):
            h.read(0)

    def test_one_writer_at_a_time(self):
        h = History(self.dxf)
        h.start()
        wait, history.LOCK_WAIT_S = history.LOCK_WAIT_S, 0.3
        try:
            with h.lock():
                with self.assertRaises(HistoryError):
                    History(self.dxf).commit(b"x", {}, made_on=sha256(b"original"))
            History(self.dxf).commit(b"x", {}, made_on=sha256(b"original"))  # free again
        finally:
            history.LOCK_WAIT_S = wait
        self.assertEqual(self.dxf.read_bytes(), b"x")


if __name__ == "__main__":
    unittest.main()
