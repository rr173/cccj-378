"""Durable state for named scores and shared segments.

The committed state of every named score, shared segment, reference, change
record and undo stack is serialised to one JSON document.  Writes are atomic
(the file is replaced via a temp file in the same directory) so a crash leaves
either the previous state or the new one, never a torn document.

Private composition drafts are deliberately not persisted: they are scoped to
one server process, matching the requirement that private drafts only live in
that process.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import fields
from typing import Dict

from .document import CharRecord, Engine, OpKind, OpRecord, UndoEntry
from .errors import PersistenceError, ValidationError
from .release import release_store_to_dict
from .sharing import LocalChar, LocalUndoEntry, RefNode, ScoreDoc
from .trial import export_trial, import_trial

STATE_FORMAT = 2


# ----------------------------------------------------------------------
# Segment (Engine) state
# ----------------------------------------------------------------------
def _export_engine(engine: Engine) -> dict:
    return {
        "seq": engine._seq,
        "chars": [
            {"cid": c.cid, "ch": c.ch, "client_id": c.client_id,
             "seq": c.seq, "deleted_by": c.deleted_by}
            for c in engine._chars
        ],
        "records": [r.to_dict() for r in engine._records],
        "stacks": {
            client: [e.to_dict() for e in stack]
            for client, stack in engine._stacks.items()
        },
        "entry_counter": engine._entry_counter,
    }


def _import_engine(payload: dict) -> Engine:
    engine = Engine.__new__(Engine)
    engine._chars = [
        CharRecord(cid=c["cid"], ch=c["ch"], client_id=c["client_id"],
                   seq=c.get("seq", 0), deleted_by=c.get("deleted_by"))
        for c in payload["chars"]
    ]
    engine._char_by_id = {c.cid: c for c in engine._chars}
    engine._records = []
    engine._records_by_op_id = {}
    valid = {f.name for f in fields(OpRecord)}
    for d in payload["records"]:
        d = dict(d)
        d["kind"] = OpKind(d["kind"])
        for key in ("char_ids", "removed_ids"):
            if key in d:
                d[key] = tuple(d[key])
        engine._records.append(OpRecord(**{k: v for k, v in d.items() if k in valid}))
        if d.get("op_id"):
            engine._records_by_op_id[d["op_id"]] = engine._records[-1]
    engine._seq = payload["seq"]
    engine._stacks = {}
    entry_valid = {f.name for f in fields(UndoEntry)}
    for client, entries in payload.get("stacks", {}).items():
        stack = []
        for d in entries:
            d = dict(d)
            d["kind"] = OpKind(d["kind"])
            for key in ("char_ids", "removed_ids"):
                if key in d:
                    d[key] = tuple(d[key])
            stack.append(UndoEntry(**{k: v for k, v in d.items() if k in entry_valid}))
        engine._stacks[client] = stack
    engine._entry_counter = payload.get("entry_counter", 0)
    engine._sessions = {}
    engine._rebuild()
    return engine


# ----------------------------------------------------------------------
# Score state
# ----------------------------------------------------------------------
def _export_score(score: ScoreDoc) -> dict:
    items = []
    for item in score.items:
        if isinstance(item, RefNode):
            items.append({"type": "ref", "ref_id": item.ref_id,
                          "segment_id": item.segment_id})
        else:
            items.append({"type": "local", "cid": item.cid})
    return {
        "score_id": score.score_id,
        "seq": score._seq,
        "items": items,
        "chars": [
            {"cid": c.cid, "ch": c.ch, "client_id": c.client_id,
             "deleted_by": c.deleted_by}
            for c in score._char_by_id.values()
        ],
        "records": [dict(r) for r in score._records],
        "stack": [e.to_dict() for e in score._stack],
        "counters": dict(score._counters),
    }


def _import_score(payload: dict) -> ScoreDoc:
    chars = {
        c["cid"]: LocalChar(cid=c["cid"], ch=c["ch"],
                            client_id=c["client_id"],
                            deleted_by=c.get("deleted_by"))
        for c in payload["chars"]
    }
    items = []
    for item in payload["items"]:
        if item["type"] == "ref":
            items.append(RefNode(ref_id=item["ref_id"],
                                 segment_id=item["segment_id"]))
        else:
            items.append(chars[item["cid"]])
    stack = []
    for d in payload.get("stack", []):
        d = dict(d)
        d["kind"] = OpKind(d["kind"])
        for key in ("char_ids", "removed_ids"):
            if key in d:
                d[key] = tuple(d[key])
        stack.append(LocalUndoEntry(**d))
    return ScoreDoc(
        payload["score_id"],
        items=items,
        chars=list(chars.values()),
        records=payload["records"],
        stack=stack,
        counters=payload.get("counters", {"char": 0, "ref": 0, "entry": 0}),
        version=payload["seq"],
        attach=False,
    )


# ----------------------------------------------------------------------
# Whole-service state
# ----------------------------------------------------------------------
def export_state(service) -> dict:
    return {
        "format": STATE_FORMAT,
        "counters": dict(service._counters),
        "segments": {sid: _export_engine(engine)
                     for sid, engine in service._segments.items()},
        "scores": {sid: _export_score(score)
                   for sid, score in service._scores.items()},
        "trials": {tid: export_trial(trial)
                   for tid, trial in getattr(service, "_trials", {}).items()},
        "releases": release_store_to_dict(
            getattr(service, "_release_store", None)),
    }


def import_state(state: dict) -> dict:
    if not isinstance(state, dict) or state.get("format") not in (1, STATE_FORMAT):
        raise ValidationError("unrecognised persisted state format")
    segments: Dict[str, Engine] = {
        sid: _import_engine(payload)
        for sid, payload in state.get("segments", {}).items()
    }
    scores: Dict[str, ScoreDoc] = {
        sid: _import_score(payload)
        for sid, payload in state.get("scores", {}).items()
    }
    trials = {
        tid: import_trial(payload)
        for tid, payload in state.get("trials", {}).items()
    }
    return {
        "segments": segments,
        "scores": scores,
        "trials": trials,
        "counters": dict(state.get("counters", {"ref": 0, "op": 0, "trial": 0})),
    }


def atomic_write(path: str, state: dict) -> None:
    """Write ``state`` to ``path`` atomically, or raise PersistenceError."""
    directory = os.path.dirname(os.path.abspath(path))
    try:
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".otscore-", suffix=".tmp",
                                   dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(state, fh, ensure_ascii=False)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except OSError as exc:
        raise PersistenceError(
            f"could not durably write state to {path!r}: {exc}",
            path=path) from exc


def read_state(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            state = json.load(fh)
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as exc:
        raise PersistenceError(
            f"could not read persisted state from {path!r}: {exc}",
            path=path) from exc
    if not isinstance(state, dict):
        raise PersistenceError("persisted state is not a JSON object", path=path)
    return state
