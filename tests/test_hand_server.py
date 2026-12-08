"""cad-hand as an MCP client sees it: the launcher, the tools and their annotations, and one
drawing edited, committed, refused and restored over stdio with the real CADCraft."""

import base64
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

import ezdxf
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters

from cad_hand.history import History

ROOT = Path(__file__).parents[1]
FIXTURES = Path(__file__).parent / "fixtures"
TOOLS = {"open_drawing", "new_drawing", "drawing_info", "find_commands", "run_command", "entities", "find_text",
         "look", "preview", "commit", "discard", "history", "restore"}


def server(peers: Path) -> StdioServerParameters:
    """cad-hand over stdio, with a rendezvous of its own (no cad-eye there: it works alone)."""
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "PYTHONUTF8": "1", "CAD_MCP_PEERS": str(peers)}
    return StdioServerParameters(command=sys.executable, args=["-m", "cad_hand"], env=env, cwd=str(ROOT))


def text(res) -> str:
    return "\n".join(c.text for c in res.content if getattr(c, "type", "") == "text")


class HandServerTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.dxf = self.dir / "sheet.dxf"
        shutil.copyfile(FIXTURES / "sheet_layout.dxf", self.dxf)

    def tearDown(self):
        self._tmp.cleanup()

    async def call(self, client, tool: str, args: dict | None = None, ok: bool = True):
        res = await client.call_tool(tool, args or {})
        self.assertEqual(res.is_error, not ok, f"{tool}: {text(res)[:500]}")
        return res

    async def test_tools_and_what_they_promise(self):
        async with Client(server(self.dir / "peers")) as client:
            self.assertIn("Nothing reaches the file until commit", client.instructions or "")
            tools = {t.name: t for t in (await client.list_tools()).tools}
            self.assertEqual(set(tools), TOOLS)
            for name in ("drawing_info", "find_commands", "entities", "find_text", "look", "preview", "history"):
                self.assertTrue(tools[name].annotations.read_only_hint, name)
            for name in ("open_drawing", "new_drawing", "run_command", "commit", "discard", "restore"):
                self.assertFalse(tools[name].annotations.read_only_hint, name)
            self.assertTrue(tools["discard"].annotations.destructive_hint)

    async def test_edit_commit_refuse_and_restore(self):
        original = self.dxf.read_bytes()
        async with Client(server(self.dir / "peers")) as client:
            opened = json.loads(text(await self.call(client, "open_drawing", {"path": str(self.dxf)})))
            self.assertIsNone(opened["revision"])
            self.assertIn("extents", opened["drawing_info"])
            self.assertNotIn("paired", opened)  # no cad-eye running: nothing to say

            found = json.loads(text(await self.call(client, "find_commands", {"text": "circle"})))
            self.assertIn("circle", [c["id"] for c in found["commands"]])
            found = json.loads(text(await self.call(client, "find_commands", {"text": "save"})))
            self.assertNotIn("saveas", [c["id"] for c in found["commands"]])

            res = await self.call(client, "run_command", {"command": "save", "params": {}}, ok=False)
            self.assertIn("files", text(res))
            await self.call(client, "commit", {"message": "nothing"}, ok=False)

            ran = json.loads(text(await self.call(client, "run_command", {
                "command": "circle", "params": {"center": [200, 200], "radius": 7}})))
            self.assertEqual(ran["pending_commands"], 1)
            self.assertEqual(self.dxf.read_bytes(), original)  # nothing before commit

            shown = await self.call(client, "look")
            png = [c for c in shown.content if getattr(c, "type", "") == "image"]
            self.assertTrue(png and base64.b64decode(png[0].data)[:8] == b"\x89PNG\r\n\x1a\n")

            pre = json.loads(text(await self.call(client, "preview")))
            self.assertTrue(pre["would_write"])
            self.assertEqual(pre["added_count"], 1)

            done = json.loads(text(await self.call(client, "commit", {"message": "add a circle"})))
            self.assertEqual(done["revision"], 1)
            self.assertNotIn("cad_eye", done)
            doc = ezdxf.read(io.StringIO(self.dxf.read_text(encoding="utf-8")))
            circles = [c for c in doc.modelspace().query("CIRCLE") if abs(c.dxf.radius - 7) < 1e-9]
            self.assertEqual(len(circles), 1)

            log = json.loads(text(await self.call(client, "history")))["revisions"]
            self.assertEqual([(r["rev"], r["kind"]) for r in log], [(0, "original"), (1, "commit")])
            self.assertEqual(log[1]["message"], "add a circle")
            self.assertEqual(log[1]["added"], 1)

            await self.call(client, "run_command", {"command": "erase", "params": {"handles": [circles[0].dxf.handle]}})
            await self.call(client, "open_drawing", {"path": str(self.dxf)}, ok=False)  # pending edits
            dropped = json.loads(text(await self.call(client, "discard")))
            self.assertEqual(dropped["discarded_commands"], 1)

            back = json.loads(text(await self.call(client, "restore", {"revision": 0, "message": "undo it all"})))
            self.assertEqual(back["revision"], 2)
            self.assertEqual(self.dxf.read_bytes(), original)
        self.assertEqual(len(History(self.dxf).revisions()), 3)

    async def test_a_new_drawing(self):
        target = self.dir / "new.dxf"
        async with Client(server(self.dir / "peers")) as client:
            await self.call(client, "new_drawing", {"path": str(self.dxf)}, ok=False)  # exists
            await self.call(client, "new_drawing", {"path": str(target), "metric": True})
            await self.call(client, "run_command", {"command": "line", "params": {"points": [[0, 0], [100, 50]]}})
            self.assertFalse(target.exists())
            await self.call(client, "commit", {"message": "first line"})
        doc = ezdxf.readfile(target)
        self.assertEqual(len(doc.modelspace().query("LINE")), 1)
        self.assertEqual(doc.header.get("$MEASUREMENT"), 1)
        self.assertEqual([r["kind"] for r in History(target).revisions()], ["original", "commit"])


if __name__ == "__main__":
    unittest.main()
