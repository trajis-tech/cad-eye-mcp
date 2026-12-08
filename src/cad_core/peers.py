"""cad-eye and cad-hand finding each other and shaking hands.

Each is downloaded, installed and run on its own, and neither needs the other. When both run
(an AI client with both enabled), they find each other with nothing to set up:

- The rendezvous is a folder of this user's (rendezvous()). Each running server holds a slot
  there: <name>.<n>.lock, locked by the operating system for as long as the server runs (so a
  server that ends, even by a crash, frees its slot; nothing is ever deleted), and
  <name>.<n>.json, its card: name, version, the handshake versions it speaks, the cad-hand
  history format it reads, its process and AI client, and the port and token of its listener.
- The listener takes connections on 127.0.0.1 only. A message is one line of JSON and gets one
  line back; each carries the token of the listener's card, which only this user can read.
- A server that starts greets the other's live slots (hello); the other answers welcome (with the
  handshake version both speak, the newest) or incompatible (with what to update), and knows the
  newcomer from then on. Servers that start at the same moment find each other a moment later:
  each looks again 2 s after starting, and whenever it tells the AI of the other (summary(),
  every few seconds at most). A server that ended is forgotten at the next such answer.
- After a commit or restore cad-hand tells each cad-eye (event "committed"); each answers whether
  it shows that drawing.

Nothing here may stop a server from working alone: every failure is kept as a note.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import oslock, revisions

PROTOCOL = (1, 1)  # oldest and newest version of this handshake that this code speaks
NAMES = ("cad-eye", "cad-hand")
SLOTS = 64
CONNECT_S = 1.0
REPLY_S = 3.0
RESCAN_S = 3.0
WAKE_S = 0.5  # the listener looks this often whether it should stop
MAX_LINE = 256 * 1024
HOST = socket.gethostname()
# processes between an AI client and a server that are not the client: shells that run the
# launcher (cad-eye-mcp.cmd runs in cmd.exe; the sh launchers exec Python and leave none)
LAUNCHERS = {"cmd", "sh", "bash", "dash", "zsh", "fish", "ksh", "env", "powershell", "pwsh", "conhost"}


def other_of(name: str) -> str:
    return NAMES[1] if name == NAMES[0] else NAMES[0]


def enabled() -> bool:
    """CAD_MCP_PEERS=off keeps a server out of the rendezvous: it neither finds nor is found."""
    return os.environ.get("CAD_MCP_PEERS", "").strip().lower() != "off"


def same_file(a: str | Path | None, b: str | Path | None) -> bool:
    if not a or not b:
        return False
    try:
        return os.path.normcase(str(Path(a).resolve())) == os.path.normcase(str(Path(b).resolve()))
    except (OSError, ValueError):
        return False


def rendezvous() -> Path:
    """The folder where the running servers of this user hold their slots. CAD_MCP_PEERS
    overrides it (both servers must then be given the same one)."""
    override = os.environ.get("CAD_MCP_PEERS")
    if override:
        return Path(override)
    # only what every MCP client passes on to a server (the SDK's default environment keeps
    # LOCALAPPDATA on Windows, HOME elsewhere), so that servers and self-checks look alike
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Caches"
    else:
        base = Path.home() / ".cache"
    return base / "cad-mcp" / "peers"


def _private_folder(folder: Path) -> None:
    """Make the rendezvous, readable by this user only. A folder another user owns, or one
    others may write to, is refused: cards there could not be trusted."""
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    if sys.platform == "win32":
        return  # under %LOCALAPPDATA%, which only its user can open
    st = folder.stat()
    if st.st_uid != os.getuid():
        raise PermissionError(f"{folder} belongs to another user")
    if st.st_mode & 0o077:
        os.chmod(folder, 0o700)


def _now() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


# ---- which AI client a server runs in ----------------------------------------------------------
def _processes_windows() -> dict[int, tuple[int, str]]:
    import ctypes
    from ctypes import wintypes

    class Entry(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", wintypes.LONG), ("dwFlags", wintypes.DWORD),
                    ("szExeFile", wintypes.WCHAR * 260)]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
    k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    snap = k32.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if snap is None or snap == ctypes.c_void_p(-1).value:
        raise OSError(ctypes.get_last_error(), "no process snapshot")
    out: dict[int, tuple[int, str]] = {}
    try:
        e = Entry()
        e.dwSize = ctypes.sizeof(Entry)
        ok = k32.Process32FirstW(snap, ctypes.byref(e))
        while ok:
            out[e.th32ProcessID] = (e.th32ParentProcessID, e.szExeFile)
            ok = k32.Process32NextW(snap, ctypes.byref(e))
    finally:
        k32.CloseHandle(snap)
    return out


def _parent_linux(pid: int) -> tuple[int, str] | None:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    name = stat[stat.find("(") + 1:stat.rfind(")")]
    return int(stat[stat.rfind(")") + 2:].split()[1]), name


def _processes_ps() -> dict[int, tuple[int, str]]:
    run = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,comm="], stdin=subprocess.DEVNULL,
                         capture_output=True, text=True, timeout=5)
    out = {}
    for line in run.stdout.splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            out[int(parts[0])] = (int(parts[1]), parts[2])
    return out


def ancestry(pid: int | None = None, depth: int = 12) -> list[tuple[int, str]]:
    """This process and those it was started from: (pid, program name), nearest first."""
    pid = os.getpid() if pid is None else pid
    if sys.platform.startswith("linux"):
        def parent(p):
            return _parent_linux(p)
    else:
        table = _processes_windows() if sys.platform == "win32" else _processes_ps()

        def parent(p):
            return table.get(p)
    chain: list[tuple[int, str]] = []
    seen = set()
    while pid and pid not in seen and len(chain) < depth:
        seen.add(pid)
        found = parent(pid)
        if found is None:
            break
        ppid, name = found
        chain.append((pid, Path(name).name))
        pid = ppid
    return chain


def client_process() -> dict | None:
    """The AI client this server runs in: the nearest process it was started from that is not a
    launcher shell. None when the processes cannot be read."""
    try:
        chain = ancestry()
    except Exception:  # noqa: BLE001
        return None
    for pid, name in chain[1:]:
        stem = name.lower().removesuffix(".exe")
        if stem not in LAUNCHERS:
            return {"pid": pid, "name": name}
    return None


# ---- talking -----------------------------------------------------------------------------------
def _send_line(conn: socket.socket, msg: dict) -> None:
    conn.sendall(json.dumps(msg, ensure_ascii=False, separators=(",", ":")).encode() + b"\n")


def _recv_line(conn: socket.socket) -> Any:
    buf = bytearray()
    while b"\n" not in buf:
        chunk = conn.recv(65536)
        if not chunk:
            break
        buf += chunk
        if len(buf) > MAX_LINE:
            raise ValueError("message too long")
    line = bytes(buf).split(b"\n", 1)[0]
    return json.loads(line) if line.strip() else None


def ask(port: int, msg: dict, timeout: float = REPLY_S) -> dict:
    """Send one message to the listener at port and return its answer."""
    with socket.create_connection(("127.0.0.1", int(port)), timeout=CONNECT_S) as conn:
        conn.settimeout(timeout)
        _send_line(conn, msg)
        reply = _recv_line(conn)
    if not isinstance(reply, dict):
        raise ValueError("no answer")
    return reply


def _common(theirs: Any, mine: tuple[int, int]) -> int | None:
    """The newest handshake version both speak, if any."""
    try:
        lo, hi = int(theirs[0]), int(theirs[1])
    except (TypeError, ValueError, IndexError, KeyError):
        return None
    top = min(hi, mine[1])
    return top if top >= max(lo, mine[0]) else None


def _read_card(path: Path) -> dict | None:
    """A card, if it is one of a server on this computer (a home folder shared over the network
    can hold cards of other computers, whose 127.0.0.1 is not this one's)."""
    try:
        card = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(card, dict) or card.get("name") not in NAMES or not isinstance(card.get("port"), int):
        return None
    if card.get("host", HOST) != HOST:
        return None
    return card


@dataclass
class Peer:
    """A server of the other kind, as this one knows it."""
    slot: str                      # its card's file name
    card: dict
    state: str = "new"             # ok, incompatible, refused, unreachable
    protocol: int | None = None    # the handshake version both speak
    note: str | None = None
    about: dict = field(default_factory=dict)  # what it said it is doing, at the handshake


class Peers:
    """This server's place in the rendezvous, and the servers of the other kind it knows.

    describe() tells what this server is doing (sent with welcome and status answers);
    on_event(event, data) handles an event and returns the fields of its ack. Both run on the
    listener's threads."""

    def __init__(self, name: str, version: str, describe: Callable[[], dict] | None = None,
                 on_event: Callable[[str, dict], dict] | None = None, folder: Path | None = None):
        if name not in NAMES:
            raise ValueError(f"name must be one of {NAMES}")
        self.name, self.other, self.version = name, other_of(name), version
        self.protocol = PROTOCOL
        self.describe = describe or (lambda: {})
        self.on_event = on_event or (lambda event, data: {})
        self.folder = folder
        self.token = secrets.token_hex(16)
        self.slot: str | None = None
        self.card: dict | None = None
        self.problem: str | None = None  # why the other cannot find this server, if so
        self.known: dict[str, Peer] = {}  # by slot
        self._lock = threading.RLock()
        self._sock: socket.socket | None = None
        self._slot_fd: int | None = None
        self._last_scan = 0.0
        self._stopping = threading.Event()

    # ---- joining and leaving ---------------------------------------------------------------
    def start(self) -> Peers:
        """Take a slot, start the listener and greet the servers of the other kind already
        running (in the background). Never raises: a failure is kept in problem."""
        try:
            self.folder = Path(self.folder) if self.folder else rendezvous()
            _private_folder(self.folder)
            self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self._sock.bind(("127.0.0.1", 0))
            self._sock.listen(16)
            self._sock.settimeout(WAKE_S)
            port = self._sock.getsockname()[1]
            threading.Thread(target=self._serve_forever, name=f"{self.name}-peers", daemon=True).start()
            self._take_slot()
            self.card = {"name": self.name, "version": self.version, "protocol": list(self.protocol),
                         "history_format": revisions.FORMAT, "pid": os.getpid(), "client": client_process(),
                         "host": HOST, "port": port, "token": self.token, "started": _now(),
                         "home": str(Path(__file__).resolve().parents[2])}
            self._write_card()
            threading.Thread(target=self._greet_at_start, name=f"{self.name}-greet", daemon=True).start()
        except Exception as e:  # noqa: BLE001
            self.problem = f"{self.other} cannot find this {self.name} ({type(e).__name__}: {e}); each still works alone"
            self.stop()
        return self

    def _take_slot(self) -> None:
        for n in range(SLOTS):
            lock = self.folder / f"{self.name}.{n}.lock"
            fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
            if oslock.try_lock(fd):
                self._slot_fd, self.slot = fd, f"{self.name}.{n}.json"
                return
            os.close(fd)
        raise OSError(f"{SLOTS} {self.name} servers are running already")

    def _write_card(self) -> None:
        path = self.folder / self.slot
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(self.card, f, ensure_ascii=False)
        for _ in range(40):  # Windows refuses the replace while another process reads the card
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                time.sleep(0.05)
        os.replace(tmp, path)

    def stop(self) -> None:
        self._stopping.set()
        self._close_listener()
        if self._slot_fd is not None:
            try:
                oslock.unlock(self._slot_fd)
            except OSError:
                pass
            os.close(self._slot_fd)
            self._slot_fd = None

    def _close_listener(self) -> None:
        """Stop answering. Linux keeps a socket open while a thread waits in accept() on it, and
        that thread would go on answering: shutdown wakes it (on Windows and macOS a listening
        socket has nothing to shut down; there close, or the listener's next look, ends it)."""
        sock, self._sock = self._sock, None
        if sock is None:
            return
        for end in (lambda: sock.shutdown(socket.SHUT_RDWR), sock.close):
            try:
                end()
            except OSError:
                pass

    # ---- answering -------------------------------------------------------------------------
    def _serve_forever(self) -> None:
        sock = self._sock
        while sock is not None and not self._stopping.is_set() and self._sock is sock:
            try:
                conn, _ = sock.accept()
            except TimeoutError:
                continue  # a look whether to stop
            except OSError:
                return
            if self._sock is not sock:  # closed while it waited
                conn.close()
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        with conn:
            try:
                conn.settimeout(REPLY_S)
                msg = _recv_line(conn)
                _send_line(conn, self._answer(msg))
            except Exception:  # noqa: BLE001 - a broken message gets no answer
                pass

    def _about(self) -> dict:
        try:
            return dict(self.describe() or {})
        except Exception as e:  # noqa: BLE001
            return {"note": f"{type(e).__name__}: {e}"}

    def _answer(self, msg: Any) -> dict:
        if not isinstance(msg, dict) or not secrets.compare_digest(str(msg.get("token", "")).encode(),
                                                                   self.token.encode()):
            return {"type": "refused", "why": "wrong token: read the card again"}
        kind = msg.get("type")
        if kind == "hello":
            sender = msg.get("from") or {}
            common = _common(msg.get("protocol"), self.protocol)
            if common is None:
                why = (f"{self.name} {self.version} speaks handshake {self.protocol[0]}-{self.protocol[1]}, "
                       f"{sender.get('name', 'the other')} {sender.get('version', '?')} speaks "
                       f"{'-'.join(str(v) for v in (msg.get('protocol') or ['?']))}: update the older one")
                self._learn(sender, "incompatible", None, why)
                return {"type": "incompatible", "why": why, "card": self._public()}
            self._learn(sender, "ok", common, None)
            return {"type": "welcome", "protocol": common, "card": self._public(), "about": self._about()}
        if kind == "status":
            return {"type": "status", "card": self._public(), "about": self._about()}
        if kind == "event":
            try:
                ack = dict(self.on_event(str(msg.get("event")), dict(msg.get("data") or {})) or {})
            except Exception as e:  # noqa: BLE001
                ack = {"note": f"{type(e).__name__}: {e}"}
            return {"type": "ack", **ack}
        return {"type": "error", "why": f"unknown message {kind!r}"}

    def _learn(self, sender: dict, state: str, protocol: int | None, note: str | None) -> None:
        """Know the server that greeted this one, from its card in the rendezvous."""
        slot = sender.get("slot")
        if (not isinstance(slot, str) or self.folder is None or Path(slot).name != slot
                or not slot.startswith(f"{self.other}.") or not slot.endswith(".json")):
            return  # a probe (a self-check), which holds no slot
        card = _read_card(self.folder / slot)
        if card is None or card.get("name") != self.other:
            return
        with self._lock:
            self.known[slot] = Peer(slot, card, state, protocol, note)

    def _public(self) -> dict:
        card = dict(self.card or {"name": self.name, "version": self.version, "protocol": list(self.protocol)})
        card.pop("token", None)
        card["slot"] = self.slot
        return card

    # ---- greeting --------------------------------------------------------------------------
    def _greet_at_start(self) -> None:
        self.scan()
        # one started at the same moment may not have had its card yet
        if not self._stopping.wait(2.0):
            self.scan()

    def _live(self, slot: str) -> bool:
        return self.folder is not None and oslock.held(self.folder / slot.replace(".json", ".lock"))

    def prune(self) -> None:
        """Forget the servers that ended (their slot's lock is free)."""
        with self._lock:
            slots = list(self.known)
        gone = [slot for slot in slots if not self._live(slot)]
        if gone:
            with self._lock:
                for slot in gone:
                    self.known.pop(slot, None)

    def scan(self) -> None:
        """Greet the live servers of the other kind not greeted yet, and forget those gone."""
        if self.folder is None:
            return
        self._last_scan = time.monotonic()
        self.prune()
        try:
            slots = sorted(p.name for p in self.folder.glob(f"{self.other}.*.json"))
        except OSError:
            return
        for slot in slots:
            if not self._live(slot):
                continue
            card = _read_card(self.folder / slot)
            if card is None or card.get("name") != self.other:
                continue
            with self._lock:
                known = self.known.get(slot)
                if known is not None and known.card.get("token") == card.get("token") and known.state != "unreachable":
                    continue
            peer = self.greet(slot, card)
            with self._lock:
                self.known[slot] = peer

    def greet(self, slot: str, card: dict) -> Peer:
        hello = {"type": "hello", "token": card.get("token"), "protocol": list(self.protocol),
                 "from": {"name": self.name, "version": self.version, "slot": self.slot}}
        peer = Peer(slot, card)
        try:
            reply = ask(card["port"], hello)
        except (OSError, ValueError) as e:
            peer.state, peer.note = "unreachable", f"{type(e).__name__}: {e}"
            return peer
        kind = reply.get("type")
        if kind == "welcome":
            peer.state, peer.protocol, peer.about = "ok", reply.get("protocol"), reply.get("about") or {}
        elif kind == "incompatible":
            peer.state, peer.note = "incompatible", reply.get("why")
        else:
            peer.state, peer.note = "refused", reply.get("why") or f"answered {kind!r}"
        return peer

    # ---- what this server tells the AI -----------------------------------------------------
    def refresh(self, force: bool = False) -> None:
        """Forget the servers that ended (each time: it is cheap), and look for new ones: each
        time while none is known (a list of an empty folder), else every few seconds at most (a
        new one greets this one, but its greeting may still be on the way)."""
        with self._lock:
            none_known = not self.known
        if force or none_known or time.monotonic() - self._last_scan > RESCAN_S:
            self.scan()
        elif self.folder is not None:
            self.prune()

    def peers(self, force: bool = False) -> list[Peer]:
        """The live servers of the other kind, those of the same AI client first."""
        self.refresh(force)
        with self._lock:
            found = list(self.known.values())
        found.sort(key=lambda p: (self.same_client(p) is not True, p.state != "ok", p.slot))
        return found

    def best(self, force: bool = False) -> Peer | None:
        """The server of the other kind to tell the AI of: the same client's, the one that shook
        hands, first."""
        found = self.peers(force)
        return found[0] if found else None

    def same_client(self, peer: Peer) -> bool | None:
        mine = (self.card or {}).get("client") or {}
        theirs = peer.card.get("client") or {}
        if not mine.get("pid") or not theirs.get("pid"):
            return None
        return mine["pid"] == theirs["pid"]

    def history_note(self, peer: Peer) -> str | None:
        """What the two disagree on about cad-hand's history, if anything."""
        theirs = peer.card.get("history_format")
        if not isinstance(theirs, int) or theirs == revisions.FORMAT:
            return None
        newer, older = (peer.card, self.card or {}) if theirs > revisions.FORMAT else (self.card or {}, peer.card)
        return (f"{newer.get('name')} {newer.get('version')} uses history format "
                f"{max(theirs, revisions.FORMAT)} and {older.get('name')} {older.get('version')} reads up to "
                f"{min(theirs, revisions.FORMAT)}: update {older.get('name')}")

    def summary(self, force: bool = False) -> dict | None:
        """The other server as a tool answer tells it: None when it is not running (each works
        alone, so that is no news)."""
        if self.problem:
            return {"with": self.other, "connected": False, "note": self.problem}
        found = self.peers(force)
        if not found:
            return None
        best = found[0]
        out: dict[str, Any] = {"with": self.other, "connected": best.state == "ok",
                               "version": best.card.get("version"), "handshake": best.state}
        same = self.same_client(best)
        if same is not None:
            out["same_client"] = same
        if best.note:
            out["note"] = best.note
        note = self.history_note(best)
        if note:
            out["history"] = note
        if len(found) > 1:
            out["others_running"] = len(found) - 1
        return out

    def ask_status(self, peer: Peer) -> dict | None:
        try:
            reply = ask(peer.card["port"], {"type": "status", "token": peer.card.get("token")})
        except (OSError, ValueError):
            return None
        return reply.get("about") if reply.get("type") == "status" else None

    def tell(self, event: str, data: dict) -> list[dict]:
        """Send an event to every live server of the other kind that shook hands; each answer
        with the server it came from. Never raises."""
        out = []
        try:
            found = [p for p in self.peers(force=True) if p.state == "ok"]
        except Exception:  # noqa: BLE001
            return out
        for p in found:
            entry: dict[str, Any] = {"version": p.card.get("version"), "pid": p.card.get("pid")}
            same = self.same_client(p)
            if same is not None:
                entry["same_client"] = same
            try:
                reply = ask(p.card["port"], {"type": "event", "token": p.card.get("token"), "event": event,
                                             "data": data})
                if reply.get("type") == "ack":
                    entry |= {k: v for k, v in reply.items() if k != "type"}
                else:
                    entry["note"] = reply.get("why") or f"answered {reply.get('type')!r}"
            except (OSError, ValueError) as e:
                entry["note"] = f"not reached ({type(e).__name__})"
            out.append(entry)
        return out


def probe(name: str, folder: Path | None = None) -> list[dict]:
    """For a self-check: greet the running servers of the other kind without joining (no slot,
    no listener), and say how each answered."""
    me = Peers(name, "check")
    me.folder = Path(folder) if folder else rendezvous()
    out = []
    try:
        slots = sorted(p.name for p in me.folder.glob(f"{me.other}.*.json"))
    except OSError:
        return out
    for slot in slots:
        if not me._live(slot):
            continue
        card = _read_card(me.folder / slot)
        if card is None or card.get("name") != me.other:
            continue
        peer = me.greet(slot, card)
        out.append({"version": card.get("version"), "pid": card.get("pid"), "client": card.get("client"),
                    "handshake": peer.state, "protocol": peer.protocol, "note": peer.note})
    return out


def check_lines(name: str) -> list[tuple[str, str]]:
    """What a self-check of the server `name` says of the other: (label, text) lines, label ok
    or note (the other not running is no failure: each works alone)."""
    other = other_of(name)
    if not enabled():
        return [("note", f"{other}: not looked for (CAD_MCP_PEERS=off)")]
    try:
        found = probe(name)
    except Exception as e:  # noqa: BLE001
        return [("note", f"{other}: could not look in {rendezvous()} ({type(e).__name__}: {e})")]
    if not found:
        return [("note", f"{other}: not running now ({name} works alone; when both run they pair by themselves)")]
    out = []
    for f in found:
        client = (f.get("client") or {}).get("name")
        text = f"{other} {f.get('version')} running (process {f.get('pid')}"
        if client:
            text += f", in {client}"
        text += f"), handshake {f['handshake']}"
        if f.get("protocol"):
            text += f" (version {f['protocol']})"
        if f.get("note"):
            text += f": {f['note']}"
        out.append(("ok" if f["handshake"] == "ok" else "note", text))
    return out
