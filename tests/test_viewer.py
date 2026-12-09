"""End-to-end tests through CADCraft (skipped when the runtime is not installed)."""

import io
import json
import math
import tempfile
import threading
import unittest
from pathlib import Path

import ezdxf
from PIL import Image

from cad_core import deep, paths
from cad_eye_mcp.session import FORBIDDEN_COMMANDS, SCREENS, Session, ViewerError

FIXTURE = Path(__file__).parent / "fixtures" / "cjk_mixed.dxf"
SHEET = Path(__file__).parent / "fixtures" / "sheet_layout.dxf"
SOLIDS = Path(__file__).parent / "fixtures" / "solids.dxf"

try:
    paths.cadcraft_exe()
    HAVE_ENGINE = True
except FileNotFoundError:
    HAVE_ENGINE = False


@unittest.skipUnless(HAVE_ENGINE, "CADCraft runtime not installed (run install.ps1 / install.sh)")
class ViewerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.s = Session()
        cls.s.open(str(FIXTURE))

    @classmethod
    def tearDownClass(cls):
        cls.s.close()

    def test_frame_size_and_state(self):
        png, state = self.s.frame()
        img = Image.open(io.BytesIO(png))
        self.assertEqual(img.size, self.s.drawing.view.frame_size)
        self.assertEqual(img.size, (1372, 896))  # 49 x 32 patches: every model reads it unshrunk
        self.assertIn('"units":"mm"', state)

    def test_state_lists_the_text_and_layers_on_screen(self):
        self.s.zoom_extents()
        self.s.doc()
        self.s.frame()  # the first screen starts indexing the text
        state = json.loads(self.s.frame()[1])
        text = state["text"]
        rows = {r[0]: dict(zip(text["cols"], r)) for r in text["rows"]}
        self.assertIn("A-101", rows)  # a title block attribute
        self.assertIn("16000", rows)  # a dimension value
        tw = rows["客廳 臺北市信義區 骨 角 令 遍 這"]
        self.assertEqual(tw["layer"], "文字-台灣")
        self.assertAlmostEqual(tw["h"], 300 / self.s.drawing.view.scale, delta=0.5)  # whole px from 10 up
        (x0, y0), (x1, y1) = self.s.drawing.view.window
        wx, wy = self.s.drawing.view.frame_to_world(tw["x"], tw["y"])
        self.assertTrue(1000 < wx < x1 and 4800 < wy < 5200)
        layers = state["layers"]
        on = {r[0]: r for r in layers["on_screen"]}
        self.assertEqual(on["標註"][2], "green")
        self.assertIn("牆壁", on)
        self.s.set_layers("hide", ["文字-台灣"])
        try:
            state = json.loads(self.s.frame()[1])
            self.assertNotIn("客廳 臺北市信義區 骨 角 令 遍 這", [r[0] for r in state["text"]["rows"]])
            self.assertGreaterEqual(state["text"]["on_hidden_layers"], 1)  # said, not left out silently
            self.assertIn("文字-台灣", state["layers"]["hidden"])
        finally:
            self.s.set_layers("show_all", [])

    def test_high_resolution_shows_the_same_view_sharper(self):
        self.s.zoom_extents()
        before = self.s.drawing.view
        self.s.resize(*SCREENS["high"])
        try:
            v = self.s.drawing.view
            self.assertEqual(v.frame_size, (2380, 1540))
            self.assertAlmostEqual(v.height, before.height)
            self.assertEqual((v.cx, v.cy), (before.cx, before.cy))
            img = Image.open(io.BytesIO(self.s.frame()[0]))
            self.assertEqual(img.size, (2380, 1540))
        finally:
            self.s.resize(*SCREENS["standard"])
            self.s.zoom_extents()

    def test_click_on_text_selects_it(self):
        self.s.zoom_extents()
        ranked = self.s.pick((1500, 2550))  # inside the Japanese text line
        self.assertTrue(ranked)
        picked = self.s.describe([ranked[0][0]])[0]
        self.assertEqual(picked["type"], "TEXT")
        self.assertIn("ひらがな", picked["text"])

    def test_click_on_far_end_of_cjk_text(self):
        # CADCraft's own text extents stop short of where wide CJK glyphs are drawn
        self.s.zoom_extents()
        ranked = self.s.pick((8300, 2550))
        self.assertTrue(ranked)
        self.assertIn("寸法", self.s.describe([ranked[0][0]])[0]["text"])

    def test_pick_ignores_far_block(self):
        self.s.zoom_extents()
        self.assertEqual(self.s.pick((5000, -5000)), [])

    def test_layers_hide_and_restore(self):
        self.s.set_layers("hide", ["填充"])
        self.assertIn("填充", [l["name"] for l in self.s.drawing.layers if not l["on"]])
        self.s.set_layers("show_all", [])
        self.assertTrue(all(l["on"] for l in self.s.drawing.layers))

    def test_find_text_in_block_attribute(self):
        res = self.s.cc.call("find_text", {"contains": "A-101"}).json()
        self.assertEqual(res["count"], 1)

    def test_writes_are_blocked(self):
        writers = [("save", {"path": "x.dxf"}), ("layout.saveas", {"path": "x.dwt"}), ("pdfbook", {}),
                   ("layout", {"option": "SaveAs", "path": "x.dwt"}), ("-layout", {"option": "saveas"}),
                   ("dataextraction", {"file": "x.csv"}), ("eattext", {"file": "x.txt"}), ("refclose", {}),
                   ("setvar", {"name": "savetime", "value": 10}), ("setvar", {"name": "SAVEFILEPATH", "value": "."}),
                   # reading other files, or keeping a list of them (CADCraft 0.21)
                   ("imageattach", {"path": "x.png"}), ("pdfimport", {"path": "x.pdf"}),
                   ("blocklibimport", {"path": "x.dxf"}), ("blocklibrary", {"path": "."}),
                   ("blocklibraries", {"op": "add", "path": "."}), ("wblockpick", {"mode": "objects"}),
                   ("datalink", {"handle": "1", "path": "x.csv"}), ("datalinkupdate", {}),
                   ("insert", {"name": "X", "file": "x.dxf", "at": [0, 0]}),
                   ("minsert", {"name": "X", "file": "x.dxf", "at": [0, 0]}),
                   ("linetype", {"load": "*", "file": "x.lin"}), ("-linetype", {"file": "x.lin"}),
                   ("hatch.patterns", {"file": "x.pat"}), ("hatch", {"points": [[0, 0]], "patternFile": "x.pat"}),
                   ("-xref", {"option": "attach", "path": "x.dxf"}), ("-xref", {"option": "Overlay"})]
        self.assertEqual(self.s.cc.execute("getvar", {"name": "SAVETIME"})["value"], 0)  # no autosave copies
        catalog = self.s.cc.call("list_commands", {}).json()
        writers += [(a, {}) for c in catalog if c["id"] in FORBIDDEN_COMMANDS for a in c.get("aliases", [])]
        for command, params in writers:
            with self.assertRaises(ViewerError, msg=command):
                self.s.command(command, params)
        # the same commands without a file to read or write stay available
        self.assertIn("rows", self.s.command("dataextraction", {}))
        self.assertIn("xrefs", self.s.command("xref", {}))

    def test_changes_to_the_drawing_are_undone(self):
        self.s.zoom_extents()
        text = self.s.pick((1500, 2550))[0][0]  # the Japanese text
        count = self.s.cc.call("inspect_drawing", {}).json()["entityCount"]
        for command, params in (("line", {"points": [[0, 0], [10, 10]]}), ("erase", {"handles": [text]}),
                                ("move", {"handles": [text], "from": [0, 0], "to": [100, 0]})):
            with self.assertRaises(ViewerError, msg=command):
                self.s.command(command, params)
        self.assertEqual(self.s.cc.call("inspect_drawing", {}).json()["entityCount"], count)
        self.assertEqual(self.s.pick((1500, 2550))[0][0], text)  # still there, still where it was
        self.assertAlmostEqual(self.s.command("dist", {"p1": [0, 0], "p2": [3, 4]})["distance"], 5)
        self.s.command("draworder.back", {"handles": [text]})  # display only: allowed

    def test_engine_restart_restores_the_drawing(self):
        self.s.set_layers("hide", ["填充"])
        try:
            self.s.cc._proc.kill()  # the engine dies (or hangs and is stopped)
            self.s.cc._proc.wait()
            png, _ = self.s.frame()
            info = self.s.cc.call("inspect_drawing", {}).json()
            self.assertEqual(info["title"], FIXTURE.name)
            self.assertFalse(next(l for l in info["layers"] if l["name"] == "填充")["on"])
        finally:
            self.s.set_layers("show_all", [])

    def test_reading_the_previous_drawing_stops(self):
        flag = self.s.drawing.dxf_cancel
        self.s.open(str(SHEET))
        self.s.open(str(FIXTURE))
        self.assertTrue(flag.is_set())
        stop = threading.Event()
        stop.set()
        with self.assertRaises(deep.Cancelled):
            deep.load(FIXTURE, stop)
        self.assertEqual(len(deep.load(FIXTURE, threading.Event())[0].modelspace()),
                         len(self.s.doc().modelspace()))

    def test_one_drawing_in_the_engine(self):
        self.s.open(str(SHEET))
        self.s.open(str(FIXTURE))
        # a further open is number 2: only the drawing on screen stayed open
        self.assertEqual(self.s.cc.call("open", {"path": str(FIXTURE)}).json()["index"], 2)
        self.s._restore_engine()

    def test_failed_open_keeps_the_drawing(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "broken.dwg"
            bad.write_bytes(b"this is not a DWG file")
            with self.assertRaises(Exception):
                self.s.open(str(bad))
        self.assertEqual(self.s.drawing.source, FIXTURE)
        self.s.zoom_extents()
        self.assertTrue(self.s.pick((1500, 2550)))
        self.assertEqual(self.s.cc.call("inspect_drawing", {}).json()["title"], FIXTURE.name)

    def test_zoom_window_then_back(self):
        before = self.s.drawing.view
        self.s.zoom_window((0, 0), (1000, 1000))
        self.assertLess(self.s.drawing.view.height, before.height)
        self.assertTrue(self.s.back())
        self.assertEqual(self.s.drawing.view, before)


@unittest.skipUnless(HAVE_ENGINE, "CADCraft runtime not installed (run install.ps1 / install.sh)")
class LayoutTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.s = Session()
        cls.d = cls.s.open(str(SHEET))

    @classmethod
    def tearDownClass(cls):
        cls.s.close()

    def test_layouts_are_announced(self):
        self.assertEqual(self.d.layouts, ["Layout1", "A3 圖紙"])  # ezdxf adds Layout1 to new drawings
        self.assertTrue(any("layout" in n for n in self.d.notes))

    def test_switch_to_sheet_and_back(self):
        self.s.set_layout("a3 圖紙")
        d = self.s.drawing
        self.assertEqual((d.layout, d.units), ("A3 圖紙", "mm"))
        self.assertGreater(d.extents[1][0], 400)  # the 420 mm sheet border
        ranked = self.s.pick((305, 32))
        self.assertTrue(ranked)
        self.assertIn("M-001", self.s.describe([ranked[0][0]])[0]["text"])
        self.assertIn('"layout":"A3 圖紙"', self.s.state_text())
        self.s.set_layout("Model")
        self.assertEqual(self.s.drawing.layout, "Model")
        self.assertLess(self.s.drawing.extents[1][0], 200)

    def test_unknown_layout(self):
        with self.assertRaises(ViewerError):
            self.s.set_layout("Layout9")

    def test_select_by_handle_across_spaces(self):
        doc = self.s.doc()
        hole = next(e.dxf.handle for e in doc.modelspace().query("CIRCLE") if e.dxf.center.x == 90)
        title = next(e.dxf.handle for e in doc.layouts.get("A3 圖紙").query("TEXT"))
        self.s.set_layout("A3 圖紙")
        try:
            # a model-space hole on the sheet: framed where the 1:1 viewport shows it
            self.assertEqual(self.s.not_on_screen([hole]), {})
            (x0, y0), (x1, y1) = self.s.bbox_of([hole])
            self.assertAlmostEqual(x0, 180, places=3)
            self.assertAlmostEqual(x1, 200, places=3)
            self.s.drawing.selection = [hole]
            self.assertTrue(self.s.frame()[0].startswith(b"\x89PNG"))
        finally:
            self.s.set_layout("Model")
        # the sheet's title seen from model space: not here, and the reason says where it is
        self.assertIn("A3 圖紙", self.s.not_on_screen([title])[title])
        with self.assertRaises(ViewerError):
            self.s.zoom_to([title])

    def test_click_and_measure_through_viewport(self):
        self.s.set_layout("A3 圖紙")
        try:
            ranked = self.s.pick((320, 220))  # right hole's edge, in the half-scale detail view
            self.assertTrue(ranked)
            h = ranked[0][0]
            row = self.s.describe([h])[0]
            self.assertEqual((row["type"], row["center"], row["radius"]), ("CIRCLE", [90.0, 30.0], 10))
            through = self.s.through_viewport(h, (320, 220))
            self.assertEqual((through["paper_units_per_model_unit"], through["model_point"]), (0.5, [100.0, 30.0]))
            box = self.s.bbox_of([h])  # where the sheet shows it
            self.assertAlmostEqual(box[0][0], 310, places=3)
            self.assertAlmostEqual(box[1][0], 320, places=3)
            self.s.drawing.selection = [h]
            png, _ = self.s.frame()
            self.assertTrue(png.startswith(b"\x89PNG"))
            vp, model = self.s.to_model([(285, 220), (315, 220)])
            self.assertAlmostEqual(math.dist(*model), 60)  # 30 mm on paper at 1:2
            self.assertIsNone(self.s.to_model([(285, 220), (100, 150)]))  # two different viewports
        finally:
            self.s.set_layout("Model")


@unittest.skipUnless(HAVE_ENGINE, "CADCraft runtime not installed (run install.ps1 / install.sh)")
class SheetTextTest(unittest.TestCase):
    """A sheet lists the model-space text its viewports show, where they show it."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        doc = ezdxf.new("R2018", setup=True)
        doc.header["$INSUNITS"] = 4
        doc.layers.add("LABELS", color=3)  # a viewport freezes a layer of the table, by handle
        msp = doc.modelspace()
        msp.add_lwpolyline([(0, 0), (120, 0), (120, 60), (0, 60)], close=True)
        msp.add_text("HOLE Ø20", height=5, dxfattribs={"layer": "LABELS"}).set_placement((30, 45))
        sheet = doc.layouts.new("Sheet")
        sheet.page_setup(size=(420, 297), margins=(0, 0, 0, 0), units="mm")
        sheet.add_viewport(center=(160, 160), size=(200, 120), view_center_point=(60, 30), view_height=120)
        detail = sheet.add_viewport(center=(320, 220), size=(100, 60), view_center_point=(60, 30), view_height=120)
        detail.frozen_layers = ["LABELS"]  # the detail view hides the labels
        sheet.add_text("TITLE", height=8).set_placement((300, 30))
        path = Path(cls.tmp.name) / "sheet_text.dxf"
        doc.saveas(path)
        cls.s = Session()
        cls.s.open(str(path))
        cls.s.doc()
        cls.s.set_layout("Sheet")

    @classmethod
    def tearDownClass(cls):
        cls.s.close()
        cls.tmp.cleanup()

    def test_text_through_viewports(self):
        self.s.frame()
        state = json.loads(self.s.frame()[1])
        rows = [dict(zip(state["text"]["cols"], r)) for r in state["text"]["rows"]]
        labels = [r for r in rows if r["text"] == "HOLE Ø20"]
        self.assertEqual(len(labels), 1)  # once: frozen in the detail viewport
        x, y = self.s.drawing.view.frame_to_world(labels[0]["x"], labels[0]["y"])
        self.assertTrue(60 < x < 260 and 100 < y < 220, (x, y))  # inside the 1:1 viewport
        self.assertAlmostEqual(labels[0]["h"], 5 / self.s.drawing.view.scale, delta=0.5)  # 1:1, whole px
        self.assertIn("TITLE", [r["text"] for r in rows])
        self.assertIn("LABELS", [r[0] for r in state["layers"]["on_screen"]])


    def test_find_through_viewports(self):
        found, shown = self.s.find_text("hole", None, False, 50)
        self.assertEqual(found["found"], 1)  # once: frozen in the detail viewport
        row = found["results"][0]
        self.assertIn("through_viewport", row)
        self.assertEqual(found["in_other_spaces"], {"Model": 1})
        self.s.show_found(shown)
        try:
            self.assertEqual(self.s.drawing.selection, [row["handle"]])
            (x0, y0), (x1, y1) = self.s.drawing.view.window
            self.assertTrue(x0 < row["at"][0] < x1 and y0 < row["at"][1] < y1)
            self.assertEqual(self.s.bbox_of([row["handle"]]) is not None, True)  # outlined through the viewport
        finally:
            self.s.drawing.selection = []
            self.s.zoom_extents()


@unittest.skipUnless(HAVE_ENGINE, "CADCraft runtime not installed (run install.ps1 / install.sh)")
class IndexTest(unittest.TestCase):
    """What each screen counts and lists, what find finds and what a click on text selects all
    come from the drawing's own indexes."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        doc = ezdxf.new("R2018", setup=True)
        doc.header["$INSUNITS"] = 4
        for name, colour in (("BORDER", 1), ("FILL", 13), ("PARTS", 5), ("EQUIP", 3), ("TAGTEXT", 2), ("DIMS", 4)):
            doc.layers.add(name, color=colour)
        tag = doc.blocks.new("TAG")
        tag.add_line((0, 0), (40, 0))
        tag.add_text("PUMP-7", height=8, dxfattribs={"layer": "TAGTEXT"}).set_placement((0, 2))
        msp = doc.modelspace()
        msp.add_lwpolyline([(0, 0), (1000, 0), (1000, 1000), (0, 1000)], close=True, dxfattribs={"layer": "BORDER"})
        fill = msp.add_hatch(color=13, dxfattribs={"layer": "FILL"})
        fill.paths.add_polyline_path([(100, 100), (900, 100), (900, 900), (100, 900)], is_closed=True)
        msp.add_circle((500, 500), 10, dxfattribs={"layer": "PARTS"})
        cls.tag = msp.add_blockref("TAG", (520, 500), dxfattribs={"layer": "EQUIP"}).dxf.handle
        dim = msp.add_linear_dim(base=(400, 300), p1=(400, 320), p2=(600, 320), dimstyle="EZDXF",
                                 override={"dimlfac": 1}, dxfattribs={"layer": "DIMS"})
        dim.render()
        cls.dim = dim.dimension.dxf.handle
        path = Path(cls.tmp.name) / "index.dxf"
        doc.saveas(path)
        cls.s = Session()
        cls.s.open(str(path))
        cls.s.doc()

    @classmethod
    def tearDownClass(cls):
        cls.s.close()
        cls.tmp.cleanup()

    def setUp(self):
        self.s.drawing.selection = []
        self.s.zoom_window((450, 450), (560, 560))

    def state(self, brief: bool = False) -> dict:
        return json.loads(self.s.frame(brief=brief)[1])

    def test_layers_counted_by_what_shows(self):
        on = {r[0]: r for r in self.state()["layers"]["on_screen"]}
        self.assertNotIn("BORDER", on)  # its box holds the view, its lines pass by
        self.assertEqual(on["FILL"][1], 1)  # the view lies inside the filled area
        self.assertEqual(on["PARTS"][1:], [1, "blue"])
        self.assertEqual(set(on) & {"EQUIP", "TAGTEXT"}, {"EQUIP", "TAGTEXT"})  # the block and its text
        self.assertIn("BORDER", self.state()["layers"]["visible_elsewhere"])
        self.s.zoom_window((-10, 450), (10, 470))
        self.assertIn("BORDER", {r[0] for r in self.state()["layers"]["on_screen"]})

    def test_find_reaches_into_blocks_and_dimensions(self):
        found, shown = self.s.find_text("pump", None, False, 50)
        self.assertEqual(found["results"][0]["handle"], self.tag)  # the block reference holding the text
        self.assertEqual(found["results"][0]["layer"], "TAGTEXT")
        found, _ = self.s.find_text("200", "DIMS", False, 50)
        self.assertEqual([r["handle"] for r in found["results"]], [self.dim])
        self.s.zoom_extents()
        self.s.show_found(shown)
        (x0, y0), (x1, y1) = self.s.drawing.view.window
        self.assertTrue(x1 - x0 < 200 and x0 < 540 < x1)  # framed on the text, not the whole drawing
        self.assertEqual(self.s.drawing.selection, [self.tag])

    def test_click_on_text_in_a_block(self):
        ranked = self.s.pick((530, 506))  # inside "PUMP-7", away from the block's line
        self.assertEqual(ranked[0][0], self.tag)

    def test_unchanged_lists_are_not_sent_again(self):
        first = self.state(brief=True)
        again = self.state(brief=True)
        self.assertEqual(again["text"], {"same_as_previous_screen": True, "in_view": first["text"]["in_view"]})
        self.assertEqual(again["layers"], {"same_as_previous_screen": True})
        self.assertEqual(self.state()["text"], first["text"])  # in full when asked (look)
        self.s.zoom(1.5, None)
        self.assertIn("rows", self.state(brief=True)["text"])  # the text moved on screen: in full
        self.s.set_layers("hide", ["PARTS"])
        try:
            self.assertIn("on_screen", self.state(brief=True)["layers"])  # the layers changed: in full
        finally:
            self.s.set_layers("show_all", [])

    def test_layer_list_colours(self):
        rows = {r["name"]: r for r in self.s.layer_rows()}
        self.assertEqual((rows["BORDER"]["color"], rows["PARTS"]["color"]), ("red", "blue"))
        self.assertTrue(rows["FILL"]["color"].startswith("#"))
        self.assertEqual(rows["EQUIP"]["entities"], 1)


@unittest.skipUnless(HAVE_ENGINE, "CADCraft runtime not installed (run install.ps1 / install.sh)")
class SolidsTest(unittest.TestCase):
    """CADCraft does not draw ACIS solids: flat-faced ones become wireframes, the rest is reported."""

    @classmethod
    def setUpClass(cls):
        cls.s = Session()
        cls.d = cls.s.open(str(SOLIDS))

    @classmethod
    def tearDownClass(cls):
        cls.s.close()

    def test_cube_is_drawn_and_broken_solid_reported(self):
        self.assertEqual(self.d.layout, "Model")
        self.assertEqual(self.d.unsupported, {"3DSOLID": 1})
        self.assertTrue(any("wireframe" in n for n in self.d.notes))

    def test_click_on_wireframe_names_the_solid(self):
        self.s.zoom_extents()
        ranked = self.s.pick((10, 0))  # the cube's right edge
        self.assertTrue(ranked)
        self.assertEqual(self.s.describe([ranked[0][0]])[0]["drawn_for"], {"handle": "2F", "object": "3DSOLID"})

    def test_find_by_type_lists_both_solids(self):
        self.assertEqual(sorted(self.s.find_type("3DSOLID", None, None, 10)), ["2F", "30"])

    def test_check_gives_the_reason(self):
        report, _ = self.s.check()
        self.assertTrue(report["verdict"].startswith("incomplete"))
        broken = [g for g in report["not_drawn"] if "30" in g["handles"]][0]
        self.assertIn("ACIS data unreadable", broken["reason"])
        self.assertIn("run check", self.s._status()[1])

    def test_nothing_drawable_stays_in_model_space(self):
        with tempfile.TemporaryDirectory() as tmp:
            doc = ezdxf.new("R2018")
            doc.modelspace().add_3dsolid().sab = b"ACIS BinaryFile but not really"
            path = Path(tmp) / "only_broken.dxf"
            doc.saveas(path)
            s = Session()
            try:
                d = s.open(str(path))
                self.assertEqual(d.layout, "Model")
                self.assertTrue(any(n.startswith("Nothing in this drawing can be drawn") for n in d.notes))
            finally:
                s.close()


def with_gaps(path: Path) -> None:
    """A drawing with everything the screen can miss: a missing xref, an image whose file is
    gone, layers switched off and frozen, an invisible entity and a sheet with its own content."""
    doc = ezdxf.new("R2018", setup=True)
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (100, 0), (100, 60), (0, 60)], close=True)
    doc.layers.add("HIDDEN").off()
    doc.layers.add("FROZEN").freeze()
    msp.add_line((10, 10), (40, 10), dxfattribs={"layer": "HIDDEN"})
    msp.add_circle((50, 30), 5, dxfattribs={"layer": "FROZEN"})
    msp.add_line((10, 20), (40, 20), dxfattribs={"invisible": 1})
    image = doc.add_image_def(filename="site_photo.png", size_in_pixel=(640, 480))
    msp.add_image(image, insert=(60, 5), size_in_units=(30, 20))
    doc.add_xref_def("missing_part.dwg", "PART")
    msp.add_blockref("PART", (0, 0))
    doc.layouts.new("Sheet").add_text("TITLE BLOCK", height=5).set_placement((10, 10))
    doc.saveas(path)


@unittest.skipUnless(HAVE_ENGINE, "CADCraft runtime not installed (run install.ps1 / install.sh)")
class CheckTest(unittest.TestCase):
    """check(): what the screen does not show, and why."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.path = Path(cls.tmp.name) / "gaps.dxf"
        with_gaps(cls.path)
        cls.s = Session()
        cls.s.open(str(cls.path))
        cls.report, cls.marks = cls.s.check()

    @classmethod
    def tearDownClass(cls):
        cls.s.close()
        cls.tmp.cleanup()

    def test_verdict_and_status_bar(self):
        self.assertTrue(self.report["verdict"].startswith("incomplete"))
        self.assertIn("! 1 xref missing: run check", self.s._status()[1])

    def test_missing_files(self):
        refs = self.report["references"]
        self.assertTrue(refs["xrefs_not_found"][0].startswith("PART"))
        self.assertEqual(refs["files_not_found"][0]["file"], "site_photo.png")
        self.assertIn("missing file: IMAGE", [label for _, label, _ in self.marks])

    def test_hidden_content(self):
        self.assertEqual(self.report["hidden"], {"layers_off": {"HIDDEN": 1}, "layers_frozen": {"FROZEN": 1},
                                                 "invisible_entities": 1})
        self.assertEqual(self.report["other_spaces"], {"Sheet": 1})

    def test_clean_drawing_is_complete(self):
        s = Session()
        try:
            s.open(str(FIXTURE))
            report, marks = s.check()
        finally:
            s.close()
        self.assertTrue(report["verdict"].startswith("complete"), report)
        self.assertEqual(marks, [])


@unittest.skipUnless(HAVE_ENGINE, "CADCraft runtime not installed (run install.ps1 / install.sh)")
class FilesFromElsewhereTest(unittest.TestCase):
    """What real files from other programs brought up: lowercase handles, old DWG, stand-ins."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.s = Session()

    @classmethod
    def tearDownClass(cls):
        cls.s.close()
        cls.tmp.cleanup()

    def test_lowercase_handles_are_one_drawing(self):
        doc = ezdxf.new()
        for i in range(40):
            doc.modelspace().add_line((i, 0), (i, 10), dxfattribs={"layer": "BENDS"})
        path = Path(self.tmp.name) / "lower.dxf"
        doc.saveas(path)
        lines = path.read_text(encoding="utf-8").splitlines()
        for i in range(0, len(lines) - 1, 2):
            if int(lines[i]) in deep.HANDLE_CODES:
                lines[i + 1] = lines[i + 1].lower()
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        handle = next(e.dxf.handle for e in ezdxf.readfile(path).modelspace() if not e.dxf.handle.isdigit())
        self.s.open(str(path))
        report, _ = self.s.check()
        self.assertNotIn("dropped_by_engine", report)
        self.assertTrue(report["verdict"].startswith("complete"), report)
        row = self.s.describe([handle], full=True)[0]
        self.assertEqual(row.get("type"), "LINE", row)
        self.assertEqual(row["layer"], "BENDS")

    def test_dwg_older_than_r13_is_refused(self):
        path = Path(self.tmp.name) / "r12.dwg"
        path.write_bytes(b"AC1009" + bytes(4000))
        with self.assertRaises(ViewerError) as caught:
            self.s.open(str(path))
        self.assertIn("R12", str(caught.exception))

    def test_layer_table_counts_the_files_entities_not_stand_ins(self):
        self.s.open(str(SOLIDS))
        self.assertTrue(self.s.drawing.proxy_origin, "the cube is drawn by stand-ins")
        self.assertIsNotNone(self.s.doc(), "the counts come from the DXF data, read in the background")
        own = {}
        for e in ezdxf.readfile(SOLIDS).modelspace():
            own[e.dxf.layer] = own.get(e.dxf.layer, 0) + 1
        rows = {r["name"]: r["entities"] for r in self.s.layer_rows() if r["entities"]}
        self.assertEqual(rows, own)


if __name__ == "__main__":
    unittest.main()
