#!/usr/bin/env python3
"""Build a deterministic local editing plan from a read-only v9 index."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
import sqlite3
import tempfile
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

try:
    from scripts.native_video_v9_readonly import open_readonly, sha256_file
except ModuleNotFoundError:
    from native_video_v9_readonly import open_readonly, sha256_file


PLAN_FORMAT = "native-video-v9-r2-deterministic-editing-plan-1"
REQUIRED_TABLES = {
    "native_video_editing_indexes",
    "native_video_editing_segments",
}


@dataclass(frozen=True)
class Segment:
    relative_path: str
    source_sha256: str
    clip_id: str
    attempt_id: str
    segment_index: int
    start_seconds: float
    end_seconds: float
    editing_status: str
    semantic_status: str
    stable_facts: tuple[dict[str, Any], ...]
    candidate_facts: tuple[dict[str, Any], ...]
    disputed_facts: tuple[dict[str, Any], ...]
    editor_tags: tuple[str, ...]

    @property
    def duration(self) -> float:
        return self.end_seconds - self.start_seconds

    @property
    def automatic_facts(self) -> tuple[dict[str, Any], ...]:
        return tuple(
            fact
            for fact in self.stable_facts
            if fact.get("usable_for_auto_edit") is True
        )

    @property
    def automatic_tokens(self) -> frozenset[str]:
        values = {_token(tag) for tag in self.editor_tags}
        values.update(
            _token(fact.get("value"))
            for fact in self.automatic_facts
            if isinstance(fact.get("value"), (str, int, float, bool))
        )
        return frozenset(value for value in values if value)


def canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def json_sha256(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _token(value: Any) -> str:
    if value is None:
        return ""
    return " ".join(
        str(value).strip().casefold().replace("_", " ").replace("-", " ").split()
    )


def _json_array(value: str, field: str) -> tuple[Any, ...]:
    parsed = json.loads(value)
    if not isinstance(parsed, list):
        raise RuntimeError(f"{field} must be a JSON array")
    return tuple(parsed)


def _verify_tables(connection: sqlite3.Connection) -> None:
    present = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    missing = sorted(REQUIRED_TABLES - present)
    if missing:
        raise RuntimeError(f"missing required tables: {', '.join(missing)}")


def load_segments(database: Path) -> list[Segment]:
    with closing(open_readonly(database)) as connection:
        _verify_tables(connection)
        rows = connection.execute(
            """
            SELECT
                json_extract(i.index_json, '$.relative_path') AS relative_path,
                i.source_sha256,
                i.clip_id,
                i.attempt_id,
                i.editing_status,
                i.semantic_status,
                s.segment_index,
                s.start_seconds,
                s.end_seconds,
                s.stable_facts_json,
                s.candidate_facts_json,
                s.disputed_facts_json,
                s.editor_tags_json
            FROM native_video_editing_indexes AS i
            JOIN native_video_editing_segments AS s
              ON s.clip_id=i.clip_id AND s.attempt_id=i.attempt_id
            WHERE i.is_current=1
            ORDER BY relative_path, s.segment_index
            """
        ).fetchall()
    segments: list[Segment] = []
    for row in rows:
        if not row["relative_path"]:
            raise RuntimeError("current editing index has an empty relative_path")
        start = float(row["start_seconds"])
        end = float(row["end_seconds"])
        if not math.isfinite(start) or not math.isfinite(end) or end <= start:
            raise RuntimeError(
                f"invalid segment range: {row['relative_path']} "
                f"segment {row['segment_index']}"
            )
        segments.append(
            Segment(
                relative_path=str(row["relative_path"]),
                source_sha256=str(row["source_sha256"]),
                clip_id=str(row["clip_id"]),
                attempt_id=str(row["attempt_id"]),
                segment_index=int(row["segment_index"]),
                start_seconds=start,
                end_seconds=end,
                editing_status=str(row["editing_status"]),
                semantic_status=str(row["semantic_status"]),
                stable_facts=tuple(
                    dict(item)
                    for item in _json_array(
                        row["stable_facts_json"], "stable_facts_json"
                    )
                ),
                candidate_facts=tuple(
                    dict(item)
                    for item in _json_array(
                        row["candidate_facts_json"], "candidate_facts_json"
                    )
                ),
                disputed_facts=tuple(
                    dict(item)
                    for item in _json_array(
                        row["disputed_facts_json"], "disputed_facts_json"
                    )
                ),
                editor_tags=tuple(
                    str(item)
                    for item in _json_array(
                        row["editor_tags_json"], "editor_tags_json"
                    )
                ),
            )
        )
    if not segments:
        raise RuntimeError("database has no current editing segments")
    return segments


def load_brief(path: Path) -> dict[str, Any]:
    brief = json.loads(path.expanduser().read_text(encoding="utf-8"))
    if not isinstance(brief, dict):
        raise RuntimeError("editing brief must be a JSON object")
    if brief.get("brief_version") != "native-video-editing-brief-1":
        raise RuntimeError("unsupported editing brief version")
    numeric = (
        "target_duration_seconds",
        "minimum_shot_seconds",
        "maximum_shot_seconds",
    )
    for key in numeric:
        value = brief.get(key)
        if not isinstance(value, (int, float)) or not math.isfinite(float(value)):
            raise RuntimeError(f"{key} must be a finite number")
        if float(value) <= 0:
            raise RuntimeError(f"{key} must be positive")
    if float(brief["maximum_shot_seconds"]) < float(
        brief["minimum_shot_seconds"]
    ):
        raise RuntimeError(
            "maximum_shot_seconds must be at least minimum_shot_seconds"
        )
    for key in (
        "opening_preference",
        "body_preference",
        "ending_preference",
    ):
        value = brief.get(key, [])
        if not isinstance(value, list) or not all(
            isinstance(item, str) and item.strip() for item in value
        ):
            raise RuntimeError(f"{key} must be an array of non-empty strings")
    if brief.get("exclude_disputed_facts") is not True:
        raise RuntimeError("exclude_disputed_facts must be true")
    if brief.get("allow_candidate_facts_for_search_only") is not True:
        raise RuntimeError(
            "allow_candidate_facts_for_search_only must be true"
        )
    if brief.get("require_index_ready") is not True:
        raise RuntimeError("require_index_ready must be true")
    return brief


def _preference_matches(
    segment: Segment,
    preferences: Iterable[str],
) -> tuple[str, ...]:
    normalized = [_token(item) for item in preferences]
    return tuple(
        original
        for original, token in zip(preferences, normalized)
        if token and token in segment.automatic_tokens
    )


def _preference_score(segment: Segment, preferences: list[str]) -> int:
    normalized = [_token(item) for item in preferences]
    return sum(
        len(normalized) - index
        for index, token in enumerate(normalized)
        if token and token in segment.automatic_tokens
    )


def _overlaps(
    relative_path: str,
    start_seconds: float,
    end_seconds: float,
    selected: list[dict[str, Any]],
) -> bool:
    return any(
        shot["relative_path"] == relative_path
        and start_seconds < float(shot["source_end_seconds"]) - 1e-6
        and end_seconds > float(shot["source_start_seconds"]) + 1e-6
        for shot in selected
    )


def _role_preferences(brief: dict[str, Any], role: str) -> list[str]:
    return list(brief[f"{role}_preference"])


def _shot_count(target: float, minimum: float, maximum: float) -> int:
    count = max(1, int(math.ceil(target / maximum)))
    while count > 1 and target / count < minimum:
        count -= 1
    if target / count < minimum or target / count > maximum:
        raise RuntimeError(
            "target duration cannot be divided within the shot duration bounds"
        )
    return count


def select_shots(
    segments: list[Segment],
    brief: dict[str, Any],
) -> list[dict[str, Any]]:
    target = float(brief["target_duration_seconds"])
    minimum = float(brief["minimum_shot_seconds"])
    maximum = float(brief["maximum_shot_seconds"])
    count = _shot_count(target, minimum, maximum)
    shot_duration = target / count
    eligible = [
        segment
        for segment in segments
        if segment.editing_status == "index_ready"
        and segment.duration + 1e-6 >= shot_duration
        and segment.automatic_facts
    ]
    if not eligible:
        raise RuntimeError("no index_ready segments satisfy the brief")

    selected: list[dict[str, Any]] = []
    for order in range(count):
        role = (
            "opening"
            if order == 0
            else "ending"
            if order == count - 1
            else "body"
        )
        preferences = _role_preferences(brief, role)
        ranked = sorted(
            eligible,
            key=lambda segment: (
                -_preference_score(segment, preferences),
                segment.relative_path
                == (selected[-1]["relative_path"] if selected else None),
                segment.relative_path,
                segment.segment_index,
            ),
        )
        chosen: Segment | None = None
        chosen_start = 0.0
        chosen_end = 0.0
        for segment in ranked:
            start = segment.start_seconds + (
                segment.duration - shot_duration
            ) / 2.0
            end = start + shot_duration
            if _overlaps(segment.relative_path, start, end, selected):
                continue
            chosen = segment
            chosen_start = start
            chosen_end = end
            break
        if chosen is None:
            raise RuntimeError(
                "not enough non-overlapping index_ready segments for the brief"
            )
        matched = _preference_matches(chosen, preferences)
        stable_basis = [
            {
                "field": fact.get("field"),
                "value": fact.get("value"),
                "confidence": fact.get("confidence"),
                "evidence_sha256": fact.get("evidence_sha256"),
            }
            for fact in chosen.automatic_facts
            if _token(fact.get("value")) in {
                _token(item) for item in matched
            }
        ]
        selected.append(
            {
                "order": order + 1,
                "role": role,
                "relative_path": chosen.relative_path,
                "source_sha256": chosen.source_sha256,
                "clip_id": chosen.clip_id,
                "attempt_id": chosen.attempt_id,
                "segment_index": chosen.segment_index,
                "source_start_seconds": round(chosen_start, 6),
                "source_end_seconds": round(chosen_end, 6),
                "duration_seconds": round(shot_duration, 6),
                "timeline_start_seconds": round(order * shot_duration, 6),
                "timeline_end_seconds": round(
                    (order + 1) * shot_duration, 6
                ),
                "matched_preferences": list(matched),
                "stable_selection_basis": stable_basis,
                "disputed_fact_count": len(chosen.disputed_facts),
            }
        )
        eligible.remove(chosen)
    return selected


def verify_selected_media(
    shots: list[dict[str, Any]],
    media_root: Path,
) -> dict[str, Any]:
    root = media_root.expanduser().resolve(strict=True)
    checked: dict[str, dict[str, Any]] = {}
    for shot in shots:
        relative_path = str(shot["relative_path"])
        if relative_path in checked:
            continue
        media = (root / relative_path).resolve(strict=True)
        try:
            media.relative_to(root)
        except ValueError as exc:
            raise RuntimeError(
                f"media path escapes media root: {relative_path}"
            ) from exc
        if not media.is_file():
            raise RuntimeError(f"media is not a file: {relative_path}")
        actual = sha256_file(media)
        expected = str(shot["source_sha256"])
        if actual != expected:
            raise RuntimeError(f"source SHA-256 mismatch: {relative_path}")
        checked[relative_path] = {
            "relative_path": relative_path,
            "source_sha256": actual,
            "verified": True,
        }
    return {
        "status": "verified",
        "media_root": str(root),
        "checked_count": len(checked),
        "files": [checked[key] for key in sorted(checked)],
    }


def build_review_required(segments: list[Segment]) -> list[dict[str, Any]]:
    result = []
    for segment in segments:
        if not segment.disputed_facts:
            continue
        fields = sorted(
            {
                str(fact.get("field"))
                for fact in segment.disputed_facts
                if fact.get("field")
            }
        )
        result.append(
            {
                "relative_path": segment.relative_path,
                "segment_index": segment.segment_index,
                "start_seconds": segment.start_seconds,
                "end_seconds": segment.end_seconds,
                "disputed_fact_count": len(segment.disputed_facts),
                "fields": fields,
            }
        )
    return result


def build_plan(
    database: Path,
    brief_path: Path,
    *,
    expected_sha256: str | None = None,
) -> dict[str, Any]:
    database = database.expanduser().resolve(strict=True)
    database_sha = sha256_file(database)
    if expected_sha256 and database_sha != expected_sha256.casefold():
        raise RuntimeError(
            f"database SHA-256 mismatch: expected {expected_sha256.casefold()}, "
            f"got {database_sha}"
        )
    brief = load_brief(brief_path)
    brief_sha = sha256_file(brief_path.expanduser().resolve(strict=True))
    segments = load_segments(database)
    shots = select_shots(segments, brief)
    verify_media = brief.get("verify_source_sha256") is True
    media_verification: dict[str, Any]
    if verify_media:
        media_root = brief.get("media_root")
        if not isinstance(media_root, str) or not media_root.strip():
            raise RuntimeError(
                "media_root is required when verify_source_sha256 is true"
            )
        media_verification = verify_selected_media(
            shots,
            Path(media_root),
        )
    else:
        media_verification = {
            "status": "not_requested",
            "checked_count": 0,
            "files": [],
        }
    payload = {
        "format": PLAN_FORMAT,
        "database_sha256": database_sha,
        "brief_sha256": brief_sha,
        "project_name": brief.get("project_name"),
        "target_duration_seconds": float(
            brief["target_duration_seconds"]
        ),
        "planned_duration_seconds": round(
            sum(float(shot["duration_seconds"]) for shot in shots),
            6,
        ),
        "selection_policy": {
            "editing_status": "index_ready",
            "automatic_fact_layer": "stable_facts",
            "requires_usable_for_auto_edit": True,
            "candidate_facts_control_selection": False,
            "disputed_facts_control_selection": False,
            "overlapping_source_ranges_allowed": False,
        },
        "media_verification": media_verification,
        "shots": shots,
        "review_required": build_review_required(segments),
        "counts": {
            "shots": len(shots),
            "review_required_segments": sum(
                1 for segment in segments if segment.disputed_facts
            ),
            "current_segments": len(segments),
        },
    }
    payload["plan_sha256"] = json_sha256(payload)
    return payload


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
        text=True,
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        Path(temporary).replace(path)
    except Exception:
        Path(temporary).unlink(missing_ok=True)
        raise


def write_plan(plan: dict[str, Any], output_directory: Path) -> tuple[Path, Path]:
    output = output_directory.expanduser().resolve()
    json_path = output / "editing-plan.json"
    csv_path = output / "editing-plan.csv"
    _atomic_write_text(
        json_path,
        json.dumps(
            plan,
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        + "\n",
    )
    columns = (
        "order",
        "role",
        "relative_path",
        "source_start_seconds",
        "source_end_seconds",
        "duration_seconds",
        "timeline_start_seconds",
        "timeline_end_seconds",
        "matched_preferences",
        "disputed_fact_count",
    )
    rows = []
    for shot in plan["shots"]:
        row = {key: shot.get(key) for key in columns}
        row["matched_preferences"] = "|".join(
            shot["matched_preferences"]
        )
        rows.append(row)
    with tempfile.TemporaryDirectory(dir=output.parent) as temporary:
        temporary_csv = Path(temporary) / csv_path.name
        temporary_csv.parent.mkdir(parents=True, exist_ok=True)
        with temporary_csv.open(
            "w",
            encoding="utf-8",
            newline="",
        ) as handle:
            writer = csv.DictWriter(handle, fieldnames=columns)
            writer.writeheader()
            writer.writerows(rows)
        _atomic_write_text(
            csv_path,
            temporary_csv.read_text(encoding="utf-8"),
        )
    return json_path, csv_path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--brief", required=True, type=Path)
    parser.add_argument("--output-directory", required=True, type=Path)
    parser.add_argument("--expected-sha256")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        plan = build_plan(
            args.database,
            args.brief,
            expected_sha256=args.expected_sha256,
        )
        json_path, csv_path = write_plan(plan, args.output_directory)
    except (OSError, RuntimeError, ValueError, sqlite3.Error, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=os.sys.stderr)
        return 1
    print(f"editing_plan={json_path}")
    print(f"editing_plan_sha256={sha256_file(json_path)}")
    print(f"editing_csv={csv_path}")
    print(f"shot_count={plan['counts']['shots']}")
    print(
        "review_required_segment_count="
        f"{plan['counts']['review_required_segments']}"
    )
    print(f"media_verification={plan['media_verification']['status']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
