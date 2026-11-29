"""Fail-closed verification for an already-local Retrieval v1/v2 model bundle.

This command is intentionally read-only.  It is used by the desktop
installer and shares the exact verifier used by the production encoder; it
never resolves a remote model id or downloads files.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.native_video_retrieval_documents import (  # noqa: E402
    load_retrieval_contract_document,
)
from scripts.native_video_retrieval_v2 import (  # noqa: E402
    RetrievalV2ContractError,
    load_retrieval_v2_contract,
)
from scripts.native_video_retrieval_processor import (  # noqa: E402
    verify_local_model_bundle,
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Verify a complete local Retrieval v1/v2 model bundle without downloading."
    )
    parser.add_argument("--bundle-lock", type=Path, required=True)
    parser.add_argument("--contract", type=Path, required=True)
    parser.add_argument("--expected-bundle-sha256", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    lock = args.bundle_lock.expanduser().resolve(strict=True)
    try:
        contract = load_retrieval_v2_contract(args.contract)
    except RetrievalV2ContractError:
        contract = load_retrieval_contract_document(args.contract)
    model = contract["model"]
    verified = verify_local_model_bundle(
        lock.parent,
        expected_model_id=str(model["model_id"]),
        expected_model_revision=str(model["model_revision"]),
        expected_processor_sha256=str(model["processor_sha256"]),
        expected_bundle_sha256=str(args.expected_bundle_sha256).lower(),
        lock_filename=lock.name,
    )
    print(
        "verified local Retrieval v1/v2 model bundle: "
        f"{verified.model_id}@{verified.model_revision} "
        f"bundle_sha256={verified.bundle_sha256}"
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"retrieval model bundle verification failed: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
