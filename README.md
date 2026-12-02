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
python3 -m otscore --port 8765 --state-file ./otscore-state.json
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

## Named scores and shared segments

Alongside the default `/doc` entry, the service can hold any number of
**named scores** and non-empty **shared segments**.  A segment is inserted
into a score at a chosen gap as a **reference**; the same segment may be
referenced by many scores and more than once inside one score.  A rendered
reference character has a qualified id `<ref_id>/<segment_char_id>`, so the
same segment character has a distinct identity at every connected place.

### Edit classification

Edits submitted to `POST /scores/<id>/edit` are routed from stable character
ids, never raw indices:

* ordinary local characters only → a **local** score edit;
* an insertion whose two neighbours are characters of one reference, or a
  deletion/replacement/selection fully inside one reference → an edit of that
  **shared segment**, propagated to every still connected reference;
* an insertion exactly at a reference boundary stays **local** (to add text at
  a segment's first/last edge, edit the segment directly);
* selections crossing a reference boundary or touching two references, and
  edits that would empty a segment, are rejected with `409 reference_conflict`
  and change nothing.

Binding, unbinding and score edits take the caller's read **score**
`base_version`; direct segment edits and segment undo take the **segment**
version.  A stale base is `409 stale_version`.

### Unbind

`POST /scores/<id>/unbind` detaches one reference.  Its rendered text becomes
ordinary local characters keeping the same qualified ids, so the place's
character identity is preserved and the text can then be edited locally.  Later
shared revisions and shared undos no longer reach it.

### Shared undo

Shared revisions land on the segment author's undo stack.  `POST
/segments/<id>/undo` reverses the author's most recent outstanding shared
revision with the same safety semantics as ordinary undo; when a later
dependent edit makes the reversal unsafe it fails with a machine-readable
`reason` and nothing changes.  Every connected reference moves together, and
revived characters keep their original ids.  A score's own
`POST /scores/<id>/undo` only covers local text edits; bind/unbind are not
undo entries.

### Reconnect and durability

`GET /scores/<id>/ops?since=N` and `GET /segments/<id>/ops?since=N` return
every change after the version the client already read, including
`segment_sync` records carrying the full before/after id maps, so a client
rebuilds the same text, character identities and reference state at every
readable version.  Named scores, segments, references, change logs and undo
history are persisted atomically to `--state-file` and survive a restart;
private composition drafts are process-local by design and are not persisted.
A failed shared revision rolls the whole service back, so all affected scores
and segments either commit together or stay as they were.

## Trial drafts (试编稿)

A *trial* is a private, independently editable copy of one named score opened
from the score's current version (`POST /scores/<id>/trials` with the read
score `base_version`).  It is the workflow for "try an arrangement, then keep
only the parts that work":

* the trial renders every reference from a **snapshot frozen at opening**, so
  editing the trial never touches the main score or a shared segment, later
  main-score edits never carry into the trial, and a later shared revision
  never changes what the trial shows;
* the trial has its own monotonic `version` and is read separately
  (`GET /scores/<id>/trials/<tid>`).  It accepts ordinary local text edits and
  edits inside one reference through the same reference-boundary
  classification as `POST /scores/<id>/edit`; an edit crossing a reference
  boundary is `409 reference_conflict`, and every reference must keep at least
  one of its original characters;
* the main score keeps accepting edits while a trial is open.

### Preview: net changes by character identity

`POST /scores/<id>/trials/<tid>/preview` diffs the trial against the
*character-identity sequence* captured at opening and lists the net changes
so far.  Ordinary local text changes are split into hunks by surviving
original characters and by reference boundaries; each hunk is one item, and
every rewritten reference is one item of its own.  Characters inserted and
then deleted inside the trial do not appear, while replacing an original
character with a literal-identical new character still counts (identity, not
glyphs, drives the diff).  Every item is then evaluated against the *current*
main score and carries `applicable`, a machine-readable `conflict_reason`,
and enough `location`/text/id detail to verify position and content:

* a local delete/replace applies only when its original target characters are
  still **local** in the main score and still contiguous in their original
  order — adjacent edits outside the target are preserved;
* a pure local insert applies only when its opening-time left and right
  neighbours are still adjacent in the main score; document edges follow the
  same rule;
* a reference rewrite applies only when the same reference is still connected
  and its rendered identity sequence is exactly the one captured at opening.

### Merge: one commit, all-or-nothing per request

`POST /scores/<id>/trials/<tid>/merge` carries the `score_version` and
`trial_version` of the preview plus a non-empty `selected` list of item ids.
Every selected item is located against the same main-score state the preview
used: if any selected item conflicts, or either version has moved, the whole
request is rejected (`409 merge_conflict` / `stale_version`), nothing changes
and the trial is retained for a fresh preview.  Unselected items never block a
merge.  On success the trial is closed and the selected changes land on the
main score as a single `trial_merge` record (one score version bump) whose
`before`/`after` id maps and reference lists let a client replaying from an
older version rebuild the exact text, character identities and reference
state.  A reference rewrite detaches just that one reference into local text
and applies the trial's wording while keeping the identities of the
characters the trial did not change; other references to the same segment
stay connected and keep following shared revisions.  A trial merge is never
placed on the ordinary per-user undo stack.  Open trials and their merged
status are persisted and survive a restart.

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
| GET/POST | `/segments` | list segments / create `{"segment_id", "text"}` |
| GET | `/segments/<id>` | segment snapshot: text, version, char ids, references |
| POST | `/segments/<id>/edit` | direct segment edit (segment `base_version`) |
| GET | `/segments/<id>/ops?since=N` | segment operations after a version |
| GET/POST | `/segments/<id>/undo` | shared undo stack / reverse one shared revision |
| GET/POST | `/scores` | list scores / create `{"score_id", "text"?}` |
| GET | `/scores/<id>` | score snapshot with rendered chars and reference state |
| POST | `/scores/<id>/edit` | routed local or shared edit (score `base_version`) |
| POST | `/scores/<id>/bind` | `{"segment_id", gap, "base_version"}` → new `ref_id` |
| POST | `/scores/<id>/unbind` | `{"ref_id", "base_version"}`; text and ids stay local |
| GET/POST | `/scores/<id>/undo` | local undo stack / reverse one local text edit |
| GET | `/scores/<id>/ops?since=N` | score changes (incl. `segment_sync`) after a version |
| GET/POST | `/scores/<id>/compositions[...]` | score-scoped IME drafts: begin/get/update/relocate/commit/cancel/reopen/check |
| GET | `/trials` | list all trial drafts across scores |
| GET/POST | `/scores/<id>/trials` | list the score's trials / open `{"client_id", "base_version", "trial_id"?}` |
| GET | `/scores/<id>/trials/<tid>` | trial snapshot: own version, frozen text, chars and references |
| POST | `/scores/<id>/trials/<tid>/edit` | trial edit using the same anchors and routing rules as score edits |
| POST | `/scores/<id>/trials/<tid>/preview` | net-change items with applicability against the current main score |
| POST | `/scores/<id>/trials/<tid>/merge` | `{"selected", "score_version", "trial_version"}`; one score commit |
| POST | `/scores/<id>/trials/<tid>/discard` | delete an open trial without merging |

Errors are `{"error": {"code", "message", "details"}}` with a matching status:
`400` malformed input, `404` unknown session/draft/route, `409` stale version,
anchor/dependency conflict, undo refusal, composition conflict, reference
conflict or trial-merge conflict (`merge_conflict`).

## Layout

```
otscore/document.py     Engine: ordering, anchors, operations, undo
otscore/compose.py      CompositionManager: private drafts, rebasing, conflicts
otscore/sharing.py      SharedService, ScoreDoc: named scores, shared segments,
                        references, edit routing, score drafts, shared undo,
                        trial-draft workflow and merge
otscore/trial.py        TrialDoc: frozen trial copies, identity-based diffs,
                        applicability checks and the one-commit merge
otscore/persistence.py  atomic JSON snapshot/restore for restart durability
otscore/server.py       HTTP/JSON service (Api + threaded Server)
otscore/errors.py       error types and stable codes
examples/trial_workflow.py  runnable HTTP walk-through of a trial merge
tests/test_otscore.py   engine, concurrency, undo, composition, HTTP tests
tests/test_sharing.py   multi-reference edits, unbind/undo, conflicts, drafts,
                        change-log rebuild and restart persistence
tests/test_trial.py     trial isolation, induction, applicability, merge,
                        durability and HTTP tests
```
