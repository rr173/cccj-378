# otscore — text backend for a networked score editor

A local HTTP/JSON service plus the collaborative-text engine it serves.
It implements the *document* side of text input: ordinary characters, moving
and selecting, IME composition start/preview/confirm, conflicts, per-user undo
and reconnect.  There is deliberately **no IME client** here — devices speak
this protocol.

```python
from otscore import Engine, CompositionManager
```

```sh
python3 -m otscore --port 8765 --text "hello world"
python3 -m unittest discover -s tests -v
```

## Model

**One orderer.** The server assigns each accepted operation the next
`version` and applies it immediately.  Every replica applies the operations it
receives in that order, so all replicas converge (`Engine.apply_remote`).  No
operation is ever deferred.

**Characters have stable ids.** Initial text is `init:0…`; text created by an
operation gets `<seq>:<n>`.  Clients refer to positions by the *characters*
around them:

* `insert`: `left`/`right` character ids (empty = document edge), optionally
  `index` as a fallback for local-only callers;
* `delete` / `replace`: `target_ids` (the exact characters) or `left`/`right`
  enclosing the selection, whose size must still match `count`;
* `expect_text` lets a writer additionally require that the resolved selection
  still contains the text it saw.

Because anchors are ids, concurrent edits elsewhere never shift what an
operation means, and "did someone change my selection?" is decidable.

## IME composition (private drafts)

`POST /compositions/<client>/begin` opens a draft at a caret (`index`, or
`left`/`right`) or over a selection (`start`/`end` or `target_ids`), with a
user-chosen `affinity` (`"left"` or `"right"`).

* The draft **is not in the document**: other devices never receive its text,
  it never appears in `/ops` or public playback, and it is never added to any
  undo stack.  `GET /compositions` exposes only presence metadata.
* Other devices may keep composing and *committing* anywhere while the draft
  is open.  On every read or confirm the draft is **rebased**: its
  `doc_version` advances to the document version it now refers to, `epoch`
  counts rebases, and positions are recomputed from the anchors.
* If a remote insert lands **exactly between the draft's anchors**, affinity
  decides the order: `"left"` keeps the draft before the new text, `"right"`
  after it.  This is also the rule the engine uses for ordinary concurrent
  inserts at the same point, so every replica agrees.
* If a remote edit **deletes text the draft depends on** (an anchor, or a
  character inside the selection), or **inserts text inside the selection**,
  the draft becomes `conflicted`.  Confirming raises a conflict
  (`409`, code `composition_conflict`) and **writes nothing**; the draft text
  is retained.  The owner re-selects with `relocate` and confirms again.
* `update` replaces the preview text (each change bumps the composition
  `version`); stale `version`s on `update`/`relocate`/`commit` are rejected
  with `stale_composition_version`.
* The draft lives on the server, so after a disconnect the same device calls
  `reopen` and gets its text back, already rebased.  `GET /sessions/<client>`
  and `PUT /sessions/<client>/cursor` store non-authoritative cursor hints.

Confirmation commits one ordinary operation: an `insert` for a caret draft, a
`replace` (or `delete` if the preview is empty) for a selection draft.  From
that moment it is visible to everybody, and it is undoable by its owner.

## Undo

Undo is **per user** and **inverse-of-one-edit**, never "replay an old range":

* only the caller's own edits are on the caller's stack (`GET /undo/<client>`);
* only the **most recent outstanding** edit can be reversed;
* the inverse is *planned at the current document state*.  The engine refuses,
  without changing the document, when someone else's later edit
  * inserted text inside the block this edit added (`blocked_by_other_insert`),
    because undoing would delete their characters;
  * deleted text this edit added (`text_deleted_remotely`);
  * filled the place where this edit removed text (`blocked_by_other_insert`),
    because restoring an old block there would overwrite them;
  * moved or deleted the anchors the edit depends on (`dependency_changed`);
* failures raise `undo_unavailable` with a `reason`, a human `message`, and the
  offending `entry`; the entry is dropped so the next undo reaches the user's
  previous edit, and **the document is untouched** (no stale segment restore);
* restoring deleted text revives the original character ids rather than
  creating new text.  This keeps later undos of the edit that created those
  characters coherent.

Undo operations themselves are not pushed onto any stack (redo is out of
scope), and an edit that has already been inverted cannot be inverted again.

## Units

All positions are **Unicode code-point** indices (Python `str` indices), never
UTF-16 units or bytes.  An astral character, a combining mark and a regional
indicator each count as one code point.  Lone surrogates are rejected because
they cannot be encoded as UTF-8 on the wire.

## HTTP API

| method | path | body / query |
| --- | --- | --- |
| GET | `/health` | — |
| GET | `/doc` | snapshot: `text`, `version`, live `chars` (ids) |
| GET | `/ops?since=N` | committed operations after version N (never drafts) |
| GET | `/sessions/<client>` | session and cursor hint |
| PUT | `/sessions/<client>/cursor` | `{"cursor": {...}}` |
| POST | `/edit` | `client_id`, `kind` (`insert`/`delete`/`replace`), text, anchors, `op_id`, optional `base_version` |
| POST | `/undo` | `client_id`, optional `entry_id`, `base_version` |
| GET | `/undo/<client>` | that user's stack |
| POST | `/compositions/<client>/begin` | caret/selection + `affinity`, `text`, optional `base_version` |
| GET | `/compositions/<client>` | rebased draft snapshot |
| POST | `/compositions/<client>/update` | `{"text": ..., "version": n}` |
| POST | `/compositions/<client>/relocate` | new caret/selection, optional affinity |
| POST | `/compositions/<client>/commit` | optional text override and `version` |
| POST | `/compositions/<client>/cancel` | discard the draft |
| POST | `/compositions/<client>/reopen` | resume after disconnect |
| GET | `/compositions` | public presence (no draft text) |

Errors are `{"error": {"code", "message", "details"}}` with a matching status:
`400` malformed input, `404` unknown session/draft/route, `409` stale version,
anchor/dependency conflict, undo refusal, or composition conflict.

## Layout

```
otscore/document.py   Engine: ordering, anchors, operations, undo
otscore/compose.py    CompositionManager: private drafts, rebasing, conflicts
otscore/server.py     HTTP/JSON service (Api + threaded Server)
otscore/errors.py     error types and stable codes
tests/test_otscore.py engine, concurrency, undo, composition, HTTP tests
```
