"""Tests for named scores, shared segments, references, undo and persistence.

Run with:  python3 -m unittest discover -s tests -v
"""

import json
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from otscore import (  # noqa: E402
    CompositionConflict,
    Server,
    SharedService,
)
from otscore.document import Engine  # noqa: E402
from otscore.errors import (  # noqa: E402
    NameConflict,
    NotFoundError,
    ReferenceConflict,
    StaleVersionError,
    UndoUnavailableError,
    ValidationError,
)
from otscore.persistence import export_state, import_state  # noqa: E402


def make_service():
    svc = SharedService()
    svc.create_segment("seg", "ABC")
    svc.create_score("s1", "xy")
    svc.create_score("s2", "mn")
    return svc


def ref_chars(snapshot, ref_id):
    return [c for c in snapshot["chars"] if c["ref_id"] == ref_id]


def local_chars(snapshot):
    return [c for c in snapshot["chars"] if c["ref_id"] is None]


class SharedBasics(unittest.TestCase):
    def test_segment_must_be_nonempty_and_named(self):
        svc = SharedService()
        with self.assertRaises(ValidationError):
            svc.create_segment("bad seg", "ABC")
        with self.assertRaises(ValidationError):
            svc.create_segment("empty", "")
        svc.create_segment("seg", "ABC")
        with self.assertRaises(NameConflict):
            svc.create_segment("seg", "DE")

    def test_bind_inserts_reference_at_position_and_requires_base(self):
        svc = make_service()
        with self.assertRaises(ValidationError):
            svc.bind("s1", segment_id="seg", index=1)
        out = svc.bind("s1", segment_id="seg", index=1, base_version=0)
        self.assertEqual(out["score"]["text"], "xABCy")
        self.assertEqual(out["record"]["kind"], "bind")
        with self.assertRaises(StaleVersionError):
            svc.bind("s1", segment_id="seg", index=0, base_version=0)

    def test_unknown_resources_404_at_service_level(self):
        svc = make_service()
        with self.assertRaises(NotFoundError):
            svc.get_score("nope")
        with self.assertRaises(NotFoundError):
            svc.bind("s1", segment_id="ghost", index=0, base_version=0)

    def test_same_segment_referenced_many_times_including_twice_in_one_score(self):
        svc = make_service()
        r1 = svc.bind("s1", segment_id="seg", index=1, base_version=0)["ref_id"]
        v = svc.get_score("s1").version
        r2 = svc.bind("s1", segment_id="seg", index=0, base_version=v)["ref_id"]
        v = svc.get_score("s2").version
        r3 = svc.bind("s2", segment_id="seg", index=2, base_version=v)["ref_id"]
        self.assertNotEqual(r1, r2)
        snap = svc.score_snapshot("s1")
        self.assertEqual(snap["text"], "ABCxABCy")
        self.assertEqual({r["ref_id"] for r in snap["references"]}, {r1, r2})
        self.assertEqual(svc.score_snapshot("s2")["text"], "mnABC")
        # every rendered char carries a qualified, stable id
        ids = [c["id"] for c in snap["chars"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertTrue(all(cid.startswith(f"{r1}/") or cid.startswith(f"{r2}/")
                            for cid in ids if "/" in cid))


class SharedEdits(unittest.TestCase):
    def setUp(self):
        self.svc = make_service()
        self.r1 = self.svc.bind("s1", segment_id="seg", index=1,
                                base_version=0)["ref_id"]
        v = self.svc.get_score("s2").version
        self.r2 = self.svc.bind("s2", segment_id="seg", index=2,
                                base_version=v)["ref_id"]

    def test_edit_through_one_reference_updates_every_connected_place(self):
        snap = svc_snap(self.svc, "s1")
        chars = ref_chars(snap, self.r1)
        v = self.svc.get_score("s1").version
        out = self.svc.edit_score(
            "s1", client_id="a", kind="insert", text="Z",
            left=chars[0]["id"], right=chars[1]["id"], base_version=v)
        self.assertEqual(out["scope"], "segment")
        self.assertEqual(self.svc.segment_snapshot("seg")["text"], "AZBC")
        self.assertEqual(self.svc.score_snapshot("s1")["text"], "xAZBCy")
        self.assertEqual(self.svc.score_snapshot("s2")["text"], "mnAZBC")
        # unchanged characters keep their identity everywhere
        for score_id, ref in (("s1", self.r1), ("s2", self.r2)):
            view = {c["id"]: c["ch"]
                    for c in self.svc.score_snapshot(score_id)["chars"]}
            for seg_cid in ("init:0", "init:1", "init:2"):
                self.assertEqual(view[f"{ref}/{seg_cid}"],
                                 {"init:0": "A", "init:1": "B",
                                  "init:2": "C"}[seg_cid])

    def test_direct_segment_edit_also_propagates(self):
        v = self.svc.get_segment("seg").version
        self.svc.edit_segment("seg", client_id="a", kind="insert", text="Q",
                              index=3, base_version=v)
        self.assertEqual(self.svc.score_snapshot("s1")["text"], "xABCQy")
        self.assertEqual(self.svc.score_snapshot("s2")["text"], "mnABCQ")

    def test_boundary_insert_is_local_even_next_to_a_reference(self):
        snap = svc_snap(self.svc, "s1")  # x A B C y
        v = self.svc.get_score("s1").version
        out = self.svc.edit_score(
            "s1", client_id="a", kind="insert", text="L",
            left=snap["chars"][0]["id"], right=snap["chars"][1]["id"],
            base_version=v)
        self.assertEqual(out["scope"], "local")
        self.assertEqual(self.svc.score_snapshot("s1")["text"], "xLABCy")
        self.assertEqual(self.svc.score_snapshot("s2")["text"], "mnABC")
        # inserting at the trailing boundary is local too
        snap = svc_snap(self.svc, "s1")
        v = self.svc.get_score("s1").version
        out = self.svc.edit_score(
            "s1", client_id="a", kind="insert", text="R",
            left=snap["chars"][-2]["id"], right=snap["chars"][-1]["id"],
            base_version=v)
        self.assertEqual(out["scope"], "local")

    def test_pure_local_text_edit_stays_in_the_score(self):
        snap = svc_snap(self.svc, "s1")
        x = local_chars(snap)[0]
        v = self.svc.get_score("s1").version
        out = self.svc.edit_score(
            "s1", client_id="a", kind="replace", text="X",
            target_ids=[x["id"]], count=1, base_version=v)
        self.assertEqual(out["scope"], "local")
        self.assertEqual(self.svc.score_snapshot("s1")["text"], "XABCy")
        self.assertEqual(self.svc.score_snapshot("s2")["text"], "mnABC")

    def test_internal_delete_and_replace_are_segment_edits(self):
        snap = svc_snap(self.svc, "s1")
        chars = ref_chars(snap, self.r1)
        v = self.svc.get_score("s1").version
        self.svc.edit_score(
            "s1", client_id="a", kind="delete",
            target_ids=[chars[1]["id"]], count=1, base_version=v)
        self.assertEqual(self.svc.segment_snapshot("seg")["text"], "AC")
        self.assertEqual(self.svc.score_snapshot("s2")["text"], "mnAC")
        snap = svc_snap(self.svc, "s1")
        chars = ref_chars(snap, self.r1)
        v = self.svc.get_score("s1").version
        self.svc.edit_score(
            "s1", client_id="a", kind="replace", text="XY",
            target_ids=[chars[0]["id"]], count=1, base_version=v)
        self.assertEqual(self.svc.segment_snapshot("seg")["text"], "XYC")
        self.assertEqual(self.svc.score_snapshot("s1")["text"], "xXYCy")
        self.assertEqual(self.svc.score_snapshot("s2")["text"], "mnXYC")

    def test_crossing_and_multireference_edits_are_rejected(self):
        snap = svc_snap(self.svc, "s1")  # x A B C y
        v = self.svc.get_score("s1").version
        with self.assertRaises(ReferenceConflict):
            self.svc.edit_score(
                "s1", client_id="a", kind="delete",
                target_ids=[snap["chars"][0]["id"], snap["chars"][1]["id"]],
                count=2, base_version=v)
        # bind a second reference adjacent to the first, then select across
        v = self.svc.get_score("s1").version
        r2 = self.svc.bind("s1", segment_id="seg", index=4,
                           base_version=v)["ref_id"]
        snap = svc_snap(self.svc, "s1")  # x A B C A B C y
        v = self.svc.get_score("s1").version
        last_of_first = ref_chars(snap, self.r1)[-1]["id"]
        first_of_second = ref_chars(snap, r2)[0]["id"]
        with self.assertRaises(ReferenceConflict):
            self.svc.edit_score(
                "s1", client_id="a", kind="replace", text="Z",
                target_ids=[last_of_first, first_of_second],
                count=2, base_version=v)

    def test_edits_that_would_empty_a_segment_are_rejected(self):
        snap = svc_snap(self.svc, "s1")
        ids = [c["id"] for c in ref_chars(snap, self.r1)]
        v = self.svc.get_score("s1").version
        with self.assertRaises(ReferenceConflict) as ctx:
            self.svc.edit_score("s1", client_id="a", kind="delete",
                                target_ids=ids, count=3, base_version=v)
        self.assertEqual(ctx.exception.details["reason"],
                         "segment_would_be_empty")
        # a non-empty full replacement is allowed
        v = self.svc.get_score("s1").version
        self.svc.edit_score("s1", client_id="a", kind="replace", text="ZZZ",
                            target_ids=ids, count=3, base_version=v)
        self.assertEqual(self.svc.segment_snapshot("seg")["text"], "ZZZ")
        # direct segment edits have the same guard
        with self.assertRaises(ReferenceConflict):
            self.svc.edit_segment(
                "seg", client_id="a", kind="delete",
                target_ids=[c["id"] for c in self.svc.segment_snapshot("seg")["chars"]],
                count=3, base_version=self.svc.get_segment("seg").version)

    def test_failed_shared_revision_changes_nothing_anywhere(self):
        before_seg = self.svc.segment_snapshot("seg")
        before_s1 = self.svc.score_snapshot("s1")
        before_s2 = self.svc.score_snapshot("s2")
        snap = svc_snap(self.svc, "s1")
        ids = [c["id"] for c in ref_chars(snap, self.r1)]
        v = self.svc.get_score("s1").version
        with self.assertRaises(ReferenceConflict):
            self.svc.edit_score("s1", client_id="a", kind="delete",
                                target_ids=ids, count=3, base_version=v)
        self.assertEqual(self.svc.segment_snapshot("seg"), before_seg)
        self.assertEqual(self.svc.score_snapshot("s1"), before_s1)
        self.assertEqual(self.svc.score_snapshot("s2"), before_s2)


class UnbindAndUndo(unittest.TestCase):
    def setUp(self):
        self.svc = make_service()
        self.r1 = self.svc.bind("s1", segment_id="seg", index=1,
                                base_version=0)["ref_id"]
        v = self.svc.get_score("s2").version
        self.r2 = self.svc.bind("s2", segment_id="seg", index=2,
                                base_version=v)["ref_id"]

    def test_unbind_keeps_text_and_character_identities_then_edits_are_local(self):
        before = {c["id"]: c["ch"]
                  for c in ref_chars(self.svc.score_snapshot("s1"), self.r1)}
        v = self.svc.get_score("s1").version
        self.svc.unbind("s1", self.r1, base_version=v)
        snap = self.svc.score_snapshot("s1")
        self.assertEqual(snap["text"], "xABCy")
        self.assertEqual({c["id"]: c["ch"] for c in snap["chars"]
                          if c["id"] in before}, before)
        self.assertTrue(all(c["ref_id"] is None for c in snap["chars"]))
        # the detached text is now ordinary local text
        first = snap["chars"][1]["id"]
        v = self.svc.get_score("s1").version
        out = self.svc.edit_score("s1", client_id="a", kind="replace",
                                  text="Q", target_ids=[first], count=1,
                                  base_version=v)
        self.assertEqual(out["scope"], "local")
        self.assertEqual(self.svc.score_snapshot("s1")["text"], "xQBCy")
        # s2 and the segment are untouched by the local edit
        self.assertEqual(self.svc.score_snapshot("s2")["text"], "mnABC")
        self.assertEqual(self.svc.segment_snapshot("seg")["text"], "ABC")

    def test_shared_undo_after_unbind_moves_connected_places_only(self):
        # author a revises the segment through s1
        snap = svc_snap(self.svc, "s1")
        chars = ref_chars(snap, self.r1)
        v = self.svc.get_score("s1").version
        self.svc.edit_score("s1", client_id="a", kind="insert", text="Z",
                            left=chars[0]["id"], right=chars[1]["id"],
                            base_version=v)
        self.assertEqual(self.svc.score_snapshot("s1")["text"], "xAZBCy")
        self.assertEqual(self.svc.score_snapshot("s2")["text"], "mnAZBC")
        # unbind s1's reference: its copy freezes at the current text
        frozen = self.svc.score_snapshot("s1")["text"]
        v = self.svc.get_score("s1").version
        self.svc.unbind("s1", self.r1, base_version=v)
        # author a undoes the shared revision on the segment
        out = self.svc.undo_segment(
            "seg", "a", base_version=self.svc.get_segment("seg").version)
        self.assertEqual(out["result"]["op"]["undo_of"] is not None, True)
        self.assertEqual(self.svc.segment_snapshot("seg")["text"], "ABC")
        self.assertEqual(self.svc.score_snapshot("s2")["text"], "mnABC")
        self.assertEqual(self.svc.score_snapshot("s1")["text"], frozen)

    def test_undo_restores_original_character_identities(self):
        snap = svc_snap(self.svc, "s1")
        target = ref_chars(snap, self.r1)[1]
        v = self.svc.get_score("s1").version
        self.svc.edit_score("s1", client_id="a", kind="delete",
                            target_ids=[target["id"]], count=1, base_version=v)
        self.assertFalse(
            self.svc.get_segment("seg").is_live(target["segment_cid"]
                                                if "segment_cid" in target
                                                else target["id"].split("/", 1)[1]))
        self.svc.undo_segment(
            "seg", "a", base_version=self.svc.get_segment("seg").version)
        seg_cid = target["id"].split("/", 1)[1]
        self.assertTrue(self.svc.get_segment("seg").is_live(seg_cid))
        # the revived character reappears under the same qualified id
        ids = [c["id"] for c in self.svc.score_snapshot("s1")["chars"]]
        self.assertIn(f"{self.r1}/{seg_cid}", ids)

    def test_shared_undo_refused_when_a_later_edit_makes_it_unsafe(self):
        self.svc.edit_segment("seg", client_id="a", kind="insert", text="XY",
                              index=1, base_version=0)
        seg = self.svc.get_segment("seg")
        self.svc.edit_segment(
            "seg", client_id="b", kind="insert", text="?",
            left="1:0", right="1:1", base_version=seg.version)
        with self.assertRaises(UndoUnavailableError) as ctx:
            self.svc.undo_segment(
                "seg", "a", base_version=self.svc.get_segment("seg").version)
        self.assertEqual(ctx.exception.details["reason"],
                         "blocked_by_other_insert")
        self.assertEqual(self.svc.segment_snapshot("seg")["text"], "AX?YBC")

    def test_score_undo_only_covers_local_text_edits(self):
        snap = svc_snap(self.svc, "s1")
        x = local_chars(snap)[0]
        v = self.svc.get_score("s1").version
        self.svc.edit_score("s1", client_id="a", kind="replace", text="X",
                            target_ids=[x["id"]], count=1, base_version=v)
        self.assertEqual(self.svc.score_snapshot("s1")["text"], "XABCy")
        v = self.svc.get_score("s1").version
        self.svc.undo_score("s1", "a", base_version=v)
        self.assertEqual(self.svc.score_snapshot("s1")["text"], "xABCy")
        # bind/unbind never enter the local undo stack
        with self.assertRaises(UndoUnavailableError):
            self.svc.undo_score("s1", "a",
                                base_version=self.svc.get_score("s1").version)


class ChangeLogAndRebuild(unittest.TestCase):
    def test_every_version_is_readable_and_rebuilds_identity_and_references(self):
        svc = make_service()
        r1 = svc.bind("s1", segment_id="seg", index=1, base_version=0)["ref_id"]
        v = svc.get_score("s2").version
        r2 = svc.bind("s2", segment_id="seg", index=2, base_version=v)["ref_id"]
        snap = svc.score_snapshot("s1")
        chars = ref_chars(snap, r1)
        v = svc.get_score("s1").version
        svc.edit_score("s1", client_id="a", kind="insert", text="Z",
                       left=chars[0]["id"], right=chars[1]["id"],
                       base_version=v)
        v = svc.get_score("s1").version
        svc.edit_score("s1", client_id="a", kind="insert", text="L",
                       index=0, base_version=v)
        v = svc.get_score("s1").version
        svc.unbind("s1", r1, base_version=v)

        # a shared delete followed by its undo exercises revived ids through
        # the segment_sync change records (s2 stays connected)
        v = svc.get_score("s2").version
        snap2 = svc.score_snapshot("s2")
        target = ref_chars(snap2, r2)[0]
        svc.edit_score("s2", client_id="a", kind="delete",
                       target_ids=[target["id"]], count=1, base_version=v)
        svc.undo_segment("seg", "a",
                         base_version=svc.get_segment("seg").version)

        score = svc.get_score("s1")
        # replay the full log from version 0 with an independent replayer
        replayer = _ScoreReplayer(svc, "s1", initial_text="xy")
        for since in range(score.version):
            page = score.ops_since(since)
            self.assertTrue(page, f"version {since} should expose its change")
            self.assertEqual(page[0]["seq"], since + 1)
        for record in score.ops_since(0):
            replayer.apply(record)
        final = svc.score_snapshot("s1")
        self.assertEqual(replayer.text, final["text"])
        self.assertEqual(replayer.char_ids, [c["id"] for c in final["chars"]])
        self.assertEqual(replayer.references,
                         [(r["ref_id"], r["segment_id"])
                          for r in final["references"]])

    def test_segment_log_replays_through_the_ordinary_engine(self):
        svc = make_service()
        svc.edit_segment("seg", client_id="a", kind="insert", text="Q",
                         index=1, base_version=0)
        engine = svc.get_segment("seg")
        replica = Engine("ABC")
        for op in engine.ops_since(0):
            replica.apply_remote(op)
        self.assertEqual(replica.text, engine.text)
        self.assertEqual(
            [c.cid for c in replica.chars()],
            [c["id"] for c in engine.snapshot()["chars"]])


class _ScoreReplayer:
    """Minimal client: rebuild text, ids and reference state from change logs."""

    def __init__(self, svc, score_id, initial_text):
        self.svc = svc
        self.score_id = score_id
        self.items = list(initial_text)
        self.ids = [f"init:{i}" for i in range(len(initial_text))]
        self.refs = []

    def apply(self, record):
        kind = record["kind"]
        if kind == "bind":
            p = record["index"]
            seg = self.svc.segment_snapshot(record["segment_id"])
            # bind renders the segment as it was at that score version; the
            # sync records carry the exact before/after id maps, so use the
            # first sync following the bind when available. Here we simply
            # render current segment chars qualified by the new ref.
            q = [f"{record['ref_id']}/{c['id']}" for c in seg["chars"]]
            self.items[p:p] = [c["ch"] for c in seg["chars"]]
            self.ids[p:p] = q
            self.refs.append((record["ref_id"], record["segment_id"]))
        elif kind == "unbind":
            start = next(i for i, cid in enumerate(self.ids)
                         if cid.startswith(record["ref_id"] + "/"))
            n = len(record["char_ids"])
            self.ids[start:start + n] = list(record["char_ids"])
            self.refs = [r for r in self.refs if r[0] != record["ref_id"]]
        elif kind == "segment_sync":
            after = {c["id"]: c["ch"] for c in record["after"]}
            ordered = [cid for cid in self.ids]
            for i, cid in enumerate(ordered):
                if cid in after:
                    self.items[i] = after[cid]
            # handle inserts/deletes: rebuild from after-map ordering
            new_ids = [c["id"] for c in record["after"]]
            keep = [cid for cid in self.ids if cid in after]
            merged = []
            ki = 0
            for cid in new_ids:
                if ki < len(keep) and keep[ki] == cid:
                    merged.append(cid)
                    ki += 1
                else:
                    merged.append(cid)
            self.ids = merged
            self.items = [after[cid] for cid in merged]
        elif kind in ("local_op", "local_undo", "init"):
            if kind == "local_op" and record["op_kind"] == "insert":
                p = record["index"]
                self.items[p:p] = list(record["text"])
                self.ids[p:p] = list(record["char_ids"])
            elif kind == "local_op" and record["op_kind"] == "delete":
                p = record["index"]
                del self.items[p:p + record["count"]]
                del self.ids[p:p + record["count"]]
            elif kind == "local_op" and record["op_kind"] == "replace":
                p = record["index"]
                self.items[p:p + record["count"]] = list(record["replacement_text"])
                self.ids[p:p + record["count"]] = list(record["replacement_ids"])
            elif kind == "local_undo":
                self.ids = [c["id"] for c in record["after"]]
                self.items = [c["ch"] for c in record["after"]]

    @property
    def text(self):
        return "".join(self.items)

    @property
    def char_ids(self):
        return list(self.ids)

    @property
    def references(self):
        return list(self.refs)


class CompositionOnScore(unittest.TestCase):
    def setUp(self):
        self.svc = make_service()
        self.r1 = self.svc.bind("s1", segment_id="seg", index=1,
                                base_version=0)["ref_id"]
        v = self.svc.get_score("s2").version
        self.r2 = self.svc.bind("s2", segment_id="seg", index=2,
                                base_version=v)["ref_id"]

    def test_caret_draft_inside_a_reference_commits_as_segment_edit(self):
        mgr = self.svc.compositions("s1")
        snap = self.svc.score_snapshot("s1")
        chars = ref_chars(snap, self.r1)
        comp = mgr.begin("dev1", left=chars[0]["id"], right=chars[1]["id"],
                         text="Z", base_version=self.svc.get_score("s1").version)
        self.assertEqual(comp.ref_id, self.r1)
        out = mgr.commit("dev1")
        self.assertTrue(out["committed"])
        self.assertEqual(self.svc.segment_snapshot("seg")["text"], "AZBC")
        self.assertEqual(self.svc.score_snapshot("s2")["text"], "mnAZBC")

    def test_selection_draft_over_reference_replaces_shared_text(self):
        mgr = self.svc.compositions("s1")
        snap = self.svc.score_snapshot("s1")
        chars = ref_chars(snap, self.r1)
        mgr.begin("dev1", target_ids=[chars[1]["id"]], text="Q",
                  base_version=self.svc.get_score("s1").version)
        mgr.commit("dev1")
        self.assertEqual(self.svc.segment_snapshot("seg")["text"], "AQC")

    def test_commit_conflict_keeps_the_draft_for_relocate(self):
        mgr = self.svc.compositions("s1")
        snap = self.svc.score_snapshot("s1")
        chars = ref_chars(snap, self.r1)
        mgr.begin("dev1", target_ids=[chars[1]["id"]], text="Q",
                  base_version=self.svc.get_score("s1").version)
        # another writer removes the selected character first
        self.svc.edit_score(
            "s1", client_id="dev2", kind="delete",
            target_ids=[chars[1]["id"]], count=1,
            base_version=self.svc.get_score("s1").version)
        with self.assertRaises(CompositionConflict) as ctx:
            mgr.commit("dev1")
        self.assertTrue(ctx.exception.details["draft_retained"])
        self.assertEqual(mgr.get("dev1").text, "Q")
        # relocate onto the remaining text and confirm
        snap = self.svc.score_snapshot("s1")
        still = ref_chars(snap, self.r1)[0]
        mgr.relocate("dev1", target_ids=[still["id"]])
        mgr.commit("dev1")
        self.assertEqual(self.svc.segment_snapshot("seg")["text"], "QC")

    def test_unbound_reference_while_draft_open_blocks_commit_but_keeps_draft(self):
        mgr = self.svc.compositions("s1")
        snap = self.svc.score_snapshot("s1")
        chars = ref_chars(snap, self.r1)
        mgr.begin("dev1", left=chars[0]["id"], right=chars[1]["id"], text="Z",
                  base_version=self.svc.get_score("s1").version)
        self.svc.unbind("s1", self.r1,
                        base_version=self.svc.get_score("s1").version)
        with self.assertRaises(CompositionConflict) as ctx:
            mgr.commit("dev1")
        self.assertEqual(ctx.exception.details["conflict"]["code"],
                         "reference_unbound")
        self.assertEqual(mgr.get("dev1").state, "conflicted")
        # the draft text is retained for repositioning as local text
        self.assertEqual(mgr.get("dev1").text, "Z")


class PersistenceTests(unittest.TestCase):
    def test_export_import_roundtrip_preserves_everything(self):
        svc = make_service()
        r1 = svc.bind("s1", segment_id="seg", index=1, base_version=0)["ref_id"]
        snap = svc.score_snapshot("s1")
        chars = ref_chars(snap, r1)
        svc.edit_score("s1", client_id="a", kind="insert", text="Z",
                       left=chars[0]["id"], right=chars[1]["id"],
                       base_version=svc.get_score("s1").version)
        state = export_state(svc)
        restored = import_state(state)
        svc2 = SharedService()
        svc2.install_state(state)
        self.assertEqual(svc2.segment_snapshot("seg"), svc.segment_snapshot("seg"))
        self.assertEqual(svc2.score_snapshot("s1"), svc.score_snapshot("s1"))
        self.assertEqual(svc2.score_snapshot("s2"), svc.score_snapshot("s2"))
        # undo history survives too
        svc2.undo_segment("seg", "a",
                          base_version=svc2.get_segment("seg").version)
        self.assertEqual(svc2.segment_snapshot("seg")["text"], "ABC")
        self.assertEqual(restored["counters"], svc._counters)

    def test_state_file_survives_a_server_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "state.json")
            server = Server(state_file=path).start()
            try:
                base = server.base_url
                call(base, "POST", "/segments/seg", {"text": "ABC"})
                call(base, "POST", "/scores/s1", {"text": "xy"})
                call(base, "POST", "/scores/s1/bind",
                     {"segment_id": "seg", "index": 1, "base_version": 0})
                snap = call(base, "GET", "/scores/s1")[1]
                ref = snap["references"][0]["ref_id"]
                cid = next(c["id"] for c in snap["chars"] if c["ref_id"] == ref)
                call(base, "POST", "/scores/s1/edit", {
                    "client_id": "a", "kind": "delete",
                    "target_ids": [cid], "count": 1,
                    "base_version": snap["version"]})
            finally:
                server.stop()

            server2 = Server(state_file=path).start()
            try:
                status, snap = call(server2.base_url, "GET", "/scores/s1")
                self.assertEqual(status, 200)
                self.assertEqual(snap["text"], "xBCy")
                status, seg = call(server2.base_url, "GET", "/segments/seg")
                self.assertEqual(seg["text"], "BC")
                # history and undo still work after the restart
                status, out = call(server2.base_url, "POST", "/segments/seg/undo",
                                   {"client_id": "a",
                                    "base_version": seg["version"]})
                self.assertEqual(status, 200, out)
                status, seg = call(server2.base_url, "GET", "/segments/seg")
                self.assertEqual(seg["text"], "ABC")
                status, snap = call(server2.base_url, "GET", "/scores/s1")
                self.assertEqual(snap["text"], "xA BCy".replace(" ", ""))
            finally:
                server2.stop()


class HttpApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = Server(text="default score").start()
        cls.base = cls.server.base_url

    @classmethod
    def tearDownClass(cls):
        cls.server.stop()

    def test_default_score_entry_is_unchanged(self):
        status, doc = call(self.base, "GET", "/doc")
        self.assertEqual(status, 200)
        self.assertEqual(doc["text"], "default score")
        status, _ = call(self.base, "POST", "/edit", {
            "client_id": "d", "kind": "insert", "text": "!", "index": 0,
            "op_id": "d1", "strict": False})
        self.assertEqual(status, 200)

    def test_full_shared_workflow_over_http_and_change_polling(self):
        call(self.base, "POST", "/segments/seg", {"text": "ABC"})
        call(self.base, "POST", "/scores/s1", {"text": "xy"})
        status, out = call(self.base, "POST", "/scores/s1/bind",
                           {"segment_id": "seg", "index": 1, "base_version": 0})
        self.assertEqual(status, 200, out)
        ref = out["ref_id"]
        status, snap = call(self.base, "GET", "/scores/s1")
        cid = next(c["id"] for c in snap["chars"] if c["ref_id"] == ref)
        status, out = call(self.base, "POST", "/scores/s1/edit", {
            "client_id": "a", "kind": "delete", "target_ids": [cid],
            "count": 1, "base_version": snap["version"]})
        self.assertEqual(status, 200, out)
        self.assertEqual(out["scope"], "segment")
        # continue polling from the version the client had already read
        status, page = call(self.base, "GET", f"/scores/s1/ops?since={snap['version']}")
        self.assertEqual(status, 200)
        self.assertTrue(page["ops"])
        self.assertEqual(page["ops"][0]["kind"], "segment_sync")
        status, body = call(self.base, "POST", "/scores/s1/edit", {
            "client_id": "a", "kind": "insert", "text": "Q", "index": 0,
            "base_version": snap["version"]})
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "stale_version")

    def test_collection_level_create_routes(self):
        status, body = call(self.base, "POST", "/segments",
                            {"segment_id": "col-seg", "text": "AB"})
        self.assertEqual(status, 200, body)
        status, body = call(self.base, "POST", "/scores",
                            {"score_id": "col-score", "text": "z"})
        self.assertEqual(status, 200, body)
        status, body = call(self.base, "POST", "/segments", {"text": "AB"})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], "invalid_operation")

    def test_reference_conflict_and_validation_status_codes(self):
        call(self.base, "POST", "/segments/seg2", {"text": "AB"})
        call(self.base, "POST", "/scores/sc", {"text": "z"})
        call(self.base, "POST", "/scores/sc/bind",
             {"segment_id": "seg2", "index": 1, "base_version": 0})
        snap = call(self.base, "GET", "/scores/sc")[1]
        ids = [c["id"] for c in snap["chars"] if c["ref_id"]]
        status, body = call(self.base, "POST", "/scores/sc/edit", {
            "client_id": "a", "kind": "delete", "target_ids": ids,
            "count": len(ids), "base_version": snap["version"]})
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "reference_conflict")
        status, body = call(self.base, "POST", "/segments/bad-name!",
                            {"text": "x"})
        self.assertEqual(status, 400)


def svc_snap(svc, score_id):
    return svc.score_snapshot(score_id)


def call(base, method, path, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(base + path, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


if __name__ == "__main__":
    unittest.main()
