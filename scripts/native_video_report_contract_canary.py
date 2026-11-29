"""Run and verify the real 32-sample Qwen/Gemma report-contract path."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any

try:
    from scripts.native_video_contract import json_sha256, role_report_json_schema, strict_json_loads, validate_role_report
    from scripts.native_video_pipeline import _named_runtime_backend, run_directory
except ModuleNotFoundError:
    from native_video_contract import json_sha256, role_report_json_schema, strict_json_loads, validate_role_report
    from native_video_pipeline import _named_runtime_backend, run_directory


CANARY_VERSION = "native-video-report-contract-canary-1"
CANARY_FPS = 2.0
CANARY_FRAME_COUNT = 32
CANARY_MAX_TOKENS = 4096
ROLE_POINTERS = {
    "generator": "generator_run_id",
    "blind_reviewer": "reviewer_run_id",
    "adjudicator": "adjudicator_run_id",
}
RECEIPT_FIELDS = (
    "sample_count", "sample_times", "sample_fps", "sample_plan_sha256",
    "sample_width", "sample_height", "sample_pixels_sha256", "decoder",
)


class CanaryError(RuntimeError):
    pass


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _json_object(raw: Any, label: str) -> dict[str, Any]:
    value = strict_json_loads(str(raw))
    if not isinstance(value, dict):
        raise CanaryError(f"{label} must be a JSON object")
    return value


def verify_canary(database: Path, *, relative_path: str | None = None) -> dict[str, Any]:
    errors: list[str] = []
    role_receipts: dict[str, tuple[Any, ...]] = {}
    role_results: list[dict[str, Any]] = []
    with sqlite3.connect(database) as connection:
        connection.row_factory = sqlite3.Row
        where = "r.is_current=1 AND c.chunk_index=0"
        params: tuple[Any, ...] = ()
        if relative_path is not None:
            where += " AND a.relative_path=?"
            params = (relative_path,)
        rows = connection.execute(
            f"""SELECT a.attempt_id,a.source_sha256,a.relative_path,
                       c.chunk_id,c.start_seconds,c.end_seconds,
                       c.generator_run_id,c.reviewer_run_id,c.adjudicator_run_id,
                       r.final_status
                FROM native_video_attempts a
                JOIN native_video_chunks c ON c.attempt_id=a.attempt_id
                JOIN native_video_reports r ON r.attempt_id=a.attempt_id
                WHERE {where}
                ORDER BY a.created_at DESC,a.attempt_id DESC LIMIT 2""",
            params,
        ).fetchall()
        if len(rows) != 1:
            raise CanaryError("canary target must resolve to exactly one current first chunk")
        target = rows[0]
        for role, pointer in ROLE_POINTERS.items():
            run = connection.execute(
                "SELECT * FROM native_video_runs WHERE run_id=?",
                (target[pointer],),
            ).fetchone()
            if run is None or run["role"] != role:
                errors.append(f"{role}: current run pointer is missing or wrong")
                continue
            try:
                raw = _json_object(run["raw_output_json"], f"{role} raw output")
                parsed = _json_object(run["parsed_output_json"], f"{role} parsed output")
                runtime = _json_object(run["runtime_config_json"], f"{role} runtime config")
            except (CanaryError, TypeError, ValueError, json.JSONDecodeError) as exc:
                errors.append(str(exc))
                continue
            manifest = runtime.get("sample_manifest")
            if not isinstance(manifest, list) or len(manifest) != CANARY_FRAME_COUNT:
                errors.append(f"{role}: sample_manifest must contain exactly 32 entries")
                continue
            frame_ids = tuple(str(item.get("frame_id")) for item in manifest if isinstance(item, dict))
            if len(frame_ids) != CANARY_FRAME_COUNT or len(set(frame_ids)) != CANARY_FRAME_COUNT:
                errors.append(f"{role}: frame ids are missing or duplicated")
                continue
            deterministic_canvas = runtime.get("canvas_layout")
            report_errors = validate_role_report(
                parsed,
                float(target["end_seconds"]) - float(target["start_seconds"]),
                frame_ids=frame_ids,
                deterministic_canvas_layout=str(deterministic_canvas),
            )
            errors.extend(f"{role}: {item}" for item in report_errors)
            expected_schema_sha = json_sha256(
                role_report_json_schema(frame_ids, canvas_layout=str(deterministic_canvas))
            )
            if run["schema_sha256"] != expected_schema_sha:
                errors.append(f"{role}: stored dynamic schema SHA mismatch")
            if raw.get("returncode") != 0:
                errors.append(f"{role}: backend return code is not zero")
            output_tokens = raw.get("output_tokens")
            if not isinstance(output_tokens, int) or not 0 <= output_tokens < CANARY_MAX_TOKENS:
                errors.append(f"{role}: output token telemetry is invalid")
            receipt = tuple(json.dumps(raw.get(field), sort_keys=True) for field in RECEIPT_FIELDS)
            role_receipts[role] = receipt
            if raw.get("sample_count") != CANARY_FRAME_COUNT:
                errors.append(f"{role}: sample_count is not 32")
            role_results.append({
                "role": role,
                "model_id": run["model_id"],
                "model_revision": run["model_revision"],
                "run_id": run["run_id"],
                "schema_sha256": run["schema_sha256"],
                "prompt_sha256": run["prompt_sha256"],
                "sample_count": raw.get("sample_count"),
                "sample_plan_sha256": raw.get("sample_plan_sha256"),
                "sample_pixels_sha256": raw.get("sample_pixels_sha256"),
                "output_tokens": output_tokens,
                "token_headroom": CANARY_MAX_TOKENS - output_tokens if isinstance(output_tokens, int) else None,
                "completion_reason": "complete_json" if isinstance(output_tokens, int) and output_tokens < CANARY_MAX_TOKENS else "max_tokens",
            })
    if len(set(role_receipts.values())) != 1:
        errors.append("role sample receipts are not identical")
    receipt = {
        "version": CANARY_VERSION,
        "status": "passed" if not errors else "failed",
        "database_sha256": _sha256_file(database),
        "source_sha256": target["source_sha256"],
        "attempt_id": target["attempt_id"],
        "chunk_id": target["chunk_id"],
        "final_status": target["final_status"],
        "fps": CANARY_FPS,
        "max_tokens": CANARY_MAX_TOKENS,
        "roles": role_results,
        "errors": errors,
    }
    if errors:
        raise CanaryError(json.dumps(receipt, ensure_ascii=False, indent=2))
    return receipt


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--media-file", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--receipt", type=Path, required=True)
    parser.add_argument("--backend", choices=("cuda", "mlx"), default="cuda")
    parser.add_argument("--primary-model", required=True)
    parser.add_argument("--primary-revision", required=True)
    parser.add_argument("--review-model", required=True)
    parser.add_argument("--review-revision", required=True)
    args = parser.parse_args()
    run_directory(
        args.input,
        args.output,
        backend=_named_runtime_backend(args.backend),
        primary_model=(args.primary_model, args.primary_revision),
        review_model=(args.review_model, args.review_revision),
        fps=CANARY_FPS,
        max_tokens=CANARY_MAX_TOKENS,
        segment_policy="segmented",
        chunk_seconds=CANARY_FRAME_COUNT / CANARY_FPS,
        overlap_seconds=0.0,
        media_file=args.media_file,
        source_root_id="report-contract-canary",
    )
    selected = Path(args.media_file).expanduser()
    if not selected.is_absolute():
        selected = args.input / selected
    relative_path = selected.resolve().relative_to(args.input.resolve()).as_posix()
    receipt = verify_canary(args.output, relative_path=relative_path)
    args.receipt.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(receipt, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
