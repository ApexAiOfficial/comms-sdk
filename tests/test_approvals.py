"""Confirmations and approvals: an agent's action waits for a person, and only then runs.

The waiting tests run on both clients (``flavour``).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import threading
import time
from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx
import pytest
from conftest import (
    BASE,
    FLAVOURS,
    KEY,
    UUID,
    Caller,
    FakeApi,
    answer,
    api_error,
    make_caller,
    run,
    sample,
)

from apexai_comms import AsyncCommsClient, CommsClient, _following, errors, models
from apexai_comms._base import Until

REPLY = {"provenance": "ai", "body": "We have restocked it.", "expected_version": 4}


@pytest.fixture(params=FLAVOURS)
def flavour(request: pytest.FixtureRequest) -> str:
    return str(request.param)


def _pending() -> dict[str, Any]:
    pending = sample({"$ref": "#/components/schemas/PendingApproval"})
    pending["approval"]["confirmation_id"] = UUID
    pending["approval"]["approval_url"] = "/console/approvals/1"
    return pending


def _execution() -> dict[str, Any]:
    execution = sample({"$ref": "#/components/schemas/ConfirmationExecution"})
    execution["confirmation_id"] = UUID
    return execution


def _approval(outcome: str | None, status: str = "executed") -> dict[str, Any]:
    approval = sample({"$ref": "#/components/schemas/ApprovalResource"})
    approval.update(confirmation_id=UUID, status=status, outcome=outcome)
    return approval


def _with_clock(caller: Caller) -> tuple[list[float], list[float]]:
    """A clock the sleeps move forward: (sleeps, now)."""
    sleeps: list[float] = []
    now = [0.0]
    client = caller.client
    client._clock = lambda: now[0]

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    async def async_sleep(seconds: float) -> None:
        sleep(seconds)

    client._sleep = async_sleep if caller.is_async else sleep
    return sleeps, now


def test_an_agents_reply_waits_for_a_person_then_runs_once(flavour: str) -> None:
    api = FakeApi(
        api_error(428, "confirmation_required", reason="no_grant"),
        answer(201, _pending()),
        api_error(409, "approval_pending", retry_after="5"),
        api_error(409, "approval_pending", retry_after="5"),
        answer(200, _execution()),
    )
    client, sleeps = make_caller(flavour, api)
    with pytest.raises(errors.ConfirmationRequiredError) as needed:
        client.conversations_reply(UUID, REPLY)
    assert needed.value.reason == "no_grant"
    prepared = client.conversations_reply_prepare(UUID, REPLY)
    assert isinstance(prepared, models.PendingApproval)
    assert prepared.approval.approval_url == "/console/approvals/1"
    result = client.execute_when_approved(prepared)
    assert isinstance(result, models.ConfirmationExecution)
    assert sleeps == [5.0, 5.0]
    executes = [r for r in api.requests if r.url.path.endswith("/execute")]
    assert len(executes) == 3
    assert all(r.url.path == f"/api/v1/confirmations/{UUID}/execute" for r in executes)
    assert all(r.content == b"" for r in executes)


@pytest.mark.parametrize(
    "code,cls",
    [
        ("approval_declined", errors.ApprovalDeclinedError),
        ("approval_stale", errors.ApprovalStaleError),
    ],
)
def test_a_final_answer_ends_the_wait(flavour: str, code: str, cls: type[errors.ApiError]) -> None:
    api = FakeApi(api_error(409, "approval_pending", retry_after="1"), api_error(403, code))
    client, sleeps = make_caller(flavour, api)
    with pytest.raises(cls):
        client.execute_when_approved(UUID)
    assert sleeps == [1.0]


def test_a_customer_who_wrote_before_the_approval_was_used_is_a_conflict(flavour: str) -> None:
    """Not ``ApprovalStaleError``: what a program catches after an approval has to name both."""
    api = FakeApi(api_error(409, "conversation_version_conflict"))
    client, sleeps = make_caller(flavour, api)
    with pytest.raises(errors.ConflictError) as caught:
        client.execute_when_approved(UUID)
    assert caught.value.code == "conversation_version_conflict"
    assert not isinstance(caught.value, errors.ApprovalStaleError)
    assert len(api.requests) == 1 and sleeps == []
    for documented in (CommsClient.execute_when_approved, errors.ApprovalStaleError):
        assert "conversation_version_conflict" in (documented.__doc__ or "")


@pytest.mark.parametrize("outcome,status", [(None, "expired"), ("refused", "executed")])
def test_an_invalid_confirmation_is_read_and_raised_as_it_is(
    flavour: str, outcome: str | None, status: str
) -> None:
    api = FakeApi(api_error(403, "confirmation_invalid"), answer(200, _approval(outcome, status)))
    client, _ = make_caller(flavour, api)
    with pytest.raises(errors.ConfirmationInvalidError):
        client.execute_when_approved(UUID)
    assert api.requests[1].url.path == f"/api/v1/confirmations/{UUID}"


def test_an_approval_that_an_earlier_call_used_says_that_the_action_ran(flavour: str) -> None:
    """The first call lost the answer and said "execute the same one again". Told only that the
    approval is invalid, the caller would prepare the action anew and send it twice."""
    unused = [answer(200, _approval(None, "approved"))] * 4
    invalid = api_error(403, "confirmation_invalid")
    api = FakeApi(_lost, *unused, invalid, answer(200, _approval("executed")))
    client, _ = make_caller(flavour, api, max_retries=0)
    with pytest.raises(errors.ApprovalOutcomeUnknownError, match="execute the same one again"):
        client.execute_when_approved(UUID)
    with pytest.raises(errors.ApprovalResultLostError, match="do not prepare it again") as caught:
        client.execute_when_approved(UUID)
    assert caught.value.approval.outcome == "executed"
    assert isinstance(caught.value.__cause__, errors.ConfirmationInvalidError)
    for documented in (CommsClient.execute_when_approved, errors.ConfirmationInvalidError):
        assert "ApprovalResultLostError" in (documented.__doc__ or "")


def test_an_execution_whose_outcome_is_unknown_says_so(flavour: str) -> None:
    """It failed after the approval was spent: it may have run, so preparing it again could
    send twice. The caller is told to check first."""
    api = FakeApi(api_error(403, "confirmation_invalid"), answer(200, _approval("unknown")))
    client, _ = make_caller(flavour, api)
    with pytest.raises(errors.ApprovalOutcomeUnknownError) as caught:
        client.execute_when_approved(UUID)
    assert caught.value.confirmation_id == UUID
    assert caught.value.approval.outcome == "unknown"
    assert isinstance(caught.value.__cause__, errors.ConfirmationInvalidError)


# ------------------------------------------------------- an execution that failed and may have run


def _lost(_request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("too late")


def _never_left(_request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("no route")


#: Failures after which the action may have run, and what each is without a look at the approval.
#: The service itself ended these two attempts ...
ENDED = [
    pytest.param(lambda: api_error(500, "internal_error"), errors.InternalServerError, id="500"),
    pytest.param(lambda: api_error(502, "provider_failure"), errors.ProviderError, id="502"),
]
#: ... and may still be at work on these.
OPEN = [
    pytest.param(lambda: answer(504, b"gateway timeout"), errors.InternalServerError, id="proxy"),
    pytest.param(lambda: answer(503, b"unavailable"), errors.ServiceUnavailableError, id="503"),
    pytest.param(lambda: api_error(500, "a_newer_code"), errors.InternalServerError, id="newer"),
    pytest.param(lambda: api_error(504, "rate_limited"), errors.RateLimitError, id="504"),
    pytest.param(lambda: api_error(409, "idempotency_conflict"), errors.ConflictError, id="409"),
    pytest.param(lambda: _lost, errors.NetworkError, id="lost"),
]
DOUBTFUL = [*ENDED, *OPEN]


def _asked(api: FakeApi) -> tuple[int, int]:
    """(executions, looks at the approval): there is no other request."""
    executed = [r for r in api.requests if r.url.path == f"/api/v1/confirmations/{UUID}/execute"]
    looked = [r for r in api.requests if r.url.path == f"/api/v1/confirmations/{UUID}"]
    assert len(executed) + len(looked) == len(api.requests)
    return len(executed), len(looked)


@pytest.mark.parametrize("failure,cls", DOUBTFUL)
def test_a_failure_that_may_have_run_is_an_unknown_outcome(
    flavour: str, failure: Any, cls: type[errors.CommsError]
) -> None:
    """The approval says so at the first answer already, and nothing is executed again."""
    api = FakeApi(failure(), answer(200, _approval("unknown")))
    client, sleeps = make_caller(flavour, api, max_retries=0)
    with pytest.raises(errors.ApprovalOutcomeUnknownError, match="was used and its") as caught:
        client.execute_when_approved(UUID)
    assert type(caught.value) is errors.ApprovalOutcomeUnknownError
    assert caught.value.approval.outcome == "unknown"
    assert type(caught.value.__cause__) is cls
    assert _asked(api) == (1, 1) and sleeps == []


@pytest.mark.parametrize("failure,cls", ENDED)
@pytest.mark.parametrize("status", ["pending", "approved"])
def test_an_approval_that_nothing_can_use_any_more_keeps_the_first_error(
    flavour: str, failure: Any, cls: type[errors.CommsError], status: str
) -> None:
    """Not used, and no attempt is left that could use it."""
    api = FakeApi(failure(), answer(200, _approval(None, status)))
    client, sleeps = make_caller(flavour, api, max_retries=0)
    with pytest.raises(errors.CommsError) as caught:
        client.execute_when_approved(UUID)
    assert type(caught.value) is cls
    assert _asked(api) == (1, 1) and sleeps == []


#: What an approval that was never used and never will be says, and the error that is.
NEVER_USED = [
    ("declined", errors.ApprovalDeclinedError, "approval_declined", "a person declined"),
    ("expired", errors.ConfirmationInvalidError, "confirmation_invalid", "expired before it was"),
]


@pytest.mark.parametrize("failure,first", DOUBTFUL)
@pytest.mark.parametrize("status,cls,code,text", NEVER_USED)
def test_an_approval_that_can_never_be_used_says_why(
    flavour: str,
    failure: Any,
    first: type[errors.CommsError],
    status: str,
    cls: type[errors.ApiError],
    code: str,
    text: str,
) -> None:
    """Not "the request may have reached the server": nothing ran, and nothing will."""
    api = FakeApi(failure(), answer(200, _approval(None, status)))
    client, sleeps = make_caller(flavour, api, max_retries=0)
    with pytest.raises(errors.ApiError, match=text) as caught:
        client.execute_when_approved(UUID)
    assert type(caught.value) is cls
    assert (caught.value.code, caught.value.status) == (code, 0)
    assert caught.value.approval.status == status, "the approval told it"
    assert type(caught.value.__cause__) is first
    assert _asked(api) == (1, 1) and sleeps == []


def test_an_answer_that_says_declined_keeps_its_own_error(flavour: str) -> None:
    declined = api_error(403, "approval_declined", detail="no")
    api = FakeApi(_lost, declined, answer(200, _approval(None, "declined")))
    client, _ = make_caller(flavour, api)
    with pytest.raises(errors.ApprovalDeclinedError) as caught:
        client.execute_when_approved(UUID)
    assert (caught.value.status, caught.value.detail) == (403, "no")
    assert caught.value.approval is None


@pytest.mark.parametrize("failure,cls", OPEN)
@pytest.mark.parametrize("status", ["pending", "approved"])
def test_an_attempt_without_an_answer_can_still_use_the_approval(
    flavour: str, failure: Any, cls: type[errors.CommsError], status: str
) -> None:
    """Not used yet is not "nothing will run": a caller who prepared it again could send twice."""
    api = FakeApi(failure(), *[answer(200, _approval(None, status))] * 4)
    client, sleeps = make_caller(flavour, api, max_retries=0)
    with pytest.raises(errors.ApprovalOutcomeUnknownError, match="can still run it") as caught:
        client.execute_when_approved(UUID)
    assert type(caught.value) is errors.ApprovalOutcomeUnknownError
    assert caught.value.approval.status == status and caught.value.lookup_error is None
    assert type(caught.value.__cause__) is cls
    assert _asked(api) == (1, 4) and sleeps == [5.0, 5.0, 5.0]


def _running(_request: httpx.Request) -> httpx.Response:
    return api_error(409, "idempotency_in_progress", retry_after="1")


@pytest.mark.parametrize("first", [_lost, _running])
@pytest.mark.parametrize(
    "said,cls",
    [
        (_approval(None, "approved"), errors.ApprovalOutcomeUnknownError),
        (_approval(None, "pending"), errors.ApprovalOutcomeUnknownError),
        (_approval("executed"), errors.ApprovalResultLostError),
        (_approval("refused") | {"outcome_code": "approval_stale"}, errors.ApprovalStaleError),
        (_approval(None, "declined"), errors.ApprovalDeclinedError),
        (_approval(None, "expired"), errors.ConfirmationInvalidError),
    ],
)
def test_a_refused_retry_does_not_settle_an_attempt_that_got_no_answer(
    flavour: str, first: Any, said: dict[str, Any], cls: type[errors.CommsError]
) -> None:
    """The retry ran nothing. The first attempt may hold its key, and finish later."""
    api = FakeApi(first, api_error(429, "rate_limited"), *[answer(200, said)] * 4)
    client, _ = make_caller(flavour, api, max_retries=1)
    with pytest.raises(errors.CommsError) as caught:
        client.execute_when_approved(UUID)
    assert type(caught.value) is cls
    failed = caught.value.__cause__
    assert isinstance(failed, errors.RateLimitError)
    assert isinstance(failed.earlier, (errors.NetworkError, errors.IdempotencyInProgressError))


@pytest.mark.parametrize("first", [_lost, _running])
@pytest.mark.parametrize(
    "status,cls",
    [
        ("pending", errors.ApprovalOutcomeUnknownError),
        ("approved", errors.ApprovalOutcomeUnknownError),
        ("declined", errors.ApprovalDeclinedError),  # no "still waits for a person"
        ("expired", errors.ConfirmationInvalidError),
    ],
)
def test_a_lost_attempt_is_not_forgotten_while_a_person_is_waited_for(
    flavour: str, first: Any, status: str, cls: type[errors.CommsError]
) -> None:
    """The first attempt's answer was lost. Its retry, and a later request, found nobody's decision:
    "nothing ran" would be a guess."""
    pending = api_error(409, "approval_pending", retry_after="30")
    api = FakeApi(first, pending, pending, answer(200, _approval(None, status)))
    client, _ = make_caller(flavour, api, max_retries=1)
    sleeps, now = _with_clock(client)
    with pytest.raises(errors.CommsError) as caught:
        client.execute_when_approved(UUID, timeout=20)
    assert type(caught.value) is cls
    assert isinstance(caught.value.__cause__, errors.ApprovalPendingError)
    assert _asked(api) == (3, 1) and now == [20.0] and len(sleeps) == 2


def test_an_attempt_that_never_left_does_not_hide_one_that_did(flavour: str) -> None:
    api = FakeApi(_never_left, _lost, *[answer(200, _approval(None, "approved"))] * 4)
    client, _ = make_caller(flavour, api, max_retries=1)
    with pytest.raises(errors.ApprovalOutcomeUnknownError):
        client.execute_when_approved(UUID)
    assert _asked(api) == (2, 4)


def test_a_lost_attempt_is_not_forgotten_by_what_comes_next(flavour: str) -> None:
    """Calls later, ``confirmation_invalid``: it was this call's own first attempt that used it."""
    pending = api_error(409, "approval_pending", retry_after="1")
    invalid = api_error(403, "confirmation_invalid")
    api = FakeApi(_lost, pending, invalid, answer(200, _approval("executed")))
    client, _ = make_caller(flavour, api, max_retries=1)
    with pytest.raises(errors.ApprovalResultLostError):
        client.execute_when_approved(UUID)
    assert _asked(api) == (3, 1)


def test_an_attempt_that_failed_for_good_leaves_the_wait_as_it_was(flavour: str) -> None:
    """Nobody has decided, and no attempt is under way: nothing ran, and that is certain."""
    api = FakeApi(api_error(409, "approval_pending"), answer(200, _approval(None, "pending")))
    client, _ = make_caller(flavour, api)
    with pytest.raises(errors.ApprovalTimeoutError):
        client.execute_when_approved(UUID, timeout=0)
    assert _asked(api) == (1, 0), "there is nothing to look up"


@pytest.mark.parametrize("failure,cls", DOUBTFUL)
def test_an_action_that_ran_without_its_result_says_that_it_ran(
    flavour: str, failure: Any, cls: type[errors.CommsError]
) -> None:
    """Used, and no outcome yet: it may still be running, so the approval is read again."""
    api = FakeApi(failure(), answer(200, _approval(None)), answer(200, _approval("executed")))
    client, sleeps = make_caller(flavour, api, max_retries=0)
    with pytest.raises(errors.ApprovalResultLostError, match="its action ran") as caught:
        client.execute_when_approved(UUID)
    assert isinstance(caught.value, errors.ApprovalOutcomeUnknownError), "0.2.0's code catches it"
    assert caught.value.confirmation_id == UUID
    assert caught.value.approval.outcome == "executed"
    assert type(caught.value.__cause__) is cls
    assert _asked(api) == (1, 2) and sleeps == [5.0]


def test_an_outcome_that_never_comes_is_unknown(flavour: str) -> None:
    api = FakeApi(api_error(500, "internal_error"), *[answer(200, _approval(None))] * 4)
    client, sleeps = make_caller(flavour, api)
    with pytest.raises(errors.ApprovalOutcomeUnknownError) as caught:
        client.execute_when_approved(UUID)
    assert type(caught.value) is errors.ApprovalOutcomeUnknownError
    assert caught.value.approval.outcome is None
    assert isinstance(caught.value.__cause__, errors.InternalServerError)
    assert _asked(api) == (1, 4) and sleeps == [5.0, 5.0, 5.0]


@pytest.mark.parametrize(
    "timeout,poll,waits", [(7.0, 5.0, [5.0, 2.0]), (0.0, 5.0, []), (600.0, 0.01, [1.0] * 3)]
)
def test_looking_for_the_outcome_keeps_to_the_time_given(
    flavour: str, timeout: float, poll: float, waits: list[float]
) -> None:
    reads = [answer(200, _approval(None))] * (len(waits) + 1)
    api = FakeApi(api_error(500, "internal_error"), *reads)
    client, _ = make_caller(flavour, api)
    sleeps, _now = _with_clock(client)
    with pytest.raises(errors.ApprovalOutcomeUnknownError):
        client.execute_when_approved(UUID, timeout=timeout, poll_interval=poll)
    assert sleeps == waits and api.replies == []


def test_a_refusal_whose_answer_was_lost_is_that_refusal(flavour: str) -> None:
    refused = _approval("refused") | {"outcome_code": "conversation_version_conflict"}
    api = FakeApi(_lost, answer(200, refused))
    client, _ = make_caller(flavour, api, max_retries=0)
    with pytest.raises(errors.ConflictError, match="was refused") as caught:
        client.execute_when_approved(UUID)
    assert caught.value.code == "conversation_version_conflict"
    assert caught.value.status == 0, "no answer carried it"
    assert caught.value.approval.outcome == "refused", "the approval told it"
    assert isinstance(caught.value.__cause__, errors.NetworkError)
    assert _asked(api) == (1, 1)


@pytest.mark.parametrize("code", ["a_newer_code", None])
def test_a_refusal_this_sdk_does_not_know_is_still_an_api_error(
    flavour: str, code: str | None
) -> None:
    api = FakeApi(_lost, answer(200, _approval("refused") | {"outcome_code": code}))
    client, _ = make_caller(flavour, api, max_retries=0)
    with pytest.raises(errors.ApiError) as caught:
        client.execute_when_approved(UUID)
    assert type(caught.value) is errors.ApiError and caught.value.code == code
    assert "HTTP 0" not in str(caught.value)


def test_a_refusal_without_a_code_is_not_taken_for_a_proxys_error(flavour: str) -> None:
    """Neither has a code. What the approval says is known; the proxy's 504 says nothing."""
    refused = _approval("refused") | {"outcome_code": None}
    api = FakeApi(answer(504, b"gateway timeout"), answer(200, refused))
    client, _ = make_caller(flavour, api, max_retries=0)
    with pytest.raises(errors.ApiError, match="was refused") as caught:
        client.execute_when_approved(UUID)
    assert caught.value.approval is not None


def test_a_provider_that_refused_keeps_its_own_error(flavour: str) -> None:
    refused = _approval("refused") | {"outcome_code": "provider_failure"}
    api = FakeApi(api_error(502, "provider_failure", detail="blocked"), answer(200, refused))
    client, _ = make_caller(flavour, api)
    with pytest.raises(errors.ProviderError) as caught:
        client.execute_when_approved(UUID)
    assert (caught.value.status, caught.value.detail) == (502, "blocked")
    assert caught.value.approval is None, "its own answer told it"


@pytest.mark.parametrize("failure,cls", DOUBTFUL)
@pytest.mark.parametrize("lookup", [_lost, _never_left, None])
def test_an_approval_that_cannot_be_read_is_an_unknown_outcome(
    flavour: str, failure: Any, cls: type[errors.CommsError], lookup: Any
) -> None:
    api = FakeApi(failure(), lookup or api_error(404, "resource_not_found"))
    client, _ = make_caller(flavour, api, max_retries=0)
    with pytest.raises(errors.ApprovalOutcomeUnknownError, match="may have been used") as caught:
        client.execute_when_approved(UUID)
    assert caught.value.approval is None
    assert type(caught.value.__cause__) is cls
    assert _asked(api) == (1, 1)


@pytest.mark.parametrize(
    "lookup,cls,text",
    [
        (
            lambda: api_error(401, "authentication_failed"),
            errors.AuthenticationError,
            "authentication_f",
        ),
        (
            lambda: api_error(403, "insufficient_scope"),
            errors.PermissionDeniedError,
            "insufficient_scope",
        ),
        (lambda: api_error(404, "resource_not_found"), errors.NotFoundError, "resource_not_found"),
        (lambda: api_error(429, "rate_limited"), errors.RateLimitError, "rate_limited"),
        (lambda: api_error(500, "internal_error"), errors.InternalServerError, "internal_error"),
        (lambda: answer(503, b"unavailable"), errors.ServiceUnavailableError, "HTTP 503"),
        (lambda: answer(200, b"<html>"), errors.ResponseValidationError, "not JSON"),
        (
            lambda: answer(200, {"status": "executed"}),
            errors.ResponseValidationError,
            "does not match",
        ),
        (lambda: _lost, errors.NetworkError, "ReadTimeout"),
    ],
)
def test_why_the_approval_could_not_be_read_is_on_the_error(
    flavour: str, lookup: Any, cls: type[errors.CommsError], text: str
) -> None:
    api = FakeApi(api_error(500, "internal_error"), lookup())
    client, _ = make_caller(flavour, api, max_retries=0)
    with pytest.raises(errors.ApprovalOutcomeUnknownError) as caught:
        client.execute_when_approved(UUID)
    assert type(caught.value.lookup_error) is cls
    assert text in str(caught.value), "a log shows it too"
    assert isinstance(caught.value.__cause__, errors.InternalServerError), "the execution's own"
    assert caught.value.approval is None and _asked(api) == (1, 1)


def test_the_last_word_is_kept_when_a_later_look_fails(flavour: str) -> None:
    api = FakeApi(_lost, answer(200, _approval(None)), api_error(404, "resource_not_found"))
    client, _ = make_caller(flavour, api, max_retries=0)
    with pytest.raises(errors.ApprovalOutcomeUnknownError) as caught:
        client.execute_when_approved(UUID)
    assert caught.value.approval.status == "executed"
    assert isinstance(caught.value.lookup_error, errors.NotFoundError)


def test_an_outcome_this_sdk_does_not_know_is_not_guessed(flavour: str) -> None:
    api = FakeApi(_lost, answer(200, _approval("half_done")))
    client, _ = make_caller(flavour, api, max_retries=0)
    with pytest.raises(errors.ApprovalOutcomeUnknownError) as caught:
        client.execute_when_approved(UUID)
    assert type(caught.value) is errors.ApprovalOutcomeUnknownError
    assert caught.value.approval.outcome == "half_done"


def test_a_request_that_never_left_needs_no_look(flavour: str) -> None:
    api = FakeApi(_never_left, _never_left, _never_left)
    client, _ = make_caller(flavour, api)
    with pytest.raises(errors.NetworkError) as caught:
        client.execute_when_approved(UUID)
    assert caught.value.kind == "connect"
    assert _asked(api) == (3, 0)


@pytest.mark.parametrize("last", [_never_left, None])
def test_an_earlier_attempt_that_may_have_run_is_not_forgotten(flavour: str, last: Any) -> None:
    """Its answer was lost, and the last attempt alone ran nothing: that says nothing of it."""
    last = last or api_error(429, "rate_limited")
    api = FakeApi(_lost, last, answer(200, _approval("unknown")))
    client, _ = make_caller(flavour, api, max_retries=1)
    with pytest.raises(errors.ApprovalOutcomeUnknownError):
        client.execute_when_approved(UUID)
    assert _asked(api) == (2, 1)


def test_an_execution_that_had_begun_is_not_forgotten(flavour: str) -> None:
    running = api_error(409, "idempotency_in_progress", retry_after="2")
    api = FakeApi(running, _never_left, answer(200, _approval("executed")))
    client, _ = make_caller(flavour, api, max_retries=0)
    with pytest.raises(errors.ApprovalResultLostError) as caught:
        client.execute_when_approved(UUID)
    assert isinstance(caught.value.__cause__, errors.NetworkError)


@pytest.mark.parametrize(
    "outcome,status,cls",
    [
        ("executed", "executed", errors.ApprovalResultLostError),
        ("refused", "executed", errors.ConflictError),
        (None, "executed", errors.ApprovalOutcomeUnknownError),
        (None, "approved", errors.ApprovalOutcomeUnknownError),  # begun, and not used yet
    ],
)
def test_an_execution_still_running_when_the_time_is_up_is_looked_up_too(
    flavour: str, outcome: str | None, status: str, cls: type[errors.CommsError]
) -> None:
    ended = _approval(outcome, status) | {"outcome_code": "conversation_version_conflict"}
    api = FakeApi(api_error(409, "idempotency_in_progress"), answer(200, ended))
    client, _ = make_caller(flavour, api, max_retries=0)
    sleeps, _now = _with_clock(client)
    with pytest.raises(errors.CommsError) as caught:
        client.execute_when_approved(UUID, timeout=0)
    assert type(caught.value) is cls
    assert _asked(api) == (1, 1) and sleeps == []


@pytest.mark.parametrize(
    "status,code",
    [
        (409, "conversation_version_conflict"),
        (422, "trust_safety_denied"),
        (423, "machine_writes_paused"),
        (429, "rate_limited"),
        (503, "temporarily_unavailable"),
    ],
)
def test_a_clear_refusal_is_raised_without_a_look(flavour: str, status: int, code: str) -> None:
    api = FakeApi(api_error(status, code))
    client, _ = make_caller(flavour, api, max_retries=0)
    with pytest.raises(errors.ApiError) as caught:
        client.execute_when_approved(UUID)
    assert caught.value.code == code
    assert _asked(api) == (1, 0)


@pytest.mark.parametrize("earlier", [[], [_lost]])
def test_an_answer_that_cannot_be_read_says_so_itself(flavour: str, earlier: list[Any]) -> None:
    """The action ran: its error says that, and holds what came."""
    api = FakeApi(*earlier, answer(200, {"confirmation_id": UUID}))
    client, _ = make_caller(flavour, api)
    with pytest.raises(errors.ResponseValidationError) as caught:
        client.execute_when_approved(UUID)
    assert caught.value.raw == {"confirmation_id": UUID}
    assert _asked(api) == (len(earlier) + 1, 0)


def test_an_approval_used_before_with_no_outcome_is_not_called_invalid(flavour: str) -> None:
    """``confirmation_invalid`` after an execution that was cut off, or still runs."""
    api = FakeApi(api_error(403, "confirmation_invalid"), *[answer(200, _approval(None))] * 4)
    client, sleeps = make_caller(flavour, api)
    with pytest.raises(errors.ApprovalOutcomeUnknownError) as caught:
        client.execute_when_approved(UUID)
    assert isinstance(caught.value.__cause__, errors.ConfirmationInvalidError)
    assert _asked(api) == (1, 4) and sleeps == [5.0, 5.0, 5.0]


def test_an_attempt_that_ran_and_was_then_called_invalid_did_run(flavour: str) -> None:
    invalid = api_error(403, "confirmation_invalid")
    api = FakeApi(_lost, invalid, answer(200, _approval("executed")))
    client, _ = make_caller(flavour, api)
    with pytest.raises(errors.ApprovalResultLostError):
        client.execute_when_approved(UUID)
    assert _asked(api) == (2, 1)


def test_an_attempt_that_was_refused_and_then_called_invalid_says_why(flavour: str) -> None:
    """This call's own first attempt was refused: its reason counts, not that it is used now."""
    refused = _approval("refused") | {"outcome_code": "conversation_version_conflict"}
    api = FakeApi(_lost, api_error(403, "confirmation_invalid"), answer(200, refused))
    client, _ = make_caller(flavour, api)
    with pytest.raises(errors.ConflictError) as caught:
        client.execute_when_approved(UUID)
    assert caught.value.code == "conversation_version_conflict"
    assert isinstance(caught.value.__cause__, errors.ConfirmationInvalidError)


# ------------------------------------------------------------------ the time the whole call takes


def _taking(seconds: float, now: list[float], reply: Any, seen: list[dict[str, float]]) -> Any:
    """A request that takes this long on the test's clock, and the HTTP timeout it was sent with."""

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.extensions["timeout"])
        now[0] += seconds
        return reply(request) if callable(reply) else reply

    return handler


def test_no_retry_of_a_look_goes_past_the_time_given(flavour: str) -> None:
    """The service asks for a minute, and ten seconds are left: the transport does not sleep it."""
    api = FakeApi(
        api_error(500, "internal_error"), api_error(429, "rate_limited", retry_after="60")
    )
    client, _ = make_caller(flavour, api)
    sleeps, now = _with_clock(client)
    with pytest.raises(errors.ApprovalOutcomeUnknownError) as caught:
        client.execute_when_approved(UUID, timeout=10)
    assert sleeps == [] and now == [0.0]
    assert isinstance(caught.value.lookup_error, errors.RateLimitError)
    assert caught.value.lookup_error.retry_after == 60.0


def test_a_retry_that_fits_is_still_made(flavour: str) -> None:
    limited = api_error(429, "rate_limited", retry_after="8")
    api = FakeApi(limited, api_error(500, "internal_error"), limited, limited)
    client, _ = make_caller(flavour, api)
    sleeps, now = _with_clock(client)
    with pytest.raises(errors.ApprovalOutcomeUnknownError):
        client.execute_when_approved(UUID, timeout=17)
    assert sleeps == [8.0, 8.0] and now == [16.0]
    assert _asked(api) == (2, 2)


def test_no_retry_of_an_execution_goes_past_the_time_given(flavour: str) -> None:
    api = FakeApi(api_error(429, "rate_limited", retry_after="60"))
    client, _ = make_caller(flavour, api)
    sleeps, _now = _with_clock(client)
    with pytest.raises(errors.RateLimitError):
        client.execute_when_approved(UUID, timeout=60)
    assert sleeps == [] and _asked(api) == (1, 0), "nothing ran: there is nothing to look up"


@pytest.mark.parametrize("looking", [False, True])
def test_no_request_begins_after_a_wait_that_ended_too_late(flavour: str, looking: bool) -> None:
    """A computer that sleeps makes a short wait long: of an execution, and of a look."""
    before = [api_error(500, "internal_error")] if looking else []
    api = FakeApi(*before, api_error(429, "rate_limited", retry_after="2"))
    client, _ = make_caller(flavour, api)
    sleeps, now = _with_clock(client)
    wait = client.client._sleep

    def sleep(seconds: float) -> Any:
        now[0] += 500.0
        return wait(seconds)

    client.client._sleep = sleep
    with pytest.raises(errors.CommsError) as caught:
        client.execute_when_approved(UUID, timeout=10)
    last = caught.value
    limited = last.lookup_error if isinstance(last, errors.ApprovalOutcomeUnknownError) else last
    assert isinstance(limited, errors.RateLimitError)
    assert sleeps == [2.0] and len(api.requests) == len(before) + 1


def test_a_request_at_the_last_moment_has_a_timeout_above_zero() -> None:
    assert 0 < Until(10.0, cuts=True).request_timeout(30.0, 10.0) < 1


@pytest.mark.parametrize(
    "timeout,taken,allowed",
    [
        (60.0, 48.0, 12.0),  # what is left
        (600.0, 1.0, 30.0),  # never more than the client's own
        (50.0, 48.0, 5.0),  # the last look
        (20.0, 30.0, 5.0),  # the time was up before it
    ],
)
def test_a_look_gets_the_time_that_is_left_and_an_execution_its_own(
    flavour: str, timeout: float, taken: float, allowed: float
) -> None:
    """An execution is never cut off to be in time: nobody would know what it did."""
    seen: list[dict[str, float]] = []
    api = FakeApi()
    client, _ = make_caller(flavour, api, timeout=30.0)
    _sleeps, now = _with_clock(client)
    api.replies = [
        _taking(taken, now, api_error(500, "internal_error"), seen),
        _taking(0.0, now, answer(200, _approval("unknown")), seen),
    ]
    with pytest.raises(errors.ApprovalOutcomeUnknownError):
        client.execute_when_approved(UUID, timeout=timeout)
    assert [set(each.values()) for each in seen] == [{30.0}, {allowed}]


class _Trickle(httpx.SyncByteStream, httpx.AsyncByteStream):
    """An answer that comes in pieces, each after ``pause`` seconds on the test's clock."""

    def __init__(self, body: bytes, pieces: int, pause: float, now: list[float]) -> None:
        body = body.ljust(pieces * 100)
        self.pieces = [body[i : i + 100] for i in range(0, len(body), 100)]
        self.pause = pause
        self.now = now

    def __iter__(self) -> Iterator[bytes]:
        for piece in self.pieces:
            self.now[0] += self.pause
            yield piece

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for piece in self:
            yield piece


@pytest.mark.parametrize(
    "flavour,slow,ends_at",
    [("sync", "look", 7.0), ("sync", "execution", 40.0), ("async", "execution", 40.0)],
)
def test_an_answer_that_trickles_in_ends_a_look_but_not_an_execution(
    flavour: str, slow: str, ends_at: float
) -> None:
    """Each piece comes within the HTTP timeout, so that alone would never end it. The asynchronous
    look has one limit for all of it: see the tests with a real server below."""
    api = FakeApi()
    client, _ = make_caller(flavour, api)
    _sleeps, now = _with_clock(client)
    body = _approval("unknown") if slow == "look" else _execution()
    trickle = httpx.Response(200, stream=_Trickle(json.dumps(body).encode(), 40, 1.0, now))
    api.replies = [api_error(500, "internal_error"), trickle] if slow == "look" else [trickle]
    if slow == "look":
        with pytest.raises(errors.ApprovalOutcomeUnknownError) as caught:
            client.execute_when_approved(UUID, timeout=7)
        assert isinstance(caught.value.lookup_error, errors.NetworkError)
    else:
        assert client.execute_when_approved(UUID, timeout=7).confirmation_id == UUID
    assert now == [ends_at]


def test_each_step_of_a_synchronous_look_gets_the_time_that_is_left() -> None:
    """httpx gives connecting, sending, the headers and the body the same time each."""
    now = [0.0]
    extensions = Until(12.0, cuts=True).limits_each_step(30.0, lambda: now[0])
    allowed = [set(extensions["timeout"].values())]
    for now[0] in (4.0, 11.0, 12.5):
        extensions["trace"]("http11.receive_response_body.started", {})
        allowed.append(set(extensions["timeout"].values()))
    assert allowed == [{12.0}, {8.0}, {1.0}, {0.1}]


class _SlowServer:
    """A real server on this machine: it fails the execution at once, then sends a look its answer
    in ``pieces``, each after a pause in real seconds, and no end."""

    def __init__(self, pieces: list[tuple[float, bytes]]) -> None:
        self.pieces = pieces
        self._over = threading.Event()
        self._socket = socket.create_server(("127.0.0.1", 0))
        self.address = f"http://127.0.0.1:{self._socket.getsockname()[1]}"
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self) -> _SlowServer:
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._over.set()
        self._socket.close()
        self._thread.join(5)

    def _serve(self) -> None:
        body = json.dumps({"error": {"code": "internal_error", "message": "it failed"}}).encode()
        head = (
            b"HTTP/1.1 500 Failed\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n"
        )
        with contextlib.suppress(OSError):
            connection, _ = self._socket.accept()
            with connection:
                connection.recv(65536)
                connection.sendall(head % len(body) + body)
                connection.recv(65536)
                for pause, piece in self.pieces:
                    if self._over.wait(pause):
                        return
                    connection.sendall(piece)
                self._over.wait(10)


_HEAD = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 900\r\n"


@pytest.mark.parametrize(
    "flavour,timeout,pieces,at_most",
    [
        # A header every tenth of a second. Only the asynchronous client can end that.
        ("async", 0.0, [(0.0, _HEAD), *[(0.1, b"X-More: 1\r\n")] * 60], 3.0),
        # The headers late, then a body that stops: the two together get the time once.
        ("sync", 2.4, [(1.8, _HEAD + b"\r\n{")], 3.6),
        ("async", 2.4, [(1.8, _HEAD + b"\r\n{")], 3.6),
    ],
)
def test_a_look_at_a_slow_server_ends_in_time(
    monkeypatch: pytest.MonkeyPatch,
    flavour: str,
    timeout: float,
    pieces: list[tuple[float, bytes]],
    at_most: float,
) -> None:
    monkeypatch.setattr(_following, "LAST_LOOK", 0.5)

    async def asynchronously(address: str) -> None:
        async with AsyncCommsClient(KEY, base_url=address, max_retries=0) as client:
            await client.execute_when_approved(UUID, timeout=timeout)

    with _SlowServer(pieces) as server:
        began = time.monotonic()
        with pytest.raises(errors.ApprovalOutcomeUnknownError) as caught:
            if flavour == "async":
                run(asynchronously(server.address))
            else:
                with CommsClient(KEY, base_url=server.address, max_retries=0) as client:
                    client.execute_when_approved(UUID, timeout=timeout)
        took = time.monotonic() - began
    assert isinstance(caught.value.lookup_error, errors.NetworkError)
    assert isinstance(caught.value.__cause__, errors.InternalServerError)
    assert took < at_most


def test_the_time_of_every_request_and_wait_counts(flavour: str) -> None:
    """Ten seconds a request: the waiting ends with the last one that began in time."""
    seen: list[dict[str, float]] = []
    api = FakeApi()
    client, _ = make_caller(flavour, api)
    sleeps, now = _with_clock(client)
    pending = api_error(409, "approval_pending", retry_after="5")
    api.replies = [_taking(10.0, now, pending, seen) for _ in range(3)]
    with pytest.raises(errors.ApprovalTimeoutError):
        client.execute_when_approved(UUID, timeout=28)
    assert sleeps == [5.0, 3.0] and now == [38.0]


# ------------------------------------------------------------- what is no failure of the action


def _stops(error: type[BaseException]) -> Any:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise error

    return handler


@pytest.mark.parametrize("error", [KeyboardInterrupt, asyncio.CancelledError])
@pytest.mark.parametrize("where", ["execution", "look", "wait", "wait for the outcome"])
def test_a_stop_from_outside_is_passed_on_at_once(
    flavour: str, error: type[BaseException], where: str
) -> None:
    """Neither swallowed nor turned into an outcome, and no further request is made."""
    failed = api_error(500, "internal_error")
    before: list[Any] = {
        "execution": [],
        "look": [failed],
        "wait": [api_error(409, "approval_pending")],
        "wait for the outcome": [failed, answer(200, _approval(None))],
    }[where]
    waits = where.startswith("wait")
    api = FakeApi(*before, *([] if waits else [_stops(error)]))
    client, _ = make_caller(flavour, api)

    def sleep(_seconds: float) -> None:
        raise error

    async def async_sleep(_seconds: float) -> None:
        raise error

    client.client._sleep = async_sleep if client.is_async else sleep
    with pytest.raises(error):
        client.execute_when_approved(UUID)
    assert len(api.requests) == len(before) + (not waits) and api.replies == []


@pytest.mark.parametrize("before", [[], [api_error(500, "internal_error")]])
def test_a_cancelled_task_ends_while_its_request_is_under_way(before: list[Any]) -> None:
    """The real thing: the task is cancelled from outside during an execution, and during a look."""
    api = FakeApi(*before)

    async def scenario() -> None:
        reached = asyncio.Event()

        async def handler(request: httpx.Request) -> httpx.Response:
            if api.replies:
                return api.handler(request)
            reached.set()
            await asyncio.Event().wait()
            raise AssertionError("never")

        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        async with AsyncCommsClient(KEY, base_url=BASE, http_client=http) as client:
            task = asyncio.create_task(client.execute_when_approved(UUID))
            await asyncio.wait_for(reached.wait(), 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert task.cancelled()

    run(scenario())


def test_the_wait_has_a_limit(flavour: str) -> None:
    api = FakeApi(*(api_error(409, "approval_pending", retry_after="30") for _ in range(10)))
    client, _ = make_caller(flavour, api)
    sleeps, _now = _with_clock(client)
    with pytest.raises(errors.ApprovalTimeoutError) as caught:
        client.execute_when_approved(UUID, timeout=70)
    assert caught.value.confirmation_id == UUID
    assert sleeps == [30.0, 30.0, 10.0]
    assert len(api.requests) == 4


def test_a_zero_retry_after_cannot_spin(flavour: str) -> None:
    api = FakeApi(
        api_error(409, "approval_pending", retry_after="0"),
        api_error(409, "approval_pending", retry_after="0"),
        answer(200, _execution()),
    )
    client, sleeps = make_caller(flavour, api)
    client.execute_when_approved(UUID)
    assert sleeps == [1.0, 1.0]


def test_a_first_execution_still_running_is_waited_for_like_a_person(flavour: str) -> None:
    """``idempotency_in_progress``: another execution of the same approval has not finished. The
    transport resends it twice by itself; the wait then keeps asking until the deadline."""
    api = FakeApi(
        *(api_error(409, "idempotency_in_progress", retry_after="2") for _ in range(4)),
        answer(200, _execution()),
    )
    client, _ = make_caller(flavour, api)
    sleeps, _now = _with_clock(client)
    result = client.execute_when_approved(UUID, timeout=600)
    assert isinstance(result, models.ConfirmationExecution)
    assert sleeps == [2.0, 2.0, 2.0, 2.0]


@pytest.mark.parametrize(
    "timeout,poll", [(float("nan"), 5.0), (-1.0, 5.0), (60.0, 0.0), (60.0, float("inf"))]
)
def test_an_unusable_wait_is_refused(flavour: str, timeout: float, poll: float) -> None:
    api = FakeApi()
    client, _ = make_caller(flavour, api)
    with pytest.raises(ValueError):
        client.execute_when_approved(UUID, timeout=timeout, poll_interval=poll)
    assert api.requests == []


def test_without_retry_after_the_poll_interval_is_used(flavour: str) -> None:
    api = FakeApi(api_error(409, "approval_pending"), answer(200, _execution()))
    client, sleeps = make_caller(flavour, api)
    client.execute_when_approved(UUID, poll_interval=2.5)
    assert sleeps == [2.5]


def test_approval_pending_is_never_retried_by_the_transport_itself(flavour: str) -> None:
    api = FakeApi(api_error(409, "approval_pending", retry_after="1"))
    client, sleeps = make_caller(flavour, api)
    with pytest.raises(errors.ApprovalPendingError):
        client.confirmations_execute(UUID)
    assert sleeps == []


def test_an_approval_resource_or_an_id_can_be_waited_on(flavour: str) -> None:
    resource = models.ApprovalResource.model_validate(_pending()["approval"])
    api = FakeApi(answer(200, _execution()), answer(200, _execution()))
    client, _ = make_caller(flavour, api)
    client.execute_when_approved(resource)
    client.execute_when_approved(UUID)
    assert all(r.url.path.endswith(f"{UUID}/execute") for r in api.requests)
    with pytest.raises(TypeError):
        client.execute_when_approved(42)
    with pytest.raises(ValueError):
        client.execute_when_approved("")


def test_an_integration_key_presents_the_prepared_token() -> None:
    confirmation = sample({"$ref": "#/components/schemas/CommunicationConfirmation"})
    confirmation["confirmation_token"] = "tok-abc"
    sms = {"channel": "sms", "to": "+15550100", "body": "Your order shipped."}
    api = FakeApi(
        answer(201, confirmation),
        answer(201, sample({"$ref": "#/components/schemas/CommunicationResource"})),
    )
    client, _ = make_caller("sync", api)
    prepared = client.communications_prepare(sms)
    assert isinstance(prepared, models.CommunicationConfirmation)
    assert "tok-abc" not in repr(prepared)
    client.communications_create(sms, confirmation=prepared)
    assert api.last.headers["confirmation-token"] == "tok-abc"
    assert api.json(0) == api.json(1) == sms
