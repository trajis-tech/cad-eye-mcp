"""The two downloads, cad-eye and cad-hand, each unpacked into a folder of its own and run from
there (never from this repository's src): each holds only its own server, installs only what it
needs, checks itself and works alone; and when both run they find each other, shake hands, and
cad-hand tells cad-eye of its commits.

The servers run with this repository's runtime (CAD_EYE_RUNTIME), which has every package; the
packages a download does not install are blocked, so a server that needed one would fail here."""

import asyncio
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path

from mcp.client import Client
from mcp.client.stdio import StdioServerParameters

from cad_core import oslock

ROOT = Path(__file__).parents[1]
FIXTURES = Path(__file__).parent / "fixtures"
MODULE = {"cad-eye": "cad_eye_mcp", "cad-hand": "cad_hand"}
# what a download does not have: the other server, and the packages only the other installs
BLOCKED = {"cad-eye": ["cad_hand"], "cad-hand": ["cad_eye_mcp", "gerbonara", "PIL"]}

# Runs a server (or imports all of it) from a download's folder: this repository's src (which
# the runtime's .pth file adds) is taken off the path, and what the download lacks is blocked.
BOOT = r'''
import importlib, json, os, pkgutil, runpy, sys
root, module, repo_src, blocked, mode = sys.argv[1:6]
blocked = blocked.split(",")
norm = lambda p: os.path.normcase(os.path.abspath(p))
sys.path[:] = [p for p in sys.path if p and norm(p) != norm(repo_src)]
sys.path.insert(0, os.path.join(root, "src"))

class Block:
    def find_spec(self, name, path=None, target=None):
        if name.partition(".")[0] in blocked:
            raise ModuleNotFoundError(f"No module named {name!r} (not in this download)", name=name)
        return None

sys.meta_path.insert(0, Block())
if mode == "import":
    for top in (module, "cad_core"):
        pkg = importlib.import_module(top)
        for m in pkgutil.walk_packages(pkg.__path__, top + "."):
            importlib.import_module(m.name)
    print(json.dumps({k: getattr(v, "__file__", None) for k, v in sys.modules.items()
                      if k.partition(".")[0] in (module, "cad_core", "cad_hand", "cad_eye_mcp")}))
else:
    sys.argv = [module] + sys.argv[6:]
    runpy.run_module(module, run_name="__main__", alter_sys=True)
'''


def _builder():
    spec = importlib.util.spec_from_file_location("build_release", ROOT / "scripts" / "build_release.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def texts(res) -> list[str]:
    return [c.text for c in res.content if getattr(c, "type", "") == "text"]


class ReleaseTest(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls._tmp.name)
        builder = _builder()
        cls.zips, cls.homes = {}, {}
        for product in MODULE:
            cls.zips[product] = builder.build(product, tmp / "dist")
            with zipfile.ZipFile(cls.zips[product]) as z:
                z.extractall(tmp / product)  # each download in a folder of its own
            (top,) = (tmp / product).iterdir()
            cls.homes[product] = top

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def setUp(self):
        self.work = Path(tempfile.mkdtemp(dir=self._tmp.name))
        self.peers = self.work / "peers"

    def env(self) -> dict:
        return {**os.environ, "CAD_EYE_RUNTIME": str(ROOT / "runtime"), "CAD_MCP_PEERS": str(self.peers)}

    def argv(self, product: str, mode: str, *args: str) -> list[str]:
        return ["-I", "-X", "utf8", "-c", BOOT, str(self.homes[product]), MODULE[product], str(ROOT / "src"),
                ",".join(BLOCKED[product]), mode, *args]

    def server(self, product: str) -> StdioServerParameters:
        return StdioServerParameters(command=sys.executable, args=self.argv(product, "run"), env=self.env(),
                                     cwd=str(self.work))

    # ---- what each download holds -------------------------------------------------------------
    def test_each_download_holds_its_own_server_only(self):
        for product, other in (("cad-eye", "cad-hand"), ("cad-hand", "cad-eye")):
            with zipfile.ZipFile(self.zips[product]) as z:
                names = z.namelist()
                top = f"{product}-2.0.0/"
                self.assertTrue(all(n.startswith(top) for n in names))
                rel = {n[len(top):] for n in names}
                self.assertIn(f"src/{MODULE[product]}/server.py", rel)
                self.assertIn("src/cad_core/peers.py", rel)
                self.assertIn("src/cad_core/revisions.py", rel)
                self.assertFalse(any(n.startswith(f"src/{MODULE[other]}/") for n in rel), product)
                launcher = {"cad-eye": "cad-eye-mcp", "cad-hand": "cad-hand-mcp"}
                self.assertIn(launcher[product], rel)
                self.assertNotIn(launcher[other], rel)
                self.assertFalse(any("__pycache__" in n for n in rel))
                for sh in ("install.sh", launcher[product]):
                    info = z.getinfo(top + sh)
                    self.assertEqual((info.external_attr >> 16) & 0o777, 0o755, sh)
                    self.assertNotIn(b"\r\n", z.read(top + sh), sh)
                for crlf in ("install.ps1", launcher[product] + ".cmd"):
                    data = z.read(top + crlf)
                    self.assertEqual(data.count(b"\n"), data.count(b"\r\n"), crlf)
                reqs = z.read(top + "requirements.txt").decode()
                self.assertIn("mcp==", reqs)
                self.assertIn("ezdxf==", reqs)
                self.assertIn("numpy==", reqs)
                self.assertEqual("gerbonara==" in reqs, product == "cad-eye")
                self.assertEqual("pillow==" in reqs, product == "cad-eye")

    def test_each_imports_whole_from_its_own_folder(self):
        for product, other in (("cad-eye", "cad_hand"), ("cad-hand", "cad_eye_mcp")):
            out = subprocess.run([sys.executable, *self.argv(product, "import")], env=self.env(), capture_output=True,
                                 text=True, timeout=300, stdin=subprocess.DEVNULL)
            self.assertEqual(out.returncode, 0, out.stderr[-2000:])
            loaded = json.loads(out.stdout.strip().splitlines()[-1])
            self.assertFalse([m for m in loaded if m.partition(".")[0] == other], product)
            home = os.path.normcase(str(self.homes[product]))
            outside = [f for f in loaded.values() if f and not os.path.normcase(f).startswith(home)]
            self.assertEqual(outside, [], product)

    def test_each_checks_itself_alone(self):
        for product, other in (("cad-eye", "cad-hand"), ("cad-hand", "cad-eye")):
            out = subprocess.run([sys.executable, *self.argv(product, "run", "--check")], env=self.env(),
                                 capture_output=True, text=True, timeout=600, stdin=subprocess.DEVNULL)
            self.assertEqual(out.returncode, 0, out.stdout[-3000:] + out.stderr[-2000:])
            self.assertNotIn("[FAIL]", out.stdout)
            self.assertIn(f"[note] {other}: not running now", out.stdout)

    # ---- both, as an AI client runs them ------------------------------------------------------
    async def call(self, client, tool: str, args: dict | None = None) -> dict:
        res = await client.call_tool(tool, args or {})
        self.assertFalse(res.is_error, f"{tool}: {' '.join(texts(res))[:800]}")
        return json.loads(texts(res)[-1])

    def cards(self) -> dict[str, dict]:
        return {p.name: json.loads(p.read_text(encoding="utf-8")) for p in self.peers.glob("*.json")}

    async def test_they_find_each_other_whichever_starts_first(self):
        dxf = self.work / "plan.dxf"
        shutil.copyfile(FIXTURES / "sheet_layout.dxf", dxf)
        async with Client(self.server("cad-hand")) as hand:
            opened = await self.call(hand, "open_drawing", {"path": str(dxf)})
            self.assertNotIn("paired", opened)  # alone: it just works
            circle = (await self.call(hand, "entities", {"type": "Circle", "limit": 1}))["entities"][0]["handle"]

            async with Client(self.server("cad-eye")) as eye:
                # cad-eye, started second, greeted cad-hand
                seen = await self.call(eye, "open_drawing", {"path": str(dxf)})
                self.assertTrue(seen["paired"]["connected"], seen.get("paired"))
                self.assertEqual(seen["paired"]["handshake"], "ok")
                self.assertTrue(seen["paired"]["same_client"])
                self.assertEqual(Path(seen["paired"]["editing"]), dxf.resolve())
                self.assertTrue(seen["paired"]["edits_this_drawing"])
                homes = {c["name"]: Path(c["home"]) for c in self.cards().values()}
                self.assertEqual(homes, {"cad-eye": self.homes["cad-eye"].resolve(),
                                         "cad-hand": self.homes["cad-hand"].resolve()})

                await self.call(hand, "run_command", {"command": "move",
                                                      "params": {"handles": [circle], "delta": [10, 0]}})
                done = await self.call(hand, "commit", {"message": "move a hole"})
                self.assertEqual(done["cad_eye"]["told"], 1)
                self.assertTrue(done["cad_eye"]["showing_this_drawing"])
                now = await self.call(eye, "look")
                self.assertIn("cad-hand wrote revision 1 (move a hole)", now["file_changed"])
                cmp = (await self.call(eye, "compare", {"revision": 0}))["compare"]
                self.assertEqual(cmp["baseline"], "plan.dxf r0000")
                eye_lock = next(self.peers / n.replace(".json", ".lock") for n, c in self.cards().items()
                                if c["name"] == "cad-eye")

            # cad-eye ended: cad-hand goes on alone, and says nothing of it
            end = time.monotonic() + 15
            while oslock.held(eye_lock) and time.monotonic() < end:
                await asyncio.sleep(0.2)
            self.assertFalse(oslock.held(eye_lock))
            await self.call(hand, "run_command", {"command": "move", "params": {"handles": [circle], "delta": [5, 0]}})
            done = await self.call(hand, "commit", {"message": "and a bit more"})
            self.assertEqual(done["revision"], 2)
            self.assertNotIn("cad_eye", done)


if __name__ == "__main__":
    unittest.main()
