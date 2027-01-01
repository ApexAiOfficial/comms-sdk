#!/usr/bin/env python3
"""Break each guard on purpose and check that the tests notice.

``tools/mutants.json`` lists the mutants: a file, an exact piece of its text, and what to replace
it with (``nth`` picks one occurrence when the text appears more than once). For each one this
script applies the change to a copy of the repository and runs the test suite there. A mutant the
suite still passes ("survived") means a guard is not tested: the run fails. The repository itself
is never changed, and several copies are worked at once.

A mutant of the generator (``"regenerate": true``) also regenerates the code before the suite
runs, so the behaviour tests must catch it, not only the check that the generated code is fresh.

Usage::

    python tools/mutate.py            # every mutant
    python tools/mutate.py retry-cap  # only the named ones
    python tools/mutate.py --jobs 2   # two at a time
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
MUTANTS = ROOT / "tools" / "mutants.json"
#: What the suite reads. A name that is missing (from the source distribution) is left out.
COPIED = (
    "src", "tests", "tools", "contracts", "examples", ".github", "pyproject.toml",
    "README.md", "CHANGELOG.md", "CONTRIBUTING.md", "SECURITY.md", "LICENSE", "NOTICE",
    "requirements-dev.txt", "requirements-oldest.txt",
)  # fmt: skip
#: The quick test files that guard the most, first; then the rest of the suite. The order changes
#: how soon a mutant dies, never whether it survives: a survivor passed every file.
SOONEST = (
    "test_transport.py", "test_safety.py", "test_retries.py", "test_approvals.py",
    "test_errors.py", "test_pagination.py", "test_models.py", "test_compatibility.py",
    "test_contract.py", "test_webhooks.py", "test_helpers.py", "test_end_to_end.py",
)  # fmt: skip
#: Where the tests of one file's guards are.
GUARDED_BY = {
    "webhooks.py": "test_webhooks.py",
    "worker.py": "test_helpers.py",
    "_following.py": "test_approvals.py",
    "_helpers.py": "test_helpers.py",
    "_steps.py": "test_helpers.py",
    "scopes.py": "test_docs.py",
    "cli.py": "test_cli.py",
    "hand_over_doubtful_email.py": "test_examples.py",
    "async_hand_over_doubtful_email.py": "test_examples.py",
    "reply_with_approval.py": "test_examples.py",
    "async_reply_with_approval.py": "test_examples.py",
    "reply_with_confirmation.py": "test_examples.py",
}


def _apply(text: str, find: str, replace: str, nth: int | None) -> str:
    count = text.count(find)
    if nth is None:
        if count != 1:
            raise SystemExit(f"expected exactly one occurrence, found {count}: {find!r}")
        return text.replace(find, replace)
    if count <= nth:
        raise SystemExit(f"occurrence {nth} not found ({count} in all): {find!r}")
    start = -1
    for _ in range(nth + 1):
        start = text.index(find, start + 1)
    return text[:start] + replace + text[start + len(find) :]


def _copy(to: Path) -> Path:
    to.mkdir()
    for name in COPIED:
        source = ROOT / name
        if source.is_dir():
            shutil.copytree(source, to / name, ignore=shutil.ignore_patterns("__pycache__"))
        elif source.is_file():
            shutil.copy2(source, to / name)
    return to


def _run(root: Path, *arguments: str) -> int:
    return subprocess.run(  # noqa: S603 - this interpreter, in a copy of this repository
        [sys.executable, "-B", *arguments], cwd=root, capture_output=True, check=False
    ).returncode


def _suite(root: Path, changed: str = "") -> int:
    first = GUARDED_BY.get(Path(changed).name)

    def order(path: Path) -> tuple[bool, int, str]:
        place = SOONEST.index(path.name) if path.name in SOONEST else len(SOONEST)
        return path.name != first, place, path.name

    files = sorted(root.glob("tests/test_*.py"), key=order)
    names = [str(p.relative_to(root)) for p in files]
    return _run(root, "-m", "pytest", "-q", "-x", "-p", "no:randomly", *names)


def _survives(root: Path, mutant: dict[str, Any]) -> bool:
    """Whether the suite of the copy at ``root`` passes with this mutant in it."""
    path = root / mutant["file"]
    generated = [*(root / "src" / "apexai_comms").glob("*.py")] if mutant.get("regenerate") else []
    originals = {p: p.read_text(encoding="utf-8") for p in {path, *generated}}
    try:
        changed = _apply(originals[path], mutant["find"], mutant["replace"], mutant.get("nth"))
        path.write_text(changed, encoding="utf-8")
        if generated and _run(root, "tools/generate.py") != 0:
            return False  # the generator itself broke: caught
        return _suite(root, mutant["file"]) == 0
    finally:
        for p, text in originals.items():
            p.write_text(text, encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("names", nargs="*", help="the mutants to try (default: all)")
    jobs = max(1, (os.cpu_count() or 2) - 1)
    parser.add_argument("--jobs", type=int, default=jobs, help=f"at once (default {jobs})")
    args = parser.parse_args(argv)
    mutants = json.loads(MUTANTS.read_text(encoding="utf-8"))
    unknown = set(args.names) - {m["id"] for m in mutants}
    if unknown:
        raise SystemExit(f"unknown mutants: {sorted(unknown)}")
    chosen = [m for m in mutants if not args.names or m["id"] in args.names]
    for m in chosen:  # an entry that no longer fits the code stops the run before it begins
        _apply(
            (ROOT / m["file"]).read_text(encoding="utf-8"), m["find"], m["replace"], m.get("nth")
        )
    with tempfile.TemporaryDirectory(prefix="apexai-comms-mutants-") as scratch:
        copies: queue.Queue[Path] = queue.Queue()
        for number in range(max(1, args.jobs)):
            copies.put(_copy(Path(scratch) / f"copy{number}"))
        if _suite(copies.queue[0]) != 0:
            print("the suite fails without any mutant: fix that first", file=sys.stderr)
            return 1

        def attempt(mutant: dict[str, Any]) -> bool:
            root = copies.get()
            try:
                return _survives(root, mutant)
            finally:
                copies.put(root)

        survived = []
        with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
            for mutant, lives in zip(chosen, pool.map(attempt, chosen), strict=True):
                print(f"{'SURVIVED' if lives else 'killed':8} {mutant['id']}: {mutant['why']}")
                sys.stdout.flush()
                if lives:
                    survived.append(mutant["id"])
    print(f"{len(chosen) - len(survived)} of {len(chosen)} mutants killed")
    if survived:
        print("survived: " + ", ".join(survived), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
