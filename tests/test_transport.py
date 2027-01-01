"""Configuration, what goes on the wire, and the guards that keep the key and tokens safe."""

from __future__ import annotations

import json
from datetime import UTC
from pathlib import Path

import httpx
import pytest
from conftest import BASE, KEY, UUID, WHEN, FakeApi, answer, make_caller, make_client, sample
from pydantic import SecretStr, ValidationError

import apexai_comms
from apexai_comms import CommsClient, errors, models
from apexai_comms._base import check_base_url

CONFIRMATION = {
    "action": "communications_create",
    "confirmation_token": "tok-123",
    "expires_at": WHEN,
    "preview": sample({"$ref": "#/components/schemas/CommunicationPreview"}),
}
SMS = {"channel": "sms", "to": "+15550100", "body": "Hello"}


def _sms_answer() -> httpx.Response:
    return answer(201, sample({"$ref": "#/components/schemas/CommunicationResource"}))


# ---------------------------------------------------------------- the address and the key


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://comms.example.test", "https://comms.example.test"),
        ("https://comms.example.test/", "https://comms.example.test"),
        ("https://comms.example.test/api/v1/", "https://comms.example.test"),
        ("https://comms.example.test/prefix", "https://comms.example.test/prefix"),
        ("http://127.0.0.1:8000", "http://127.0.0.1:8000"),
        ("http://localhost:8000", "http://localhost:8000"),
        ("http://[::1]:8000", "http://[::1]:8000"),
    ],
)
def test_accepted_addresses(url: str, expected: str) -> None:
    assert check_base_url(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "http://comms.example.test",  # the key would cross the network in clear text
        "http://192.0.2.5:8000",
        "http://localhost.example.test",
        "http://app.localhost:8000",  # some resolvers send *.localhost to DNS
        "ftp://comms.example.test",
        "comms.example.test",
        "https://user:pass@comms.example.test",
        "https://comms.example.test/?x=1",
        "https://comms.example.test/#frag",
    ],
)
def test_refused_addresses(url: str) -> None:
    with pytest.raises(ValueError):
        check_base_url(url)


@pytest.mark.parametrize(
    "key",
    [
        "",
        "sk-live-123",
        "cb_has space",
        "cb_tab\there",
        "cb_nl\nx",
        "cb_\u00e9t\u00e9",
        "cb_" + "x" * 300,
    ],
)
def test_a_key_that_is_not_a_comms_credential_is_refused(key: str) -> None:
    with pytest.raises(ValueError, match="cb_"):
        CommsClient(key, base_url=BASE)


def test_the_key_and_address_come_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COMMS_API_KEY", KEY)
    monkeypatch.setenv("COMMS_API_URL", BASE)
    client = CommsClient()
    assert client.base_url == BASE
    monkeypatch.delenv("COMMS_API_KEY")
    with pytest.raises(ValueError, match="COMMS_API_KEY"):
        CommsClient()


def test_the_key_never_shows(api: FakeApi) -> None:
    client, _ = make_client(api)
    assert "s3cr3t" not in repr(client)
    assert "s3cr3t" not in repr(client._config)
    assert "s3cr3t" not in str(vars(client))


def test_every_request_carries_the_key_and_the_sdk_name() -> None:
    api = FakeApi(answer(200, sample({"$ref": "#/components/schemas/CredentialResource"})))
    client, _ = make_client(api)
    client.credential_get()
    assert api.last.headers["authorization"] == f"Bearer {KEY}"
    assert api.last.headers["user-agent"].startswith("apexai-comms-python/")
    assert api.last.headers["accept"] == "application/json"


def test_a_redirect_is_never_followed() -> None:
    api = FakeApi(answer(302, b"", {"Location": "https://elsewhere.example.test/steal"}))
    client, _ = make_client(api)
    with pytest.raises(Exception) as caught:
        client.credential_get()
    assert len(api.requests) == 1
    assert getattr(caught.value, "status", None) == 302


# ---------------------------------------------------------------- paths, queries, bodies


@pytest.mark.parametrize("bad", ["", ".", ".."])
def test_a_path_value_cannot_walk_to_another_route(bad: str) -> None:
    client, _ = make_client(FakeApi())
    with pytest.raises(ValueError):
        client.contacts_get(bad)


def test_path_values_are_escaped() -> None:
    api = FakeApi(answer(200, sample({"$ref": "#/components/schemas/ContactDetailResource"})))
    client, _ = make_client(api)
    client.contacts_get("a/../b?c#d")
    assert api.last.url.raw_path == b"/api/v1/contacts/a%2F..%2Fb%3Fc%23d"


_TOKEN = "v1.eyJpZCI6MX0.c2lnbmF0dXJl_-"


@pytest.mark.parametrize("given", [_TOKEN, f"/api/v1/media/{_TOKEN}"])
def test_a_media_item_is_fetched_by_its_token_or_its_url(flavour: str, given: str) -> None:
    api = FakeApi(answer(200, b"\x89PNG"))
    client, _ = make_caller(flavour, api)
    assert client.media_get(given) == b"\x89PNG"
    assert str(api.last.url) == f"{BASE}/api/v1/media/{_TOKEN}"


@pytest.mark.parametrize(
    "bad",
    [
        f"https://elsewhere.example.test/api/v1/media/{_TOKEN}",
        f"{BASE}/api/v1/media/{_TOKEN}",
        f"//elsewhere.example.test/api/v1/media/{_TOKEN}",
        f"/api/v1/contacts/{_TOKEN}",
        f"/api/v1/media/../contacts/{_TOKEN}",
        f"/api/v1/media/{_TOKEN}/more",
        f"/api/v1/media//api/v1/media/{_TOKEN}",
        f"/api/v1/media/{_TOKEN}?a=1",
        f"/api/v1/media/{_TOKEN}#a",
        f"/api/v1/media/%2e%2e%2f{_TOKEN}",
        f"/api/v1/media/..\\{_TOKEN}",
        f"/api/v1/media/{_TOKEN}\n",
        f"{_TOKEN}\r\nX-Other: 1",
        f" /api/v1/media/{_TOKEN}",
        f"{_TOKEN}\x00",
        "/api/v1/media/",
        "/api/v1/media/..",
        "..",
        "",
        None,
    ],
)
def test_any_other_media_address_is_refused_before_a_request(flavour: str, bad: str | None) -> None:
    api = FakeApi()
    client, _ = make_caller(flavour, api)
    with pytest.raises(ValueError) as caught:
        client.media_get(bad)
    assert api.requests == []
    assert _TOKEN not in str(caught.value), "a token opens the file: an error does not quote it"


def test_query_values_are_written_as_the_api_reads_them() -> None:
    from datetime import datetime

    page = {"items": [], "page": 1, "limit": 10, "has_more": False}
    api = FakeApi(answer(200, page), answer(200, {"items": [], "has_more": False}))
    client, _ = make_client(api)
    client.audit_events_list(start=datetime(2026, 12, 1, tzinfo=UTC), page=2, limit=10)
    assert dict(api.last.url.params) == {
        "start": "2026-12-01T00:00:00+00:00",
        "page": "2",
        "limit": "10",
    }
    client.conversations_list(status="open", limit=None)
    assert dict(api.last.url.params) == {"status": "open"}


def test_only_the_fields_the_caller_set_are_sent() -> None:
    api = FakeApi(answer(201, sample({"$ref": "#/components/schemas/ConversationReply"})))
    client, _ = make_client(api)
    client.conversations_reply(UUID, models.ConversationReplyRequest(provenance="ai", body="Hi"))
    assert api.json() == {"provenance": "ai", "body": "Hi"}


def test_a_dict_body_is_checked_before_it_is_sent() -> None:
    api = FakeApi()
    client, _ = make_client(api)
    with pytest.raises(ValidationError):
        client.conversations_reply(UUID, {"provenance": "ai", "bodyy": "typo"})
    with pytest.raises(ValidationError):
        client.conversations_reply(UUID, {"provenance": "robot"})
    assert api.requests == []


def test_a_new_message_body_is_chosen_by_its_channel() -> None:
    api = FakeApi(_sms_answer())
    client, _ = make_client(api)
    client.communications_create(SMS, confirmation=CONFIRMATION["confirmation_token"])
    assert api.json()["channel"] == "sms"
    with pytest.raises(ValidationError):
        client.communications_create({"channel": "fax", "to": "x", "body": "y"})


def test_a_required_body_cannot_be_left_out() -> None:
    client, _ = make_client(FakeApi())
    with pytest.raises(TypeError, match="body is required"):
        client.conversations_reply(UUID, None)  # type: ignore[arg-type]


def test_an_optional_body_can_be_left_out() -> None:
    api = FakeApi(answer(200, sample({"$ref": "#/components/schemas/AutonomyBrakeStatus"})))
    client, _ = make_client(api)
    client.autonomy_pause()
    assert api.last.content == b""


# ---------------------------------------------------------------- idempotency keys


def test_a_send_gets_an_idempotency_key_and_keeps_it_through_retries() -> None:
    api = FakeApi(
        answer(503, {"error": {"code": "temporarily_unavailable", "message": "m"}}),
        httpx.ConnectError("refused"),
        _sms_answer(),
    )
    client, _ = make_client(api)
    client.communications_create(SMS)
    keys = {r.headers["idempotency-key"] for r in api.requests}
    assert len(api.requests) == 3
    assert len(keys) == 1
    assert len(keys.pop()) == 32


def test_each_send_gets_its_own_key_unless_one_is_given() -> None:
    api = FakeApi(_sms_answer(), _sms_answer(), _sms_answer())
    client, _ = make_client(api)
    client.communications_create(SMS)
    client.communications_create(SMS)
    client.communications_create(SMS, idempotency_key="order-77")
    keys = [r.headers["idempotency-key"] for r in api.requests]
    assert keys[0] != keys[1]
    assert keys[2] == "order-77"


@pytest.mark.parametrize("key", ["", "has space", "new\nline"])
def test_an_unusable_idempotency_key_is_refused(key: str) -> None:
    client, _ = make_client(FakeApi())
    with pytest.raises(ValueError, match="idempotency_key"):
        client.communications_create(SMS, idempotency_key=key)


# ---------------------------------------------------------------- confirmation tokens


def test_a_confirmation_is_presented_as_its_token() -> None:
    api = FakeApi(_sms_answer(), _sms_answer(), _sms_answer())
    client, _ = make_client(api)
    confirmation = models.CommunicationConfirmation.model_validate(CONFIRMATION)
    client.communications_create(SMS, confirmation=confirmation)
    client.communications_create(SMS, confirmation=SecretStr("tok-456"))
    client.communications_create(SMS, confirmation="tok-789")
    assert [r.headers["confirmation-token"] for r in api.requests] == [
        "tok-123",
        "tok-456",
        "tok-789",
    ]


def test_a_confirmation_for_another_action_is_not_spent_on_this_one() -> None:
    api = FakeApi()
    client, _ = make_client(api)
    confirmation = models.CommunicationConfirmation.model_validate(CONFIRMATION)
    with pytest.raises(ValueError, match="issued for communications_create"):
        client.conversations_reply(
            UUID, {"provenance": "ai", "body": "x"}, confirmation=confirmation
        )
    assert api.requests == []


def test_a_pending_approval_is_not_a_token() -> None:
    client, _ = make_client(FakeApi())
    pending = models.PendingApproval.model_validate(
        sample({"$ref": "#/components/schemas/PendingApproval"})
    )
    with pytest.raises(TypeError, match="execute_when_approved"):
        client.communications_create(SMS, confirmation=pending)  # type: ignore[arg-type]


def test_an_empty_token_is_refused() -> None:
    client, _ = make_client(FakeApi())
    with pytest.raises(ValueError, match="empty"):
        client.communications_create(SMS, confirmation="")


def test_no_confirmation_header_unless_one_is_given() -> None:
    api = FakeApi(_sms_answer())
    client, _ = make_client(api)
    client.communications_create(SMS)
    assert "confirmation-token" not in api.last.headers
    assert json.loads(api.last.content) == SMS


def test_the_async_client_never_follows_a_redirect_either() -> None:
    from conftest import make_async_client, run

    from apexai_comms import ApiError

    api = FakeApi(answer(302, b"", {"Location": "https://elsewhere.example.test/steal"}))
    client, _ = make_async_client(api)
    with pytest.raises(ApiError):
        run(client.credential_get())
    assert len(api.requests) == 1


# ---------------------------------------------------------------- secrets in tracebacks


def _with_locals(exc: BaseException) -> str:
    """The SDK's frames' locals, as an error reporter that records them would keep them, for the
    error and everything chained to it."""
    import traceback

    package = Path(apexai_comms.__file__).resolve().parent
    shown: list[str] = []
    found: traceback.TracebackException | None = traceback.TracebackException.from_exception(
        exc, capture_locals=True
    )
    while found is not None:
        for frame in found.stack:
            # The package's own files only: a checkout's directory may be named after it too.
            if Path(frame.filename).resolve().is_relative_to(package):
                shown.append(f"{frame.name}: {frame.locals}")
        shown.extend(found.format_exception_only())
        found = found.__cause__ or found.__context__
    assert any("_call" in line for line in shown), shown  # the SDK's frames are there
    return "\n".join(shown)


def test_a_failed_call_keeps_no_key_in_its_frames() -> None:
    api = FakeApi(answer(404, {"error": {"code": "resource_not_found", "message": "Not found."}}))
    client, _ = make_client(api)
    with pytest.raises(Exception) as caught:
        client.contacts_get(UUID)
    shown = _with_locals(caught.value)
    assert KEY not in shown and KEY.split("_", 2)[2] not in shown


def test_a_lost_send_keeps_no_key_or_token_in_its_frames() -> None:
    api = FakeApi(*(httpx.ReadTimeout("slow") for _ in range(3)))
    client, _ = make_client(api)
    with pytest.raises(Exception) as caught:
        client.communications_create(SMS, confirmation="tok-PLAIN-777")
    shown = _with_locals(caught.value)
    assert "tok-PLAIN-777" not in shown
    assert KEY not in shown


def test_an_unreadable_answer_keeps_no_secret_in_its_error() -> None:
    created = sample({"$ref": "#/components/schemas/WebhookEndpointCreated"})
    created["secret"] = "whsec_TOPSECRET"
    created["url"] = "https://hooks.example.test/in?token=QUERYSECRET"
    del created["endpoint"]  # an answer this SDK cannot read
    api = FakeApi(answer(201, created))
    client, _ = make_client(api)
    request = sample({"$ref": "#/components/schemas/WebhookEndpointCreateRequest"})
    with pytest.raises(errors.ResponseValidationError) as caught:
        client.webhook_endpoints_create(request)
    shown = _with_locals(caught.value) + str(caught.value.raw) + str(caught.value.problems)
    for secret in ("whsec_TOPSECRET", "QUERYSECRET"):
        assert secret not in shown
    assert caught.value.problems and caught.value.problems[0]["loc"]
    assert caught.value.__cause__ is None and caught.value.__context__ is None


# ---------------------------------------------------------------- loopback, headers, tokens


def test_plain_http_to_this_machine_never_goes_through_an_environment_proxy() -> None:
    local = CommsClient(KEY, base_url="http://127.0.0.1:8000")
    remote = CommsClient(KEY, base_url=BASE)
    assert local._http.trust_env is False
    assert remote._http.trust_env is True
    local.close()
    remote.close()


@pytest.mark.parametrize("key", ["caf\u00e9-1", "k" * 256, "a b", ""])
def test_an_idempotency_key_the_service_cannot_read_is_refused(key: str) -> None:
    api = FakeApi()
    client, _ = make_client(api)
    with pytest.raises(ValueError, match="idempotency_key"):
        client.communications_create(SMS, idempotency_key=key)
    assert api.requests == []


@pytest.mark.parametrize("token", ["t\u00f6k", "t" * 256])
def test_a_token_the_service_cannot_read_is_refused_before_it_is_sent(token: str) -> None:
    api = FakeApi()
    client, _ = make_client(api)
    with pytest.raises(ValueError, match="confirmation token"):
        client.communications_create(SMS, confirmation=token)
    assert api.requests == []


def test_a_reply_token_issued_for_another_conversation_is_not_spent() -> None:
    issued = sample({"$ref": "#/components/schemas/ConversationReplyConfirmation"})
    issued["preview"]["conversation_id"] = "00000000-0000-4000-8000-000000000099"
    confirmation = models.ConversationReplyConfirmation.model_validate(issued)
    api = FakeApi()
    client, _ = make_client(api)
    reply = {"provenance": "ai", "body": "Hi", "expected_version": 1}
    with pytest.raises(ValueError, match="another conversation"):
        client.conversations_reply(UUID, reply, confirmation=confirmation)
    assert api.requests == []


def test_a_field_misspelt_inside_a_shared_schema_is_refused_before_sending() -> None:
    """Business hours' windows are in answers and requests; a request carries the strict copy."""
    api = FakeApi()
    client, _ = make_client(api)
    settings = sample({"$ref": "#/components/schemas/SupportSettingsUpdateRequest"}, full=True)
    window = sample({"$ref": "#/components/schemas/BusinessHoursWindowResource"})
    window["clsoes"] = "18:00"  # every required field is there; this one is misspelt
    settings["business_hours"] = [window]
    with pytest.raises(ValidationError, match="clsoes"):
        client.support_settings_update(settings)
    item = sample({"$ref": "#/components/schemas/ConversationBulkResolveItem"})
    item["expected_versoin"] = 3
    with pytest.raises(ValidationError, match="expected_versoin"):
        client.conversations_bulk_resolve({"items": [item]})
    assert api.requests == []
