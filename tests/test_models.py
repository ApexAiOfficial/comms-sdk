"""Models: lenient about what a newer server adds, strict about what the caller sends."""

from __future__ import annotations

from typing import Literal, get_args, get_origin

import pytest
from conftest import sample
from pydantic import ValidationError

from apexai_comms import models


def test_an_answer_with_a_field_this_sdk_does_not_know_still_parses() -> None:
    data = sample({"$ref": "#/components/schemas/ApprovalResource"})
    data["field_added_later"] = {"x": 1}
    approval = models.ApprovalResource.model_validate(data)
    assert approval.model_extra == {"field_added_later": {"x": 1}}


def test_an_answer_with_an_enum_value_this_sdk_does_not_know_still_parses() -> None:
    data = sample({"$ref": "#/components/schemas/ApprovalResource"})
    data["status"] = "status_added_later"
    assert models.ApprovalResource.model_validate(data).status == "status_added_later"


@pytest.mark.parametrize("model", [models.ConversationResource, models.ConversationReplyPreview])
def test_a_conversation_is_typed_on_email_and_voice_too(model: type[models.ResponseModel]) -> None:
    """Contract 1.8.0: a conversation from inbound email or a voicemail names its channel."""

    annotation = model.model_fields["channel"].annotation
    literal = next(arg for arg in get_args(annotation) if get_origin(arg) is Literal)
    assert set(get_args(literal)) == {"sms", "whatsapp", "telegram_business", "email", "voice"}
    data = sample({"$ref": f"#/components/schemas/{model.__name__}"})
    data["channel"] = "email"
    assert model.model_validate(data).channel == "email"


def test_a_request_refuses_an_unknown_field_and_an_unknown_value() -> None:
    with pytest.raises(ValidationError):
        models.ConversationReplyRequest(provenance="ai", bodyy="x")  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        models.ConversationReplyRequest(provenance="robot")  # type: ignore[arg-type]


def test_a_request_sends_only_what_was_set_including_an_explicit_null() -> None:
    request = models.ConversationReplyRequest(provenance="human", template_id=None)
    assert request.model_dump(mode="json", exclude_unset=True) == {
        "provenance": "human",
        "template_id": None,
    }


def test_dates_are_read_as_datetimes() -> None:
    approval = models.ApprovalResource.model_validate(
        sample({"$ref": "#/components/schemas/ApprovalResource"})
    )
    assert approval.created_at.year == 2026
    assert approval.created_at.tzinfo is not None
