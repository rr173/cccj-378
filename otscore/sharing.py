"""Named scores, shared segments and the references that join them.

A *shared segment* is a non-empty, independently versioned piece of text built
on the ordinary :class:`~otscore.document.Engine`.  A *named score* is a text
document whose body interleaves ordinary local characters with *reference*
nodes.  A reference renders the live text of one segment at one place in the
score; the same segment may be referenced by many scores, and more than once
inside one score.

Edit classification (resolved from stable character ids, never raw indices)
---------------------------------------------------------------------------
* text that touches only local characters is a **local** score edit;
* an insertion with both neighbours belonging to one reference is an edit of
  that shared segment; an insertion exactly at a reference boundary stays
  local;
* a deletion, replacement or internal insertion whose selection is exactly the
  characters of one reference edits that segment;
* selections spanning a reference boundary, touching two references, or edits
  that would empty a segment are refused with :class:`ReferenceConflict`.

Every successful shared revision or shared undo is applied to the segment once
and then propagated to *every still connected* reference, so all locations
change together.  A reference may be unbound on its own: its rendered text and
character identities become local characters that can be edited normally.

Versions and identity
---------------------
Scores and segments each carry their own monotonic version.  A propagated
segment revision bumps the version of every connected score and is recorded in
that score's change log as a ``segment_sync`` record, so a client replaying
``/scores/<id>/ops?since=N`` reconstructs the same text, character ids and
reference state at every readable version.  Characters rendered through a
reference keep a qualified id ``<ref_id>/<segment_char_id>``; after unbind the
same qualified id remains attached to the now-local character.
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from .compose import Conflict
from .document import Engine, OpKind, _sanitize
from .errors import (
    AnchorError,
    CompositionConflict,
    EngineError,
    NameConflict,
    NoCompositionError,
    NotFoundError,
    ReferenceConflict,
    StaleCompositionVersion,
    StaleVersionError,
    UndoUnavailableError,
    ValidationError,
)
from .trial import TrialDoc, merge_into_score

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def _as_kind(kind) -> OpKind:
    if type(kind) is OpKind:
        return kind
    try:
        return OpKind(str(kind))
    except ValueError:
        raise ValidationError(f"unknown operation kind {kind!r}", kind=kind)


def _check_name(value, what: str) -> str:
    if not isinstance(value, str) or not NAME_RE.match(value):
        raise ValidationError(
            f"{what} must be 1-128 letters, digits, '_', '.' or '-' and not "
            "start with a separator",
            value=value,
        )
    return value


def _check_base(version: int, current: int, what: str) -> None:
    if version is None:
        raise ValidationError(f"{what} requires base_version")
    if not isinstance(version, int) or isinstance(version, bool) or version < 0:
        raise ValidationError("base_version must be a non-negative integer")
    if version != current:
        raise StaleVersionError(
            f"this edit was prepared for {what} version {version}, but it is "
            f"now at version {current}",
            base_version=version, version=current,
        )


# ----------------------------------------------------------------------
# Score data model
# ----------------------------------------------------------------------
@dataclass
class LocalChar:
    """A character owned by a score, including characters inherited via unbind."""

    cid: str
    ch: str
    client_id: str
    deleted_by: Optional[str] = None

    @property
    def live(self) -> bool:
        return self.deleted_by is None


@dataclass
class RefNode:
    """One connected reference placed among a score's local characters."""

    ref_id: str
    segment_id: str


@dataclass
class ViewChar:
    """One rendered position of a score snapshot."""

    cid: str
    ch: str
    scope: str          # "local" or "segment"
    ref_id: Optional[str]
    segment_cid: Optional[str]


@dataclass
class LocalUndoEntry:
    """The score-local counterpart of document.UndoEntry (local edits only)."""

    entry_id: str
    client_id: str
    kind: OpKind
    char_ids: Tuple[str, ...] = ()
    text: str = ""
    removed_ids: Tuple[str, ...] = ()
    removed_text: str = ""
    count: int = 0
    left: str = ""
    right: str = ""

    def to_dict(self) -> dict:
        return {
            "entry_id": self.entry_id,
            "client_id": self.client_id,
            "kind": self.kind.value,
            "char_ids": list(self.char_ids),
            "text": self.text,
            "removed_ids": list(self.removed_ids),
            "removed_text": self.removed_text,
            "count": self.count,
            "left": self.left,
            "right": self.right,
        }


class ScoreDoc:
    """One named score: local characters interleaved with segment references."""

    def __init__(self, score_id: str, text: str = "", *,
                 items: Optional[List[object]] = None,
                 chars: Optional[List[LocalChar]] = None,
                 records: Optional[List[dict]] = None,
                 stack: Optional[List[LocalUndoEntry]] = None,
                 counters: Optional[Dict[str, int]] = None,
                 version: int = 0, attach: bool = True):
        self.score_id = score_id
        self.items: List[object] = items if items is not None else []
        self._char_by_id: Dict[str, LocalChar] = {}
        if chars is not None:
            for rec in chars:
                self._char_by_id[rec.cid] = rec
        else:
            for i, ch in enumerate(text):
                rec = LocalChar(cid=f"init:{i}", ch=ch, client_id="server")
                self.items.append(rec)
                self._char_by_id[rec.cid] = rec
        self._records: List[dict] = records if records is not None else []
        self._stack: List[LocalUndoEntry] = stack if stack is not None else []
        self._counters = counters or {"char": 0, "ref": 0, "entry": 0}
        self._seq = version
        # Observers (e.g. the release/signature service) are invoked after
        # every committed score bump, with the freshly rebuilt view.
        self.change_listeners: List[Callable[["ScoreDoc", dict], None]] = []
        if not self._records and text:
            self._records.append({
                "kind": "init", "seq": 0,
                "text": text,
                "char_ids": [f"init:{i}" for i in range(len(text))],
            })
        if attach:
            self._rebuild_view()
        else:
            self._view = []
            self._view_pos = {}
            self._owner_ref = {}

    # ------------------------------------------------------------------
    # Basic state
    # ------------------------------------------------------------------
    @property
    def version(self) -> int:
        return self._seq

    @property
    def text(self) -> str:
        return "".join(v.ch for v in self._view)

    @property
    def length(self) -> int:
        return len(self._view)

    def view(self) -> List[ViewChar]:
        return list(self._view)

    def chars(self) -> List[dict]:
        return [{"id": v.cid, "ch": v.ch, "scope": v.scope,
                 "ref_id": v.ref_id} for v in self._view]

    def references(self) -> List[dict]:
        out = []
        for node in self.items:
            if isinstance(node, RefNode):
                out.append({"ref_id": node.ref_id, "segment_id": node.segment_id})
        return out

    def ops_since(self, since: int) -> List[dict]:
        if not isinstance(since, int) or isinstance(since, bool) or since < 0:
            raise ValidationError("since must be a non-negative integer", since=since)
        if since > self._seq:
            raise ValidationError(
                "since is ahead of the score", since=since, version=self._seq)
        return [dict(r) for r in self._records if r["seq"] > since]

    def undo_stack(self, client_id: str) -> List[dict]:
        return [e.to_dict() for e in self._stack if e.client_id == client_id]

    def snapshot(self) -> dict:
        return {
            "score_id": self.score_id,
            "version": self._seq,
            "text": self.text,
            "chars": self.chars(),
            "references": self.references(),
        }

    # ------------------------------------------------------------------
    # View rendering
    # ------------------------------------------------------------------
    def _rebuild_view(self) -> None:
        self._view: List[ViewChar] = []
        self._view_pos: Dict[str, int] = {}
        self._owner_ref: Dict[str, RefNode] = {}
        for item in self.items:
            if isinstance(item, RefNode):
                segment = self._segment_lookup(item.segment_id)
                for rec in segment.chars():
                    cid = f"{item.ref_id}/{rec.cid}"
                    self._view_pos[cid] = len(self._view)
                    self._owner_ref[cid] = item
                    self._view.append(ViewChar(
                        cid=cid, ch=rec.ch, scope="segment",
                        ref_id=item.ref_id, segment_cid=rec.cid))
            elif item.live:
                self._view_pos[item.cid] = len(self._view)
                self._view.append(ViewChar(
                    cid=item.cid, ch=item.ch, scope="local",
                    ref_id=None, segment_cid=None))

    # The segment lookup is injected by the owning service so a score never
    # needs a back-reference while staying independently constructible.
    _segment_lookup: Callable[[str], Engine] = staticmethod(lambda sid: None)  # type: ignore

    def refresh(self) -> None:
        """Re-render after the owning service changed a referenced segment."""
        self._rebuild_view()

    def position_of(self, cid: str) -> Optional[int]:
        return self._view_pos.get(cid)

    def is_live(self, cid: str) -> bool:
        if cid in self._view_pos:
            return True
        rec = self._char_by_id.get(cid)
        return rec is not None and rec.live

    def neighbour_ids(self, index: int) -> Tuple[str, str]:
        if not isinstance(index, int) or isinstance(index, bool) \
                or index < 0 or index > len(self._view):
            raise AnchorError("position outside the score", index=index)
        left = self._view[index - 1].cid if index > 0 else ""
        right = self._view[index].cid if index < len(self._view) else ""
        return left, right

    def id_at(self, index: int) -> Optional[str]:
        if 0 <= index < len(self._view):
            return self._view[index].cid
        return None

    def _node_index_of(self, ref_id: str) -> Optional[int]:
        for i, item in enumerate(self.items):
            if isinstance(item, RefNode) and item.ref_id == ref_id:
                return i
        return None

    def ref_node(self, ref_id: str) -> Optional[RefNode]:
        i = self._node_index_of(ref_id)
        return self.items[i] if i is not None else None

    def ref_ids_for(self, segment_id: str) -> List[str]:
        return [n.ref_id for n in self.items
                if isinstance(n, RefNode) and n.segment_id == segment_id]

    # ------------------------------------------------------------------
    # Resolution over the rendered view
    # ------------------------------------------------------------------
    def _resolve_gap(self, left: str, right: str, index: Optional[int],
                     affinity: str, context: str) -> int:
        length = len(self._view)
        if left or right:
            lp = self._view_pos.get(left) if left else None
            rp = self._view_pos.get(right) if right else None
            if left and lp is None:
                raise AnchorError(
                    f"{context}: the left anchor is gone (deleted or unbound)",
                    left=left, right=right)
            if right and rp is None:
                raise AnchorError(
                    f"{context}: the right anchor is gone (deleted or unbound)",
                    left=left, right=right)
            if left and right:
                if rp <= lp:
                    raise AnchorError(
                        f"{context}: the anchors are out of order",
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
            raise AnchorError(
                "insert index is outside the score", index=index, length=length)
        return index

    def _resolve_span(self, target_ids: Optional[List[str]],
                      left: str, right: str, index: Optional[int],
                      count: int, expect_text: Optional[str]) -> int:
        length = len(self._view)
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
                    "some characters this edit targets were removed or their "
                    "reference was unbound",
                    missing=gone)
            start = min(positions)
            if positions != list(range(start, start + count)):
                raise AnchorError(
                    "the targeted characters are no longer contiguous",
                    index=start)
            return start
        if left and right:
            lp = self._view_pos.get(left)
            rp = self._view_pos.get(right)
            if lp is None or rp is None:
                raise AnchorError(
                    "an edit anchor was deleted or unbound", left=left, right=right)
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
                raise AnchorError("the edit anchor was deleted or unbound", left=left)
            p = lp + 1
        elif right:
            rp = self._view_pos.get(right)
            if rp is None:
                raise AnchorError("the edit anchor was deleted or unbound", right=right)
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
        if p < 0 or p + count > length:
            raise AnchorError("the edit range is outside the score",
                              index=p, count=count, length=length)
        return p

    def _classify_gap(self, p: int) -> Tuple[str, Optional[RefNode], int]:
        """What does an insertion at rendered gap ``p`` touch?

        Returns ``("local", None, raw_index)`` or
        ``("segment", ref_node, segment_gap)``.  A gap exactly at a reference
        boundary is local; only a gap strictly inside one reference is shared.
        """
        left_v = self._view[p - 1] if p > 0 else None
        right_v = self._view[p] if p < len(self._view) else None
        if left_v is not None and right_v is not None \
                and left_v.ref_id is not None \
                and left_v.ref_id == right_v.ref_id:
            node = self.ref_node(left_v.ref_id)
            seg_gap = self._segment_gap(node, p)
            return "segment", node, seg_gap
        return "local", None, self._raw_index_at_gap(p)

    def _segment_gap(self, node: RefNode, view_p: int) -> int:
        start = self._view_pos[f"{node.ref_id}/{self._segment_lookup(node.segment_id).id_at(0)}"]
        return view_p - start

    def _raw_index_at_gap(self, p: int) -> int:
        """Raw ``self.items`` index for inserting a local item at view gap p."""
        if p == len(self._view):
            return len(self.items)
        v = self._view[p]
        if v.ref_id is None:
            # The local char at view position p: find its raw index.
            rec = self._char_by_id[v.cid]
            return self.items.index(rec)
        node = self.ref_node(v.ref_id)
        return self.items.index(node)

    def _classify_span(self, p: int, count: int) -> Tuple[str, Optional[RefNode], List[str]]:
        chars = self._view[p:p + count]
        ref_ids = {v.ref_id for v in chars if v.ref_id is not None}
        if not ref_ids:
            return "local", None, [v.cid for v in chars]
        if len(ref_ids) == 1 and all(v.ref_id is not None for v in chars):
            node = self.ref_node(next(iter(ref_ids)))
            return "segment", node, [v.segment_cid for v in chars]
        raise ReferenceConflict(
            "the edit crosses a reference boundary or touches more than one "
            "shared segment; split it into local and per-segment edits",
            ref_ids=sorted(r for r in ref_ids if r),
        )

    # ------------------------------------------------------------------
    # Local edits
    # ------------------------------------------------------------------
    def _new_entry_id(self) -> str:
        self._counters["entry"] += 1
        return f"u{self._counters['entry']}"

    def _new_local_ids(self, n: int) -> List[str]:
        ids = []
        for _ in range(n):
            self._counters["char"] += 1
            ids.append(f"local:{self._counters['char']}")
        return ids

    def _bump(self, record: dict) -> None:
        self._seq += 1
        record["seq"] = self._seq
        self._records.append(record)
        self._rebuild_view()
        for listener in tuple(self.change_listeners):
            listener(self, record)

    def apply_local(
        self, *, client_id: str, kind: OpKind, text: str = "",
        index: Optional[int] = None, left: str = "", right: str = "",
        affinity: str = "right", count: Optional[int] = None,
        target_ids: Optional[Sequence[str]] = None,
        expect_text: Optional[str] = None, op_id: Optional[str] = None,
    ) -> dict:
        kind = _as_kind(kind)
        if kind is OpKind.REPLACE and text == "":
            kind = OpKind.DELETE
        if kind is OpKind.INSERT:
            if not text:
                raise ValidationError("insert text must not be empty")
            p = self._resolve_gap(left, right, index, affinity, "insert")
            scope, node, where = self._classify_gap(p)
            if scope == "segment":
                raise ReferenceConflict(
                    "an internal reference insertion must go through the shared "
                    "segment, not the local edit path", ref_id=node.ref_id)
            ids = self._new_local_ids(len(text))
            recs = [LocalChar(cid=cid, ch=ch, client_id=client_id)
                    for cid, ch in zip(ids, text)]
            for rec in recs:
                self._char_by_id[rec.cid] = rec
            self.items[where:where] = recs
            self._rebuild_view()
            ins_pos = self._view_pos[ids[0]]
            nl = self._view[ins_pos - 1].cid if ins_pos > 0 else ""
            nr = self._view[ins_pos + len(ids)].cid \
                if ins_pos + len(ids) < len(self._view) else ""
            record = {
                "kind": "local_op", "op_id": op_id, "client_id": client_id,
                "op_kind": "insert", "index": ins_pos, "left": nl, "right": nr,
                "affinity": affinity, "text": text, "char_ids": ids,
                "count": len(ids),
            }
            self._bump(record)
            entry = LocalUndoEntry(
                entry_id=self._new_entry_id(), client_id=client_id,
                kind=OpKind.INSERT, char_ids=tuple(ids), text=text,
                count=len(ids), left=nl, right=nr)
            self._stack.append(entry)
            record["undo_entry_id"] = entry.entry_id
            return record

        # delete / replace
        if target_ids is not None and count is None:
            count = len(target_ids)
        if not isinstance(count, int) or isinstance(count, bool) or count <= 0:
            raise ValidationError("the edit needs a positive count")
        p = self._resolve_span(list(target_ids) if target_ids else None,
                               left, right, index, count, expect_text)
        scope, node, ids = self._classify_span(p, count)
        if scope == "segment":
            raise ReferenceConflict(
                "an edit fully inside a reference must go through the shared "
                "segment, not the local edit path", ref_id=node.ref_id)
        view_chars = self._view[p:p + count]
        actual = "".join(v.ch for v in view_chars)
        if expect_text is not None and expect_text != actual:
            raise AnchorError(
                "the selection text no longer matches expect_text",
                expected=expect_text, actual=actual)
        nl = self._view[p - 1].cid if p > 0 else ""
        nr = self._view[p + count].cid if p + count < len(self._view) else ""
        raw_recs = [self._char_by_id[v.cid] for v in view_chars]
        for rec in raw_recs:
            rec.deleted_by = op_id or f"score:{self._seq + 1}"
        self._rebuild_view()
        record = {
            "kind": "local_op", "op_id": op_id, "client_id": client_id,
            "op_kind": "delete", "index": p, "left": nl, "right": nr,
            "text": actual, "char_ids": ids, "count": count,
        }
        if kind is OpKind.REPLACE:
            new_ids = self._new_local_ids(len(text))
            new_recs = [LocalChar(cid=cid, ch=ch, client_id=client_id)
                        for cid, ch in zip(new_ids, text)]
            for rec in new_recs:
                self._char_by_id[rec.cid] = rec
            raw_at = self.items.index(raw_recs[0])
            self.items[raw_at:raw_at] = new_recs
            record.update(op_kind="replace", replacement_text=text,
                          replacement_ids=new_ids, removed_ids=ids,
                          removed_text=actual)
            self._rebuild_view()
            entry = LocalUndoEntry(
                entry_id=self._new_entry_id(), client_id=client_id,
                kind=OpKind.REPLACE, char_ids=tuple(new_ids), text=text,
                removed_ids=tuple(ids), removed_text=actual, count=count,
                left=nl, right=nr)
        else:
            if text:
                raise ValidationError("a delete does not carry inserted text")
            entry = LocalUndoEntry(
                entry_id=self._new_entry_id(), client_id=client_id,
                kind=OpKind.DELETE, removed_ids=tuple(ids), removed_text=actual,
                count=count, left=nl, right=nr)
        self._bump(record)
        self._stack.append(entry)
        record["undo_entry_id"] = entry.entry_id
        return record

    # ------------------------------------------------------------------
    # Bind / unbind
    # ------------------------------------------------------------------
    def bind(self, *, segment_id: str, ref_id: str,
             index: Optional[int], left: str, right: str,
             affinity: str) -> dict:
        p = self._resolve_gap(left, right, index, affinity, "bind")
        # Binding strictly inside a reference would nest references; refuse.
        scope, _, _ = self._classify_gap(p)
        if scope == "segment":
            raise ReferenceConflict(
                "a reference cannot be inserted inside another reference; "
                "choose a gap at a reference boundary")
        raw = self._raw_index_at_gap(p)
        node = RefNode(ref_id=ref_id, segment_id=segment_id)
        self.items.insert(raw, node)
        record = {
            "kind": "bind", "ref_id": ref_id, "segment_id": segment_id,
            "left": left, "right": right, "index": p, "affinity": affinity,
        }
        self._bump(record)
        return record

    def unbind(self, ref_id: str) -> dict:
        raw = self._node_index_of(ref_id)
        if raw is None:
            raise NotFoundError(f"this score has no reference {ref_id!r}",
                                ref_id=ref_id)
        node = self.items[raw]
        segment = self._segment_lookup(node.segment_id)
        rendered = [v for v in self._view if v.ref_id == ref_id]
        local_recs = [
            LocalChar(cid=v.cid, ch=v.ch, client_id=f"unbind:{ref_id}")
            for v in rendered
        ]
        for rec in local_recs:
            self._char_by_id[rec.cid] = rec
        self.items[raw:raw + 1] = local_recs
        record = {
            "kind": "unbind", "ref_id": ref_id, "segment_id": node.segment_id,
            "text": "".join(r.ch for r in local_recs),
            "char_ids": [r.cid for r in local_recs],
        }
        self._bump(record)
        return record

    # ------------------------------------------------------------------
    # Segment propagation
    # ------------------------------------------------------------------
    def apply_segment_sync(self, segment_id: str, op: dict) -> Optional[dict]:
        """Render one segment operation onto every connected reference.

        Returns the score's own change record, or ``None`` if the score has no
        connected reference to this segment.
        """
        refs = self.ref_ids_for(segment_id)
        if not refs:
            return None
        before = {v.cid: v.ch for v in self._view}
        self._rebuild_view()
        after = {v.cid: v.ch for v in self._view}
        record = {
            "kind": "segment_sync", "segment_id": segment_id,
            "segment_version": op["seq"], "op_id": op.get("op_id"),
            "op_kind": op["kind"], "ref_ids": refs, "op": op,
            "before": [{"id": k, "ch": v} for k, v in before.items()],
            "after": [{"id": k, "ch": v} for k, v in after.items()],
        }
        self._bump(record)
        return record

    # ------------------------------------------------------------------
    # Local undo (local text edits only)
    # ------------------------------------------------------------------
    def undo(self, client_id: str, entry_id: Optional[str] = None) -> dict:
        mine = [e for e in self._stack if e.client_id == client_id]
        if not mine:
            raise UndoUnavailableError(
                "this user has no local score edit left to undo",
                reason="nothing_to_undo", client_id=client_id)
        entry = mine[-1]
        if entry_id is not None and entry_id != entry.entry_id:
            raise UndoUnavailableError(
                "only the most recent outstanding local edit can be undone",
                reason="not_most_recent", entry_id=entry_id)
        self._plan_local_inverse(entry)
        before = [{"id": v.cid, "ch": v.ch} for v in self._view]
        if entry.kind is OpKind.INSERT:
            for cid in entry.char_ids:
                self._char_by_id[cid].deleted_by = f"undo:{entry.entry_id}"
        elif entry.kind is OpKind.DELETE:
            self._revive(entry.removed_ids, entry.left, entry.right)
        else:  # REPLACE
            for cid in entry.char_ids:
                self._char_by_id[cid].deleted_by = f"undo:{entry.entry_id}"
            self._rebuild_view()
            self._revive(entry.removed_ids, entry.left, entry.right)
        self._stack.remove(entry)
        self._rebuild_view()
        after = [{"id": v.cid, "ch": v.ch} for v in self._view]
        record = {
            "kind": "local_undo", "client_id": client_id,
            "entry_id": entry.entry_id, "target_op_id": _first_op_id(entry),
            "undo_of_entry": entry.entry_id,
            "entry": entry.to_dict(),
            "before": before, "after": after,
        }
        self._bump(record)
        return record

    def _plan_local_inverse(self, entry: LocalUndoEntry) -> None:
        """The same safety semantics as document.Engine, over local chars."""
        if entry.kind is OpKind.INSERT:
            positions = []
            missing = []
            for cid in entry.char_ids:
                rec = self._char_by_id.get(cid)
                if rec is None or not rec.live:
                    missing.append(cid)
                else:
                    positions.append(self._view_pos[cid])
            if missing:
                self._drop(entry)
                raise UndoUnavailableError(
                    "some of the local text this edit added was removed later, "
                    "so the edit cannot be undone as a whole",
                    reason="text_deleted_remotely", missing=missing)
            start, end = min(positions), max(positions) + 1
            intruders = [v.cid for v in self._view[start:end]
                         if v.cid not in set(entry.char_ids)]
            if positions != list(range(start, end)) or intruders:
                self._drop(entry)
                raise UndoUnavailableError(
                    "later text was inserted inside this edit, so undoing it "
                    "would remove characters that are not part of it",
                    reason="blocked_by_other_insert", blocking_chars=intruders)
            return
        # DELETE: removed characters must still be dead and the gap between
        # the surviving anchors must still be empty of other text.  REPLACE
        # fills that gap with the edit's own added block, which is checked
        # separately via the intact-block rule above.
        for cid in entry.removed_ids:
            rec = self._char_by_id.get(cid)
            if rec is None:
                self._drop(entry)
                raise UndoUnavailableError(
                    "the removed text no longer exists",
                    reason="unknown_characters", missing=[cid])
            if rec.live:
                self._drop(entry)
                raise UndoUnavailableError(
                    "the removed text is already back in the score",
                    reason="already_restored", present=cid)
        if entry.kind is OpKind.REPLACE:
            return
        length = len(self._view)
        lp = self._view_pos.get(entry.left) if entry.left else -1
        rp = self._view_pos.get(entry.right) if entry.right else length
        if (entry.left and lp is None) or (entry.right and rp is None):
            self._drop(entry)
            raise UndoUnavailableError(
                "the text surrounding this edit changed",
                reason="dependency_changed")
        if rp < lp + 1:
            self._drop(entry)
            raise UndoUnavailableError(
                "the anchors of this edit are no longer in order",
                reason="dependency_changed")
        intruders = [v.cid for v in self._view[lp + 1:rp]]
        if intruders:
            self._drop(entry)
            raise UndoUnavailableError(
                "another edit inserted text where this edit removed text, so "
                "the removed block cannot be restored",
                reason="blocked_by_other_insert", blocking_chars=intruders)

    def _drop(self, entry: LocalUndoEntry) -> None:
        # Match the engine's rule: an unusable entry is discarded so the next
        # undo reaches the user's previous edit; nothing is changed.
        try:
            self._stack.remove(entry)
        except ValueError:
            pass

    def _revive(self, ids: Sequence[str], left: str, right: str) -> None:
        recs = [self._char_by_id[cid] for cid in ids]
        for rec in recs:
            rec.deleted_by = None
        revive_set = {r.cid for r in recs}
        # Drop revived records from any old raw slot, then re-render so the
        # anchor positions describe the live surrounding text.
        self.items = [it for it in self.items
                      if not (isinstance(it, LocalChar) and it.cid in revive_set)]
        self._rebuild_view()
        # The restore gap is between the two surviving view anchors; either
        # anchor may itself be a (qualified) reference character.
        if right:
            p = self._view_pos[right]
        elif left:
            p = self._view_pos[left] + 1
        else:
            p = 0
        raw = self._raw_index_at_gap(p)
        self.items[raw:raw] = recs
        self._rebuild_view()


def _first_op_id(entry: LocalUndoEntry) -> Optional[str]:
    # LocalUndoEntry does not keep the op id; the record is identified by the
    # entry id, which is enough for local undo bookkeeping.
    return None


# ----------------------------------------------------------------------
# Composition drafts over a named score
# ----------------------------------------------------------------------
@dataclass
class ScoreComposition:
    client_id: str
    composition_id: str
    score_id: str
    affinity: str
    left: str = ""
    right: str = ""
    selection_ids: Tuple[str, ...] = ()
    selection_text: str = ""
    ref_id: Optional[str] = None
    text: str = ""
    version: int = 1
    doc_version: int = 0
    epoch: int = 0
    state: str = "composing"
    conflict: Optional[Conflict] = None
    position: int = 0

    @property
    def has_selection(self) -> bool:
        return bool(self.selection_ids)

    def snapshot(self, *, include_text: bool = True) -> dict:
        payload = {
            "composition_id": self.composition_id,
            "client_id": self.client_id,
            "score_id": self.score_id,
            "state": self.state,
            "version": self.version,
            "doc_version": self.doc_version,
            "epoch": self.epoch,
            "affinity": self.affinity,
            "anchors": {"left": self.left, "right": self.right},
            "ref_id": self.ref_id,
            "selection": (
                {"ids": list(self.selection_ids), "text": self.selection_text}
                if self.has_selection else None
            ),
            "position": self.position,
            "conflict": self.conflict.to_dict() if self.conflict else None,
        }
        if include_text:
            payload["text"] = self.text
            payload["text_codepoints"] = len(self.text)
        return payload


class ScoreCompositionManager:
    """Private IME-style drafts bound to one named score's rendered view."""

    def __init__(self, score: ScoreDoc):
        self.score = score
        self._comps: Dict[str, ScoreComposition] = {}
        self._counter = 0

    def active(self) -> List[dict]:
        out = []
        for comp in self._comps.values():
            self._refresh(comp)
            out.append({
                "client_id": comp.client_id,
                "composition_id": comp.composition_id,
                "state": comp.state,
                "doc_version": comp.doc_version,
                "version": comp.version,
                "ref_id": comp.ref_id,
            })
        return out

    def get(self, client_id: str) -> ScoreComposition:
        comp = self._comps.get(client_id)
        if comp is None:
            raise NoCompositionError(
                f"{client_id!r} has no open composition on this score",
                client_id=client_id)
        self._refresh(comp)
        return comp

    def has(self, client_id: str) -> bool:
        return client_id in self._comps

    def begin(self, client_id: str, *, left=None, right=None, index=None,
              affinity="right", target_ids=None, start=None, end=None,
              text="", base_version=None) -> ScoreComposition:
        if not client_id or not isinstance(client_id, str):
            raise ValidationError("client_id must be a non-empty string")
        if client_id in self._comps:
            raise CompositionError(
                "this device already has an open composition on this score")
        if base_version is not None:
            _check_base(base_version, self.score.version, "score")
        _sanitize(text)
        if affinity not in ("left", "right"):
            raise ValidationError("affinity must be 'left' or 'right'")
        sel_ids, sel_text, left, right, ref_id = self._resolve_region(
            left=left, right=right, index=index, target_ids=target_ids,
            start=start, end=end)
        self._counter += 1
        comp = ScoreComposition(
            client_id=client_id,
            composition_id=f"scomp-{self._counter}",
            score_id=self.score.score_id,
            affinity=affinity, left=left, right=right,
            selection_ids=tuple(sel_ids), selection_text=sel_text,
            ref_id=ref_id, text=text, version=1,
            doc_version=self.score.version, epoch=0)
        self._comps[client_id] = comp
        self._refresh(comp, force=True)
        return comp

    def update(self, client_id: str, text: str, *, version=None) -> ScoreComposition:
        _sanitize(text)
        comp = self.get(client_id)
        if version is not None and version != comp.version:
            raise StaleCompositionVersion(
                "stale composition version", expected=comp.version, received=version,
                composition=comp.snapshot())
        comp.text = text
        comp.version += 1
        return comp

    def relocate(self, client_id: str, *, left=None, right=None, index=None,
                 affinity=None, target_ids=None, start=None, end=None,
                 version=None) -> ScoreComposition:
        comp = self.get(client_id)
        if version is not None and version != comp.version:
            raise StaleCompositionVersion(
                "stale composition version", expected=comp.version, received=version,
                composition=comp.snapshot())
        if affinity is not None:
            if affinity not in ("left", "right"):
                raise ValidationError("affinity must be 'left' or 'right'")
            comp.affinity = affinity
        sel_ids, sel_text, new_left, new_right, ref_id = self._resolve_region(
            left=left, right=right, index=index, target_ids=target_ids,
            start=start, end=end)
        comp.selection_ids = tuple(sel_ids)
        comp.selection_text = sel_text
        comp.left, comp.right, comp.ref_id = new_left, new_right, ref_id
        comp.conflict = None
        comp.state = "composing"
        comp.version += 1
        comp.doc_version = self.score.version
        comp.epoch += 1
        self._refresh(comp)
        return comp

    def cancel(self, client_id: str) -> dict:
        comp = self._comps.pop(client_id, None)
        if comp is None:
            raise NoCompositionError("no open composition on this score",
                                     client_id=client_id)
        return {"cancelled": True, "composition_id": comp.composition_id}

    def reopen(self, client_id: str) -> ScoreComposition:
        comp = self._comps.get(client_id)
        if comp is None:
            raise NoCompositionError(
                "no draft is stored for this device on this score",
                client_id=client_id)
        self._refresh(comp)
        return comp

    def check(self, client_id: str) -> dict:
        comp = self.get(client_id)
        return {
            "ok": comp.conflict is None,
            "doc_version": comp.doc_version,
            "epoch": comp.epoch,
            "conflict": comp.conflict.to_dict() if comp.conflict else None,
            "composition": comp.snapshot(),
        }

    def commit(self, client_id: str, *, text=None, version=None,
               op_id=None) -> dict:
        comp = self.get(client_id)
        if version is not None and version != comp.version:
            raise StaleCompositionVersion(
                "stale composition version", expected=comp.version, received=version,
                composition=comp.snapshot())
        if text is not None:
            _sanitize(text)
            comp.text = text
            comp.version += 1
        if comp.conflict is not None:
            raise CompositionConflict(
                comp.conflict.message, conflict=comp.conflict.to_dict(),
                composition=comp.snapshot(), draft_retained=True)
        if comp.ref_id is not None and self.score.ref_node(comp.ref_id) is None:
            comp.state = "conflicted"
            comp.conflict = Conflict(
                code="reference_unbound",
                message="the shared reference this draft was editing has been "
                        "unbound; reselect the local text and confirm again",
                doc_version=self.score.version,
                details={"ref_id": comp.ref_id})
            raise CompositionConflict(
                comp.conflict.message, conflict=comp.conflict.to_dict(),
                composition=comp.snapshot(), draft_retained=True)
        try:
            outcome = self._committer(comp, op_id)
        except CompositionConflict:
            raise
        except EngineError as exc:
            # Stale base, reference boundary and segment-empty conflicts all
            # keep the draft so the user can relocate and confirm again.
            comp.state = "conflicted"
            comp.conflict = Conflict(
                code=getattr(exc, "code", "edit_conflict"),
                message=exc.message,
                doc_version=self.score.version,
                details=getattr(exc, "details", {}) or {})
            raise CompositionConflict(
                comp.conflict.message, conflict=comp.conflict.to_dict(),
                composition=comp.snapshot(), draft_retained=True) from exc
        self._comps.pop(client_id, None)
        return {"committed": True, "composition": comp.snapshot(), **outcome}

    # Injected by the SharedService so commits flow through smart edit routing.
    _committer: Callable[[ScoreComposition, Optional[str]], dict] = None  # type: ignore

    # ------------------------------------------------------------------
    def _resolve_region(self, *, left, right, index, target_ids, start, end):
        score = self.score
        if target_ids is not None or start is not None or end is not None:
            if target_ids is not None:
                ids = list(target_ids)
            else:
                if not isinstance(start, int) or not isinstance(end, int) \
                        or isinstance(start, bool) or isinstance(end, bool):
                    raise ValidationError("a selection needs target_ids or start and end")
                if start < 0 or end <= start or end > score.length:
                    raise AnchorError("selection is outside the score",
                                      start=start, end=end, length=score.length)
                ids = [score.id_at(i) for i in range(start, end)]
            if not ids:
                raise ValidationError("a selection must contain at least one character")
            positions = []
            for cid in ids:
                p = score.position_of(cid)
                if p is None:
                    raise AnchorError(
                        "selection contains a character that no longer exists",
                        id=cid)
                positions.append(p)
            begin = min(positions)
            if positions != list(range(begin, begin + len(ids))):
                raise AnchorError("selection characters are not contiguous", ids=ids)
            text = "".join(score.view()[i].ch for i in range(begin, begin + len(ids)))
            left = score.id_at(begin - 1) or ""
            right = score.id_at(begin + len(ids)) or ""
            ref_ids = {score.view()[i].ref_id for i in range(begin, begin + len(ids))}
            ref_id = next(iter(ref_ids)) if len(ref_ids) == 1 and None not in ref_ids else None
            return ids, text, left, right, ref_id
        if left is None and right is None:
            if index is None:
                index = score.length
            if not isinstance(index, int) or isinstance(index, bool) \
                    or index < 0 or index > score.length:
                raise AnchorError("caret index is outside the score",
                                  index=index, length=score.length)
            left, right = score.neighbour_ids(index)
        else:
            left = left or ""
            right = right or ""
        ref_id = None
        if left and right:
            lv = score.view()[score.position_of(left)]
            rv = score.view()[score.position_of(right)]
            if lv.ref_id is not None and lv.ref_id == rv.ref_id:
                ref_id = lv.ref_id
        return [], "", left, right, ref_id

    def _refresh(self, comp: ScoreComposition, force: bool = False) -> None:
        if not force and comp.doc_version == self.score.version:
            return
        comp.doc_version = self.score.version
        comp.epoch += 1
        if comp.has_selection:
            self._place_selection(comp)
        else:
            self._place_insert(comp)

    def _place_insert(self, comp: ScoreComposition) -> None:
        score = self.score
        missing = [a for a in (comp.left, comp.right) if a and score.position_of(a) is None]
        if missing:
            self._fail(comp, "anchor_deleted",
                       "characters this composition is anchored to were deleted "
                       "or unbound", missing=missing)
            return
        try:
            p = score._resolve_gap(comp.left, comp.right, None,
                                   comp.affinity, "composition")
        except AnchorError as exc:
            self._fail(comp, "anchor_deleted", str(exc), **(exc.details or {}))
            return
        comp.position = p
        comp.state = "composing"
        comp.conflict = None

    def _place_selection(self, comp: ScoreComposition) -> None:
        score = self.score
        missing = [cid for cid in comp.selection_ids if score.position_of(cid) is None]
        if missing:
            self._fail(comp, "selection_deleted",
                       "characters this composition was replacing were removed",
                       missing=missing)
            return
        positions = sorted(score.position_of(cid) for cid in comp.selection_ids)
        if positions != list(range(positions[0], positions[0] + len(positions))):
            self._fail(comp, "selection_changed",
                       "text was inserted inside the selection this composition "
                       "was replacing")
            return
        comp.position = positions[0]
        comp.state = "composing"
        comp.conflict = None

    def _fail(self, comp: ScoreComposition, code: str, message: str, **details) -> None:
        comp.state = "conflicted"
        comp.conflict = Conflict(code=code, message=message,
                                 doc_version=self.score.version, details=details)


# ----------------------------------------------------------------------
# The service owning named scores, segments and their persistence
# ----------------------------------------------------------------------
class SharedService:
    """All shared-segment workflow, guarded by one re-entrant lock."""

    def __init__(self, persist: Optional[Callable[[dict], None]] = None):
        self._segments: Dict[str, Engine] = {}
        self._scores: Dict[str, ScoreDoc] = {}
        self._compositions: Dict[str, ScoreCompositionManager] = {}
        self._trials: Dict[str, TrialDoc] = {}
        self._counters = {"ref": 0, "op": 0, "trial": 0}
        self.lock = threading.RLock()
        self._persist_cb = persist
        # Global observers of every committed main-score bump.  Each score also
        # carries the fan-out bound below, so scores created or restored later
        # notify the same listeners.
        self._score_listeners: List[Callable[[ScoreDoc, dict], None]] = []
        self._score_fanout: Callable[[ScoreDoc, dict], None] = \
            self._notify_score_change
        # Optional rollback hook for auxiliary durable stores (release plans).
        self._restore_releases_snapshot: Optional[Callable[[Optional[dict]], None]] = None

    # -- persistence boundary ------------------------------------------
    def _persist(self, snapshot_state: Callable[[], dict]) -> None:
        if self._persist_cb is None:
            return
        self._persist_cb(snapshot_state())

    def add_score_listener(self, callback: Callable[[ScoreDoc, dict], None]) -> None:
        """Subscribe to every committed change of every named score."""
        with self.lock:
            self._score_listeners.append(callback)

    def _notify_score_change(self, score: ScoreDoc, record: dict) -> None:
        for callback in tuple(self._score_listeners):
            callback(score, record)

    # -- listings / lookups --------------------------------------------
    def list_segments(self) -> List[dict]:
        with self.lock:
            return [self._segment_summary(sid) for sid in sorted(self._segments)]

    def list_scores(self) -> List[dict]:
        with self.lock:
            return [{"score_id": sid, "version": s.version,
                     "length": s.length, "references": s.references()}
                    for sid, s in sorted(self._scores.items())]

    def get_segment(self, segment_id: str) -> Engine:
        seg = self._segments.get(segment_id)
        if seg is None:
            raise NotFoundError(f"unknown segment {segment_id!r}",
                                segment_id=segment_id)
        return seg

    def get_score(self, score_id: str) -> ScoreDoc:
        score = self._scores.get(score_id)
        if score is None:
            raise NotFoundError(f"unknown score {score_id!r}", score_id=score_id)
        return score

    def _segment_summary(self, segment_id: str) -> dict:
        engine = self.get_segment(segment_id)
        refs = []
        for score in self._scores.values():
            refs.extend({"score_id": score.score_id, "ref_id": r["ref_id"]}
                        for r in score.references()
                        if r["segment_id"] == segment_id)
        return {"segment_id": segment_id, "version": engine.version,
                "text": engine.text, "length": engine.length, "references": refs}

    def segment_snapshot(self, segment_id: str) -> dict:
        with self.lock:
            engine = self.get_segment(segment_id)
            return {"segment_id": segment_id, **engine.snapshot(),
                    "references": self._segment_summary(segment_id)["references"]}

    def score_snapshot(self, score_id: str) -> dict:
        with self.lock:
            return self.get_score(score_id).snapshot()

    # -- creation -------------------------------------------------------
    def create_segment(self, segment_id: str, text: str) -> dict:
        _check_name(segment_id, "segment_id")
        if not isinstance(text, str) or text == "":
            raise ValidationError("a shared segment must contain non-empty text")
        _sanitize(text)
        with self.lock:
            if segment_id in self._segments:
                raise NameConflict(f"segment {segment_id!r} already exists",
                                   segment_id=segment_id)
            with self._transaction():
                self._segments[segment_id] = Engine(text)
                self._safe_persist()
            return self._segment_summary(segment_id)

    def create_score(self, score_id: str, text: str = "") -> dict:
        _check_name(score_id, "score_id")
        if not isinstance(text, str):
            raise ValidationError("score text must be a string")
        _sanitize(text)
        with self.lock:
            if score_id in self._scores:
                raise NameConflict(f"score {score_id!r} already exists",
                                   score_id=score_id)
            with self._transaction():
                score = ScoreDoc(score_id, text)
                self._attach(score)
                self._scores[score_id] = score
                manager = ScoreCompositionManager(score)
                manager._committer = self._commit_composition
                self._compositions[score_id] = manager
                self._safe_persist()
            return score.snapshot()

    def _attach(self, score: ScoreDoc) -> None:
        score._segment_lookup = lambda sid: self.get_segment(sid)
        score.refresh()
        if self._score_fanout not in score.change_listeners:
            score.change_listeners.append(self._score_fanout)

    def compositions(self, score_id: str) -> ScoreCompositionManager:
        return self._compositions[score_id]

    # -- trial drafts ----------------------------------------------------
    def open_trial(self, score_id: str, *, client_id: str,
                   trial_id: Optional[str] = None,
                   base_version: Optional[int] = None) -> dict:
        with self.lock:
            score = self.get_score(score_id)
            _check_base(base_version, score.version, "score")
            if not client_id or not isinstance(client_id, str):
                raise ValidationError("client_id must be a non-empty string")
            if trial_id is not None:
                _check_name(trial_id, "trial_id")
            with self._transaction():
                if trial_id is None:
                    self._counters["trial"] = self._counters.get("trial", 0) + 1
                    trial_id = f"trial-{self._counters['trial']}"
                elif trial_id in self._trials:
                    raise NameConflict(
                        f"trial {trial_id!r} already exists", trial_id=trial_id)
                trial = TrialDoc.open(trial_id, score, client_id)
                self._trials[trial_id] = trial
                self._safe_persist()
            return trial.snapshot()

    def get_trial(self, trial_id: str) -> TrialDoc:
        trial = self._trials.get(trial_id)
        if trial is None:
            raise NotFoundError(f"unknown trial {trial_id!r}", trial_id=trial_id)
        return trial

    def list_trials(self, score_id: Optional[str] = None) -> List[dict]:
        with self.lock:
            trials = self._trials.values()
            if score_id is not None:
                trials = [t for t in trials if t.state.score_id == score_id]
            return [{
                "trial_id": t.state.trial_id,
                "score_id": t.state.score_id,
                "client_id": t.state.client_id,
                "status": t.state.status,
                "version": t.version,
                "base_score_version": t.state.base_score_version,
            } for t in trials]

    def trial_snapshot(self, trial_id: str) -> dict:
        with self.lock:
            return self.get_trial(trial_id).snapshot()

    def edit_trial(self, trial_id: str, *, client_id: str, kind, text="",
                   index=None, left=None, right=None, affinity="right",
                   count=None, target_ids=None,
                   expect_text=None) -> dict:
        with self.lock:
            trial = self.get_trial(trial_id)
            with self._transaction():
                record = trial.edit(
                    client_id=client_id, kind=kind, text=text, index=index,
                    left=left or "", right=right or "", affinity=affinity,
                    count=count, target_ids=target_ids,
                    expect_text=expect_text)
                self._safe_persist()
            return {"trial": trial.snapshot(), "record": record}

    def preview_trial(self, trial_id: str) -> dict:
        with self.lock:
            trial = self.get_trial(trial_id)
            score = self.get_score(trial.state.score_id)
            return trial.preview(score)

    def merge_trial(self, trial_id: str, *, selected, score_version=None,
                    trial_version=None, client_id: Optional[str] = None,
                    op_id=None) -> dict:
        with self.lock:
            trial = self.get_trial(trial_id)
            score = self.get_score(trial.state.score_id)
            if trial.state.status != "open":
                raise ValidationError(
                    "this trial is already closed", status=trial.state.status)
            if score_version is None or trial_version is None:
                raise ValidationError(
                    "a merge needs both the score_version and trial_version "
                    "of the preview it was prepared from")
            with self._transaction():
                op_id = self._op_id(op_id, "trial")
                record = merge_into_score(
                    trial, score, selected,
                    score_version=score_version, trial_version=trial_version,
                    client_id=client_id or trial.state.client_id,
                    op_id=op_id,
                    new_local_id=lambda n: score._new_local_ids(n))
                trial.state.status = "merged"
                trial.state.merged_into_version = score.version
                trial.state.merge_record = {
                    "seq": record["seq"], "op_id": record["op_id"],
                    "selected_item_ids": record["selected_item_ids"]}
                self._safe_persist()
            return {"score": score.snapshot(), "record": record,
                    "trial": trial.snapshot()}

    def discard_trial(self, trial_id: str) -> dict:
        with self.lock:
            trial = self.get_trial(trial_id)
            with self._transaction():
                del self._trials[trial_id]
                self._safe_persist()
            return {"discarded": True, "trial_id": trial_id}

    # -- op ids ---------------------------------------------------------
    def _op_id(self, hint: Optional[str], kind: str) -> str:
        if hint:
            return hint
        self._counters["op"] += 1
        return f"{kind}-{self._counters['op']}"

    # -- bind / unbind --------------------------------------------------
    def bind(self, score_id: str, *, segment_id: str, client_id: str = "server",
             index=None, left=None, right=None, affinity="right",
             base_version=None, op_id=None) -> dict:
        with self.lock:
            score = self.get_score(score_id)
            self.get_segment(segment_id)  # 404 if missing
            _check_base(base_version, score.version, "score")
            with self._transaction():
                self._counters["ref"] += 1
                ref_id = f"ref-{self._counters['ref']}"
                record = score.bind(
                    segment_id=segment_id, ref_id=ref_id, index=index,
                    left=left or "", right=right or "", affinity=affinity)
                record["client_id"] = client_id
                record["op_id"] = self._op_id(op_id, "bind")
                self._safe_persist()
            return {"score": score.snapshot(), "record": record,
                    "ref_id": ref_id}

    def unbind(self, score_id: str, ref_id: str, *, base_version=None) -> dict:
        with self.lock:
            score = self.get_score(score_id)
            _check_base(base_version, score.version, "score")
            with self._transaction():
                record = score.unbind(ref_id)
                self._safe_persist()
            return {"score": score.snapshot(), "record": record}

    # -- smart editing from a named score -------------------------------
    def edit_score(self, score_id: str, *, client_id: str, kind, text="",
                   index=None, left=None, right=None, affinity="right",
                   count=None, target_ids=None, expect_text=None,
                   op_id=None, base_version=None) -> dict:
        with self.lock:
            score = self.get_score(score_id)
            _check_base(base_version, score.version, "score")
            kind = _as_kind(kind)
            if kind is OpKind.REPLACE and text == "":
                kind = OpKind.DELETE
            with self._transaction():
                op_id = self._op_id(op_id, "edit")
                if kind is OpKind.INSERT:
                    p = score._resolve_gap(left or "", right or "", index,
                                           affinity, "insert")
                    scope, node, where = score._classify_gap(p)
                    if scope == "local":
                        record = score.apply_local(
                            client_id=client_id, kind=OpKind.INSERT, text=text,
                            index=p, affinity=affinity, op_id=op_id)
                        self._safe_persist()
                        return {"scope": "local", "score": score.snapshot(),
                                "record": record}
                    seg = self.get_segment(node.segment_id)
                    sleft, sright = seg.neighbour_ids(where)
                    result = seg.apply(
                        client_id=client_id, kind=OpKind.INSERT, text=text,
                        index=where, left=sleft, right=sright, affinity=affinity,
                        op_id=op_id, origin="local", reason="via_reference")
                    self._propagate(node.segment_id, result.record.to_dict())
                    self._safe_persist()
                    return {"scope": "segment", "ref_id": node.ref_id,
                            "segment_id": node.segment_id,
                            "score": score.snapshot(),
                            "segment": self._segment_summary(node.segment_id),
                            "result": result.to_dict(include_texts=True)}

                # delete / replace over the rendered view
                if target_ids is not None and count is None:
                    count = len(target_ids)
                if not isinstance(count, int) or isinstance(count, bool) or count <= 0:
                    raise ValidationError("the edit needs a positive count")
                p = score._resolve_span(list(target_ids) if target_ids else None,
                                        left or "", right or "", index, count,
                                        expect_text)
                scope, node, seg_ids = score._classify_span(p, count)
                if scope == "local":
                    record = score.apply_local(
                        client_id=client_id, kind=kind, text=text,
                        target_ids=seg_ids, count=count,
                        expect_text=expect_text, op_id=op_id)
                    self._safe_persist()
                    return {"scope": "local", "score": score.snapshot(),
                            "record": record}
                seg = self.get_segment(node.segment_id)
                if kind is OpKind.DELETE and count == seg.length:
                    raise ReferenceConflict(
                        "this edit would empty the shared segment; edit the "
                        "segment ends directly or replace the text instead",
                        reason="segment_would_be_empty",
                        segment_id=node.segment_id, ref_id=node.ref_id)
                result = seg.apply(
                    client_id=client_id, kind=kind, text=text,
                    target_ids=seg_ids, count=count, expect_text=expect_text,
                    op_id=op_id, origin="local", reason="via_reference")
                self._propagate(node.segment_id, result.record.to_dict())
                self._safe_persist()
                return {"scope": "segment", "ref_id": node.ref_id,
                        "segment_id": node.segment_id,
                        "score": score.snapshot(),
                        "segment": self._segment_summary(node.segment_id),
                        "result": result.to_dict(include_texts=True)}

    # -- direct segment editing -----------------------------------------
    def edit_segment(self, segment_id: str, *, client_id: str, kind, text="",
                     index=None, left=None, right=None, affinity="right",
                     count=None, target_ids=None, expect_text=None,
                     op_id=None, base_version=None) -> dict:
        with self.lock:
            seg = self.get_segment(segment_id)
            _check_base(base_version, seg.version, "segment")
            kind = _as_kind(kind)
            if kind is OpKind.REPLACE and text == "":
                kind = OpKind.DELETE
            if kind is OpKind.DELETE:
                n = count if count is not None else (
                    len(target_ids) if target_ids else
                    len(expect_text) if expect_text is not None else 0)
                if n and n >= seg.length:
                    raise ReferenceConflict(
                        "this edit would empty the shared segment",
                        reason="segment_would_be_empty", segment_id=segment_id)
            with self._transaction():
                op_id = self._op_id(op_id, "sedit")
                result = seg.apply(
                    client_id=client_id, kind=kind, text=text, index=index,
                    left=left or "", right=right or "", affinity=affinity,
                    count=count, target_ids=target_ids,
                    expect_text=expect_text, op_id=op_id, origin="local",
                    reason="direct_segment_edit")
                self._propagate(segment_id, result.record.to_dict())
                self._safe_persist()
            return {"segment": self._segment_summary(segment_id),
                    "result": result.to_dict(include_texts=True),
                    "affected_scores": sorted(
                        s.score_id for s in self._scores.values()
                        if s.ref_ids_for(segment_id))}

    def undo_segment(self, segment_id: str, client_id: str, *,
                     entry_id=None, base_version=None) -> dict:
        with self.lock:
            seg = self.get_segment(segment_id)
            _check_base(base_version, seg.version, "segment")
            with self._transaction():
                result = seg.undo(client_id, entry_id=entry_id,
                                  strict_version=None)
                self._propagate(segment_id, result.record.to_dict(),
                                undo=True)
                self._safe_persist()
            return {"segment": self._segment_summary(segment_id),
                    "result": result.to_dict(include_texts=True),
                    "affected_scores": sorted(
                        s.score_id for s in self._scores.values()
                        if s.ref_ids_for(segment_id))}

    def segment_undo_stack(self, segment_id: str, client_id: str) -> dict:
        with self.lock:
            seg = self.get_segment(segment_id)
            return {"segment_id": segment_id, "client_id": client_id,
                    "stack": seg.undo_stack(client_id)}

    # -- score-local undo -----------------------------------------------
    def undo_score(self, score_id: str, client_id: str, *,
                   entry_id=None, base_version=None) -> dict:
        with self.lock:
            score = self.get_score(score_id)
            _check_base(base_version, score.version, "score")
            with self._transaction():
                record = score.undo(client_id, entry_id=entry_id)
                self._safe_persist()
            return {"score": score.snapshot(), "record": record}

    def score_undo_stack(self, score_id: str, client_id: str) -> dict:
        with self.lock:
            score = self.get_score(score_id)
            return {"score_id": score_id, "client_id": client_id,
                    "stack": score.undo_stack(client_id)}

    # -- propagation ----------------------------------------------------
    def _propagate(self, segment_id: str, op: dict, *, undo: bool = False) -> None:
        for score in self._scores.values():
            if score.ref_ids_for(segment_id):
                rec = score.apply_segment_sync(segment_id, op)
                if rec is not None:
                    rec["propagated_undo"] = undo

    # -- transaction / durability ---------------------------------------
    def _transaction(self):
        return _Transaction(self)

    def _safe_persist(self) -> None:
        if self._persist_cb is None:
            return
        from .persistence import export_state
        self._persist_cb(export_state(self))

    def install_state(self, state: dict) -> None:
        """Used by persistence at startup; replaces every in-memory object."""
        from .persistence import import_state
        restored = import_state(state)
        self._segments = restored["segments"]
        self._scores = restored["scores"]
        self._counters = restored["counters"]
        self._trials = restored.get("trials", {})
        self._compositions = {}
        for sid, score in self._scores.items():
            self._attach(score)
            manager = ScoreCompositionManager(score)
            manager._committer = self._commit_composition
            self._compositions[sid] = manager

    def _commit_composition(self, comp: "ScoreComposition",
                            op_id: Optional[str]) -> dict:
        """Turn a confirmed score draft into a routed edit or a clean no-op."""
        score = self.get_score(comp.score_id)
        if comp.has_selection:
            ids = list(comp.selection_ids)
            if comp.text == "":
                outcome = self.edit_score(
                    comp.score_id, client_id=comp.client_id,
                    kind=OpKind.DELETE, target_ids=ids, count=len(ids),
                    expect_text=comp.selection_text, op_id=op_id,
                    base_version=score.version)
            else:
                outcome = self.edit_score(
                    comp.score_id, client_id=comp.client_id,
                    kind=OpKind.REPLACE, text=comp.text, target_ids=ids,
                    count=len(ids), expect_text=comp.selection_text,
                    op_id=op_id, base_version=score.version)
        else:
            if comp.text == "":
                return {"committed_edit": None, "reason": "empty_composition",
                        "score": score.snapshot()}
            outcome = self.edit_score(
                comp.score_id, client_id=comp.client_id, kind=OpKind.INSERT,
                text=comp.text, left=comp.left, right=comp.right,
                affinity=comp.affinity, op_id=op_id,
                base_version=score.version)
        return {"committed_edit": outcome, "score": score.snapshot()}


class _Transaction:
    """Roll the whole service back to a snapshot on any failure."""

    def __init__(self, service: SharedService):
        self.service = service
        self.snapshot = None

    def __enter__(self):
        from .persistence import export_state
        self.snapshot = export_state(self.service)
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc is None:
            return False
        # Any failure inside the transaction (including a durability failure):
        # every score, segment and trial return to their pre-transaction state.
        from .persistence import import_state
        restored = import_state(self.snapshot)
        self.service._segments = restored["segments"]
        self.service._scores = restored["scores"]
        self.service._counters = restored["counters"]
        self.service._trials = restored.get("trials", {})
        for score in self.service._scores.values():
            self.service._attach(score)
        existing = self.service._compositions
        self.service._compositions = {
            sid: (existing[sid] if sid in existing
                  else ScoreCompositionManager(s))
            for sid, s in self.service._scores.items()}
        for sid, manager in self.service._compositions.items():
            manager.score = self.service._scores[sid]
            manager._committer = self.service._commit_composition
        # Roll back auxiliary stores (release plans/signature latches) that
        # observers may have updated while the failed transaction was open.
        restore_releases = getattr(
            self.service, "_restore_releases_snapshot", None)
        if callable(restore_releases):
            restore_releases(self.snapshot.get("releases"))
        return False

