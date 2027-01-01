"""The repository holds a client and nothing of the service it calls."""

from __future__ import annotations

import ast
import hashlib
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import ROOT

from apexai_comms import AsyncCommsClient, CommsClient

PYTHON_FILES = sorted(
    p
    for p in ROOT.rglob("*.py")
    if not any(part in {".venv", "build", "dist", "__pycache__"} for part in p.parts)
)
EXAMPLES = sorted((ROOT / "examples").glob("*.py"))
#: Installed for the development tools, and imported only by the examples.
EXAMPLE_IMPORTS = {"fastapi"}
ALLOWED_IMPORTS = {
    "enum",
    "__future__", "argparse", "ast", "asyncio", "base64", "binascii", "collections", "concurrent",
    "conftest", "dataclasses", "datetime", "email", "functools", "hashlib", "hmac", "http", "httpx",
    "inspect", "ipaddress", "json", "keyword", "logging", "math", "os", "pathlib", "pydantic",
    "pytest", "queue", "re", "runpy", "shutil", "socket", "strict_server", "struct", "subprocess",
    "sys", "tarfile", "tempfile", "test_webhooks", "threading", "time", "tomllib", "tools",
    "traceback", "types", "typing", "urllib", "uuid", "venv", "world", "zipfile", "zlib",
    "apexai_comms",
}  # fmt: skip


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.add(node.module.split(".")[0])
    return found


def test_nothing_imports_the_service_or_anything_unexpected() -> None:
    for path in PYTHON_FILES:
        allowed = ALLOWED_IMPORTS | (EXAMPLE_IMPORTS if path in EXAMPLES else set())
        unexpected = _imports(path) - allowed
        assert not unexpected, f"{path.relative_to(ROOT)} imports {sorted(unexpected)}"


def test_the_package_depends_only_on_httpx_and_pydantic() -> None:
    tomllib = pytest.importorskip("tomllib")
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    names = {re.split(r"[<>=!~ ]", d)[0] for d in project["dependencies"]}
    assert names == {"httpx", "pydantic"}


#: Every way text could tell a reader to fetch, install or start software.
_FETCH = re.compile(
    r"\b(?:pip3? install|uv (?:pip )?(?:install|add)|poetry add|git clone|docker (?:run|pull)"
    r"|docker compose|curl|wget)\b[^\n]*",
    re.IGNORECASE,
)
#: The only ones allowed: this SDK itself, and its own development tools.
_ALLOWED_FETCHES = (
    re.compile(r'pip install "git\+https://github\.com/ApexAiOfficial/comms-sdk(?:@[\w.-]+)?"'),
    re.compile(r"pip install --require-hashes -r requirements-(?:dev|oldest)\.txt"),
    re.compile(r"git clone https://github\.com/ApexAiOfficial/comms-sdk$"),
)


def _text_files() -> list[Path]:
    workflows = (ROOT / ".github").rglob("*.yml")
    return [*PYTHON_FILES, *ROOT.glob("*.md"), *(ROOT / "docs").rglob("*.md"), *workflows]


def test_no_text_tells_anyone_how_to_obtain_or_run_the_service() -> None:
    """The service is ApexAi's to run. The only install or fetch a file here may describe is
    this SDK's own (and its development tools): an allowlist, so no name of the service's has
    to be written down to be refused."""
    for path in _text_files():
        if path.name == "test_repository.py":
            continue
        text = path.read_text(encoding="utf-8")
        for found in _FETCH.finditer(text):
            line = found.group(0)
            assert any(allowed.search(line) for allowed in _ALLOWED_FETCHES), (
                f"{path.relative_to(ROOT)}: {line}"
            )
        assert not re.search(r"self[- ]?host", text, re.IGNORECASE), path.relative_to(ROOT)


def test_the_fetch_allowlist_refuses_anything_else() -> None:
    for line in (
        "pip install some-service",
        "git clone https://github.com/ApexAiOfficial/some-service",
        "docker run example/service",
        'pip install "git+https://github.com/ApexAiOfficial/other"',
    ):
        found = _FETCH.search(line)
        assert found is not None, line
        assert not any(allowed.search(found.group(0)) for allowed in _ALLOWED_FETCHES), line


@pytest.mark.parametrize("path", EXAMPLES, ids=[p.name for p in EXAMPLES])
def test_examples_compile_and_take_the_key_from_the_environment(path: Path) -> None:
    source = path.read_text(encoding="utf-8")
    compile(source, str(path), "exec")
    assert "cb_" not in source, "an example must never hold a key"
    assert "CommsClient(" in source or "webhooks.receive(" in source
    assert "base_url" not in source, "the address comes from the environment too"


def test_there_are_examples() -> None:
    assert len(EXAMPLES) >= 5


def test_the_generated_code_is_up_to_date_by_the_generators_own_check() -> None:
    done = subprocess.run(  # noqa: S603 - this interpreter and a file of this repository
        [sys.executable, str(ROOT / "tools" / "generate.py"), "--check"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize(
    "name",
    ["README.md", "LICENSE", "NOTICE", "SECURITY.md", "CHANGELOG.md", "CONTRIBUTING.md",
     "src/apexai_comms/py.typed"],
)  # fmt: skip
def test_the_repository_files_exist(name: str) -> None:
    assert (ROOT / name).is_file()


def test_the_version_is_written_in_one_place() -> None:
    tomllib = pytest.importorskip("tomllib")
    settings = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert "version" not in settings["project"] and settings["project"]["dynamic"] == ["version"]
    assert settings["tool"]["hatch"]["version"]["path"] == "src/apexai_comms/_version.py"


# ---------------------------------------------------------------- where this repository points


def _tracked() -> list[Path]:
    """The files of the repository, or of the source distribution, which has no history."""
    git = shutil.which("git")
    if git is not None and (ROOT / ".git").exists():
        listed = subprocess.run(  # noqa: S603 - git, asked for this repository's files
            [git, "ls-files", "-z"], cwd=ROOT, capture_output=True, text=True, check=True
        )
        return [
            ROOT / name for name in listed.stdout.split("\0") if name and (ROOT / name).is_file()
        ]
    return [p for p in ROOT.rglob("*") if p.is_file() and "__pycache__" not in p.parts]


#: Names that no public file may hold, as sha256 digests of each in lower case with "-" between its
#: words. Digests, so that this file does not tell them.
_PRIVATE_NAMES = {
    "ae18f919d5c0e423d4af5c0c83c807fd78c2d0bc7d778f0549a543f1b2247a44",
}


def _digest(name: str) -> str:
    return hashlib.sha256(name.encode()).hexdigest()


def _private_lines(text: str) -> list[int]:
    """The lines that hold a private name: whole words joined by ``-`` or ``_``, alone or inside a
    longer name, in any case. Only the numbers, so that a failure does not print the name."""
    found = []
    for number, line in enumerate(text.splitlines(), 1):
        for token in re.findall(r"[a-z0-9]+(?:[-_]+[a-z0-9]+)+", line.lower()):
            words = re.split(r"[-_]+", token)
            ends = range(2, len(words) + 1)
            names = {"-".join(words[start:end]) for end in ends for start in range(end - 1)}
            if any(_digest(name) in _PRIVATE_NAMES for name in names):
                found.append(number)
    return found


def test_no_file_or_file_name_holds_a_private_name() -> None:
    for path in _tracked():
        name = path.relative_to(ROOT).as_posix()
        in_its_name = bool(_private_lines(name))
        assert not in_its_name, f"{name}: its name"
        lines = _private_lines(path.read_text(encoding="utf-8"))
        assert lines == [], f"{name}: lines {lines}"


def test_the_private_name_check_notices_each_spelling(monkeypatch: pytest.MonkeyPatch) -> None:
    """A public name stands in for the private ones."""
    assert _PRIVATE_NAMES and all(re.fullmatch(r"[0-9a-f]{64}", d) for d in _PRIVATE_NAMES)
    assert _private_lines("Comms Bot, comms-sdk, comms_plugin and apexai-comms") == []
    monkeypatch.setattr(sys.modules[__name__], "_PRIVATE_NAMES", {_digest("comms-sdk")})
    for wrong in (
        "comms-sdk", "comms_sdk", "COMMS_SDK_DIR", "Comms-Sdk", "my-comms_sdk-v2", "comms__sdk",
        "https://github.com/ApexAiOfficial/comms-sdk.git", "src/comms_sdk/main.py", "`comms-sdk`s",
    ):  # fmt: skip
        assert _private_lines(f"fine\n{wrong}\n") == [2], wrong
    for fine in ("Comms SDK", "comms sdk", "comms-sdks", "telecomms-sdk", "comms-the-sdk"):
        assert _private_lines(fine) == [], fine


#: The only hosts a file may name: reserved names nobody can own, this machine, and public pages.
_RESERVED = re.compile(r"(?:.+\.)?(?:example|test|localhost)")
_PUBLIC = {"github.com", "apexaiofficial.com", "www.apache.org"}
_HOST = re.compile(r"(?:https?|wss?)://(?:[^/\s\"'`<>@]*@)?(\[[0-9a-f:]+\]|[\w.-]+)", re.IGNORECASE)
#: Private, carrier and link-local networks. This machine's own 127.0.0.1 is not one.
_PRIVATE = re.compile(
    r"(?<![\d.])(?:10\.\d{1,3}|192\.168|169\.254|172\.(?:1[6-9]|2\d|3[01])"
    r"|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7]))\.\d{1,3}\.\d{1,3}(?![\d.])"
)
#: Names of tunnels and home networks, in two halves so that this file does not hold one.
_TUNNELS = [
    first + second
    for first, second in (
        ("ts", ".net"), ("trycloud", "flare"), ("ng", "rok"), ("tail", "scale"), ("tail", "net"),
        ("local", "tunnel"), ("loca", ".lt"), ("serve", "o.net"), ("duck", "dns"), ("no-", "ip."),
        ("cloudflare", "d"), (".lo", "cal:"), (".la", "n/"),
    )
]  # fmt: skip


def _wrong_addresses(text: str) -> list[str]:
    found = [
        host
        for host in _HOST.findall(text)
        if not (_RESERVED.fullmatch(host) or host in _PUBLIC or host in ("127.0.0.1", "[::1]"))
    ]
    found += _PRIVATE.findall(text)
    return found + [n for n in _TUNNELS if re.search(re.escape(n) + r"(?![a-z])", text.lower())]


def test_no_file_names_a_real_server_a_tunnel_or_a_private_address() -> None:
    """A user always gives the address. Examples use reserved names or this machine."""
    files = _tracked()
    assert len(files) > 40
    for path in files:
        text = path.read_text(encoding="utf-8").replace("\\.", ".")  # as in a pattern
        if path.name == "test_repository.py":
            text = text.partition("def test_the_address_rule_notices_each_kind")[0]
        text = text.replace("http://192.0.2.5:8000", "")  # reserved for documentation
        wrong = _wrong_addresses(text)
        assert not wrong, f"{path.relative_to(ROOT)}: {wrong}"


def test_the_address_rule_notices_each_kind() -> None:
    for wrong in (
        "https://comms.real-company.com/api/v1", "http://203.0.113.9:8000", "http://my-desk:8000",
        "10.1.2.3", "192.168.1.20", "172.20.0.2", "100.101.102.103",
        *(f"my.{name} " for name in _TUNNELS),
    ):  # fmt: skip
        assert _wrong_addresses(wrong), wrong
    for fine in ("https://comms.example", "http://127.0.0.1:8000", "http://[::1]:8000", "1.15.1"):
        assert not _wrong_addresses(fine), fine


def test_the_client_has_no_default_address(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("COMMS_API_URL", raising=False)
    for client in (CommsClient, AsyncCommsClient):
        with pytest.raises(ValueError, match="COMMS_API_URL"):
            client("cb_k_x")


# ---------------------------------------------------------------- the workflow

WORKFLOWS = sorted((ROOT / ".github").rglob("workflows/*.yml"))


@pytest.mark.skipif(not (ROOT / ".github").is_dir(), reason="the source distribution has no CI")
def test_ci_runs_on_hosted_runners_with_pinned_actions_and_read_rights() -> None:
    assert WORKFLOWS
    for path in WORKFLOWS:
        text = path.read_text(encoding="utf-8")
        jobs = re.split(r"(?m)^jobs:\n", text)[1]
        names = re.findall(r"(?m)^  (\w+):\n", jobs)
        assert names
        # Anybody can open a pull request here, so every job runs on GitHub's own machines.
        assert re.findall(r"runs-on: (.+)", text) == ["ubuntu-latest"] * len(names)
        assert "pull_request_target" not in text and "secrets." not in text
        for action in re.findall(r"uses: (.+)", text):
            assert re.fullmatch(r"actions/[\w-]+@[0-9a-f]{40}  # v\d+\.\d+\.\d+", action), action
        assert re.findall(r"(?m)^ *permissions:\n((?: +.+\n)+)", text) == ["  contents: read\n"]
        assert "persist-credentials: false" in text


@pytest.mark.skipif(not (ROOT / ".github").is_dir(), reason="the source distribution has no CI")
def test_ci_tests_the_lowest_and_the_newest_python() -> None:
    settings = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    named = re.findall(r'Python :: (3\.\d+)"', settings)
    text = "".join(path.read_text(encoding="utf-8") for path in WORKFLOWS)
    assert f'python: ["{named[0]}", "{named[-1]}"]' in text
    assert f'requires-python = ">={named[0]}"' in settings
