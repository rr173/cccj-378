"""Tests for the engine, the composition drafts, undo and the HTTP service.

Run with:  python3 -m unittest discover -s tests -v
"""

import json
import sys
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from otscore import (  # noqa: E402
    AnchorError,
    CompositionConflict,
    CompositionManager,
    Engine,
    EngineError,
    NoCompositionError,
    Server,
    StaleCompositionVersion,
    StaleVersionError,
    UndoUnavailableError,
    ValidationError,
)
from otscore.errors import ConflictError  # noqa: E402


def engine(text=""):
    return Engine(text)


class EngineBasics(unittest.TestCase):
    def test_codepoints_not_utf16(self):
        e = engine("a")
        # An emoji is one code point but two UTF-16 units; indices must count
        # one.
        e.apply(client_id="x", kind="insert", text="\U0001F600", index=1,
                op_id="x1", origin="local")
        self.assertEqual(e.length, 2)
        e.apply(client_id="x", kind="insert", text="b", index=2, op_id="x2",
                origin="local")
        self.assertEqual(e.text, "a\U0001F600b")

    def test_combining_and_astral_codepoints_are_single_units(self):
        e = engine("é")  # e + combining acute
        self.assertEqual(e.length, 2)
        e.apply(client_id="x", kind="insert", text="\U0001F1E8\U0001F1F3", index=2,
                op_id="x1", origin="local")  # regional indicators
        self.assertEqual(e.length, 4)

    def test_lone_surrogate_rejected(self):
        e = engine("ab")
        with self.assertRaises(ValidationError):
            e.apply(client_id="x", kind="insert", text="\ud800", index=0,
                    op_id="x1", origin="local")
        self.assertEqual(e.text, "ab")

    def test_duplicate_op_id_rejected(self):
        e = engine("ab")
        e.apply(client_id="x", kind="insert", text="Q", index=0, op_id="dup",
                origin="local")
        with self.assertRaises(ConflictError):
            e.apply(client_id="y", kind="insert", text="R", index=0, op_id="dup",
                    origin="remote")

    def test_strict_version(self):
        e = engine("ab")
        with self.assertRaises(StaleVersionError):
            e.apply(client_id="x", kind="insert", text="Q", index=0, op_id="q",
                    origin="local", strict_version=3)
        e.apply(client_id="x", kind="insert", text="Q", index=0, op_id="q",
                origin="local", strict_version=0)
        self.assertEqual(e.text, "Qab")

    def test_anchor_deleted_is_anchor_error(self):
        e = engine("abc")
        e.apply(client_id="x", kind="delete", target_ids=["init:1"], op_id="d1",
                origin="local")
        with self.assertRaises(AnchorError):
            e.apply(client_id="y", kind="insert", text="Q", index=0,
                    left="init:1", right="init:2", op_id="i1", origin="local")

    def test_delete_text_mismatch_is_conflict(self):
        e = engine("abc")
        with self.assertRaises(ConflictError):
            e.apply(client_id="x", kind="delete", target_ids=["init:0"],
                    expect_text="z", op_id="d1", origin="local")
        self.assertEqual(e.text, "abc")


class AnchoredConcurrency(unittest.TestCase):
    def test_affinity_left(self):
        e = engine("ab")
        e.apply(client_id="a", kind="insert", text="A", left="init:0",
                right="init:1", affinity="left", op_id="a1", origin="local")
        e.apply(client_id="b", kind="insert", text="B", left="init:0",
                right="init:1", affinity="right", op_id="b1", origin="local")
        self.assertEqual(e.text, "aABb")

    def test_affinity_right(self):
        e = engine("ab")
        e.apply(client_id="a", kind="insert", text="A", left="init:0",
                right="init:1", affinity="left", op_id="a1", origin="local")
        e.apply(client_id="b", kind="insert", text="B", left="init:0",
                right="init:1", affinity="right", op_id="b1", origin="local")
        self.assertEqual(e.text, "aABb")
        # order of arrival must not matter for the final arrangement
        f = engine("ab")
        f.apply(client_id="b", kind="insert", text="B", left="init:0",
                right="init:1", affinity="right", op_id="b1", origin="local")
        f.apply(client_id="a", kind="insert", text="A", left="init:0",
                right="init:1", affinity="left", op_id="a1", origin="local")
        self.assertEqual(f.text, "aABb")

    def test_replicas_converge(self):
        e = engine("hello world")
        ops = [
            dict(client_id="a", kind="insert", text="AA", index=5, left="init:4",
                 right="init:5", affinity="left", op_id="a1"),
            dict(client_id="b", kind="insert", text="BB", index=5, left="init:4",
                 right="init:5", affinity="right", op_id="b1"),
            dict(client_id="c", kind="delete", target_ids=["init:0", "init:1"],
                 op_id="c1"),
            dict(client_id="d", kind="replace", target_ids=["init:10"], text="!",
                 op_id="d1"),
        ]
        for op in ops:
            e.apply(origin="local", **op)
        replica = engine("hello world")
        for record in e.visible_ops():
            replica.apply_remote(record)
        self.assertEqual(replica.text, e.text)
        self.assertEqual(replica.version, e.version)

    def test_selection_changed_by_remote_insert(self):
        e = engine("abcdefgh")
        # anchors init:0 and init:5 enclose 4 characters initially
        e.apply(client_id="b", kind="insert", text="X", index=3, op_id="b1",
                origin="local")
        with self.assertRaises(ConflictError):
            e.apply(client_id="a", kind="delete", left="init:0", right="init:5",
                    count=4, op_id="d1", origin="local")
        # the unchanged text still deletes fine
        e.apply(client_id="a", kind="delete", left="init:0", right="init:5",
                count=5, op_id="d2", origin="local")
        self.assertEqual(e.text, "afgh")


class Undo(unittest.TestCase):
    def test_undo_insert_reverts_only_own_text(self):
        e = engine("hello")
        e.apply(client_id="a", kind="insert", text="XY", index=0, op_id="a1",
                origin="local")  # XYhello
        e.apply(client_id="b", kind="insert", text="ZZ", index=2, op_id="b1",
                origin="local")  # XYZhello
        self.assertEqual(e.text, "XYZZhello")
        e.undo("a")
        self.assertEqual(e.text, "ZZhello")  # b's later text survives

    def test_undo_refuses_when_remote_insert_inside(self):
        e = engine("hello")
        e.apply(client_id="a", kind="insert", text="XYZ", index=5, op_id="a1",
                origin="local")
        e.apply(client_id="b", kind="insert", text="!", index=6, op_id="b1",
                origin="local")
        with self.assertRaises(UndoUnavailableError) as ctx:
            e.undo("a")
        self.assertEqual(ctx.exception.details["reason"], "blocked_by_other_insert")
        self.assertEqual(e.text, "helloX!YZ")
        # nothing changed and the entry is discarded
        self.assertEqual(e.undo_stack("a"), [])
        with self.assertRaises(UndoUnavailableError) as ctx:
            e.undo("a")
        self.assertEqual(ctx.exception.details["reason"], "nothing_to_undo")

    def test_undo_refuses_when_own_text_deleted(self):
        e = engine("hello")
        e.apply(client_id="a", kind="insert", text="XY", index=0, op_id="a1",
                origin="local")
        e.apply(client_id="b", kind="delete", target_ids=["1:0"], op_id="b1",
                origin="local")
        with self.assertRaises(UndoUnavailableError) as ctx:
            e.undo("a")
        self.assertEqual(ctx.exception.details["reason"], "text_deleted_remotely")
        self.assertEqual(e.text, "Yhello")

    def test_undo_delete_restores_in_place(self):
        e = engine("abcdef")
        e.apply(client_id="a", kind="delete", target_ids=["init:2", "init:3"],
                op_id="a1", origin="local")  # abef
        e.apply(client_id="b", kind="insert", text="Z", index=4, op_id="b1",
                origin="local")  # abefZ
        e.undo("a")
        self.assertEqual(e.text, "abcdefZ")

    def test_undo_delete_refused_when_place_filled(self):
        e = engine("abcd")
        e.apply(client_id="a", kind="delete", target_ids=["init:1", "init:2"],
                op_id="a1", origin="local")  # ad
        e.apply(client_id="b", kind="insert", text="Q", index=1, op_id="b1",
                origin="local")  # aQd
        with self.assertRaises(UndoUnavailableError) as ctx:
            e.undo("a")
        self.assertEqual(ctx.exception.details["reason"], "blocked_by_other_insert")
        self.assertEqual(e.text, "aQd")

    def test_undo_only_own_and_only_most_recent(self):
        e = engine("abc")
        e.apply(client_id="a", kind="insert", text="1", index=0, op_id="a1",
                origin="local")
        e.apply(client_id="a", kind="insert", text="2", index=0, op_id="a2",
                origin="local")
        e.apply(client_id="b", kind="insert", text="B", index=0, op_id="b1",
                origin="local")
        stack = e.undo_stack("a")
        self.assertEqual([x["target_op_id"] for x in stack], ["a1", "a2"])
        with self.assertRaises(UndoUnavailableError):
            e.undo("a", entry_id=stack[0]["entry_id"])  # not the most recent
        e.undo("a")
        self.assertEqual(e.text, "B1abc")
        e.undo("a")
        self.assertEqual(e.text, "Babc")
        with self.assertRaises(UndoUnavailableError):
            e.undo("a")

    def test_undo_replace(self):
        e = engine("hello world")
        e.apply(client_id="a", kind="replace",
                target_ids=["init:6", "init:7", "init:8", "init:9", "init:10"],
                text="there", op_id="a1", origin="local")
        self.assertEqual(e.text, "hello there")
        e.undo("a")
        self.assertEqual(e.text, "hello world")

    def test_undo_restore_keeps_identity_for_later_undo(self):
        # A types "Q"; B deletes it; A undoes B? no -- A cannot undo B.
        # Instead: A types Q, A undoes (removed), A re-does by typing Q again,
        # then undoes again.  The point is that restoring revived chars keeps
        # working with stable ids.
        e = engine("ab")
        e.apply(client_id="a", kind="insert", text="Q", index=1, op_id="a1",
                origin="local")
        e.apply(client_id="a", kind="delete", target_ids=["1:0"], op_id="a2",
                origin="local")
        e.undo("a")  # restores Q
        self.assertEqual(e.text, "aQb")
        self.assertTrue(e.is_live("1:0"))
        e.undo("a")  # undoes the original insert of Q
        self.assertEqual(e.text, "ab")


class Composition(unittest.TestCase):
    def test_draft_is_private(self):
        e = engine("hello world")
        cm = CompositionManager(e)
        cm.begin("a", index=5, text="draft")
        self.assertEqual(e.text, "hello world")
        self.assertEqual(e.visible_ops(), [])
        presence = cm.active()
        self.assertEqual(presence[0]["client_id"], "a")
        self.assertNotIn("text", presence[0])
        self.assertEqual(e.undo_stack("a"), [])

    def test_other_device_commits_while_draft_open(self):
        e = engine("hello")
        cm = CompositionManager(e)
        comp = cm.begin("a", index=5, text="A")
        self.assertEqual(comp.state, "composing")
        e.apply(client_id="b", kind="insert", text=" there", index=5,
                left="init:4", affinity="right", op_id="b1", origin="local")
        comp = cm.get("a")
        self.assertEqual(comp.state, "composing")
        self.assertEqual(comp.doc_version, 1)
        result = cm.commit("a")
        self.assertEqual(e.text, "hello thereA")
        self.assertEqual(result["result"]["op"]["kind"], "insert")

    def test_affinity_left_draft_sticks_before_remote_text(self):
        e = engine("ab")
        cm = CompositionManager(e)
        cm.begin("a", index=1, text="X", affinity="left")
        e.apply(client_id="b", kind="insert", text="Y", index=1, op_id="b1",
                origin="local")
        cm.commit("a")
        self.assertEqual(e.text, "aXYb")

    def test_affinity_right_draft_follows_remote_text(self):
        e = engine("ab")
        cm = CompositionManager(e)
        cm.begin("a", index=1, text="X", affinity="right")
        e.apply(client_id="b", kind="insert", text="Y", index=1, op_id="b1",
                origin="local")
        cm.commit("a")
        self.assertEqual(e.text, "aYXb")

    def test_anchor_deleted_keeps_draft_and_blocks_commit(self):
        e = engine("abc")
        cm = CompositionManager(e)
        cm.begin("a", index=2, text="Q")  # between b and c
        e.apply(client_id="b", kind="delete", target_ids=["init:1"], op_id="b1",
                origin="local")
        comp = cm.get("a")
        self.assertEqual(comp.state, "conflicted")
        self.assertEqual(comp.conflict.code, "anchor_deleted")
        with self.assertRaises(CompositionConflict) as ctx:
            cm.commit("a")
        self.assertTrue(ctx.exception.details["draft_retained"])
        self.assertEqual(cm.get("a").text, "Q")  # draft retained
        self.assertEqual(e.text, "ac")  # nothing written

    def test_remote_insert_in_selection_blocks_commit(self):
        e = engine("hello world")
        cm = CompositionManager(e)
        cm.begin("a", start=6, end=11, text="earth")
        e.apply(client_id="b", kind="insert", text="Z", index=8, op_id="b1",
                origin="local")
        with self.assertRaises(CompositionConflict) as ctx:
            cm.commit("a")
        self.assertTrue(ctx.exception.details["draft_retained"])
        self.assertEqual(cm.get("a").state, "conflicted")
        self.assertEqual(e.text, "hello woZrld")

    def test_remote_delete_in_selection_blocks_commit(self):
        e = engine("hello world")
        cm = CompositionManager(e)
        cm.begin("a", start=6, end=11, text="earth")
        e.apply(client_id="b", kind="delete", target_ids=["init:6"], op_id="b1",
                origin="local")
        with self.assertRaises(CompositionConflict):
            cm.commit("a")
        self.assertEqual(e.text, "hello orld")

    def test_relocate_then_commit(self):
        e = engine("hello world")
        cm = CompositionManager(e)
        cm.begin("a", start=6, end=11, text="earth")
        e.apply(client_id="b", kind="insert", text="Z", index=8, op_id="b1",
                origin="local")
        cm.get("a")
        cm.relocate("a", start=6, end=12)  # select "woZrld" now
        result = cm.commit("a")
        self.assertEqual(result["result"]["op"]["kind"], "replace")
        self.assertEqual(e.text, "hello earth")

    def test_draft_reopen_after_disconnect(self):
        e = engine("hello")
        cm = CompositionManager(e)
        cm.begin("a", index=5, text="draft")
        e.apply(client_id="b", kind="insert", text="!", index=0, op_id="b1",
                origin="local")
        comp = cm.reopen("a")
        self.assertEqual(comp.text, "draft")
        self.assertEqual(comp.doc_version, 1)
        cm.commit("a")
        self.assertEqual(e.text, "!hellodraft")

    def test_update_with_stale_version(self):
        e = engine("x")
        cm = CompositionManager(e)
        cm.begin("a", index=1)
        cm.update("a", "a", version=1)
        with self.assertRaises(StaleCompositionVersion):
            cm.update("a", "b", version=1)

    def test_no_double_composition(self):
        e = engine("x")
        cm = CompositionManager(e)
        cm.begin("a", index=1)
        with self.assertRaises(EngineError):
            cm.begin("a", index=1)

    def test_commit_does_not_enter_undo_until_confirmed_but_does_after(self):
        e = engine("x")
        cm = CompositionManager(e)
        cm.begin("a", index=1, text="Y")
        self.assertEqual(e.undo_stack("a"), [])
        cm.commit("a")
        self.assertEqual(len(e.undo_stack("a")), 1)
        e.undo("a")
        self.assertEqual(e.text, "x")


class PrivacyAndHistory(unittest.TestCase):
    def test_draft_not_in_ops_or_undo(self):
        e = engine("hello")
        cm = CompositionManager(e)
        cm.begin("a", index=5, text="drafting")
        self.assertEqual(e.ops_since(0), [])
        self.assertEqual(e.visible_ops(), [])
        self.assertEqual(e.undo_stack("a"), [])
        self.assertEqual(e.text, "hello")
        self.assertFalse(cm.active()[0].get("text"))

    def test_cancelled_draft_leaves_no_trace(self):
        e = engine("hello")
        cm = CompositionManager(e)
        cm.begin("a", index=5, text="drafting")
        cm.cancel("a")
        self.assertEqual(e.ops_since(0), [])
        self.assertEqual(e.version, 0)
        with self.assertRaises(NoCompositionError):
            cm.get("a")

    def test_committed_draft_is_ordinary_history(self):
        e = engine("hello")
        cm = CompositionManager(e)
        cm.begin("a", index=5, text="!!")
        cm.commit("a")
        ops = e.ops_since(0)
        self.assertEqual(len(ops), 1)
        self.assertEqual(ops[0]["kind"], "insert")
        self.assertEqual(e.text, "hello!!")

    def test_draft_survives_other_commits_and_reopens(self):
        e = engine("abc")
        cm = CompositionManager(e)
        cm.begin("a", index=1, text="D")
        e.apply(client_id="b", kind="insert", text="12", index=1, left="init:0",
                right="init:1", affinity="right", op_id="b1", origin="local")
        # simulated disconnect: manager forgets nothing, device comes back
        comp = cm.reopen("a")
        self.assertEqual(comp.text, "D")
        cm.commit("a")
        self.assertIn("D", e.text)
        self.assertEqual(e.text, "a12Dbc")


class HttpService(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = Server(text="hello world").start()
        cls.base = cls.server.base_url
        cls.version = 0  # this server is shared by the whole class

    @classmethod
    def tearDownClass(cls):
        cls.server.stop()

    def call(self, method, path, payload=None):
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def test_health_and_doc(self):
        status, body = self.call("GET", "/health")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])

    def test_edit_undo_cycle(self):
        _, doc = self.call("GET", "/doc")
        status, body = self.call("POST", "/edit", {
            "client_id": "http-a", "kind": "insert", "text": "!!",
            "index": 0, "op_id": "http-a1", "base_version": doc["version"],
        })
        self.assertEqual(status, 200, body)
        self.assertEqual(body["text"], "!!" + doc["text"])
        status, body = self.call("POST", "/undo", {"client_id": "http-a"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["text"], doc["text"])

    def test_conflict_returns_409_and_draft_is_kept(self):
        status, body = self.call("POST", "/compositions/http-b/begin", {
            "start": 0, "end": 5, "text": "HELLO",
        })
        self.assertEqual(status, 200, body)
        status, _ = self.call("POST", "/edit", {
            "client_id": "http-c", "kind": "insert", "text": "Z",
            "index": 2, "op_id": "http-c1", "strict": False,
        })
        self.assertEqual(status, 200)
        status, body = self.call("POST", "/compositions/http-b/commit", {})
        self.assertEqual(status, 409, body)
        self.assertEqual(body["error"]["code"], "composition_conflict")
        status, body = self.call("GET", "/compositions/http-b")
        self.assertEqual(status, 200)
        self.assertEqual(body["state"], "conflicted")
        self.assertEqual(body["text"], "HELLO")
        # clean up
        self.call("POST", "/compositions/http-b/cancel", {})

    def test_unknown_route_404(self):
        status, body = self.call("GET", "/nope")
        self.assertEqual(status, 404)
        self.assertEqual(body["error"]["code"], "not_found")

    def test_bad_json_400(self):
        req = urllib.request.Request(self.base + "/edit", data=b"{nope",
                                     method="POST")
        try:
            urllib.request.urlopen(req)
            self.fail("expected error")
        except urllib.error.HTTPError as exc:
            self.assertEqual(exc.code, 400)


if __name__ == "__main__":
    unittest.main()
