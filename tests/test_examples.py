"""Every example, run as a user runs it, against the contract-checking local API."""

from __future__ import annotations

import inspect
import runpy
import threading
from http.client import HTTPConnection
from http.server import HTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import ROOT, run
from strict_server import StrictServer
from test_webhooks import SECRET, body_of
from world import CHAT, MAIL, World, documented

from apexai_comms import (
    AsyncCommsClient,
    CommsClient,
    CommsError,
    ConfirmationInvalidError,
    ConflictError,
    ResponseValidationError,
    webhooks,
)

EXAMPLES = sorted((ROOT / "examples").glob("*.py"))


@pytest.fixture(autouse=True)
def _environment(server: StrictServer, monkeypatch: pytest.MonkeyPatch) -> None:
    documented(monkeypatch, server, SECRET)


def started(name: str) -> dict[str, Any]:
    return runpy.run_path(str(ROOT / "examples" / f"{name}.py"), run_name="example")


def output(capsys: pytest.CaptureFixture[str], name: str, *args: Any) -> str:
    """What one example prints."""
    done = started(name)["main"](*args)
    if inspect.iscoroutine(done):
        run(done)
    return capsys.readouterr().out


@pytest.mark.parametrize("name", ["read_reply_queue", "async_read_reply_queue"])
def test_reading_the_queue(
    server: StrictServer, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    World(server)
    lines = output(capsys, name).splitlines()
    assert [line.split()[0] for line in lines] == [CHAT, MAIL]
    assert server.violations == []


def test_listing_open_conversations(
    server: StrictServer, capsys: pytest.CaptureFixture[str]
) -> None:
    World(server)
    assert len(output(capsys, "list_open_conversations").splitlines()) == 2
    assert server.violations == []


@pytest.mark.parametrize("name", ["reply_with_approval", "async_reply_with_approval"])
def test_answering_with_approval(
    server: StrictServer, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    world = World(server, agent=True)
    shown = output(capsys, name, CHAT, "It ships today.")
    assert "a person has to approve" in shown and "approve it in the console" in shown
    assert "accepted" in shown and "delivery: sent" in shown
    assert world.replies == ["It ships today."]
    assert server.violations == []


@pytest.mark.parametrize("name", ["reply_with_approval", "async_reply_with_approval"])
def test_answering_without_approval(
    server: StrictServer, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    world = World(server)
    assert "delivery: sent" in output(capsys, name, CHAT, "It ships today.")
    assert world.replies == ["It ships today."]
    assert server.violations == []


def test_answering_with_the_keys_own_confirmation(
    server: StrictServer, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World(server, confirms=True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "no")
    assert "not sent" in output(capsys, "reply_with_confirmation", CHAT, "It ships today.")
    assert world.replies == []
    monkeypatch.setattr("builtins.input", lambda _prompt: "yes")
    assert "accepted" in output(capsys, "reply_with_confirmation", CHAT, "It ships today.")
    assert world.replies == ["It ships today."]
    assert server.violations == []


def test_an_agent_key_learns_that_a_person_approves_the_reply(
    server: StrictServer, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With an agent key there is nothing to confirm here: it says where a person decides."""
    world = World(server, agent=True)
    monkeypatch.setattr("builtins.input", lambda _prompt: pytest.fail("it asked for a yes"))
    shown = output(capsys, "reply_with_confirmation", CHAT, "It ships today.")
    assert "an agent key: a person approves it, at" in shown and "not sent" in shown
    [asked] = server.called("conversations_reply_prepare")
    assert asked.body["provenance"] == "ai"
    assert world.replies == [] and server.violations == []


@pytest.mark.parametrize("name", ["reply_with_approval", "async_reply_with_approval"])
@pytest.mark.parametrize(
    "code,said",
    [
        ("conversation_version_conflict", "the customer wrote again"),
        ("approval_stale", "what was approved has changed"),
    ],
)
def test_an_approval_that_was_overtaken_sends_nothing(
    server: StrictServer, capsys: pytest.CaptureFixture[str], name: str, code: str, said: str
) -> None:
    world = World(server, agent=True)
    world.overtaken = code
    shown = output(capsys, name, CHAT, "It ships today.")
    assert said in shown and "nothing was sent" in shown and "accepted" not in shown
    assert world.replies == [] and server.violations == []


@pytest.mark.parametrize("name", ["reply_with_approval", "async_reply_with_approval"])
@pytest.mark.parametrize(
    "outcome,said",
    [
        ("unknown", "may have been sent, or may still be: read the conversation first"),
        (None, "may have been sent, or may still be: read the conversation first"),
        ("executed", "it was sent, but the answer was lost"),
    ],
)
def test_an_approved_reply_that_broke_off_ends_with_advice(
    server: StrictServer,
    capsys: pytest.CaptureFixture[str],
    name: str,
    outcome: str | None,
    said: str,
) -> None:
    World(server, agent=True).broke = (outcome,)
    shown = output(capsys, name, CHAT, "It ships today.")
    assert said in shown and "nothing was sent" not in shown and "accepted" not in shown
    # Once while it waited for the person, and once for real.
    assert len(server.called("confirmations_execute")) == 2
    assert server.violations == []


@pytest.mark.parametrize("name", ["reply_with_approval", "async_reply_with_approval"])
def test_another_conflict_is_not_taken_for_a_changed_conversation(
    server: StrictServer, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    World(server, agent=True).overtaken = "conversation_owned_by_human"
    with pytest.raises(ConflictError):
        output(capsys, name, CHAT, "It ships today.")
    assert "it changed" not in capsys.readouterr().out


@pytest.mark.parametrize("name", ["reply_with_approval", "async_reply_with_approval"])
def test_an_execution_that_never_finished_ends_with_advice(
    server: StrictServer, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    """``idempotency_conflict``: the reply may have been sent, and the approval does not say so."""
    World(server, agent=True).overtaken = "idempotency_conflict"
    shown = output(capsys, name, CHAT, "It ships today.")
    assert "may have been sent" in shown and "nothing was sent" not in shown


@pytest.mark.parametrize("name", ["reply_with_approval", "async_reply_with_approval"])
@pytest.mark.parametrize(
    "error,said",
    [
        (
            ConfirmationInvalidError(
                status=0, code="confirmation_invalid", message="", operation=""
            ),
            "expired or cannot be used any more: nothing was sent",
        ),
        (ResponseValidationError("not JSON", operation=""), "it was sent, but the answer cannot"),
    ],
)
def test_an_expired_approval_and_an_unreadable_answer_end_with_advice(
    server: StrictServer,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    error: CommsError,
    said: str,
) -> None:
    def ends(*_args: object, **_options: object) -> None:
        raise error

    World(server, agent=True)
    for client in (CommsClient, AsyncCommsClient):
        monkeypatch.setattr(client, "execute_when_approved", ends)
    shown = output(capsys, name, CHAT, "It ships today.")
    assert said in shown and "accepted" not in shown


@pytest.mark.parametrize("name", ["hand_over_doubtful_email", "async_hand_over_doubtful_email"])
def test_nobody_is_called_answerable_whom_no_program_may_answer(
    server: StrictServer, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    """The doubtful email still goes to a person, as the worker does it."""
    world = World(server)
    world.ruled_out = "opted_out"
    assert output(capsys, name).splitlines() == [
        f"{CHAT} not now: opted_out",
        f"{MAIL} handed to a person: may_be_automatic",
    ]
    assert world.handed_over == [MAIL] and server.violations == []


@pytest.mark.parametrize("name", ["hand_over_doubtful_email", "async_hand_over_doubtful_email"])
def test_a_message_the_service_itself_doubts_still_gets_a_person(
    server: StrictServer, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    """The service says ``may_reply`` false for these too: that alone must not end in "not now"."""
    world = World(server)
    world.doubted = {CHAT: "has_attachment", MAIL: "automatic_sender"}
    assert output(capsys, name).splitlines() == [
        f"{CHAT} handed to a person: has_attachment",
        f"{MAIL} handed to a person: may_be_automatic",
    ]
    assert world.handed_over == [CHAT, MAIL] and server.violations == []


@pytest.mark.parametrize("name", ["hand_over_doubtful_email", "async_hand_over_doubtful_email"])
@pytest.mark.parametrize("agent", [False, True])
def test_handing_over_an_email_that_may_be_automatic(
    server: StrictServer, capsys: pytest.CaptureFixture[str], name: str, agent: bool
) -> None:
    world = World(server, agent=agent)
    chat, mail = output(capsys, name).splitlines()
    assert chat == f"{CHAT} a program may answer"
    assert mail.startswith(f"{MAIL} " + ("approve at" if agent else "handed to a person: may_be"))
    assert world.handed_over == ([] if agent else [MAIL])
    assert server.violations == []


@pytest.mark.parametrize("name", ["hand_over_doubtful_email", "async_hand_over_doubtful_email"])
def test_nobody_is_handed_over_while_the_last_reply_has_no_known_end(
    server: StrictServer, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    world = World(server)
    world.unsettled = True
    for line in output(capsys, name).splitlines():
        assert line.endswith(" not now: last_reply_unknown")
    assert world.handed_over == [] and server.violations == []


def test_working_the_queue(server: StrictServer, capsys: pytest.CaptureFixture[str]) -> None:
    world = World(server)
    assert output(capsys, "work_reply_queue").splitlines() == [
        f"{CHAT} replied ",
        f"{MAIL} handed_over may_be_automatic",
    ]
    assert len(world.replies) == 1 and world.handed_over == [MAIL]
    assert server.violations == []


def test_working_the_queue_hands_over_what_the_service_doubts(
    server: StrictServer, capsys: pytest.CaptureFixture[str]
) -> None:
    world = World(server)
    world.doubted = {CHAT: "has_attachment", MAIL: "automatic_sender"}
    assert output(capsys, "work_reply_queue").splitlines() == [
        f"{CHAT} handed_over has_attachment",
        f"{MAIL} handed_over may_be_automatic",
    ]
    assert world.replies == [] and world.handed_over == [CHAT, MAIL]
    assert server.violations == []


def test_errors_and_retries(server: StrictServer, capsys: pytest.CaptureFixture[str]) -> None:
    World(server)
    assert "resolved" in output(capsys, "errors_and_retries", CHAT)
    assert server.violations == []


#: What each receiver is sent: a good delivery, its retry, and three bad ones.
DELIVERIES = 5


def _deliver(post: Any) -> None:
    body = body_of()
    good = webhooks.sign(body, SECRET, event_id="evt-1")
    old = webhooks.sign(body, SECRET, event_id="evt-1", timestamp=1_700_000_000)
    assert post(body, good) == 204
    assert post(body, good) == 204
    assert post(body + b" ", good) == 400
    assert post(body, old) == 400
    assert post(body, {**good, "Comms-Signature": "t=1,v1=00"}) == 400


def test_the_standard_library_receiver(capsys: pytest.CaptureFixture[str]) -> None:
    handler = started("webhook_standard_library")["Handler"]
    handler.log_message = lambda *_args: None
    with HTTPServer(("127.0.0.1", 0), handler) as http:
        http.timeout = 10

        def serve() -> None:
            for _ in range(DELIVERIES + 1):
                http.handle_request()

        serving = threading.Thread(target=serve, daemon=True)
        serving.start()
        url = f"http://127.0.0.1:{http.server_address[1]}/"
        _deliver(lambda b, h: httpx.post(url, content=b, headers=h).status_code)
        huge = HTTPConnection("127.0.0.1", http.server_address[1], timeout=5)
        huge.putrequest("POST", "/")
        huge.putheader("Content-Length", "99999999")
        huge.endheaders()
        assert huge.getresponse().status == 413
        huge.close()
        serving.join()
    shown = capsys.readouterr().out
    assert shown.count("message in conversation") == 1, "a retry's work is done once"
    assert shown.count("refused:") == 3


def test_the_fastapi_receiver(capsys: pytest.CaptureFixture[str]) -> None:
    pytest.importorskip("fastapi")
    app = started("webhook_fastapi")["app"]

    def post(body: bytes, headers: dict[str, str]) -> int:
        async def go() -> int:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
                return (await http.post("/comms", content=body, headers=headers)).status_code

        return int(run(go()))

    _deliver(post)
    assert capsys.readouterr().out.count("event message.received.v1") == 1


def test_every_example_is_run_here() -> None:
    source = Path(__file__).read_text(encoding="utf-8")
    for path in EXAMPLES:
        assert f'"{path.stem}"' in source, path.name
