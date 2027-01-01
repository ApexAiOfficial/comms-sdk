"""This SDK with an older or a newer server: an answer field not sent is unknown, never no."""

from __future__ import annotations

import json
from typing import Any

import pytest
from conftest import CONTRACT, SCHEMAS, UUID, FakeApi, answer, make_caller
from strict_server import StrictServer, call, example, model

from apexai_comms import models
from tools.generate import read_additions
from tools.sync_contract import added_answer_fields

ADDITIONS = read_additions()
ADDED = [name.split(".") for name in ADDITIONS]


@pytest.mark.parametrize("schema,field", ADDED, ids=list(ADDITIONS))
def test_a_field_an_older_server_does_not_send_is_none_not_false(schema: str, field: str) -> None:
    answered = model(schema)
    assert answered.pop(field) is False
    read = getattr(models, schema).model_validate(answered)
    assert getattr(read, field) is None
    assert field not in read.model_fields_set
    for said in (True, False):
        told = getattr(models, schema).model_validate({**answered, field: said})
        assert getattr(told, field) is said


def test_every_field_added_since_the_first_release_is_known() -> None:
    assert ADDITIONS == {
        "ContactTelegramResource.opted_out": "1.12.0",
        "ConversationMessageResource.fetched_late": "1.15.0",
        "EmailFactsResource.may_be_automatic": "1.13.0",
        "SupportSettingsResource.notify_waiting": "1.14.0",
        "SupportSettingsResource.notify_wrote_again": "1.14.0",
    }


def test_an_older_servers_answers_are_read_whole(flavour: str) -> None:
    """Through the client, as a server of contract 1.11.0 answers."""
    facts = model("EmailFactsResource")
    del facts["may_be_automatic"]
    message = model("ConversationMessageResource", email=facts)
    del message["fetched_late"]
    conversation = example("conversations_get", messages=[message])
    telegram = model("ContactTelegramResource")
    del telegram["opted_out"]
    contact = example("contacts_get", telegram_business=telegram)
    settings = example("support_settings_get")
    del settings["notify_waiting"], settings["notify_wrote_again"]
    api = FakeApi(answer(body=conversation), answer(body=contact), answer(body=settings))
    client, _ = make_caller(flavour, api)
    read = client.conversations_get(UUID).messages[0]
    assert read.fetched_late is None
    assert read.email.may_be_automatic is None
    assert client.contacts_get(UUID).telegram_business.opted_out is None
    told = client.support_settings_get()
    assert told.notify_waiting is None and told.notify_wrote_again is None


def test_a_deprecated_field_may_stop_coming() -> None:
    retiring = [
        (name, field)
        for name, schema in SCHEMAS.items()
        for field, sub in schema.get("properties", {}).items()
        if sub.get("deprecated")
    ]
    assert ("CommunicationResource", "credits_consumed") in retiring
    for name, field in retiring:
        answered = model(name)
        del answered[field]
        assert getattr(getattr(models, name).model_validate(answered), field) is None


@pytest.mark.parametrize("field", ["notify_waiting", "notify_wrote_again"])
def test_the_new_settings_are_sent_when_given_and_only_then(
    server: StrictServer, flavour: str, field: str
) -> None:
    typed = models.SupportSettingsUpdateRequest(**{field: True})
    call(server, flavour, "support_settings_update", typed)
    call(server, flavour, "support_settings_update", {field: False})
    call(server, flavour, "support_settings_update", models.SupportSettingsUpdateRequest())
    sent = [c.body for c in server.called("support_settings_update")]
    assert sent == [{field: True}, {field: False}, {}]
    assert server.violations == []


def _contract(version: str, **properties: Any) -> dict[str, Any]:
    changed: dict[str, Any] = json.loads(json.dumps(CONTRACT))
    changed["info"]["version"] = version
    changed["components"]["schemas"]["EmailFactsResource"]["properties"].update(properties)
    return changed


def test_the_sync_tool_records_each_answer_field_a_contract_adds() -> None:
    newer = _contract("1.99.0", is_bulk={"type": "boolean"})
    recorded = {"EmailFactsResource.may_be_automatic": "1.13.0", "Gone.field": "1.12.0"}
    assert added_answer_fields(CONTRACT, newer, recorded) == {
        "EmailFactsResource.is_bulk": "1.99.0",
        "EmailFactsResource.may_be_automatic": "1.13.0",
    }
    # A request's new field needs no record: an older server never has to answer it.
    asks = _contract("1.99.0")
    request = asks["components"]["schemas"]["SupportSettingsUpdateRequest"]
    request["properties"]["new"] = {"type": "boolean"}
    assert added_answer_fields(CONTRACT, asks, {}) == {}
