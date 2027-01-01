"""Confirmations and approvals: an agent's action waits for a person, and only then runs.

The waiting tests run on both clients (``flavour``).
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from conftest import FLAVOURS, UUID, Caller, FakeApi, answer, api_error, make_caller, sample

from apexai_comms import CommsClient, errors, models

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


@pytest.mark.parametrize(
    "outcome,status", [(None, "expired"), ("executed", "executed"), ("refused", "executed")]
)
def test_an_invalid_confirmation_is_read_and_raised_as_it_is(
    flavour: str, outcome: str | None, status: str
) -> None:
    api = FakeApi(api_error(403, "confirmation_invalid"), answer(200, _approval(outcome, status)))
    client, _ = make_caller(flavour, api)
    with pytest.raises(errors.ConfirmationInvalidError):
        client.execute_when_approved(UUID)
    assert api.requests[1].url.path == f"/api/v1/confirmations/{UUID}"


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
DOUBTFUL = [
    pytest.param(lambda: api_error(500, "internal_error"), errors.InternalServerError, id="500"),
    pytest.param(lambda: api_error(502, "provider_failure"), errors.ProviderError, id="502"),
    pytest.param(lambda: answer(504, b"gateway timeout"), errors.InternalServerError, id="proxy"),
    pytest.param(lambda: answer(503, b"unavailable"), errors.ServiceUnavailableError, id="503"),
    pytest.param(lambda: api_error(409, "idempotency_conflict"), errors.ConflictError, id="409"),
    pytest.param(lambda: _lost, errors.NetworkError, id="lost"),
]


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


@pytest.mark.parametrize("failure,cls", DOUBTFUL)
def test_an_approval_nobody_used_keeps_the_first_error(
    flavour: str, failure: Any, cls: type[errors.CommsError]
) -> None:
    for status in ("pending", "approved", "declined", "expired"):
        api = FakeApi(failure(), answer(200, _approval(None, status)))
        client, sleeps = make_caller(flavour, api, max_retries=0)
        with pytest.raises(errors.CommsError) as caught:
            client.execute_when_approved(UUID)
        assert type(caught.value) is cls, status
        assert _asked(api) == (1, 1) and sleeps == []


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
    assert caught.value.status == 200, "the status of the answer that told it"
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


def test_a_provider_that_refused_keeps_its_own_error(flavour: str) -> None:
    refused = _approval("refused") | {"outcome_code": "provider_failure"}
    api = FakeApi(api_error(502, "provider_failure", detail="blocked"), answer(200, refused))
    client, _ = make_caller(flavour, api)
    with pytest.raises(errors.ProviderError) as caught:
        client.execute_when_approved(UUID)
    assert (caught.value.status, caught.value.detail) == (502, "blocked")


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


def test_the_last_word_is_kept_when_a_later_look_fails(flavour: str) -> None:
    api = FakeApi(_lost, answer(200, _approval(None)), api_error(404, "resource_not_found"))
    client, _ = make_caller(flavour, api, max_retries=0)
    with pytest.raises(errors.ApprovalOutcomeUnknownError) as caught:
        client.execute_when_approved(UUID)
    assert caught.value.approval.status == "executed"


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
