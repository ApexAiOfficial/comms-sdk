"""Every operation over real HTTP, on both clients, against a server that holds the contract.

Then what goes wrong on a network: a lost answer, a slow one, one cut short, a busy server.
"""

from __future__ import annotations

import json
import logging
import re
import zlib
from typing import Any

import httpx
import pytest
from conftest import KEY, UUID, operations, sample
from pydantic import BaseModel
from strict_server import Answer, Fault, StrictServer, call, default_answer, problems, refusal

from apexai_comms import errors

OPS = operations()
IDS = [op["operationId"] for _, _, op in OPS]
REPLY = {"provenance": "human", "body": "It ships today.", "expected_version": 4}


def _op(name: str) -> dict[str, Any]:
    return next(op for _, _, op in OPS if op["operationId"] == name)


def _arguments(path: str, op: dict[str, Any], *, full: bool) -> tuple[list[Any], dict[str, Any]]:
    """The method's arguments: what the contract requires, or everything it allows."""
    args: list[Any] = [UUID for _ in re.findall(r"\{(\w+)\}", path)]
    body = op.get("requestBody")
    if body is not None and (full or body.get("required")):
        args.append(sample(body["content"]["application/json"]["schema"], full=full))
    kwargs: dict[str, Any] = {
        p["name"]: sample(p["schema"], full=full)
        for p in op.get("parameters", [])
        if p["in"] == "query" and (full or p.get("required"))
    }
    return args, kwargs


@pytest.mark.parametrize("full", [False, True], ids=["required", "everything"])
@pytest.mark.parametrize("method,path,op", OPS, ids=IDS)
def test_every_operation_over_http_keeps_the_contract(
    server: StrictServer, flavour: str, method: str, path: str, op: dict[str, Any], full: bool
) -> None:
    name = op["operationId"]
    answer = default_answer(op, full=full)
    server.on(name, answer)
    args, kwargs = _arguments(path, op, full=full)
    result = call(server, flavour, name, *args, **kwargs)
    assert server.violations == []
    assert [c.operation for c in server.calls] == [name]
    assert server.calls[0].query == kwargs
    if isinstance(answer.body, bytes):
        assert result == answer.body
    else:
        assert isinstance(result, BaseModel)
        # Everything the server said is there, under the name it used.
        kept = json.loads(result.model_dump_json(by_alias=True, exclude_unset=True))
        assert kept.keys() == answer.body.keys()


def test_the_server_refuses_what_the_contract_does_not_allow(server: StrictServer) -> None:
    """The checker itself: a mistake in each place is noticed."""
    headers = {"Authorization": f"Bearer {KEY}"}
    replies = f"/conversations/{UUID}/replies"
    keyed = {"Idempotency-Key": "k"}
    with httpx.Client(base_url=server.url + "/api/v1", headers=headers) as http:
        assert http.get("/nowhere").status_code == 404
        for wrong in (
            http.get("/conversations?status=opened"),
            http.get("/conversations?limit=1000"),
            http.get("/conversations?colour=red"),
            http.get("/conversations/not-a-uuid"),
            http.post(replies, json=REPLY),  # no Idempotency-Key
            http.post(replies, headers=keyed),
            http.post(replies, json={**REPLY, "x": 1}, headers=keyed),
        ):
            assert wrong.status_code == 422
        assert len(server.violations) == 8
        assert http.post(replies, json=REPLY, headers=keyed).status_code == 201
        other = {"Authorization": "Bearer cb_x_y"}
        assert http.get("/credential", headers=other).status_code == 401
    assert len(server.violations) == 8
    server.violations.clear()
    server.on("credential_get", Answer(200, {"kind": "agent"}))
    with pytest.raises(errors.ResponseValidationError):
        call(server, "sync", "credential_get")
    assert any("missing" in violation for violation in server.violations)
    assert problems({"type": "integer"}, True) == ["$: bool is not integer"]


# ---------------------------------------------------------------- what goes wrong


def test_a_send_whose_answer_is_lost_is_sent_again_under_the_same_key(
    server: StrictServer, flavour: str
) -> None:
    server.on("conversations_reply", Fault("drop"), default_answer(_op("conversations_reply")))
    call(server, flavour, "conversations_reply", UUID, REPLY)
    keys = [c.headers["idempotency-key"] for c in server.called("conversations_reply")]
    assert len(keys) == 2 and keys[0] == keys[1]
    assert server.violations == []


@pytest.mark.parametrize("fault", [Fault("drop"), Fault("raw", b"HTTP/1.1 200 OK\r\nContent-Le")])
def test_an_action_whose_answer_is_lost_is_not_sent_again(
    server: StrictServer, flavour: str, fault: Fault
) -> None:
    server.on("conversations_resolve", fault)
    with pytest.raises(errors.NetworkError) as caught:
        call(server, flavour, "conversations_resolve", UUID, {"expected_version": 4})
    assert caught.value.kind == "other"
    assert len(server.called("conversations_resolve")) == 1


def test_a_server_that_never_answers_times_out(server: StrictServer, flavour: str) -> None:
    server.on("conversations_resolve", Fault("hang"))
    with pytest.raises(errors.NetworkError, match="ReadTimeout"):
        call(server, flavour, "conversations_resolve", UUID, {}, options={"timeout": 0.2})
    assert len(server.called("conversations_resolve")) == 1


def test_a_read_cut_short_is_asked_for_again(server: StrictServer, flavour: str) -> None:
    cut = Fault("raw", b'HTTP/1.1 200 OK\r\nContent-Length: 5000\r\n\r\n{"id": "')
    server.on("credential_get", cut, default_answer(_op("credential_get")))
    call(server, flavour, "credential_get")
    assert len(server.called("credential_get")) == 2


def test_rate_limited_then_answered(server: StrictServer, flavour: str) -> None:
    limited = refusal(429, "rate_limited", retry_after="7")
    server.on("conversations_resolve", limited, default_answer(_op("conversations_resolve")))
    waits: list[float] = []
    call(server, flavour, "conversations_resolve", UUID, {}, waits=waits)
    assert waits == [7.0]
    assert server.violations == []


def test_a_body_that_arrived_too_late_is_sent_again(server: StrictServer, flavour: str) -> None:
    """``validation_error`` with 408: the server says nothing was done."""
    late = refusal(408, "validation_error")
    server.on("conversations_resolve", late, default_answer(_op("conversations_resolve")))
    call(server, flavour, "conversations_resolve", UUID, {})
    assert len(server.called("conversations_resolve")) == 2


def test_a_failing_server_is_asked_again_only_by_a_read(server: StrictServer, flavour: str) -> None:
    for name, args, attempts in (
        ("credential_get", (), 3),
        ("conversations_resolve", (UUID, {}), 1),
    ):
        server.on(name, refusal(500, "internal_error"))
        with pytest.raises(errors.InternalServerError):
            call(server, flavour, name, *args)
        assert len(server.called(name)) == attempts, name


@pytest.mark.parametrize(
    "body,error",
    [
        (b"<html>hello</html>", errors.ResponseValidationError),
        (b"", errors.ResponseValidationError),
        (b'{"reply_id": "', errors.ResponseValidationError),
        (b"\xff\xfe\x00", errors.ResponseValidationError),
        (b"[" * 60_000, errors.ResponseValidationError),
        (b'{"a":' * 3000 + b"1" + b"}" * 3000, errors.ResponseValidationError),
        (b"null", errors.ResponseValidationError),
        (b" " * 70_000, errors.ResponseTooLargeError),
    ],
    ids=["html", "empty", "truncated", "not-text", "endless", "deep", "null", "huge"],
)
def test_an_unreadable_answer_to_a_send_is_typed_and_names_its_key(
    server: StrictServer, flavour: str, body: bytes, error: type[errors.CommsError]
) -> None:
    """The send was accepted: it is not repeated, and the error says which key it used."""
    server.on("conversations_reply", Answer(201, body))
    options = {"max_response_bytes": 65_536}
    with pytest.raises(error) as caught:
        call(
            server,
            flavour,
            "conversations_reply",
            UUID,
            REPLY,
            idempotency_key="order-7",
            options=options,
        )
    assert caught.value.idempotency_key == "order-7"
    assert len(server.called("conversations_reply")) == 1


def test_a_huge_answer_is_never_held_in_memory(server: StrictServer, flavour: str) -> None:
    """Its length is not declared, so only counting what arrives, unpacked, stops it."""
    squeezed = zlib.compressobj(wbits=31)
    bomb = squeezed.compress(b"0" * 50_000_000) + squeezed.flush()
    head = b"HTTP/1.1 200 OK\r\nContent-Encoding: gzip\r\nConnection: close\r\n\r\n"
    server.on("credential_get", Fault("raw", head + bomb))
    with pytest.raises(errors.ResponseTooLargeError, match="max_response_bytes"):
        call(server, flavour, "credential_get", options={"max_response_bytes": 1_000_000})
    # A declared length is enough: nothing of the body is waited for.
    declared = b"HTTP/1.1 200 OK\r\nContent-Length: 99999999999\r\n\r\n"
    server.on("credential_get", Fault("raw", declared))
    with pytest.raises(errors.ResponseTooLargeError):
        call(server, flavour, "credential_get")
    server.on("credential_get", Answer(502, b"x" * 2_000_000))
    with pytest.raises(errors.ProviderError) as failed:
        call(server, flavour, "credential_get", options={"max_response_bytes": 1000})
    assert failed.value.status == 502


def test_an_answer_that_does_not_unpack_is_a_network_error(
    server: StrictServer, flavour: str
) -> None:
    server.on("conversations_resolve", Answer(200, b"not gzip", {"Content-Encoding": "gzip"}))
    with pytest.raises(errors.NetworkError, match="DecodingError") as caught:
        call(server, flavour, "conversations_resolve", UUID, {})
    assert caught.value.kind == "other"
    assert len(server.called("conversations_resolve")) == 1


def test_a_redirect_to_another_host_never_gets_the_key(server: StrictServer, flavour: str) -> None:
    with StrictServer() as elsewhere:
        location = f"Location: {elsewhere.url}/api/v1/credential\r\n"
        moved = f"HTTP/1.1 307 Moved\r\n{location}Content-Length: 0\r\n\r\n"
        server.on("credential_get", Fault("raw", moved.encode()))
        with pytest.raises(errors.ApiError, match="redirects are not followed") as caught:
            call(server, flavour, "credential_get")
        assert caught.value.status == 307
        assert elsewhere.calls == [] and elsewhere.violations == []


def test_no_log_line_holds_the_key_a_token_or_a_body(
    server: StrictServer, flavour: str, caplog: pytest.LogCaptureFixture
) -> None:
    """With every logger at its most talkative, the HTTP library's included."""
    with caplog.at_level(logging.DEBUG), caplog.at_level(logging.DEBUG, "httpcore"):
        call(server, flavour, "conversations_reply", UUID, REPLY, confirmation="tok-SECRET-1")
    shown = "\n".join(str(vars(record)) for record in caplog.records)
    assert "/api/v1/conversations/" in shown, "the HTTP library logged nothing: nothing was proven"
    for secret in (KEY, KEY.rsplit("_", 1)[1], "tok-SECRET-1", "It ships today."):
        assert secret not in shown
