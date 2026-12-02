"""Trial drafts (试编稿): scratch copies of a named score for selective merge.

A *trial* is opened from one named score at the score's current version.  It is
a fully private, independently editable copy of the score as it was at that
moment:

* editing the trial never changes the main score or a shared segment, and the
  main score keeps changing while the trial is open;
* the trial renders every reference from a *snapshot* of the segment captured
  at opening time, so later shared revisions never carry into the trial;
* the trial has its own monotonic version and supports ordinary local text
  edits and trial edits inside one reference, using the same reference
  boundary classification as the main edit entry point.  Every reference keeps
  at least one of its original characters (an edit that would empty a
  reference is rejected with :class:`ReferenceConflict`).

Change induction and previews
-----------------------------
A preview (:meth:`TrialDoc.preview`) compares the trial against the *character
identity sequence* captured at opening and lists the *net* changes so far:

* ordinary local text changes are split into hunks by surviving original
  characters and reference boundaries; each hunk is one item;
* every rewritten reference is one item of its own;
* new characters that were inserted and later deleted do not count; replacing
  original characters with literal-identical new characters still counts,
  because identity, not glyphs, drives the induction.

Each item is evaluated against the *current* main score:

* a local delete/replace item applies only when its target characters are
  still local and still contiguous in their original order;
* a pure local insert applies only when its opening-time left and right
  neighbours are still adjacent in the main score (the document edges follow
  the same rule);
* a reference rewrite applies only when the same reference is still connected
  and its rendered identity sequence is exactly the one captured at opening.

Merging (:func:`merge_into_score`) applies a chosen subset of the previewed
items as **one** score commit.  A reference rewrite is applied by detaching
that one reference into local characters (other references to the same
segment stay connected) and applying the trial's text while keeping the
identities of the characters the trial left untouched.  A trial merge is never
placed on the ordinary per-user undo stack.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from .document import OpKind, _sanitize
from .errors import (
    AnchorError,
    MergeConflict,
    ReferenceConflict,
    StaleVersionError,
    ValidationError,
)


# ----------------------------------------------------------------------
# Trial data model
# ----------------------------------------------------------------------
@dataclass
class DraftChar:
    """One character living inside a trial.

    ``origin`` is ``"base"`` for a character inherited from the opening
    snapshot (its ``cid`` is the rendered main-score id) and ``"new"`` for a
    character created by a trial edit.  ``ref_id`` is the owning reference for
    characters inside a reference region, and ``None`` for local characters.
    """

    cid: str
    ch: str
    origin: str                 # "base" | "new"
    ref_id: Optional[str] = None
    client_id: str = "trial"


@dataclass
class DraftRef:
    """A reference region inside a trial, rendered from a frozen snapshot."""

    ref_id: str
    segment_id: str
    # frozen rendered content at opening time: (qualified cid, char)
    snapshot: List[Tuple[str, str]]

    def to_dict(self) -> dict:
        return {"ref_id": self.ref_id, "segment_id": self.segment_id,
                "snapshot": [[cid, ch] for cid, ch in self.snapshot]}


@dataclass
class DraftView:
    cid: str
    ch: str
    ref_id: Optional[str]
    origin: str


@dataclass
class TrialState:
    """Everything about one trial, including its durable bookkeeping."""

    trial_id: str
    score_id: str
    client_id: str
    base_score_version: int
    version: int
    items: List[object] = field(default_factory=list)
    refs: Dict[str, DraftRef] = field(default_factory=dict)
    # flat rendered view at opening time: (cid, ch, ref_id or None)
    base_view: List[Tuple[str, str, Optional[str]]] = field(default_factory=list)
    status: str = "open"                    # "open" | "merged"
    merged_into_version: Optional[int] = None
    merge_record: Optional[dict] = None
    counters: Dict[str, int] = field(default_factory=lambda: {"char": 0})


class TrialDoc:
    """The editable, private copy of one score's opening snapshot."""

    def __init__(self, state: TrialState):
        self.state = state
        self._text_map: Optional[Dict[str, str]] = None
        self._rebuild_view()

    # -- construction ---------------------------------------------------
    @classmethod
    def open(cls, trial_id: str, score, client_id: str) -> "TrialDoc":
        snapshot = score.snapshot()
        items: List[object] = []
        refs: Dict[str, DraftRef] = {}
        base_view: List[Tuple[str, str, Optional[str]]] = []
        # The rendered view follows score-item order; group each reference's
        # rendered run into one frozen DraftRef and keep locals as DraftChar.
        view = score.view()
        i = 0
        while i < len(view):
            v = view[i]
            if v.ref_id is None:
                items.append(DraftChar(cid=v.cid, ch=v.ch, origin="base"))
                base_view.append((v.cid, v.ch, None))
                i += 1
                continue
            ref_id = v.ref_id
            node = score.ref_node(ref_id)
            rendered: List[Tuple[str, str]] = []
            while i < len(view) and view[i].ref_id == ref_id:
                rendered.append((view[i].cid, view[i].ch))
                base_view.append((view[i].cid, view[i].ch, ref_id))
                i += 1
            ref = DraftRef(ref_id=ref_id, segment_id=node.segment_id,
                           snapshot=rendered)
            refs[ref_id] = ref
            items.append(ref)
        state = TrialState(
            trial_id=trial_id, score_id=score.score_id, client_id=client_id,
            base_score_version=snapshot["version"], version=1,
            items=items, refs=refs, base_view=base_view)
        return cls(state)

    # -- basic state ----------------------------------------------------
    @property
    def version(self) -> int:
        return self.state.version

    @property
    def text(self) -> str:
        return "".join(v.ch for v in self._view)

    @property
    def length(self) -> int:
        return len(self._view)

    def view(self) -> List[DraftView]:
        return list(self._view)

    def chars(self) -> List[dict]:
        return [{"id": v.cid, "ch": v.ch, "ref_id": v.ref_id,
                 "origin": v.origin} for v in self._view]

    def references(self) -> List[dict]:
        return [{"ref_id": r.ref_id, "segment_id": r.segment_id}
                for r in self.state.items if isinstance(r, DraftRef)]

    def snapshot(self) -> dict:
        return {
            "trial_id": self.state.trial_id,
            "score_id": self.state.score_id,
            "client_id": self.state.client_id,
            "status": self.state.status,
            "version": self.state.version,
            "base_score_version": self.state.base_score_version,
            "text": self.text,
            "chars": self.chars(),
            "references": self.references(),
            "merged_into_version": self.state.merged_into_version,
        }

    def _rebuild_view(self) -> None:
        self._view: List[DraftView] = []
        self._view_pos: Dict[str, int] = {}
        self._char_by_id: Dict[str, DraftChar] = {}
        for item in self.state.items:
            if isinstance(item, DraftRef):
                for cid, ch in item.snapshot:
                    self._view_pos[cid] = len(self._view)
                    self._view.append(DraftView(cid, ch, item.ref_id, "base"))
            else:
                self._char_by_id[item.cid] = item
                self._view_pos[item.cid] = len(self._view)
                self._view.append(DraftView(item.cid, item.ch, item.ref_id,
                                            item.origin))

    def position_of(self, cid: str) -> Optional[int]:
        return self._view_pos.get(cid)

    def id_at(self, index: int) -> Optional[str]:
        if 0 <= index < len(self._view):
            return self._view[index].cid
        return None

    def neighbour_ids(self, index: int) -> Tuple[str, str]:
        if not isinstance(index, int) or isinstance(index, bool) \
                or index < 0 or index > len(self._view):
            raise AnchorError("position outside the trial", index=index)
        left = self._view[index - 1].cid if index > 0 else ""
        right = self._view[index].cid if index < len(self._view) else ""
        return left, right

    def _raw_index_at(self, p: int) -> int:
        """Raw ``state.items`` index for inserting a local item at view gap p."""
        if p == len(self._view):
            return len(self.state.items)
        v = self._view[p]
        if v.ref_id is None:
            target = self._char_by_id[v.cid]
            return self.state.items.index(target)
        return self.state.items.index(self.state.refs[v.ref_id])

    # -- id generation --------------------------------------------------
    def _new_ids(self, n: int) -> List[str]:
        out = []
        for _ in range(n):
            self.state.counters["char"] += 1
            out.append(f"trial:{self.state.counters['char']}")
        return out

    def _bump(self) -> None:
        self.state.version += 1
        self._text_map = None
        self._rebuild_view()

    # ------------------------------------------------------------------
    # Resolution (mirrors ScoreDoc over the trial's own rendered view)
    # ------------------------------------------------------------------
    def _resolve_gap(self, left, right, index, affinity, context) -> int:
        length = len(self._view)
        if left or right:
            lp = self._view_pos.get(left) if left else None
            rp = self._view_pos.get(right) if right else None
            if left and lp is None:
                raise AnchorError(
                    f"{context}: the left anchor is gone from the trial",
                    left=left, right=right)
            if right and rp is None:
                raise AnchorError(
                    f"{context}: the right anchor is gone from the trial",
                    left=left, right=right)
            if left and right:
                if rp <= lp:
                    raise AnchorError(f"{context}: the anchors are out of order",
                                      left=left, right=right)
                if rp == lp + 1:
                    return rp
                return lp + 1 if affinity == "left" else rp
            if right:
                return 0 if affinity == "left" else rp
            return lp + 1 if affinity == "left" else length
        if index is None:
            return length
        if not isinstance(index, int) or isinstance(index, bool):
            raise ValidationError("index must be an integer", index=index)
        if index < 0 or index > length:
            raise AnchorError("insert index is outside the trial",
                              index=index, length=length)
        return index

    def _resolve_span(self, target_ids, left, right, index, count,
                      expect_text) -> int:
        if target_ids:
            seen = set()
            positions = []
            gone = []
            for cid in target_ids:
                if not isinstance(cid, str):
                    raise ValidationError("target_ids must be string ids")
                if cid in seen:
                    raise ValidationError("target_ids contains duplicates", id=cid)
                seen.add(cid)
                p = self._view_pos.get(cid)
                if p is None:
                    gone.append(cid)
                else:
                    positions.append(p)
            if gone:
                raise AnchorError(
                    "some characters this edit targets are not in the trial",
                    missing=gone)
            start = min(positions)
            if positions != list(range(start, start + count)):
                raise AnchorError("the targeted characters are not contiguous",
                                  index=start)
            return start
        if left and right:
            lp = self._view_pos.get(left)
            rp = self._view_pos.get(right)
            if lp is None or rp is None:
                raise AnchorError("an edit anchor is not in the trial",
                                  left=left, right=right)
            if rp < lp + 1:
                raise AnchorError("the edit anchors are out of order",
                                  left=left, right=right)
            if rp - lp - 1 != count:
                raise AnchorError(
                    "the selection between the anchors changed",
                    left=left, right=right, expected_count=count,
                    actual_count=rp - lp - 1)
            return lp + 1
        if left:
            lp = self._view_pos.get(left)
            if lp is None:
                raise AnchorError("the edit anchor is not in the trial", left=left)
            p = lp + 1
        elif right:
            rp = self._view_pos.get(right)
            if rp is None:
                raise AnchorError("the edit anchor is not in the trial", right=right)
            p = rp - count
            if p < 0:
                raise AnchorError("the text before the anchor is too short",
                                  right=right, count=count)
        else:
            if index is None:
                raise ValidationError("the edit needs anchors, target_ids or an index")
            if not isinstance(index, int) or isinstance(index, bool):
                raise ValidationError("index must be an integer", index=index)
            p = index
        if p < 0 or p + count > len(self._view):
            raise AnchorError("the edit range is outside the trial",
                              index=p, count=count)
        return p

    def _classify_gap(self, p: int):
        left_v = self._view[p - 1] if p > 0 else None
        right_v = self._view[p] if p < len(self._view) else None
        if left_v is not None and right_v is not None \
                and left_v.ref_id is not None \
                and left_v.ref_id == right_v.ref_id:
            return "reference", self.state.refs[left_v.ref_id]
        return "local", None

    def _classify_span(self, p: int, count: int):
        chars = self._view[p:p + count]
        ref_ids = {v.ref_id for v in chars if v.ref_id is not None}
        if not ref_ids:
            return "local", None, [v.cid for v in chars]
        if len(ref_ids) == 1 and all(v.ref_id is not None for v in chars):
            return "reference", self.state.refs[next(iter(ref_ids))], \
                [v.cid for v in chars]
        raise ReferenceConflict(
            "the edit crosses a reference boundary or touches more than one "
            "shared segment; split it into local and per-reference edits",
            ref_ids=sorted(r for r in ref_ids if r))

    def _raw_index_at(self, p: int) -> int:
        """Raw ``state.items`` index for inserting a local item at view gap p."""
        if p == len(self._view):
            return len(self.state.items)
        v = self._view[p]
        if v.ref_id is None:
            target = self._char_by_id[v.cid]
            return self.state.items.index(target)
        return self.state.items.index(self.state.refs[v.ref_id])

    # ------------------------------------------------------------------
    # Editing
    # ------------------------------------------------------------------
    def edit(self, *, client_id: str, kind, text: str = "",
             index=None, left=None, right=None, affinity="right",
             count=None, target_ids=None, expect_text=None) -> dict:
        if not client_id or not isinstance(client_id, str):
            raise ValidationError("client_id must be a non-empty string")
        if self.state.status != "open":
            raise ValidationError("this trial is closed and can no longer be edited")
        kind = _as_kind(kind)
        _sanitize(text or "")
        if kind is OpKind.REPLACE and text == "":
            kind = OpKind.DELETE
        if kind is OpKind.INSERT:
            if not text:
                raise ValidationError("insert text must not be empty")
            p = self._resolve_gap(left or "", right or "", index, affinity,
                                  "insert")
            scope, ref = self._classify_gap(p)
            if scope == "local":
                ids = self._new_ids(len(text))
                recs = [DraftChar(cid=cid, ch=ch, origin="new", ref_id=None,
                                  client_id=client_id)
                        for cid, ch in zip(ids, text)]
                raw = self._raw_index_at(p)
                self.state.items[raw:raw] = recs
                self._bump()
                return {"scope": "local", "op_kind": "insert", "char_ids": ids,
                        "index": p, "version": self.state.version}
            return {"scope": "reference", "ref_id": ref.ref_id,
                    **self._ref_insert(ref, p, text, client_id)}

        # delete / replace
        if target_ids is not None and count is None:
            count = len(target_ids)
        if not isinstance(count, int) or isinstance(count, bool) or count <= 0:
            raise ValidationError("the edit needs a positive count")
        p = self._resolve_span(list(target_ids) if target_ids else None,
                               left or "", right or "", index, count,
                               expect_text)
        scope, ref, ids = self._classify_span(p, count)
        view_chars = self._view[p:p + count]
        actual = "".join(v.ch for v in view_chars)
        if expect_text is not None and expect_text != actual:
            raise AnchorError("the selection text no longer matches expect_text",
                              expected=expect_text, actual=actual)
        if scope == "local":
            return self._local_delete_replace(kind, p, count, text, client_id,
                                              ids, actual)
        return self._ref_delete_replace(ref, kind, p, count, text, client_id,
                                        ids, actual)

    # -- local region edits --------------------------------------------
    def _local_delete_replace(self, kind, p, count, text, client_id, ids, actual):
        recs = [self._char_by_id[cid] for cid in ids]
        raw_at = self.state.items.index(recs[0])
        del self.state.items[raw_at:raw_at + count]
        new_ids: List[str] = []
        if kind is OpKind.REPLACE:
            new_ids = self._new_ids(len(text))
            new_recs = [DraftChar(cid=cid, ch=ch, origin="new", ref_id=None,
                                  client_id=client_id)
                        for cid, ch in zip(new_ids, text)]
            self.state.items[raw_at:raw_at] = new_recs
        elif text:
            raise ValidationError("a delete does not carry inserted text")
        self._bump()
        return {"scope": "local",
                "op_kind": "replace" if kind is OpKind.REPLACE else "delete",
                "index": p, "removed_ids": ids, "removed_text": actual,
                "char_ids": new_ids, "replacement_text": text,
                "version": self.state.version}

    # -- reference-internal edits --------------------------------------
    def _ref_pos(self, ref: DraftRef, view_p: int) -> int:
        start = self._view_pos[ref.snapshot[0][0]]
        return view_p - start

    def _guard_ref_nonempty(self, ref: DraftRef, removed: int, inserted: int,
                            kind: OpKind) -> None:
        # Every reference must keep at least one character; a full-span delete,
        # or a full-span replacement with empty text, would empty it.
        if kind is OpKind.DELETE and len(ref.snapshot) - removed <= 0:
            raise ReferenceConflict(
                "a trial edit must leave at least one character in every "
                "reference", reason="reference_would_be_empty",
                ref_id=ref.ref_id)
        if kind is OpKind.REPLACE and removed == len(ref.snapshot) \
                and inserted == 0:
            raise ReferenceConflict(
                "a trial edit must leave at least one character in every "
                "reference", reason="reference_would_be_empty",
                ref_id=ref.ref_id)

    def _ref_insert(self, ref: DraftRef, view_p: int, text: str,
                    client_id: str) -> dict:
        gap = self._ref_pos(ref, view_p)
        ids = self._new_ids(len(text))
        new_pairs = list(zip(ids, text))
        ref.snapshot[gap:gap] = new_pairs
        self._bump()
        return {"op_kind": "insert", "gap": gap, "char_ids": ids,
                "version": self.state.version}

    def _ref_delete_replace(self, ref: DraftRef, kind, view_p, count, text,
                            client_id, ids, actual) -> dict:
        start = self._ref_pos(ref, view_p)
        self._guard_ref_nonempty(ref, count, len(text), kind)
        del ref.snapshot[start:start + count]
        new_ids: List[str] = []
        if kind is OpKind.REPLACE:
            new_ids = self._new_ids(len(text))
            ref.snapshot[start:start] = list(zip(new_ids, text))
        self._bump()
        return {"scope": "reference", "ref_id": ref.ref_id,
                "op_kind": "replace" if kind is OpKind.REPLACE else "delete",
                "index": view_p, "removed_ids": ids, "removed_text": actual,
                "char_ids": new_ids, "replacement_text": text,
                "version": self.state.version}

    # ------------------------------------------------------------------
    # Net-change induction against the opening identity sequence
    # ------------------------------------------------------------------
    def induce(self) -> List[dict]:
        """Structural net changes; applicability is filled in by ``preview``."""
        items: List[dict] = []
        # Opening snapshot split into blocks: one run of local ids or one
        # reference's rendered ids.  A local block may disappear entirely in
        # the trial (all of its characters deleted), so the two block lists are
        # walked with independent pointers instead of being zipped.
        base_blocks: List[Tuple[Optional[str], List[str], List[str]]] = []
        for cid, ch, ref_id in self.state.base_view:
            if not base_blocks or base_blocks[-1][0] != ref_id:
                base_blocks.append((ref_id, [], []))
            base_blocks[-1][1].append(cid)
            base_blocks[-1][2].append(ch)

        trial_blocks: List[Tuple[Optional[str], List[str], Optional[DraftRef]]] = []
        run: List[str] = []
        for item in self.state.items:
            if isinstance(item, DraftRef):
                if run:
                    trial_blocks.append((None, run, None))
                    run = []
                trial_blocks.append(
                    (item.ref_id, [cid for cid, _ch in item.snapshot], item))
            else:
                run.append(item.cid)
        if run:
            trial_blocks.append((None, run, None))

        ti = 0
        for bi, (ref_id, base_ids, base_chars) in enumerate(base_blocks):
            if ref_id is None:
                cur_ids = []
                if ti < len(trial_blocks) and trial_blocks[ti][0] is None:
                    _r, cur_ids, _o = trial_blocks[ti]
                    ti += 1
                # the opening-time characters immediately outside this local
                # block anchor its edge hunks (a reference boundary or an edge)
                boundary_left = base_blocks[bi - 1][1][-1] if bi > 0 else ""
                boundary_right = (base_blocks[bi + 1][1][0]
                                  if bi + 1 < len(base_blocks) else "")
                for left_id, right_id, removed, inserted in _align_local(
                        base_ids, cur_ids, boundary_left, boundary_right):
                    items.append({
                        "kind": "local",
                        "left": left_id,
                        "right": right_id,
                        "removed_ids": removed,
                        "inserted_ids": inserted,
                        "removed_text": self._text_of(removed),
                        "inserted_text": self._text_of(inserted),
                        "pure_insert": len(removed) == 0,
                    })
                continue
            # reference blocks always exist on both sides and stay in order
            t_ref, cur_ids, ref_obj = trial_blocks[ti]
            ti += 1
            assert t_ref == ref_id
            if cur_ids != base_ids:
                items.append({
                    "kind": "reference",
                    "ref_id": ref_id,
                    "segment_id": ref_obj.segment_id,
                    "base_ids": list(base_ids),
                    "current_ids": list(cur_ids),
                    "current_pairs": [list(pair) for pair in ref_obj.snapshot],
                    "base_text": "".join(base_chars),
                    "current_text": "".join(ch for _cid, ch in ref_obj.snapshot),
                })
        # deterministic, stable item ids for one induced result
        for i, item in enumerate(items):
            item["item_id"] = f"chg-{i + 1}"
        return items

    def _text_of(self, ids: Sequence[str]) -> str:
        # Removed base characters have already left the live view; their glyphs
        # live on in the frozen opening snapshot.  Inserted ids are always live.
        return "".join(self._known_text().get(cid, "") for cid in ids)

    def _known_text(self) -> Dict[str, str]:
        if self._text_map is None:
            self._text_map = {cid: ch for cid, ch, _r in self.state.base_view}
            for v in self._view:
                self._text_map.setdefault(v.cid, v.ch)
        return self._text_map

    def preview(self, score) -> dict:
        items = self.induce()
        evaluated = [evaluate_item(item, score) for item in items]
        applicable = [i["item_id"] for i in evaluated if i["applicable"]]
        return {
            "trial_id": self.state.trial_id,
            "score_id": self.state.score_id,
            "trial_version": self.state.version,
            "base_score_version": self.state.base_score_version,
            "score_version": score.version,
            "items": evaluated,
            "applicable_item_ids": applicable,
        }


def _as_kind(kind) -> OpKind:
    if type(kind) is OpKind:
        return kind
    try:
        return OpKind(str(kind))
    except ValueError:
        raise ValidationError(f"unknown operation kind {kind!r}", kind=kind)


def _align_local(base_ids: List[str], current_ids: List[str],
                 boundary_left: str = "", boundary_right: str = ""):
    """Diff one local block on identity; return hunks of net changes only.

    ``boundary_left``/``boundary_right`` are the opening-time characters just
    outside the block (a document edge as ``""`` or the nearest reference
    character), so a pure insertion at a block edge remembers its real
    neighbours and reference boundaries separate hunks.

    Characters present in both sequences (the surviving originals) are the
    alignment skeleton.  Every run of removed/inserted ids between two
    skeleton positions is one hunk.  Inserted-then-deleted characters never
    appear in ``current_ids`` and so never form a hunk; replacing an original
    with a different new id is a hunk even when the glyphs are identical.
    """
    base_set = set(base_ids)
    # The longest common subsequence is the opening originals that survived,
    # in their original order (new ids are unique to one side).
    common = [cid for cid in base_ids if cid in set(current_ids)]
    base_pos = {cid: i for i, cid in enumerate(base_ids)}
    hunks = []

    def emit(removed: List[str], inserted: List[str],
             left_id: str, right_id: str) -> None:
        if not removed and not inserted:
            return
        hunks.append((left_id, right_id, removed, inserted))

    cursor_base = 0
    cursor_cur = 0
    left_id = boundary_left
    for anchor in common:
        b = base_pos[anchor]
        c = current_ids.index(anchor)
        removed = base_ids[cursor_base:b]
        inserted = [cid for cid in current_ids[cursor_cur:c]
                    if cid not in base_set]
        emit(removed, inserted, left_id, anchor)
        cursor_base = b + 1
        cursor_cur = c + 1
        left_id = anchor
    removed = base_ids[cursor_base:]
    inserted = [cid for cid in current_ids[cursor_cur:]
                if cid not in base_set]
    emit(removed, inserted, left_id, boundary_right)
    return hunks


# ----------------------------------------------------------------------
# Applicability against the current main score
# ----------------------------------------------------------------------
def evaluate_item(item: dict, score) -> dict:
    """Return a copy of ``item`` annotated with applicability and location."""
    out = dict(item)
    view = score.view()
    pos = {v.cid: i for i, v in enumerate(view)}
    if item["kind"] == "local":
        if item["pure_insert"]:
            ok, reason, details = _check_neighbours(item, pos, view)
            location = _insert_location(item, pos)
        else:
            ok, reason, details = _check_target(item, pos, view)
            location = _target_location(item, pos)
    else:
        ok, reason, details = _check_reference(item, score, pos)
        location = _reference_location(item, score)
    out["applicable"] = ok
    out["conflict_reason"] = None if ok else reason
    out["conflict_details"] = details
    out["location"] = location
    return out


def _check_neighbours(item, pos, view):
    left, right = item["left"], item["right"]
    if left and left not in pos:
        return False, "anchor_deleted", {"missing": left}
    if right and right not in pos:
        return False, "anchor_deleted", {"missing": right}
    if left and right:
        if pos[right] != pos[left] + 1:
            return False, "neighbours_separated", {
                "left": left, "right": right,
                "chars_between": pos[right] - pos[left] - 1}
        return True, None, {}
    if right:
        # opening-time start-of-document gap: the right anchor must still be
        # the first live character
        if pos[right] != 0:
            return False, "edge_moved", {"right": right, "position": pos[right]}
        return True, None, {}
    # opening-time end-of-document gap: the left anchor must still be last
    if pos[left] != len(view) - 1:
        return False, "edge_moved", {"left": left, "position": pos[left]}
    return True, None, {}


def _check_target(item, pos, view):
    ids = item["removed_ids"]
    gone = [cid for cid in ids if cid not in pos]
    if gone:
        return False, "target_changed", {"missing": gone}
    positions = [pos[cid] for cid in ids]
    start = positions[0]
    if positions != list(range(start, start + len(ids))):
        return False, "target_changed", {"reason": "not_contiguous"}
    # the targets must still be ordinary local characters of the main score
    for cid in ids:
        v = view[pos[cid]]
        if v.scope != "local":
            return False, "target_not_local", {"id": cid, "ref_id": v.ref_id}
    return True, None, {}


def _check_reference(item, score, pos):
    node = score.ref_node(item["ref_id"])
    if node is None:
        return False, "reference_unbound", {"ref_id": item["ref_id"]}
    rendered = [v for v in score.view() if v.ref_id == item["ref_id"]]
    current_ids = [v.cid for v in rendered]
    if current_ids != item["base_ids"]:
        return False, "reference_changed", {
            "ref_id": item["ref_id"],
            "expected_ids": item["base_ids"],
            "actual_ids": current_ids}
    return True, None, {}


def _insert_location(item, pos):
    left, right = item["left"], item["right"]
    if right and right in pos:
        index = pos[right]
    elif left and left in pos:
        index = pos[left] + 1
    else:
        index = None
    return {"left": left, "right": right, "index": index,
            "inserted_text": item["inserted_text"],
            "inserted_ids": item["inserted_ids"]}


def _target_location(item, pos):
    ids = item["removed_ids"]
    existing = [pos[cid] for cid in ids if cid in pos]
    index = min(existing) if existing else None
    return {"target_ids": ids, "index": index,
            "removed_text": item["removed_text"],
            "inserted_text": item["inserted_text"],
            "inserted_ids": item["inserted_ids"]}


def _reference_location(item, score):
    node = score.ref_node(item["ref_id"])
    index = None
    if node is not None:
        for i, v in enumerate(score.view()):
            if v.ref_id == item["ref_id"]:
                index = i
                break
    return {"ref_id": item["ref_id"], "segment_id": item["segment_id"],
            "index": index, "base_text": item["base_text"],
            "current_text": item["current_text"],
            "base_ids": item["base_ids"], "current_ids": item["current_ids"]}


# ----------------------------------------------------------------------
# Merge: apply selected items to the live score as one commit
# ----------------------------------------------------------------------
def merge_into_score(trial: TrialDoc, score, selected: Sequence[str],
                     *, score_version: int, trial_version: int,
                     client_id: str, op_id: Optional[str],
                     new_local_id: Callable[[int], List[str]]) -> dict:
    """Apply chosen preview items to ``score`` in one version bump.

    Raises :class:`StaleVersionError` on a version mismatch and
    :class:`MergeConflict` when a selected item no longer applies.  On any
    failure the score is untouched (the caller wraps this in its transaction).
    """
    if not isinstance(score_version, int) or isinstance(score_version, bool):
        raise ValidationError("score_version must be a non-negative integer")
    if not isinstance(trial_version, int) or isinstance(trial_version, bool):
        raise ValidationError("trial_version must be a non-negative integer")
    if score.version != score_version:
        raise StaleVersionError(
            "the merge was prepared against score version "
            f"{score_version}, but the score is now at {score.version}",
            base_version=score_version, version=score.version)
    if trial.version != trial_version:
        raise StaleVersionError(
            "the merge was prepared against trial version "
            f"{trial_version}, but the trial is now at {trial.version}",
            base_version=trial_version, version=trial.version)
    if not selected:
        raise ValidationError("a merge must select at least one change item")
    if len(set(selected)) != len(selected):
        raise ValidationError("the selected item ids contain duplicates")

    preview = trial.preview(score)
    by_id = {item["item_id"]: item for item in preview["items"]}
    unknown = [i for i in selected if i not in by_id]
    if unknown:
        raise ValidationError("unknown trial change item id", unknown=unknown)
    chosen = [by_id[i] for i in selected]
    conflicts = [{"item_id": item["item_id"],
                  "reason": item["conflict_reason"],
                  "details": item["conflict_details"]}
                 for item in chosen if not item["applicable"]]
    if conflicts:
        raise MergeConflict(
            "one or more selected trial changes no longer apply to the "
            "current score; re-preview and try again",
            conflicts=conflicts)

    before = [{"id": v.cid, "ch": v.ch} for v in score.view()]
    before_refs = score.references()
    applied: List[dict] = []

    # Apply in descending rendered order so earlier anchors stay valid while
    # later regions are rewritten.
    ordered = sorted(chosen, key=lambda it: _sort_key(it, score), reverse=True)
    for item in ordered:
        if item["kind"] == "local":
            applied.append(_apply_local(item, score, new_local_id, client_id))
        else:
            applied.append(_apply_reference(item, score, new_local_id,
                                            client_id))

    record = {
        "kind": "trial_merge",
        "op_id": op_id,
        "client_id": client_id,
        "trial_id": trial.state.trial_id,
        "base_score_version": trial.state.base_score_version,
        "preview_score_version": score_version,
        "trial_version": trial_version,
        "selected_item_ids": list(selected),
        "items": [dict(it) for it in chosen],
        "applied": applied,
        "before": before,
        "before_references": before_refs,
    }
    score._bump(record)
    record["after"] = [{"id": v.cid, "ch": v.ch} for v in score.view()]
    record["after_references"] = score.references()
    return record


def _sort_key(item, score) -> int:
    loc_index = item["location"]["index"]
    if loc_index is not None:
        return loc_index
    return score.length + 1


def _apply_local(item, score: "ScoreDoc", new_local_id, client_id) -> dict:
    if item["pure_insert"]:
        p = score._resolve_gap(item["left"], item["right"], None, "right",
                               "trial_merge")
        scope, _node, _where = score._classify_gap(p)
        if scope == "segment":
            # Adjacent anchors cannot straddle the interior of one reference;
            # an interior gap means the preview assumption no longer holds.
            raise MergeConflict(
                "the insertion gap now falls inside a reference",
                conflicts=[{"item_id": item["item_id"],
                            "reason": "gap_inside_reference"}])
        raw = score._raw_index_at_gap(p)
        ids = new_local_id(len(item["inserted_text"]))
        recs = [_make_local(score, cid, ch, client_id)
                for cid, ch in zip(ids, item["inserted_text"])]
        score.items[raw:raw] = recs
        score._rebuild_view()
        return {"item_id": item["item_id"], "op_kind": "insert",
                "char_ids": ids, "index": p}
    # delete or replace: targets were verified local and contiguous
    target = item["removed_ids"]
    p = score._resolve_span(list(target), "", "", None, len(target), None)
    view_chars = score.view()[p:p + len(target)]
    raw_recs = [score._char_by_id[v.cid] for v in view_chars]
    for rec in raw_recs:
        rec.deleted_by = f"trial_merge:{item['item_id']}"
    score._rebuild_view()
    new_ids: List[str] = []
    if item["inserted_text"]:
        new_ids = new_local_id(len(item["inserted_text"]))
        new_recs = [_make_local(score, cid, ch, client_id)
                    for cid, ch in zip(new_ids, item["inserted_text"])]
        raw_at = score.items.index(raw_recs[0])
        score.items[raw_at:raw_at] = new_recs
    score._rebuild_view()
    return {"item_id": item["item_id"],
            "op_kind": "replace" if item["inserted_text"] else "delete",
            "removed_ids": list(target), "char_ids": new_ids, "index": p}


def _apply_reference(item, score: "ScoreDoc", new_local_id, client_id) -> dict:
    ref_id = item["ref_id"]
    node = score.ref_node(ref_id)
    if node is None:  # defensive: applicability was already checked
        raise MergeConflict("the reference disappeared during merge",
                            conflicts=[{"item_id": item["item_id"],
                                        "reason": "reference_unbound"}])
    raw = score.items.index(node)
    # Characters the trial left untouched keep their qualified ids and become
    # local; characters the trial replaced are dropped; new trial characters
    # become fresh local characters.  Ordering follows the trial's result.
    pairs = [tuple(pair) for pair in item["current_pairs"]]
    base_set = set(item["base_ids"])
    new_chars = []
    result_ids = []
    for cid, ch in pairs:
        if cid in base_set:
            rec = _make_local(score, cid, ch, f"trial_merge:{ref_id}")
        else:
            cid = new_local_id(1)[0]
            rec = _make_local(score, cid, ch, client_id)
        new_chars.append(rec)
        result_ids.append(cid)
    score.items[raw:raw + 1] = new_chars
    score._rebuild_view()
    return {"item_id": item["item_id"], "op_kind": "reference_to_local",
            "ref_id": ref_id, "char_ids": result_ids}


def _make_local(score, cid, ch, client_id):
    from .sharing import LocalChar
    rec = LocalChar(cid=cid, ch=ch, client_id=client_id)
    score._char_by_id[cid] = rec
    return rec


# ----------------------------------------------------------------------
# Serialisation for restart durability
# ----------------------------------------------------------------------
def export_trial(trial: TrialDoc) -> dict:
    state = trial.state
    items = []
    for item in state.items:
        if isinstance(item, DraftRef):
            items.append({"type": "ref", "ref_id": item.ref_id,
                          "segment_id": item.segment_id,
                          "snapshot": [[cid, ch] for cid, ch in item.snapshot]})
        else:
            items.append({"type": "char", "cid": item.cid, "ch": item.ch,
                          "origin": item.origin, "ref_id": item.ref_id,
                          "client_id": item.client_id})
    refs = {rid: ref.to_dict() for rid, ref in state.refs.items()}
    return {
        "trial_id": state.trial_id,
        "score_id": state.score_id,
        "client_id": state.client_id,
        "base_score_version": state.base_score_version,
        "version": state.version,
        "status": state.status,
        "merged_into_version": state.merged_into_version,
        "merge_record": state.merge_record,
        "counters": dict(state.counters),
        "items": items,
        "refs": refs,
        "base_view": [[cid, ch, ref_id] for cid, ch, ref_id in state.base_view],
    }


def import_trial(payload: dict) -> TrialDoc:
    refs = {
        rid: DraftRef(ref_id=d["ref_id"], segment_id=d["segment_id"],
                      snapshot=[tuple(pair) for pair in d["snapshot"]])
        for rid, d in payload.get("refs", {}).items()
    }
    items: List[object] = []
    for item in payload["items"]:
        if item["type"] == "ref":
            items.append(refs[item["ref_id"]])
        else:
            items.append(DraftChar(
                cid=item["cid"], ch=item["ch"], origin=item["origin"],
                ref_id=item.get("ref_id"),
                client_id=item.get("client_id", "trial")))
    state = TrialState(
        trial_id=payload["trial_id"],
        score_id=payload["score_id"],
        client_id=payload["client_id"],
        base_score_version=payload["base_score_version"],
        version=payload["version"],
        items=items,
        refs=refs,
        base_view=[tuple(entry) for entry in payload["base_view"]],
        status=payload.get("status", "open"),
        merged_into_version=payload.get("merged_into_version"),
        merge_record=payload.get("merge_record"),
        counters=payload.get("counters", {"char": 0}),
    )
    return TrialDoc(state)
