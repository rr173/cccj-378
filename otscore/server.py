"""Local HTTP/JSON service for the score editor's text backend.

No IME client lives here: a device (browser, native app, test) speaks this
protocol.  JSON bodies, code-point positions, and one document per server.

Endpoints
---------
GET  /health
GET  /doc                              snapshot: text, version, char ids
GET  /ops?since=<version>              committed operations after a version
GET  /sessions/<client>                session/cursor hints
PUT  /sessions/<client>/cursor         {"cursor": {...}}

POST /edit                             insert / delete / replace
POST /undo                             undo the caller's last committed edit
GET  /undo/<client>                    the caller's undo stack

POST /compositions/<client>/begin      open a draft
GET  /compositions/<client>            draft snapshot (rebased)
POST /compositions/<client>/update     {"text": "...", "version": n}
POST /compositions/<client>/relocate   re-anchor after a conflict
POST /compositions/<client>/commit     confirm; conflict keeps the draft
POST /compositions/<client>/cancel     discard
POST /compositions/<client>/reopen     resume after a disconnect
GET  /compositions                     public presence (never draft text)

Named scores and shared segments live under /scores and /segments; trial
drafts (试编稿) live under /scores/<id>/trials and /trials: open, read, edit,
preview, merge and discard.

Performance releases (演出版发布) live under /plans and /releases: create a
fixed proofreading plan, sign its phrases as the designated proofreader,
query live ranges/signature status, and publish once into a frozen edition
readable by release number.

Errors are JSON ``{"error": {"code", "message", "details"}}`` with a status
code suited to the failure (409 for conflicts, 400 for malformed input,
404 for unknown sessions/drafts).
"""

from __future__ import annotations

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional, Tuple
from urllib.parse import parse_qs, urlsplit

from .compose import CompositionManager
from .document import Engine
from .errors import EngineError, NotFoundError, ValidationError
from .persistence import atomic_write, read_state
from .release import ReleaseService
from .sharing import SharedService

MAX_BODY = 4 * 1024 * 1024


class Api:
    """Protocol-agnostic request handling, so it can be unit-tested directly."""

    def __init__(self, engine: Optional[Engine] = None, text: str = "",
                 state_file: Optional[str] = None,
                 shared: Optional[SharedService] = None):
        self.engine = engine if engine is not None else Engine(text)
        self.compositions = CompositionManager(self.engine)
        self.state_file = state_file
        saved_state: dict = {}
        if shared is not None:
            self.shared = shared
        else:
            def persist(state: dict) -> None:
                if state_file:
                    atomic_write(state_file, state)

            self.shared = SharedService(persist=persist if state_file else None)
            if state_file:
                saved_state = read_state(state_file)
                if saved_state:
                    self.shared.install_state(saved_state)
        # Release plans / signatures / performance editions live alongside
        # the shared score state and are persisted in the same atomic file.
        self.releases = ReleaseService(self.shared)
        if state_file and saved_state:
            self.releases.install_state(saved_state.get("releases") or {})
        self.lock = threading.RLock()
        self._seen = 0

    # -- dispatch ------------------------------------------------------
    def handle(self, method: str, path: str, query: str, body: bytes) -> Tuple[int, dict]:
        try:
            with self.lock:
                return self._dispatch(method.upper(), path, query, body)
        except EngineError as exc:
            return exc.status, {"error": exc.to_dict()}
        except (KeyError, TypeError, ValueError) as exc:
            return 400, {"error": {"code": "bad_request", "message": str(exc)}}

    def _dispatch(self, method: str, path: str, query: str, body: bytes):
        params = parse_qs(query)
        self._current_query = query
        payload = self._parse_body(body)
        parts = [p for p in path.split("/") if p]

        if parts == ["health"] and method == "GET":
            return 200, {"ok": True, "version": self.engine.version}

        if parts == ["doc"] and method == "GET":
            return 200, self.engine.snapshot()

        if parts == ["ops"] and method == "GET":
            since = self._int_param(params, "since", default=0)
            return 200, {"version": self.engine.version,
                         "ops": self.engine.ops_since(since)}

        if len(parts) == 2 and parts[0] == "sessions" and method == "GET":
            return 200, self.engine.session_info(parts[1])

        if len(parts) == 3 and parts[0] == "sessions" and parts[2] == "cursor" \
                and method in ("PUT", "POST"):
            cursor = payload.get("cursor", payload)
            return 200, self.engine.set_cursor(parts[1], cursor)

        if parts == ["edit"] and method == "POST":
            return self._edit(payload)

        if parts == ["undo"] and method == "POST":
            return self._undo(payload)

        if len(parts) == 2 and parts[0] == "undo" and method == "GET":
            return 200, {"client_id": parts[1],
                         "stack": self.engine.undo_stack(parts[1])}

        if parts == ["compositions"] and method == "GET":
            return 200, {"compositions": self.compositions.active()}

        if len(parts) == 2 and parts[0] == "compositions" and method == "GET":
            comp = self.compositions.get(parts[1])
            return 200, comp.snapshot()

        if len(parts) == 3 and parts[0] == "compositions":
            client, action = parts[1], parts[2]
            return self._composition(method, client, action, payload)

        if parts == ["trials"] and method == "GET":
            return 200, {"trials": self.shared.list_trials()}

        if parts and parts[0] in ("plans", "releases"):
            return self._release_route(method, parts, payload)

        if parts and parts[0] in ("segments", "scores"):
            return self._shared_route(method, parts, payload)

        raise NotFoundError(f"no route for {method} {path}", path=path)

    # -- handlers ------------------------------------------------------
    def _edit(self, payload: dict):
        if not isinstance(payload, dict):
            raise ValidationError("body must be a JSON object")
        client_id = payload.get("client_id")
        kind = payload.get("kind")
        base_version = payload.get("base_version")
        strict_version = base_version if bool(payload.get("strict", True)) else None
        result = self.engine.apply(
            client_id=client_id,
            kind=kind,
            text=payload.get("text", ""),
            index=payload.get("index"),
            left=payload.get("left", ""),
            right=payload.get("right", ""),
            count=payload.get("count"),
            target_ids=payload.get("target_ids"),
            expect_text=payload.get("expect_text"),
            op_id=payload.get("op_id"),
            origin="local",
            undo_of=payload.get("undo_of"),
            strict_version=strict_version,
        )
        return 200, {
            "result": result.to_dict(include_texts=True),
            "version": self.engine.version,
            "text": self.engine.text,
        }

    def _undo(self, payload: dict):
        client_id = payload.get("client_id")
        if not client_id:
            raise ValidationError("client_id is required")
        strict_version = payload.get("base_version") if bool(payload.get("strict", True)) else None
        result = self.engine.undo(
            client_id,
            entry_id=payload.get("entry_id"),
            strict_version=strict_version,
        )
        return 200, {
            "result": result.to_dict(include_texts=True),
            "version": self.engine.version,
            "text": self.engine.text,
        }

    def _composition(self, method: str, client: str, action: str, payload: dict):
        if method != "POST":
            raise NotFoundError(f"no route for {method} /compositions/{client}/{action}")
        if action == "begin":
            comp = self.compositions.begin(
                client,
                left=payload.get("left"),
                right=payload.get("right"),
                index=payload.get("index"),
                affinity=payload.get("affinity", "right"),
                target_ids=payload.get("target_ids"),
                start=payload.get("start"),
                end=payload.get("end"),
                text=payload.get("text", ""),
                base_version=payload.get("base_version"),
            )
            return 200, comp.snapshot()
        if action == "update":
            comp = self.compositions.update(
                client, payload.get("text", ""), version=payload.get("version"))
            return 200, comp.snapshot()
        if action == "relocate":
            comp = self.compositions.relocate(
                client,
                left=payload.get("left"),
                right=payload.get("right"),
                index=payload.get("index"),
                affinity=payload.get("affinity"),
                target_ids=payload.get("target_ids"),
                start=payload.get("start"),
                end=payload.get("end"),
                version=payload.get("version"),
            )
            return 200, comp.snapshot()
        if action == "commit":
            return 200, self.compositions.commit(
                client,
                text=payload.get("text"),
                version=payload.get("version"),
                op_id=payload.get("op_id"),
            )
        if action == "cancel":
            return 200, self.compositions.cancel(client)
        if action == "reopen":
            comp = self.compositions.reopen(client)
            return 200, comp.snapshot()
        if action == "check":
            return 200, self.compositions.check(client)
        raise NotFoundError(
            f"unknown composition action {action!r}",
            actions=["begin", "update", "relocate", "commit", "cancel", "reopen", "check"],
        )

    # -- shared segments / named scores --------------------------------
    def _shared_route(self, method, parts, payload):
        svc = self.shared
        kind = parts[0]  # "segments" or "scores"

        if len(parts) == 1:
            if method == "GET":
                return 200, ({"segments": svc.list_segments()}
                             if kind == "segments"
                             else {"scores": svc.list_scores()})
            if method == "POST":
                resource_id = self._require(
                    payload, "segment_id" if kind == "segments" else "score_id")
                if kind == "segments":
                    return 200, svc.create_segment(
                        resource_id, payload.get("text", ""))
                return 200, svc.create_score(
                    resource_id, payload.get("text", ""))
            raise NotFoundError(f"no route for {method} /{kind}")

        resource_id = parts[1]

        if len(parts) == 2 and method == "POST":
            if kind == "segments":
                return 200, svc.create_segment(
                    resource_id, payload.get("text", ""))
            return 200, svc.create_score(
                resource_id, payload.get("text", ""))

        if len(parts) == 2 and method == "GET":
            if kind == "segments":
                return 200, svc.segment_snapshot(resource_id)
            return 200, svc.score_snapshot(resource_id)

        if len(parts) == 3 and parts[2] == "ops" and method == "GET":
            since = self._int_param(
                parse_qs(self._current_query), "since", default=0)
            if kind == "segments":
                engine = svc.get_segment(resource_id)
                return 200, {"version": engine.version,
                             "ops": engine.ops_since(since)}
            score = svc.get_score(resource_id)
            return 200, {"version": score.version,
                         "ops": score.ops_since(since)}

        if len(parts) == 3 and parts[2] == "undo" and method == "GET":
            client_id = payload.get("client_id") or parse_qs(
                self._current_query).get("client_id", [""])[0]
            if not client_id:
                raise ValidationError("client_id is required")
            if kind == "segments":
                return 200, svc.segment_undo_stack(resource_id, client_id)
            return 200, svc.score_undo_stack(resource_id, client_id)

        if len(parts) == 3 and parts[2] == "undo" and method == "POST":
            client_id = payload.get("client_id")
            if not client_id:
                raise ValidationError("client_id is required")
            if kind == "segments":
                return 200, svc.undo_segment(
                    resource_id, client_id, entry_id=payload.get("entry_id"),
                    base_version=payload.get("base_version"))
            return 200, svc.undo_score(
                resource_id, client_id, entry_id=payload.get("entry_id"),
                base_version=payload.get("base_version"))

        if kind == "segments" and len(parts) == 3 and parts[2] == "edit" \
                and method == "POST":
            return 200, svc.edit_segment(
                resource_id,
                client_id=self._require_client(payload),
                kind=payload.get("kind"),
                text=payload.get("text", ""),
                index=payload.get("index"),
                left=payload.get("left", ""),
                right=payload.get("right", ""),
                affinity=payload.get("affinity", "right"),
                count=payload.get("count"),
                target_ids=payload.get("target_ids"),
                expect_text=payload.get("expect_text"),
                op_id=payload.get("op_id"),
                base_version=payload.get("base_version"))

        if kind == "scores":
            if len(parts) == 3 and parts[2] == "edit" and method == "POST":
                return 200, svc.edit_score(
                    resource_id,
                    client_id=self._require_client(payload),
                    kind=payload.get("kind"),
                    text=payload.get("text", ""),
                    index=payload.get("index"),
                    left=payload.get("left", ""),
                    right=payload.get("right", ""),
                    affinity=payload.get("affinity", "right"),
                    count=payload.get("count"),
                    target_ids=payload.get("target_ids"),
                    expect_text=payload.get("expect_text"),
                    op_id=payload.get("op_id"),
                    base_version=payload.get("base_version"))

            if len(parts) == 3 and parts[2] == "bind" and method == "POST":
                return 200, svc.bind(
                    resource_id,
                    segment_id=self._require(payload, "segment_id"),
                    client_id=payload.get("client_id", "server"),
                    index=payload.get("index"),
                    left=payload.get("left"),
                    right=payload.get("right"),
                    affinity=payload.get("affinity", "right"),
                    base_version=payload.get("base_version"),
                    op_id=payload.get("op_id"))

            if len(parts) == 3 and parts[2] == "unbind" and method == "POST":
                return 200, svc.unbind(
                    resource_id,
                    self._require(payload, "ref_id"),
                    base_version=payload.get("base_version"))

            if len(parts) >= 3 and parts[2] == "trials":
                return self._score_trial(method, parts, payload)

            if len(parts) >= 3 and parts[2] == "compositions":
                return self._score_composition(method, parts, payload)

        raise NotFoundError(f"no route for {method} /{'/'.join(parts)}")

    # -- release plans and performance editions -------------------------
    def _release_route(self, method: str, parts, payload: dict):
        rel = self.releases

        if parts[0] == "plans":
            if len(parts) == 1:
                if method == "GET":
                    return 200, {"plans": rel.list_plans()}
                if method == "POST":
                    return 200, rel.create_plan(payload)
                raise NotFoundError(
                    f"no route for {method} /plans")

            plan_id = parts[1]

            if len(parts) == 2:
                if method == "GET":
                    return 200, rel.get_plan(plan_id)
                raise NotFoundError(
                    f"no route for {method} /plans/{plan_id}")

            if len(parts) == 3 and parts[2] == "publish" \
                    and method == "POST":
                return 200, rel.publish(
                    plan_id, client_id=payload.get("client_id"))

            if len(parts) == 3 and parts[2] == "release" \
                    and method == "GET":
                return 200, rel.get_plan_release(plan_id)

            if len(parts) == 5 and parts[2] == "phrases" \
                    and parts[4] == "sign" and method == "POST":
                return 200, rel.sign(
                    plan_id, parts[3],
                    client_id=payload.get("client_id"),
                    base_version=payload.get(
                        "base_version", payload.get("read_version")))

            raise NotFoundError(
                f"no route for {method} /{'/'.join(parts)}")

        # /releases[<release_id>]
        if len(parts) == 1:
            if method == "GET":
                return 200, {"releases": rel.list_releases()}
            raise NotFoundError(f"no route for {method} /releases")
        if len(parts) == 2 and method == "GET":
            return 200, rel.get_release(parts[1])
        raise NotFoundError(
            f"no route for {method} /{'/'.join(parts)}")

    def _score_trial(self, method, parts, payload):
        # /scores/<score>/trials[/<trial>[/<action>]]
        svc = self.shared
        score_id = parts[1]
        if len(parts) == 3:
            if method == "GET":
                return 200, {"trials": svc.list_trials(score_id)}
            if method == "POST":
                return 200, svc.open_trial(
                    score_id,
                    client_id=self._require_client(payload),
                    trial_id=payload.get("trial_id"),
                    base_version=payload.get("base_version"))
            raise NotFoundError("no route")
        trial_id = parts[3]
        if len(parts) == 4:
            if method != "GET":
                raise NotFoundError("no route")
            return 200, svc.trial_snapshot(trial_id)
        if len(parts) != 5 or method != "POST":
            raise NotFoundError("no route")
        action = parts[4]
        if action == "edit":
            return 200, svc.edit_trial(
                trial_id,
                client_id=self._require_client(payload),
                kind=payload.get("kind"),
                text=payload.get("text", ""),
                index=payload.get("index"),
                left=payload.get("left", ""),
                right=payload.get("right", ""),
                affinity=payload.get("affinity", "right"),
                count=payload.get("count"),
                target_ids=payload.get("target_ids"),
                expect_text=payload.get("expect_text"))
        if action == "preview":
            return 200, svc.preview_trial(trial_id)
        if action == "merge":
            return 200, svc.merge_trial(
                trial_id,
                selected=self._require(payload, "selected"),
                score_version=payload.get("score_version"),
                trial_version=payload.get("trial_version"),
                client_id=payload.get("client_id"),
                op_id=payload.get("op_id"))
        if action == "discard":
            return 200, svc.discard_trial(trial_id)
        raise NotFoundError(
            f"unknown trial action {action!r}",
            actions=["edit", "preview", "merge", "discard"])

    def _score_composition(self, method, parts, payload):
        # /scores/<score>/compositions[/<client>[/<action>]]
        svc = self.shared
        score_id = parts[1]
        manager = svc.compositions(score_id)
        if len(parts) == 3:
            if method != "GET":
                raise NotFoundError("no route")
            return 200, {"compositions": manager.active()}
        client = parts[3]
        if len(parts) == 4 and method == "GET":
            return 200, manager.get(client).snapshot()
        if len(parts) != 5:
            raise NotFoundError("no route")
        action = parts[4]
        if method != "POST":
            raise NotFoundError("no route")
        if action == "begin":
            comp = manager.begin(
                client,
                left=payload.get("left"), right=payload.get("right"),
                index=payload.get("index"),
                affinity=payload.get("affinity", "right"),
                target_ids=payload.get("target_ids"),
                start=payload.get("start"), end=payload.get("end"),
                text=payload.get("text", ""),
                base_version=payload.get("base_version"))
            return 200, comp.snapshot()
        if action == "update":
            return 200, manager.update(
                client, payload.get("text", ""),
                version=payload.get("version")).snapshot()
        if action == "relocate":
            return 200, manager.relocate(
                client, left=payload.get("left"), right=payload.get("right"),
                index=payload.get("index"),
                affinity=payload.get("affinity"),
                target_ids=payload.get("target_ids"),
                start=payload.get("start"), end=payload.get("end"),
                version=payload.get("version")).snapshot()
        if action == "commit":
            return 200, manager.commit(
                client, text=payload.get("text"),
                version=payload.get("version"), op_id=payload.get("op_id"))
        if action == "cancel":
            return 200, manager.cancel(client)
        if action == "reopen":
            return 200, manager.reopen(client).snapshot()
        if action == "check":
            return 200, manager.check(client)
        raise NotFoundError(
            f"unknown score composition action {action!r}",
            actions=["begin", "update", "relocate", "commit", "cancel",
                     "reopen", "check"])

    @staticmethod
    def _require(payload: dict, key: str):
        value = payload.get(key)
        if not value:
            raise ValidationError(f"{key} is required")
        return value

    def _require_client(self, payload: dict) -> str:
        return self._require(payload, "client_id")

    # -- helpers -------------------------------------------------------
    @staticmethod
    def _parse_body(body: bytes) -> dict:
        if not body:
            return {}
        if len(body) > MAX_BODY:
            raise ValidationError("request body is too large", limit=MAX_BODY)
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValidationError(f"body is not valid JSON: {exc}")
        if not isinstance(payload, dict):
            raise ValidationError("body must be a JSON object")
        return payload

    @staticmethod
    def _int_param(params, name: str, default: int = 0) -> int:
        values = params.get(name)
        if not values:
            return default
        try:
            return int(values[0])
        except ValueError:
            raise ValidationError(f"{name} must be an integer", value=values[0])


def make_handler(api: Api) -> type:
    class Handler(BaseHTTPRequestHandler):
        server_version = "otscore/1.0"
        protocol_version = "HTTP/1.1"

        def _read_body(self) -> bytes:
            length = int(self.headers.get("Content-Length") or 0)
            if length < 0:
                return b""
            return self.rfile.read(length)

        def _send(self, status: int, payload: dict) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _handle(self, method: str) -> None:
            split = urlsplit(self.path)
            body = self._read_body() if method in ("POST", "PUT") else b""
            status, payload = api.handle(method, split.path, split.query, body)
            self._send(status, payload)

        def do_GET(self):
            self._handle("GET")

        def do_POST(self):
            self._handle("POST")

        def do_PUT(self):
            self._handle("PUT")

        def do_DELETE(self):
            self._handle("DELETE")

        def log_message(self, fmt, *args):  # keep test output quiet
            pass

    return Handler


class Server:
    """A threaded HTTP server around one ``Api``."""

    def __init__(self, api: Optional[Api] = None, host: str = "127.0.0.1",
                 port: int = 0, text: str = "",
                 state_file: Optional[str] = None):
        self.api = api or Api(text=text, state_file=state_file)
        self.httpd = ThreadingHTTPServer((host, port), make_handler(self.api))
        self.thread: Optional[threading.Thread] = None

    @property
    def host(self) -> str:
        return self.httpd.server_address[0]

    @property
    def port(self) -> int:
        return self.httpd.server_address[1]

    @property
    def base_url(self) -> str:
        host, port = self.httpd.server_address[:2]
        return f"http://{host}:{port}"

    def start(self) -> "Server":
        if self.thread is None:
            self.thread = threading.Thread(target=self.httpd.serve_forever,
                                           daemon=True)
            self.thread.start()
        return self

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        if self.thread is not None:
            self.thread.join(timeout=5)
            self.thread = None

    def __enter__(self) -> "Server":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()


def make_server(host: str = "127.0.0.1", port: int = 0, text: str = "",
                state_file: Optional[str] = None) -> Server:
    return Server(host=host, port=port, text=text, state_file=state_file)
