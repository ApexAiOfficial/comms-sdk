"""The command line: it reads, says what it found, and never shows the key."""

from __future__ import annotations

from typing import Any

import pytest
from conftest import KEY, UUID
from strict_server import Answer, StrictServer, example, model, refusal

import apexai_comms
from apexai_comms import cli


@pytest.fixture(autouse=True)
def _environment(server: StrictServer, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COMMS_API_KEY", KEY)
    monkeypatch.setenv("COMMS_API_URL", server.url)


def said(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str]:
    code = cli.main(argv)
    shown = capsys.readouterr()
    assert KEY not in shown.out + shown.err
    return code, shown.out + shown.err


@pytest.mark.parametrize(
    "fields,line",
    [
        ({"approval_required": False, "requires_confirmation": False}, "run at once, without any"),
        ({"approval_required": False, "requires_confirmation": True}, "this key's own confirm"),
        ({"approval_required": True, "mcp_entitled": True}, "wait for a person's approval"),
        ({"approval_required": True, "mcp_entitled": False}, "does not include agent access"),
    ],
)
def test_check_says_what_the_key_may_do(
    server: StrictServer, capsys: pytest.CaptureFixture[str], fields: dict[str, Any], line: str
) -> None:
    body = example("credential_get", scopes=["conversations:read"], brake=None, **fields)
    server.on("credential_get", Answer(200, body))
    code, text = said(capsys, "check")
    assert code == cli.OK
    assert line in text and "conversations:read" in text
    assert "of 75 are within these scopes" in text
    assert server.violations == []


def test_queue_lists_who_waits(server: StrictServer, capsys: pytest.CaptureFixture[str]) -> None:
    items = [
        model("ReplyQueueItem", channel="telegram_business", may_reply=True, reason=None),
        model("ReplyQueueItem", channel="telegram_business", may_reply=False, reason="paused"),
    ]
    server.on("conversations_reply_queue", Answer(200, {"items": items}))
    code, text = said(capsys, "queue", "--limit", "2")
    assert code == cli.OK and server.calls[0].query == {"limit": 2}
    assert "may reply" in text and "not now: paused" in text and "2 waiting or more" in text


@pytest.mark.parametrize(
    "status,outcome,code",
    [
        ("approved", None, cli.OK),
        ("executed", "executed", cli.OK),
        ("executed", "refused", cli.FAILED),
        ("executed", "unknown", cli.FAILED),
        ("executed", None, cli.FAILED),
        ("declined", None, cli.NOT_APPROVED),
        ("expired", None, cli.NOT_APPROVED),
        ("pending", None, cli.STILL_WAITING),
    ],
)
def test_approval_says_how_it_stands_and_changes_nothing(
    server: StrictServer,
    capsys: pytest.CaptureFixture[str],
    status: str,
    outcome: str | None,
    code: int,
) -> None:
    body = example("confirmations_get", status=status, outcome=outcome)
    server.on("confirmations_get", Answer(200, body))
    found, text = said(capsys, "approval", UUID)
    assert found == code and status in text
    assert outcome is None or f"outcome {outcome}" in text
    assert {c.operation for c in server.calls} == {"confirmations_get"}


def test_failures_have_their_own_exit_codes(
    server: StrictServer, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    server.on("credential_get", refusal(401, "authentication_failed"))
    assert said(capsys, "check") == (cli.FAILED, "authentication_failed: authentication_failed.\n")
    monkeypatch.setenv("COMMS_API_URL", "http://comms.example.test")
    code, text = said(capsys, "check")
    assert code == cli.USAGE and "https://" in text
    monkeypatch.delenv("COMMS_API_KEY")
    code, text = said(capsys, "check")
    assert code == cli.USAGE and "COMMS_API_KEY" in text


def test_version_names_the_contract(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as done:
        cli.main(["--version"])
    assert done.value.code == 0
    out = capsys.readouterr().out
    assert apexai_comms.__version__ in out and apexai_comms.CONTRACT_VERSION in out
