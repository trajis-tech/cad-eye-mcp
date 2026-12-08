"""cad-eye and cad-hand side by side over stdio, as an AI client runs them, each from its own
repository with its own runtime: they find each other whichever starts first and shake hands;
cad-hand edits, commits and tells cad-eye; cad-eye notices the file changed, finds the revision
and compares with the one before; when cad-eye ends, cad-hand goes on alone.

cad-eye-mcp and cad-hand-mcp keep this file the same. The other server's repository is taken
from CAD_EYE_REPO or CAD_HAND_REPO, else from next to this one (cad-eye-mcp or cad-hand-mcp),
installed (with its runtime/). Without it these tests are skipped, unless CAD_PEER_REQUIRED is
set (as in CI), where they fail."""

import asyncio
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

from mcp.client import Client
from mcp.client.stdio import StdioServerParameters

from cad_core import oslock
from cad_core.revisions import Revisions

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).parent / "fixtures"
MODULE = {"cad-eye": "cad_eye_mcp", "cad-hand": "cad_hand"}
REPO_ENV = {"cad-eye": "CAD_EYE_REPO", "cad-hand": "CAD_HAND_REPO"}
(HERE,) = [p for p, m in MODULE.items() if (ROOT / "src" / m / "__init__.py").is_file()]
THERE = "cad-hand" if HERE == "cad-eye" else "cad-eye"


def _python(repo: Path) -> Path:
    return repo / "runtime" / "python" / ("python.exe" if sys.platform == "win32" else "bin/python3")


def _other_repo() -> Path | None:
    given = os.environ.get(REPO_ENV[THERE])
    repo = Path(given) if given else ROOT.parent / f"{THERE}-mcp"
    if (repo / "src" / MODULE[THERE] / "__init__.py").is_file() and _python(repo).is_file():
        return repo.resolve()
    return None


OTHER = _other_repo()
MISSING = (f"{THERE} is not installed next to this repository: clone https://github.com/trajis-tech/{THERE}-mcp "
           f"beside it and run its installer, or set {REPO_ENV[THERE]}")


def texts(res) -> list[str]:
    return [c.text for c in res.content if getattr(c, "type", "") == "text"]


@unittest.skipUnless(OTHER or os.environ.get("CAD_PEER_REQUIRED"), MISSING)
class TwoServersTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        if OTHER is None:
            self.fail(MISSING)
        self._tmp = tempfile.TemporaryDirectory()
        self.dxf = Path(self._tmp.name) / "plan.dxf"
        self.peers = Path(self._tmp.name) / "peers"  # the test's own rendezvous, not this user's
        shutil.copyfile(FIXTURES / "sheet_layout.dxf", self.dxf)

    def tearDown(self):
        self._tmp.cleanup()

    def server(self, product: str) -> StdioServerParameters:
        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "CAD_EYE_RUNTIME")}
        env |= {"PYTHONUTF8": "1", "CAD_MCP_PEERS": str(self.peers)}
        if product == HERE:
            return StdioServerParameters(command=sys.executable, args=["-m", MODULE[HERE]],
                                         env={**env, "PYTHONPATH": str(ROOT / "src")}, cwd=str(ROOT))
        return StdioServerParameters(command=str(_python(OTHER)), args=["-I", "-m", MODULE[THERE]], env=env,
                                     cwd=str(OTHER))

    async def call(self, client, tool: str, args: dict | None = None):
        res = await client.call_tool(tool, args or {})
        self.assertFalse(res.is_error, f"{tool}: {' '.join(texts(res))[:800]}")
        return res

    async def state(self, client, tool: str, args: dict | None = None) -> dict:
        return json.loads(texts(await self.call(client, tool, args))[-1])

    def cards(self) -> dict[str, dict]:
        return {p.name: json.loads(p.read_text(encoding="utf-8")) for p in self.peers.glob("*.json")}

    async def test_cad_eye_reviews_what_cad_hand_committed(self):
        original = self.dxf.read_bytes()
        async with (Client(self.server("cad-eye")) as eye,
                    Client(self.server("cad-hand")) as hand):
            seen = await self.state(eye, "open_drawing", {"path": str(self.dxf)})
            self.assertNotIn("cad_hand", seen)  # no history yet
            self.assertNotIn("file_changed", seen)
            self.assertEqual(seen["paired"]["with"], "cad-hand")
            self.assertTrue(seen["paired"]["connected"])
            self.assertEqual(seen["paired"]["handshake"], "ok")
            self.assertTrue(seen["paired"]["same_client"])  # both started by this test
            self.assertIsNone(seen["paired"]["editing"])
            homes = {c["name"]: Path(c["home"]) for c in self.cards().values()}
            self.assertEqual(homes, {HERE: ROOT, THERE: OTHER})  # each runs from its own repository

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
        self.assertEqual(Revisions(self.dxf).read(0), original)

    async def test_cad_hand_first_then_cad_eye_which_ends(self):
        async with Client(self.server("cad-hand")) as hand:
            opened = await self.state(hand, "open_drawing", {"path": str(self.dxf)})
            self.assertNotIn("paired", opened)  # alone: it just works
            circle = (await self.state(hand, "entities", {"type": "Circle", "limit": 1}))["entities"][0]["handle"]

            async with Client(self.server("cad-eye")) as eye:
                # cad-eye, started second, greeted cad-hand
                seen = await self.state(eye, "open_drawing", {"path": str(self.dxf)})
                self.assertTrue(seen["paired"]["connected"], seen.get("paired"))
                self.assertEqual(seen["paired"]["handshake"], "ok")
                self.assertTrue(seen["paired"]["same_client"])
                self.assertEqual(Path(seen["paired"]["editing"]), self.dxf.resolve())
                self.assertTrue(seen["paired"]["edits_this_drawing"])

                await self.call(hand, "run_command", {"command": "move",
                                                      "params": {"handles": [circle], "delta": [10, 0]}})
                done = await self.state(hand, "commit", {"message": "move a hole"})
                self.assertEqual(done["cad_eye"]["told"], 1)
                self.assertTrue(done["cad_eye"]["showing_this_drawing"])
                now = await self.state(eye, "look")
                self.assertIn("cad-hand wrote revision 1 (move a hole)", now["file_changed"])
                cmp = (await self.state(eye, "compare", {"revision": 0}))["compare"]
                self.assertEqual(cmp["baseline"], "plan.dxf r0000")
                eye_lock = next(self.peers / n.replace(".json", ".lock") for n, c in self.cards().items()
                                if c["name"] == "cad-eye")

            # cad-eye ended: cad-hand goes on alone, and says nothing of it
            end = time.monotonic() + 15
            while oslock.held(eye_lock) and time.monotonic() < end:
                await asyncio.sleep(0.2)
            self.assertFalse(oslock.held(eye_lock))
            await self.call(hand, "run_command", {"command": "move", "params": {"handles": [circle], "delta": [5, 0]}})
            done = await self.state(hand, "commit", {"message": "and a bit more"})
            self.assertEqual(done["revision"], 2)
            self.assertNotIn("cad_eye", done)


if __name__ == "__main__":
    unittest.main()
