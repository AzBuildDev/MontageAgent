#!/usr/bin/env python3
"""Benchmark a local blind visual reviewer without trusting model agreement."""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import Counter
from pathlib import Path
from typing import Any

import run_semantic_model_benchmark as base
from prepare_semantic_benchmark import canonical_sha256, read_json, sha256_file, write_json


SCHEMA_VERSION = 1
BLIND_OPTIONS = {"temperature": 0, "seed": 43, "num_ctx": 8192, "num_predict": 768}
EXPLANATION_OPTIONS = {"temperature": 0, "seed": 44, "num_ctx": 8192, "num_predict": 512}

BLIND_SYSTEM_PROMPT = """You are an independent local visual reviewer.
Inspect only the supplied image pixels. Do not read or infer from filenames,
folders, metadata, prior model text, or place names. Return concise Chinese
summary_zh and concrete visible facts. Be conservative about people, OCR,
setting, time of day, and quality defects. Use visible_text=[] when text is not
legible, and never emit an empty text row. A still image cannot prove audio,
identity, exact location, capture platform, or camera motion. Return only JSON
matching the supplied schema."""

EXPLANATION_SYSTEM_PROMPT = """You are explaining a machine-detected conflict.
Use the image pixels, the already-locked blind observation, and the candidate
description only. Explain each supplied conflict briefly in Chinese. Do not
change or override the deterministic severity. Unknown facts remain unknown.
Return only JSON matching the supplied schema."""

FACT_OPPOSITES: dict[str, tuple[str, ...]] = {
    "beach": ("railway_station", "train_interior", "city_street", "torii", "shrine"),
    "railway_station": ("beach", "torii", "shrine"),
    "train_interior": ("beach", "city_street", "torii", "shrine"),
    "city_street": ("train_interior", "torii", "shrine"),
    "torii": ("railway_station", "train_interior", "city_street"),
    "shrine": ("railway_station", "train_interior", "city_street"),
    "car": ("train_front", "train_interior"),
}

QUALITY_OPPOSITES: dict[str, tuple[str, ...]] = {
    "mild_motion_blur": ("severe_blur", "unusable_frame"),
    "severe_blur": ("mild_motion_blur",),
    "unusable_frame": ("mild_motion_blur",),
}


def explanation_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "conflict_explanations": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "field": {"type": "string", "minLength": 1},
                        "explanation_zh": {"type": "string", "minLength": 1},
                    },
                    "required": ["field", "explanation_zh"],
                    "additionalProperties": False,
                },
            },
            "uncertainties": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["conflict_explanations", "uncertainties"],
        "additionalProperties": False,
    }


def parse_explanation(response: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    if response.get("done") is False:
        return None, "Ollama returned done=false"
    message = response.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str) or not content.strip():
        return None, "Ollama response content is empty"
    if content.lstrip().startswith("```"):
        return None, "invalid raw JSON: markdown fences are forbidden"
    try:
        value = json.loads(content)
    except json.JSONDecodeError as exc:
        return None, f"invalid raw JSON: {exc}"
    if not isinstance(value, dict) or set(value) != {"conflict_explanations", "uncertainties"}:
        return value if isinstance(value, dict) else None, "explanation fields differ"
    explanations = value.get("conflict_explanations")
    uncertainties = value.get("uncertainties")
    if not isinstance(explanations, list) or not isinstance(uncertainties, list):
        return value, "explanation lists are invalid"
    if not all(isinstance(item, str) for item in uncertainties):
        return value, "uncertainties must be strings"
    for row in explanations:
        if not isinstance(row, dict) or set(row) != {"field", "explanation_zh"}:
            return value, "conflict explanation fields differ"
        if not all(isinstance(row[key], str) and row[key].strip() for key in row):
            return value, "conflict explanation values must be non-empty strings"
    return value, None


def frame_lookup(dataset: dict[str, Any]) -> dict[tuple[str, int], dict[str, Any]]:
    result: dict[tuple[str, int], dict[str, Any]] = {}
    for clip in dataset.get("videos") or []:
        clip_key = str(clip.get("clip_key") or "")
        for frame in clip.get("frames") or []:
            result[(clip_key, int(frame["index"]))] = frame
    return result


def validate_cases(cases: dict[str, Any], dataset: dict[str, Any]) -> list[dict[str, Any]]:
    if int(cases.get("schema_version") or 0) != SCHEMA_VERSION:
        raise ValueError("Unsupported reviewer case schema")
    if cases.get("dataset_sha256") != dataset.get("dataset_sha256"):
        raise ValueError("Reviewer cases and dataset hashes do not match")
    rows = cases.get("cases")
    if not isinstance(rows, list) or not rows:
        raise ValueError("Reviewer cases must be a non-empty list")
    lookup = frame_lookup(dataset)
    seen: set[str] = set()
    valid: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Reviewer case rows must be objects")
        case_id = str(row.get("case_id") or "")
        if not case_id or case_id in seen:
            raise ValueError(f"Duplicate or empty reviewer case id: {case_id}")
        seen.add(case_id)
        key = (str(row.get("clip_key") or ""), int(row.get("frame_index") or 0))
        if key not in lookup:
            raise ValueError(f"Reviewer case frame is absent from dataset: {case_id}")
        if row.get("expected") not in {"pass", "needs_review", "fail"}:
            raise ValueError(f"Invalid expected verdict: {case_id}")
        candidate = row.get("candidate")
        if not isinstance(candidate, dict) or not isinstance(candidate.get("facts"), list):
            raise ValueError(f"Invalid candidate payload: {case_id}")
        valid.append(row)
    return valid


def evidence_from_observation(observation: dict[str, Any]) -> list[str]:
    values = [
        *(str(item) for item in observation.get("facts") or []),
        str(observation.get("summary_zh") or ""),
        str(observation.get("time_of_day") or ""),
        str(observation.get("setting") or ""),
    ]
    return base.positive_claims(values)


def fact_supported(evidence: list[str], fact: str) -> bool:
    return base.concept_present(evidence, fact, base.CONCEPT_ALIASES)


def conflicting_fact(evidence: list[str], fact: str) -> str | None:
    for opposite in FACT_OPPOSITES.get(fact, ()):
        if fact_supported(evidence, opposite):
            return opposite
    return None


def compare_candidate(observation: dict[str, Any], case: dict[str, Any]) -> dict[str, Any]:
    candidate = case["candidate"]
    frame_index = int(case["frame_index"])
    conflicts: list[dict[str, Any]] = []
    uncertainties: list[str] = []
    unconfirmed_facts: list[str] = []
    unconfirmed_quality: list[str] = []

    def add(field: str, observed: Any, proposed: Any, severity: str, reason: str) -> None:
        conflicts.append(
            {
                "field": field,
                "frame_index": frame_index,
                "observed": observed,
                "candidate": proposed,
                "severity": severity,
                "reason": reason,
            }
        )

    observed_time = str(observation.get("time_of_day") or "unknown")
    candidate_time = str(candidate.get("time_of_day") or "unknown")
    if candidate_time != "unknown":
        if observed_time == "unknown":
            uncertainties.append("time_of_day")
        elif candidate_time != observed_time:
            severity = "hard" if {candidate_time, observed_time} == {"day", "night"} else "mild"
            add("time_of_day", observed_time, candidate_time, severity, "time-of-day disagreement")

    observed_setting = str(observation.get("setting") or "unknown")
    candidate_setting = str(candidate.get("setting") or "unknown")
    if candidate_setting != "unknown":
        if observed_setting == "unknown":
            uncertainties.append("setting")
        elif candidate_setting != observed_setting:
            severity = "hard" if {candidate_setting, observed_setting} == {"indoor", "outdoor"} else "mild"
            add("setting", observed_setting, candidate_setting, severity, "indoor/outdoor disagreement")

    observed_count = int(observation.get("people_count") or 0)
    observed_presence = observed_count > 0
    if isinstance(candidate.get("people_present"), bool):
        candidate_presence = bool(candidate["people_present"])
        if candidate_presence != observed_presence:
            add("people_presence", observed_presence, candidate_presence, "hard", "visible-person presence disagreement")
    if isinstance(candidate.get("people_count"), int) and observed_presence:
        candidate_count = int(candidate["people_count"])
        if candidate_count != observed_count:
            add("people_count", observed_count, candidate_count, "mild", "visible-person count differs")

    evidence = evidence_from_observation(observation)
    for fact in candidate.get("facts") or []:
        fact = str(fact)
        if fact_supported(evidence, fact):
            continue
        opposite = conflicting_fact(evidence, fact)
        if opposite:
            add("facts", opposite, fact, "hard", "mutually incompatible scene facts")
        else:
            unconfirmed_facts.append(fact)

    observed_text = [base.normalize_ocr(str(row.get("text") or "")) for row in observation.get("visible_text") or []]
    observed_text = [value for value in observed_text if value]
    for text in candidate.get("visible_text") or []:
        normalized = base.normalize_ocr(str(text))
        if normalized and not any(normalized in value or value in normalized for value in observed_text):
            add("visible_text", observed_text, text, "mild", "OCR text is not confirmed by blind observation")

    quality_evidence = [
        *(str(item) for item in observation.get("quality_issues") or []),
        str(observation.get("summary_zh") or ""),
    ]
    for issue in candidate.get("quality_issues") or []:
        issue = str(issue)
        if base.concept_present(quality_evidence, issue, base.QUALITY_ALIASES):
            continue
        opposite = next(
            (value for value in QUALITY_OPPOSITES.get(issue, ()) if base.concept_present(quality_evidence, value, base.QUALITY_ALIASES)),
            None,
        )
        if opposite:
            add("quality_issues", opposite, issue, "mild", "quality severity disagreement")
        else:
            unconfirmed_quality.append(issue)

    severity = "pass"
    if any(row["severity"] == "hard" for row in conflicts):
        severity = "fail"
    elif conflicts or uncertainties:
        severity = "needs_review"
    return {
        "verdict": severity,
        "conflicts": conflicts,
        "uncertainties": sorted(set(uncertainties)),
        "unconfirmed_facts": unconfirmed_facts,
        "unconfirmed_quality_issues": unconfirmed_quality,
        "frame_coverage": 1.0,
    }


def request_blind_observation(
    client: base.OllamaClient,
    *,
    model: str,
    clip_key: str,
    frame_index: int,
    frame: dict[str, Any],
) -> dict[str, Any]:
    path = Path(str(frame["review_path"]))
    started_at = base.utc_now()
    result: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "request_id": f"blind-{base.safe_slug(clip_key)}-f{frame_index:02d}",
        "clip_key": clip_key,
        "frame_indices": [frame_index],
        "model": model,
        "mode": "reviewer_blind",
        "started_at": started_at,
        "images": [{"path": str(path.resolve()), "sha256": frame["review_sha256"]}],
    }
    try:
        response = client.chat(
            model=model,
            image_paths=[path],
            expected_hashes=[str(frame["review_sha256"])],
            prompt=f"Blindly inspect review frame {frame_index}. No candidate description is available.",
            schema=base.frame_schema(),
            options=dict(BLIND_OPTIONS),
            system_prompt=BLIND_SYSTEM_PROMPT,
        )
        prediction, error = base.parse_prediction(response["response"], "frame", [frame_index])
        result.update(
            {
                "success": error is None,
                "error": error,
                "prediction": prediction,
                "raw_response": response["response"],
                "metrics": base.response_metrics(response["response"], response["wall_time_ms"]),
            }
        )
    except Exception as exc:
        result.update({"success": False, "error": f"{type(exc).__name__}: {exc}", "prediction": None, "raw_response": None, "metrics": {}})
    result["finished_at"] = base.utc_now()
    return result


def request_explanation(
    client: base.OllamaClient,
    *,
    model: str,
    case: dict[str, Any],
    frame: dict[str, Any],
    observation: dict[str, Any],
    comparison: dict[str, Any],
) -> dict[str, Any]:
    case_id = str(case["case_id"])
    path = Path(str(frame["review_path"]))
    prompt = (
        "Explain the deterministic conflicts below. Do not override severity.\n"
        f"Blind observation: {json.dumps(observation, ensure_ascii=False, sort_keys=True)}\n"
        f"Candidate: {json.dumps(case['candidate'], ensure_ascii=False, sort_keys=True)}\n"
        f"Conflicts: {json.dumps(comparison['conflicts'], ensure_ascii=False, sort_keys=True)}"
    )
    record: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "request_id": f"explain-{base.safe_slug(case_id)}",
        "case_id": case_id,
        "clip_key": case["clip_key"],
        "frame_indices": [case["frame_index"]],
        "model": model,
        "mode": "reviewer_explanation",
        "started_at": base.utc_now(),
        "images": [{"path": str(path.resolve()), "sha256": frame["review_sha256"]}],
    }
    try:
        response = client.chat(
            model=model,
            image_paths=[path],
            expected_hashes=[str(frame["review_sha256"])],
            prompt=prompt,
            schema=explanation_schema(),
            options=dict(EXPLANATION_OPTIONS),
            system_prompt=EXPLANATION_SYSTEM_PROMPT,
        )
        prediction, error = parse_explanation(response["response"])
        record.update(
            {
                "success": error is None,
                "error": error,
                "prediction": prediction,
                "raw_response": response["response"],
                "metrics": base.response_metrics(response["response"], response["wall_time_ms"]),
            }
        )
    except Exception as exc:
        record.update({"success": False, "error": f"{type(exc).__name__}: {exc}", "prediction": None, "raw_response": None, "metrics": {}})
    record["finished_at"] = base.utc_now()
    return record


def load_cached(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    value = read_json(path)
    return value if isinstance(value, dict) else None


def summarize(case_rows: list[dict[str, Any]], blind_records: list[dict[str, Any]], explanation_records: list[dict[str, Any]]) -> dict[str, Any]:
    confusion = Counter((str(row["expected"]), str(row["comparison"]["verdict"])) for row in case_rows)
    expected_counts = Counter(str(row["expected"]) for row in case_rows)
    exact = sum(row["expected"] == row["comparison"]["verdict"] for row in case_rows)
    hard_detected = sum(row["expected"] == "fail" and row["comparison"]["verdict"] != "pass" for row in case_rows)
    hard_failed = sum(row["expected"] == "fail" and row["comparison"]["verdict"] == "fail" for row in case_rows)
    mild_detected = sum(row["expected"] == "needs_review" and row["comparison"]["verdict"] != "pass" for row in case_rows)
    pass_false_positive = sum(row["expected"] == "pass" and row["comparison"]["verdict"] != "pass" for row in case_rows)
    blind_wall = [float((row.get("metrics") or {}).get("wall_time_ms") or 0) for row in blind_records]
    explain_wall = [float((row.get("metrics") or {}).get("wall_time_ms") or 0) for row in explanation_records]

    def divide(value: int, total: int) -> float | None:
        return round(value / total, 6) if total else None

    return {
        "case_count": len(case_rows),
        "blind_frame_count": len(blind_records),
        "blind_success_count": sum(bool(row.get("success")) for row in blind_records),
        "blind_coverage_rate": divide(sum(bool(row.get("success")) for row in blind_records), len(blind_records)),
        "exact_verdict_accuracy": divide(exact, len(case_rows)),
        "hard_error_detection_recall": divide(hard_detected, expected_counts["fail"]),
        "hard_fail_recall": divide(hard_failed, expected_counts["fail"]),
        "hard_error_false_release_rate": divide(expected_counts["fail"] - hard_detected, expected_counts["fail"]),
        "mild_error_detection_recall": divide(mild_detected, expected_counts["needs_review"]),
        "pass_false_positive_rate": divide(pass_false_positive, expected_counts["pass"]),
        "explanation_request_count": len(explanation_records),
        "explanation_success_rate": divide(sum(bool(row.get("success")) for row in explanation_records), len(explanation_records)),
        "mean_blind_wall_time_ms": round(statistics.fmean(blind_wall), 3) if blind_wall else None,
        "mean_explanation_wall_time_ms": round(statistics.fmean(explain_wall), 3) if explain_wall else None,
        "confusion": {f"{expected}->{predicted}": count for (expected, predicted), count in sorted(confusion.items())},
        "machine_review_gate_pass": (
            bool(blind_records)
            and all(bool(row.get("success")) for row in blind_records)
            and expected_counts["fail"] > 0
            and hard_detected == expected_counts["fail"]
        ),
    }


def run(args: argparse.Namespace) -> dict[str, Any]:
    output_root = base.validate_benchmark_output(Path(args.output))
    output_root.mkdir(parents=True, exist_ok=True)
    base.require_free_space(output_root, max(0.0, args.minimum_free_gib))
    client = base.OllamaClient(args.ollama_url, args.timeout)
    model_info = client.model_info(args.model)
    dataset_path = Path(args.dataset).expanduser().resolve()
    cases_path = Path(args.cases).expanduser().resolve()
    dataset = read_json(dataset_path)
    case_document = read_json(cases_path)
    cases = validate_cases(case_document, dataset)
    lookup = frame_lookup(dataset)
    run_dir = base.run_directory(output_root, model_info, "reviewer", "blind", "development", args.run_id)
    configuration = {
        "benchmark_version": "semantic-reviewer-benchmark-v1",
        "model": model_info,
        "dataset_path": str(dataset_path),
        "dataset_sha256": dataset.get("dataset_sha256"),
        "cases_path": str(cases_path),
        "cases_sha256": sha256_file(cases_path),
        "blind_prompt_sha256": base.byte_sha256(BLIND_SYSTEM_PROMPT.encode("utf-8")),
        "explanation_prompt_sha256": base.byte_sha256(EXPLANATION_SYSTEM_PROMPT.encode("utf-8")),
        "blind_schema_sha256": canonical_sha256(base.frame_schema()),
        "explanation_schema_sha256": canonical_sha256(explanation_schema()),
        "blind_options": BLIND_OPTIONS,
        "explanation_options": EXPLANATION_OPTIONS,
    }
    manifest = base.ensure_run_manifest(
        run_dir,
        {
            "schema_version": SCHEMA_VERSION,
            "configuration": configuration,
            "ollama_version": client.version(),
            "runtime_before": base.runtime_snapshot(client, output_root),
        },
        resume=args.resume,
    )

    blind_records: list[dict[str, Any]] = []
    observations: dict[tuple[str, int], dict[str, Any]] = {}
    unique_frames = sorted({(str(row["clip_key"]), int(row["frame_index"])) for row in cases})
    for clip_key, frame_index in unique_frames:
        request_id = f"blind-{base.safe_slug(clip_key)}-f{frame_index:02d}"
        path = run_dir / "blind" / f"{request_id}.json"
        record = load_cached(path) if args.resume else None
        if record is None:
            record = request_blind_observation(
                client,
                model=str(model_info["resolved_model"]),
                clip_key=clip_key,
                frame_index=frame_index,
                frame=lookup[(clip_key, frame_index)],
            )
            write_json(path, record)
        blind_records.append(record)
        if record.get("success") and isinstance(record.get("prediction"), dict):
            observations[(clip_key, frame_index)] = record["prediction"]
        write_json(
            run_dir / "progress.json",
            {
                "updated_at": base.utc_now(),
                "stage": "blind",
                "completed": len(blind_records),
                "total": len(unique_frames),
                "successful": sum(bool(row.get("success")) for row in blind_records),
            },
        )

    case_rows: list[dict[str, Any]] = []
    explanation_records: list[dict[str, Any]] = []
    for case in cases:
        key = (str(case["clip_key"]), int(case["frame_index"]))
        observation = observations.get(key)
        if observation is None:
            comparison = {
                "verdict": "needs_review",
                "conflicts": [],
                "uncertainties": ["blind_observation_failed"],
                "frame_coverage": 0.0,
            }
        else:
            comparison = compare_candidate(observation, case)
        explanation = None
        if observation is not None and comparison["verdict"] != "pass" and not args.skip_explanations:
            request_id = f"explain-{base.safe_slug(str(case['case_id']))}"
            path = run_dir / "explanations" / f"{request_id}.json"
            explanation = load_cached(path) if args.resume else None
            if explanation is None:
                explanation = request_explanation(
                    client,
                    model=str(model_info["resolved_model"]),
                    case=case,
                    frame=lookup[key],
                    observation=observation,
                    comparison=comparison,
                )
                write_json(path, explanation)
            explanation_records.append(explanation)
        case_rows.append(
            {
                "case_id": case["case_id"],
                "clip_key": case["clip_key"],
                "frame_index": case["frame_index"],
                "expected": case["expected"],
                "candidate": case["candidate"],
                "blind_observation": observation,
                "comparison": comparison,
                "explanation": explanation.get("prediction") if isinstance(explanation, dict) else None,
            }
        )
        write_json(
            run_dir / "progress.json",
            {
                "updated_at": base.utc_now(),
                "stage": "cases",
                "completed": len(case_rows),
                "total": len(cases),
                "explanation_requests": len(explanation_records),
            },
        )

    metrics = summarize(case_rows, blind_records, explanation_records)
    report = {
        "schema_version": SCHEMA_VERSION,
        "run_dir": str(run_dir.resolve()),
        "configuration": configuration,
        "metrics": metrics,
        "cases": case_rows,
        "runtime_after": base.runtime_snapshot(client, output_root),
    }
    write_json(run_dir / "report.json", report)
    manifest.update(
        {
            "status": "completed",
            "completed_at": base.utc_now(),
            "blind_request_count": len(blind_records),
            "explanation_request_count": len(explanation_records),
            "report_path": str((run_dir / "report.json").resolve()),
        }
    )
    write_json(run_dir / "run_manifest.json", manifest)
    return report


def parser() -> argparse.ArgumentParser:
    value = argparse.ArgumentParser(description=__doc__)
    value.add_argument("--dataset", required=True)
    value.add_argument("--cases", required=True)
    value.add_argument("--output", required=True)
    value.add_argument("--model", required=True)
    value.add_argument("--run-id")
    value.add_argument("--ollama-url", default=base.DEFAULT_OLLAMA_URL)
    value.add_argument("--timeout", type=float, default=240.0)
    value.add_argument("--minimum-free-gib", type=float, default=30.0)
    value.add_argument("--resume", action="store_true")
    value.add_argument("--skip-explanations", action="store_true")
    return value


def main() -> int:
    args = parser().parse_args()
    try:
        report = run(args)
    except Exception as exc:
        print(json.dumps({"success": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1
    print(json.dumps({"success": True, "report_path": str(Path(report["run_dir"]) / "report.json")}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
