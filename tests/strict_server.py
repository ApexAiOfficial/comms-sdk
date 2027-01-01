"""A local Comms API that refuses anything its contract does not allow.

``StrictServer`` listens on this machine and answers every operation of the recorded contract. It
checks each request against the OpenAPI document (the route, the headers, each path and query
parameter, the body) and each answer before it is sent, so neither the SDK nor a test can pass with
a shape the real API would refuse. A test reads ``violations``, which must stay empty.

``on`` replaces one operation's answer. A handler returns an ``Answer``, or a ``Fault``: what a
network or a broken server does instead of answering.
"""

from __future__ import annotations

import json
import re
import socket
import struct
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit
from uuid import UUID

from conftest import KEY, SCHEMAS, operations, run, sample

from apexai_comms import AsyncCommsClient, CommsClient

_KINDS: dict[str, tuple[type, ...]] = {
    "object": (dict,),
    "array": (list,),
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "null": (type(None),),
}
_FORMATS: dict[str, Callable[[str], Any]] = {
    "uuid": UUID,
    "date-time": datetime.fromisoformat,
    "date": date.fromisoformat,
}


def problems(schema: dict[str, Any], value: Any, at: str = "$") -> list[str]:
    """Where ``value`` disagrees with ``schema``: the parts of JSON Schema the contract uses. A
    property the contract does not name is a problem too, whoever sends it."""
    if "$ref" in schema:
        return problems(SCHEMAS[schema["$ref"].rsplit("/", 1)[1]], value, at)
    for key in ("anyOf", "oneOf"):
        if key in schema:
            tried = [problems(option, value, at) for option in schema[key]]
            return [] if any(not t for t in tried) else min(tried, key=len)
    if "const" in schema and value != schema["const"]:
        return [f"{at}: {value!r} is not {schema['const']!r}"]
    if "enum" in schema and value not in schema["enum"]:
        return [f"{at}: {value!r} is not one of {schema['enum']}"]
    kind = schema.get("type")
    if kind is not None and (
        not isinstance(value, _KINDS[kind]) or (isinstance(value, bool) and kind != "boolean")
    ):
        return [f"{at}: {type(value).__name__} is not {kind}"]
    found: list[str] = []
    if isinstance(value, dict):
        known = schema.get("properties", {})
        missing = [name for name in schema.get("required", []) if name not in value]
        found += [f"{at}.{name}: missing" for name in missing]
        extra = schema.get("additionalProperties")
        for name, item in value.items():
            if name in known:
                found += problems(known[name], item, f"{at}.{name}")
            elif isinstance(extra, dict):
                found += problems(extra, item, f"{at}.{name}")
            elif known:
                found.append(f"{at}.{name}: not in the contract")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found += problems(schema.get("items", {}), item, f"{at}[{index}]")
        found += _bounds(schema, len(value), "Items", at)
    elif isinstance(value, str):
        found += _bounds(schema, len(value), "Length", at)
        if "pattern" in schema and not re.search(schema["pattern"], value):
            found.append(f"{at}: does not match {schema['pattern']}")
        try:
            _FORMATS.get(schema.get("format", ""), str)(value)
        except ValueError:
            found.append(f"{at}: {value!r} is not a {schema['format']}")
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        if value < schema.get("minimum", value) or value > schema.get("maximum", value):
            found.append(f"{at}: {value} is out of range")
    return found


def _bounds(schema: dict[str, Any], size: int, what: str, at: str) -> list[str]:
    low, high = schema.get(f"min{what}", 0), schema.get(f"max{what}", size)
    return [] if low <= size <= high else [f"{at}: {size} is not {low} to {high}"]


def _from_text(schema: dict[str, Any], text: str) -> Any:
    """A path, query or header value as its schema's type."""
    kinds = {option.get("type") for option in schema.get("anyOf", [schema])}
    if "integer" in kinds and re.fullmatch(r"-?\d+", text):
        return int(text)
    if "boolean" in kinds and text in ("true", "false"):
        return text == "true"
    return text


@dataclass(frozen=True)
class Call:
    """One request, as the contract reads it."""

    operation: str
    path: dict[str, Any]
    query: dict[str, Any]
    headers: dict[str, str]
    body: Any


@dataclass(frozen=True)
class Answer:
    status: int
    body: Any
    headers: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Fault:
    """``drop``: read the request, then close the connection without a word. ``hang``: read it and
    never answer. ``raw``: write these exact bytes and close."""

    kind: str
    raw: bytes = b""


Handler = Callable[[Call], Answer | Fault]


def refusal(status: int, code: str, *, retry_after: str | None = None, **fields: Any) -> Answer:
    headers = {"Retry-After": retry_after} if retry_after is not None else {}
    help_path = f"/console/help/api-errors#{code.replace('_', '-')}"
    error = {"code": code, "message": f"{code}.", "detail": None, "help_path": help_path, **fields}
    return Answer(status, {"error": error}, headers)


class StrictServer:
    """Use it as a context manager; ``url`` is its address."""

    def __init__(self, key: str = KEY) -> None:
        self.key = key
        self.calls: list[Call] = []
        self.violations: list[str] = []
        self._handlers: dict[str, list[Handler | Answer | Fault]] = {}
        self._routes = [
            (method, re.compile(re.sub(r"\{(\w+)\}", r"(?P<\1>[^/]+)", path) + "$"), op)
            for method, path, op in sorted(operations(), key=lambda o: o[1].count("{"))
        ]
        self._ended = threading.Event()
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            disable_nagle_algorithm = True

            def _any(self) -> None:
                outer._serve(self)

            do_GET = do_POST = do_DELETE = do_PUT = do_PATCH = _any

            def log_message(self, format: str, *args: Any) -> None:
                """Quiet: a test's output is its own."""

        class _Server(ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, request: Any, client_address: Any) -> None:
                """A client that went away is what some tests are about; the rest is a fault."""
                error = sys.exception()
                if not isinstance(error, ConnectionError):
                    outer.violations.append(f"the server failed: {error!r}")

        self._http = _Server(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(
            target=self._http.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._http.server_address[1]}"

    def __enter__(self) -> StrictServer:
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._ended.set()
        self._http.shutdown()
        self._http.server_close()
        self._thread.join()

    def reset(self) -> None:
        self.calls.clear()
        self.violations.clear()
        self._handlers.clear()

    def on(self, operation: str, *answers: Handler | Answer | Fault) -> None:
        """Answer ``operation`` with these, in order; the last one again after that."""
        self._handlers[operation] = list(answers)

    def called(self, operation: str) -> list[Call]:
        return [call for call in self.calls if call.operation == operation]

    # -------------------------------------------------------------------- one request

    def _serve(self, http: BaseHTTPRequestHandler) -> None:
        raw = http.rfile.read(int(http.headers.get("Content-Length") or 0))
        outcome = self._outcome(http, raw)
        if isinstance(outcome, Fault):
            http.close_connection = True
            if outcome.kind == "hang":
                self._ended.wait(30)
            elif outcome.kind == "raw":
                http.wfile.write(outcome.raw)
            else:  # a reset, as when a server dies with the request in its hands
                linger = struct.pack("ii", 1, 0)
                http.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
                http.connection.close()
            return
        body = outcome.body
        content = body if isinstance(body, bytes) else json.dumps(body).encode()
        http.send_response(outcome.status)
        for name, value in {"Content-Type": "application/json", **outcome.headers}.items():
            http.send_header(name, value)
        http.send_header("Content-Length", str(len(content)))
        http.end_headers()
        try:
            http.wfile.write(content)
        except OSError:  # the client stopped reading: it may
            http.close_connection = True

    def _outcome(self, http: BaseHTTPRequestHandler, raw: bytes) -> Answer | Fault:
        target = urlsplit(http.path)
        for method, pattern, found in self._routes:
            match = pattern.match(target.path)
            if match and method == http.command:
                op = found
                break
        else:
            self.violations.append(f"no route: {http.command} {target.path}")
            return refusal(404, "resource_not_found")
        name = op["operationId"]
        headers = {key.lower(): value for key, value in http.headers.items()}
        if headers.get("authorization") != f"Bearer {self.key}":
            return refusal(401, "authentication_failed")
        call, wrong = self._read(op, match.groupdict(), target.query, headers, raw)
        self.calls.append(call)
        if wrong:
            self.violations += [f"{name}: {w}" for w in wrong]
            return refusal(422, "validation_error", detail="; ".join(wrong)[:500])
        script = self._handlers.get(name)
        if not script:
            return self._checked(op, default_answer(op))
        step = script.pop(0) if len(script) > 1 else script[0]
        outcome = step(call) if callable(step) else step
        return outcome if isinstance(outcome, Fault) else self._checked(op, outcome)

    def _read(
        self,
        op: dict[str, Any],
        path: dict[str, str],
        query: str,
        headers: dict[str, str],
        raw: bytes,
    ) -> tuple[Call, list[str]]:
        wrong: list[str] = []
        declared = {(p["in"], p["name"].lower()): p for p in op.get("parameters", [])}
        sent = {"path": {k: unquote(v) for k, v in path.items()}, "query": {}}
        for name, value in parse_qsl(query, keep_blank_values=True):
            if name in sent["query"]:
                wrong.append(f"query {name}: sent twice")
            sent["query"][name] = value
        read: dict[str, dict[str, Any]] = {"path": {}, "query": {}}
        for where, values in sent.items():
            for name, text in values.items():
                parameter = declared.get((where, name))
                if parameter is None:
                    wrong.append(f"{where} {name}: not in the contract")
                    continue
                read[where][name] = _from_text(parameter["schema"], text)
                wrong += problems(parameter["schema"], read[where][name], f"{where} {name}")
        for (where, name), parameter in declared.items():
            present = headers if where == "header" else sent[where]
            # The contract says of Idempotency-Key only in words that it is required.
            words = parameter["schema"].get("description", "")
            needed = parameter.get("required") or words.startswith("Required.")
            if needed and name not in present:
                wrong.append(f"{where} {name}: required")
        for name in ("idempotency-key", "confirmation-token"):
            if name in headers and ("header", name) not in declared:
                wrong.append(f"header {name}: not in the contract")
        body: Any = None
        request = op.get("requestBody")
        if raw:
            if request is None:
                wrong.append("a body where the contract has none")
            elif headers.get("content-type") != "application/json":
                wrong.append("the body's Content-Type is not application/json")
            else:
                body = json.loads(raw)
                wrong += problems(request["content"]["application/json"]["schema"], body, "body")
        elif request is not None and request.get("required"):
            wrong.append("the required body is missing")
        return Call(op["operationId"], read["path"], read["query"], headers, body), wrong

    def _checked(self, op: dict[str, Any], answer: Answer) -> Answer:
        """A test's own answer must be one the contract allows, or the test proves nothing. A
        ``bytes`` body is a broken one on purpose, and passes."""
        declared = op["responses"].get(str(answer.status))
        # 408 is in the API guide, not in the contract; a proxy answers 502 by itself.
        if declared is None and answer.status not in (408, 502):
            self.violations.append(f"{op['operationId']}: {answer.status} is not in the contract")
        schema = (declared or {}).get("content", {}).get("application/json", {}).get("schema")
        if schema and not isinstance(answer.body, bytes):
            wrong = problems(schema, answer.body, "answer")
            self.violations += [f"{op['operationId']}: {w}" for w in wrong]
        return answer


def default_answer(op: dict[str, Any], *, full: bool = True) -> Answer:
    """A success the contract allows, with every field it names unless ``full`` is false."""
    (status,) = [int(code) for code in op["responses"] if code.startswith("2")]
    content = op["responses"][str(status)].get("content", {}).get("application/json")
    if not content or not content.get("schema"):
        return Answer(status, b"\x89PNG media", {"Content-Type": "image/png"})
    return Answer(status, sample(content["schema"], full=full))


def example(operation: str, **fields: Any) -> dict[str, Any]:
    """One operation's full answer, with these fields instead."""
    op = next(op for _, _, op in operations() if op["operationId"] == operation)
    return {**default_answer(op).body, **fields}


def model(name: str, **fields: Any) -> dict[str, Any]:
    """One schema's full value, with these fields instead."""
    return {**sample(SCHEMAS[name], full=True), **fields}


def call(
    server: StrictServer,
    flavour: str,
    name: str,
    *args: Any,
    options: dict[str, Any] | None = None,
    waits: list[float] | None = None,
    into: list[Any] | None = None,
    **kwargs: Any,
) -> Any:
    """Call one method of a fresh client, whichever the flavour; an iterator's items come as a
    list, or one by one in ``into``. Waiting takes no time: ``waits`` gets each wait, and the
    client's clock is their sum."""
    settings: dict[str, Any] = {"base_url": server.url, "timeout": 5.0, **(options or {})}
    slept = waits if waits is not None else []
    items = into if into is not None else []
    if flavour == "sync":
        with CommsClient(server.key, **settings) as client:
            client._sleep = slept.append  # type: ignore[method-assign]
            client._clock = lambda: sum(slept)  # type: ignore[method-assign]
            result = getattr(client, name)(*args, **kwargs)
            if not hasattr(result, "__next__"):
                return result
            for item in result:
                items.append(item)
            return items

    async def go() -> Any:
        async with AsyncCommsClient(server.key, **settings) as client:

            async def _sleep(seconds: float) -> None:
                slept.append(seconds)

            client._sleep = _sleep  # type: ignore[method-assign]
            client._clock = lambda: sum(slept)  # type: ignore[method-assign]
            result = getattr(client, name)(*args, **kwargs)
            if hasattr(result, "__aiter__"):
                async for item in result:
                    items.append(item)
                return items
            return await result

    return run(go())
