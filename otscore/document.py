"""The shared document: operations, anchors, undo stacks and sessions.

Design summary
==============

Single orderer
    The server assigns every accepted operation the next ``version`` and
    applies it immediately.  Replicas (clients and composition scratchpads)
    apply the operations they receive in that order, so everyone converges.
    The engine never delays or re-orders an operation.

Identity of text
    Every character that enters the document gets a stable id: ``"<seq>:<n>"``
    for characters created by an operation (``<seq>`` is the version that
    created them), ``"init:<n>"`` for the initial text.  Clients send
    operations with *anchor* character ids:

    * inserts: ``left``/``right`` are the characters immediately around the
      insertion point (empty string means "start/end of document").  If
      another device inserted text between them first, ``affinity`` decides
      the order: ``"left"`` keeps the new text before the concurrent text,
      ``"right"`` keeps it after.  Either way every replica resolves it the
      same way;
    * deletes and replaces: ``target_ids`` names the exact characters to
      remove, or ``left``/``right`` enclose the selection, which must still
      hold exactly ``count`` characters.  A selection that changed is a
      conflict.

Undo
    Undo never replays an old range.  The engine plans the *inverse* of one
    specific past edit against the current document and refuses, with a
    machine-readable reason and a human explanation, when another user's later
    edits sit inside or across the affected text.  Undo is per user: each user
    has an independent stack of their own committed edits, and only the most
    recent outstanding one can be reversed.  Restoring deleted text revives
    the original characters (same ids), so a later undo of the edit that
    created them still works.  Composition drafts are never on any stack.

Code points
    Python strings are sequences of Unicode code points, so every index here
    is a code-point index.  The protocol passes text as JSON strings and
    positions as code-point counts (never UTF-16 units, never bytes).  Lone
    surrogates, which cannot survive UTF-8 on the wire, are rejected.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional, Sequence, Tuple

from .errors import (
    AnchorError,
    ConflictError,
    NotFoundError,
    StaleVersionError,
    UndoUnavailableError,
    ValidationError,
)

ORIGIN_LOCAL = "local"
ORIGIN_REMOTE = "remote"

AFFINITIES = ("left", "right")


class OpKind(str, Enum):
    INSERT = "insert"
    DELETE = "delete"
    REPLACE = "replace"
    PASSTHROUGH = "passthrough"


def _as_kind(kind) -> OpKind:
    if isinstance(kind, OpKind):
        return kind
    try:
        return OpKind(str(kind))
    except ValueError:
        raise ValidationError(f"unknown operation kind {kind!r}", kind=kind)


def _as_affinity(value) -> str:
    if value is None:
        return "right"
    if not isinstance(value, str) or value not in AFFINITIES:
        raise ValidationError("affinity must be 'left' or 'right'", affinity=value)
    return value


@dataclass
class CharRecord:
    cid: str
    ch: str
    client_id: str
    seq: int
    deleted_by: Optional[str] = None

    @property
    def live(self) -> bool:
        return self.deleted_by is None


@dataclass
class OpRecord:
    """An operation as accepted into the total order."""

    seq: int
    op_id: Optional[str]
    client_id: str
    origin: str
    kind: OpKind
    index: int
    left: str = ""
    right: str = ""
    text: str = ""
    removed_text: str = ""
    count: int = 0
    char_ids: Tuple[str, ...] = ()
    removed_ids: Tuple[str, ...] = ()
    affinity: str = "right"
    inv_op_id: Optional[str] = None
    undo_of: Optional[str] = None
    hidden: bool = False

    def to_dict(self) -> dict:
        payload = {
            "seq": self.seq,
            "op_id": self.op_id,
            "client_id": self.client_id,
            "origin": self.origin,
            "kind": self.kind.value,
            "index": self.index,
            "left": self.left,
            "right": self.right,
            "affinity": self.affinity,
            "text": self.text,
            "removed_text": self.removed_text,
            "count": self.count,
            "char_ids": list(self.char_ids),
            "removed_ids": list(self.removed_ids),
        }
        if self.undo_of:
            payload["undo_of"] = self.undo_of
        return payload


@dataclass
class UndoEntry:
    """One committed, still-invertible edit on some user's private stack."""

    entry_id: str
    client_id: str
    target_op_id: str
    kind: OpKind
    char_ids: Tuple[str, ...] = ()          # text the edit added
    text: str = ""                          # text the edit added
    removed_ids: Tuple[str, ...] = ()       # text the edit removed
    removed_text: str = ""
    count: int = 0
    restore_left: str = ""
    restore_right: str = ""

    def to_dict(self) -> dict:
        return {
            "entry_id": self.entry_id,
            "client_id": self.client_id,
            "target_op_id": self.target_op_id,
            "kind": self.kind.value,
            "char_ids": list(self.char_ids),
            "text": self.text,
            "removed_ids": list(self.removed_ids),
            "removed_text": self.removed_text,
            "count": self.count,
            "restore_left": self.restore_left,
            "restore_right": self.restore_right,
        }


@dataclass
class Session:
    client_id: str
    next_seq: int = 1
    cursor: Dict[str, int] = field(default_factory=dict)


@dataclass
class ApplyResult:
    record: OpRecord
    origin: str
    version: int
    reason: str = ""
    before: str = ""
    after: str = ""
    changed: bool = True
    undo_entry: Optional[UndoEntry] = None

    def to_dict(self, include_texts: bool = False) -> dict:
        payload = {
            "op": self.record.to_dict(),
            "origin": self.origin,
            "version": self.version,
            "reason": self.reason,
            "changed": self.changed,
        }
        if include_texts:
            payload["before"] = self.before
            payload["after"] = self.after
        if self.undo_entry is not None:
            payload["undo_entry"] = self.undo_entry.to_dict()
        return payload


class Engine:
    """The document plus ordering, anchor resolution and undo bookkeeping."""

    def __init__(self, text: str = ""):
        if not isinstance(text, str):
            raise ValidationError("initial text must be a string")
        _sanitize(text)
        self._chars: List[CharRecord] = []
        self._char_by_id: Dict[str, CharRecord] = {}
        self._records: List[OpRecord] = []
        self._records_by_op_id: Dict[str, OpRecord] = {}
        self._seq = 0
        self._stacks: Dict[str, List[UndoEntry]] = {}
        self._sessions: Dict[str, Session] = {}
        self._entry_counter = 0
        for i, ch in enumerate(text):
            rec = CharRecord(cid=f"init:{i}", ch=ch, client_id="server", seq=0)
            self._chars.append(rec)
            self._char_by_id[rec.cid] = rec
        self._rebuild()

    # ------------------------------------------------------------------
    # Basic state
    # ------------------------------------------------------------------
    @property
    def version(self) -> int:
        return self._seq

    @property
    def text(self) -> str:
        return self._text

    @property
    def length(self) -> int:
        """Number of live code points."""
        return len(self._live)

    def chars(self) -> List[CharRecord]:
        return list(self._live)

    def visible_ops(self) -> List[dict]:
        """The committed history other users may read (drafts are never here)."""
        return [r.to_dict() for r in self._records if not r.hidden]

    def ops_since(self, seq: int) -> List[dict]:
        if not isinstance(seq, int) or isinstance(seq, bool) or seq < 0:
            raise ValidationError("seq must be a non-negative integer", seq=seq)
        if seq > self._seq:
            raise ValidationError("seq is ahead of the document", seq=seq, version=self._seq)
        return [
            r.to_dict()
            for r in self._records
            if r.seq > seq and not r.hidden and r.kind is not OpKind.PASSTHROUGH
        ]

    def snapshot(self) -> dict:
        return {
            "text": self._text,
            "version": self._seq,
            "chars": [{"id": c.cid, "ch": c.ch} for c in self._live],
        }

    def _rebuild(self) -> None:
        self._live: List[CharRecord] = [c for c in self._chars if c.live]
        self._live_pos: Dict[str, int] = {c.cid: i for i, c in enumerate(self._live)}
        self._raw_pos: Dict[str, int] = {c.cid: i for i, c in enumerate(self._chars)}
        self._text: str = "".join(c.ch for c in self._live)

    # ------------------------------------------------------------------
    # Sessions
    # ------------------------------------------------------------------
    def ensure_session(self, client_id: str) -> Session:
        if not client_id or not isinstance(client_id, str):
            raise ValidationError("client_id must be a non-empty string")
        session = self._sessions.get(client_id)
        if session is None:
            session = Session(client_id=client_id)
            self._sessions[client_id] = session
        return session

    def session_info(self, client_id: str) -> dict:
        session = self.ensure_session(client_id)
        return {
            "client_id": client_id,
            "next_seq": session.next_seq,
            "cursor": dict(session.cursor),
            "version": self._seq,
        }

    def set_cursor(self, client_id: str, cursor: Dict[str, int]) -> dict:
        session = self.ensure_session(client_id)
        if not isinstance(cursor, dict):
            raise ValidationError("cursor must be an object of integer positions")
        clean: Dict[str, int] = {}
        for key, value in cursor.items():
            if not isinstance(value, bool) and isinstance(value, int) and value >= 0:
                clean[str(key)] = value
        session.cursor = clean
        # A cursor update is only a hint.  It never silently relocates a live
        # composition; that is an explicit composition operation.
        return self.session_info(client_id)

    # ------------------------------------------------------------------
    # Applying operations
    # ------------------------------------------------------------------
    def apply(
        self,
        *,
        client_id: str,
        kind,
        text: str = "",
        index: Optional[int] = None,
        left: Optional[str] = "",
        right: Optional[str] = "",
        affinity: str = "right",
        count: Optional[int] = None,
        target_ids: Optional[Sequence[str]] = None,
        expect_text: Optional[str] = None,
        restore_ids: Optional[Sequence[str]] = None,
        op_id: Optional[str] = None,
        origin: str = ORIGIN_REMOTE,
        undo_of: Optional[str] = None,
        strict_version: Optional[int] = None,
        reason: str = "",
        hidden: bool = False,
    ) -> ApplyResult:
        """Validate, resolve, commit and return one operation.

        ``origin`` is ``local`` when the operation is authored by ``client_id``
        (its undo entry goes on that user's stack) and ``remote`` when it
        describes somebody else's edit being relayed.  In this project there is
        exactly one document, so the distinction only affects undo accounting
        and the ``origin`` reported back to the caller.

        ``restore_ids`` is internal: undo passes the original character ids so
        restored text keeps its identity instead of becoming new text.
        """
        if not client_id or not isinstance(client_id, str):
            raise ValidationError("client_id must be a non-empty string")
        kind = _as_kind(kind)
        affinity = _as_affinity(affinity)
        if origin not in (ORIGIN_LOCAL, ORIGIN_REMOTE):
            raise ValidationError("origin must be 'local' or 'remote'", origin=origin)
        if strict_version is not None:
            if not isinstance(strict_version, int) or isinstance(strict_version, bool) \
                    or strict_version < 0:
                raise ValidationError("base_version must be a non-negative integer")
            if strict_version != self._seq:
                raise StaleVersionError(
                    f"this edit was prepared for version {strict_version}, "
                    f"but the document is at version {self._seq}",
                    base_version=strict_version,
                    version=self._seq,
                )
        if op_id is not None:
            if not isinstance(op_id, str) or not op_id:
                raise ValidationError("op_id must be a non-empty string")
            if op_id in self._records_by_op_id:
                raise ConflictError(
                    f"operation id {op_id!r} was already applied", op_id=op_id,
                )
        if text is not None and not isinstance(text, str):
            raise ValidationError("text must be a string")
        text = _sanitize(text or "")
        if expect_text is not None:
            if not isinstance(expect_text, str):
                raise ValidationError("expect_text must be a string")
            _sanitize(expect_text)
        if target_ids is not None:
            if isinstance(target_ids, (str, bytes)) or not isinstance(target_ids, Sequence):
                raise ValidationError("target_ids must be a list of character ids")
            target_ids = list(target_ids)
        if restore_ids is not None:
            if isinstance(restore_ids, (str, bytes)) or not isinstance(restore_ids, Sequence):
                raise ValidationError("restore_ids must be a list of character ids")
            restore_ids = list(restore_ids)
        self.ensure_session(client_id)
        before = self._text
        next_seq = self._seq + 1

        if undo_of is not None:
            target = self._records_by_op_id.get(undo_of)
            if target is None:
                raise ValidationError(
                    "undo_of names an operation that does not exist", undo_of=undo_of,
                )
            if target.inv_op_id:
                raise UndoUnavailableError(
                    "that edit was already undone", reason="already_undone",
                )

        # A replace without replacement text is a deletion; normalising it
        # keeps its undo a plain restore rather than a stacked replacement.
        if kind is OpKind.REPLACE and text == "":
            kind = OpKind.DELETE

        if kind is OpKind.INSERT:
            if text == "":
                raise ValidationError(
                    "insert text must contain at least one supported code point")
            if target_ids:
                raise ValidationError("an insert cannot carry target_ids")
            p = self._resolve_position(left or "", right or "", index, affinity, "insert")
            record = OpRecord(
                seq=next_seq, op_id=op_id, client_id=client_id, origin=origin,
                kind=kind, index=p, affinity=affinity,
                text=text, count=len(text),
                undo_of=undo_of, hidden=hidden,
            )
            recs = self._build_records(text, client_id, next_seq, restore_ids)
            self._place(p, recs)
            record.left, record.right = self.neighbour_ids_after(p, len(recs))
            record.char_ids = tuple(r.cid for r in recs)

        elif kind is OpKind.DELETE:
            if text:
                raise ValidationError("a delete does not carry inserted text (use expect_text)")
            count = self._delete_count(count, target_ids, expect_text)
            p = self._resolve_delete_span(left or "", right or "", index, count, target_ids)
            live = self._live[p : p + count]
            actual = "".join(c.ch for c in live)
            if expect_text is not None and expect_text != actual:
                raise ConflictError(
                    "the text in the selection is not the text this edit was "
                    "prepared to delete; the base changed",
                    expected=expect_text, actual=actual, index=p,
                )
            ids = tuple(c.cid for c in live)
            for rec in live:
                rec.deleted_by = f"op:{op_id or next_seq}"
            self._rebuild()
            record = OpRecord(
                seq=next_seq, op_id=op_id, client_id=client_id, origin=origin,
                kind=kind, index=p, left=self._live[p - 1].cid if p > 0 else "",
                right=self._live[p].cid if p < len(self._live) else "",
                text=actual, count=count, char_ids=ids,
                affinity=affinity, undo_of=undo_of, hidden=hidden,
            )

        elif kind is OpKind.REPLACE:
            count = self._delete_count(count, target_ids, expect_text)
            if count == 0:
                raise ValidationError("a replace needs a non-empty selection; use insert")
            p = self._resolve_delete_span(left or "", right or "", index, count, target_ids)
            live = self._live[p : p + count]
            actual = "".join(c.ch for c in live)
            if expect_text is not None and expect_text != actual:
                raise ConflictError(
                    "the selection is not the text this edit was prepared to replace",
                    expected=expect_text, actual=actual, index=p,
                )
            removed = tuple(c.cid for c in live)
            for rec in live:
                rec.deleted_by = f"op:{op_id or next_seq}"
            self._rebuild()
            record = OpRecord(
                seq=next_seq, op_id=op_id, client_id=client_id, origin=origin,
                kind=kind, index=p, affinity=affinity,
                text=text, removed_text=actual, count=count,
                removed_ids=removed, undo_of=undo_of, hidden=hidden,
            )
            recs = self._build_records(text, client_id, next_seq, restore_ids)
            self._place(p, recs)
            record.left, record.right = self.neighbour_ids_after(p, len(recs))
            record.char_ids = tuple(r.cid for r in recs)

        else:  # passthrough
            if text or target_ids:
                raise ValidationError("passthrough operations carry no text")
            record = OpRecord(
                seq=next_seq, op_id=op_id, client_id=client_id, origin=origin,
                kind=kind, index=index if isinstance(index, int) else 0,
                left=left or "", right=right or "", affinity=affinity,
                undo_of=undo_of, hidden=hidden,
            )

        self._seq = next_seq
        self._records.append(record)
        if op_id:
            self._records_by_op_id[op_id] = record
        self._rebuild()

        if kind is OpKind.PASSTHROUGH:
            return ApplyResult(
                record=record, origin=origin, version=self._seq,
                reason=reason or "no-op", before=before, after=self._text,
                changed=False,
            )

        if undo_of is not None:
            target.inv_op_id = op_id or f"v{next_seq}"

        entry = self._make_entry(record)
        if entry is not None:
            self._stacks.setdefault(record.client_id, []).append(entry)
        return ApplyResult(
            record=record, origin=origin, version=self._seq, reason=reason,
            before=before, after=self._text, undo_entry=entry,
        )

    # -- character placement -------------------------------------------
    def _build_records(self, text: str, client_id: str, seq: int,
                       ids: Optional[List[str]]) -> List[CharRecord]:
        """New characters for ``text``; known ids are revived, not duplicated."""
        if ids is not None:
            if len(ids) != len(text):
                raise ValidationError(
                    "restore_ids does not match the text", ids=len(ids), text=len(text))
            known = [self._char_by_id.get(cid) for cid in ids]
            if all(rec is not None for rec in known):
                for cid, ch, rec in zip(ids, text, known):
                    if rec.live:
                        raise ConflictError(
                            "restored text is already live", id=cid)
                    if rec.ch != ch:
                        raise ValidationError(
                            "restored character does not match the supplied text",
                            id=cid, expected=rec.ch, actual=ch)
                return known  # type: ignore[return-value]
            for cid in ids:
                if not isinstance(cid, str) or not cid:
                    raise ValidationError("character ids must be non-empty strings")
            return [
                CharRecord(cid=cid, ch=ch, client_id=client_id, seq=seq)
                for cid, ch in zip(ids, text)
            ]
        return [
            CharRecord(cid=f"{seq}:{i}", ch=ch, client_id=client_id, seq=seq)
            for i, ch in enumerate(text)
        ]

    def _place(self, p: int, recs: List[CharRecord]) -> None:
        """Put records at live position ``p`` (reviving them if needed)."""
        if not recs:
            return
        revive = {r.cid for r in recs}
        self._chars = [c for c in self._chars if c.cid not in revive]
        self._rebuild()
        if p == len(self._live):
            raw = self._raw_pos[self._live[-1].cid] + 1 if self._live else len(self._chars)
        else:
            raw = self._raw_pos[self._live[p].cid]
        self._chars[raw:raw] = recs
        for rec in recs:
            rec.deleted_by = None
            self._char_by_id[rec.cid] = rec
        self._rebuild()

    def neighbour_ids_after(self, p: int, n: int) -> Tuple[str, str]:
        """Neighbours of a block of ``n`` characters starting at ``p``."""
        left = self._live[p - 1].cid if p > 0 else ""
        right = self._live[p + n].cid if p + n < len(self._live) else ""
        return left, right

    @staticmethod
    def _delete_count(count: Optional[int], target_ids, expect_text) -> int:
        if target_ids:
            if count is not None and count != len(target_ids):
                raise ValidationError(
                    "count does not match target_ids", count=count,
                    target_ids=len(target_ids),
                )
            return len(target_ids)
        if count is None:
            if expect_text is None:
                raise ValidationError("delete needs count, target_ids or expect_text")
            return len(expect_text)
        if not isinstance(count, int) or isinstance(count, bool) or count <= 0:
            raise ValidationError("deleted count must be a positive integer", count=count)
        return count

    # -- anchors ---------------------------------------------------------
    def _live_pos_of(self, cid: str, what: str) -> Optional[int]:
        if not isinstance(cid, str):
            raise ValidationError(f"{what} anchor must be a string id")
        rec = self._char_by_id.get(cid)
        if rec is None:
            return None
        return self._live_pos.get(cid)

    def _resolve_position(self, left: str, right: str, index: Optional[int],
                          affinity: str, context: str) -> int:
        """Resolve an *insertion point* between two characters.

        Non-adjacent anchors are not an error for an insert: text that landed
        between them was inserted concurrently and ``affinity`` decides whether
        we go before or after it.  This is the rule every replica uses.
        """
        length = len(self._live)
        if left or right:
            lp = self._live_pos_of(left, "left") if left else None
            rp = self._live_pos_of(right, "right") if right else None
            if left and lp is None:
                raise AnchorError(
                    f"{context}: the left anchor is gone (deleted remotely)",
                    left=left, right=right,
                )
            if right and rp is None:
                raise AnchorError(
                    f"{context}: the right anchor is gone (deleted remotely)",
                    left=left, right=right,
                )
            if left and right:
                if rp <= lp:
                    raise AnchorError(
                        f"{context}: the anchors are out of order",
                        left=left, right=right, left_pos=lp, right_pos=rp,
                    )
                if rp == lp + 1:
                    return rp
                return lp + 1 if affinity == "left" else rp
            if right:  # a caret at the start of the document
                # "left" affinity sticks to the start (before concurrent
                # prepends); "right" affinity sticks to the right neighbour.
                return 0 if affinity == "left" else rp
            # a caret at the end of the document
            return lp + 1 if affinity == "left" else length
        if index is None:
            return length
        if not isinstance(index, int) or isinstance(index, bool):
            raise ValidationError("index must be an integer", index=index)
        if index < 0 or index > length:
            raise AnchorError(
                "insert index is outside the document", index=index, length=length,
            )
        return index

    def _resolve_delete_span(self, left: str, right: str, index: Optional[int],
                             count: int, target_ids: Optional[List[str]]) -> int:
        """Resolve the live span a deletion/replacement applies to.

        With ``target_ids`` the characters themselves identify the span; they
        must all still be live and adjacent.  With two anchors, the selection
        is exactly the text between them; if its size changed, the base
        changed and the operation is a conflict.  A lone anchor is a
        boundary anchor.
        """
        length = len(self._live)
        if target_ids:
            seen = set()
            positions: List[int] = []
            gone: List[str] = []
            for cid in target_ids:
                if not isinstance(cid, str):
                    raise ValidationError("target_ids must be string ids")
                if cid in seen:
                    raise ValidationError("target_ids contains duplicates", id=cid)
                seen.add(cid)
                rec = self._char_by_id.get(cid)
                if rec is None or not rec.live:
                    gone.append(cid)
                else:
                    positions.append(self._live_pos[cid])
            if gone:
                raise ConflictError(
                    "some characters this edit was prepared to remove were "
                    "already removed, possibly by another user",
                    missing=gone,
                )
            start = min(positions)
            if positions != list(range(start, start + count)):
                raise ConflictError(
                    "the characters this edit was prepared to remove are no "
                    "longer contiguous; someone changed the text around them",
                    index=start,
                )
            return start

        if left and right:
            lp = self._live_pos_of(left, "left")
            rp = self._live_pos_of(right, "right")
            if lp is None or rp is None:
                raise AnchorError(
                    "a deletion anchor was deleted remotely", left=left, right=right,
                )
            if rp < lp + 1:
                raise AnchorError(
                    "the deletion anchors are out of order", left=left, right=right,
                )
            span = rp - lp - 1
            if span != count:
                raise ConflictError(
                    "the selection between the anchors changed; it now contains "
                    "a different amount of text",
                    left=left, right=right, expected_count=count, actual_count=span,
                    text="".join(c.ch for c in self._live[lp + 1 : rp]),
                )
            return lp + 1
        if left:
            lp = self._live_pos_of(left, "left")
            if lp is None:
                raise AnchorError("the deletion anchor was deleted remotely", left=left)
            p = lp + 1
        elif right:
            rp = self._live_pos_of(right, "right")
            if rp is None:
                raise AnchorError("the deletion anchor was deleted remotely", right=right)
            p = rp - count
            if p < 0:
                raise AnchorError(
                    "the text before the deletion anchor is too short",
                    right=right, count=count,
                )
        else:
            if index is None:
                raise ValidationError("delete needs anchors, target_ids or an index")
            if not isinstance(index, int) or isinstance(index, bool):
                raise ValidationError("index must be an integer", index=index)
            p = index
        if p < 0 or p + count > length:
            raise AnchorError(
                "the deletion range is outside the document",
                index=p, count=count, length=length,
            )
        return p

    # ------------------------------------------------------------------
    # Undo bookkeeping
    # ------------------------------------------------------------------
    def _new_entry_id(self) -> str:
        self._entry_counter += 1
        return f"u{self._entry_counter}"

    def _make_entry(self, record: OpRecord) -> Optional[UndoEntry]:
        # Undo operations are not themselves undoable (redo is out of scope),
        # hidden ops and anchor-less ops are not tracked.
        if record.hidden or record.undo_of is not None:
            return None
        if record.kind is OpKind.PASSTHROUGH or record.op_id is None:
            return None
        if record.kind is OpKind.INSERT:
            return UndoEntry(
                entry_id=self._new_entry_id(),
                client_id=record.client_id,
                target_op_id=record.op_id,
                kind=record.kind,
                char_ids=record.char_ids,
                text=record.text,
                count=record.count,
                restore_left=record.left,
                restore_right=record.right,
            )
        if record.kind is OpKind.DELETE:
            return UndoEntry(
                entry_id=self._new_entry_id(),
                client_id=record.client_id,
                target_op_id=record.op_id,
                kind=record.kind,
                removed_ids=record.char_ids,
                removed_text=record.text,
                count=record.count,
                restore_left=record.left,
                restore_right=record.right,
            )
        return UndoEntry(
            entry_id=self._new_entry_id(),
            client_id=record.client_id,
            target_op_id=record.op_id,
            kind=record.kind,
            char_ids=record.char_ids,
            text=record.text,
            removed_ids=record.removed_ids,
            removed_text=record.removed_text,
            count=record.count,
            restore_left=record.left,
            restore_right=record.right,
        )

    def undo_stack(self, client_id: str) -> List[dict]:
        return [e.to_dict() for e in self._stacks.get(client_id, [])]

    def undo(self, client_id: str, entry_id: Optional[str] = None,
             strict_version: Optional[int] = None) -> ApplyResult:
        """Undo the user's most recent committed, not-yet-undone edit.

        The inverse is planned against the *current* document.  If another
        user's later edits make that unsafe, nothing changes, the offending
        entry is dropped from the stack (so the next undo reaches the user's
        previous edit), and an ``UndoUnavailableError`` with a ``reason`` and a
        human explanation is raised.
        """
        if strict_version is not None:
            if not isinstance(strict_version, int) or isinstance(strict_version, bool) \
                    or strict_version < 0:
                raise ValidationError("base_version must be a non-negative integer")
            if strict_version != self._seq:
                raise StaleVersionError(
                    f"undo was prepared for version {strict_version}, document "
                    f"is at {self._seq}",
                    base_version=strict_version, version=self._seq,
                )
        stack = self._stacks.get(client_id) or []
        if not stack:
            raise UndoUnavailableError(
                "this user has no committed edit left to undo",
                reason="nothing_to_undo", client_id=client_id,
            )
        if entry_id is None:
            index = len(stack) - 1
        else:
            index = next((i for i, e in enumerate(stack) if e.entry_id == entry_id), -1)
            if index < 0:
                raise NotFoundError(
                    f"no undo entry {entry_id!r} for this user", entry_id=entry_id,
                )
            if index != len(stack) - 1:
                raise UndoUnavailableError(
                    "only the most recent outstanding edit can be undone; later "
                    "edits are still outstanding",
                    reason="not_most_recent", entry_id=entry_id,
                )
        entry = stack[index]
        try:
            plan = self._plan_inverse(client_id, entry)
        except UndoUnavailableError as exc:
            stack.pop(index)
            exc.details.setdefault("discarded", True)
            raise
        # Plan validation succeeded; apply and only then pop (apply re-checks
        # its inputs and could still refuse, which would leave the entry in
        # place).
        result = self.apply(
            client_id=client_id,
            kind=plan["kind"],
            text=plan.get("text", ""),
            index=plan.get("index"),
            left=plan.get("left", ""),
            right=plan.get("right", ""),
            affinity="right",
            count=plan.get("count"),
            target_ids=plan.get("target_ids"),
            expect_text=plan.get("expect_text"),
            restore_ids=plan.get("restore_ids"),
            op_id=plan["op_id"],
            origin=ORIGIN_LOCAL,
            undo_of=entry.target_op_id,
            reason="undo",
        )
        stack.pop(index)
        return result

    def _plan_inverse(self, client_id: str, entry: UndoEntry) -> dict:
        target = self._records_by_op_id.get(entry.target_op_id)
        if target is None:
            raise UndoUnavailableError(
                "the edit this undo refers to is not part of this document",
                reason="unknown_target", entry=entry.to_dict(),
            )
        if target.inv_op_id:
            raise UndoUnavailableError(
                "this edit was already undone", reason="already_undone",
                entry=entry.to_dict(),
            )
        new_op_id = f"undo:{client_id}:{entry.entry_id}"

        if entry.kind is OpKind.INSERT:
            start, end = self._intact_block(entry)
            return {
                "kind": OpKind.DELETE,
                "index": start,
                "target_ids": list(entry.char_ids),
                "count": end - start,
                "expect_text": entry.text,
                "op_id": new_op_id,
            }

        if entry.kind is OpKind.DELETE:
            self._dead_block(entry)
            start, ids = self._region(entry.restore_left, entry.restore_right, entry)
            if ids:
                raise UndoUnavailableError(
                    "another user inserted text where this edit removed text, "
                    "so the removed block cannot be restored without disturbing "
                    "their text",
                    reason="blocked_by_other_insert",
                    entry=entry.to_dict(), blocking_chars=ids,
                )
            return {
                "kind": OpKind.INSERT,
                "index": start,
                "left": entry.restore_left,
                "right": entry.restore_right,
                "text": entry.removed_text,
                "restore_ids": list(entry.removed_ids),
                "op_id": new_op_id,
            }

        # REPLACE: what the edit put in place must still be exactly there, and
        # what it removed must still be gone.
        self._dead_block(entry)
        start, end = self._intact_block(entry)
        if end - start != len(entry.char_ids):
            raise UndoUnavailableError(
                "another user inserted text inside the replacement, so "
                "reversing it would disturb their text",
                reason="blocked_by_other_insert", entry=entry.to_dict(),
            )
        return {
            "kind": OpKind.REPLACE,
            "index": start,
            "target_ids": list(entry.char_ids),
            "count": end - start,
            "expect_text": entry.text,
            "text": entry.removed_text,
            "restore_ids": list(entry.removed_ids),
            "op_id": new_op_id,
        }

    def _intact_block(self, entry: UndoEntry):
        """(start, end) of the edit's added characters if they are intact."""
        added = set(entry.char_ids)
        missing: List[str] = []
        positions: List[int] = []
        for cid in entry.char_ids:
            rec = self._char_by_id.get(cid)
            if rec is None or not rec.live:
                missing.append(cid)
            else:
                positions.append(self._live_pos[cid])
        if missing:
            raise UndoUnavailableError(
                "some of the text this edit added was removed by someone else, "
                "so the edit cannot be undone as a whole",
                reason="text_deleted_remotely",
                entry=entry.to_dict(), missing=missing,
            )
        start = min(positions)
        end = max(positions) + 1
        intruders = [c.cid for c in self._live[start:end] if c.cid not in added]
        if positions != list(range(start, end)) or intruders:
            raise UndoUnavailableError(
                "another user inserted text inside this edit, so undoing it "
                "would delete characters that are not ours",
                reason="blocked_by_other_insert",
                entry=entry.to_dict(), blocking_chars=intruders,
            )
        return start, end

    def _dead_block(self, entry: UndoEntry) -> None:
        gone: List[str] = []
        for cid in entry.removed_ids:
            rec = self._char_by_id.get(cid)
            if rec is None:
                gone.append(cid)
            elif rec.live:
                raise UndoUnavailableError(
                    "the text this edit removed is already back in the document",
                    reason="already_restored", entry=entry.to_dict(), present=cid,
                )
        if gone:
            raise UndoUnavailableError(
                "the text this edit removed no longer exists in this document",
                reason="unknown_characters", entry=entry.to_dict(), missing=gone,
            )

    def _region(self, left: str, right: str, entry: UndoEntry):
        """Live chars strictly between two surviving anchors, plus their ids."""
        length = len(self._live)
        if left:
            lp = self._live_pos_of(left, "left")
            if lp is None:
                raise UndoUnavailableError(
                    "the text surrounding the edit was changed by another user",
                    reason="dependency_changed", entry=entry.to_dict(), missing=left,
                )
        else:
            lp = -1
        if right:
            rp = self._live_pos_of(right, "right")
            if rp is None:
                raise UndoUnavailableError(
                    "the text surrounding the edit was changed by another user",
                    reason="dependency_changed", entry=entry.to_dict(), missing=right,
                )
        else:
            rp = length
        if rp < lp + 1:
            raise UndoUnavailableError(
                "the anchors of this edit are no longer in order",
                reason="dependency_changed", entry=entry.to_dict(),
            )
        return lp + 1, [c.cid for c in self._live[lp + 1 : rp]]

    # ------------------------------------------------------------------
    # Replica side: applying the server's transformed operations
    # ------------------------------------------------------------------
    def apply_remote(self, op: dict) -> ApplyResult:
        """Apply an operation received from the server to this replica.

        The operation carries stable character ids, so revivals and deletions
        land on the same characters as on the server.  An insert that names
        characters this replica does not know yet creates them with those ids.
        """
        kind = _as_kind(op.get("kind"))
        self._seq = max(self._seq, int(op.get("seq", self._seq)))
        if kind is OpKind.PASSTHROUGH or op.get("changed") is False:
            return ApplyResult(
                record=OpRecord(seq=op["seq"], op_id=op.get("op_id"),
                                client_id=op.get("client_id", ""),
                                origin=ORIGIN_REMOTE, kind=kind, index=0),
                origin=ORIGIN_REMOTE, version=op["seq"], reason="no-op",
            )
        affinity = _as_affinity(op.get("affinity"))
        text = op.get("text", "")
        client_id = op.get("client_id", "remote")
        if kind is OpKind.INSERT:
            p = self._resolve_position(op.get("left") or "", op.get("right") or "",
                                       op.get("index"), affinity, "remote")
            recs = self._build_records(text, client_id, op["seq"],
                                       list(op.get("char_ids") or []))
            self._place(p, recs)
        else:
            count = op["count"]
            ids = list(op.get("removed_ids") or []) if kind is OpKind.REPLACE \
                else list(op.get("char_ids") or [])
            p = self._resolve_delete_span("", "", op.get("index"), count, ids)
            for rec in self._live[p : p + count]:
                rec.deleted_by = op.get("op_id") or f"remote:{op['seq']}"
            self._rebuild()
            if kind is OpKind.REPLACE:
                recs = self._build_records(text, client_id, op["seq"],
                                           list(op.get("char_ids") or []))
                self._place(p, recs)
        self._rebuild()
        record = OpRecord(
            seq=op["seq"], op_id=op.get("op_id"), client_id=client_id,
            origin=ORIGIN_REMOTE, kind=kind, index=p,
            left=op.get("left", ""), right=op.get("right", ""), affinity=affinity,
            text=text, removed_text=op.get("removed_text", ""),
            count=op.get("count", 0),
            char_ids=tuple(op.get("char_ids") or ()),
            removed_ids=tuple(op.get("removed_ids") or ()),
        )
        return ApplyResult(record=record, origin=ORIGIN_REMOTE, version=op["seq"])

    # ------------------------------------------------------------------
    # Helpers used by the composition manager and by tests
    # ------------------------------------------------------------------
    def resolve_anchors(self, left: str, right: str,
                        index: Optional[int] = None,
                        affinity: str = "right") -> int:
        return self._resolve_position(left, right, index, affinity, "anchor")

    def neighbour_ids(self, index: int) -> Tuple[str, str]:
        """Char ids immediately around a live position ("" at the edges)."""
        if not isinstance(index, int) or isinstance(index, bool) or \
                index < 0 or index > len(self._live):
            raise AnchorError("position outside the document", index=index)
        left = self._live[index - 1].cid if index > 0 else ""
        right = self._live[index].cid if index < len(self._live) else ""
        return left, right

    def id_at(self, index: int) -> Optional[str]:
        if 0 <= index < len(self._live):
            return self._live[index].cid
        return None

    def position_of(self, cid: str) -> Optional[int]:
        return self._live_pos.get(cid)

    def is_live(self, cid: str) -> bool:
        rec = self._char_by_id.get(cid)
        return rec is not None and rec.live


# ----------------------------------------------------------------------
# Text helpers.  Units are Unicode code points; lone surrogates cannot be
# represented as UTF-8 on the wire, so they are rejected rather than
# silently replaced.
# ----------------------------------------------------------------------
def _sanitize(text: str) -> str:
    for i, ch in enumerate(text):
        if 0xD800 <= ord(ch) <= 0xDFFF:
            raise ValidationError(
                "text contains a lone UTF-16 surrogate, which is not a Unicode "
                "scalar value", offset=i,
            )
    return text
