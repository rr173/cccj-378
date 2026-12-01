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

Errors are JSON ``{"error": {"code", "message", "details"}}`` with a status
code suited to the failure (409 for conflicts, 400 for malformed input,
404 for unknown sessions/drafts).
"""

from __future__ import annotations

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Optional, Tuple
from urllib.parse import parse_qs, urlsplit

from .compose import CompositionManager
from .document import Engine, OpKind
from .errors import EngineError, NotFoundError, ValidationError

MAX_BODY = 4 * 1024 * 1024


class Api:
    """Protocol-agnostic request handling, so it can be unit-tested directly."""

    def __init__(self, engine: Optional[Engine] = None, text: str = ""):
        self.engine = engine if engine is not None else Engine(text)
        self.compositions = CompositionManager(self.engine)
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
                 port: int = 0, text: str = ""):
        self.api = api or Api(text=text)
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


def make_server(host: str = "127.0.0.1", port: int = 0, text: str = "") -> Server:
    return Server(host=host, port=port, text=text)
