#!/usr/bin/env python3
"""Validate the semantic bakeoff's closed-loop iteration ledger."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any


MIN_HOLDOUT_ITERATION = 91
REQUIRED_FIELDS = {
    "iteration",
    "hypothesis",
    "test",
    "evidence",
    "decision",
    "outcome",
    "holdout_access",
}
ALLOWED_DECISIONS = {"keep", "reject", "fix", "observe"}


def validate_log(payload: Any, *, project_root: Path, expected_count: int) -> dict[str, Any]:
    errors: list[str] = []
    if not isinstance(payload, dict):
        return {"success": False, "errors": ["iteration log must be a JSON object"]}
    if payload.get("schema_version") != 1:
        errors.append("schema_version must be 1")
    iterations = payload.get("iterations")
    if not isinstance(iterations, list):
        return {"success": False, "errors": errors + ["iterations must be a list"]}
    if len(iterations) != expected_count:
        errors.append(f"expected {expected_count} iterations, found {len(iterations)}")

    evidence_count = 0
    for offset, row in enumerate(iterations, start=1):
        if not isinstance(row, dict):
            errors.append(f"iteration {offset} must be an object")
            continue
        if set(row) != REQUIRED_FIELDS:
            errors.append(f"iteration {offset} fields differ from the required schema")
        if row.get("iteration") != offset:
            errors.append(f"iteration sequence mismatch at position {offset}")
        for key in ("hypothesis", "test", "outcome"):
            if not isinstance(row.get(key), str) or not row[key].strip():
                errors.append(f"iteration {offset} has empty {key}")
        if row.get("decision") not in ALLOWED_DECISIONS:
            errors.append(f"iteration {offset} has invalid decision")
        expected_holdout = offset >= MIN_HOLDOUT_ITERATION
        if row.get("holdout_access") is not expected_holdout:
            errors.append(
                f"iteration {offset} holdout_access must be {str(expected_holdout).lower()}"
            )
        evidence = row.get("evidence")
        if not isinstance(evidence, list) or not evidence:
            errors.append(f"iteration {offset} must contain evidence paths")
            continue
        for raw_path in evidence:
            if not isinstance(raw_path, str) or not raw_path.strip():
                errors.append(f"iteration {offset} contains an invalid evidence path")
                continue
            candidate = Path(raw_path)
            if not candidate.is_absolute():
                candidate = project_root / candidate
            if not candidate.exists():
                errors.append(f"iteration {offset} evidence does not exist: {raw_path}")
            evidence_count += 1

    freeze = payload.get("freeze")
    if expected_count >= 90:
        if not isinstance(freeze, dict):
            errors.append("freeze metadata is required once iteration 90 is recorded")
        else:
            if freeze.get("holdout_locked_through_iteration") != 90:
                errors.append("freeze must lock holdout through iteration 90")
            hashes = freeze.get("sha256")
            if not isinstance(hashes, dict) or not hashes:
                errors.append("freeze.sha256 must contain frozen artifact hashes")
            elif not all(
                isinstance(path, str)
                and isinstance(digest, str)
                and len(digest) == 64
                for path, digest in hashes.items()
            ):
                errors.append("freeze.sha256 contains an invalid path or digest")

    return {
        "success": not errors,
        "iteration_count": len(iterations),
        "evidence_count": evidence_count,
        "holdout_iteration_count": sum(
            1 for row in iterations if isinstance(row, dict) and row.get("holdout_access") is True
        ),
        "errors": errors,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--log", type=Path, required=True)
    parser.add_argument("--project-root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--expected-count", type=int, default=100)
    args = parser.parse_args(argv)
    try:
        payload = json.loads(args.log.read_text(encoding="utf-8"))
        result = validate_log(
            payload,
            project_root=args.project_root.expanduser().resolve(),
            expected_count=args.expected_count,
        )
    except Exception as exc:
        result = {"success": False, "errors": [f"{type(exc).__name__}: {exc}"]}
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0 if result.get("success") else 1


if __name__ == "__main__":
    sys.exit(main())
