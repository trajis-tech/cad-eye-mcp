"""The download of the server this repository holds (cad-eye or cad-hand), unpacked into a folder
of its own and run from there (never from this repository's src): it holds only its own server,
installs only what it needs, imports whole and checks itself. cad-eye-mcp and cad-hand-mcp keep
this file the same; that the two pair up is test_two_servers.py.

The server runs with this repository's runtime (CAD_EYE_RUNTIME); the packages its download
does not install are blocked, so a server that needed one would fail here."""

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).parents[1]
MODULE = {"cad-eye": "cad_eye_mcp", "cad-hand": "cad_hand"}
OTHER = {"cad-eye": "cad-hand", "cad-hand": "cad-eye"}
LAUNCHER = {"cad-eye": "cad-eye-mcp", "cad-hand": "cad-hand-mcp"}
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


class ReleaseTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls._tmp.name)
        builder = _builder()
        cls.products = builder.present()
        cls.zips, cls.homes, cls.versions = {}, {}, {}
        for product in cls.products:
            cls.versions[product] = builder.version(product)
            cls.zips[product] = builder.build(product, tmp / "dist")
            with zipfile.ZipFile(cls.zips[product]) as z:
                z.extractall(tmp / product)  # the download in a folder of its own
            (top,) = (tmp / product).iterdir()
            cls.homes[product] = top

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def env(self) -> dict:
        return {**os.environ, "CAD_EYE_RUNTIME": str(ROOT / "runtime"),
                "CAD_MCP_PEERS": str(Path(self._tmp.name) / "peers")}

    def argv(self, product: str, mode: str, *args: str) -> list[str]:
        return ["-I", "-X", "utf8", "-c", BOOT, str(self.homes[product]), MODULE[product], str(ROOT / "src"),
                ",".join(BLOCKED[product]), mode, *args]

    def test_this_repository_holds_one_server(self):
        self.assertEqual(len(self.products), 1, self.products)

    def test_the_download_holds_its_own_server_only(self):
        for product in self.products:
            other = OTHER[product]
            with zipfile.ZipFile(self.zips[product]) as z:
                names = z.namelist()
                top = f"{product}-{self.versions[product]}/"
                self.assertTrue(all(n.startswith(top) for n in names))
                rel = {n[len(top):] for n in names}
                self.assertIn(f"src/{MODULE[product]}/server.py", rel)
                self.assertIn("src/cad_core/peers.py", rel)
                self.assertIn("src/cad_core/revisions.py", rel)
                self.assertFalse(any(n.startswith(f"src/{MODULE[other]}/") for n in rel), product)
                self.assertIn(LAUNCHER[product], rel)
                self.assertNotIn(LAUNCHER[other], rel)
                self.assertEqual("docs/history-format.md" in rel, product == "cad-hand")
                self.assertFalse(any("__pycache__" in n for n in rel))
                for sh in ("install.sh", LAUNCHER[product]):
                    info = z.getinfo(top + sh)
                    self.assertEqual((info.external_attr >> 16) & 0o777, 0o755, sh)
                    self.assertNotIn(b"\r\n", z.read(top + sh), sh)
                for crlf in ("install.ps1", LAUNCHER[product] + ".cmd"):
                    data = z.read(top + crlf)
                    self.assertEqual(data.count(b"\n"), data.count(b"\r\n"), crlf)
                reqs = z.read(top + "requirements.txt").decode()
                self.assertIn("mcp==", reqs)
                self.assertIn("ezdxf==", reqs)
                self.assertIn("numpy==", reqs)
                self.assertEqual("gerbonara==" in reqs, product == "cad-eye")
                self.assertEqual("pillow==" in reqs, product == "cad-eye")

    def test_it_imports_whole_from_its_own_folder(self):
        for product in self.products:
            other = MODULE[OTHER[product]]
            out = subprocess.run([sys.executable, *self.argv(product, "import")], env=self.env(), capture_output=True,
                                 text=True, timeout=300, stdin=subprocess.DEVNULL)
            self.assertEqual(out.returncode, 0, out.stderr[-2000:])
            loaded = json.loads(out.stdout.strip().splitlines()[-1])
            self.assertFalse([m for m in loaded if m.partition(".")[0] == other], product)
            home = os.path.normcase(str(self.homes[product]))
            outside = [f for f in loaded.values() if f and not os.path.normcase(f).startswith(home)]
            self.assertEqual(outside, [], product)

    def test_it_checks_itself_alone(self):
        for product in self.products:
            out = subprocess.run([sys.executable, *self.argv(product, "run", "--check")], env=self.env(),
                                 capture_output=True, text=True, timeout=600, stdin=subprocess.DEVNULL)
            self.assertEqual(out.returncode, 0, out.stdout[-3000:] + out.stderr[-2000:])
            self.assertNotIn("[FAIL]", out.stdout)
            self.assertIn(f"[note] {OTHER[product]}: not running now", out.stdout)


if __name__ == "__main__":
    unittest.main()
