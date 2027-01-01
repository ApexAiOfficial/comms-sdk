"""The SDK against its recorded contract: every operation, every schema, every error code."""

from __future__ import annotations

import inspect
import json
import re
from datetime import UTC, datetime
from typing import Any, Literal, get_args, get_origin

import pytest
from conftest import (
    BASE,
    CONTRACT,
    CONTRACT_PATH,
    ROOT,
    SCHEMAS,
    UUID,
    FakeApi,
    answer,
    make_async_client,
    make_client,
    operations,
    run,
    sample,
)
from pydantic import BaseModel, SecretStr

import apexai_comms
from apexai_comms import AsyncCommsClient, CommsClient, models
from apexai_comms._operations import CONTRACT_SHA256, CONTRACT_VERSION, ERROR_CODES, OPERATIONS
from apexai_comms.errors import ERROR_CLASSES
from tools.generate import canonical_sha256, read_additions, render

MANIFEST = json.loads((ROOT / "contracts" / "MANIFEST.json").read_text(encoding="utf-8"))
OPS = operations()


def test_the_recorded_contract_is_the_one_the_manifest_pins() -> None:
    assert canonical_sha256(CONTRACT) == MANIFEST["sha256"] == CONTRACT_SHA256
    assert CONTRACT["info"]["version"] == MANIFEST["version"] == CONTRACT_VERSION
    assert apexai_comms.CONTRACT_VERSION == CONTRACT_VERSION


def test_the_generated_code_is_what_the_contract_gives() -> None:
    package = ROOT / "src" / "apexai_comms"
    for name, source in render(CONTRACT, read_additions()).items():
        assert (package / name).read_text(encoding="utf-8") == source, (
            f"{name} is stale: run python tools/generate.py"
        )


def test_every_operation_has_a_method_on_both_clients() -> None:
    assert sorted(OPERATIONS) == sorted(op["operationId"] for _, _, op in OPS)
    for method, path, op in OPS:
        op_id = op["operationId"]
        sync = getattr(CommsClient, op_id)
        asynchronous = getattr(AsyncCommsClient, op_id)
        assert inspect.iscoroutinefunction(asynchronous), op_id
        assert not inspect.iscoroutinefunction(sync), op_id
        params = inspect.signature(sync).parameters
        for name in re.findall(r"\{(\w+)\}", path):
            assert params[name].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD, (op_id, name)
        for p in op.get("parameters", []):
            if p["in"] == "query":
                assert params[p["name"]].kind is inspect.Parameter.KEYWORD_ONLY, (op_id, p["name"])
        assert OPERATIONS[op_id].method == method
        assert OPERATIONS[op_id].path == path
        assert inspect.signature(asynchronous).parameters.keys() == params.keys(), op_id


def test_a_query_parameter_that_names_its_values_is_typed_with_exactly_those() -> None:
    """Contract 1.10.0: the list filters name the values they accept, so a misspelt filter is a
    type error in the caller's code rather than a 422 from the server."""

    typed = set()
    for _, _, op in OPS:
        op_id = op["operationId"]
        for p in op.get("parameters", []):
            schema = p["schema"]
            enums = [part["enum"] for part in schema.get("anyOf", [schema]) if "enum" in part]
            if p["in"] != "query" or not enums:
                continue
            for client in (CommsClient, AsyncCommsClient):
                for name in (op_id, f"iter_{op_id}"):
                    if not hasattr(client, name):
                        continue
                    signature = inspect.signature(getattr(client, name), eval_str=True)
                    annotation = signature.parameters[p["name"]].annotation
                    [literal] = [a for a in get_args(annotation) if get_origin(a) is Literal]
                    # Compared as sets: typing caches equal Literals (their order aside) as one.
                    assert set(get_args(literal)) == set(enums[0]), (name, p["name"])
                    assert set(get_args(annotation)) == {literal, type(None)}, (name, p["name"])
            typed.add((op_id, p["name"]))
    assert {
        ("communications_list", "channel"),
        ("communications_list", "status"),
        ("conversations_list", "status"),
        ("conversations_list", "channel"),
        ("conversations_list", "handoff"),
        ("conversations_list", "queue"),
        ("confirmations_list", "status"),
        ("senders_list", "channel"),
    } <= typed


def test_every_schema_has_a_model() -> None:
    for name, schema in SCHEMAS.items():
        model = getattr(models, name)
        if schema.get("type") == "object":
            assert issubclass(model, BaseModel), name
            assert {f.alias or n for n, f in model.model_fields.items()} == set(
                schema.get("properties", {})
            ), name


def test_every_error_code_has_its_own_class() -> None:
    assert set(ERROR_CODES) == set(SCHEMAS["ApiErrorCode"]["enum"])
    assert set(ERROR_CLASSES) == set(ERROR_CODES)


def test_secrets_in_answers_are_secret_strings() -> None:
    secret_fields = {
        (name, prop)
        for name, schema in SCHEMAS.items()
        for prop in schema.get("properties", {})
        if prop in ("confirmation_token", "secret")
    }
    assert secret_fields == {
        ("CommunicationConfirmation", "confirmation_token"),
        ("ConversationReplyConfirmation", "confirmation_token"),
        ("WebhookEndpointCreated", "secret"),
        ("WebhookSecretRotated", "secret"),
    }
    # A new endpoint's full URL, query included, is shown once: a secret too.
    secret_fields.add(("WebhookEndpointCreated", "url"))
    for name, prop in secret_fields:
        data = sample(SCHEMAS[name])
        data[prop] = "tok-SECRET-123"
        value = getattr(models, name).model_validate(data)
        assert isinstance(getattr(value, prop), SecretStr)
        assert getattr(value, prop).get_secret_value() == "tok-SECRET-123"
        for shown in (repr(value), str(value), value.model_dump_json()):
            assert "tok-SECRET-123" not in shown, name


def test_resending_is_allowed_only_where_it_cannot_act_twice() -> None:
    safe = {op_id for op_id, op in OPERATIONS.items() if op.retry_safe}
    reads = {op["operationId"] for method, _, op in OPS if method == "GET"}
    assert safe == reads | {"communications_create", "conversations_reply", "confirmations_execute"}
    keyed = {op_id for op_id, op in OPERATIONS.items() if op.idempotency_key}
    assert keyed == {"communications_create", "conversations_reply"}
    confirmed = {op_id for op_id, op in OPERATIONS.items() if op.confirmation_token}
    assert confirmed == {"communications_create", "conversations_reply"}


def test_pagination_is_known_for_every_list_that_pages() -> None:
    paged = {op_id: op.pagination for op_id, op in OPERATIONS.items() if op.pagination}
    assert paged == {
        "audit_events_list": "page",
        "communications_list": "cursor",
        "contacts_list": "page",
        "conversations_list": "cursor",
        "templates_list": "page",
        "webhook_deliveries_list": "keyset",
    }
    assert OPERATIONS["webhook_deliveries_list"].keyset == ("created_at", "delivery_id")
    for op_id in paged:
        assert hasattr(CommsClient, f"iter_{op_id}")
        assert hasattr(AsyncCommsClient, f"iter_{op_id}")


def _call_args(path: str, op: dict[str, Any]) -> tuple[list[Any], dict[str, Any]]:
    args: list[Any] = [UUID for _ in re.findall(r"\{(\w+)\}", path)]
    body = op.get("requestBody", {}).get("content", {}).get("application/json", {}).get("schema")
    if body is not None and op["requestBody"].get("required"):
        args.append(sample(body))
    return args, {}


def _success(op: dict[str, Any]) -> tuple[int, Any]:
    (status,) = [int(c) for c in op["responses"] if c.startswith("2")]
    content = op["responses"][str(status)].get("content", {}).get("application/json")
    if not content:
        return status, b"\x89media"
    return status, sample(content["schema"])


@pytest.mark.parametrize("method,path,op", OPS, ids=[op["operationId"] for _, _, op in OPS])
def test_every_operation_round_trips_against_its_recorded_shapes(
    method: str, path: str, op: dict[str, Any]
) -> None:
    status, body = _success(op)
    api = FakeApi(answer(status, body))
    client, _ = make_client(api)
    args, kwargs = _call_args(path, op)
    result = getattr(client, op["operationId"])(*args, **kwargs)
    sent = api.last
    assert sent.method == method
    assert sent.url.path == path.format(**{n: UUID for n in re.findall(r"\{(\w+)\}", path)})
    assert str(sent.url).startswith(BASE + "/api/v1/")
    assert sent.headers["authorization"].startswith("Bearer cb_")
    if isinstance(body, bytes):
        assert result == body
    else:
        assert isinstance(result, BaseModel)
        assert result.model_dump(mode="json", exclude_unset=True).keys() >= body.keys()


@pytest.mark.parametrize("method,path,op", OPS, ids=[op["operationId"] for _, _, op in OPS])
def test_the_async_client_sends_the_same_requests(
    method: str, path: str, op: dict[str, Any]
) -> None:
    status, body = _success(op)
    sync_api, async_api = FakeApi(answer(status, body)), FakeApi(answer(status, body))
    sync_client, _ = make_client(sync_api)
    async_client, _ = make_async_client(async_api)
    args, kwargs = _call_args(path, op)
    sync_result = getattr(sync_client, op["operationId"])(*args, **kwargs)
    async_result = run(getattr(async_client, op["operationId"])(*args, **kwargs))
    a, b = sync_api.last, async_api.last
    assert (a.method, str(a.url), a.content) == (b.method, str(b.url), b.content)
    keyed = op["operationId"] in ("communications_create", "conversations_reply")
    assert ("idempotency-key" in a.headers) is keyed
    assert ("idempotency-key" in b.headers) is keyed
    assert type(async_result) is type(sync_result)
    assert async_result == sync_result


_QUERY_WHEN = datetime(2026, 12, 1, 12, 30, tzinfo=UTC)


def _query_sample(schema: dict[str, Any]) -> tuple[Any, str]:
    """A value for a query parameter, and the text the API reads for it."""
    (part, *_) = [s for s in schema.get("anyOf", [schema]) if s.get("type") != "null"]
    if "enum" in part:
        return part["enum"][-1], part["enum"][-1]
    kind, fmt = part.get("type"), part.get("format")
    if kind == "boolean":
        return True, "true"
    if kind == "integer":
        number = int(part.get("maximum", part.get("minimum", 7)))
        return number, str(number)
    if fmt == "uuid":
        return UUID, UUID
    if fmt == "date-time":
        return _QUERY_WHEN, "2026-12-01T12:30:00+00:00"
    if fmt == "date":
        return _QUERY_WHEN.date(), "2026-12-01"
    assert kind == "string", schema
    return "text-value", "text-value"


QUERIED = [o for o in OPS if any(p["in"] == "query" for p in o[2].get("parameters", []))]


@pytest.mark.parametrize("method,path,op", QUERIED, ids=[op["operationId"] for _, _, op in QUERIED])
def test_every_query_parameter_reaches_the_api_under_its_contract_name(
    method: str, path: str, op: dict[str, Any]
) -> None:
    """Each query parameter the contract names, set on the method, is sent under that name and
    written as the API reads it; a parameter left unset is not sent at all."""
    query = [p for p in op["parameters"] if p["in"] == "query"]
    kwargs: dict[str, Any] = {}
    expected: dict[str, str] = {}
    for p in query:
        kwargs[p["name"]], expected[p["name"]] = _query_sample(p["schema"])
    args, _ = _call_args(path, op)
    status, body = _success(op)
    sync_api = FakeApi(answer(status, body), answer(status, body))
    async_api = FakeApi(answer(status, body))
    client, _ = make_client(sync_api)
    async_client, _ = make_async_client(async_api)
    getattr(client, op["operationId"])(*args, **kwargs)
    assert dict(sync_api.last.url.params) == expected
    run(getattr(async_client, op["operationId"])(*args, **kwargs))
    assert dict(async_api.last.url.params) == expected
    getattr(client, op["operationId"])(*args)
    assert dict(sync_api.last.url.params) == {}


@pytest.mark.parametrize("method,path,op", QUERIED, ids=[op["operationId"] for _, _, op in QUERIED])
def test_every_query_parameter_is_documented_with_its_bounds(
    method: str, path: str, op: dict[str, Any]
) -> None:
    """A method's docstring names each query parameter with the range and default the contract
    gives it, so the bounds the server enforces are visible where the call is written."""
    for client in (CommsClient, AsyncCommsClient):
        doc = inspect.getdoc(getattr(client, op["operationId"])) or ""
        lines = {
            line.split(":", 1)[0].strip(): line.split(":", 1)[1]
            for line in doc.splitlines()
            if line.startswith("    ") and ":" in line
        }
        for p in op["parameters"]:
            if p["in"] != "query":
                continue
            assert p["name"] in lines, (client.__name__, op["operationId"], p["name"])
            schema = p["schema"]
            (part, *_) = [s for s in schema.get("anyOf", [schema]) if s.get("type") != "null"]
            if "minimum" in part and "maximum" in part:
                assert f"{part['minimum']} to {part['maximum']}." in lines[p["name"]]
            if "default" in schema:
                assert f"default: {json.dumps(schema['default'])}." in lines[p["name"]]


def test_answers_with_every_field_also_parse() -> None:
    for name, schema in SCHEMAS.items():
        if schema.get("type") == "object":
            getattr(models, name).model_validate(sample(schema, full=True))


def test_the_contract_file_is_byte_identical_to_its_canonical_form_rules() -> None:
    text = CONTRACT_PATH.read_text(encoding="utf-8")
    assert text.endswith("}\n") and not text.endswith("\n\n")
    assert json.loads(text) == CONTRACT


def test_a_received_emails_facts_parse_on_a_communication() -> None:
    """Contract 1.11.0: a received email's facts ride on the communication reads; any other
    communication has none (the field is absent from the answer)."""

    base = {
        "id": "8a5f6c3e-6f1e-4a59-9d55-2f0c1d9b6a10",
        "channel": "email",
        "direction": "inbound",
        "status": "DELIVERED",
        "destination": "s***@shop.example.test",
        "credits_consumed": 0,
        "created_at": "2026-12-03T05:00:00Z",
    }
    email = {
        "subject": "Where is my order?",
        "recipient_kind": "INBOX",
        "sender_check": "VERIFIED",
        "mail_class": "PERSON",
        "body_marker": None,
        "other_sender": False,
        "attachment_count": 1,
        "attachment_types": ["application/pdf"],
    }
    received = models.CommunicationResource.model_validate({**base, "email": email})
    assert received.email is not None
    assert received.email.mail_class == "PERSON"
    assert received.email.attachment_types == ["application/pdf"]
    assert models.CommunicationResource.model_validate(base).email is None
