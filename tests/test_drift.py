"""Drift: fails when the published API contract is no longer the one this SDK was built from.

Point ``COMMS_CONTRACTS_DIR`` at a directory holding the contract as ApexAi publishes it
(``api-v1.openapi.json`` and its ``history.json``) to run it. Without it the test is skipped,
unless ``COMMS_SDK_REQUIRE_UPSTREAM=1``, which turns the skip into a failure (for a gate that must
not pass silently).

When it fails: copy the new contract with ``python tools/sync_contract.py <that dir>``, which also
regenerates the code, then fix what the regenerated code and these tests show.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
from conftest import CONTRACT, ROOT

from tools.generate import canonical_sha256

MANIFEST = json.loads((ROOT / "contracts" / "MANIFEST.json").read_text(encoding="utf-8"))


def _upstream() -> Path:
    configured = os.environ.get("COMMS_CONTRACTS_DIR")
    if not configured:
        if os.environ.get("COMMS_SDK_REQUIRE_UPSTREAM") == "1":
            pytest.fail("COMMS_SDK_REQUIRE_UPSTREAM=1, but COMMS_CONTRACTS_DIR is not set")
        pytest.skip("set COMMS_CONTRACTS_DIR to the published contract's directory")
    path = Path(configured)
    if not (path / "api-v1.openapi.json").is_file():
        pytest.fail(f"{path} has no api-v1.openapi.json")
    return path


def _operations(contract: dict[str, Any]) -> dict[str, str]:
    return {
        op["operationId"]: canonical_sha256(op)
        for item in contract["paths"].values()
        for op in item.values()
    }


def describe_drift(ours: dict[str, Any], theirs: dict[str, Any]) -> str:
    """What changed between two contracts, by operation and schema name."""
    a, b = _operations(ours), _operations(theirs)
    sa, sb = ours["components"]["schemas"], theirs["components"]["schemas"]
    parts = [f"version {ours['info']['version']} -> {theirs['info']['version']}"]
    for label, names in (
        ("operations added", sorted(set(b) - set(a))),
        ("operations removed", sorted(set(a) - set(b))),
        ("operations changed", sorted(k for k in set(a) & set(b) if a[k] != b[k])),
        ("schemas added", sorted(set(sb) - set(sa))),
        ("schemas removed", sorted(set(sa) - set(sb))),
        (
            "schemas changed",
            sorted(
                k for k in set(sa) & set(sb) if canonical_sha256(sa[k]) != canonical_sha256(sb[k])
            ),
        ),
    ):
        if names:
            parts.append(f"{label}: {', '.join(names)}")
    return "; ".join(parts)


def test_the_published_contract_is_the_one_this_sdk_was_built_from() -> None:
    upstream = json.loads((_upstream() / "api-v1.openapi.json").read_text(encoding="utf-8"))
    if canonical_sha256(upstream) != MANIFEST["sha256"]:
        pytest.fail(
            "the published API contract changed since this SDK was generated ("
            + describe_drift(CONTRACT, upstream)
            + "). Run: python tools/sync_contract.py $COMMS_CONTRACTS_DIR"
        )


def test_the_contract_this_sdk_was_built_from_was_published() -> None:
    history = json.loads((_upstream() / "history.json").read_text(encoding="utf-8"))
    recorded = {
        (entry["artifact"], entry["version"], entry["sha256"]) for entry in history["contracts"]
    }
    assert ("api-v1.openapi.json", MANIFEST["version"], MANIFEST["sha256"]) in recorded


def test_the_drift_report_names_what_changed() -> None:
    changed = json.loads(json.dumps(CONTRACT))
    changed["info"]["version"] = "9.9.9"
    first = next(iter(changed["paths"].values()))
    next(iter(first.values()))["summary"] = "reworded"
    changed["components"]["schemas"]["BrandNew"] = {"type": "object"}
    report = describe_drift(CONTRACT, changed)
    assert report.startswith(f"version {CONTRACT['info']['version']} -> 9.9.9")
    assert "operations changed: audit_events_list" in report
    assert "schemas added: BrandNew" in report
