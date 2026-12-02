"""Performance releases (演出版发布) built from fixed proofreading plans.

A *plan* is created by a leader (``leader_id``) and lists the named scores that
take part together.  For every score the leader submits the read version and at
least one *phrase* (乐句): a name, two endpoint character ids and the
``client_id`` of the designated proofreader.  The endpoints must be visible in
the score at the submitted read version and ordered (a single character is a
valid one-character phrase).  Once a plan exists its phrases are fixed.

A proofreader signs a phrase against the score version they just read
(``base_version``).  The signature records the exact covered facts at signing
time -- the ordered rendered characters between (and including) the endpoints:

* character identity (the rendered id, qualified as ``<ref_id>/<seg_cid>``
  inside a reference),
* character content (code points),
* reference attribution (local vs. connected segment, ``ref_id`` and the
  segment character id).

Validity is a latch.  Every committed main-score bump notifies
:meth:`ReleaseService.on_score_changed`; the phrase's current signature is
compared against the live endpoint-bounded span.  Any change of the covered
facts -- an insert inside the span, a delete/replace, a shared revision
propagated through a reference, an in-place unbind, a confirmed composition,
a trial merge -- or a missing endpoint latches the signature invalid forever.
Changes outside the endpoint window (including inserts immediately outside an
endpoint) leave it valid.  Restoring identical characters via undo or
restoring identical content via another edit never clears the latch; only a
fresh signature at the current version revives the phrase.

When every phrase of a plan holds a valid current signature the leader may
publish once.  Publishing validates all phrases and freezes, in one service
state, the complete current content of every participating score (source
version, every character identity and the reference state) together with the
adopted signatures.  The resulting :class:`Release` is self-contained and
immutable: later score or shared-segment changes never rewrite it.  A repeated
publish returns the original release.

Plans, signatures and releases are serialised into the same atomic state
document as scores and segments (see :mod:`otscore.persistence`).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional

from .errors import (
    NameConflict,
    NotAuthorizedError,
    PhraseNotFoundError,
    PhraseRangeError,
    PlanNotFoundError,
    PublishBlockedError,
    ReleaseNotFoundError,
    ValidationError,
)
from .sharing import _check_name, _check_base

# A covered character fact, exactly the information a signature vouches for.
FACT_KEYS = ("id", "ch", "scope", "ref_id", "segment_cid")


def fact_of(view_char) -> dict:
    """Project one ``ScoreDoc`` view character into a serialisable fact."""
    return {
        "id": view_char.cid,
        "ch": view_char.ch,
        "scope": view_char.scope,          # "local" or "segment"
        "ref_id": view_char.ref_id,
        "segment_cid": view_char.segment_cid,
    }


def span_facts(score, start_id: str, end_id: str) -> Optional[List[dict]]:
    """Return the endpoint-bounded inclusive span facts, or ``None`` if an
    endpoint is no longer visible / the order has inverted."""
    ps = score.position_of(start_id)
    pe = score.position_of(end_id)
    if ps is None or pe is None or pe < ps:
        return None
    return [fact_of(v) for v in score.view()[ps:pe + 1]]


def facts_equal(a: List[dict], b: List[dict]) -> bool:
    return len(a) == len(b) and all(x == y for x, y in zip(a, b))


# ----------------------------------------------------------------------
# Domain records
# ----------------------------------------------------------------------
@dataclass
class Signature:
    """One proofreading signature over one phrase at one score version."""

    signature_id: str
    client_id: str
    signed_version: int
    facts: List[dict]
    span_text: str
    invalid: bool = False
    invalid_reason: Optional[str] = None
    invalid_seq: Optional[int] = None
    invalid_record_kind: Optional[str] = None
    invalid_detail: dict = field(default_factory=dict)

    def status(self) -> str:
        return "invalid" if self.invalid else "valid"

    def to_dict(self) -> dict:
        return {
            "signature_id": self.signature_id,
            "client_id": self.client_id,
            "signed_version": self.signed_version,
            "status": self.status(),
            "span_text": self.span_text,
            "facts": [dict(f) for f in self.facts],
            "invalid": self.invalid,
            "invalid_reason": self.invalid_reason,
            "invalid_seq": self.invalid_seq,
            "invalid_record_kind": self.invalid_record_kind,
            "invalid_detail": dict(self.invalid_detail),
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Signature":
        return cls(
            signature_id=d["signature_id"],
            client_id=d["client_id"],
            signed_version=d["signed_version"],
            facts=[dict(f) for f in d.get("facts", [])],
            span_text=d.get("span_text", ""),
            invalid=bool(d.get("invalid", False)),
            invalid_reason=d.get("invalid_reason"),
            invalid_seq=d.get("invalid_seq"),
            invalid_record_kind=d.get("invalid_record_kind"),
            invalid_detail=dict(d.get("invalid_detail", {})),
        )


@dataclass
class Phrase:
    """One fixed proofreading requirement inside a plan score."""

    phrase_id: str
    name: str
    score_id: str
    start_id: str
    end_id: str
    proofreader_id: str
    signatures: List[Signature] = field(default_factory=list)

    @property
    def current(self) -> Optional[Signature]:
        return self.signatures[-1] if self.signatures else None

    def to_dict(self) -> dict:
        return {
            "phrase_id": self.phrase_id,
            "name": self.name,
            "score_id": self.score_id,
            "start_id": self.start_id,
            "end_id": self.end_id,
            "proofreader_id": self.proofreader_id,
            "signatures": [s.to_dict() for s in self.signatures],
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Phrase":
        return cls(
            phrase_id=d["phrase_id"],
            name=d["name"],
            score_id=d["score_id"],
            start_id=d["start_id"],
            end_id=d["end_id"],
            proofreader_id=d["proofreader_id"],
            signatures=[Signature.from_dict(s)
                        for s in d.get("signatures", [])],
        )


@dataclass
class PlanScore:
    """One participating score with the read version submitted at creation."""

    score_id: str
    read_version: int
    phrases: List[Phrase] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "score_id": self.score_id,
            "read_version": self.read_version,
            "phrases": [p.to_dict() for p in self.phrases],
        }

    @classmethod
    def from_dict(cls, d: dict) -> "PlanScore":
        return cls(
            score_id=d["score_id"],
            read_version=d["read_version"],
            phrases=[Phrase.from_dict(p) for p in d.get("phrases", [])],
        )


@dataclass
class ReleasePlan:
    """A fixed release plan.  ``status`` moves ``open -> published`` once."""

    plan_id: str
    leader_id: str
    scores: List[PlanScore] = field(default_factory=list)
    status: str = "open"
    release_id: Optional[str] = None
    created_seq: int = 0

    def all_phrases(self) -> List[Phrase]:
        return [p for ps in self.scores for p in ps.phrases]

    def find_phrase(self, phrase_id: str) -> Optional[Phrase]:
        for ps in self.scores:
            for ph in ps.phrases:
                if ph.phrase_id == phrase_id:
                    return ph
        return None

    def to_dict(self) -> dict:
        return {
            "plan_id": self.plan_id,
            "leader_id": self.leader_id,
            "status": self.status,
            "release_id": self.release_id,
            "created_seq": self.created_seq,
            "scores": [ps.to_dict() for ps in self.scores],
        }

    @classmethod
    def from_dict(cls, d: dict) -> "ReleasePlan":
        return cls(
            plan_id=d["plan_id"],
            leader_id=d["leader_id"],
            scores=[PlanScore.from_dict(ps) for ps in d.get("scores", [])],
            status=d.get("status", "open"),
            release_id=d.get("release_id"),
            created_seq=d.get("created_seq", 0),
        )


@dataclass
class Release:
    """An immutable performance edition, readable by ``release_id``."""

    release_id: str
    plan_id: str
    leader_id: str
    published_seq: int
    scores: List[dict] = field(default_factory=list)
    phrases: List[dict] = field(default_factory=list)

    def summary(self) -> dict:
        return {
            "release_id": self.release_id,
            "plan_id": self.plan_id,
            "leader_id": self.leader_id,
            "published_seq": self.published_seq,
            "score_count": len(self.scores),
            "phrase_count": len(self.phrases),
            "score_ids": [s["score_id"] for s in self.scores],
        }

    def snapshot(self) -> dict:
        return {
            "release_id": self.release_id,
            "plan_id": self.plan_id,
            "leader_id": self.leader_id,
            "published_seq": self.published_seq,
            "scores": [dict(s) for s in self.scores],
            "phrases": [dict(p) for p in self.phrases],
        }

    def to_dict(self) -> dict:
        return self.snapshot()

    @classmethod
    def from_dict(cls, d: dict) -> "Release":
        return cls(
            release_id=d["release_id"],
            plan_id=d["plan_id"],
            leader_id=d["leader_id"],
            published_seq=d.get("published_seq", 0),
            scores=[dict(s) for s in d.get("scores", [])],
            phrases=[dict(p) for p in d.get("phrases", [])],
        )


class ReleaseStore:
    """All plans and releases of one service, with JSON round-trip support."""

    def __init__(self):
        self.plans: Dict[str, ReleasePlan] = {}
        self.releases: Dict[str, Release] = {}
        self.counters: Dict[str, int] = {
            "plan": 0, "phrase": 0, "signature": 0, "release": 0}

    # -- serialisation ---------------------------------------------------
    def export(self) -> dict:
        return {
            "counters": dict(self.counters),
            "plans": [p.to_dict() for p in self.plans.values()],
            "releases": [r.to_dict() for r in self.releases.values()],
        }

    def load(self, payload: Optional[dict]) -> None:
        """Replace every stored record from an exported document."""
        self.plans.clear()
        self.releases.clear()
        self.counters = {"plan": 0, "phrase": 0, "signature": 0, "release": 0}
        if not payload:
            return
        counters = payload.get("counters") or {}
        for key in self.counters:
            try:
                self.counters[key] = int(counters.get(key, 0) or 0)
            except (TypeError, ValueError):
                self.counters[key] = 0
        for pd in payload.get("plans", []):
            plan = ReleasePlan.from_dict(pd)
            self.plans[plan.plan_id] = plan
        for rd in payload.get("releases", []):
            release = Release.from_dict(rd)
            self.releases[release.release_id] = release


def release_store_to_dict(store: Optional[ReleaseStore]) -> dict:
    return store.export() if store is not None else {
        "counters": {"plan": 0, "phrase": 0, "signature": 0, "release": 0},
        "plans": [], "releases": [],
    }


def release_store_from_dict(payload: Optional[dict]) -> ReleaseStore:
    store = ReleaseStore()
    store.load(payload)
    return store


# ----------------------------------------------------------------------
# Service
# ----------------------------------------------------------------------
def _nonempty_str(value, what: str, *, max_len: int = 512) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{what} must be a non-empty string", field=what)
    if len(value) > max_len:
        raise ValidationError(f"{what} is too long (max {max_len})",
                              field=what, length=len(value))
    return value


class ReleaseService:
    """Plan creation, phrase signing, status queries and one-shot publish.

    Every public method takes the owning ``SharedService`` lock so signature
    validation and release freezing observe one consistent score state even
    when other threads are editing the parts.
    """

    def __init__(self, shared):
        self.shared = shared
        self.store = ReleaseStore()
        # Persistence integration: the atomic state document includes the
        # release store, and a failed score transaction rolls it back too.
        shared._release_store = self.store
        shared._restore_releases_snapshot = self.restore_export
        shared.add_score_listener(self.on_score_changed)

    # -- durability ------------------------------------------------------
    def install_state(self, payload: Optional[dict]) -> None:
        self.store.load(payload)

    def restore_export(self, payload: Optional[dict]) -> None:
        self.store.load(payload)

    def _persist(self) -> None:
        # SharedService._safe_persist exports the whole state (including this
        # store via shared._release_store) and atomically writes the file.
        self.shared._safe_persist()

    # -- lookups / listings ---------------------------------------------
    def _get_plan(self, plan_id: str) -> ReleasePlan:
        plan = self.store.plans.get(plan_id)
        if plan is None:
            raise PlanNotFoundError(f"unknown release plan {plan_id!r}",
                                    plan_id=plan_id)
        return plan

    def _get_phrase(self, plan: ReleasePlan, phrase_id: str) -> Phrase:
        phrase = plan.find_phrase(phrase_id)
        if phrase is None:
            raise PhraseNotFoundError(
                f"plan {plan.plan_id!r} has no phrase {phrase_id!r}",
                plan_id=plan.plan_id, phrase_id=phrase_id)
        return phrase

    def list_plans(self) -> List[dict]:
        with self.shared.lock:
            return [self.plan_summary(p) for p in self.store.plans.values()]

    def list_releases(self) -> List[dict]:
        with self.shared.lock:
            return [r.summary() for r in self.store.releases.values()]

    def get_release(self, release_id: str) -> dict:
        with self.shared.lock:
            release = self.store.releases.get(release_id)
            if release is None:
                raise ReleaseNotFoundError(
                    f"unknown performance release {release_id!r}",
                    release_id=release_id)
            return release.snapshot()

    def get_plan_release(self, plan_id: str) -> dict:
        with self.shared.lock:
            plan = self._get_plan(plan_id)
            if plan.release_id is None:
                raise ReleaseNotFoundError(
                    f"plan {plan_id!r} has not been published yet",
                    plan_id=plan_id, status=plan.status)
            release = self.store.releases.get(plan.release_id)
            if release is None:  # pragma: no cover - defensive
                raise ReleaseNotFoundError(
                    f"release {plan.release_id!r} is missing",
                    release_id=plan.release_id)
            return release.snapshot()

    # -- snapshots / status ----------------------------------------------
    def plan_summary(self, plan: ReleasePlan) -> dict:
        phrases = plan.all_phrases()
        valid = sum(1 for ph in phrases
                    if (sig := ph.current) is not None and not sig.invalid)
        return {
            "plan_id": plan.plan_id,
            "leader_id": plan.leader_id,
            "status": plan.status,
            "release_id": plan.release_id,
            "created_seq": plan.created_seq,
            "score_count": len(plan.scores),
            "phrase_count": len(phrases),
            "valid_signature_count": valid,
            "published": plan.status == "published",
        }

    def phrase_view(self, phrase: Phrase, score) -> dict:
        ps = score.position_of(phrase.start_id) if score is not None else None
        pe = score.position_of(phrase.end_id) if score is not None else None
        visible = ps is not None and pe is not None
        order_ok = visible and pe >= ps
        current_text = None
        if order_ok:
            current_text = "".join(
                v.ch for v in score.view()[ps:pe + 1])
        sig = phrase.current
        return {
            "phrase_id": phrase.phrase_id,
            "name": phrase.name,
            "score_id": phrase.score_id,
            "start_id": phrase.start_id,
            "end_id": phrase.end_id,
            "proofreader_id": phrase.proofreader_id,
            "range": {
                "visible": visible,
                "order_ok": order_ok,
                "start_position": ps,
                "end_position": pe,
                "text": current_text,
            },
            "signature": sig.to_dict() if sig is not None else None,
            "signature_count": len(phrase.signatures),
        }

    def plan_snapshot(self, plan: ReleasePlan, *, reconcile: bool = True) -> dict:
        score_cache: Dict[str, object] = {}
        score_versions: Dict[str, Optional[int]] = {}
        for ps in plan.scores:
            try:
                score = self.shared.get_score(ps.score_id)
            except Exception:
                score = None
            score_cache[ps.score_id] = score
            score_versions[ps.score_id] = score.version if score is not None else None
            if reconcile:
                for ph in ps.phrases:
                    self._reconcile(ph, score)
        return {
            **self.plan_summary(plan),
            "scores": [
                {
                    "score_id": ps.score_id,
                    "read_version": ps.read_version,
                    "current_version": score_versions[ps.score_id],
                    "phrases": [
                        self.phrase_view(ph, score_cache[ps.score_id])
                        for ph in ps.phrases
                    ],
                }
                for ps in plan.scores
            ],
        }

    def get_plan(self, plan_id: str) -> dict:
        with self.shared.lock:
            plan = self._get_plan(plan_id)
            return self.plan_snapshot(plan)

    # -- validity latch --------------------------------------------------
    @staticmethod
    def _latch(sig: Signature, reason: str, record: Optional[dict],
               detail: Optional[dict] = None) -> None:
        sig.invalid = True
        sig.invalid_reason = reason
        if record is not None:
            sig.invalid_seq = record.get("seq")
            sig.invalid_record_kind = record.get("kind")
        if detail:
            sig.invalid_detail.update(detail)

    def _reconcile(self, phrase: Phrase, score) -> None:
        """Defensive re-check against the live view (the change listener is
        the primary path).  Only flips the latch; it never clears it."""
        sig = phrase.current
        if sig is None or sig.invalid or score is None:
            return
        facts = span_facts(score, phrase.start_id, phrase.end_id)
        if facts is None:
            self._latch(sig, "endpoint_missing", None, {
                "start_id": phrase.start_id, "end_id": phrase.end_id})
        elif not facts_equal(facts, sig.facts):
            self._latch(sig, "span_changed", None, {
                "signed_text": sig.span_text,
                "current_text": "".join(f["ch"] for f in facts)})

    def on_score_changed(self, score, record: dict) -> None:
        """ScoreDoc change listener: invalidate affected current signatures
        immediately after a committed main-score bump."""
        try:
            with self.shared.lock:
                for plan in self.store.plans.values():
                    for ps in plan.scores:
                        if ps.score_id != score.score_id:
                            continue
                        for phrase in ps.phrases:
                            sig = phrase.current
                            if sig is None or sig.invalid:
                                continue
                            facts = span_facts(
                                score, phrase.start_id, phrase.end_id)
                            if facts is None:
                                self._latch(sig, "endpoint_missing", record, {
                                    "start_id": phrase.start_id,
                                    "end_id": phrase.end_id})
                            elif not facts_equal(facts, sig.facts):
                                self._latch(sig, "span_changed", record, {
                                    "signed_text": sig.span_text,
                                    "current_text": "".join(
                                        f["ch"] for f in facts)})
        except Exception:  # pragma: no cover - observer must not break edits
            # Release bookkeeping must never prevent a score commit.  The next
            # status/publish reconciliation re-evaluates from the live view.
            pass

    # -- plan creation ---------------------------------------------------
    def create_plan(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise ValidationError("body must be a JSON object")
        leader_id = _nonempty_str(payload.get("leader_id"), "leader_id")
        plan_id = payload.get("plan_id")
        if plan_id is not None:
            plan_id = _check_name(plan_id, "plan_id")
        raw_scores = payload.get("scores")
        if not isinstance(raw_scores, list) or not raw_scores:
            raise ValidationError(
                "scores must be a non-empty list of "
                "{score_id, read_version, phrases:[...]}")

        with self.shared.lock:
            if plan_id is not None and plan_id in self.store.plans:
                raise NameConflict(
                    f"plan {plan_id!r} already exists", plan_id=plan_id)
            self.store.counters["plan"] += 1
            plan_seq = self.store.counters["plan"]
            if plan_id is None:
                plan_id = f"plan-{plan_seq}"

            plan = ReleasePlan(
                plan_id=plan_id, leader_id=leader_id,
                created_seq=plan_seq)
            for raw_score in raw_scores:
                if not isinstance(raw_score, dict):
                    raise ValidationError("each score entry must be an object")
                score_id = _nonempty_str(raw_score.get("score_id"), "score_id")
                read_version = raw_score.get("read_version")
                if isinstance(read_version, bool) or not isinstance(
                        read_version, int) or read_version < 0:
                    raise ValidationError(
                        "read_version must be a non-negative integer",
                        score_id=score_id)
                # Unknown scores are 404; the read version must be the version
                # the leader currently read (same strict rule as edits/binds).
                score = self.shared.get_score(score_id)
                _check_base(read_version, score.version, "score")

                raw_phrases = raw_score.get("phrases")
                if not isinstance(raw_phrases, list) or not raw_phrases:
                    raise ValidationError(
                        f"score {score_id!r} needs at least one phrase",
                        score_id=score_id)
                plan_score = PlanScore(score_id=score_id,
                                        read_version=read_version)
                for raw_phrase in raw_phrases:
                    if not isinstance(raw_phrase, dict):
                        raise ValidationError("each phrase must be an object")
                    name = _nonempty_str(raw_phrase.get("name"), "phrase name",
                                         max_len=200)
                    start_id = _nonempty_str(raw_phrase.get("start_id"),
                                             "start_id")
                    end_id = _nonempty_str(raw_phrase.get("end_id"), "end_id")
                    proofreader_id = _nonempty_str(
                        raw_phrase.get("proofreader_id"), "proofreader_id")
                    # Endpoints are validated against the read state, which is
                    # the current score state thanks to the strict base check.
                    if span_facts(score, start_id, end_id) is None:
                        raise PhraseRangeError(
                            "phrase endpoints must both be visible in the "
                            "score and ordered start <= end (a single "
                            "character may be both endpoints)",
                            score_id=score_id, start_id=start_id,
                            end_id=end_id, current_version=score.version)
                    self.store.counters["phrase"] += 1
                    phrase = Phrase(
                        phrase_id=f"phrase-{self.store.counters['phrase']}",
                        name=name, score_id=score_id,
                        start_id=start_id, end_id=end_id,
                        proofreader_id=proofreader_id)
                    plan_score.phrases.append(phrase)
                plan.scores.append(plan_score)

            before = self.store.export()
            try:
                self.store.plans[plan.plan_id] = plan
                self._persist()
            except BaseException:
                # A durable-write failure leaves no plan behind in memory.
                self.store.load(before)
                raise
            return self.plan_snapshot(plan, reconcile=False)

    # -- signing ----------------------------------------------------------
    def sign(self, plan_id: str, phrase_id: str, *,
             client_id, base_version) -> dict:
        client_id = _nonempty_str(client_id, "client_id")
        if isinstance(base_version, bool) or not isinstance(
                base_version, int):
            raise ValidationError(
                "sign requires base_version: the score version just read")
        with self.shared.lock:
            plan = self._get_plan(plan_id)
            phrase = self._get_phrase(plan, phrase_id)
            if client_id != phrase.proofreader_id:
                raise NotAuthorizedError(
                    f"phrase {phrase_id!r} is assigned to proofreader "
                    f"{phrase.proofreader_id!r}; client {client_id!r} may "
                    "not sign it",
                    plan_id=plan_id, phrase_id=phrase_id,
                    proofreader_id=phrase.proofreader_id,
                    client_id=client_id)
            score = self.shared.get_score(phrase.score_id)
            _check_base(base_version, score.version, "score")
            facts = span_facts(score, phrase.start_id, phrase.end_id)
            if facts is None:
                raise PhraseRangeError(
                    "the phrase endpoints are no longer both visible and "
                    "ordered; re-read the score and sign again once the "
                    "endpoints are present",
                    plan_id=plan_id, phrase_id=phrase_id,
                    score_id=phrase.score_id,
                    start_id=phrase.start_id, end_id=phrase.end_id,
                    current_version=score.version)
            before = self.store.export()
            try:
                self.store.counters["signature"] += 1
                signature = Signature(
                    signature_id=f"sig-{self.store.counters['signature']}",
                    client_id=client_id,
                    signed_version=score.version,
                    facts=facts,
                    span_text="".join(f["ch"] for f in facts))
                phrase.signatures.append(signature)
                self._persist()
            except BaseException:
                self.store.load(before)
                raise
            return {"signature": signature.to_dict(),
                    "plan": self.plan_snapshot(plan)}

    # -- publishing -------------------------------------------------------
    def publish(self, plan_id: str, *, client_id) -> dict:
        with self.shared.lock:
            plan = self._get_plan(plan_id)

            # Idempotent: a plan publishes at most once; repeats return the
            # original frozen edition (readable by anyone with the number).
            if plan.status == "published":
                release = self.store.releases.get(plan.release_id or "")
                if release is None:  # pragma: no cover - defensive
                    raise ReleaseNotFoundError(
                        f"release {plan.release_id!r} is missing",
                        release_id=plan.release_id)
                out = release.snapshot()
                out["repeated"] = True
                return out

            client_id = _nonempty_str(client_id, "client_id")
            if client_id != plan.leader_id:
                raise NotAuthorizedError(
                    f"plan {plan_id!r} is led by {plan.leader_id!r}; "
                    f"client {client_id!r} may not publish it",
                    plan_id=plan_id, leader_id=plan.leader_id,
                    client_id=client_id)

            # Validate every phrase against this one service state.  Reconcile
            # first so a latch missed by the listener is still caught here.
            blocked: List[dict] = []
            latched_here = False
            for plan_score in plan.scores:
                score = self.shared.get_score(plan_score.score_id)
                for phrase in plan_score.phrases:
                    sig = phrase.current
                    if sig is None:
                        blocked.append(self._block_entry(
                            phrase, "unsigned",
                            "this phrase has no signature yet"))
                        continue
                    if not sig.invalid:
                        facts = span_facts(
                            score, phrase.start_id, phrase.end_id)
                        if facts is None:
                            self._latch(sig, "endpoint_missing", None, {
                                "start_id": phrase.start_id,
                                "end_id": phrase.end_id})
                            latched_here = True
                        elif not facts_equal(facts, sig.facts):
                            self._latch(sig, "span_changed", None, {
                                "signed_text": sig.span_text,
                                "current_text": "".join(
                                    f["ch"] for f in facts)})
                            latched_here = True
                    if sig.invalid:
                        blocked.append(self._block_entry(
                            phrase, sig.invalid_reason or "signature_invalid",
                            self._invalid_message(sig),
                            signature=sig))

            if blocked:
                if latched_here:
                    # Persist the freshly latched statuses; the plan stays
                    # open so proofreaders can re-sign.
                    self._persist()
                raise PublishBlockedError(
                    "not every required phrase has a valid signature; the "
                    "plan is retained for supplementary signing",
                    plan_id=plan_id, blocked=blocked,
                    phrase_count=len(plan.all_phrases()),
                    blocked_count=len(blocked))

            # Everything is valid in this state: freeze the complete edition.
            before = self.store.export()
            try:
                self.store.counters["release"] += 1
                release_id = f"release-{self.store.counters['release']}"
                score_captures: List[dict] = []
                adopted_phrases: List[dict] = []
                for plan_score in plan.scores:
                    score = self.shared.get_score(plan_score.score_id)
                    chars = [fact_of(v) for v in score.view()]
                    references = score.references()
                    reference_states = []
                    for ref in references:
                        segment = self.shared.get_segment(ref["segment_id"])
                        reference_states.append({
                            "ref_id": ref["ref_id"],
                            "segment_id": ref["segment_id"],
                            "segment_version": segment.version,
                            "segment_text": segment.text,
                        })
                    score_captures.append({
                        "score_id": plan_score.score_id,
                        "plan_read_version": plan_score.read_version,
                        "source_version": score.version,
                        "text": score.text,
                        "chars": chars,
                        "references": references,
                        "reference_states": reference_states,
                    })
                    for phrase in plan_score.phrases:
                        sig = phrase.current
                        adopted_phrases.append({
                            "phrase_id": phrase.phrase_id,
                            "name": phrase.name,
                            "score_id": phrase.score_id,
                            "start_id": phrase.start_id,
                            "end_id": phrase.end_id,
                            "proofreader_id": phrase.proofreader_id,
                            "range_text": sig.span_text,
                            "signature": sig.to_dict(),
                        })
                release = Release(
                    release_id=release_id, plan_id=plan.plan_id,
                    leader_id=plan.leader_id,
                    published_seq=self.store.counters["release"],
                    scores=score_captures, phrases=adopted_phrases)
                self.store.releases[release_id] = release
                plan.status = "published"
                plan.release_id = release_id
                # One atomic state write carries plan, signatures and release.
                # If it fails the in-memory publish result is rolled back so
                # the plan can be retried.
                self._persist()
            except BaseException:
                self.store.load(before)
                raise

            # The first publication returns the plain frozen edition; repeats
            # (handled above) add ``repeated: true``.
            return release.snapshot()

    @staticmethod
    def _invalid_message(sig: Signature) -> str:
        if sig.invalid_reason == "endpoint_missing":
            return "an endpoint character disappeared after signing"
        if sig.invalid_reason == "span_changed":
            return ("the covered character identities, content or reference "
                    "attribution changed after signing")
        return "the signature is no longer valid"

    @staticmethod
    def _block_entry(phrase: Phrase, reason: str, message: str,
                    *, signature: Optional[Signature] = None) -> dict:
        entry = {
            "phrase_id": phrase.phrase_id,
            "name": phrase.name,
            "score_id": phrase.score_id,
            "proofreader_id": phrase.proofreader_id,
            "reason": reason,
            "message": message,
        }
        if signature is not None:
            entry["signature_id"] = signature.signature_id
            entry["signed_version"] = signature.signed_version
            entry["invalid_seq"] = signature.invalid_seq
            entry["invalid_record_kind"] = signature.invalid_record_kind
            if signature.invalid_detail:
                entry["details"] = dict(signature.invalid_detail)
        return entry
