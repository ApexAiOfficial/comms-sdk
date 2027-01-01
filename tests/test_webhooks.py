"""Webhooks: only a request Comms signed, recently, byte for byte, becomes an event."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import traceback
from pathlib import Path
from typing import Any

import pytest
from conftest import UUID, WHEN
from pydantic import SecretStr

from apexai_comms import errors, webhooks

RAW_KEY = bytes(range(32))
SECRET = "whsec_" + base64.urlsafe_b64encode(RAW_KEY).decode().rstrip("=")
OTHER = "whsec_" + base64.urlsafe_b64encode(bytes(32)).decode().rstrip("=")
NOW = 1_800_000_000
DATA: dict[str, dict[str, Any]] = {
    "message.received.v1": {"message_id": UUID, "channel": "email", "received_at": WHEN},
    "message.status_changed.v1": {
        "message_id": UUID, "channel": "sms", "status": "delivered", "changed_at": WHEN,
    },
    "conversation.changed.v1": {
        "conversation_id": UUID, "conversation_version": 3, "change": "handoff",
        "state": "open", "changed_at": WHEN,
    },
    "contact.opted_out.v1": {
        "channel": "telegram_business", "source": "customer", "opted_out_at": WHEN,
    },
    "webhook.test.v1": {"endpoint_id": UUID, "requested_at": WHEN},
}  # fmt: skip


def body_of(kind: str = "message.received.v1", data: dict[str, Any] | None = None) -> bytes:
    shown = data if data is not None else DATA[kind]
    event = {"id": UUID, "type": kind, "created_at": WHEN, "workspace_id": UUID, "data": shown}
    return json.dumps(event).encode()


def signed(body: bytes, *, secret: str = SECRET, at: int = NOW) -> dict[str, str]:
    return webhooks.sign(body, secret, event_id=UUID, timestamp=at)


def refused(body: bytes, headers: dict[str, str], secret: str = SECRET, **options: Any) -> str:
    with pytest.raises(webhooks.WebhookVerificationError) as caught:
        webhooks.receive(body, headers, secret, now=options.pop("now", NOW), **options)
    return caught.value.reason


def test_the_signature_is_the_documented_one() -> None:
    """Worked out here from the documentation alone, without the SDK's own signing."""
    body = body_of()
    digest = hmac.new(RAW_KEY, f"{NOW}.{UUID}.".encode() + body, hashlib.sha256).hexdigest()
    headers = {"Comms-Signature": f"t={NOW},v1={digest}", "Comms-Event-Id": UUID}
    assert signed(body)["Comms-Signature"] == headers["Comms-Signature"]
    event = webhooks.receive(body, headers, SECRET, now=NOW)
    assert isinstance(event, webhooks.MessageReceived)


@pytest.mark.parametrize("kind", sorted(DATA))
def test_every_documented_event_is_typed(kind: str) -> None:
    body = body_of(kind)
    event = webhooks.receive(body, signed(body), SecretStr(SECRET), now=NOW)
    assert type(event) is webhooks.EVENT_CLASSES[kind]
    assert event.id == UUID and event.type == kind
    assert event.data.model_dump(exclude_unset=True).keys() == DATA[kind].keys()
    assert sorted(webhooks.EVENT_CLASSES) == sorted(DATA)


def test_an_event_this_sdk_does_not_know_is_kept_as_it_is() -> None:
    body = body_of("something.new.v1", {"a": [1, 2]})
    event = webhooks.receive(body, signed(body), SECRET, now=NOW)
    assert isinstance(event, webhooks.UnknownEvent)
    assert event.type == "something.new.v1" and event.data == {"a": [1, 2]}


def test_a_signature_with_another_secret_is_refused() -> None:
    body = body_of()
    assert refused(body, signed(body, secret=OTHER)) == "no_matching_signature"


def test_a_changed_body_is_refused() -> None:
    body = body_of()
    headers = signed(body)
    assert refused(body.replace(b"email", b"xmail"), headers) == "no_matching_signature"
    # The same JSON written another way is not the same bytes.
    again = json.dumps(json.loads(body), indent=1).encode()
    assert refused(again, headers) == "no_matching_signature"


def test_a_changed_event_id_or_time_is_refused() -> None:
    body = body_of()
    headers = signed(body)
    assert refused(body, {**headers, "Comms-Event-Id": "other"}) == "no_matching_signature"
    moved = headers["Comms-Signature"].replace(f"t={NOW}", f"t={NOW + 1}")
    assert refused(body, {**headers, "Comms-Signature": moved}) == "no_matching_signature"


@pytest.mark.parametrize("age", [301, -301, 86_400])
def test_an_old_or_future_signature_is_refused(age: int) -> None:
    body = body_of()
    assert refused(body, signed(body, at=NOW - age)) == "outside_tolerance"


def test_the_replay_window_is_five_minutes_and_can_be_narrowed() -> None:
    body = body_of()
    headers = signed(body, at=NOW - 300)
    webhooks.verify(body, headers, SECRET, now=NOW)
    assert refused(body, headers, tolerance=60) == "outside_tolerance"


def test_this_machines_clock_is_used_by_default() -> None:
    body = body_of()
    webhooks.receive(body, webhooks.sign(body, SECRET, event_id=UUID), SECRET)
    with pytest.raises(errors.WebhookVerificationError, match="clock"):
        webhooks.receive(body, signed(body, at=NOW - 10**9), SECRET)


def test_either_of_two_signatures_is_enough_while_a_secret_rotates() -> None:
    body = body_of()
    new, old = signed(body, secret=OTHER), signed(body)
    both = new["Comms-Signature"] + "," + old["Comms-Signature"].partition(",")[2]
    for secret in (SECRET, OTHER):
        webhooks.verify(body, {**old, "Comms-Signature": both}, secret, now=NOW)


def test_header_names_are_read_in_any_case_and_only_once() -> None:
    body = body_of()
    headers = signed(body)
    webhooks.verify(body, {k.lower(): v for k, v in headers.items()}, SECRET, now=NOW)
    for name in ("Comms-Signature", "Comms-Event-Id"):
        assert refused(body, {k: v for k, v in headers.items() if k != name}) == "missing_header"
        assert refused(body, {**headers, name: ""}) == "missing_header"
        assert refused(body, {**headers, name.upper(): headers[name]}) == "missing_header"


@pytest.mark.parametrize(
    "signature",
    [
        "nonsense", "t=,v1=" + "a" * 64, f"t={NOW}", f"t={NOW},v1=", f"t={NOW},v1=" + "a" * 63,
        f"t={NOW},t={NOW},v1=" + "a" * 64, f"t={NOW}.5,v1=" + "a" * 64, f"t={NOW},v0=" + "a" * 64,
        f"t={NOW},v1=" + "\u00e9" * 64,
        "t=\u0661,v1=" + "a" * 64, f"t={'9' * 400},v1=" + "a" * 64,
    ],
)  # fmt: skip
def test_a_malformed_signature_is_refused(signature: str) -> None:
    headers = {"Comms-Event-Id": UUID, "Comms-Signature": signature}
    assert refused(body_of(), headers) == "malformed_signature"


@pytest.mark.parametrize(
    "body",
    [b"", b"{", b"[]", b"null", b'{"type": 1}', b"\xff", b"[" * 60_000,
     body_of("message.received.v1", {"channel": "email"})],
    ids=["empty", "cut", "list", "null", "no-type", "not-text", "deep", "wrong-data"],
)  # fmt: skip
def test_a_signed_body_that_is_not_an_event_is_refused(body: bytes) -> None:
    assert refused(body, signed(body)) == "malformed_body"


def test_a_body_that_is_not_bytes_is_a_mistake_of_the_receiver() -> None:
    body = body_of()
    with pytest.raises(TypeError, match="raw bytes"):
        webhooks.receive(body.decode(), signed(body), SECRET, now=NOW)  # type: ignore[arg-type]


@pytest.mark.parametrize("secret", ["", "whsec_", "whsec_no", SECRET[:-4], SECRET + "AAAA"])
def test_a_wrong_secret_setting_fails_loudly_and_is_not_shown(secret: str) -> None:
    body = body_of()
    with pytest.raises(ValueError, match="signing secret") as caught:
        webhooks.receive(body, signed(body), secret, now=NOW)
    shown = traceback.TracebackException.from_exception(caught.value, capture_locals=True)
    frames = [f for f in shown.stack if Path(f.filename).parent.name == "apexai_comms"]
    assert frames
    if len(secret) > len("whsec_"):
        assert all(secret not in str(f.locals) for f in frames)


def test_signatures_are_compared_in_constant_time(monkeypatch: pytest.MonkeyPatch) -> None:
    compared: list[tuple[str, str]] = []

    def compare(a: str, b: str) -> bool:
        compared.append((a, b))
        return a == b

    monkeypatch.setattr(webhooks.hmac, "compare_digest", compare)
    body = body_of()
    first = signed(body)["Comms-Signature"]
    two = f"{first},v1={'0' * 64}"
    webhooks.verify(body, {**signed(body), "Comms-Signature": two}, SECRET, now=NOW)
    assert len(compared) == 2, "every signature is compared, also after one matched"


def test_the_events_personal_fields_are_absent_not_empty_when_not_allowed() -> None:
    body = body_of()
    event = webhooks.receive(body, signed(body), SECRET, now=NOW)
    assert isinstance(event, webhooks.MessageReceived)
    assert event.data.body is None and "body" not in event.data.model_fields_set


def test_a_tolerance_or_a_clock_that_is_no_number_lets_nothing_through() -> None:
    body = body_of()
    old = signed(body, at=NOW - 10**6)
    for tolerance in (float("nan"), -1):
        with pytest.raises(ValueError, match="tolerance"):
            webhooks.receive(body, old, SECRET, now=NOW, tolerance=tolerance)
    assert refused(body, old, now=float("nan")) == "outside_tolerance"


def test_an_event_id_no_text_can_hold_is_refused() -> None:
    body = body_of()
    headers = {**signed(body), "Comms-Event-Id": "evt-\udcff"}
    assert refused(body, headers) == "no_matching_signature"
