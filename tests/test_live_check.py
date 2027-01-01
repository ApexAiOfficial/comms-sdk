"""``tools/live_check.py``, against the contract-checking local API instead of a real workspace."""

from __future__ import annotations

import pytest
from conftest import KEY
from strict_server import Answer, StrictServer, example, refusal

from apexai_comms.scopes import SCOPES
from tools import live_check


@pytest.fixture(autouse=True)
def _environment(server: StrictServer, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COMMS_API_KEY", KEY)
    monkeypatch.setenv("COMMS_API_URL", server.url)
    server.on("credential_get", Answer(200, example("credential_get", scopes=list(SCOPES))))


def test_by_default_it_only_reads(server: StrictServer, capsys: pytest.CaptureFixture[str]) -> None:
    assert live_check.main([]) == 0
    called = [c.operation for c in server.calls]
    assert sorted(called) == sorted(live_check.plain_reads()) and len(called) > 15
    shown = capsys.readouterr()
    assert KEY not in shown.out + shown.err and "FAILED" not in shown.out
    assert server.violations == []


def test_with_write_it_touches_only_its_own_tag(
    server: StrictServer, capsys: pytest.CaptureFixture[str]
) -> None:
    made = "00000000-0000-4000-8000-00000000000d"
    server.on("support_tags_create", Answer(201, example("support_tags_create", id=made)))
    assert live_check.main(["--write"]) == 0
    writes = [c for c in server.calls if c.operation not in live_check.plain_reads()]
    assert [c.operation for c in writes] == [
        "support_tags_create", "support_tags_rename", "support_tags_archive",
    ]  # fmt: skip
    assert writes[0].body["name"].startswith("sdk-check-")
    assert [c.path["tag_id"] for c in writes[1:]] == [made, made]
    server.on("support_tags_create", refusal(428, "confirmation_required"))
    assert live_check.main(["--write"]) == 0
    assert "skipped the writes" in capsys.readouterr().out
    assert server.violations == []


def test_a_failure_is_named_by_its_code_and_fails_the_run(
    server: StrictServer, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    server.on("credential_get", Answer(200, example("credential_get", scopes=["audit:read"])))
    server.on("audit_events_list", refusal(403, "account_restricted", detail="a private detail"))
    assert live_check.main([]) == 1
    shown = capsys.readouterr().out
    assert "FAILED  audit_events_list: account_restricted" in shown and "private" not in shown
    assert "skipped" in shown and server.called("conversations_list") == []
    monkeypatch.delenv("COMMS_API_URL")
    assert live_check.main([]) == 2
