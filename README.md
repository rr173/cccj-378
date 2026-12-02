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

## Performance releases (演出版发布)

Before a rehearsal the leader finalises several part scores as one set.  The
release workflow layers *plans*, *phrase signatures* and frozen *releases* on
top of the named-score engine; it is implemented in `otscore/release.py` and
uses the same `client_id` values that identify editors, so the leader and the
designated proofreaders are just clients.

### Plans and fixed phrases

`POST /plans` creates a plan.  The body lists the participating **named
scores**; each entry carries the score's **read version** (`read_version`,
which must equal the score's current version exactly as for edits and binds)
and at least one **phrase** (乐句):

```json
{
  "plan_id": "rehearsal-2026-12",
  "leader_id": "conductor",
  "scores": [
    {
      "score_id": "violin1",
      "read_version": 1,
      "phrases": [
        {
          "name": "呈示句·跨共享段",
          "start_id": "init:0",
          "end_id": "ref-1/init:1",
          "proofreader_id": "violin-proof"
        }
      ]
    }
  ]
}
```

* Endpoint ids are the rendered character ids from `GET /scores/<id>`
  (qualified `<ref_id>/<segment_char_id>` inside a reference).  Both ends
  must be visible at the submitted read state and ordered
  (`start_position <= end_position`); the two ends may be the same id, so a
  single character is a valid phrase.  Failure is `409 phrase_range_invalid`.
* A phrase may run across ordinary local text and one or more shared
  references, and phrases may overlap each other freely (each has its own
  id, name and proofreader).
* Once created the requirements are fixed: there is no update endpoint for
  phrases; only new signatures are appended and the plan moves to
  `published` at most once.  An explicit `plan_id` must match the usual
  id rules and is unique (`409 name_conflict`); omitting it assigns
  `plan-<n>`.

`GET /plans` lists plans with counts; `GET /plans/<plan_id>` returns every
phrase together with its **live range** (`visible`, `order_ok`,
`start_position`, `end_position`, `text`, recomputed from the current score)
and the current signature (or `null`).

### Signing and the validity latch

The designated proofreader signs the phrase against the score version they
just read:

```sh
curl -s localhost:8765/scores/violin1 | jq .version
curl -X POST localhost:8765/plans/rehearsal-2026-12/phrases/phrase-1/sign \
  -H 'Content-Type: application/json' \
  -d '{"client_id": "violin-proof", "base_version": 1}'
```

`client_id` must equal the phrase's `proofreader_id` (`403 not_authorized`),
and `base_version` must be the current score version (`409 stale_version`);
`read_version` is accepted as an alias.  The signature records the inclusive
span's covered **facts** at signing time -- for every rendered character
between the endpoints: `id` (identity), `ch` (content) and
`scope`/`ref_id`/`segment_cid` (reference attribution).

Every committed main-score change goes through `ScoreDoc._bump`, and the
release service subscribes to that hook.  Immediately after each commit the
current signature's endpoint-bounded span is compared with the signed facts;
a mismatch or a missing endpoint **latches the signature invalid forever**
(`status: "invalid"`, `invalid_reason` is `span_changed` or
`endpoint_missing`, plus the offending record's `seq`/`kind`):

* an insert/delete/replace inside the span, a shared-segment revision
  propagated through a connected reference (including shared undo), an
  in-place unbind (the ids stay but the attribution changes from reference
  to local), a confirmed score composition or a trial merge that lands on
  the main score all invalidate exactly when they change the covered facts;
* changes outside the endpoint window do not -- including inserts or
  deletions immediately adjacent to an endpoint but outside the span;
* private trial edits/previews and private IME-composition preview updates
  never bump a main score and therefore never affect a signature;
* deleting a character and undoing the deletion to restore the same id, or
  editing and restoring the same content, does **not** clear the latch: the
  offending commit remains in the score change log and the latch is
  persisted.  When the endpoints are present again the proofreader can call
  `sign` at the current version; the new signature replaces the current one
  (the signing history is retained) and the phrase is valid again.

### Publishing the edition

When every phrase of the plan has a valid current signature the leader
publishes (the caller's `client_id` must equal `leader_id`, else
`403 not_authorized`):

```sh
curl -X POST localhost:8765/plans/rehearsal-2026-12/publish \
  -H 'Content-Type: application/json' -d '{"client_id": "conductor"}'
```

Validation and the freeze run inside the shared service lock (and the API's
global request lock), so all phrases are checked and every score is captured
against **one** service state even while other clients are editing the
parts.  On success the response is the release with a server-assigned
`release_id` (`release-<n>`, the 发布编号).  Each participating score is
captured in full at publish time:

* `source_version` -- the score's version at publication (plus the plan's
  `plan_read_version`);
* `text` and `chars` -- the complete rendered content with every character
  identity and its `scope`/`ref_id`/`segment_cid`;
* `references` and `reference_states` -- the reference placement and each
  referenced segment's version and text at that moment;
* `phrases` -- the phrase requirements plus the exact **adopted
  signatures** (with their signed versions and fact lists).

If any phrase lacks a valid signature the request fails with
`409 publish_blocked`; `error.details.blocked` lists every stuck phrase with
its `phrase_id`, `name`, `score_id`, `proofreader_id` and machine-readable
`reason` (`unsigned`, `span_changed`, `endpoint_missing`, ...).  The plan
is kept open for supplementary signing and the request can simply be retried.
A durability failure while writing the release rolls the in-memory publish
result back as well, so no release is left behind and the plan can be
retried.

A plan publishes at most once: any later publish by the leader returns the
original release (with `"repeated": true`); `GET /releases/<release_id>`
reads the frozen edition and `GET /plans/<plan_id>/release` reaches the same
object.  Plans, signatures and releases are serialized into the same atomic
`--state-file` document as scores, segments and trials and survive restart;
because a release is a self-contained snapshot, later edits to the main
scores or shared sources -- including restarts -- can never rewrite a
published edition.

A runnable end-to-end walk-through is `examples/release_workflow.py` and the
behaviour is covered by `tests/test_release.py` (creation validation,
signing authorization/versions, every invalidation and no-revival rule,
overlapping phrases, cross-reference attribution, trial/composition
boundaries, blocked publish, idempotency, freeze immutability, restart
durability, write-failure rollback and concurrent editors).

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
| GET | `/plans` | list release plans with phrase/signature counts |
| POST | `/plans` | create a release plan: `{"leader_id", "plan_id"?, "scores":[{"score_id","read_version","phrases":[{"name","start_id","end_id","proofreader_id"}]}]}` (`plan_id` optional) |
| GET | `/plans/<plan_id>` | plan detail: every phrase's live range and current signature status |
| POST | `/plans/<plan_id>/phrases/<phrase_id>/sign` | `{"client_id", "base_version"}` (`read_version` alias); the designated proofreader signs |
| POST | `/plans/<plan_id>/publish` | `{"client_id"}` (the leader); freeze the performance edition |
| GET | `/plans/<plan_id>/release` | the published release of a plan (404 until published) |
| GET | `/releases` | list published performance editions |
| GET | `/releases/<release_id>` | the frozen edition: full per-score content, versions, identities, reference state and adopted signatures |

Errors are `{"error": {"code", "message", "details"}}` with a matching status:
`400` malformed input, `403` `not_authorized` (wrong proofreader/leader), `404`
unknown session/draft/route/plan/release/phrase/score, `409` stale version,
anchor/dependency conflict, undo refusal, composition conflict, reference
conflict, trial-merge conflict (`merge_conflict`), phrase endpoints not visible
or out of order (`phrase_range_invalid`) or publish with stuck phrases
(`publish_blocked`).

## Layout

```
otscore/document.py     Engine: ordering, anchors, operations, undo
otscore/compose.py      CompositionManager: private drafts, rebasing, conflicts
otscore/sharing.py      SharedService, ScoreDoc: named scores, shared segments,
                        references, edit routing, score drafts, shared undo,
                        trial-draft workflow and merge, score change listeners
otscore/trial.py        TrialDoc: frozen trial copies, identity-based diffs,
                        applicability checks and the one-commit merge
otscore/release.py      ReleaseService: plans, fixed phrases, proofreading
                        signatures with the invalidation latch, one-shot
                        publication and immutable frozen releases
otscore/persistence.py  atomic JSON snapshot/restore for restart durability
otscore/server.py       HTTP/JSON service (Api + threaded Server)
otscore/errors.py       error types and stable codes
examples/trial_workflow.py     runnable HTTP walk-through of a trial merge
examples/release_workflow.py   runnable HTTP walk-through of plan/sign/publish
tests/test_otscore.py   engine, concurrency, undo, composition, HTTP tests
tests/test_sharing.py   multi-reference edits, unbind/undo, conflicts, drafts,
                        change-log rebuild and restart persistence
tests/test_trial.py     trial isolation, induction, applicability, merge,
                        durability and HTTP tests
tests/test_release.py   plans, signatures, invalidation rules, publication,
                        idempotency, freeze, restart durability and concurrency
```
