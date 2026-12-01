"""IME composition: private, per-device drafts layered over the shared document.

An IME composition is a draft that has not been committed yet.  It is *not*
part of the document: other users never see the preview, it never appears in
public playback, and it is never an entry in anybody's undo history.  The
server keeps it keyed by the owning device so a reconnect can resume it.

Anchors, affinity and rebasing
------------------------------
A draft is attached to the document through stable character ids rather than
through indices, and through a user-chosen *affinity*:

* a draft without a selection is an insertion point between a ``left`` and a
  ``right`` character (either may be empty at a document boundary);
* a draft over a selection stores the exact ids of the selected characters.

While the draft is open other devices keep editing and committing.  Every
time the draft is looked at, it is *rebased* against the current document
version (``doc_version`` is the version it now refers to, ``epoch`` counts
rebases).  Rebased positions are what the owner's UI shows.

If another device inserts characters exactly at the insertion point, the
draft's affinity decides the order:

* ``affinity="left"`` -- the draft sticks to the left neighbour and stays
  *before* the new text;
* ``affinity="right"`` -- the draft sticks to the right neighbour and goes
  *after* the new text.

Changes that cannot be absorbed are conflicts.  If a character the draft
depends on was deleted, or if the selection changed (a selected character
was deleted, or someone inserted text between selected characters), the
draft becomes ``conflicted``.  ``commit`` refuses with a conflict, but the
draft's text is kept so the user can re-select (``relocate``) and confirm
again.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

from .document import Engine, OpKind
from .errors import (
    AnchorError,
    CompositionConflict,
    CompositionError,
    ConflictError,
    NoCompositionError,
    StaleCompositionVersion,
    StaleVersionError,
    ValidationError,
)

AFFINITIES = ("left", "right")


def _affinity(value) -> str:
    if value is None:
        return "right"
    if not isinstance(value, str) or value not in AFFINITIES:
        raise ValidationError("affinity must be 'left' or 'right'", affinity=value)
    return value


@dataclass
class Conflict:
    code: str
    message: str
    doc_version: int
    details: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        payload = {
            "code": self.code,
            "message": self.message,
            "doc_version": self.doc_version,
        }
        if self.details:
            payload["details"] = self.details
        return payload


@dataclass
class Composition:
    client_id: str
    composition_id: str
    affinity: str
    left: str = ""
    right: str = ""
    selection_ids: Tuple[str, ...] = ()
    selection_text: str = ""
    text: str = ""
    version: int = 1
    base_version: int = 0
    doc_version: int = 0
    epoch: int = 0
    state: str = "composing"
    conflict: Optional[Conflict] = None
    # last resolved placement, purely informational for snapshots
    position: int = 0

    @property
    def has_selection(self) -> bool:
        return bool(self.selection_ids)

    def snapshot(self, *, include_text: bool = True) -> dict:
        payload = {
            "composition_id": self.composition_id,
            "client_id": self.client_id,
            "state": self.state,
            "version": self.version,
            "base_version": self.base_version,
            "doc_version": self.doc_version,
            "epoch": self.epoch,
            "affinity": self.affinity,
            "anchors": {"left": self.left, "right": self.right},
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


class CompositionManager:
    """Owns every device's open composition.  One engine, many drafts."""

    def __init__(self, engine: Engine):
        self.engine = engine
        self._comps: Dict[str, Composition] = {}
        self._counter = 0

    # ------------------------------------------------------------------
    # Queries
    # ------------------------------------------------------------------
    def active(self) -> List[dict]:
        """Public metadata about who is composing, never the draft text."""
        out = []
        for comp in self._comps.values():
            self._refresh(comp)
            out.append({
                "client_id": comp.client_id,
                "composition_id": comp.composition_id,
                "state": comp.state,
                "doc_version": comp.doc_version,
                "version": comp.version,
            })
        return out

    def get(self, client_id: str) -> Composition:
        comp = self._comps.get(client_id)
        if comp is None:
            raise NoCompositionError(
                f"{client_id!r} has no open composition", client_id=client_id)
        self._refresh(comp)
        return comp

    def has(self, client_id: str) -> bool:
        return client_id in self._comps

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def begin(
        self,
        client_id: str,
        *,
        left: Optional[str] = None,
        right: Optional[str] = None,
        index: Optional[int] = None,
        affinity: str = "right",
        target_ids: Optional[Sequence[str]] = None,
        start: Optional[int] = None,
        end: Optional[int] = None,
        text: str = "",
        base_version: Optional[int] = None,
    ) -> Composition:
        """Start a composition at a caret or over a selection."""
        if not client_id or not isinstance(client_id, str):
            raise ValidationError("client_id must be a non-empty string")
        if client_id in self._comps:
            raise CompositionError(
                "this device already has an open composition; finish, cancel or "
                "relocate it first",
                client_id=client_id,
                composition=self._comps[client_id].snapshot(include_text=False),
            )
        if base_version is not None:
            if not isinstance(base_version, int) or isinstance(base_version, bool) \
                    or base_version < 0:
                raise ValidationError("base_version must be a non-negative integer")
            if base_version != self.engine.version:
                raise StaleVersionError(
                    f"composition was prepared for version {base_version}, the "
                    f"document is at version {self.engine.version}",
                    base_version=base_version, version=self.engine.version,
                )
        if not isinstance(text, str):
            raise ValidationError("composition text must be a string")
        from .document import _sanitize
        _sanitize(text)
        self.engine.ensure_session(client_id)

        affinity = _affinity(affinity)
        sel_ids, sel_text, left, right = self._resolve_region(
            left=left, right=right, index=index, target_ids=target_ids,
            start=start, end=end,
        )
        self._counter += 1
        comp = Composition(
            client_id=client_id,
            composition_id=f"comp-{self._counter}",
            affinity=affinity,
            left=left,
            right=right,
            selection_ids=tuple(sel_ids),
            selection_text=sel_text,
            text=text,
            version=1,
            base_version=self.engine.version,
            doc_version=self.engine.version,
            epoch=0,
            state="composing",
            conflict=None,
        )
        self._comps[client_id] = comp
        self._refresh(comp, force=True)
        return comp

    def update(self, client_id: str, text: str, *, version: Optional[int] = None) -> Composition:
        """Replace the composition preview (IME ``compositionupdate``)."""
        if not isinstance(text, str):
            raise ValidationError("composition text must be a string")
        from .document import _sanitize
        _sanitize(text)
        comp = self.get(client_id)
        if version is not None:
            if not isinstance(version, int) or isinstance(version, bool):
                raise ValidationError("version must be an integer")
            if version != comp.version:
                raise StaleCompositionVersion(
                    f"preview update was prepared for composition version "
                    f"{version}, the draft is at version {comp.version}",
                    expected=comp.version, received=version,
                    composition=comp.snapshot(),
                )
        comp.text = text
        comp.version += 1
        return comp

    def relocate(
        self,
        client_id: str,
        *,
        left: Optional[str] = None,
        right: Optional[str] = None,
        index: Optional[int] = None,
        affinity: Optional[str] = None,
        target_ids: Optional[Sequence[str]] = None,
        start: Optional[int] = None,
        end: Optional[int] = None,
        version: Optional[int] = None,
    ) -> Composition:
        """Re-attach a draft (typically after a conflict) and clear the conflict."""
        comp = self.get(client_id)
        if version is not None and version != comp.version:
            raise StaleCompositionVersion(
                f"relocate was prepared for composition version {version}, the "
                f"draft is at version {comp.version}",
                expected=comp.version, received=version, composition=comp.snapshot(),
            )
        if affinity is not None:
            comp.affinity = _affinity(affinity)
        sel_ids, sel_text, new_left, new_right = self._resolve_region(
            left=left, right=right, index=index, target_ids=target_ids,
            start=start, end=end,
        )
        comp.selection_ids = tuple(sel_ids)
        comp.selection_text = sel_text
        comp.left, comp.right = new_left, new_right
        comp.conflict = None
        comp.state = "composing"
        comp.version += 1
        comp.doc_version = self.engine.version
        comp.epoch += 1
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

    def cancel(self, client_id: str) -> dict:
        comp = self._comps.pop(client_id, None)
        if comp is None:
            raise NoCompositionError(
                f"{client_id!r} has no open composition", client_id=client_id)
        return {"cancelled": True, "composition_id": comp.composition_id}

    def reopen(self, client_id: str) -> Composition:
        """Resume this device's draft after a disconnect.

        The draft lives on the server, so a reconnecting device gets its text
        back, already rebased onto whatever other devices committed meanwhile.
        """
        comp = self._comps.get(client_id)
        if comp is None:
            raise NoCompositionError(
                "no draft is stored for this device; it may have been committed "
                "or cancelled before the disconnect",
                client_id=client_id,
            )
        self._refresh(comp)
        return comp

    # ------------------------------------------------------------------
    # Confirm
    # ------------------------------------------------------------------
    def commit(
        self,
        client_id: str,
        *,
        text: Optional[str] = None,
        version: Optional[int] = None,
        op_id: Optional[str] = None,
    ) -> dict:
        """Confirm the composition: turn the draft into a real edit.

        On a dependency conflict nothing is written, the draft stays open with
        ``state == "conflicted"``, and ``CompositionConflict`` is raised with
        the draft included so the UI can offer re-selection.
        """
        comp = self.get(client_id)  # refreshes / rebases first
        if version is not None and version != comp.version:
            raise StaleCompositionVersion(
                f"confirm was prepared for composition version {version}, the "
                f"draft is at version {comp.version}",
                expected=comp.version, received=version, composition=comp.snapshot(),
            )
        if text is not None:
            if not isinstance(text, str):
                raise ValidationError("composition text must be a string")
            from .document import _sanitize
            _sanitize(text)
            comp.text = text
            comp.version += 1
        if comp.conflict is not None:
            raise CompositionConflict(
                comp.conflict.message,
                conflict=comp.conflict.to_dict(),
                composition=comp.snapshot(),
                draft_retained=True,
            )

        final_text = comp.text
        try:
            if comp.has_selection:
                result = self._commit_selection(comp, final_text, op_id)
            else:
                result = self._commit_insert(comp, final_text, op_id)
        except (ConflictError, AnchorError) as exc:
            # The placement was validated under the same lock, so this is a
            # last-line defence; keep the draft and present it as a conflict.
            comp.conflict = Conflict(
                code="dependency_changed",
                message="the text this composition depends on changed; the "
                        "draft was kept",
                doc_version=self.engine.version,
                details=getattr(exc, "details", {}) or {},
            )
            comp.state = "conflicted"
            raise CompositionConflict(
                comp.conflict.message,
                conflict=comp.conflict.to_dict(),
                composition=comp.snapshot(),
                draft_retained=True,
            ) from exc

        self._comps.pop(client_id, None)
        return {
            "committed": True,
            "composition": comp.snapshot(),
            "result": result.to_dict(),
            "version": self.engine.version,
            "text": self.engine.text,
        }

    def _commit_selection(self, comp: Composition, text: str,
                          op_id: Optional[str]) -> object:
        ids = list(comp.selection_ids)
        count = len(ids)
        new_op_id = op_id or self._default_op_id(comp, "commit")
        if text == "":
            return self.engine.apply(
                client_id=comp.client_id,
                kind=OpKind.DELETE,
                target_ids=ids,
                expect_text=comp.selection_text,
                count=count,
                op_id=new_op_id,
                origin="local",
                reason="composition",
            )
        return self.engine.apply(
            client_id=comp.client_id,
            kind=OpKind.REPLACE,
            text=text,
            target_ids=ids,
            expect_text=comp.selection_text,
            count=count,
            op_id=new_op_id,
            origin="local",
            reason="composition",
        )

    def _commit_insert(self, comp: Composition, text: str,
                       op_id: Optional[str]) -> object:
        if text == "":
            # Nothing typed; confirming an empty draft is a clean no-op.
            return _NoopResult(self.engine.version)
        p = comp.position
        return self.engine.apply(
            client_id=comp.client_id,
            kind=OpKind.INSERT,
            text=text,
            index=p,
            op_id=op_id or self._default_op_id(comp, "commit"),
            origin="local",
            reason="composition",
        )

    @staticmethod
    def _default_op_id(comp: Composition, suffix: str) -> str:
        return f"{comp.composition_id}:{suffix}:{comp.version}"

    # ------------------------------------------------------------------
    # Placement / rebasing
    # ------------------------------------------------------------------
    def _resolve_region(self, *, left, right, index, target_ids, start, end):
        """Validate start/selection arguments and return (ids, text, left, right)."""
        engine = self.engine
        if target_ids is not None or start is not None or end is not None:
            if target_ids is not None:
                ids = list(target_ids)
            else:
                if not isinstance(start, int) or not isinstance(end, int) \
                        or isinstance(start, bool) or isinstance(end, bool):
                    raise ValidationError("a selection needs target_ids or start and end")
                if start < 0 or end <= start or end > engine.length:
                    raise AnchorError(
                        "selection is outside the document",
                        start=start, end=end, length=engine.length,
                    )
                ids = [engine.id_at(i) for i in range(start, end)]
            if not ids:
                raise ValidationError("a selection must contain at least one character")
            positions: List[int] = []
            for cid in ids:
                if not isinstance(cid, str):
                    raise ValidationError("selection ids must be strings")
                rec = engine.position_of(cid)
                if rec is None:
                    raise AnchorError(
                        "selection contains a character that does not exist or "
                        "was deleted", id=cid)
                positions.append(rec)
            begin = min(positions)
            if positions != list(range(begin, begin + len(ids))):
                raise AnchorError(
                    "selection characters are not contiguous", ids=ids)
            text = "".join(engine.chars()[i].ch for i in range(begin, begin + len(ids)))
            left = engine.id_at(begin - 1) or ""
            right = engine.id_at(begin + len(ids)) or ""
            return ids, text, left, right

        # A caret, described by character ids or an index.
        if left is None and right is None:
            if index is None:
                index = engine.length
            if not isinstance(index, int) or isinstance(index, bool) \
                    or index < 0 or index > engine.length:
                raise AnchorError(
                    "caret index is outside the document",
                    index=index, length=engine.length,
                )
            left, right = engine.neighbour_ids(index)
        else:
            left = left or ""
            right = right or ""
            engine.resolve_anchors(left, right, None)
        return [], "", left, right

    def _refresh(self, comp: Composition, force: bool = False) -> None:
        """Rebase the draft onto the current document version, if it moved."""
        if not force and comp.doc_version == self.engine.version:
            return
        comp.doc_version = self.engine.version
        comp.epoch += 1
        if comp.has_selection:
            self._place_selection(comp)
        else:
            self._place_insert(comp)

    def _place_insert(self, comp: Composition) -> None:
        engine = self.engine
        left = comp.left
        right = comp.right
        lp = engine.position_of(left) if left else None
        rp = engine.position_of(right) if right else None

        missing = []
        if left and not engine.is_live(left):
            missing.append(left)
        if right and not engine.is_live(right):
            missing.append(right)
        if missing:
            self._fail(comp, "anchor_deleted",
                       "characters this composition is anchored to were deleted "
                       "by another user", missing=missing)
            return

        if left and right:
            if rp is None or lp is None:
                self._fail(comp, "anchor_deleted",
                           "a composition anchor is gone", left=left, right=right)
                return
            if rp <= lp:
                self._fail(comp, "anchors_reordered",
                           "the composition anchors are no longer in order",
                           left_pos=lp, right_pos=rp)
                return
            if rp == lp + 1:
                p = rp
                self._ok(comp, p)
                return
            # Remote text landed exactly between the anchors.  Affinity decides
            # whether our draft goes before or after it.
            p = lp + 1 if comp.affinity == "left" else rp
            self._ok(comp, p, absorbed=rp - lp - 1)
            return
        if left:
            if lp is None:
                self._fail(comp, "anchor_deleted",
                           "the composition anchor was deleted by another user",
                           missing=[left])
                return
            # Text may have been appended after the left anchor.
            p = lp + 1 if comp.affinity == "left" else engine.length
            self._ok(comp, p)
            return
        if right:
            if rp is None:
                self._fail(comp, "anchor_deleted",
                           "the composition anchor was deleted by another user",
                           missing=[right])
                return
            # Text may have been prepended before the right anchor.
            p = 0 if comp.affinity == "left" else rp
            self._ok(comp, p)
            return
        # Empty document at start: the draft sits at the start (affinity
        # "right") or the end (the document may have been filled from elsewhere).
        p = engine.length if comp.affinity != "left" else 0
        self._ok(comp, p)

    def _place_selection(self, comp: Composition) -> None:
        engine = self.engine
        missing = [cid for cid in comp.selection_ids if not engine.is_live(cid)]
        if missing:
            self._fail(comp, "selection_deleted",
                       "characters this composition was replacing were deleted "
                       "or replaced by another user",
                       missing=missing)
            return
        positions = sorted(engine.position_of(cid) for cid in comp.selection_ids)
        if positions != list(range(positions[0], positions[0] + len(positions))):
            extra = [
                c.cid for c in engine.chars()[positions[0]:positions[-1] + 1]
                if c.cid not in set(comp.selection_ids)
            ]
            self._fail(comp, "selection_changed",
                       "another user inserted text inside the selection this "
                       "composition was replacing",
                       inserted_ids=extra)
            return
        comp.position = positions[0]
        comp.state = "composing"
        comp.conflict = None

    def _ok(self, comp: Composition, position: int, **details) -> None:
        comp.position = position
        comp.state = "composing"
        comp.conflict = None

    def _fail(self, comp: Composition, code: str, message: str, **details) -> None:
        comp.state = "conflicted"
        comp.conflict = Conflict(
            code=code, message=message, doc_version=self.engine.version,
            details=details,
        )


class _NoopResult:
    """Result of confirming an empty composition: no operation happened."""

    def __init__(self, version: int):
        self.version = version
        self.changed = False

    def to_dict(self) -> dict:
        return {"op": None, "changed": False, "version": self.version,
                "reason": "empty_composition"}
