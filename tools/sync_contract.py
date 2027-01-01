#!/usr/bin/env python3
"""Copy a published version of the API contract into this SDK and regenerate the code.

Usage::

    python tools/sync_contract.py <directory>

The directory holds the contract as ApexAi publishes it: ``api-v1.openapi.json`` and its
``history.json``. The copy is refused unless ``history.json`` records that exact version, so the
SDK only ever follows a version that was published. Every field the new version adds to an answer is
recorded in ``contracts/ADDITIONS.json``: a server on an earlier version does not send it, so its
model field may be ``None``. Then review the regenerated code, update the
tests, the README and the changelog, and raise the SDK's version.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.generate import ADDITIONS, CONTRACT, Generator, canonical_sha256, read_additions
from tools.generate import main as generate

MANIFEST = CONTRACT.parent / "MANIFEST.json"


def added_answer_fields(
    ours: dict[str, Any], theirs: dict[str, Any], recorded: dict[str, str]
) -> dict[str, str]:
    """``recorded``, brought up to ``theirs``: each answer field it adds to a schema ``ours``
    already has, with its version. A field of a new schema is not listed: an older server leaves
    the whole object out."""
    version = theirs["info"]["version"]
    before, after = ours["components"]["schemas"], theirs["components"]["schemas"]
    answers = Generator(theirs, {}).response_names
    found = {
        name: since
        for name, since in recorded.items()
        if name.partition(".")[2] in after.get(name.partition(".")[0], {}).get("properties", {})
    }
    for schema in sorted(set(before) & answers):
        known = before[schema].get("properties", {})
        for field in after[schema].get("properties", {}):
            if field not in known:
                found.setdefault(f"{schema}.{field}", version)
    return dict(sorted(found.items()))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "contracts_dir", type=Path, help="a directory holding the published contract"
    )
    args = parser.parse_args(argv)
    source = args.contracts_dir / "api-v1.openapi.json"
    text = source.read_text(encoding="utf-8")
    contract = json.loads(text)
    sha = canonical_sha256(contract)
    version = contract["info"]["version"]
    history = json.loads((args.contracts_dir / "history.json").read_text(encoding="utf-8"))
    recorded = {(e["artifact"], e["version"], e["sha256"]) for e in history["contracts"]}
    if ("api-v1.openapi.json", version, sha) not in recorded:
        print(
            f"refused: {version} ({sha[:12]}) is not in the contract's history.json",
            file=sys.stderr,
        )
        return 1
    ours = json.loads(CONTRACT.read_text(encoding="utf-8"))
    additions = added_answer_fields(ours, contract, read_additions())
    CONTRACT.write_text(text, encoding="utf-8")
    ADDITIONS.write_text(json.dumps(additions, indent=2) + "\n", encoding="utf-8")
    manifest = {
        "artifact": "api-v1.openapi.json",
        "source": "the Comms API contract ApexAi publishes",
        "version": version,
        "sha256": sha,
    }
    MANIFEST.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"contract {version} ({sha[:12]}) copied")
    return generate([])


if __name__ == "__main__":
    raise SystemExit(main())
