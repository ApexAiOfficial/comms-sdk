"""Shared helpers: a scripted fake API, and sample values built from the recorded contract."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Coroutine, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
import pytest

from apexai_comms import AsyncCommsClient, CommsClient

if TYPE_CHECKING:
    from strict_server import StrictServer

ROOT = Path(__file__).resolve().parents[1]
CONTRACT_PATH = ROOT / "contracts" / "api-v1.openapi.json"
CONTRACT: dict[str, Any] = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
SCHEMAS: dict[str, Any] = CONTRACT["components"]["schemas"]

KEY = "cb_k1_s3cr3t-value"
BASE = "https://comms.example.test"
UUID = "00000000-0000-4000-8000-000000000001"
WHEN = "2026-12-01T12:00:00Z"

Reply = httpx.Response | Callable[[httpx.Request], httpx.Response] | Exception


def answer(
    status: int = 200, body: Any = None, headers: dict[str, str] | None = None
) -> httpx.Response:
    if isinstance(body, bytes):
        return httpx.Response(status, content=body, headers=headers)
    return httpx.Response(status, json=body if body is not None else {}, headers=headers)


def api_error(
    status: int, code: str, *, retry_after: str | None = None, **fields: Any
) -> httpx.Response:
    headers = {"Retry-After": retry_after} if retry_after is not None else None
    return answer(status, {"error": {"code": code, "message": code, **fields}}, headers)


class FakeApi:
    """Answers requests from a script, in order, and records every request it saw."""

    def __init__(self, *replies: Reply) -> None:
        self.replies = list(replies)
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if not self.replies:
            raise AssertionError(f"unexpected request: {request.method} {request.url}")
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        if callable(reply):
            return reply(request)
        return reply

    async def async_handler(self, request: httpx.Request) -> httpx.Response:
        return self.handler(request)

    @property
    def last(self) -> httpx.Request:
        return self.requests[-1]

    def json(self, index: int = -1) -> Any:
        return json.loads(self.requests[index].content)


def make_client(api: FakeApi, **options: Any) -> tuple[CommsClient, list[float]]:
    sleeps: list[float] = []
    client = CommsClient(
        KEY,
        base_url=BASE,
        http_client=httpx.Client(transport=httpx.MockTransport(api.handler)),
        **options,
    )
    client._sleep = sleeps.append  # type: ignore[method-assign]
    return client, sleeps


def make_async_client(api: FakeApi, **options: Any) -> tuple[AsyncCommsClient, list[float]]:
    sleeps: list[float] = []
    client = AsyncCommsClient(
        KEY,
        base_url=BASE,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(api.async_handler)),
        **options,
    )

    async def _sleep(seconds: float) -> None:
        sleeps.append(seconds)

    client._sleep = _sleep  # type: ignore[method-assign]
    return client, sleeps


def run(coroutine: Coroutine[Any, Any, Any]) -> Any:
    return asyncio.run(coroutine)


def sample(schema: dict[str, Any], *, full: bool = False) -> Any:
    """A value the schema accepts: required fields only, unless ``full``."""
    if "$ref" in schema:
        return sample(SCHEMAS[schema["$ref"].rsplit("/", 1)[1]], full=full)
    for key in ("anyOf", "oneOf"):
        if key in schema:
            options = [s for s in schema[key] if s.get("type") != "null"]
            return sample(options[0], full=full)
    if "const" in schema:
        return schema["const"]
    if "enum" in schema:
        return schema["enum"][0]
    kind = schema.get("type")
    if kind == "string":
        fmt = schema.get("format")
        if fmt == "uuid":
            return UUID
        if fmt == "date-time":
            return WHEN
        if fmt == "date":
            return WHEN[:10]
        return "x" * max(1, schema.get("minLength", 1))
    if kind == "integer":
        return max(1, int(schema.get("minimum", 1)))
    if kind == "number":
        return 1.5
    if kind == "boolean":
        return False
    if kind == "array":
        return [sample(schema["items"], full=full) for _ in range(schema.get("minItems", 0))]
    props = schema.get("properties", {})
    required = set(schema.get("required", []))
    return {name: sample(sub, full=full) for name, sub in props.items() if full or name in required}


def operations() -> list[tuple[str, str, dict[str, Any]]]:
    found = []
    for path, item in CONTRACT["paths"].items():
        for method, op in item.items():
            found.append((method.upper(), path, op))
    return sorted(found, key=lambda o: o[2]["operationId"])


@pytest.fixture
def api() -> FakeApi:
    return FakeApi()


FLAVOURS = ("sync", "async")


@pytest.fixture(params=FLAVOURS)
def flavour(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@pytest.fixture(scope="session")
def running() -> Iterator[StrictServer]:
    from strict_server import StrictServer  # it imports this file

    with StrictServer() as server:
        yield server


@pytest.fixture
def server(running: StrictServer) -> StrictServer:
    """The contract-checking local API, as new."""
    running.reset()
    return running


class Caller:
    """Calls a method on either client and returns its result: the retry and approval tests run
    the same script against both, so the two loops cannot drift apart."""

    def __init__(self, client: Any, is_async: bool) -> None:
        self.client = client
        self.is_async = is_async

    def __getattr__(self, name: str) -> Any:
        method = getattr(self.client, name)
        if not self.is_async:
            return method

        def call(*args: Any, **kwargs: Any) -> Any:
            return run(method(*args, **kwargs))

        return call


def make_caller(flavour: str, api: FakeApi, **options: Any) -> tuple[Caller, list[float]]:
    if flavour == "sync":
        client, sleeps = make_client(api, **options)
        return Caller(client, False), sleeps
    async_client, sleeps = make_async_client(api, **options)
    return Caller(async_client, True), sleeps
