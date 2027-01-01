"""The repository holds a client and nothing of the service it calls."""

from __future__ import annotations

import ast
import codecs
import functools
import hashlib
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
from conftest import ROOT

from apexai_comms import AsyncCommsClient, CommsClient

EXAMPLES = sorted((ROOT / "examples").glob("*.py"))
#: Installed for the development tools, and imported only by the examples.
EXAMPLE_IMPORTS = {"fastapi"}
ALLOWED_IMPORTS = {
    "codecs", "contextlib", "enum",
    "__future__", "argparse", "ast", "asyncio", "base64", "binascii", "collections", "concurrent",
    "conftest", "dataclasses", "datetime", "email", "functools", "hashlib", "hmac", "http", "httpx",
    "inspect", "ipaddress", "json", "keyword", "logging", "math", "os", "pathlib", "pydantic",
    "pytest", "queue", "re", "runpy", "shutil", "socket", "strict_server", "struct", "subprocess",
    "sys", "tarfile", "tempfile", "test_webhooks", "threading", "time", "tomllib", "tools",
    "traceback", "types", "typing", "urllib", "uuid", "venv", "world", "zipfile", "zlib",
    "apexai_comms",
}  # fmt: skip


def _imports(source: str) -> dict[str, int]:
    """The top-level modules a source imports, and a line that does."""
    found: dict[str, int] = {}
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found |= {alias.name.split(".")[0]: node.lineno for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found[node.module.split(".")[0]] = node.lineno
    return found


def test_nothing_imports_the_service_or_anything_unexpected() -> None:
    for number, path in enumerate(_published(), 1):
        if path.suffix != ".py":
            continue
        allowed = ALLOWED_IMPORTS | (EXAMPLE_IMPORTS if path in EXAMPLES else set())
        imports = _imports(_text_of(path))
        unexpected = sorted(line for name, line in imports.items() if name not in allowed)
        assert unexpected == [], f"lines of file {number} of git ls-files"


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


def _tells_how_to_get_something_else(line: str) -> bool:
    fetches = [found.group(0) for found in _FETCH.finditer(line)]
    return any(not any(rule.search(fetch) for rule in _ALLOWED_FETCHES) for fetch in fetches)


def test_no_text_tells_anyone_how_to_obtain_or_run_the_service() -> None:
    """The service is ApexAi's to run. The only install or fetch a file here may describe is
    this SDK's own (and its development tools): an allowlist, so no name of the service's has
    to be written down to be refused."""
    self_hosting = re.compile(r"self[- ]?host", re.IGNORECASE)
    for number, path in enumerate(_published(), 1):
        if path.name == "test_repository.py" or path.suffix not in {".py", ".md", ".yml"}:
            continue
        text = _text_of(path)
        fetches = _numbered(text, _tells_how_to_get_something_else)
        assert fetches == [], f"file {number} of git ls-files"
        assert _numbered(text, self_hosting.search) == [], f"file {number} of git ls-files"


def test_the_fetch_allowlist_refuses_anything_else() -> None:
    for line in (
        "pip install some-service",
        "git clone https://github.com/ApexAiOfficial/some-service",
        "docker run example/service",
        'pip install "git+https://github.com/ApexAiOfficial/other"',
    ):
        assert _tells_how_to_get_something_else(line), line
    assert not _tells_how_to_get_something_else(
        "git clone https://github.com/ApexAiOfficial/comms-sdk"
    )


@pytest.mark.parametrize("path", EXAMPLES, ids=[p.name for p in EXAMPLES])
def test_examples_compile_and_take_the_key_from_the_environment(path: Path) -> None:
    source = path.read_text(encoding="utf-8")
    compile(source, str(path), "exec")
    # Each a bare yes or no: pytest would print the source, and with it a key.
    holds_a_key = "cb_" in source
    assert not holds_a_key, "an example must never hold a key"
    uses_the_sdk = "CommsClient(" in source or "webhooks.receive(" in source
    assert uses_the_sdk
    names_an_address = "base_url" in source
    assert not names_an_address, "the address comes from the environment too"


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


# ---------------------------------------------------------------- what this repository publishes
#
# Anybody can read the log of a run here. So a failure names the kind of thing it found, the place
# of the file in ``git ls-files`` (from 1) and the lines, never what it found nor the file's name.


@functools.cache
def _published() -> list[Path]:
    """The files of the repository, or of the source distribution, which has no history. A symbolic
    link is one of them also when nothing is where it leads."""
    git = shutil.which("git")
    if git is not None and (ROOT / ".git").exists():
        listed = subprocess.run(  # noqa: S603 - git, asked for this repository's files
            [git, "ls-files", "-z"], cwd=ROOT, capture_output=True, text=True, check=True
        )
        return [ROOT / name for name in listed.stdout.split("\0") if name]
    found = (p for p in ROOT.rglob("*") if "__pycache__" not in p.parts)
    return sorted(p for p in found if p.is_file() or p.is_symlink())


#: The marks of each encoding, the longer first: UTF-32's begins with UTF-16's.
_MARKS = (
    (codecs.BOM_UTF32_LE, "utf-32"),
    (codecs.BOM_UTF32_BE, "utf-32"),
    (codecs.BOM_UTF16_LE, "utf-16"),
    (codecs.BOM_UTF16_BE, "utf-16"),
    (codecs.BOM_UTF8, "utf-8-sig"),
)


def _text_of(path: Path) -> str:
    """What Git publishes of a file: of a symbolic link, where it leads. The mark a file begins with
    tells its encoding; without one it is UTF-8."""
    if path.is_symlink():
        return os.readlink(path)
    data = path.read_bytes() if path.is_file() else b""
    encoding = next((name for mark, name in _MARKS if data.startswith(mark)), "utf-8")
    return data.decode(encoding, "replace")


def _numbered(text: str, wrong: Callable[[str], object]) -> list[int]:
    """The lines of a text in which something is wrong, by number."""
    return [number for number, line in enumerate(text.splitlines(), 1) if wrong(line)]


#: What no public file may hold, as sha256 digests, so that this file does not tell it: names in
#: lower case without their separators, and the first part of an identifier with its "_".
_PRIVATE_NAMES = {
    "7393f7126fce34d9420d1cbc39251443f30d05aadf4486244443ac3a46d0a060",
}
_PRIVATE_PREFIXES = {
    "6c6ee38c2c3c4f3dad862fb340cc55b89e1f7fcaac8da4b4ba927084a28e6423",
}


def _digest(name: str) -> str:
    return hashlib.sha256(name.encode()).hexdigest()


@functools.cache
def _holds_a_private_name(word: str) -> bool:
    """Whether any part of a word, in lower case and without what joins its parts (``-``, ``_``,
    ``.`` and the first two as a link writes them), is a private name."""
    plain = re.sub("[-_.]|%2d|%5f", "", word.lower())
    return any(
        _digest(plain[start:end]) in _PRIVATE_NAMES
        for start in range(len(plain))
        for end in range(start + 4, min(start + 40, len(plain)) + 1)
    )


def _is_private(line: str) -> bool:
    words = re.findall(r"[A-Za-z0-9_.%-]{4,}", line)
    beginnings = re.findall(r"\b([A-Za-z0-9]+_)[a-z]", line)
    return any(map(_holds_a_private_name, words)) or any(
        _digest(beginning) in _PRIVATE_PREFIXES for beginning in beginnings
    )


_KEY = re.compile(
    "|".join(
        (
            # A short word, perhaps more of them, and a long body with a digit: aa_test_...
            r"\b[A-Za-z]{2,10}(?:[-_][A-Za-z0-9]{1,12}){0,4}[-_]"
            r"(?=[A-Za-z]*[0-9])[A-Za-z0-9]{16,}(?![A-Za-z0-9])",
            # A body that holds "-" or "_" itself, after a beginning that only keys have.
            r"\b(?:sk|pk|rk|whsec|xox[a-z]|gh[a-z]|github_pat|glpat)[-_](?=[\w-]*[0-9])[\w-]{20,}",
            r"\bAKIA[0-9A-Z]{16}\b",
            r"\b[0-9]{8,10}:[\w-]{35}(?![\w-])",
            r"\beyJ[\w-]{10,}\.[\w-]{10,}",
            r"-----BEGIN [A-Z ]*PRIVATE KEY",
            r"Bearer [A-Za-z0-9_\-]{12,}",
        )
    )
)
_HOME = re.compile(r"/home/[A-Za-z]|/Users/[A-Za-z]|\b[A-Za-z]:[\\/]+Users[\\/]")
_EMAIL = re.compile(r"[\w.+%-]+@((?:[\w-]+\.)+[A-Za-z]{2,})")


def _holds_an_email_address(line: str) -> bool:
    """One that is not support's, nor at a name that nobody can own."""
    return any(
        found.group(0) != "support@apexaiofficial.com" and not _RESERVED.fullmatch(found.group(1))
        for found in _EMAIL.finditer(line)
    )


_SECRET: dict[str, Callable[[str], object]] = {
    "a private name": _is_private,
    "a key": _KEY.search,
    "a home directory": _HOME.search,
    "an e-mail address": _holds_an_email_address,
    # Such as UTF-16 without its mark: the other checks cannot read it. No file here is binary.
    "a zero byte": re.compile("\0").search,
}


def _findings(name: str, text: str) -> dict[str, list[int]]:
    """Each kind of wrong thing and the lines that hold it. Line 0 is the file's own name."""
    found = {
        what: [0] * bool(wrong(name)) + _numbered(text, wrong) for what, wrong in _SECRET.items()
    }
    return {what: lines for what, lines in found.items() if lines}


def test_no_file_or_file_name_holds_anything_private() -> None:
    wrong = {
        number: found
        for number, path in enumerate(_published(), 1)
        if (found := _findings(path.relative_to(ROOT).as_posix(), _text_of(path)))
    }
    assert not wrong, f"by the place in git ls-files: {wrong}"


def test_the_private_name_check_notices_each_spelling(monkeypatch: pytest.MonkeyPatch) -> None:
    """Public names stand in for the private ones."""
    assert all(re.fullmatch(r"[0-9a-f]{64}", d) for d in _PRIVATE_NAMES | _PRIVATE_PREFIXES)
    assert _PRIVATE_NAMES and _PRIVATE_PREFIXES
    assert _findings("a.md", "Comms Bot, comms-sdk, apexai_comms and mcp__comms__reply") == {}
    module = sys.modules[__name__]
    monkeypatch.setattr(module, "_PRIVATE_NAMES", {_digest("replyqueue")})
    monkeypatch.setattr(module, "_PRIVATE_PREFIXES", {_digest("queue_")})
    _holds_a_private_name.cache_clear()
    try:
        for wrong in (
            "reply-queue", "reply_queue", "REPLY_QUEUE_DIR", "Reply-Queue", "my-reply_queue-v2",
            "reply__queue", "ApexAiOfficial/reply-queue.git", "src/reply_queue/main.py",
            "`reply-queue`s", "reply-queues", "autoreply-queue", "ReplyQueue", "myreplyqueues2",
            "queue_reads", "from queue_reads import x", "reply.queue", "see my.reply.queue.",
            "a%2Freply%2Dqueue", "reply%2dqueue", "reply%5Fqueue",
        ):  # fmt: skip
            assert _findings("a.md", f"fine\n{wrong}\n") == {"a private name": [2]}, wrong
            assert _findings(wrong, "fine") == {"a private name": [0]}, wrong
        for fine in ("Reply queue", "reply-the-queue", "queue", "I reply. Queue it", "a_queue"):
            assert _findings("a.md", fine) == {}, fine
    finally:
        _holds_a_private_name.cache_clear()


def test_the_key_check_notices_each_kind() -> None:
    """Each in parts, so that this file does not hold one."""
    body = "4eC39HqLyjWDarjtT1zdp7dc"
    for index, key in enumerate(
        (
            "_".join(("sk", "test", body)), "_".join(("sk", "live", body)), "_".join(("cb", body)),
            "_".join(("github", "pat", "11ABCDEFG0", body)),
            "-".join(("sk", "ant", "api03", "aB3_dE-fG", body)),
            "AK" + "IA" + "IOSFODNN7EXAMPLE", ":".join(("123456789", "AAbb0" * 7)),
            "-----BEGIN RSA PRIVATE" + " KEY-----", "Bearer " + body,
        )
    ):  # fmt: skip
        noticed = _findings("a.md", f"fine\n\nKEY={key}\n") == {"a key": [3]}
        assert noticed, index
    assert _findings("a.md", 'CommsClient("cb_...") and conversations_reply_prepare') == {}


def test_home_directories_and_addresses_are_noticed() -> None:
    """In parts too."""
    for what, examples in {
        "a home directory": (
            "see /home" + "/somebody/x", "/Users" + "/Somebody", "C:\\Users" + "\\Somebody",
            "C:/Users" + "/Somebody",
        ),
        "an e-mail address": (
            "somebody@" + "mail.com", "some.body+x@" + "sub.mail.org",
            "sales@" + "apexaiofficial.com", "support@" + "apexaiofficial.com.mail.org",
        ),
    }.items():  # fmt: skip
        for index, example in enumerate(examples):
            noticed = _findings("a.md", f"fine\n\n{example}\n") == {what: [3]}
            assert noticed, (what, index)
    for fine in (
        "write to support@apexaiofficial.com.", "a@comms.example", "user:pass@comms.example.test",
        "comms-sdk.git@v0.2.1", "@pytest.fixture", "/homepage", "the home/away page",
    ):  # fmt: skip
        assert _findings("a.md", fine) == {}, fine


@pytest.mark.parametrize(
    "encoding,mark,what",
    [
        ("utf-16-le", codecs.BOM_UTF16_LE, "a home directory"),
        ("utf-16-be", codecs.BOM_UTF16_BE, "a home directory"),
        ("utf-32-le", codecs.BOM_UTF32_LE, "a home directory"),
        ("utf-8", codecs.BOM_UTF8, "a home directory"),
        ("utf-16-le", b"", "a zero byte"),
    ],
)
def test_text_in_another_encoding_is_read_or_refused(
    tmp_path: Path, encoding: str, mark: bytes, what: str
) -> None:
    (tmp_path / "a.md").write_bytes(mark + ("/home" + "/somebody").encode(encoding))
    assert _findings("a.md", _text_of(tmp_path / "a.md")) == {what: [1]}


def test_a_link_to_nowhere_is_read_too(tmp_path: Path) -> None:
    """Git publishes where a symbolic link leads, also when nothing is there."""
    (tmp_path / "link").symlink_to("../to/nowhere")
    assert _text_of(tmp_path / "link") == "../to/nowhere"


# ---------------------------------------------------------------- where this repository points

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
    files = _published()
    assert len(files) > 40
    for number, path in enumerate(files, 1):
        text = _text_of(path).replace("\\.", ".")  # as in a pattern
        if path.name == "test_repository.py":
            text = text.partition("def test_the_address_rule_notices_each_kind")[0]
        text = text.replace("http://192.0.2.5:8000", "")  # reserved for documentation
        assert _numbered(text, _wrong_addresses) == [], f"file {number} of git ls-files"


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
        reaches_secrets = "pull_request_target" in text or "secrets." in text
        assert not reaches_secrets
        for action in re.findall(r"uses: (.+)", text):
            assert re.fullmatch(r"actions/[\w-]+@[0-9a-f]{40}  # v\d+\.\d+\.\d+", action), action
        assert re.findall(r"(?m)^ *permissions:\n((?: +.+\n)+)", text) == ["  contents: read\n"]
        keeps_no_credentials = "persist-credentials: false" in text
        assert keeps_no_credentials


@pytest.mark.skipif(not (ROOT / ".github").is_dir(), reason="the source distribution has no CI")
def test_ci_tests_the_lowest_and_the_newest_python() -> None:
    settings = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    named = re.findall(r'Python :: (3\.\d+)"', settings)
    text = "".join(path.read_text(encoding="utf-8") for path in WORKFLOWS)
    assert f'python: ["{named[0]}", "{named[-1]}"]' in text
    assert f'requires-python = ">={named[0]}"' in settings
