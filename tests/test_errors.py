"""Errors: one class per code, the fields the API sends, and answers that are not the API's."""

from __future__ import annotations

import httpx
import pytest
from conftest import CONTRACT, FakeApi, answer, api_error, make_client

from apexai_comms import errors
from apexai_comms.errors import ERROR_CLASSES, ApiError, error_from_response

STATUS = {
    "authentication_failed": 401,
    "insufficient_scope": 403,
    "resource_not_found": 404,
    "validation_error": 422,
    "rate_limited": 429,
    "plan_limit_reached": 402,
    "machine_writes_paused": 423,
    "approval_pending": 409,
    "internal_error": 500,
}


@pytest.mark.parametrize("code", CONTRACT["components"]["schemas"]["ApiErrorCode"]["enum"])
def test_every_code_raises_its_class(code: str) -> None:
    api = FakeApi(api_error(STATUS.get(code, 409), code))
    client, _ = make_client(api, max_retries=0)
    with pytest.raises(ApiError) as caught:
        client.credential_get()
    assert type(caught.value) is ERROR_CLASSES[code]
    assert caught.value.code == code
    assert caught.value.operation == "credential_get"


def test_the_fields_the_api_sends_are_kept() -> None:
    api = FakeApi(
        api_error(
            428,
            "confirmation_required",
            detail="safe detail",
            help_path="/help/api-errors#confirmation_required",
            reason="no_grant",
        ),
        api_error(402, "plan_limit_reached", limit=100, used=100),
    )
    client, _ = make_client(api, max_retries=0)
    with pytest.raises(errors.ConfirmationRequiredError) as needed:
        client.credential_get()
    assert needed.value.reason == "no_grant"
    assert needed.value.detail == "safe detail"
    assert needed.value.help_path == "/help/api-errors#confirmation_required"
    assert needed.value.status == 428
    assert str(needed.value) == "confirmation_required: confirmation_required (safe detail)"
    with pytest.raises(errors.PlanLimitReachedError) as limit:
        client.credential_get()
    assert (limit.value.limit, limit.value.used) == (100, 100)
    assert isinstance(limit.value, errors.PaymentRequiredError)


def test_a_code_this_sdk_does_not_know_is_still_an_api_error() -> None:
    response = httpx.Response(409, json={"error": {"code": "brand_new_code", "message": "m"}})
    error = error_from_response(response, operation="op", retry_after=None)
    assert type(error) is errors.ConflictError
    assert error.code == "brand_new_code"
    response = httpx.Response(418, json={"error": {"code": "teapot", "message": "m"}})
    assert type(error_from_response(response, operation="op", retry_after=None)) is ApiError


@pytest.mark.parametrize(
    "status,body,expected",
    [
        (502, b"<html>Bad Gateway</html>", errors.ProviderError),
        (504, b"gateway timeout", errors.InternalServerError),
        (404, b"", errors.NotFoundError),
        (400, b'{"error": "flat"}', ApiError),
    ],
)
def test_an_answer_that_is_not_the_apis_error_shape(
    status: int, body: bytes, expected: type[ApiError]
) -> None:
    error = error_from_response(httpx.Response(status, content=body), operation="op", retry_after=2)
    assert type(error) is expected
    assert error.code is None
    assert error.retry_after == 2
    assert "op" in str(error)


def test_wrongly_typed_fields_are_ignored_not_trusted() -> None:
    body = {"error": {"code": "plan_limit_reached", "message": 5, "limit": "9", "used": True}}
    error = error_from_response(httpx.Response(402, json=body), operation="op", retry_after=None)
    assert error.message == "plan_limit_reached"
    assert error.limit is None and error.used is None


def test_an_answer_that_does_not_match_the_contract() -> None:
    api = FakeApi(answer(200, {"unexpected": True}), answer(200, b"not json"))
    client, _ = make_client(api)
    with pytest.raises(errors.ResponseValidationError) as caught:
        client.credential_get()
    assert caught.value.raw == {"unexpected": True}
    assert "unexpected" not in str(caught.value)
    with pytest.raises(errors.ResponseValidationError, match="not JSON"):
        client.credential_get()


def test_every_error_is_a_comms_error() -> None:
    for cls in {*ERROR_CLASSES.values(), errors.NetworkError, errors.ResponseValidationError}:
        assert issubclass(cls, errors.CommsError)
