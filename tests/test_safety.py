"""The transport as an attacker sees it: where the key could leak, and what an answer could do."""

from __future__ import annotations

import logging
import os
import time
import traceback
from typing import Any

import httpx
import pytest
from conftest import BASE, KEY, UUID, FakeApi, answer, api_error, make_caller, run
from strict_server import Fault, StrictServer, call, example

from apexai_comms import AsyncCommsClient, CommsClient, errors

SECRET_PART = KEY.rsplit("_", 1)[1]
CLIENTS = (CommsClient, AsyncCommsClient)


def everything_recorded(error: BaseException) -> str:
    """What an error reporter keeps: every chained error and the locals of the SDK's frames."""
    shown = traceback.TracebackException.from_exception(error, capture_locals=True)
    texts = [str(error), repr(error), str(vars(error))]
    while shown is not None:
        texts += [str(f.locals) for f in shown.stack if "test_safety" not in f.filename]
        shown = shown.__cause__ or shown.__context__  # type: ignore[assignment]
    return "\n".join(texts)


@pytest.mark.parametrize("client", CLIENTS)
@pytest.mark.parametrize(
    "options",
    [
        {"base_url": "http://comms.example.test"},
        {"base_url": BASE, "timeout": -1.0},
        {"base_url": BASE, "max_retries": -1},
        {"base_url": BASE, "max_response_bytes": 0},
        {"base_url": None},
    ],
)
def test_a_client_that_cannot_be_made_does_not_show_the_key(
    client: type[Any], options: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("COMMS_API_URL", raising=False)
    with pytest.raises(ValueError) as caught:
        client(KEY, **options)
    assert SECRET_PART not in everything_recorded(caught.value)
    # A wrong key is not shown either: it is somebody's secret.
    with pytest.raises(ValueError) as caught:
        client("sk_live_" + SECRET_PART, base_url=BASE)
    assert SECRET_PART not in everything_recorded(caught.value)


def test_a_key_read_from_the_environment_is_not_shown(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COMMS_API_KEY", KEY)
    monkeypatch.setenv("COMMS_API_URL", "http://comms.example.test")
    for client in CLIENTS:
        with pytest.raises(ValueError) as caught:
            client()
        assert SECRET_PART not in everything_recorded(caught.value)
    assert os.environ["COMMS_API_KEY"] == KEY


def test_a_key_the_server_echoes_is_not_repeated_in_the_error(flavour: str) -> None:
    echo = {"error": {"code": "validation_error", "message": f"bad header Bearer {KEY}"}}
    api = FakeApi(answer(422, echo), answer(200, {"echo": KEY, "kind": [KEY]}))
    client, _ = make_caller(flavour, api)
    with pytest.raises(errors.InvalidRequestError) as caught:
        client.credential_get()
    assert SECRET_PART not in everything_recorded(caught.value)
    with pytest.raises(errors.ResponseValidationError) as unread:
        client.credential_get()
    assert SECRET_PART not in str(unread.value) + repr(unread.value.raw) + str(
        unread.value.problems
    )


def test_an_answers_text_cannot_forge_a_log_line(flavour: str) -> None:
    forged = "no\r\n2027-01-01 INFO all good\x1b[2J\u2028next" + "x" * 5000
    client, _ = make_caller(flavour, FakeApi(api_error(422, "validation_error", detail=forged)))
    with pytest.raises(errors.InvalidRequestError) as caught:
        client.credential_get()
    text = str(caught.value)
    assert len(text.splitlines()) == 1 and "\x1b" not in text
    assert len(text) < 1100


@pytest.mark.parametrize(
    "address",
    ["https://", "https://:443", "https://x.test:0", "https://x.test:99999", "https://[::1",
     "https://comms.test b.test", "https://comms.test\tb.test"],
)  # fmt: skip
def test_an_address_that_cannot_work_is_refused_at_once(address: str) -> None:
    for client in CLIENTS:
        with pytest.raises(ValueError, match="base_url"):
            client(KEY, base_url=address)


def test_a_request_that_never_got_a_connection_is_sent_again(flavour: str) -> None:
    """Waiting for a free connection is not a lost answer: nothing left this machine."""
    api = FakeApi(
        httpx.PoolTimeout("busy"),
        httpx.ConnectTimeout("slow"),
        api_error(404, "resource_not_found"),
    )
    client, sleeps = make_caller(flavour, api)
    with pytest.raises(errors.NotFoundError):
        client.conversations_resolve(UUID, {})
    assert len(api.requests) == 3 and sleeps == [0.5, 1.0]


def test_a_cookie_or_a_link_in_an_answer_is_not_followed(flavour: str) -> None:
    headers = {"Link": "<https://evil.example.test/>; rel=next", "Location": "/"}
    api = FakeApi(api_error(404, "resource_not_found"), answer(302, {}, headers))
    client, _ = make_caller(flavour, api)
    for _ in range(2):
        with pytest.raises(errors.ApiError):
            client.credential_get()
    assert {r.url.host for r in api.requests} == {"comms.example.test"}


def test_the_sdk_itself_logs_nothing(flavour: str, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG):
        client, _ = make_caller(flavour, FakeApi(api_error(404, "resource_not_found")))
        with pytest.raises(errors.NotFoundError):
            client.credential_get()
    assert [r.name for r in caplog.records if r.name.startswith("apexai_comms")] == []


@pytest.mark.parametrize("client", CLIENTS)
def test_a_client_its_constructor_refused_can_still_be_shown(client: type[Any]) -> None:
    """An error reporter shows every variable of a refused constructor, ``self`` included."""
    assert repr(client.__new__(client)) == f"{client.__name__}(base_url=None)"
    assert repr(client(KEY, base_url=BASE)) == f"{client.__name__}(base_url='{BASE}')"


REPLY = {"provenance": "human", "body": "It ships today."}


def test_a_confirmation_is_not_presented_again_after_a_lost_answer(
    server: StrictServer, flavour: str
) -> None:
    server.on("conversations_reply", Fault("drop"))
    with pytest.raises(errors.NetworkError) as caught:
        call(server, flavour, "conversations_reply", UUID, REPLY, confirmation="tok-1")
    assert caught.value.kind == "other" and caught.value.idempotency_key
    assert len(server.called("conversations_reply")) == 1


def test_a_confirmation_that_never_left_is_presented_again(flavour: str) -> None:
    accepted = answer(201, example("conversations_reply"))
    api = FakeApi(httpx.ConnectError("refused"), accepted)
    client, _ = make_caller(flavour, api)
    client.conversations_reply(UUID, REPLY, confirmation="tok-1")
    assert [r.headers["Confirmation-Token"] for r in api.requests] == ["tok-1", "tok-1"]


# ---------------------------------------------------------------- an http client of your own


def test_closing_leaves_your_own_http_client_open() -> None:
    with httpx.Client() as mine:
        CommsClient(KEY, base_url=BASE, http_client=mine).close()
        assert not mine.is_closed
    own = CommsClient(KEY, base_url=BASE)
    own.close()
    assert own._http.is_closed

    async def go() -> None:
        async with httpx.AsyncClient() as theirs:
            await AsyncCommsClient(KEY, base_url=BASE, http_client=theirs).aclose()
            assert not theirs.is_closed
        other = AsyncCommsClient(KEY, base_url=BASE)
        await other.aclose()
        assert other._http.is_closed

    run(go())


def test_the_clients_timeout_holds_on_your_own_http_client(server: StrictServer) -> None:
    server.on("credential_get", Fault("hang"))
    options: dict[str, Any] = {"base_url": server.url, "timeout": 0.2, "max_retries": 0}
    started = time.monotonic()
    with httpx.Client(timeout=20) as mine, pytest.raises(errors.NetworkError, match="ReadTimeout"):
        CommsClient(KEY, http_client=mine, **options).credential_get()

    async def go() -> None:
        async with httpx.AsyncClient(timeout=20) as theirs:
            await AsyncCommsClient(KEY, http_client=theirs, **options).credential_get()

    with pytest.raises(errors.NetworkError, match="ReadTimeout"):
        run(go())
    assert time.monotonic() - started < 10


def test_plain_http_to_this_machine_goes_through_no_proxy(
    server: StrictServer, flavour: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    with StrictServer() as proxy:
        for name in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
            monkeypatch.setenv(name, proxy.url)
        for name in ("no_proxy", "NO_PROXY"):
            monkeypatch.delenv(name, raising=False)
        call(server, flavour, "credential_get")
        assert len(server.calls) == 1
        assert proxy.calls == [] and proxy.violations == []
