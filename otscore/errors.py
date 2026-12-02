"""Error types shared by the engine, the composition manager and the server.

Every error carries a stable machine-readable ``code``, a human-readable
``message`` and optional ``details``.  The HTTP layer turns ``status`` into the
response status code and ``to_dict()`` into the JSON error body.
"""

from __future__ import annotations


class EngineError(Exception):
    code = "engine_error"
    status = 400

    def __init__(self, message: str = "", **details):
        super().__init__(message or self.__class__.__name__)
        self.message = message
        self.details = details

    def to_dict(self) -> dict:
        payload = {"code": self.code, "message": self.message}
        if self.details:
            payload["details"] = self.details
        return payload


class ValidationError(EngineError):
    code = "invalid_operation"
    status = 400


class NotFoundError(EngineError):
    code = "not_found"
    status = 404


class AnchorError(EngineError):
    """An operation's anchor/range does not line up with the document."""

    code = "bad_anchor"
    status = 409


class StaleVersionError(EngineError):
    """The caller asked for strict mode but its base version is out of date."""

    code = "stale_version"
    status = 409


class ConflictError(EngineError):
    """Optimistic concurrency conflict between two writers."""

    code = "conflict"
    status = 409


class DependencyError(EngineError):
    """An edit cannot be interpreted because the text it referred to changed."""

    code = "dependency_error"
    status = 409


class UndoUnavailableError(EngineError):
    """Undo cannot run safely; nothing was changed."""

    code = "undo_unavailable"
    status = 409


class CompositionError(EngineError):
    code = "composition_error"
    status = 409


class StaleCompositionVersion(CompositionError):
    code = "stale_composition_version"


class CompositionConflict(CompositionError):
    """The composition's dependencies changed remotely; the draft is kept."""

    code = "composition_conflict"


class NoCompositionError(CompositionError):
    code = "no_composition"
    status = 404


class NameConflict(EngineError):
    """A score or segment id is already in use."""

    code = "name_conflict"
    status = 409


class ReferenceConflict(EngineError):
    """An edit crosses a reference boundary or would empty a shared segment."""

    code = "reference_conflict"
    status = 409


class MergeConflict(EngineError):
    """A trial merge selected an item that no longer applies to the score."""

    code = "merge_conflict"
    status = 409


class PlanNotFoundError(NotFoundError):
    """A release plan id does not exist."""

    code = "plan_not_found"


class ReleaseNotFoundError(NotFoundError):
    """A performance release id (or a plan's release) does not exist."""

    code = "release_not_found"


class PhraseNotFoundError(NotFoundError):
    """A phrase id does not exist inside the referenced plan."""

    code = "phrase_not_found"


class NotAuthorizedError(EngineError):
    """The caller's ``client_id`` is not the designated role holder."""

    code = "not_authorized"
    status = 403


class PhraseRangeError(EngineError):
    """A phrase's endpoint ids are not visible or not in order."""

    code = "phrase_range_invalid"
    status = 409


class PublishBlockedError(EngineError):
    """A plan cannot be published because some required phrases lack a
    currently valid signature."""

    code = "publish_blocked"
    status = 409


class PersistenceError(EngineError):
    """The committed state could not be durably written."""

    code = "persistence_failed"
    status = 500
