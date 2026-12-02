"""Tests for trial drafts (试编稿): isolated scratch scores and selective merge.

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

from otscore import Server, SharedService  # noqa: E402
from otscore.errors import (  # noqa: E402
    MergeConflict,
    ReferenceConflict,
    StaleVersionError,
    ValidationError,
)
from otscore.persistence import export_state, import_state  # noqa: E402
from otscore.trial import TrialDoc  # noqa: E402


def make_service():
    svc = SharedService()
    svc.create_segment("seg", "ABC")
    svc.create_segment("seg2", "PQ")
    svc.create_score("s1", "xy")
    svc.create_score("s2", "mn")
    r1 = svc.bind("s1", segment_id="seg", index=1, base_version=0)["ref_id"]
    v = svc.get_score("s2").version
    r2 = svc.bind("s2", segment_id="seg", index=2, base_version=v)["ref_id"]
    return svc, r1, r2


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


class TrialOpeningAndIsolation(unittest.TestCase):
    def setUp(self):
        self.svc, self.r1, self.r2 = make_service()
        self.base_v = self.svc.get_score("s1").version
        self.tid = self.svc.open_trial(
            "s1", client_id="arr", base_version=self.base_v)["trial_id"]

    def test_trial_is_a_frozen_independent_copy_with_own_version(self):
        trial = self.svc.get_trial(self.tid)
        self.assertEqual(trial.text, "xABCy")
        self.assertEqual(trial.version, 1)
        self.assertEqual(trial.state.base_score_version, self.base_v)
        snap = trial.snapshot()
        self.assertEqual([c["origin"] for c in snap["chars"]],
                         ["base"] * 5)

    def test_trial_edits_never_reach_main_score_or_segment(self):
        view = self.svc.get_trial(self.tid).view()
        self.svc.edit_trial(self.tid, client_id="arr", kind="insert",
                            text="L", index=0)
        tv = self.svc.get_trial(self.tid).view()
        # 'B' is now one position later because 'L' was prepended
        b_id = next(v.cid for v in tv if v.ref_id == self.r1 and v.ch == "B")
        self.svc.edit_trial(self.tid, client_id="arr", kind="replace",
                            text="Q", target_ids=[b_id], count=1)
        self.assertEqual(self.svc.trial_snapshot(self.tid)["text"], "LxAQCy")
        self.assertEqual(self.svc.score_snapshot("s1")["text"], "xABCy")
        self.assertEqual(self.svc.segment_snapshot("seg")["text"], "ABC")
        # the other score, referencing the same segment, is also untouched
        self.assertEqual(self.svc.score_snapshot("s2")["text"], "mnABC")

    def test_main_score_keeps_advancing_while_trial_is_open(self):
        v = self.svc.get_score("s1").version
        self.svc.edit_score("s1", client_id="other", kind="insert",
                            text="P", index=0, base_version=v)
        self.assertEqual(self.svc.score_snapshot("s1")["text"], "PxABCy")
        # the trial still renders the opening-time content
        self.assertEqual(self.svc.trial_snapshot(self.tid)["text"], "xABCy")

    def test_later_segment_revision_does_not_carry_into_trial(self):
        segv = self.svc.get_segment("seg").version
        self.svc.edit_segment("seg", client_id="other", kind="insert",
                              text="W", index=3, base_version=segv)
        self.assertEqual(self.svc.score_snapshot("s1")["text"], "xABCWy")
        self.assertEqual(self.svc.trial_snapshot(self.tid)["text"], "xABCy")

    def test_opening_requires_current_score_version(self):
        with self.assertRaises(StaleVersionError):
            self.svc.open_trial("s1", client_id="arr",
                                base_version=self.base_v - 1)

    def test_unknown_trial_is_404(self):
        from otscore.errors import NotFoundError
        with self.assertRaises(NotFoundError):
            self.svc.get_trial("trial-nope")


class TrialEditingRules(unittest.TestCase):
    def setUp(self):
        self.svc, self.r1, self.r2 = make_service()
        self.tid = self.svc.open_trial(
            "s1", client_id="arr",
            base_version=self.svc.get_score("s1").version)["trial_id"]

    def test_boundary_insert_stays_local_and_internal_insert_hits_reference(self):
        view = self.svc.get_trial(self.tid).view()
        out = self.svc.edit_trial(
            self.tid, client_id="arr", kind="insert", text="@",
            left=view[0].cid, right=view[1].cid)
        self.assertEqual(out["record"]["scope"], "local")
        tv = self.svc.get_trial(self.tid).view()
        ref_chars = [v for v in tv if v.ref_id == self.r1]
        out = self.svc.edit_trial(
            self.tid, client_id="arr", kind="insert", text="Z",
            left=ref_chars[0].cid, right=ref_chars[1].cid)
        self.assertEqual(out["record"]["scope"], "reference")
        self.assertEqual(out["record"]["ref_id"], self.r1)
        self.assertEqual(self.svc.trial_snapshot(self.tid)["text"], "x@AZBCy")

    def test_edits_crossing_a_reference_boundary_are_rejected(self):
        with self.assertRaises(ReferenceConflict):
            self.svc.edit_trial(
                self.tid, client_id="arr", kind="delete",
                target_ids=["init:0", f"{self.r1}/init:0"], count=2)

    def test_every_reference_keeps_at_least_one_character(self):
        view = self.svc.get_trial(self.tid).view()
        ref_ids = [v.cid for v in view if v.ref_id == self.r1]
        with self.assertRaises(ReferenceConflict) as ctx:
            self.svc.edit_trial(
                self.tid, client_id="arr", kind="delete",
                target_ids=ref_ids, count=len(ref_ids))
        self.assertEqual(ctx.exception.details["reason"],
                         "reference_would_be_empty")
        # nothing changed
        self.assertEqual(self.svc.trial_snapshot(self.tid)["text"], "xABCy")
        # a full-span replace with empty text is the same rule
        with self.assertRaises(ReferenceConflict):
            self.svc.edit_trial(
                self.tid, client_id="arr", kind="replace", text="",
                target_ids=ref_ids, count=len(ref_ids))

    def test_single_reference_internal_rewrite_is_allowed(self):
        view = self.svc.get_trial(self.tid).view()
        ref_b = next(v.cid for v in view if v.ch == "B")
        self.svc.edit_trial(
            self.tid, client_id="arr", kind="replace", text="QQ",
            target_ids=[ref_b], count=1)
        self.assertEqual(self.svc.trial_snapshot(self.tid)["text"], "xAQQCy")


class PreviewInduction(unittest.TestCase):
    def setUp(self):
        self.svc, self.r1, self.r2 = make_service()
        self.tid = self.svc.open_trial(
            "s1", client_id="arr",
            base_version=self.svc.get_score("s1").version)["trial_id"]

    def test_changes_split_by_surviving_originals_and_reference_boundaries(self):
        view = self.svc.get_trial(self.tid).view()
        # delete y, insert L after x, rewrite B inside the reference
        self.svc.edit_trial(self.tid, client_id="arr", kind="delete",
                            target_ids=[view[-1].cid], count=1)
        self.svc.edit_trial(self.tid, client_id="arr", kind="insert",
                            text="L", left=view[0].cid, right=view[1].cid)
        self.svc.edit_trial(self.tid, client_id="arr", kind="replace",
                            text="Q", target_ids=[view[2].cid], count=1)
        preview = self.svc.preview_trial(self.tid)
        kinds = [(i["kind"], i.get("ref_id")) for i in preview["items"]]
        # items follow document order: local insert, reference rewrite, local delete
        self.assertEqual(kinds,
                         [("local", None), ("reference", self.r1),
                          ("local", None)])
        insert_hunk = next(i for i in preview["items"] if i["pure_insert"])
        delete_hunk = next(i for i in preview["items"]
                           if i["kind"] == "local" and not i["pure_insert"])
        ref = next(i for i in preview["items"] if i["kind"] == "reference")
        # two local hunks, split at the reference boundary:
        # the L insert is anchored by x and the reference's first character
        self.assertEqual(insert_hunk["left"], "init:0")
        self.assertEqual(insert_hunk["right"], f"{self.r1}/init:0")
        self.assertEqual(insert_hunk["inserted_text"], "L")
        self.assertEqual(delete_hunk["removed_ids"], ["init:1"])
        self.assertEqual(delete_hunk["removed_text"], "y")
        self.assertEqual(ref["current_text"], "AQC")
        self.assertEqual(ref["base_text"], "ABC")

    def test_inserted_then_deleted_characters_are_not_changes(self):
        self.svc.edit_trial(self.tid, client_id="arr", kind="insert",
                            text="Z", index=0)
        first = self.svc.get_trial(self.tid).view()[0].cid
        self.svc.edit_trial(self.tid, client_id="arr", kind="delete",
                            target_ids=[first], count=1)
        preview = self.svc.preview_trial(self.tid)
        self.assertEqual(preview["items"], [])
        self.assertEqual(preview["applicable_item_ids"], [])

    def test_identical_glyph_replacement_still_counts_as_a_change(self):
        view = self.svc.get_trial(self.tid).view()
        self.svc.edit_trial(self.tid, client_id="arr", kind="replace",
                            text="x", target_ids=[view[0].cid], count=1)
        preview = self.svc.preview_trial(self.tid)
        self.assertEqual(len(preview["items"]), 1)
        item = preview["items"][0]
        self.assertEqual(item["removed_text"], "x")
        self.assertEqual(item["inserted_text"], "x")
        self.assertNotEqual(item["removed_ids"], item["inserted_ids"])

    def test_insert_delete_inside_a_reference_leaves_no_change(self):
        view = self.svc.get_trial(self.tid).view()
        ref_chars = [v for v in view if v.ref_id == self.r1]
        self.svc.edit_trial(
            self.tid, client_id="arr", kind="insert", text="Z",
            left=ref_chars[0].cid, right=ref_chars[1].cid)
        zid = next(v.cid for v in self.svc.get_trial(self.tid).view()
                   if v.cid.startswith("trial:"))
        self.svc.edit_trial(self.tid, client_id="arr", kind="delete",
                            target_ids=[zid], count=1)
        self.assertEqual(self.svc.preview_trial(self.tid)["items"], [])

    def test_units_are_unicode_code_points(self):
        svc = SharedService()
        svc.create_score("u", "a𝄞b")  # an astral character is one code point
        tid = svc.open_trial(
            "u", client_id="arr", base_version=0)["trial_id"]
        view = svc.get_trial(tid).view()
        self.assertEqual(len(view), 3)
        svc.edit_trial(tid, client_id="arr", kind="replace", text="𝄢",
                       target_ids=[view[1].cid], count=1)
        self.assertEqual(svc.trial_snapshot(tid)["text"], "a𝄢b")
        item = svc.preview_trial(tid)["items"][0]
        self.assertEqual(item["removed_text"], "𝄞")
        self.assertEqual(item["inserted_text"], "𝄢")

    def test_pure_insert_item_remembers_opening_time_neighbours(self):
        view = self.svc.get_trial(self.tid).view()
        self.svc.edit_trial(self.tid, client_id="arr", kind="insert",
                            text="L", left=view[0].cid, right=view[1].cid)
        item = self.svc.preview_trial(self.tid)["items"][0]
        self.assertTrue(item["pure_insert"])
        self.assertEqual(item["left"], "init:0")
        self.assertEqual(item["right"], f"{self.r1}/init:0")
        self.assertEqual(item["location"]["inserted_text"], "L")

    def test_preview_marks_applicability_against_current_main_score(self):
        view = self.svc.get_trial(self.tid).view()
        self.svc.edit_trial(self.tid, client_id="arr", kind="delete",
                            target_ids=[view[-1].cid], count=1)
        # an adjacent main edit must preserve applicability
        v = self.svc.get_score("s1").version
        self.svc.edit_score("s1", client_id="other", kind="insert",
                            text="P", index=0, base_version=v)
        item = self.svc.preview_trial(self.tid)["items"][0]
        self.assertTrue(item["applicable"])
        # now remove the target on the main score -> conflict
        v = self.svc.get_score("s1").version
        self.svc.edit_score("s1", client_id="other", kind="delete",
                            target_ids=["init:1"], count=1, base_version=v)
        item = self.svc.preview_trial(self.tid)["items"][0]
        self.assertFalse(item["applicable"])
        self.assertEqual(item["conflict_reason"], "target_changed")


class ApplicabilityRules(unittest.TestCase):
    def setUp(self):
        self.svc, self.r1, self.r2 = make_service()

    def _open(self):
        return self.svc.open_trial(
            "s1", client_id="arr",
            base_version=self.svc.get_score("s1").version)["trial_id"]

    def test_pure_insert_conflicts_when_neighbours_separated(self):
        tid = self._open()
        view = self.svc.get_trial(tid).view()
        self.svc.edit_trial(tid, client_id="arr", kind="insert", text="L",
                            left=view[0].cid, right=view[1].cid)
        v = self.svc.get_score("s1").version
        self.svc.edit_score("s1", client_id="other", kind="insert", text="W",
                            left=view[0].cid, right=view[1].cid,
                            base_version=v)
        item = self.svc.preview_trial(tid)["items"][0]
        self.assertFalse(item["applicable"])
        self.assertEqual(item["conflict_reason"], "neighbours_separated")

    def test_edge_insert_uses_edge_rule(self):
        tid = self._open()
        view = self.svc.get_trial(tid).view()
        # insert at document start; a main insert at the END keeps it applicable
        self.svc.edit_trial(tid, client_id="arr", kind="insert", text="L",
                            left="", right=view[0].cid)
        v = self.svc.get_score("s1").version
        self.svc.edit_score("s1", client_id="other", kind="insert", text="E",
                            index=self.svc.get_score("s1").length,
                            base_version=v)
        item = self.svc.preview_trial(tid)["items"][0]
        self.assertTrue(item["applicable"])
        # but a main insert at the same start moves the edge
        v = self.svc.get_score("s1").version
        self.svc.edit_score("s1", client_id="other", kind="insert", text="P",
                            index=0, base_version=v)
        item = self.svc.preview_trial(tid)["items"][0]
        self.assertFalse(item["applicable"])
        self.assertEqual(item["conflict_reason"], "edge_moved")

    def test_unbind_does_not_turn_a_reference_rewrite_into_a_local_item(self):
        # A reference-internal trial edit is one reference item.  Per the
        # merge rule it applies only while the same reference stays connected
        # with the same identity sequence; unbinding therefore conflicts.
        tid = self._open()
        view = self.svc.get_trial(tid).view()
        target = next(v.cid for v in view if v.ref_id == self.r1)
        self.svc.edit_trial(tid, client_id="arr", kind="delete",
                            target_ids=[target], count=1)
        self.svc.unbind("s1", self.r1,
                        base_version=self.svc.get_score("s1").version)
        item = self.svc.preview_trial(tid)["items"][0]
        self.assertEqual(item["kind"], "reference")
        self.assertFalse(item["applicable"])
        self.assertEqual(item["conflict_reason"], "reference_unbound")

    def test_local_target_keeps_identity_through_an_adjacent_unbind(self):
        # A purely local trial edit stays applicable when an unrelated
        # reference is unbound nearby: its local target ids survive in order.
        tid = self._open()
        view = self.svc.get_trial(tid).view()
        self.svc.edit_trial(tid, client_id="arr", kind="delete",
                            target_ids=[view[0].cid], count=1)  # local 'x'
        self.svc.unbind("s1", self.r1,
                        base_version=self.svc.get_score("s1").version)
        item = self.svc.preview_trial(tid)["items"][0]
        self.assertTrue(item["applicable"])
        out = self.svc.merge_trial(
            tid, selected=[item["item_id"]],
            score_version=self.svc.get_score("s1").version,
            trial_version=self.svc.get_trial(tid).version)
        self.assertEqual(out["score"]["text"], "ABCy")

    def test_reference_rewrite_needs_same_identity_sequence(self):
        tid = self._open()
        view = self.svc.get_trial(tid).view()
        self.svc.edit_trial(tid, client_id="arr", kind="replace", text="Q",
                            target_ids=[view[2].cid], count=1)
        # shared revision changes the identity sequence
        segv = self.svc.get_segment("seg").version
        self.svc.edit_segment("seg", client_id="other", kind="insert",
                              text="W", index=3, base_version=segv)
        item = self.svc.preview_trial(tid)["items"][0]
        self.assertEqual(item["kind"], "reference")
        self.assertFalse(item["applicable"])
        self.assertEqual(item["conflict_reason"], "reference_changed")

    def test_unbound_reference_blocks_its_rewrite_item(self):
        tid = self._open()
        view = self.svc.get_trial(tid).view()
        self.svc.edit_trial(tid, client_id="arr", kind="replace", text="Q",
                            target_ids=[view[2].cid], count=1)
        self.svc.unbind("s1", self.r1,
                        base_version=self.svc.get_score("s1").version)
        item = self.svc.preview_trial(tid)["items"][0]
        self.assertFalse(item["applicable"])
        self.assertEqual(item["conflict_reason"], "reference_unbound")


class MergeBehaviour(unittest.TestCase):
    def setUp(self):
        self.svc, self.r1, self.r2 = make_service()

    def _open(self):
        return self.svc.open_trial(
            "s1", client_id="arr",
            base_version=self.svc.get_score("s1").version)["trial_id"]

    def test_merge_applies_selection_as_one_score_commit(self):
        tid = self._open()
        view = self.svc.get_trial(tid).view()
        self.svc.edit_trial(tid, client_id="arr", kind="delete",
                            target_ids=[view[-1].cid], count=1)
        preview = self.svc.preview_trial(tid)
        before_v = self.svc.get_score("s1").version
        out = self.svc.merge_trial(
            tid, selected=[preview["items"][0]["item_id"]],
            score_version=preview["score_version"],
            trial_version=preview["trial_version"])
        self.assertEqual(out["score"]["text"], "xABC")
        self.assertEqual(out["score"]["version"], before_v + 1)
        self.assertEqual(out["record"]["kind"], "trial_merge")
        # one record in the change log, and the trial is closed
        self.assertEqual(self.svc.trial_snapshot(tid)["status"], "merged")
        self.assertEqual(self.svc.trial_snapshot(tid)["merged_into_version"],
                         before_v + 1)

    def test_reference_rewrite_detaches_only_that_reference_keeps_identities(self):
        tid = self._open()
        view = self.svc.get_trial(tid).view()
        self.svc.edit_trial(tid, client_id="arr", kind="replace", text="Q",
                            target_ids=[view[2].cid], count=1)
        preview = self.svc.preview_trial(tid)
        out = self.svc.merge_trial(
            tid, selected=[preview["items"][0]["item_id"]],
            score_version=preview["score_version"],
            trial_version=preview["trial_version"])
        chars = {c["id"]: c for c in out["score"]["chars"]}
        # untouched reference characters keep their qualified ids and are now local
        self.assertIsNone(chars[f"{self.r1}/init:0"]["ref_id"])
        self.assertEqual(chars[f"{self.r1}/init:0"]["ch"], "A")
        self.assertIsNone(chars[f"{self.r1}/init:2"]["ref_id"])
        self.assertEqual(chars[f"{self.r1}/init:2"]["ch"], "C")
        # the replacement character is a fresh local id
        q = [cid for cid, c in chars.items() if c["ch"] == "Q"]
        self.assertEqual(len(q), 1)
        self.assertTrue(q[0].startswith("local:"))
        # s1 no longer references the segment, s2 still does and still follows
        self.assertEqual(out["score"]["references"], [])
        self.assertEqual(self.svc.score_snapshot("s2")["text"], "mnABC")
        self.assertEqual(
            [r["ref_id"] for r in self.svc.score_snapshot("s2")["references"]],
            [self.r2])
        # later segment edits still reach s2 but cannot touch the merged text
        segv = self.svc.get_segment("seg").version
        self.svc.edit_segment("seg", client_id="other", kind="insert",
                              text="W", index=3, base_version=segv)
        self.assertEqual(self.svc.score_snapshot("s1")["text"], "xAQCy")
        self.assertEqual(self.svc.score_snapshot("s2")["text"], "mnABCW")

    def test_conflicting_or_stale_selection_is_rejected_entirely_and_kept(self):
        tid = self._open()
        view = self.svc.get_trial(tid).view()
        self.svc.edit_trial(tid, client_id="arr", kind="delete",
                            target_ids=[view[-1].cid], count=1)
        preview = self.svc.preview_trial(tid)
        v = self.svc.get_score("s1").version
        self.svc.edit_score("s1", client_id="other", kind="delete",
                            target_ids=["init:1"], count=1, base_version=v)
        # stale score version is rejected
        with self.assertRaises(StaleVersionError):
            self.svc.merge_trial(
                tid, selected=[preview["items"][0]["item_id"]],
                score_version=preview["score_version"],
                trial_version=preview["trial_version"])
        fresh = self.svc.preview_trial(tid)
        with self.assertRaises(MergeConflict):
            self.svc.merge_trial(
                tid, selected=[fresh["items"][0]["item_id"]],
                score_version=fresh["score_version"],
                trial_version=fresh["trial_version"])
        # the main score and the trial are both retained
        self.assertEqual(self.svc.get_score("s1").version, fresh["score_version"])
        self.assertEqual(self.svc.trial_snapshot(tid)["status"], "open")

    def test_unselected_conflicting_item_does_not_block_merge(self):
        tid = self._open()
        view = self.svc.get_trial(tid).view()
        # one local delete (will conflict) and one reference rewrite (applies)
        self.svc.edit_trial(tid, client_id="arr", kind="delete",
                            target_ids=[view[-1].cid], count=1)
        self.svc.edit_trial(tid, client_id="arr", kind="replace", text="Q",
                            target_ids=[view[2].cid], count=1)
        v = self.svc.get_score("s1").version
        self.svc.edit_score("s1", client_id="other", kind="delete",
                            target_ids=["init:1"], count=1, base_version=v)
        preview = self.svc.preview_trial(tid)
        good = [i["item_id"] for i in preview["items"] if i["applicable"]]
        bad = [i["item_id"] for i in preview["items"] if not i["applicable"]]
        self.assertEqual(len(good), 1)
        self.assertEqual(len(bad), 1)
        out = self.svc.merge_trial(
            tid, selected=good, score_version=preview["score_version"],
            trial_version=preview["trial_version"])
        self.assertEqual(out["score"]["text"], "xAQC")

    def test_merge_requires_at_least_one_item_and_rejects_unknown_ids(self):
        tid = self._open()
        view = self.svc.get_trial(tid).view()
        self.svc.edit_trial(tid, client_id="arr", kind="delete",
                            target_ids=[view[-1].cid], count=1)
        preview = self.svc.preview_trial(tid)
        with self.assertRaises(ValidationError):
            self.svc.merge_trial(
                tid, selected=[], score_version=preview["score_version"],
                trial_version=preview["trial_version"])
        with self.assertRaises(ValidationError):
            self.svc.merge_trial(
                tid, selected=["chg-999"],
                score_version=preview["score_version"],
                trial_version=preview["trial_version"])

    def test_merge_is_not_on_the_ordinary_undo_stack(self):
        tid = self._open()
        view = self.svc.get_trial(tid).view()
        self.svc.edit_trial(tid, client_id="arr", kind="delete",
                            target_ids=[view[-1].cid], count=1)
        preview = self.svc.preview_trial(tid)
        self.svc.merge_trial(
            tid, selected=[preview["items"][0]["item_id"]],
            score_version=preview["score_version"],
            trial_version=preview["trial_version"])
        self.assertEqual(
            self.svc.score_undo_stack("s1", "arr")["stack"], [])

    def test_rebuild_from_change_log_yields_matching_text_ids_and_refs(self):
        tid = self._open()
        view = self.svc.get_trial(tid).view()
        self.svc.edit_trial(tid, client_id="arr", kind="replace", text="Q",
                            target_ids=[view[2].cid], count=1)
        preview = self.svc.preview_trial(tid)
        self.svc.merge_trial(
            tid, selected=[preview["items"][0]["item_id"]],
            score_version=preview["score_version"],
            trial_version=preview["trial_version"])
        score = self.svc.get_score("s1")
        merge_record = [r for r in score.ops_since(0)
                        if r["kind"] == "trial_merge"][0]
        # a client joining at the old version rebuilds exactly this version
        rebuilt = {c["id"]: c["ch"] for c in merge_record["after"]}
        live = {c["id"]: c["ch"] for c in score.snapshot()["chars"]}
        self.assertEqual(rebuilt, live)
        self.assertEqual(merge_record["after_references"],
                         score.references())

    def test_several_local_hunks_merge_as_one_commit_in_order(self):
        svc = SharedService()
        svc.create_score("s", "abcdef")
        tid = svc.open_trial(
            "s", client_id="arr", base_version=0)["trial_id"]
        tv = svc.get_trial(tid).view()
        svc.edit_trial(tid, client_id="arr", kind="insert", text="X",
                       left="", right=tv[0].cid)
        svc.edit_trial(tid, client_id="arr", kind="replace", text="K",
                       target_ids=[tv[2].cid], count=1)
        svc.edit_trial(tid, client_id="arr", kind="delete",
                       target_ids=[tv[4].cid], count=1)
        preview = svc.preview_trial(tid)
        self.assertEqual(len(preview["items"]), 3)
        out = svc.merge_trial(
            tid, selected=[i["item_id"] for i in preview["items"]],
            score_version=0, trial_version=preview["trial_version"])
        self.assertEqual(out["score"]["text"], "XabKdf")
        # exactly one version bump for the whole selection
        self.assertEqual(out["score"]["version"], 1)
        ids = [c["id"] for c in out["score"]["chars"]]
        # untouched originals keep their ids, removed ones are gone
        self.assertIn("init:0", ids)
        self.assertNotIn("init:2", ids)
        self.assertNotIn("init:4", ids)

    def test_merging_one_of_two_references_detaches_only_that_one(self):
        svc = SharedService()
        svc.create_segment("seg", "AB")
        svc.create_score("s", "xy")
        ra = svc.bind("s", segment_id="seg", index=1,
                      base_version=0)["ref_id"]
        v = svc.get_score("s").version
        rb = svc.bind("s", segment_id="seg", index=v + 2,
                      base_version=v)["ref_id"]
        tid = svc.open_trial(
            "s", client_id="arr",
            base_version=svc.get_score("s").version)["trial_id"]
        tv = svc.get_trial(tid).view()
        target = next(v.cid for v in tv if v.ref_id == ra and v.ch == "B")
        svc.edit_trial(tid, client_id="arr", kind="replace", text="Q",
                       target_ids=[target], count=1)
        preview = svc.preview_trial(tid)
        out = svc.merge_trial(
            tid, selected=[preview["items"][0]["item_id"]],
            score_version=preview["score_version"],
            trial_version=preview["trial_version"])
        self.assertEqual(out["score"]["text"], "xAQABy")
        self.assertEqual(
            [r["ref_id"] for r in out["score"]["references"]], [rb])
        # the surviving reference still follows shared revisions
        segv = svc.get_segment("seg").version
        svc.edit_segment("seg", client_id="z", kind="insert", text="W",
                         index=2, base_version=segv)
        self.assertEqual(svc.score_snapshot("s")["text"], "xAQABWy")


class TrialPersistence(unittest.TestCase):
    def test_open_trial_survives_restart_and_can_still_merge(self):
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
                status, opened = call(base, "POST", "/scores/s1/trials", {
                    "client_id": "arr", "base_version": snap["version"]})
                self.assertEqual(status, 200, opened)
                tid = opened["trial_id"]
                tv = call(base, "GET", f"/scores/s1/trials/{tid}")[1]
                ref_b = next(c["id"] for c in tv["chars"] if c["ch"] == "B")
                status, _ = call(
                    base, "POST", f"/scores/s1/trials/{tid}/edit",
                    {"client_id": "arr", "kind": "replace", "text": "Q",
                     "target_ids": [ref_b], "count": 1})
                self.assertEqual(status, 200)
            finally:
                server.stop()

            server2 = Server(state_file=path).start()
            try:
                base = server2.base_url
                status, tv = call(base, "GET", f"/scores/s1/trials/{tid}")
                self.assertEqual(status, 200)
                self.assertEqual(tv["text"], "xAQCy")
                status, preview = call(
                    base, "POST", f"/scores/s1/trials/{tid}/preview")
                self.assertEqual(status, 200, preview)
                self.assertTrue(preview["items"][0]["applicable"])
                status, merged = call(
                    base, "POST", f"/scores/s1/trials/{tid}/merge",
                    {"selected": [preview["items"][0]["item_id"]],
                     "score_version": preview["score_version"],
                     "trial_version": preview["trial_version"]})
                self.assertEqual(status, 200, merged)
            finally:
                server2.stop()

            server3 = Server(state_file=path).start()
            try:
                status, tv = call(
                    server3.base_url, "GET", f"/scores/s1/trials/{tid}")
                self.assertEqual(status, 200)
                self.assertEqual(tv["status"], "merged")
                snap = call(server3.base_url, "GET", "/scores/s1")[1]
                self.assertEqual(snap["text"], "xAQCy")
            finally:
                server3.stop()

    def test_export_import_roundtrip_for_open_and_merged_trials(self):
        svc, r1, r2 = make_service()
        tid = svc.open_trial(
            "s1", client_id="arr",
            base_version=svc.get_score("s1").version)["trial_id"]
        view = svc.get_trial(tid).view()
        svc.edit_trial(tid, client_id="arr", kind="insert", text="L",
                       index=0)
        state = export_state(svc)
        svc2 = SharedService()
        svc2.install_state(state)
        self.assertEqual(svc2.trial_snapshot(tid)["text"], "LxABCy")
        self.assertEqual(svc2.preview_trial(tid)["items"][0]["inserted_text"],
                         "L")
        # dict-level import/export symmetry
        self.assertEqual(import_state(state)["trials"][tid].snapshot(),
                         svc2.trial_snapshot(tid))


class TrialHttpApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = Server().start()
        cls.base = cls.server.base_url

    @classmethod
    def tearDownClass(cls):
        cls.server.stop()

    def test_full_trial_workflow_over_http(self):
        b = self.base
        call(b, "POST", "/segments/hseg", {"text": "ABC"})
        call(b, "POST", "/scores/hs", {"text": "xy"})
        status, _ = call(b, "POST", "/scores/hs/bind",
                         {"segment_id": "hseg", "index": 1, "base_version": 0})
        self.assertEqual(status, 200)
        snap = call(b, "GET", "/scores/hs")[1]
        status, opened = call(b, "POST", "/scores/hs/trials",
                              {"client_id": "arr",
                               "base_version": snap["version"]})
        self.assertEqual(status, 200, opened)
        tid = opened["trial_id"]
        # listings
        status, listing = call(b, "GET", "/trials")
        self.assertEqual(status, 200)
        self.assertTrue(any(t["trial_id"] == tid for t in listing["trials"]))
        status, listing = call(b, "GET", "/scores/hs/trials")
        self.assertTrue(any(t["trial_id"] == tid for t in listing["trials"]))
        # edit then preview then merge
        tv = call(b, "GET", f"/scores/hs/trials/{tid}")[1]
        yid = next(c["id"] for c in tv["chars"] if c["ch"] == "y")
        status, _ = call(b, "POST", f"/scores/hs/trials/{tid}/edit",
                         {"client_id": "arr", "kind": "delete",
                          "target_ids": [yid], "count": 1})
        self.assertEqual(status, 200)
        status, preview = call(b, "POST", f"/scores/hs/trials/{tid}/preview")
        self.assertEqual(status, 200)
        item = preview["items"][0]
        self.assertTrue(item["applicable"])
        status, merged = call(b, "POST", f"/scores/hs/trials/{tid}/merge", {
            "selected": [item["item_id"]],
            "score_version": preview["score_version"],
            "trial_version": preview["trial_version"]})
        self.assertEqual(status, 200, merged)
        self.assertEqual(merged["score"]["text"], "xABC")
        # editing a closed trial is a 400
        status, body = call(b, "POST", f"/scores/hs/trials/{tid}/edit",
                            {"client_id": "arr", "kind": "insert",
                             "text": "Z", "index": 0})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], "invalid_operation")

    def test_merge_conflict_returns_409_and_keeps_trial(self):
        b = self.base
        call(b, "POST", "/scores/cs", {"text": "abc"})
        snap = call(b, "GET", "/scores/cs")[1]
        status, opened = call(b, "POST", "/scores/cs/trials",
                              {"client_id": "arr",
                               "base_version": snap["version"]})
        tid = opened["trial_id"]
        tv = call(b, "GET", f"/scores/cs/trials/{tid}")[1]
        cid = tv["chars"][-1]["id"]
        call(b, "POST", f"/scores/cs/trials/{tid}/edit",
             {"client_id": "arr", "kind": "delete",
              "target_ids": [cid], "count": 1})
        # main score deletes the same character first
        call(b, "POST", "/scores/cs/edit",
             {"client_id": "other", "kind": "delete",
              "target_ids": [cid], "count": 1,
              "base_version": snap["version"]})
        preview = call(b, "POST", f"/scores/cs/trials/{tid}/preview")[1]
        status, body = call(b, "POST", f"/scores/cs/trials/{tid}/merge", {
            "selected": [preview["items"][0]["item_id"]],
            "score_version": preview["score_version"],
            "trial_version": preview["trial_version"]})
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "merge_conflict")
        # trial retained for another preview
        status, tv = call(b, "GET", f"/scores/cs/trials/{tid}")
        self.assertEqual(status, 200)
        self.assertEqual(tv["status"], "open")

    def test_discard_removes_the_trial(self):
        b = self.base
        call(b, "POST", "/scores/ds", {"text": "ab"})
        snap = call(b, "GET", "/scores/ds")[1]
        tid = call(b, "POST", "/scores/ds/trials",
                   {"client_id": "arr",
                    "base_version": snap["version"]})[1]["trial_id"]
        status, body = call(b, "POST", f"/scores/ds/trials/{tid}/discard")
        self.assertEqual(status, 200, body)
        status, body = call(b, "GET", f"/scores/ds/trials/{tid}")
        self.assertEqual(status, 404)


if __name__ == "__main__":
    unittest.main()
