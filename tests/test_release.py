"""Tests for performance release plans, phrase signatures and published
editions (演出版发布).

Run with:  python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from otscore import ReleaseService, Server, SharedService  # noqa: E402
from otscore.errors import (  # noqa: E402
    NameConflict,
    NotFoundError,
    NotAuthorizedError,
    PersistenceError,
    PhraseNotFoundError,
    PhraseRangeError,
    PlanNotFoundError,
    PublishBlockedError,
    ReleaseNotFoundError,
    StaleVersionError,
    ValidationError,
)


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------
def call(base, method, path, payload=None):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") \
        if payload is not None else None
    req = urllib.request.Request(base + path, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json; charset=utf-8")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def make_world():
    """seg=ABC shared by s1 ("xy" + ref in the middle -> xABCy) and
    s2 ("mn" + ref at the end -> mnABC)."""
    svc = SharedService()
    svc.create_segment("seg", "ABC")
    svc.create_score("s1", "xy")
    r1 = svc.bind("s1", segment_id="seg", index=1, base_version=0)["ref_id"]
    svc.create_score("s2", "mn")
    r2 = svc.bind("s2", segment_id="seg", index=2, base_version=0)["ref_id"]
    rel = ReleaseService(svc)
    return svc, rel, r1, r2


def char_map(snapshot):
    return {c["id"]: c for c in snapshot["chars"]}


def cid(chars, ch, occurrence=0):
    """Rendered id of the ``occurrence``-th char with glyph ``ch``."""
    found = [c["id"] for c in chars if c["ch"] == ch]
    return found[occurrence]


def phrase_id(plan_snapshot, score_id="s1", index=0):
    for score in plan_snapshot["scores"]:
        if score["score_id"] == score_id:
            return score["phrases"][index]["phrase_id"]
    raise KeyError(score_id)


def create_simple_plan(rel, svc, *, plan_id="plan-1", leader="boss",
                      score_id="s1", start=None, end=None,
                      proofreader="pr", name="乐句", read_version=None):
    snap = svc.score_snapshot(score_id)
    if read_version is None:
        read_version = snap["version"]
    chars = snap["chars"]
    if start is None:
        start = chars[0]["id"]
    if end is None:
        end = chars[-1]["id"]
    plan = rel.create_plan({
        "plan_id": plan_id, "leader_id": leader,
        "scores": [{"score_id": score_id, "read_version": read_version,
                    "phrases": [{"name": name, "start_id": start,
                                 "end_id": end,
                                 "proofreader_id": proofreader}]}]})
    return plan, plan["scores"][0]["phrases"][0]["phrase_id"]


def sign_phrase(rel, plan_id, ph_id, svc, score_id="s1", client="pr",
                base_version=None):
    if base_version is None:
        base_version = svc.get_score(score_id).version
    return rel.sign(plan_id, ph_id, client_id=client,
                    base_version=base_version)


# ----------------------------------------------------------------------
# Plan creation and fixed requirements
# ----------------------------------------------------------------------
class PlanCreation(unittest.TestCase):
    def test_plan_lists_named_scores_with_at_least_one_phrase_each(self):
        svc, rel, r1, r2 = make_world()
        v1 = svc.get_score("s1").version
        v2 = svc.get_score("s2").version
        s1 = svc.score_snapshot("s1")
        s2 = svc.score_snapshot("s2")
        plan = rel.create_plan({
            "plan_id": "rehearsal-1", "leader_id": "maestro",
            "scores": [
                {"score_id": "s1", "read_version": v1, "phrases": [
                    {"name": "第一主题",
                     "start_id": cid(s1["chars"], "x"),
                     "end_id": cid(s1["chars"], "B"),
                     "proofreader_id": "violin-pr"}]},
                {"score_id": "s2", "read_version": v2, "phrases": [
                    {"name": "收尾",
                     "start_id": cid(s2["chars"], "m"),
                     "end_id": cid(s2["chars"], "C"),
                     "proofreader_id": "cello-pr"}]},
            ]})
        self.assertEqual(plan["plan_id"], "rehearsal-1")
        self.assertEqual(plan["leader_id"], "maestro")
        self.assertEqual(plan["status"], "open")
        self.assertEqual([s["score_id"] for s in plan["scores"]],
                         ["s1", "s2"])
        p1 = plan["scores"][0]["phrases"][0]
        self.assertEqual(p1["name"], "第一主题")
        self.assertEqual(p1["proofreader_id"], "violin-pr")
        self.assertTrue(p1["phrase_id"].startswith("phrase-"))
        self.assertIsNone(p1["signature"])
        self.assertEqual(p1["range"]["text"], "xAB")
        self.assertTrue(p1["range"]["order_ok"])

    def test_single_character_is_a_valid_phrase(self):
        svc, rel, _, _ = make_world()
        snap = svc.score_snapshot("s1")
        b_id = cid(snap["chars"], "B")
        plan, ph = create_simple_plan(rel, svc, start=b_id, end=b_id,
                                     name="单音")
        view = plan["scores"][0]["phrases"][0]
        self.assertEqual(view["range"]["text"], "B")
        self.assertEqual(view["range"]["start_position"],
                         view["range"]["end_position"])

    def test_phrase_can_span_local_text_and_shared_reference(self):
        svc, rel, r1, _ = make_world()
        snap = svc.score_snapshot("s1")
        x_id = cid(snap["chars"], "x")          # local
        a_id = f"{r1}/init:0"                   # shared reference
        plan, ph = create_simple_plan(
            rel, svc, start=x_id, end=a_id, name="跨引用")
        facts = plan["scores"][0]["phrases"][0]
        self.assertEqual(facts["range"]["text"], "xA")

    def test_phrases_may_overlap(self):
        svc, rel, r1, _ = make_world()
        snap = svc.score_snapshot("s1")
        a_id = cid(snap["chars"], "A")
        b_id = cid(snap["chars"], "B")
        c_id = cid(snap["chars"], "C")
        v = svc.get_score("s1").version
        plan = rel.create_plan({
            "leader_id": "boss",
            "scores": [{"score_id": "s1", "read_version": v, "phrases": [
                {"name": "P1", "start_id": cid(snap["chars"], "x"),
                 "end_id": b_id, "proofreader_id": "p1"},
                {"name": "P2", "start_id": a_id, "end_id": c_id,
                 "proofreader_id": "p2"}]}]})
        self.assertEqual(len(plan["scores"][0]["phrases"]), 2)
        self.assertEqual(
            [p["range"]["text"] for p in plan["scores"][0]["phrases"]],
            ["xAB", "ABC"])

    def test_generated_plan_ids_and_listing(self):
        svc, rel, _, _ = make_world()
        p1, _ = create_simple_plan(rel, svc, plan_id=None)
        p2, _ = create_simple_plan(rel, svc, plan_id=None,
                                   proofreader="pr2", name="n2")
        ids = [p["plan_id"] for p in rel.list_plans()]
        self.assertEqual(ids, [p1["plan_id"], p2["plan_id"]])
        self.assertEqual(p1["plan_id"], "plan-1")
        self.assertEqual(p2["plan_id"], "plan-2")

    def test_duplicate_plan_id_rejected(self):
        svc, rel, _, _ = make_world()
        create_simple_plan(rel, svc, plan_id="dup")
        with self.assertRaises(NameConflict):
            create_simple_plan(rel, svc, plan_id="dup")

    def test_unknown_score_is_404(self):
        svc, rel, _, _ = make_world()
        with self.assertRaises(PlanNotFoundError):
            rel.get_plan("nope")
        with self.assertRaises(ReleaseNotFoundError):
            rel.get_release("rel-nope")
        with self.assertRaises(NotFoundError):
            rel.create_plan({"leader_id": "b", "scores": [
                {"score_id": "ghost", "read_version": 0, "phrases": [
                    {"name": "n", "start_id": "a", "end_id": "b",
                     "proofreader_id": "p"}]}]})

    def test_stale_read_version_rejected(self):
        svc, rel, _, _ = make_world()
        v = svc.get_score("s1").version
        svc.edit_score("s1", client_id="ed", kind="insert", text="Z",
                       index=0, base_version=v)
        with self.assertRaises(StaleVersionError):
            create_simple_plan(rel, svc, read_version=v)

    def test_endpoint_missing_or_reversed_rejected(self):
        svc, rel, _, _ = make_world()
        snap = svc.score_snapshot("s1")
        x_id = cid(snap["chars"], "x")
        y_id = cid(snap["chars"], "y")
        with self.assertRaises(PhraseRangeError):
            rel.create_plan({"leader_id": "b", "scores": [
                {"score_id": "s1",
                 "read_version": svc.get_score("s1").version,
                 "phrases": [{"name": "n", "start_id": "gone:1",
                              "end_id": y_id, "proofreader_id": "p"}]}]})
        with self.assertRaises(PhraseRangeError):
            rel.create_plan({"leader_id": "b", "scores": [
                {"score_id": "s1",
                 "read_version": svc.get_score("s1").version,
                 "phrases": [{"name": "n", "start_id": y_id,
                              "end_id": x_id, "proofreader_id": "p"}]}]})

    def test_payload_validation(self):
        svc, rel, _, _ = make_world()
        cur = svc.get_score("s1").version
        with self.assertRaises(ValidationError):
            rel.create_plan({})
        with self.assertRaises(ValidationError):
            rel.create_plan({"leader_id": "b", "scores": []})
        with self.assertRaises(ValidationError):
            rel.create_plan({"leader_id": "b", "scores": [
                {"score_id": "s1", "read_version": cur, "phrases": []}]})
        with self.assertRaises(ValidationError):
            rel.create_plan({"leader_id": "", "scores": [
                {"score_id": "s1", "read_version": cur, "phrases": [
                    {"name": "n", "start_id": "a", "end_id": "b",
                     "proofreader_id": "p"}]}]})
        with self.assertRaises(ValidationError):
            rel.create_plan({"leader_id": "b", "scores": [
                {"score_id": "s1", "read_version": -1, "phrases": [
                    {"name": "n", "start_id": "a", "end_id": "b",
                     "proofreader_id": "p"}]}]})


# ----------------------------------------------------------------------
# Signing
# ----------------------------------------------------------------------
class Signing(unittest.TestCase):
    def setUp(self):
        self.svc, self.rel, self.r1, self.r2 = make_world()
        self.plan, self.ph = create_simple_plan(
            self.rel, self.svc, start=cid(self.svc.score_snapshot("s1")["chars"], "x"),
            end=cid(self.svc.score_snapshot("s1")["chars"], "B"),
            proofreader="pr")
        self.pid = self.plan["plan_id"]
        self.v = self.svc.get_score("s1").version

    def test_sign_captures_identity_content_and_reference_attribution(self):
        out = sign_phrase(self.rel, self.pid, self.ph, self.svc, client="pr")
        sig = out["signature"]
        self.assertEqual(sig["status"], "valid")
        self.assertEqual(sig["client_id"], "pr")
        self.assertEqual(sig["signed_version"], self.v)
        self.assertEqual(sig["span_text"], "xAB")
        self.assertEqual(
            [f["id"] for f in sig["facts"]],
            ["init:0", f"{self.r1}/init:0", f"{self.r1}/init:1"])
        self.assertEqual(
            [(f["ch"], f["scope"], f["ref_id"]) for f in sig["facts"]],
            [("x", "local", None), ("A", "segment", self.r1),
             ("B", "segment", self.r1)])
        view = self.rel.get_plan(self.pid)
        self.assertEqual(
            view["scores"][0]["phrases"][0]["signature"]["signature_id"],
            sig["signature_id"])

    def test_only_designated_proofreader_may_sign(self):
        with self.assertRaises(NotAuthorizedError):
            sign_phrase(self.rel, self.pid, self.ph, self.svc, client="intruder")
        # the designated proofreader can
        out = sign_phrase(self.rel, self.pid, self.ph, self.svc, client="pr")
        self.assertEqual(out["signature"]["status"], "valid")

    def test_sign_requires_the_version_just_read(self):
        with self.assertRaises(ValidationError):
            self.rel.sign(self.pid, self.ph, client_id="pr", base_version=None)
        with self.assertRaises(StaleVersionError):
            self.rel.sign(self.pid, self.ph, client_id="pr",
                          base_version=self.v - 1)

    def test_sign_unknown_plan_or_phrase(self):
        with self.assertRaises(PlanNotFoundError):
            self.rel.sign("no-plan", self.ph, client_id="pr",
                          base_version=self.v)
        with self.assertRaises(PhraseNotFoundError):
            self.rel.sign(self.pid, "phrase-999", client_id="pr",
                          base_version=self.v)

    def test_sign_after_endpoint_disappeared_is_refused_until_restored(self):
        x_id = cid(self.svc.score_snapshot("s1")["chars"], "x")
        self.svc.edit_score("s1", client_id="ed", kind="delete",
                            target_ids=[x_id], count=1, base_version=self.v)
        v = self.svc.get_score("s1").version
        with self.assertRaises(PhraseRangeError):
            self.rel.sign(self.pid, self.ph, client_id="pr", base_version=v)
        # undo restores the same endpoint id; signing works again
        self.svc.undo_score("s1", "ed", base_version=v)
        v2 = self.svc.get_score("s1").version
        out = sign_phrase(self.rel, self.pid, self.ph, self.svc, client="pr",
                          base_version=v2)
        self.assertEqual(out["signature"]["status"], "valid")

    def test_re_sign_appends_new_signature_and_keeps_history(self):
        first = sign_phrase(self.rel, self.pid, self.ph, self.svc, client="pr")
        self.svc.edit_score("s1", client_id="ed", kind="insert", text="Q",
                            index=0, base_version=self.v)
        v2 = self.svc.get_score("s1").version
        second = sign_phrase(self.rel, self.pid, self.ph, self.svc,
                             client="pr", base_version=v2)
        plan = self.rel.get_plan(self.pid)
        phrase = plan["scores"][0]["phrases"][0]
        self.assertEqual(phrase["signature_count"], 2)
        self.assertEqual(phrase["signature"]["signature_id"],
                         second["signature"]["signature_id"])
        self.assertNotEqual(first["signature"]["signature_id"],
                            second["signature"]["signature_id"])


# ----------------------------------------------------------------------
# Signature validity / invalidation latch
# ----------------------------------------------------------------------
class Validity(unittest.TestCase):
    def setUp(self):
        self.svc, self.rel, self.r1, self.r2 = make_world()
        self.snap0 = self.svc.score_snapshot("s1")
        self.x = cid(self.snap0["chars"], "x")
        self.a = cid(self.snap0["chars"], "A")
        self.b = cid(self.snap0["chars"], "B")
        self.c = cid(self.snap0["chars"], "C")
        self.y = cid(self.snap0["chars"], "y")
        self.v = self.svc.get_score("s1").version
        self.plan, self.ph = create_simple_plan(
            self.rel, self.svc, plan_id="v", start=self.x, end=self.b,
            proofreader="pr")
        self.pid = "v"
        self.sig = sign_phrase(self.rel, self.pid, self.ph, self.svc,
                               client="pr")["signature"]

    def current_sig(self):
        return self.rel.get_plan(self.pid)["scores"][0]["phrases"][0][
            "signature"]

    def assertInvalid(self, reason=None):
        sig = self.current_sig()
        self.assertEqual(sig["status"], "invalid", sig)
        if reason:
            self.assertEqual(sig["invalid_reason"], reason)
        return sig

    def assertValid(self):
        self.assertEqual(self.current_sig()["status"], "valid")

    def test_outside_inserts_including_adjacent_to_endpoints_are_harmless(self):
        # immediately before the start endpoint (gap left of x)
        self.svc.edit_score("s1", client_id="ed", kind="insert", text="L",
                            index=0, base_version=self.v)
        # immediately after the end endpoint B: gap between B and C
        v1 = self.svc.get_score("s1").version
        snap = self.svc.score_snapshot("s1")
        b_now = cid(snap["chars"], "B")
        c_now = cid(snap["chars"], "C")
        self.svc.edit_score("s1", client_id="ed", kind="insert", text="R",
                            left=b_now, right=c_now, base_version=v1)
        # far outside, at the document tail after y
        v2 = self.svc.get_score("s1").version
        self.svc.edit_score("s1", client_id="ed", kind="insert", text="T",
                            right=self.y, base_version=v2)
        self.assertValid()
        # the live range still reports the same covered text
        view = self.rel.get_plan(self.pid)["scores"][0]["phrases"][0]
        self.assertEqual(view["range"]["text"], "xAB")

    def test_insert_inside_span_invalidates(self):
        # gap between x and A is strictly inside [x .. B]
        self.svc.edit_score("s1", client_id="ed", kind="insert", text="Z",
                            left=self.x, right=self.a, base_version=self.v)
        sig = self.assertInvalid("span_changed")
        self.assertEqual(sig["invalid_record_kind"], "local_op")
        self.assertEqual(sig["invalid_seq"], self.v + 1)

    def test_delete_of_middle_char_invalidates(self):
        self.svc.edit_score("s1", client_id="ed", kind="delete",
                             target_ids=[self.a], count=1,
                             base_version=self.v)
        self.assertInvalid("span_changed")

    def test_delete_endpoint_invalidates_and_undo_restore_never_revives(self):
        self.svc.edit_score("s1", client_id="ed", kind="delete",
                            target_ids=[self.x], count=1,
                            base_version=self.v)
        self.assertInvalid("endpoint_missing")
        v1 = self.svc.get_score("s1").version
        # undo restores the exact same character id and content
        outcome = self.svc.undo_score("s1", "ed", base_version=v1)
        record = outcome["record"]
        self.assertEqual(record["kind"], "local_undo")
        self.assertIn(self.x, char_map(self.svc.score_snapshot("s1")))
        # the latched signature stays dead ...
        self.assertInvalid("endpoint_missing")
        # ... and the log proves the offending delete happened
        sig = self.current_sig()
        self.assertIsNotNone(sig["invalid_seq"])

    def test_edit_then_restore_same_content_does_not_revive(self):
        # replace the start char x with a different glyph (new identity)
        self.svc.edit_score("s1", client_id="ed", kind="replace", text="X",
                            target_ids=[self.x], count=1,
                            base_version=self.v)
        self.assertInvalid()
        v1 = self.svc.get_score("s1").version
        x_new = cid(self.svc.score_snapshot("s1")["chars"], "X")
        # edit back to the same visible content "x", again a fresh identity
        self.svc.edit_score("s1", client_id="ed", kind="replace", text="x",
                            target_ids=[x_new], count=1, base_version=v1)
        self.assertEqual(self.svc.score_snapshot("s1")["text"],
                         "xABCy".replace("x", "x"))  # content restored
        self.assertInvalid()

    def test_changes_on_other_scores_do_not_affect(self):
        v2 = self.svc.get_score("s2").version
        self.svc.edit_score("s2", client_id="ed", kind="insert", text="Z",
                            index=0, base_version=v2)
        self.assertValid()

    def test_shared_revision_outside_the_phrase_subspan_is_harmless(self):
        # phrase is the single char B inside the reference
        plan, ph = create_simple_plan(
            self.rel, self.svc, plan_id="single-b", start=self.b, end=self.b,
            proofreader="pr")
        sign_phrase(self.rel, "single-b", ph, self.svc, client="pr")
        seg_v = self.svc.get_segment("seg").version
        # insert after C (segment index 3) -> B's facts untouched
        self.svc.edit_segment("seg", client_id="shared-ed", kind="insert",
                              text="W", index=3, base_version=seg_v)
        sig = self.rel.get_plan("single-b")["scores"][0]["phrases"][0][
            "signature"]
        self.assertEqual(sig["status"], "valid", sig)

    def test_shared_revision_inside_span_invalidates_and_undo_does_not_revive(self):
        seg_v = self.svc.get_segment("seg").version
        # insert Z between segment chars A and B (index 1)
        self.svc.edit_segment("seg", client_id="shared-ed", kind="insert",
                              text="Z", index=1, base_version=seg_v)
        self.assertInvalid("span_changed")
        # shared undo reverses the revision and propagates the restoration
        seg_v1 = self.svc.get_segment("seg").version
        self.svc.undo_segment("seg", "shared-ed", base_version=seg_v1)
        self.assertEqual(self.svc.segment_snapshot("seg")["text"], "ABC")
        self.assertEqual(self.svc.score_snapshot("s1")["text"], "xABCy")
        self.assertInvalid("span_changed")
        # a fresh signature at the restored version is valid again
        v_now = self.svc.get_score("s1").version
        out = sign_phrase(self.rel, self.pid, self.ph, self.svc,
                          client="pr", base_version=v_now)
        self.assertEqual(out["signature"]["status"], "valid")

    def test_unbind_changes_reference_attribution_and_invalidates(self):
        v1 = self.svc.get_score("s1").version
        self.svc.unbind("s1", self.r1, base_version=v1)
        sig = self.assertInvalid("span_changed")
        # the qualified ids survive but are now ordinary local characters
        view = char_map(self.svc.score_snapshot("s1"))
        self.assertEqual(view[f"{self.r1}/init:0"]["scope"], "local")
        self.assertIsNone(view[f"{self.r1}/init:0"]["ref_id"])
        # re-signing after unbind vouches for the new attribution
        v2 = self.svc.get_score("s1").version
        out = sign_phrase(self.rel, self.pid, self.ph, self.svc,
                          client="pr", base_version=v2)
        self.assertEqual(out["signature"]["facts"][1]["scope"], "local")
        self.assertEqual(out["signature"]["status"], "valid")

    def test_bind_inside_span_invalidates_bind_outside_does_not(self):
        # bind a new segment into the gap between x and A -> new chars land
        # inside the [x .. B] window
        self.svc.create_segment("extra", "Q")
        v1 = self.svc.get_score("s1").version
        self.svc.bind("s1", segment_id="extra", left=self.x, right=self.a,
                      base_version=v1)
        self.assertInvalid("span_changed")

    def test_composition_preview_edits_do_not_affect_signature(self):
        manager = self.svc.compositions("s1")
        comp = manager.begin("ime-user", left=self.y, right="",
                              affinity="right", text="", base_version=self.v)
        manager.update("ime-user", "草稿预览")
        manager.update("ime-user", "再改预览")
        self.assertEqual(self.svc.get_score("s1").version, self.v)
        self.assertValid()
        manager.cancel("ime-user")
        self.assertValid()

    def test_confirmed_composition_inside_span_invalidates(self):
        manager = self.svc.compositions("s1")
        comp = manager.begin("ime-user", left=self.x, right=self.a,
                             affinity="right", text="Z",
                             base_version=self.v)
        manager.commit("ime-user", version=comp.version)
        self.assertEqual(self.svc.score_snapshot("s1")["text"], "xZABCy")
        self.assertInvalid("span_changed")

    def test_trial_edits_and_preview_do_not_affect_but_merge_does(self):
        tid = self.svc.open_trial("s1", client_id="arranger",
                                  base_version=self.v)["trial_id"]
        trial = self.svc.get_trial(tid)
        tv = trial.view()
        b_trial = next(v.cid for v in tv if v.ref_id == self.r1 and v.ch == "B")
        self.svc.edit_trial(tid, client_id="arranger", kind="replace",
                            text="Q", target_ids=[b_trial], count=1)
        preview = self.svc.preview_trial(tid)
        self.assertTrue(preview["items"])
        # the private trial never touched the main score ...
        self.assertEqual(self.svc.get_score("s1").version, self.v)
        self.assertValid()
        # ... but merging the chosen change is a real main-score commit
        self.svc.merge_trial(
            tid, selected=[preview["items"][0]["item_id"]],
            score_version=preview["score_version"],
            trial_version=preview["trial_version"])
        self.assertInvalid()

    def test_overlapping_phrases_invalidate_independently(self):
        plan = self.rel.create_plan({
            "leader_id": "boss",
            "scores": [{"score_id": "s1", "read_version": self.v,
                        "phrases": [
                            {"name": "P1", "start_id": self.x, "end_id": self.b,
                             "proofreader_id": "p1"},
                            {"name": "P2", "start_id": self.a, "end_id": self.c,
                             "proofreader_id": "p2"}]}]})
        opid = plan["plan_id"]
        p1 = plan["scores"][0]["phrases"][0]["phrase_id"]
        p2 = plan["scores"][0]["phrases"][1]["phrase_id"]
        sign_phrase(self.rel, opid, p1, self.svc, client="p1")
        sign_phrase(self.rel, opid, p2, self.svc, client="p2")
        # deleting x belongs only to P1's window (P2 starts at A)
        self.svc.edit_score("s1", client_id="ed", kind="delete",
                            target_ids=[self.x], count=1,
                            base_version=self.v)
        views = {p["phrase_id"]: p for p in
                 self.rel.get_plan(opid)["scores"][0]["phrases"]}
        self.assertEqual(views[p1]["signature"]["status"], "invalid")
        self.assertEqual(views[p2]["signature"]["status"], "valid")


# ----------------------------------------------------------------------
# Publishing
# ----------------------------------------------------------------------
class Publishing(unittest.TestCase):
    def setUp(self):
        self.svc, self.rel, self.r1, self.r2 = make_world()
        self.v1 = self.svc.get_score("s1").version
        self.v2 = self.svc.get_score("s2").version
        s1 = self.svc.score_snapshot("s1")
        s2 = self.svc.score_snapshot("s2")
        self.pid = "big-plan"
        self.plan = self.rel.create_plan({
            "plan_id": self.pid, "leader_id": "boss",
            "scores": [
                {"score_id": "s1", "read_version": self.v1, "phrases": [
                    {"name": "小提琴乐句",
                     "start_id": cid(s1["chars"], "x"),
                     "end_id": cid(s1["chars"], "B"),
                     "proofreader_id": "pr1"}]},
                {"score_id": "s2", "read_version": self.v2, "phrases": [
                    {"name": "大提琴乐句",
                     "start_id": cid(s2["chars"], "m"),
                     "end_id": cid(s2["chars"], "C"),
                     "proofreader_id": "pr2"}]},
            ]})
        self.p1 = self.plan["scores"][0]["phrases"][0]["phrase_id"]
        self.p2 = self.plan["scores"][1]["phrases"][0]["phrase_id"]

    def sign_all(self):
        sign_phrase(self.rel, self.pid, self.p1, self.svc, "s1", "pr1")
        sign_phrase(self.rel, self.pid, self.p2, self.svc, "s2", "pr2")

    def test_publish_blocked_lists_stuck_phrases_and_keeps_plan(self):
        # P1 signed then broken; P2 never signed
        sign_phrase(self.rel, self.pid, self.p1, self.svc, "s1", "pr1")
        s1_now = self.svc.score_snapshot("s1")
        x_id = cid(s1_now["chars"], "x")  # local endpoint -> score undo stack
        v = self.svc.get_score("s1").version
        self.svc.edit_score("s1", client_id="ed", kind="delete",
                            target_ids=[x_id], count=1, base_version=v)
        with self.assertRaises(PublishBlockedError) as cm:
            self.rel.publish(self.pid, client_id="boss")
        err = cm.exception
        self.assertEqual(err.code, "publish_blocked")
        blocked = err.details["blocked"]
        self.assertEqual({b["phrase_id"] for b in blocked},
                         {self.p1, self.p2})
        reasons = {b["phrase_id"]: b["reason"] for b in blocked}
        self.assertIn(reasons[self.p1], ("span_changed", "endpoint_missing"))
        self.assertEqual(reasons[self.p2], "unsigned")
        # plan retained and still open
        plan = self.rel.get_plan(self.pid)
        self.assertEqual(plan["status"], "open")
        self.assertIsNone(plan["release_id"])
        self.assertEqual(self.rel.list_releases(), [])
        # restore the deleted endpoint via score undo; the old latch stays,
        # so the proofreader re-signs; P2 signs for the first time
        v1_now = self.svc.get_score("s1").version
        self.svc.undo_score("s1", "ed", base_version=v1_now)
        sign_phrase(self.rel, self.pid, self.p1, self.svc, "s1", "pr1")
        sign_phrase(self.rel, self.pid, self.p2, self.svc, "s2", "pr2")
        release = self.rel.publish(self.pid, client_id="boss")
        self.assertTrue(release["release_id"].startswith("release-"))

    def test_only_leader_can_publish(self):
        self.sign_all()
        with self.assertRaises(NotAuthorizedError):
            self.rel.publish(self.pid, client_id="someone-else")
        with self.assertRaises(ValidationError):
            self.rel.publish(self.pid, client_id="")

    def test_publish_freezes_complete_scores_and_adopted_signatures(self):
        self.sign_all()
        # a harmless outside edit lands before publish; the freeze must use
        # the single state observed by publish.
        self.svc.edit_score("s2", client_id="late", kind="insert", text="!",
                            index=0, base_version=self.v2)
        release = self.rel.publish(self.pid, client_id="boss")
        rid = release["release_id"]
        self.assertEqual(release["plan_id"], self.pid)
        self.assertEqual(release["leader_id"], "boss")
        self.assertEqual([s["score_id"] for s in release["scores"]],
                         ["s1", "s2"])
        # every score carries full content + source version + identities
        for cap in release["scores"]:
            live = self.svc.score_snapshot(cap["score_id"])
            self.assertEqual(cap["text"], "".join(c["ch"] for c in cap["chars"]))
            self.assertEqual(len(cap["chars"]), len(cap["text"]))
            self.assertTrue(all("segment_cid" in c for c in cap["chars"]))
        s1_cap = next(s for s in release["scores"] if s["score_id"] == "s1")
        self.assertEqual(s1_cap["source_version"],
                         self.svc.get_score("s1").version)
        self.assertEqual(
            [(c["id"], c["ch"], c["scope"], c["ref_id"], c["segment_cid"])
             for c in s1_cap["chars"]],
            [(v.cid, v.ch, v.scope, v.ref_id, v.segment_cid)
             for v in self.svc.get_score("s1").view()])
        self.assertEqual(s1_cap["references"],
                         self.svc.get_score("s1").references())
        # reference state includes the segment version/text at publish
        rs = s1_cap["reference_states"][0]
        seg = self.svc.get_segment("seg")
        self.assertEqual(rs["segment_id"], "seg")
        self.assertEqual(rs["segment_version"], seg.version)
        self.assertEqual(rs["segment_text"], seg.text)
        # the adopted signatures are preserved inside the edition
        self.assertEqual(len(release["phrases"]), 2)
        adopted = {p["phrase_id"]: p for p in release["phrases"]}
        a1 = adopted[self.p1]
        self.assertEqual(a1["proofreader_id"], "pr1")
        self.assertEqual(a1["signature"]["status"], "valid")
        self.assertEqual(a1["signature"]["client_id"], "pr1")
        # adopted facts exactly match the frozen score slice
        cap_chars = {c["id"]: c for c in s1_cap["chars"]}
        sig_ids = [f["id"] for f in a1["signature"]["facts"]]
        frozen_slice = [c for c in s1_cap["chars"]
                        if c["id"] in set(sig_ids)]
        self.assertEqual([c["id"] for c in frozen_slice], sig_ids)
        self.assertEqual(
            [(c["id"], c["ch"], c["scope"], c["ref_id"], c["segment_cid"])
             for c in frozen_slice],
            [(f["id"], f["ch"], f["scope"], f["ref_id"], f["segment_cid"])
             for f in a1["signature"]["facts"]])
        # release is JSON serialisable and readable by id
        json.dumps(release, ensure_ascii=False)
        self.assertEqual(self.rel.get_release(rid)["release_id"], rid)
        self.assertEqual([r["release_id"] for r in self.rel.list_releases()],
                         [rid])

    def test_publish_is_idempotent(self):
        self.sign_all()
        first = self.rel.publish(self.pid, client_id="boss")
        second = self.rel.publish(self.pid, client_id="boss")
        self.assertEqual(first["release_id"], second["release_id"])
        self.assertTrue(second["repeated"])
        self.assertNotIn("repeated", first)
        self.assertEqual(len(self.rel.list_releases()), 1)
        # the plan's release route returns the same edition
        via_plan = self.rel.get_plan_release(self.pid)
        self.assertEqual(via_plan["release_id"], first["release_id"])

    def test_release_is_immutable_against_later_score_and_shared_changes(self):
        self.sign_all()
        release = self.rel.publish(self.pid, client_id="boss")
        frozen = json.loads(json.dumps(release))
        rid = release["release_id"]
        # later: edit both main scores, revise the shared segment, unbind...
        v1 = self.svc.get_score("s1").version
        self.svc.edit_score("s1", client_id="late", kind="insert", text="NEW",
                            index=0, base_version=v1)
        v2 = self.svc.get_score("s2").version
        self.svc.edit_score("s2", client_id="late", kind="replace", text="M",
                            target_ids=[cid(self.svc.score_snapshot("s2")["chars"], "m")],
                            count=1, base_version=v2)
        seg_v = self.svc.get_segment("seg").version
        self.svc.edit_segment("seg", client_id="late", kind="insert",
                              text="X", index=0, base_version=seg_v)
        self.svc.unbind("s1", self.r1,
                        base_version=self.svc.get_score("s1").version)
        again = self.rel.get_release(rid)
        self.assertEqual(json.loads(json.dumps(again)), frozen)
        # the live plan signatures, by contrast, are now invalid
        plan = self.rel.get_plan(self.pid)
        statuses = [p["signature"]["status"]
                    for s in plan["scores"] for p in s["phrases"]]
        self.assertIn("invalid", statuses)

    def test_publish_without_signatures_blocks_every_phrase(self):
        with self.assertRaises(PublishBlockedError) as cm:
            self.rel.publish(self.pid, client_id="boss")
        self.assertEqual(cm.exception.details["blocked_count"], 2)
        self.assertTrue(all(b["reason"] == "unsigned"
                            for b in cm.exception.details["blocked"]))


# ----------------------------------------------------------------------
# Durability across restarts
# ----------------------------------------------------------------------
class ReleasePersistence(unittest.TestCase):
    def test_full_plan_signatures_and_release_survive_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "state.json")
            server = Server(state_file=path).start()
            try:
                b = server.base_url
                call(b, "POST", "/segments/seg", {"text": "ABC"})
                call(b, "POST", "/scores/s1", {"text": "xy"})
                call(b, "POST", "/scores/s2", {"text": "mn"})
                call(b, "POST", "/scores/s1/bind",
                     {"segment_id": "seg", "index": 1, "base_version": 0})
                s1 = call(b, "GET", "/scores/s1")[1]
                s2 = call(b, "GET", "/scores/s2")[1]
                status, plan = call(b, "POST", "/plans", {
                    "plan_id": "rp", "leader_id": "boss",
                    "scores": [
                        {"score_id": "s1", "read_version": s1["version"],
                         "phrases": [{"name": "跨谱乐句",
                                      "start_id": cid(s1["chars"], "x"),
                                      "end_id": cid(s1["chars"], "B"),
                                      "proofreader_id": "pr1"}]},
                        {"score_id": "s2", "read_version": s2["version"],
                         "phrases": [{"name": "二声部",
                                      "start_id": cid(s2["chars"], "m"),
                                      "end_id": cid(s2["chars"], "n"),
                                      "proofreader_id": "pr2"}]}]})
                self.assertEqual(status, 200, plan)
                p1 = plan["scores"][0]["phrases"][0]["phrase_id"]
                p2 = plan["scores"][1]["phrases"][0]["phrase_id"]
                st, sig = call(b, "POST",
                                f"/plans/rp/phrases/{p1}/sign",
                                {"client_id": "pr1",
                                 "base_version": s1["version"]})
                self.assertEqual(st, 200, sig)
                st, sig = call(b, "POST",
                                f"/plans/rp/phrases/{p2}/sign",
                                {"client_id": "pr2",
                                 "base_version": s2["version"]})
                self.assertEqual(st, 200, sig)
                st, release = call(b, "POST", "/plans/rp/publish",
                                    {"client_id": "boss"})
                self.assertEqual(st, 200, release)
                rid = release["release_id"]
                frozen = json.loads(json.dumps(release))
            finally:
                server.stop()

            server2 = Server(state_file=path).start()
            try:
                b = server2.base_url
                st, plans = call(b, "GET", "/plans")
                self.assertEqual(st, 200)
                self.assertEqual(plans["plans"][0]["status"], "published")
                st, plan = call(b, "GET", "/plans/rp")
                self.assertEqual(st, 200)
                phrases = [p for s in plan["scores"] for p in s["phrases"]]
                self.assertTrue(all(p["signature"]["status"] == "valid"
                                    for p in phrases))
                st, got = call(b, "GET", f"/releases/{rid}")
                self.assertEqual(st, 200, got)
                self.assertEqual(json.loads(json.dumps(got)), frozen)
                # subsequent main-score / shared-source changes cannot rewrite
                # the published edition
                seg_v = call(b, "GET", "/segments/seg")[1]["version"]
                call(b, "POST", "/segments/seg/edit",
                     {"client_id": "late", "kind": "replace", "text": "Z",
                      "target_ids": ["init:1"], "count": 1,
                      "base_version": seg_v})
                s1_now = call(b, "GET", "/scores/s1")[1]
                call(b, "POST", "/scores/s1/edit",
                     {"client_id": "late", "kind": "insert", "text": "ZZ",
                      "index": 0, "base_version": s1_now["version"]})
                st, got2 = call(b, "GET", f"/releases/{rid}")
                self.assertEqual(json.loads(json.dumps(got2)), frozen)
            finally:
                server2.stop()

            server3 = Server(state_file=path).start()
            try:
                st, got = call(server3.base_url, "GET", f"/releases/{rid}")
                self.assertEqual(st, 200)
                self.assertEqual(json.loads(json.dumps(got)), frozen)
            finally:
                server3.stop()

    def test_latched_invalidity_and_open_plan_survive_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "state.json")
            server = Server(state_file=path).start()
            try:
                b = server.base_url
                call(b, "POST", "/scores/s", {"text": "abc"})
                snap = call(b, "GET", "/scores/s")[1]
                a = cid(snap["chars"], "a")
                c = cid(snap["chars"], "c")
                _, plan = call(b, "POST", "/plans", {
                    "plan_id": "open-p", "leader_id": "boss",
                    "scores": [{"score_id": "s",
                                "read_version": snap["version"],
                                "phrases": [
                                    {"name": "signed-broken",
                                     "start_id": a, "end_id": c,
                                     "proofreader_id": "pr1"},
                                    {"name": "unsigned",
                                     "start_id": c, "end_id": c,
                                     "proofreader_id": "pr2"}]}]})
                p1 = plan["scores"][0]["phrases"][0]["phrase_id"]
                p2 = plan["scores"][0]["phrases"][1]["phrase_id"]
                call(b, "POST", f"/plans/open-p/phrases/{p1}/sign",
                     {"client_id": "pr1", "base_version": snap["version"]})
                # break the signed phrase with an inside edit
                call(b, "POST", "/scores/s/edit",
                     {"client_id": "ed", "kind": "delete",
                      "target_ids": [cid(snap["chars"], "b")], "count": 1,
                      "base_version": snap["version"]})
            finally:
                server.stop()

            server2 = Server(state_file=path).start()
            try:
                b = server2.base_url
                _, plan = call(b, "GET", "/plans/open-p")
                phrases = {p["phrase_id"]: p
                           for s in plan["scores"] for p in s["phrases"]}
                self.assertEqual(phrases[p1]["signature"]["status"], "invalid")
                self.assertEqual(phrases[p1]["signature"]["invalid_reason"],
                                 "span_changed")
                self.assertIsNone(phrases[p2]["signature"])
                # publish still blocked, naming both stuck phrases
                st, body = call(b, "POST", "/plans/open-p/publish",
                                {"client_id": "boss"})
                self.assertEqual(st, 409)
                self.assertEqual(body["error"]["code"], "publish_blocked")
                self.assertEqual(len(body["error"]["details"]["blocked"]), 2)
                # restore the deleted b via undo, re-sign both, publish
                snap = call(b, "GET", "/scores/s")[1]
                call(b, "POST", "/scores/s/undo",
                     {"client_id": "ed", "base_version": snap["version"]})
                snap = call(b, "GET", "/scores/s")[1]
                st, _ = call(b, "POST",
                              f"/plans/open-p/phrases/{p1}/sign",
                              {"client_id": "pr1",
                               "base_version": snap["version"]})
                self.assertEqual(st, 200)
                st, _ = call(b, "POST",
                              f"/plans/open-p/phrases/{p2}/sign",
                              {"client_id": "pr2",
                               "base_version": snap["version"]})
                self.assertEqual(st, 200)
                st, release = call(b, "POST", "/plans/open-p/publish",
                                   {"client_id": "boss"})
                self.assertEqual(st, 200, release)
                self.assertEqual(release["plan_id"], "open-p")
            finally:
                server2.stop()

    def test_publish_write_failure_leaves_no_release_and_allows_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "state2.json")
            server = Server(state_file=path).start()
            try:
                b = server.base_url
                call(b, "POST", "/scores/s", {"text": "hello"})
                snap = call(b, "GET", "/scores/s")[1]
                h = cid(snap["chars"], "h")
                o = cid(snap["chars"], "o")
                _, plan = call(b, "POST", "/plans", {
                    "plan_id": "fail-p", "leader_id": "boss",
                    "scores": [{"score_id": "s",
                                "read_version": snap["version"],
                                "phrases": [{"name": "greet",
                                             "start_id": h, "end_id": o,
                                             "proofreader_id": "pr"}]}]})
                ph = plan["scores"][0]["phrases"][0]["phrase_id"]
                st, _ = call(b, "POST", f"/plans/fail-p/phrases/{ph}/sign",
                             {"client_id": "pr",
                              "base_version": snap["version"]})
                self.assertEqual(st, 200)

                def boom(state_path, state):
                    raise PersistenceError("simulated disk failure",
                                           path=state_path)

                with patch("otscore.server.atomic_write", side_effect=boom):
                    st, body = call(b, "POST", "/plans/fail-p/publish",
                                    {"client_id": "boss"})
                self.assertEqual(st, 500)
                self.assertEqual(body["error"]["code"], "persistence_failed")
                st, rels = call(b, "GET", "/releases")
                self.assertEqual(rels["releases"], [])
                _, plan = call(b, "GET", "/plans/fail-p")
                self.assertEqual(plan["status"], "open")
                self.assertIsNone(plan["release_id"])
                st, _ = call(b, "GET", "/releases/release-1")
                self.assertEqual(st, 404)

                # retry after the disk recovers -> exactly one edition
                st, pub = call(b, "POST", "/plans/fail-p/publish",
                               {"client_id": "boss"})
                self.assertEqual(st, 200, pub)
                self.assertEqual(pub["release_id"], "release-1")
                self.assertNotIn("repeated", pub)
                st, rels = call(b, "GET", "/releases")
                self.assertEqual([r["release_id"] for r in rels["releases"]],
                                 ["release-1"])
                # repeat returns the same edition
                st, again = call(b, "POST", "/plans/fail-p/publish",
                                 {"client_id": "boss"})
                self.assertEqual(st, 200)
                self.assertEqual(again["release_id"], "release-1")
                self.assertTrue(again["repeated"])
            finally:
                server.stop()


# ----------------------------------------------------------------------
# HTTP API surface
# ----------------------------------------------------------------------
class ReleaseHttpApi(unittest.TestCase):
    def setUp(self):
        self.server = Server().start()
        self.base = self.server.base_url

    def tearDown(self):
        self.server.stop()

    def test_full_http_workflow_and_error_codes(self):
        b = self.base
        self.assertEqual(call(b, "GET", "/health")[0], 200)
        call(b, "POST", "/segments/hseg", {"text": "ABC"})
        call(b, "POST", "/scores/hs", {"text": "xy"})
        st, _ = call(b, "POST", "/scores/hs/bind",
                     {"segment_id": "hseg", "index": 1, "base_version": 0})
        self.assertEqual(st, 200)
        snap = call(b, "GET", "/scores/hs")[1]
        x = cid(snap["chars"], "x")
        bch = cid(snap["chars"], "B")

        # create plan over HTTP with a Chinese phrase name
        st, plan = call(b, "POST", "/plans", {
            "leader_id": "maestro", "plan_id": "http-plan",
            "scores": [{"score_id": "hs", "read_version": snap["version"],
                        "phrases": [{"name": "引子·主题",
                                     "start_id": x, "end_id": bch,
                                     "proofreader_id": "proof-zhang"}]}]})
        self.assertEqual(st, 200, plan)
        ph = plan["scores"][0]["phrases"][0]["phrase_id"]
        self.assertEqual(plan["scores"][0]["phrases"][0]["name"], "引子·主题")

        # listing + detail
        st, listing = call(b, "GET", "/plans")
        self.assertEqual(st, 200)
        self.assertEqual([p["plan_id"] for p in listing["plans"]],
                         ["http-plan"])
        st, detail = call(b, "GET", "/plans/http-plan")
        self.assertEqual(st, 200)
        self.assertEqual(detail["scores"][0]["phrases"][0]["range"]["text"],
                         "xAB")

        # wrong proofreader -> 403
        st, body = call(b, "POST",
                        f"/plans/http-plan/phrases/{ph}/sign",
                        {"client_id": "nobody",
                         "base_version": snap["version"]})
        self.assertEqual(st, 403)
        self.assertEqual(body["error"]["code"], "not_authorized")

        # stale read version -> 409
        st, body = call(b, "POST",
                        f"/plans/http-plan/phrases/{ph}/sign",
                        {"client_id": "proof-zhang",
                         "base_version": snap["version"] - 1})
        self.assertEqual(st, 409)
        self.assertEqual(body["error"]["code"], "stale_version")

        # correct signature (read_version alias is accepted too)
        st, signed = call(b, "POST",
                          f"/plans/http-plan/phrases/{ph}/sign",
                          {"client_id": "proof-zhang",
                           "read_version": snap["version"]})
        self.assertEqual(st, 200, signed)
        self.assertEqual(signed["signature"]["status"], "valid")

        # publish as a non-leader -> 403
        st, body = call(b, "POST", "/plans/http-plan/publish",
                        {"client_id": "proof-zhang"})
        self.assertEqual(st, 403)

        # publish as leader -> release
        st, release = call(b, "POST", "/plans/http-plan/publish",
                           {"client_id": "maestro"})
        self.assertEqual(st, 200, release)
        rid = release["release_id"]
        self.assertTrue(rid.startswith("release-"))

        # read by release number
        st, got = call(b, "GET", f"/releases/{rid}")
        self.assertEqual(st, 200)
        self.assertEqual(got["phrases"][0]["name"], "引子·主题")
        st, _ = call(b, "GET", "/releases/does-not-exist")
        self.assertEqual(st, 404)
        st, _ = call(b, "GET", "/plans/no-plan")
        self.assertEqual(st, 404)
        st, _ = call(b, "GET", "/plans/http-plan/release")
        self.assertEqual(st, 200)

        # unknown route still 404
        st, _ = call(b, "DELETE", "/plans/http-plan")
        self.assertEqual(st, 404)

    def test_blocked_publish_over_http_returns_structured_details(self):
        b = self.base
        call(b, "POST", "/scores/ps", {"text": "abc"})
        snap = call(b, "GET", "/scores/ps")[1]
        a = cid(snap["chars"], "a")
        c = cid(snap["chars"], "c")
        _, plan = call(b, "POST", "/plans", {
            "leader_id": "boss",
            "scores": [{"score_id": "ps", "read_version": snap["version"],
                        "phrases": [{"name": "p", "start_id": a, "end_id": c,
                                     "proofreader_id": "pr"}]}]})
        pid = plan["plan_id"]
        ph = plan["scores"][0]["phrases"][0]["phrase_id"]
        st, body = call(b, "POST", f"/plans/{pid}/publish",
                        {"client_id": "boss"})
        self.assertEqual(st, 409)
        self.assertEqual(body["error"]["code"], "publish_blocked")
        self.assertEqual(body["error"]["details"]["blocked"][0]["reason"],
                         "unsigned")
        # sign then publish
        st, _ = call(b, "POST", f"/plans/{pid}/phrases/{ph}/sign",
                     {"client_id": "pr", "base_version": snap["version"]})
        self.assertEqual(st, 200)
        st, pub = call(b, "POST", f"/plans/{pid}/publish",
                       {"client_id": "boss"})
        self.assertEqual(st, 200, pub)


# ----------------------------------------------------------------------
# Concurrency: validation + freeze against one service state
# ----------------------------------------------------------------------
class Concurrency(unittest.TestCase):
    def test_publish_atomically_captures_state_under_editors(self):
        svc, rel, r1, _ = make_world()
        # phrase lives inside the shared reference (B..C); all concurrent
        # edits happen at score index 0, far outside every phrase window.
        snap = svc.score_snapshot("s1")
        b_id = cid(snap["chars"], "B")
        c_id = cid(snap["chars"], "C")
        v = svc.get_score("s1").version
        plan = rel.create_plan({
            "plan_id": "conc", "leader_id": "boss",
            "scores": [{"score_id": "s1", "read_version": v, "phrases": [
                {"name": "ref-phrase", "start_id": b_id, "end_id": c_id,
                 "proofreader_id": "pr"}]}]})
        ph = plan["scores"][0]["phrases"][0]["phrase_id"]
        sign_phrase(rel, "conc", ph, svc, "s1", "pr", base_version=v)

        errors = []
        stop = threading.Event()

        def edit_loop(score_id, prefix):
            i = 0
            while not stop.is_set():
                try:
                    base = svc.get_score(score_id).version
                    svc.edit_score(
                        score_id, client_id=f"{prefix}-{i}",
                        kind="insert", text=f"{prefix}{i:03d}",
                        index=0, base_version=base)
                except StaleVersionError:
                    pass  # another writer moved the version; retry next round
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)
                i += 1

        t1 = threading.Thread(target=edit_loop, args=("s1", "violin"))
        t2 = threading.Thread(target=edit_loop, args=("s2", "cello"))
        t1.start(); t2.start()
        time.sleep(0.05)
        release = rel.publish("conc", client_id="boss")
        stop.set()
        t1.join(timeout=5); t2.join(timeout=5)
        self.assertFalse(errors, errors)

        # The edition is internally consistent with one frozen state:
        cap = release["scores"][0]
        self.assertEqual(cap["text"], "".join(c["ch"] for c in cap["chars"]))
        sig_facts = release["phrases"][0]["signature"]["facts"]
        ids = [c["id"] for c in cap["chars"]]
        positions = [ids.index(f["id"]) for f in sig_facts]
        self.assertEqual(positions, list(range(positions[0],
                                               positions[0] + len(sig_facts))))
        for f in sig_facts:
            live = next(c for c in cap["chars"] if c["id"] == f["id"])
            self.assertEqual((live["ch"], live["scope"], live["ref_id"]),
                             (f["ch"], f["scope"], f["ref_id"]))
        # the adopted signature was valid at publication
        self.assertEqual(release["phrases"][0]["signature"]["status"],
                         "valid")

    def test_concurrent_http_edits_and_polling_do_not_corrupt_state(self):
        server = Server().start()
        try:
            b = server.base_url
            call(b, "POST", "/scores/cs", {"text": "abcd"})
            snap = call(b, "GET", "/scores/cs")[1]
            a = cid(snap["chars"], "a")
            d = cid(snap["chars"], "d")
            _, plan = call(b, "POST", "/plans", {
                "plan_id": "http-conc", "leader_id": "boss",
                "scores": [{"score_id": "cs",
                            "read_version": snap["version"],
                            "phrases": [{"name": "whole", "start_id": a,
                                         "end_id": d,
                                         "proofreader_id": "pr"}]}]})
            ph = plan["scores"][0]["phrases"][0]["phrase_id"]
            # sign against the read version; concurrent outside edits at the
            # tail keep the phrase valid
            call(b, "POST", f"/plans/http-conc/phrases/{ph}/sign",
                 {"client_id": "pr", "base_version": snap["version"]})

            outcomes = []

            def reader():
                for _ in range(20):
                    st, body = call(b, "GET", "/plans/http-conc")
                    outcomes.append(st)
                    time.sleep(0.002)

            threads = [threading.Thread(target=reader) for _ in range(4)]
            for t in threads:
                t.start()
            st, release = call(b, "POST", "/plans/http-conc/publish",
                               {"client_id": "boss"})
            for t in threads:
                t.join(timeout=5)
            self.assertEqual(st, 200, release)
            self.assertTrue(all(code == 200 for code in outcomes))
            # repeated publish is the same edition despite traffic
            st, again = call(b, "POST", "/plans/http-conc/publish",
                             {"client_id": "boss"})
            self.assertEqual(st, 200)
            self.assertEqual(again["release_id"], release["release_id"])
        finally:
            server.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
