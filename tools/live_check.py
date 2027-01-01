#!/usr/bin/env python3
"""Run the client against a real workspace, and say what worked.

The address and the key come from ``COMMS_API_URL`` and ``COMMS_API_KEY``; there is no default for
either, and the key is never printed. By default it only reads: every list and settings method the
key's scopes allow, one item each. Nothing it prints is a customer's: only method names, counts and
error codes.

With ``--write`` it also creates one support tag with a name of its own, renames it and archives
it, and touches nothing it did not create. It sends no message, ever.

    python tools/live_check.py
    python tools/live_check.py --write
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from apexai_comms import (  # noqa: E402
    OPERATION_SCOPES,
    ApiError,
    CommsClient,
    CommsError,
    ConfirmationRequiredError,
)


def plain_reads() -> dict[str, bool]:
    """The reads that need no id and no search text, and whether each takes a ``limit``."""
    contract = json.loads((ROOT / "contracts" / "api-v1.openapi.json").read_text(encoding="utf-8"))
    found = {}
    for path, item in contract["paths"].items():
        read = item.get("get")
        if read is None or "{" in path:
            continue
        queries = [p for p in read.get("parameters", []) if p["in"] == "query"]
        if not any(p.get("required") for p in queries):
            found[read["operationId"]] = any(p["name"] == "limit" for p in queries)
    return dict(sorted(found.items()))


def _size(result: Any) -> str:
    items = getattr(result, "items", None)
    return f"{len(items)} items" if isinstance(items, list) else type(result).__name__


class Report:
    """One line per step; any failure makes the run fail."""

    def __init__(self) -> None:
        self.failed = 0

    def step(self, name: str, call: Any) -> Any:
        try:
            result = call()
        except CommsError as error:
            self.failed += 1
            # The code says enough: a message could quote the workspace's data.
            code = error.code if isinstance(error, ApiError) else type(error).__name__
            print(f"FAILED  {name}: {code}")
            return None
        print(f"ok      {name}: {_size(result)}")
        return result


def _write(client: CommsClient, report: Report) -> None:
    name = f"sdk-check-{uuid.uuid4().hex[:8]}"
    try:
        tag = client.support_tags_create({"name": name})
    except ConfirmationRequiredError:
        print("skipped the writes: this key needs a person's approval for them")
        return
    except CommsError as error:
        report.failed += 1
        print(f"FAILED  support_tags_create: {getattr(error, 'code', type(error).__name__)}")
        return
    print("ok      support_tags_create: one tag of this check's own")
    renamed = {"name": f"{name}-b"}
    report.step("support_tags_rename", lambda: client.support_tags_rename(tag.id, renamed))
    report.step("support_tags_archive", lambda: client.support_tags_archive(tag.id))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--write", action="store_true", help="also create, rename and archive one support tag"
    )
    args = parser.parse_args(argv)
    try:
        client = CommsClient()
    except ValueError as error:  # it names the setting, never the key
        print(error, file=sys.stderr)
        return 2
    report = Report()
    with client:
        key = report.step("credential_get", client.credential_get)
        if key is None:
            return 1
        held, skipped = set(key.scopes), []
        for name, takes_limit in plain_reads().items():
            if name == "credential_get":
                continue
            if not held.issuperset(OPERATION_SCOPES[name]):
                skipped.append(name)
                continue
            method = getattr(client, name)
            report.step(name, lambda m=method, o={"limit": 1} if takes_limit else {}: m(**o))
        if skipped:
            print(f"skipped {len(skipped)} reads outside the key's scopes: {', '.join(skipped)}")
        if args.write:
            _write(client, report)
    print("everything asked for worked" if not report.failed else f"{report.failed} failed")
    return int(report.failed > 0)


if __name__ == "__main__":
    raise SystemExit(main())
