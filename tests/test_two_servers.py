"""cad-eye and cad-hand side by side over stdio, as an AI uses them: they find each other and
shake hands, cad-hand edits and commits and tells cad-eye, cad-eye notices the file changed, finds
the revision, and compares with the one before."""

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from mcp.client import Client
from mcp.client.stdio import StdioServerParameters

from cad_hand.history import History

ROOT = Path(__file__).parents[1]
FIXTURES = Path(__file__).parent / "fixtures"


def server(module: str, peers: Path) -> StdioServerParameters:
    """A server over stdio, with the test's own rendezvous (not the one of this user's servers)."""
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "PYTHONUTF8": "1", "CAD_MCP_PEERS": str(peers)}
    return StdioServerParameters(command=sys.executable, args=["-m", module], env=env, cwd=str(ROOT))


def texts(res) -> list[str]:
    return [c.text for c in res.content if getattr(c, "type", "") == "text"]


class TwoServersTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dxf = Path(self._tmp.name) / "plan.dxf"
        self.peers = Path(self._tmp.name) / "peers"
        shutil.copyfile(FIXTURES / "sheet_layout.dxf", self.dxf)

    def tearDown(self):
        self._tmp.cleanup()

    async def call(self, client, tool: str, args: dict | None = None):
        res = await client.call_tool(tool, args or {})
        self.assertFalse(res.is_error, f"{tool}: {' '.join(texts(res))[:500]}")
        return res

    async def state(self, client, tool: str, args: dict | None = None) -> dict:
        return json.loads(texts(await self.call(client, tool, args))[-1])

    async def test_cad_eye_reviews_what_cad_hand_committed(self):
        original = self.dxf.read_bytes()
        async with (Client(server("cad_eye_mcp", self.peers)) as eye,
                    Client(server("cad_hand", self.peers)) as hand):
            seen = await self.state(eye, "open_drawing", {"path": str(self.dxf)})
            self.assertNotIn("cad_hand", seen)  # no history yet
            self.assertNotIn("file_changed", seen)
            self.assertEqual(seen["paired"]["with"], "cad-hand")
            self.assertTrue(seen["paired"]["connected"])
            self.assertEqual(seen["paired"]["handshake"], "ok")
            self.assertTrue(seen["paired"]["same_client"])  # both started by this test
            self.assertIsNone(seen["paired"]["editing"])

            opened = json.loads(texts(await self.call(hand, "open_drawing", {"path": str(self.dxf)}))[0])
            self.assertTrue(opened["paired"]["connected"])
            self.assertTrue(opened["paired"]["shows_this_drawing"])
            first = json.loads(texts(await self.call(hand, "entities", {"type": "Circle", "limit": 1}))[0])
            h = first["entities"][0]["handle"]
            await self.call(hand, "run_command", {"command": "move", "params": {"handles": [h], "delta": [15, 0]}})

            seen = await self.state(eye, "open_drawing", {"path": str(self.dxf)})
            self.assertTrue(seen["paired"]["edits_this_drawing"])
            self.assertEqual(seen["paired"]["pending_commands"], 1)
            self.assertIn("not committed yet", seen["paired"]["note"])

            done = json.loads(texts(await self.call(hand, "commit", {"message": "shift the left hole"}))[0])
            self.assertEqual(done["revision"], 1)
            self.assertEqual(done["cad_eye"]["told"], 1)
            self.assertTrue(done["cad_eye"]["showing_this_drawing"])
            self.assertIn("compare(revision=0)", done["cad_eye"]["hint"])

            now = await self.state(eye, "look")
            self.assertIn("cad-hand wrote revision 1 (shift the left hole)", now["file_changed"])

            seen = await self.state(eye, "open_drawing", {"path": str(self.dxf)})
            self.assertEqual(seen["cad_hand"]["file_is"], "revision 1")
            self.assertIn("compare(revision=0)", seen["cad_hand"]["hint"])
            self.assertNotIn("file_changed", seen)

            listed = json.loads(texts(await self.call(eye, "history"))[0])
            self.assertEqual([r["kind"] for r in listed["list"]], ["original", "commit"])

            cmp = (await self.state(eye, "compare", {"revision": 0}))["compare"]
            self.assertEqual((cmp["added"], cmp["removed"], cmp["changed"]), (0, 0, 1))
            self.assertEqual(cmp["baseline"], "plan.dxf r0000")
            region = (await self.state(eye, "compare", {"region": 1}))["compare_region"]
            self.assertIn(h, json.dumps(region))

            old = await self.state(eye, "open_drawing", {"path": str(self.dxf), "revision": 0})
            self.assertEqual(old["revision"], 0)
            self.assertEqual(old["cad_hand"]["showing"]["kind"], "original")
            cmp = (await self.state(eye, "compare", {"revision": 0}))["compare"]
            self.assertEqual((cmp["added"], cmp["removed"], cmp["changed"]), (0, 0, 0))

            res = await eye.call_tool("cad_command", {"command": "document.switch", "params": {"index": 1}})
            self.assertTrue(res.is_error)
        self.assertEqual(History(self.dxf).read(0), original)


if __name__ == "__main__":
    unittest.main()
