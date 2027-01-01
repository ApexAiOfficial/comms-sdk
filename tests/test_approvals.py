"""Confirmations and approvals: an agent's action waits for a person, and only then runs.

The waiting tests run on both clients (``flavour``).
"""

from __future__ import annotations

from typing import Any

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


@pytest.mark.parametrize("outcome", [None, "executed", "refused"])
def test_an_invalid_confirmation_is_read_and_raised_as_it_is(
    flavour: str, outcome: str | None
) -> None:
    api = FakeApi(api_error(403, "confirmation_invalid"), answer(200, _approval(outcome)))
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
