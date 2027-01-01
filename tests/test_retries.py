"""Retries: when a request is sent again, and how long the client waits first.

Every client test runs on both clients (``flavour``): the rules are one class (``_Attempts``), but
each client has its own loop around it.
"""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest
from conftest import FLAVOURS, UUID, FakeApi, answer, api_error, make_caller, sample

from apexai_comms import _base, errors
from apexai_comms._base import parse_retry_after, retry_delay, should_retry

SMS = {"channel": "sms", "to": "+15550100", "body": "Hello"}


def read_ok() -> httpx.Response:
    """A fresh answer each time: httpx binds an answer's stream to the client that read it."""
    return answer(200, sample({"$ref": "#/components/schemas/CredentialResource"}))


def created() -> httpx.Response:
    return answer(201, sample({"$ref": "#/components/schemas/CommunicationResource"}))


def _transition() -> httpx.Response:
    return answer(200, sample({"$ref": "#/components/schemas/ConversationTransition"}))


def _execution() -> httpx.Response:
    return answer(
        200,
        {"confirmation_id": "c1", "action": "conversations_resolve", "idempotent_replay": False},
    )


@pytest.fixture(params=FLAVOURS)
def flavour(request: pytest.FixtureRequest) -> str:
    return str(request.param)


# ---------------------------------------------------------------- Retry-After


@pytest.mark.parametrize(
    "value,seconds",
    [
        ("7", 7.0),
        ("0", 0.0),
        ("1.5", 1.5),
        (" 3 ", 3.0),
        ("Tue, 01 Dec 2026 12:00:30 GMT", 30.0),
        ("Tue, 01 Dec 2026 11:59:00 GMT", 0.0),  # already past: no wait
        (None, None),
        ("", None),
        ("-1", None),
        ("nan", None),
        ("inf", None),
        ("Infinity", None),
        ("1e400", None),
        ("soon", None),
        ("Tue, 01 Dec 99999999999999999999 12:00:00 GMT", None),  # no year a date can hold
        ("Tue, 01 Dec 10000 12:00:00 GMT", None),
    ],
)
def test_retry_after_is_read_as_seconds_or_a_date(value: str | None, seconds: float | None) -> None:
    now = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
    assert parse_retry_after(value, now=now) == seconds


def test_a_date_that_overflows_is_no_date(monkeypatch: pytest.MonkeyPatch) -> None:
    """Which of two errors a year without end raises depends on the version of Python."""

    def overflows(_text: str) -> datetime:
        raise OverflowError("signed integer is greater than maximum")

    monkeypatch.setattr(_base, "parsedate_to_datetime", overflows)
    assert parse_retry_after("Tue, 01 Dec 3000000000 12:00:00 GMT") is None


def test_the_wait_is_the_servers_unless_it_is_too_long() -> None:
    assert retry_delay(0, 5.0, 60.0) == 5.0
    assert retry_delay(0, 60.0, 60.0) == 60.0
    assert retry_delay(0, 61.0, 60.0) is None
    assert retry_delay(0, None, 60.0) == 0.5
    assert retry_delay(3, None, 60.0) == 4.0
    assert retry_delay(10, None, 2.0) == 2.0


# ---------------------------------------------------------------- the policy


@pytest.mark.parametrize(
    "code", ["rate_limited", "temporarily_unavailable", "idempotency_in_progress"]
)
def test_nothing_ran_so_any_request_is_sent_again(code: str) -> None:
    assert should_retry(attempt=0, max_retries=2, retry_safe=False, status=429, code=code)


@pytest.mark.parametrize(
    "code",
    [
        "approval_pending",
        "approval_queue_full",
        "approval_declined",
        "conversation_version_conflict",
        "validation_error",
        "insufficient_credits",
        "confirmation_required",
        "machine_writes_paused",
        "provider_failure",
    ],
)
def test_a_refusal_is_never_sent_again(code: str) -> None:
    assert not should_retry(
        attempt=0,
        max_retries=5,
        retry_safe=True,
        resends_after_server_failure=True,
        status=502 if code == "provider_failure" else 409,
        code=code,
    )


@pytest.mark.parametrize("status,code", [(500, "internal_error"), (502, None), (504, None)])
def test_a_server_failure_is_sent_again_only_where_that_cannot_act_twice(
    status: int, code: str | None
) -> None:
    assert should_retry(
        attempt=0,
        max_retries=2,
        retry_safe=True,
        resends_after_server_failure=True,
        status=status,
        code=code,
    )
    # An approved execution is retry-safe for a lost answer, but not after a server failure.
    assert not should_retry(attempt=0, max_retries=2, retry_safe=True, status=status, code=code)


@pytest.mark.parametrize(
    "status,code", [(503, "temporarily_unavailable"), (429, "rate_limited"), (500, None)]
)
def test_an_answer_to_a_presented_token_is_never_sent_again(status: int, code: str | None) -> None:
    """The server spent the token when it read it: a resend would only be refused."""
    assert not should_retry(
        attempt=0,
        max_retries=2,
        retry_safe=True,
        resends_after_server_failure=True,
        token_presented=True,
        status=status,
        code=code,
    )


def test_a_connection_that_never_opened_is_always_tried_again() -> None:
    assert should_retry(attempt=0, max_retries=2, retry_safe=False, network="connect")
    assert should_retry(
        attempt=0, max_retries=2, retry_safe=False, token_presented=True, network="connect"
    )
    assert not should_retry(attempt=0, max_retries=2, retry_safe=False, network="other")
    assert should_retry(attempt=0, max_retries=2, retry_safe=True, network="other")


def test_never_past_max_retries() -> None:
    assert should_retry(attempt=1, max_retries=2, retry_safe=True, network="connect")
    assert not should_retry(attempt=2, max_retries=2, retry_safe=True, network="connect")
    assert not should_retry(attempt=0, max_retries=0, retry_safe=True, code="rate_limited")


# ---------------------------------------------------------------- the clients


def test_a_rate_limited_request_waits_the_servers_time_and_succeeds(flavour: str) -> None:
    api = FakeApi(api_error(429, "rate_limited", retry_after="7"), read_ok())
    client, sleeps = make_caller(flavour, api)
    client.credential_get()
    assert sleeps == [7.0]
    assert len(api.requests) == 2


def test_a_second_429_that_says_zero_is_waited_out(flavour: str) -> None:
    """The service counts whole seconds: its first wait can end a moment too soon, and then it
    says 0. Asking again at once would spend the last retry."""
    limited = [api_error(429, "rate_limited", retry_after=wait) for wait in ("56", "0")]
    api = FakeApi(*limited, read_ok())
    client, sleeps = make_caller(flavour, api)
    client.credential_get()
    assert sleeps == [56.0, 1.0]


@pytest.mark.parametrize(
    "retry_after,longest,slept",
    [("0", 60.0, 1.0), ("0.2", 60.0, 1.0), (None, 60.0, 1.0), ("0", 0.25, 0.25), ("0", 0.0, 0.0)],
)
def test_a_429_is_waited_out_for_a_second_but_never_longer_than_allowed(
    flavour: str, retry_after: str | None, longest: float, slept: float
) -> None:
    api = FakeApi(api_error(429, "rate_limited", retry_after=retry_after), read_ok())
    client, sleeps = make_caller(flavour, api, max_retry_wait=longest)
    client.credential_get()
    assert sleeps == [slept]


def test_only_a_429_has_the_shortest_wait(flavour: str) -> None:
    api = FakeApi(api_error(503, "temporarily_unavailable", retry_after="0"), read_ok())
    client, sleeps = make_caller(flavour, api)
    client.credential_get()
    assert sleeps == [0.0]


@pytest.mark.parametrize("keyed", [True, False])
def test_a_key_is_not_resent_near_the_end_of_its_life(flavour: str, keyed: bool) -> None:
    """The service forgets a key after 24 hours, also one whose send never finished: the same
    request would then run as a new one. A read carries no key and goes on."""
    waiting = [api_error(409, "idempotency_in_progress", retry_after="18000") for _ in range(5)]
    api = FakeApi(*waiting, created() if keyed else read_ok())
    client, sleeps = make_caller(flavour, api, max_retries=50, max_retry_wait=20000)
    now = [1_800_000_000.0]
    client.client._wall_clock = lambda: now[0]

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    async def async_sleep(seconds: float) -> None:
        sleep(seconds)

    client.client._sleep = async_sleep if client.is_async else sleep
    if not keyed:
        client.credential_get()
        assert len(api.requests) == 6
        return
    with pytest.raises(errors.IdempotencyInProgressError) as caught:
        client.communications_create(SMS, idempotency_key="order-7")
    assert caught.value.idempotency_key == "order-7"
    assert len(api.requests) == 3, "sent at 0, 5 and 10 hours, and not at 15"


def test_a_wait_longer_than_allowed_is_not_slept_through(flavour: str) -> None:
    api = FakeApi(api_error(429, "rate_limited", retry_after="3600"))
    client, sleeps = make_caller(flavour, api, max_retry_wait=60)
    with pytest.raises(errors.RateLimitError) as caught:
        client.credential_get()
    assert caught.value.retry_after == 3600.0
    assert sleeps == []


def test_retries_stop_at_max_retries_and_raise_the_last_error(flavour: str) -> None:
    api = FakeApi(*(api_error(503, "temporarily_unavailable") for _ in range(3)))
    client, sleeps = make_caller(flavour, api, max_retries=2)
    with pytest.raises(errors.ServiceUnavailableError) as caught:
        client.credential_get()
    assert len(api.requests) == 3
    assert sleeps == [0.5, 1.0]
    # The failures before the last are kept, newest first.
    first = caught.value.earlier
    assert isinstance(first, errors.ServiceUnavailableError)
    assert isinstance(first.earlier, errors.ServiceUnavailableError)
    assert first.earlier.earlier is None


def test_a_read_survives_a_server_failure(flavour: str) -> None:
    api = FakeApi(api_error(500, "internal_error"), read_ok())
    client, _ = make_caller(flavour, api)
    client.credential_get()
    assert len(api.requests) == 2


def test_a_keyed_send_survives_a_server_failure_with_its_key(flavour: str) -> None:
    """The service releases a send's key only when nothing was sent."""
    api = FakeApi(api_error(500, "internal_error"), created())
    client, _ = make_caller(flavour, api)
    client.communications_create(SMS)
    assert len(api.requests) == 2
    keys = {r.headers["Idempotency-Key"] for r in api.requests}
    assert len(keys) == 1


def test_a_provider_failure_is_not_resent(flavour: str) -> None:
    """The key keeps that answer: a resend would only replay it."""
    api = FakeApi(api_error(502, "provider_failure"))
    client, sleeps = make_caller(flavour, api)
    with pytest.raises(errors.ProviderError) as caught:
        client.communications_create(SMS, idempotency_key="order-7")
    assert len(api.requests) == 1
    assert sleeps == []
    assert caught.value.idempotency_key == "order-7"


def test_an_action_without_a_key_is_not_resent_after_a_server_failure(flavour: str) -> None:
    api = FakeApi(api_error(500, "internal_error"))
    client, sleeps = make_caller(flavour, api)
    with pytest.raises(errors.InternalServerError):
        client.conversations_resolve(UUID)
    assert len(api.requests) == 1
    assert sleeps == []


def test_an_approved_execution_is_not_resent_after_a_server_failure(flavour: str) -> None:
    """The failure spent the approval with its outcome unknown; executing again is refused."""
    api = FakeApi(api_error(500, "internal_error"), _execution())
    client, sleeps = make_caller(flavour, api)
    with pytest.raises(errors.InternalServerError):
        client.confirmations_execute("c1")
    assert len(api.requests) == 1
    assert sleeps == []


def test_an_approved_execution_is_resent_after_a_lost_answer(flavour: str) -> None:
    """Its confirmation id is its key: a completed execution answers with its first result."""
    api = FakeApi(httpx.ReadTimeout("slow"), _execution())
    client, _ = make_caller(flavour, api)
    client.confirmations_execute("c1")
    assert len(api.requests) == 2


def test_an_action_without_a_key_is_not_resent_after_a_lost_answer(flavour: str) -> None:
    api = FakeApi(httpx.ReadTimeout("slow"))
    client, _ = make_caller(flavour, api)
    with pytest.raises(errors.NetworkError) as caught:
        client.conversations_resolve(UUID)
    assert caught.value.operation == "conversations_resolve"
    assert caught.value.kind == "other"
    assert len(api.requests) == 1


def test_an_action_is_resent_when_its_connection_never_opened(flavour: str) -> None:
    api = FakeApi(httpx.ConnectError("refused"), _transition())
    client, sleeps = make_caller(flavour, api)
    client.conversations_resolve(UUID)
    assert len(api.requests) == 2
    assert sleeps == [0.5]


def test_a_keyed_send_is_resent_after_a_lost_answer_with_the_same_key(flavour: str) -> None:
    api = FakeApi(httpx.ReadTimeout("slow"), created())
    client, sleeps = make_caller(flavour, api)
    client.communications_create(SMS)
    assert len(api.requests) == 2
    assert sleeps == [0.5]
    assert len({r.headers["Idempotency-Key"] for r in api.requests}) == 1


def test_a_send_that_failed_says_which_key_it_used(flavour: str) -> None:
    """Calling again with that key cannot send twice; a fresh call would get a fresh key."""
    api = FakeApi(*(httpx.ReadTimeout("slow") for _ in range(3)))
    client, _ = make_caller(flavour, api)
    with pytest.raises(errors.NetworkError) as caught:
        client.communications_create(SMS)
    sent = api.requests[0].headers["Idempotency-Key"]
    assert caught.value.idempotency_key == sent
    assert isinstance(caught.value.earlier, errors.NetworkError)


def test_a_token_is_presented_once_even_when_the_answer_says_try_later(flavour: str) -> None:
    api = FakeApi(api_error(503, "temporarily_unavailable"), created())
    client, sleeps = make_caller(flavour, api)
    with pytest.raises(errors.ServiceUnavailableError):
        client.communications_create(SMS, confirmation="tok-1")
    assert len(api.requests) == 1
    assert sleeps == []


def test_an_approval_queue_that_is_full_is_not_waited_on(flavour: str) -> None:
    api = FakeApi(api_error(429, "approval_queue_full", retry_after="30"))
    client, sleeps = make_caller(flavour, api)
    with pytest.raises(errors.ApprovalQueueFullError) as caught:
        client.conversations_resolve_prepare(UUID, {"expected_version": 1})
    assert caught.value.retry_after == 30.0
    assert sleeps == []


def test_network_failure_after_retries_is_a_network_error(flavour: str) -> None:
    api = FakeApi(*(httpx.ConnectError("refused") for _ in range(3)))
    client, sleeps = make_caller(flavour, api)
    with pytest.raises(errors.NetworkError, match="ConnectError") as caught:
        client.credential_get()
    assert len(api.requests) == 3
    assert sleeps == [0.5, 1.0]
    assert caught.value.kind == "connect"
    # The transport's exception is not chained: its frames hold the request as it was sent.
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
