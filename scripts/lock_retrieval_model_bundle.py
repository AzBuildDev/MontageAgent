"""Create and verify the immutable lock for a local Retrieval v1 model bundle.

This command never downloads or imports a model.  It inventories an already
staged directory, creates the standard lock without overwriting anything, and
then performs the same full verification used by the production encoder.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Sequence

try:
    from scripts.native_video_retrieval_processor import (
        RetrievalBundleError,
        verify_local_model_bundle,
        write_bundle_lock,
    )
except ModuleNotFoundError:
    from native_video_retrieval_processor import (
        RetrievalBundleError,
        verify_local_model_bundle,
        write_bundle_lock,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Create a no-clobber, content-addressed lock for an existing local "
            "Retrieval v1 model bundle. This command performs no downloads."
        )
    )
    parser.add_argument("bundle_root", type=Path)
    parser.add_argument("--model-id", required=True)
    parser.add_argument("--model-revision", required=True)
    parser.add_argument(
        "--processor-path",
        action="append",
        required=True,
        dest="processor_paths",
        help="POSIX-relative processor file path; repeat for every processor file",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        payload = write_bundle_lock(
            args.bundle_root,
            model_id=args.model_id,
            model_revision=args.model_revision,
            processor_paths=args.processor_paths,
        )
        verified = verify_local_model_bundle(
            args.bundle_root,
            expected_model_id=args.model_id,
            expected_model_revision=args.model_revision,
            expected_processor_paths=args.processor_paths,
            expected_processor_sha256=str(payload["processor_sha256"]),
            expected_bundle_sha256=str(payload["bundle_sha256"]),
        )
    except (OSError, RetrievalBundleError, ValueError) as exc:
        print(f"retrieval model bundle lock failed: {exc}", file=sys.stderr)
        return 2
    print(
        json.dumps(
            {
                **payload,
                "verified_bundle_root": str(verified.root),
            },
            ensure_ascii=False,
            sort_keys=True,
            indent=2,
            allow_nan=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
