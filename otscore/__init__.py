"""otscore -- collaborative text core for a networked score editor.

Every replica of the score and every per-device composition scratchpad speaks
in terms of *operations*.  The server places a total order on them, resolves
each against the text it already holds (using stable character ids, never raw
indices), and every replica that applies the same sequence converges on the
same text.

Units are Unicode code points (Python ``str`` indices), never UTF-16 units and
never bytes.

Public pieces:

* ``Engine``      -- the document: operations, undo, sessions, text queries.
* ``OpRecord`` / ``OpKind`` -- one accepted operation in the total order.
* ``CompositionManager`` / ``Composition`` -- per-device IME drafts.
* ``Server``      -- HTTP/JSON front end around one ``Engine``.

See ``README.md`` for the protocol and the reasoning behind the tricky cases.
"""

from .errors import (
    EngineError,
    ValidationError,
    NotFoundError,
    AnchorError,
    StaleVersionError,
    ConflictError,
    DependencyError,
    UndoUnavailableError,
    CompositionError,
    StaleCompositionVersion,
    CompositionConflict,
    NoCompositionError,
)
from .document import (
    Engine,
    OpKind,
    OpRecord,
    UndoEntry,
    ApplyResult,
    ORIGIN_REMOTE,
    ORIGIN_LOCAL,
)
from .compose import (
    Composition,
    CompositionManager,
    Conflict,
)
from .sharing import (
    LocalChar,
    RefNode,
    ScoreDoc,
    ScoreComposition,
    ScoreCompositionManager,
    SharedService,
)
from .trial import TrialDoc, TrialState, DraftChar, DraftRef
from .server import Server, make_server

__all__ = [
    "EngineError", "ValidationError", "NotFoundError", "AnchorError",
    "StaleVersionError", "ConflictError", "DependencyError",
    "UndoUnavailableError", "CompositionError", "StaleCompositionVersion",
    "CompositionConflict", "NoCompositionError",
    "Engine", "OpKind", "OpRecord", "UndoEntry", "ApplyResult",
    "ORIGIN_REMOTE", "ORIGIN_LOCAL",
    "Composition", "CompositionManager", "Conflict",
    "LocalChar", "RefNode", "ScoreDoc", "ScoreComposition",
    "ScoreCompositionManager", "SharedService",
    "TrialDoc", "TrialState", "DraftChar", "DraftRef",
    "Server", "make_server",
]
