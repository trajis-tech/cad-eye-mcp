"""cad-eye and cad-hand finding each other (cad_core.peers), in one process with a rendezvous of
the test's own: the handshake both ways, versions that do not match, a wrong token, a slot left
by a server that ended, events and their answers, and switching it off."""

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from cad_core import oslock, peers, revisions


class PeersTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self._tmp.name) / "peers"
        self.started: list[peers.Peers] = []

    def tearDown(self):
        for p in self.started:
            p.stop()
        self._tmp.cleanup()

    def start(self, name: str, **kw) -> peers.Peers:
        p = peers.Peers(name, "2.0.0", folder=self.folder, **kw).start()
        self.started.append(p)
        self.assertIsNone(p.problem)
        return p

    def test_the_later_one_greets_and_both_know_each_other(self):
        eye = self.start("cad-eye", describe=lambda: {"showing": "a.dxf"})
        self.assertEqual(eye.summary(force=True), None)  # cad-eye alone: nothing to tell
        hand = self.start("cad-hand", describe=lambda: {"editing": "a.dxf", "pending_commands": 2})
        out = hand.summary(force=True)
        self.assertEqual((out["with"], out["connected"], out["handshake"], out["version"]),
                         ("cad-eye", True, "ok", "2.0.0"))
        self.assertEqual(hand.peers()[0].protocol, peers.PROTOCOL[1])
        self.assertEqual(hand.peers()[0].about, {"showing": "a.dxf"})  # sent with welcome
        # cad-eye learned of cad-hand from its hello, without looking itself
        self.assertEqual([p.card["name"] for p in eye.known.values()], ["cad-hand"])
        self.assertTrue(eye.summary()["connected"])
        self.assertEqual(eye.ask_status(eye.peers()[0]), {"editing": "a.dxf", "pending_commands": 2})

    def test_cards_name_the_server_and_keep_the_token_out_of_answers(self):
        eye = self.start("cad-eye")
        card = json.loads((self.folder / eye.slot).read_text(encoding="utf-8"))
        self.assertEqual((card["name"], card["pid"], card["history_format"]), ("cad-eye", os.getpid(), revisions.FORMAT))
        self.assertEqual(card["protocol"], list(peers.PROTOCOL))
        self.assertEqual(Path(card["home"]), Path(peers.__file__).resolve().parents[2])
        reply = peers.ask(card["port"], {"type": "status", "token": card["token"]})
        self.assertEqual(reply["type"], "status")
        self.assertNotIn("token", reply["card"])

    def test_a_wrong_token_is_refused(self):
        eye = self.start("cad-eye", on_event=lambda e, d: self.fail("an event got through"))
        port = eye.card["port"]
        for msg in ({"type": "event", "event": "committed", "token": "0" * 32}, {"type": "event"}, ["not", "a", "dict"]):
            self.assertEqual(peers.ask(port, msg)["type"], "refused")

    def test_handshake_versions_that_do_not_meet(self):
        eye = self.start("cad-eye")
        reply = peers.ask(eye.card["port"], {"type": "hello", "token": eye.token, "protocol": [5, 7],
                                             "from": {"name": "cad-hand", "version": "9.0.0", "slot": None}})
        self.assertEqual(reply["type"], "incompatible")
        self.assertIn("cad-hand 9.0.0 speaks 5-7", reply["why"])
        self.assertIn("cad-eye 2.0.0 speaks handshake 1-1", reply["why"])
        self.assertIn("update the older one", reply["why"])
        reply = peers.ask(eye.card["port"], {"type": "hello", "token": eye.token, "protocol": [1, 9], "from": {}})
        self.assertEqual((reply["type"], reply["protocol"]), ("welcome", peers.PROTOCOL[1]))
        # and a newer cad-eye seen from this cad-hand: it says what to update
        with mock.patch.object(peers, "PROTOCOL", (4, 6)):
            newer = self.start("cad-eye")
        hand = self.start("cad-hand")
        states = sorted(p.state for p in hand.peers(force=True))
        self.assertEqual(states, ["incompatible", "ok"])
        self.assertEqual(hand.summary()["handshake"], "ok")  # the one that speaks first
        self.assertEqual(hand.summary()["others_running"], 1)
        bad = next(p for p in hand.peers() if p.state == "incompatible")
        self.assertEqual(bad.slot, newer.slot)
        self.assertIn("update the older one", bad.note)

    def test_a_token_that_is_not_ascii_is_refused_with_an_answer(self):
        eye = self.start("cad-eye")
        self.assertEqual(peers.ask(eye.card["port"], {"type": "status", "token": "é" * 32})["type"], "refused")

    def test_cards_of_another_computer_are_not_read(self):
        # a home folder shared over the network can hold them; their 127.0.0.1 is not this one's
        eye = self.start("cad-eye")
        self.assertEqual(eye.card["host"], peers.HOST)
        card_path = self.folder / eye.slot
        card = json.loads(card_path.read_text(encoding="utf-8"))
        card_path.write_text(json.dumps({**card, "host": peers.HOST + "-elsewhere"}), encoding="utf-8")
        hand = self.start("cad-hand")
        self.assertIsNone(hand.summary(force=True))
        self.assertEqual(peers.probe("cad-hand", self.folder), [])

    def test_the_rendezvous_does_not_depend_on_what_a_client_leaves_out(self):
        # an MCP client passes a server little of its environment (the SDK: HOME, PATH... on
        # Linux and macOS, LOCALAPPDATA... on Windows); a self-check in a terminal has it all
        with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": "/run/user/1000", "XDG_CACHE_HOME": "/elsewhere"}):
            os.environ.pop("CAD_MCP_PEERS", None)
            with mock.patch.object(peers.sys, "platform", "linux"):
                self.assertEqual(peers.rendezvous(), Path.home() / ".cache" / "cad-mcp" / "peers")
            with mock.patch.object(peers.sys, "platform", "darwin"):
                self.assertEqual(peers.rendezvous(), Path.home() / "Library" / "Caches" / "cad-mcp" / "peers")

    def test_a_slot_left_by_a_server_that_ended_is_ignored(self):
        self.folder.mkdir(parents=True)
        (self.folder / "cad-eye.7.lock").write_bytes(b"")  # nobody holds it
        (self.folder / "cad-eye.7.json").write_text(json.dumps(
            {"name": "cad-eye", "version": "1.9", "protocol": [1, 1], "port": 9, "token": "x"}), encoding="utf-8")
        hand = self.start("cad-hand")
        self.assertIsNone(hand.summary(force=True))
        self.assertEqual(peers.probe("cad-hand", self.folder), [])
        # a server that ends frees its slot, and is forgotten at the next look
        eye = self.start("cad-eye")
        self.assertTrue(hand.summary(force=True)["connected"])
        eye.stop()
        self.assertFalse(oslock.held(self.folder / eye.slot.replace(".json", ".lock")))
        self.assertIsNone(hand.summary())
        self.start("cad-eye")
        self.assertTrue(hand.summary(force=True)["connected"])

    def test_one_that_started_later_is_found_before_its_greeting_arrives(self):
        # cad-eye looked as it started, when there was no cad-hand; cad-hand's greeting is still
        # on the way when the AI asks cad-eye something
        with mock.patch.object(peers.Peers, "_greet_at_start", lambda self: None):
            eye = self.start("cad-eye")
            eye.scan()
            self.start("cad-hand")
        self.assertEqual(eye.known, {})
        out = eye.summary()  # a tool answer, which does not force a look
        self.assertEqual((out["with"], out["connected"]), ("cad-hand", True))

    def test_a_free_slot_stays_free_while_several_look_at_it(self):
        # each look takes the lock for a moment: at the same time, one must not see the other's
        # look as a server (a server's own scan at start and the AI's first question, say)
        import threading
        self.folder.mkdir(parents=True)
        free = self.folder / "cad-eye.3.lock"
        free.write_bytes(b"")
        seen: list[bool] = []
        go = threading.Barrier(8)

        def look():
            go.wait()
            seen.extend(oslock.held(free) for _ in range(25))
        threads = [threading.Thread(target=look) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual((len(seen), any(seen)), (200, False))
        # and a slot a server holds is seen as held, also by several at once
        fd = os.open(free, os.O_RDWR)
        try:
            self.assertTrue(oslock.try_lock(fd))
            seen.clear()
            threads = [threading.Thread(target=lambda: seen.append(oslock.held(free))) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(seen, [True] * 4)
        finally:
            oslock.unlock(fd)
            os.close(fd)

    def test_events_reach_every_cad_eye_and_each_answers(self):
        got = []

        def on_event(event, data):
            got.append((event, data))
            return {"showing": data["drawing"] == "a.dxf"}

        self.start("cad-eye", on_event=on_event)
        self.start("cad-eye", on_event=lambda e, d: {"showing": False})
        hand = self.start("cad-hand")
        acks = hand.tell("committed", {"drawing": "a.dxf", "rev": 4})
        self.assertEqual(sorted(a["showing"] for a in acks), [False, True])
        self.assertEqual(got, [("committed", {"drawing": "a.dxf", "rev": 4})])
        self.assertTrue(all(a["pid"] == os.getpid() and a["same_client"] for a in acks))

    def test_an_event_handler_that_fails_does_not_break_the_answer(self):
        self.start("cad-eye", on_event=lambda e, d: 1 / 0)
        hand = self.start("cad-hand")
        (ack,) = hand.tell("committed", {})
        self.assertIn("ZeroDivisionError", ack["note"])

    def test_a_peer_that_does_not_answer_is_noted_not_raised(self):
        eye = self.start("cad-eye")
        hand = self.start("cad-hand")
        self.assertTrue(hand.summary(force=True)["connected"])
        port = eye.card["port"]
        eye._close_listener()  # still holds its slot, but no longer listens
        time.sleep(0.1)
        (ack,) = hand.tell("committed", {"drawing": "a.dxf"})
        self.assertIn("not reached", ack["note"])
        # nothing answers at its port any more (on Linux a thread waiting in accept() kept a
        # closed socket answering)
        with self.assertRaises(OSError):
            peers.ask(port, {"type": "status", "token": eye.token})

    def test_history_formats_that_differ_are_told(self):
        eye = self.start("cad-eye")
        hand = self.start("cad-hand")
        peer = hand.peers(force=True)[0]
        peer.card["history_format"] = revisions.FORMAT + 1
        note = hand.history_note(peer)
        self.assertIn(f"history format {revisions.FORMAT + 1}", note)
        self.assertIn("update cad-hand", note)  # this one reads the older format
        self.assertIsNone(eye.history_note(eye.peers()[0]))

    def test_self_check_lines(self):
        with mock.patch.dict(os.environ, {"CAD_MCP_PEERS": str(self.folder)}):
            (line,) = peers.check_lines("cad-eye")
            self.assertEqual(line[0], "note")
            self.assertIn("cad-hand: not running now", line[1])
            self.start("cad-hand")
            (line,) = peers.check_lines("cad-eye")
            self.assertEqual(line[0], "ok")
            self.assertIn("cad-hand 2.0.0 running", line[1])
            self.assertIn("handshake ok", line[1])
        with mock.patch.dict(os.environ, {"CAD_MCP_PEERS": "off"}):
            self.assertFalse(peers.enabled())
            self.assertIn("CAD_MCP_PEERS=off", peers.check_lines("cad-hand")[0][1])

    def test_a_rendezvous_that_cannot_be_made_leaves_the_server_working_alone(self):
        blocker = Path(self._tmp.name) / "a-file"
        blocker.write_bytes(b"")
        p = peers.Peers("cad-eye", "2.0.0", folder=blocker / "peers").start()
        self.assertIn("each still works alone", p.problem)
        self.assertFalse(p.summary()["connected"])
        self.assertEqual(p.tell("committed", {}), [])
        p.stop()

    def test_the_client_a_server_runs_in(self):
        chain = peers.ancestry()
        self.assertEqual(chain[0][0], os.getpid())
        self.assertGreater(len(chain), 1)
        client = peers.client_process()
        self.assertIsNotNone(client)
        self.assertNotIn(client["name"].lower().removesuffix(".exe"), peers.LAUNCHERS)
        self.assertIn(client["pid"], [pid for pid, _ in chain[1:]])

    def test_same_file(self):
        a = Path(self._tmp.name) / "Plan.dxf"
        self.assertTrue(peers.same_file(a, Path(self._tmp.name) / "sub" / ".." / "Plan.dxf"))
        self.assertFalse(peers.same_file(a, a.with_name("other.dxf")))
        self.assertFalse(peers.same_file(None, a))


class RevisionsTest(unittest.TestCase):
    """The history reader cad-eye has without cad-hand."""

    def test_a_history_from_a_newer_cad_hand_is_refused_with_what_to_do(self):
        with tempfile.TemporaryDirectory() as tmp:
            drawing = Path(tmp) / "plan.dxf"
            hist = revisions.of(drawing.with_suffix(".dwg"))
            self.assertEqual(hist.drawing, drawing.resolve())
            hist.folder.mkdir(parents=True)
            hist.log.write_text(json.dumps({"format": revisions.FORMAT + 1, "rev": 0}) + "\n", encoding="utf-8")
            with self.assertRaises(revisions.HistoryError) as e:
                hist.revisions()
            self.assertIn("written by a newer cad-hand", str(e.exception))

    def test_a_revision_names_a_file_of_its_folder_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            hist = revisions.of(Path(tmp) / "plan.dxf")
            hist.folder.mkdir(parents=True)
            (Path(tmp) / "secret.txt").write_text("x", encoding="utf-8")
            hist.log.write_text(json.dumps({"format": 1, "rev": 0, "file": "../../secret.txt", "sha256": "x"}) + "\n",
                                encoding="utf-8")
            with self.assertRaises(revisions.HistoryError) as e:
                hist.read(0)
            self.assertIn("names no file of its history folder", str(e.exception))


if __name__ == "__main__":
    unittest.main()
