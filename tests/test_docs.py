"""The README against the code: what it names exists, its tables are right, every block runs."""

from __future__ import annotations

import ast
import inspect
import json
import re
import time
from typing import Any

import pytest
from conftest import CONTRACT, ROOT, operations
from strict_server import StrictServer
from test_webhooks import SECRET, body_of
from world import CHAT, World, documented

import apexai_comms
from apexai_comms import AsyncCommsClient, CommsClient, cli, models, webhooks
from apexai_comms.errors import ERROR_CLASSES
from apexai_comms.scopes import EVENT_SCOPES, OPERATION_SCOPES, SCOPES
from tools import docs, generate

README = (ROOT / "README.md").read_text(encoding="utf-8")
DOCUMENTS = [
    path for name in ("README", "CONTRIBUTING", "SECURITY", "CHANGELOG")
    if (path := ROOT / f"{name}.md").is_file()
]  # fmt: skip
EXAMPLES = sorted((ROOT / "examples").glob("*.py"))
OPERATION_IDS = {op["operationId"] for _, _, op in operations()}

#: Each Python block, with the kind of key the comment before it says it runs with.
BLOCKS = re.findall(r"(?:<!-- key: (\w+) -->\n)?```python\n(.*?)```", README, re.S)
COMMANDS = [
    line.partition("#")[0].split()[1:]
    for block in re.findall(r"```console\n(.*?)```", README, re.S)
    for line in block.splitlines()
    if line.startswith("apexai-comms ")
]


def test_the_generated_tables_are_up_to_date() -> None:
    assert docs.fill(README) == README, "run python tools/docs.py"


def test_the_method_reference_names_every_operation_once() -> None:
    listed = [name for names in docs.AREAS.values() for name in names]
    assert sorted(listed) == sorted(OPERATION_IDS)
    for name in listed:
        assert f"| `{name}` |" in README


def test_every_operation_has_its_scopes() -> None:
    assert set(OPERATION_SCOPES) | set(docs.BY_ACTION) == OPERATION_IDS
    assert {scope for needs in OPERATION_SCOPES.values() for scope in needs} == set(SCOPES)


def test_the_scopes_are_the_ones_the_service_checks() -> None:
    """Against a copy of the published facts that is not made from ``scopes.py``."""
    facts = json.loads((ROOT / "contracts" / "SCOPES.json").read_text(encoding="utf-8"))
    assert facts["contract"] == apexai_comms.CONTRACT_VERSION, (
        "a new contract: compare SCOPES.json with the published API guide, then name the version"
    )
    assert {name: sorted(needs) for name, needs in OPERATION_SCOPES.items()} == facts["operations"]
    assert sorted(docs.BY_ACTION) == facts["by_the_action"]
    assert facts["events"] == EVENT_SCOPES
    known = {kind for kind in webhooks.EVENT_CLASSES if kind != "webhook.test.v1"}
    assert set(EVENT_SCOPES) == known
    for event, scope in EVENT_SCOPES.items():
        assert re.search(rf"^\| `{re.escape(event)}` \| `\w+` \| `{scope}` \|", README, re.M), event


#: A key or a secret written into a command: the shell keeps it in its history.
_IN_HISTORY = re.compile(r"\b(?:COMMS_API_KEY|COMMS_WEBHOOK_SECRET)=(?!\$\()")


@pytest.mark.parametrize("path", [*DOCUMENTS, *EXAMPLES], ids=lambda path: path.name)
def test_no_text_puts_a_secret_into_the_shells_history(path: Any) -> None:
    assert not _IN_HISTORY.search(path.read_text(encoding="utf-8"))
    assert _IN_HISTORY.search('export COMMS_API_KEY="cb_..."')


def test_every_error_code_is_explained() -> None:
    assert set(docs.MEANINGS) == set(ERROR_CLASSES)


def test_every_error_class_the_readme_names_is_exported() -> None:
    for name in set(re.findall(r"`(\w+Error)`", README)) - {"ValueError", "TypeError"}:
        assert hasattr(apexai_comms, name), name
    for name in vars(apexai_comms.errors):
        if name.endswith("Error") and name != "ValidationError":
            assert f"`{name}`" in README, f"the README does not name {name}"


def test_every_method_the_docs_call_exists_on_both_clients() -> None:
    texts = [README, *(path.read_text(encoding="utf-8") for path in EXAMPLES)]
    called = {name for text in texts for name in re.findall(r"\bclient\.(\w+)\(", text)}
    assert len(called) > 10
    for name in called:
        assert hasattr(CommsClient, name), name
        assert hasattr(AsyncCommsClient, name), name


def test_every_model_the_readme_names_exists() -> None:
    named = set(re.findall(r"\bmodels\.([A-Z]\w+)", README))
    assert named, "the README names no model"
    for name in named:
        assert hasattr(models, name), name


def _anchor(heading: str) -> str:
    text = re.sub(r"[^\w\- ]", "", heading.replace("`", "").lower())
    return text.strip().replace(" ", "-")


@pytest.mark.parametrize("path", DOCUMENTS, ids=[p.name for p in DOCUMENTS])
def test_every_link_leads_somewhere(path: Any) -> None:
    text = re.sub(r"```.*?```", "", path.read_text(encoding="utf-8"), flags=re.S)
    anchors = {_anchor(h) for h in re.findall(r"^#+ (.+)$", text, re.M)}
    for target in re.findall(r"\]\(([^)]+)\)", text):
        if target.startswith("#"):
            assert target[1:] in anchors, f"{path.name}: {target}"
        elif not target.startswith("https://"):
            assert (ROOT / target.partition("#")[0]).exists(), f"{path.name}: {target}"


def test_the_contents_list_every_section() -> None:
    contents = README.split("## Contents\n")[1].split("\n## ")[0]
    sections = [s for s in re.findall(r"^## (.+)$", README, re.M) if s != "Contents"]
    assert re.findall(r"^- \[([^]]+)\]", contents, re.M) == sections


@pytest.mark.parametrize("index", range(len(BLOCKS)))
def test_every_python_block_in_the_readme_runs(
    server: StrictServer, monkeypatch: pytest.MonkeyPatch, tmp_path: Any, index: int
) -> None:
    """Against the local API, which refuses anything the contract does not allow."""
    key, source = BLOCKS[index]
    documented(monkeypatch, server, SECRET)
    monkeypatch.chdir(tmp_path)
    World(server, agent=key == "agent", confirms=key == "confirming")
    body = body_of()
    monkeypatch.setattr("builtins.input", lambda _prompt: "It ships today.")
    given: dict[str, Any] = {
        "CommsClient": CommsClient,
        "contact_id": CHAT,
        "conversation_id": CHAT,
        "order_id": "A-17",
        "text": "It ships today.",
        "version": 4,
        "raw_body": body,
        "request_headers": webhooks.sign(
            body, SECRET, event_id="evt-1", timestamp=int(time.time())
        ),
        "secret": SECRET,
    }
    with CommsClient() as client:
        exec(compile(source, f"README block {index}", "exec"), {"client": client, **given})  # noqa: S102
    assert server.violations == []


@pytest.mark.parametrize("typed", ["It ships today.", ""])
def test_the_quick_start_runs_as_pasted(
    server: StrictServer, monkeypatch: pytest.MonkeyPatch, typed: str
) -> None:
    """With nothing but the address and the key in the environment, as after the setup step."""
    documented(monkeypatch, server, SECRET)
    monkeypatch.setattr("builtins.input", lambda _prompt: typed)
    World(server)
    section = README.split("\n## Quick start\n")[1].split("\n## ")[0]
    pasted = re.findall(r"```python\n(.*?)```", section, re.S)
    assert len(pasted) == 3
    for source in pasted:
        exec(compile(source, "quick start", "exec"), {})  # noqa: S102
    assert len(server.called("conversations_reply")) == (1 if typed else 0)
    assert server.violations == []


def test_the_recipe_clears_no_conversation_whose_last_reply_has_no_known_end(
    server: StrictServer, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    documented(monkeypatch, server, SECRET)
    world = World(server)
    [source] = [source for _, source in BLOCKS if "reason_for_a_person" in source]
    with CommsClient() as client:
        for world.unsettled, said in [(False, "a program may answer"), (True, "not now, ")]:
            exec(source, {"client": client, "conversation_id": CHAT})  # noqa: S102
            assert capsys.readouterr().out.startswith(said)
        world.unsettled, world.ruled_out = False, "opted_out"
        exec(source, {"client": client, "conversation_id": CHAT})  # noqa: S102
        assert capsys.readouterr().out == "not now: opted_out\n"
        world.ruled_out, world.doubted = None, {CHAT: "has_attachment"}
        exec(source, {"client": client, "conversation_id": CHAT})  # noqa: S102
        assert capsys.readouterr().out == "for a person: has_attachment\n"


@pytest.mark.parametrize("code", ["conversation_version_conflict", "approval_stale"])
def test_the_approval_code_says_when_the_conversation_changed_meanwhile(
    server: StrictServer,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    code: str,
) -> None:
    documented(monkeypatch, server, SECRET)
    World(server, agent=True).overtaken = code
    [source] = [source for _, source in BLOCKS if "client.execute_when_approved(" in source]
    given = {"conversation_id": CHAT, "text": "It ships today.", "version": 4}
    with CommsClient() as client:
        exec(source, {"client": client, **given})  # noqa: S102
    shown = capsys.readouterr().out
    assert f"read the conversation again: {code}" in shown and "accepted" not in shown


@pytest.mark.parametrize(
    "error,said",
    [
        ("ApprovalDeclinedError", "a person said no: nothing was sent"),
        ("ConfirmationInvalidError", "expired or cannot be used any more: nothing was sent"),
        ("ResponseValidationError", "it was sent, but the answer cannot be read"),
        ("ApprovalResultLostError", "do not prepare it again before: approval 1 was used"),
        ("ApprovalOutcomeUnknownError", "do not prepare it again before: approval 1 may have"),
    ],
)
def test_the_approval_code_has_an_answer_to_every_end(
    server: StrictServer,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: str,
    said: str,
) -> None:
    cls = getattr(apexai_comms, error)
    if issubclass(cls, apexai_comms.ApiError):
        raised = cls(status=0, code=None, message="", operation="")
    elif cls is apexai_comms.ResponseValidationError:
        raised = cls("not JSON", operation="")
    else:
        raised = cls("1", None)

    def ends(*_args: object, **_options: object) -> None:
        raise raised

    documented(monkeypatch, server, SECRET)
    World(server, agent=True)
    monkeypatch.setattr(CommsClient, "execute_when_approved", ends)
    [source] = [source for _, source in BLOCKS if "client.execute_when_approved(" in source]
    given = {"conversation_id": CHAT, "text": "It ships today.", "version": 4}
    with CommsClient() as client:
        exec(source, {"client": client, **given})  # noqa: S102
    assert said in capsys.readouterr().out


def test_no_text_says_that_a_key_changes_a_contacts_time_zone() -> None:
    """The contract's own summary says so; the service refuses it to every key."""
    for client in (CommsClient, AsyncCommsClient):
        said = inspect.getdoc(client.contacts_update) or ""
        assert said.startswith("Change a contact's name, notes or tags\n")
        assert "No key can change the time zone" in said
    assert "tags or time zone" not in README
    assert "tags or time zone" not in (inspect.getdoc(models.ContactUpdateRequest) or "")


def test_a_correction_ends_with_the_words_it_corrects() -> None:
    """A newer contract may say it right: then the generator stops instead of guessing."""
    path, method = "/api/v1/contacts/{contact_id}/edit", "post"
    changed = json.loads(json.dumps(CONTRACT))
    changed["paths"][path][method]["summary"] = "Change a contact"
    with pytest.raises(SystemExit, match="contacts_update no longer says"):
        generate.corrected(changed)
    before = json.dumps(CONTRACT)
    assert generate.corrected(CONTRACT) != CONTRACT
    assert json.dumps(CONTRACT) == before, "the contract itself stays as it was published"


@pytest.mark.parametrize("command", COMMANDS, ids=" ".join)
def test_every_command_in_the_readme_runs(
    server: StrictServer, monkeypatch: pytest.MonkeyPatch, command: list[str]
) -> None:
    documented(monkeypatch, server, SECRET)
    World(server)
    argv = [CHAT if word.startswith("<") else word for word in command]
    assert cli.main(argv) == cli.OK
    assert server.violations == []


def test_the_configuration_block_shows_the_real_defaults() -> None:
    [block] = [b for _, b in BLOCKS if b.lstrip().startswith("CommsClient(")]
    call = ast.parse(block).body[0]
    assert isinstance(call, ast.Expr) and isinstance(call.value, ast.Call)
    shown = {kw.arg: ast.literal_eval(kw.value) for kw in call.value.keywords}
    for client in (CommsClient, AsyncCommsClient):
        params = inspect.signature(client).parameters
        assert set(shown) == set(params), client.__name__
        for name, value in shown.items():
            assert params[name].default == value, (client.__name__, name)


def test_the_readme_installs_and_names_this_version() -> None:
    version, contract = apexai_comms.__version__, apexai_comms.CONTRACT_VERSION
    assert set(re.findall(r"comms-sdk@v([\d.]+)", README)) == {version}
    assert f"**Version {version}**" in README and f"contract {contract}" in README
    changes = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert re.findall(r"^## ([\d.]+) \(", changes, re.M)[0] == version
    assert f"contract {contract}" in changes


def test_the_readme_promises_only_what_the_beta_has() -> None:
    assert "invitation-only beta" in README
    for channel in ("SMS", "WhatsApp", "Email", "Phone calls"):
        assert re.search(rf"^\| {channel} \| Not available yet", README, re.M), channel
    # Plain text: no dashes that plain writing does without, and no promises of speed or magic.
    for path in DOCUMENTS:
        text = path.read_text(encoding="utf-8")
        assert "\u2014" not in text and "\u2013" not in text, path.name
        assert not re.search(r"\b(seamless|blazing|powerful|effortless|revolution)", text, re.I)
