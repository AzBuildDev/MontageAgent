#!/usr/bin/env python3
"""Search a local semantic media index."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sqlite3
import unicodedata
from pathlib import Path
from typing import Any


LEGACY_RESOLVE_ANALYSIS_ROOT = Path(
    os.environ.get(
        "MONTAGE_LEGACY_ANALYSIS_ROOT",
        str(Path.home() / "Documents" / "davinci-resolve-mcp-analysis"),
    )
)
INDEX_FILENAME = "semantic-index.sqlite"
LOCAL_CONTRACT_FILENAME = "LOCAL_SEMANTIC_INDEX.json"
LOCAL_CONTRACT_FORMAT = "montage-local-semantic-index-1"
SQLITE_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")
MAX_LOCAL_CONTRACT_BYTES = 1024 * 1024
LOCAL_HANDOFF_FORMAT = "montage-local-candidate-review-preparation-handoff-1"
LOCAL_HANDOFF_STATUS = "source_verified_awaiting_native_v9_evidence"
MAX_LOCAL_HANDOFF_CANDIDATES = 15
MAX_LOCAL_HANDOFF_QUERY_CHARS = 4096
MAX_LOCAL_HANDOFF_TEXT_CHARS = 128 * 1024
SEARCHABLE_STATUSES = [
    "any",
    "pending",
    "unverified",
    "needs_review",
    "machine_reviewed",
    "rejected_machine_conflict",
    "rejected",
    "verified",
]
QUERY_ALIASES = {
    "白天": ("day", "daylight"),
    "夜间": ("night", "nighttime"),
    "夜景": ("night", "nighttime"),
    "室内": ("indoor", "interior"),
    "室外": ("outdoor", "exterior"),
    "暴雪": ("heavy snow", "snowfall", "blizzard"),
    "降雪": ("snowfall", "snowing"),
    "雾": ("fog", "mist", "haze"),
    "雪地": ("snow", "snowy"),
    "积雪": ("snow", "snow-covered"),
    "雪": ("snow", "snowy"),
    "火车站": ("train station", "railway station", "station"),
    "铁路站": ("railway station", "station"),
    "站台": ("platform", "station"),
    "铁路": ("railway", "railroad", "tracks"),
    "列车": ("train", "railcar"),
    "火车": ("train", "railcar"),
    "客运列车": ("passenger train", "train"),
    "车厢": ("train interior", "carriage", "passenger compartment"),
    "旅客": ("traveler", "passenger", "people"),
    "游客": ("tourist", "visitor", "people"),
    "行人": ("pedestrian", "person", "people"),
    "人物": ("person", "people"),
    "行走": ("walking", "walk"),
    "等候": ("waiting", "wait"),
    "行李": ("luggage", "suitcase", "bags"),
    "商业街": ("commercial street", "shopping street"),
    "街道": ("street", "road"),
    "道路": ("road", "street"),
    "公路": ("road", "highway"),
    "弯曲": ("winding", "curving", "curved"),
    "绿色": ("green",),
    "山坡": ("hillside", "hills", "slope"),
    "路灯": ("streetlight", "street lamp", "lamp"),
    "出租车": ("taxi", "cab", "car"),
    "汽车": ("car", "vehicle"),
    "车辆": ("vehicle", "car"),
    "车窗": ("window", "vehicle window"),
    "湖": ("lake", "water"),
    "海洋哺乳动物": ("marine mammals", "pinnipeds", "seals", "sea lions"),
    "海洋": ("ocean", "sea", "open water"),
    "海": ("sea", "ocean"),
    "水边": ("waterfront", "waterside", "shore"),
    "海滩": ("beach", "seashore"),
    "海岸": ("coast", "coastal", "shoreline"),
    "港湾": ("harbor", "port"),
    "港口": ("harbor", "port"),
    "灯塔": ("lighthouse",),
    "游泳": ("swimming", "surfacing"),
    "森林": ("forest", "woodland", "trees"),
    "河流": ("river", "stream", "waterway"),
    "溪流": ("stream", "creek", "river"),
    "云层": ("clouds", "cloud layer", "cloud sea"),
    "山峰": ("mountain peaks", "peaks", "mountains"),
    "航拍": ("aerial", "drone", "overhead"),
    "无人机": ("drone", "aerial"),
    "环形": ("circular", "concentric", "ring"),
    "圆形": ("circular", "round"),
    "建筑": ("building", "architecture"),
    "庭院": ("courtyard", "garden"),
    "小镇": ("town", "settlement"),
    "城镇": ("town", "settlement"),
    "桥梁": ("bridge", "bridges"),
    "电话亭": ("telephone booth", "payphone"),
    "公共电话": ("public telephone", "payphone"),
    "铲雪": ("shoveling snow", "snow clearing"),
    "鸟居": ("torii",),
    "神社": ("shrine",),
    "招牌": ("sign", "signage", "visible text"),
    "文字": ("text", "signage", "OCR"),
    "模糊": ("blur", "blurry", "out of focus"),
}


def is_relative_to_path(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def validate_semantic_index_path(index: Path) -> None:
    resolved = index.expanduser().resolve()
    if is_relative_to_path(resolved, LEGACY_RESOLVE_ANALYSIS_ROOT):
        raise ValueError(
            f"Legacy Resolve/MCP analysis databases are disabled for this workflow: {LEGACY_RESOLVE_ANALYSIS_ROOT}"
        )
    if resolved.name != INDEX_FILENAME:
        raise ValueError(f"Expected a new semantic index named {INDEX_FILENAME}, got: {resolved.name}")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _regular_single_link(path: Path, label: str) -> Path:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"{label} must be a regular non-symlink file")
    if path.stat().st_nlink != 1:
        raise ValueError(f"{label} must have exactly one hard link")
    return path.resolve()


def _open_immutable(index: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(
        f"{index.as_uri()}?mode=ro&immutable=1", uri=True, timeout=30
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only=ON")
    return connection


def validate_local_semantic_index(index: Path, contract_path: Path) -> dict[str, Any]:
    """Validate the separate, manually accepted local FTS contract.

    This is deliberately not a Retrieval v2 adapter. It proves the local
    database's own verified/rejected boundary and keeps the frozen Windows
    schema, model contract and candidate identities untouched.
    """
    validate_semantic_index_path(index)
    index = _regular_single_link(index, "local semantic database")
    contract_path = _regular_single_link(contract_path, "local semantic contract")
    if contract_path.name != LOCAL_CONTRACT_FILENAME or contract_path.parent != index.parent:
        raise ValueError(f"local semantic contract must be adjacent as {LOCAL_CONTRACT_FILENAME}")
    present = [str(Path(str(index) + suffix)) for suffix in SQLITE_SIDECAR_SUFFIXES
               if Path(str(index) + suffix).exists() or Path(str(index) + suffix).is_symlink()]
    if present:
        raise ValueError("local semantic database must have no SQLite sidecars")
    contract_size = contract_path.stat().st_size
    if not 0 < contract_size <= MAX_LOCAL_CONTRACT_BYTES:
        raise ValueError("local semantic contract size is invalid")
    contract = json.loads(contract_path.read_text(encoding="utf-8"))
    expected_keys = {
        "format", "status", "database_file", "database_sha256", "selection",
        "quality_gate", "random_frame_spotcheck", "source_boundary", "audio_status",
        "acceptance_scope",
    }
    if not isinstance(contract, dict) or set(contract) != expected_keys:
        raise ValueError("local semantic contract has unexpected fields")
    if (contract.get("format") != LOCAL_CONTRACT_FORMAT
            or contract.get("status") != "accepted_as_derived_validation_index"
            or contract.get("database_file") != INDEX_FILENAME
            or contract.get("database_sha256") != sha256_file(index)
            or contract.get("audio_status") != "audio_not_reviewed"):
        raise ValueError("local semantic contract identity or acceptance status is invalid")
    selection = contract.get("selection")
    quality = contract.get("quality_gate")
    spotcheck = contract.get("random_frame_spotcheck")
    boundary = contract.get("source_boundary")
    acceptance_scope = contract.get("acceptance_scope")
    if (not isinstance(acceptance_scope, str)
            or not acceptance_scope.strip()
            or len(acceptance_scope) > 1000):
        raise ValueError("local semantic acceptance scope is invalid")
    if (not isinstance(selection, dict)
            or set(selection) != {"selected", "active_verified", "excluded_rejected", "pending_or_unverified", "supplied_frames", "all_supplied_frames_read"}
            or type(selection.get("all_supplied_frames_read")) is not bool
            or selection.get("all_supplied_frames_read") is not True
            or any(type(selection.get(key)) is not int or selection[key] < 0 for key in
                   ("selected", "active_verified", "excluded_rejected", "pending_or_unverified", "supplied_frames"))
            or selection["selected"] != selection["active_verified"] + selection["excluded_rejected"]
            or selection["pending_or_unverified"] != 0):
        raise ValueError("local semantic selection acceptance is invalid")
    if (not isinstance(quality, dict)
            or set(quality) != {"success", "verified", "resample_required_count"}
            or type(quality.get("success")) is not bool
            or quality.get("success") is not True
            or type(quality.get("verified")) is not int
            or quality.get("verified") != selection["active_verified"]
            or type(quality.get("resample_required_count")) is not int
            or quality.get("resample_required_count") != 0):
        raise ValueError("local semantic quality gate is invalid")
    if (not isinstance(spotcheck, dict)
            or set(spotcheck) != {"checked", "passed", "failed", "all_selected_frames_read"}
            or any(type(spotcheck.get(key)) is not int or spotcheck[key] < 0
                   for key in ("checked", "passed", "failed"))
            or type(spotcheck.get("all_selected_frames_read")) is not bool
            or spotcheck.get("checked") != spotcheck.get("passed")
            or spotcheck.get("failed") != 0
            or spotcheck.get("all_selected_frames_read") is not True):
        raise ValueError("local semantic random frame spot check is invalid")
    if (not isinstance(boundary, dict)
            or set(boundary) != {"source_count", "matched", "mismatches", "source_media_mutated"}
            or any(type(boundary.get(key)) is not int or boundary[key] < 0
                   for key in ("source_count", "matched", "mismatches"))
            or type(boundary.get("source_media_mutated")) is not bool
            or boundary.get("source_count") != selection["selected"]
            or boundary.get("matched") != selection["selected"]
            or boundary.get("mismatches") != 0
            or boundary.get("source_media_mutated") is not False):
        raise ValueError("local semantic source boundary is invalid")
    connection = _open_immutable(index)
    try:
        required_tables = {"media_files", "shots", "shots_fts", "verification_results"}
        tables = {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table','view')"
        )}
        if not required_tables <= tables:
            raise ValueError("local semantic database is missing required tables")
        if connection.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError("local semantic database quick_check failed")
        media_counts = {(row[0], row[1]): row[2] for row in connection.execute(
            "SELECT source_status,verification_status,COUNT(*) FROM media_files GROUP BY 1,2"
        )}
        expected_counts = {
            ("active", "verified"): selection["active_verified"],
            ("excluded_qc", "rejected"): selection["excluded_rejected"],
        }
        if media_counts != {key: value for key, value in expected_counts.items() if value}:
            raise ValueError("local semantic database status counts differ from the contract")
        shot_counts = dict(connection.execute(
            "SELECT verification_status,COUNT(*) FROM shots GROUP BY 1"
        ))
        expected_shot_counts = {"verified": selection["active_verified"], "rejected": selection["excluded_rejected"]}
        if shot_counts != {key: value for key, value in expected_shot_counts.items() if value}:
            raise ValueError("local semantic shot counts differ from the contract")
        if connection.execute("SELECT COUNT(*) FROM shots_fts").fetchone()[0] != selection["selected"]:
            raise ValueError("local semantic FTS coverage differs from the contract")
        invalid = connection.execute("""
            SELECT COUNT(*) FROM media_files m
            LEFT JOIN shots s ON s.clip_id=m.clip_id
            WHERE length(m.source_sha256) != 64
               OR m.source_sha256 GLOB '*[^0-9A-Fa-f]*'
               OR m.file_path NOT LIKE '/%'
               OR s.shot_id IS NULL OR trim(s.summary)='' OR trim(s.searchable_text)=''
               OR s.source_in IS NULL OR s.source_out IS NULL
               OR s.source_in < 0 OR s.source_out <= s.source_in
        """).fetchone()[0]
        if invalid:
            raise ValueError("local semantic database contains invalid source or shot rows")
        latest_verification_mismatches = connection.execute("""
            SELECT COUNT(*)
            FROM media_files m
            LEFT JOIN (
              SELECT v.clip_id,v.status
              FROM verification_results v
              JOIN (
                SELECT clip_id,MAX(id) AS id FROM verification_results GROUP BY clip_id
              ) latest ON latest.id=v.id
            ) v ON v.clip_id=m.clip_id
            WHERE v.clip_id IS NULL OR v.status != m.verification_status
        """).fetchone()[0]
        if latest_verification_mismatches:
            raise ValueError("local semantic verification history differs from current media status")
        fts_mismatches = connection.execute("""
            SELECT COUNT(*) FROM (
              SELECT shot_id,clip_id,summary,searchable_text FROM shots
              EXCEPT
              SELECT shot_id,clip_id,summary,searchable_text FROM shots_fts
            )
        """).fetchone()[0]
        reverse_fts_mismatches = connection.execute("""
            SELECT COUNT(*) FROM (
              SELECT shot_id,clip_id,summary,searchable_text FROM shots_fts
              EXCEPT
              SELECT shot_id,clip_id,summary,searchable_text FROM shots
            )
        """).fetchone()[0]
        if fts_mismatches or reverse_fts_mismatches:
            raise ValueError("local semantic FTS rows differ from verified shot rows")
    finally:
        connection.close()
    return {
        "format": LOCAL_CONTRACT_FORMAT,
        "status": contract["status"],
        "database_path": str(index),
        "contract_path": str(contract_path),
        "database_sha256": contract["database_sha256"],
        "contract_sha256": sha256_file(contract_path),
        "selected_count": selection["selected"],
        "verified_count": selection["active_verified"],
        "rejected_count": selection["excluded_rejected"],
        "supplied_frame_count": selection["supplied_frames"],
        "recall_only": True,
        "editing_authorized": False,
    }


def expanded_query_terms(value: str) -> list[str]:
    normalized = unicodedata.normalize("NFKC", value).strip()
    terms = [term.strip() for term in normalized.split() if term.strip()]
    for source, aliases in QUERY_ALIASES.items():
        if source in normalized:
            terms.extend(aliases)
    return list(dict.fromkeys(terms))


def fts_query(value: str) -> str:
    terms = [term.replace('"', '""') for term in expanded_query_terms(value)]
    return " OR ".join(f'"{term}"' for term in terms)


def row_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {key: row[key] for key in row.keys()}


def _canonical_sha256(value: Any) -> str:
    return hashlib.sha256(json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")).hexdigest()


def _bounded_text(value: Any, label: str, *, allow_empty: bool = False) -> str:
    if (not isinstance(value, str) or "\x00" in value
            or len(value) > MAX_LOCAL_HANDOFF_TEXT_CHARS
            or (not allow_empty and not value.strip())):
        raise ValueError(f"{label} must be a bounded {'string' if allow_empty else 'nonblank string'}")
    return value


def _finite_range(start: Any, end: Any, label: str) -> tuple[float, float]:
    if (isinstance(start, bool) or isinstance(end, bool)
            or not isinstance(start, (int, float)) or not isinstance(end, (int, float))):
        raise ValueError(f"{label} must be numeric")
    start_value, end_value = float(start), float(end)
    if (not math.isfinite(start_value)
            or not math.isfinite(end_value)
            or start_value < 0 or end_value <= start_value):
        raise ValueError(f"{label} is invalid")
    return start_value, end_value


def _source_snapshot(path: Path, expected_sha256: str) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file():
        raise ValueError("selected source must be a regular non-symlink file")
    before = path.stat()
    actual_sha256 = sha256_file(path)
    after = path.stat()
    identity_before = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
    identity_after = (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
    if identity_before != identity_after:
        raise ValueError("selected source changed while hashing")
    if actual_sha256 != expected_sha256.casefold():
        raise ValueError("selected source SHA-256 differs from the verified local index")
    return {
        "device": after.st_dev,
        "inode": after.st_ino,
        "size_bytes": after.st_size,
        "mtime_ns": after.st_mtime_ns,
        "source_sha256": actual_sha256,
    }


def build_local_candidate_review_handoff(
    index: Path,
    contract_path: Path,
    query: str,
    selections: list[dict[str, Any]],
    *,
    media_root: Path,
) -> dict[str, Any]:
    """Bind a local recall shortlist to source bytes without granting edit authority.

    The result is deliberately a preparation handoff, not a v9-r2 material
    inventory, candidate set, Phase 17 bundle, run, or approval.  A later
    workflow must create native v9 evidence before these sources can enter the
    existing candidate-review trust chain.
    """
    identity = validate_local_semantic_index(index, contract_path)
    query = _bounded_text(query, "query")
    if len(query) > MAX_LOCAL_HANDOFF_QUERY_CHARS:
        raise ValueError("query is too long")
    if (not isinstance(selections, list) or not selections
            or len(selections) > MAX_LOCAL_HANDOFF_CANDIDATES
            or any(not isinstance(item, dict) for item in selections)):
        raise ValueError(f"selections must contain 1..{MAX_LOCAL_HANDOFF_CANDIDATES} candidates")
    expected_keys = {
        "candidate_id", "clip_id", "relative_path", "source_sha256",
        "start_seconds", "end_seconds", "summary", "camera",
    }
    if any(set(item) != expected_keys for item in selections):
        raise ValueError("selection has unexpected fields")
    candidate_ids = [_bounded_text(item["candidate_id"], "candidate_id") for item in selections]
    if len(set(candidate_ids)) != len(candidate_ids):
        raise ValueError("selection contains duplicate candidate IDs")
    if media_root.is_symlink() or not media_root.is_absolute() or not media_root.is_dir():
        raise ValueError("media_root must be an existing absolute non-symlink directory")
    media_root = media_root.resolve()
    connection = _open_immutable(index.resolve())
    try:
        rows = connection.execute("""
            SELECT s.shot_id,s.clip_id,m.file_path,m.source_sha256,m.duration_seconds,
                   s.source_in,s.source_out,s.summary,s.camera
            FROM shots s
            JOIN media_files m ON m.clip_id=s.clip_id
            WHERE s.verification_status='verified'
              AND m.verification_status='verified' AND m.source_status='active'
        """).fetchall()
    finally:
        connection.close()
    database_rows = {
        f"local:{row['clip_id']}:{row['shot_id']}": row for row in rows
    }
    candidates: list[dict[str, Any]] = []
    for ordinal, selection in enumerate(selections, 1):
        candidate_id = candidate_ids[ordinal - 1]
        row = database_rows.get(candidate_id)
        if row is None:
            raise ValueError(f"selected candidate is not active and verified: {candidate_id}")
        clip_id = _bounded_text(selection["clip_id"], "clip_id")
        relative_path = _bounded_text(selection["relative_path"], "relative_path")
        source_sha256 = _bounded_text(selection["source_sha256"], "source_sha256").casefold()
        if len(source_sha256) != 64 or any(ch not in "0123456789abcdef" for ch in source_sha256):
            raise ValueError("source_sha256 must be lowercase SHA-256")
        start, end = _finite_range(selection["start_seconds"], selection["end_seconds"], "source range")
        summary = _bounded_text(selection["summary"], "summary")
        camera = _bounded_text(selection["camera"], "camera", allow_empty=True)
        row_camera = row["camera"] or ""
        if (clip_id != row["clip_id"] or source_sha256 != row["source_sha256"].casefold()
                or start != float(row["source_in"]) or end != float(row["source_out"])
                or summary != row["summary"] or camera != row_camera):
            raise ValueError(f"selected candidate fields differ from the verified index: {candidate_id}")
        duration = row["duration_seconds"]
        if duration is not None and end > float(duration):
            raise ValueError(f"selected candidate exceeds source duration: {candidate_id}")
        indexed_path = Path(row["file_path"])
        try:
            indexed_relative = indexed_path.resolve(strict=True).relative_to(media_root)
        except (OSError, ValueError) as exc:
            raise ValueError(f"selected source is outside media_root: {candidate_id}") from exc
        components = relative_path.split("/")
        if (relative_path.startswith("/") or any(not part or part in {".", ".."} or "\\" in part for part in components)
                or indexed_relative.as_posix() != relative_path):
            raise ValueError(f"selected relative path differs from the verified index: {candidate_id}")
        source_path = (media_root / indexed_relative).resolve(strict=True)
        snapshot = _source_snapshot(source_path, source_sha256)
        candidates.append({
            "ordinal": ordinal,
            "candidate_id": candidate_id,
            "clip_id": clip_id,
            "shot_id": row["shot_id"],
            "source": {
                "absolute_path": str(source_path),
                "relative_path": relative_path,
                **snapshot,
            },
            "source_in_seconds": start,
            "source_out_seconds": end,
            "summary": summary,
            "camera": camera,
            "local_evidence_use": "recall_seed_only",
            "audio_status": "audio_not_reviewed",
        })
    artifact = {
        "schema_version": 1,
        "format": LOCAL_HANDOFF_FORMAT,
        "status": LOCAL_HANDOFF_STATUS,
        "local_index": {
            "database_sha256": identity["database_sha256"],
            "contract_sha256": identity["contract_sha256"],
            "acceptance_scope": "verified local recall; not v9 editing evidence",
        },
        "query": query,
        "expanded_query_terms": expanded_query_terms(query),
        "candidate_count": len(candidates),
        "candidates": candidates,
        "authority": {
            "recall_only": True,
            "editing_authorized": False,
            "phase17_compatible": False,
            "run_created": False,
        },
        "next_action": {
            "kind": "prepare_native_v9_material_evidence",
            "required_before_phase17": [
                "native_v9_material_inventory",
                "deterministic_candidate_set",
                "resolve_duplicate_picture_repair",
                "strict_frame_review",
            ],
        },
    }
    artifact["handoff_sha256"] = _canonical_sha256(artifact)
    return artifact


def validate_local_candidate_review_handoff_artifact(artifact: Any) -> dict[str, Any]:
    """Validate and rebind a saved local shortlist handoff to its source bytes."""
    root_keys = {
        "schema_version", "format", "status", "local_index", "query",
        "expanded_query_terms", "candidate_count", "candidates", "authority",
        "next_action", "handoff_sha256",
    }
    if not isinstance(artifact, dict) or set(artifact) != root_keys:
        raise ValueError("local candidate handoff has unexpected fields")
    if (artifact["schema_version"] != 1 or artifact["format"] != LOCAL_HANDOFF_FORMAT
            or artifact["status"] != LOCAL_HANDOFF_STATUS):
        raise ValueError("local candidate handoff envelope is invalid")
    handoff_sha256 = artifact["handoff_sha256"]
    unsigned = {key: value for key, value in artifact.items() if key != "handoff_sha256"}
    if (not isinstance(handoff_sha256, str) or handoff_sha256 != _canonical_sha256(unsigned)):
        raise ValueError("local candidate handoff hash is invalid")
    local_index = artifact["local_index"]
    if (not isinstance(local_index, dict)
            or set(local_index) != {"database_sha256", "contract_sha256", "acceptance_scope"}
            or local_index["acceptance_scope"] != "verified local recall; not v9 editing evidence"):
        raise ValueError("local candidate handoff index binding is invalid")
    for key in ("database_sha256", "contract_sha256"):
        value = local_index.get(key)
        if (not isinstance(value, str) or len(value) != 64
                or any(ch not in "0123456789abcdef" for ch in value)):
            raise ValueError("local candidate handoff index hash is invalid")
    query = _bounded_text(artifact["query"], "query")
    if len(query) > MAX_LOCAL_HANDOFF_QUERY_CHARS or artifact["expanded_query_terms"] != expanded_query_terms(query):
        raise ValueError("local candidate handoff query expansion is invalid")
    authority = artifact["authority"]
    if authority != {
        "recall_only": True, "editing_authorized": False,
        "phase17_compatible": False, "run_created": False,
    }:
        raise ValueError("local candidate handoff authority is invalid")
    if artifact["next_action"] != {
        "kind": "prepare_native_v9_material_evidence",
        "required_before_phase17": [
            "native_v9_material_inventory", "deterministic_candidate_set",
            "resolve_duplicate_picture_repair", "strict_frame_review",
        ],
    }:
        raise ValueError("local candidate handoff next action is invalid")
    candidates = artifact["candidates"]
    if (not isinstance(candidates, list) or not candidates
            or len(candidates) > MAX_LOCAL_HANDOFF_CANDIDATES
            or artifact["candidate_count"] != len(candidates)):
        raise ValueError("local candidate handoff candidate count is invalid")
    candidate_keys = {
        "ordinal", "candidate_id", "clip_id", "shot_id", "source",
        "source_in_seconds", "source_out_seconds", "summary", "camera",
        "local_evidence_use", "audio_status",
    }
    source_keys = {
        "absolute_path", "relative_path", "device", "inode", "size_bytes",
        "mtime_ns", "source_sha256",
    }
    seen: set[str] = set()
    for ordinal, candidate in enumerate(candidates, 1):
        if not isinstance(candidate, dict) or set(candidate) != candidate_keys:
            raise ValueError("local candidate handoff candidate shape is invalid")
        candidate_id = _bounded_text(candidate["candidate_id"], "candidate_id")
        if candidate["ordinal"] != ordinal or candidate_id in seen:
            raise ValueError("local candidate handoff candidate identity is invalid")
        seen.add(candidate_id)
        for key in ("clip_id", "shot_id", "summary"):
            _bounded_text(candidate[key], key)
        _bounded_text(candidate["camera"], "camera", allow_empty=True)
        _finite_range(candidate["source_in_seconds"], candidate["source_out_seconds"], "source range")
        if candidate["local_evidence_use"] != "recall_seed_only" or candidate["audio_status"] != "audio_not_reviewed":
            raise ValueError("local candidate handoff evidence authority is invalid")
        source = candidate["source"]
        if not isinstance(source, dict) or set(source) != source_keys:
            raise ValueError("local candidate handoff source shape is invalid")
        absolute = Path(_bounded_text(source["absolute_path"], "absolute_path"))
        if not absolute.is_absolute():
            raise ValueError("local candidate handoff source path is not absolute")
        relative_path = _bounded_text(source["relative_path"], "relative_path")
        components = relative_path.split("/")
        if (relative_path.startswith("/")
                or any(not part or part in {".", ".."} or "\\" in part for part in components)):
            raise ValueError("local candidate handoff relative path is invalid")
        for key in ("device", "inode", "size_bytes", "mtime_ns"):
            value = source[key]
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError("local candidate handoff source identity is invalid")
        source_sha256 = _bounded_text(source["source_sha256"], "source_sha256")
        if (len(source_sha256) != 64
                or any(ch not in "0123456789abcdef" for ch in source_sha256)):
            raise ValueError("local candidate handoff source SHA-256 is invalid")
        snapshot = _source_snapshot(absolute, source_sha256)
        for key in ("device", "inode", "size_bytes", "mtime_ns", "source_sha256"):
            if source[key] != snapshot[key]:
                raise ValueError("local candidate handoff source identity changed")
    return artifact


def search(index: Path, query: str, *, limit: int, status: str) -> dict[str, Any]:
    validate_semantic_index_path(index)
    if status not in SEARCHABLE_STATUSES:
        raise ValueError(f"unsupported search status: {status}")
    if not index.is_file():
        raise FileNotFoundError(f"index not found: {index}")
    conn = sqlite3.connect(index)
    conn.row_factory = sqlite3.Row
    try:
        params: list[Any] = []
        status_clause = ""
        if status != "any":
            status_clause = "AND s.verification_status = ?"
            params.append(status)
        has_fts = bool(
            conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'shots_fts'").fetchone()
        )
        if has_fts and fts_query(query):
            sql = f"""
                SELECT
                  s.shot_id, s.clip_id, m.file_path, m.file_name, m.media_type,
                  s.source_in, s.source_out, s.summary, s.camera, s.editorial_uses,
                  s.verification_status,
                  snippet(shots_fts, -1, '[', ']', ' ... ', 12) AS snippet,
                  bm25(shots_fts) AS rank
                FROM shots_fts
                JOIN shots s ON s.shot_id = shots_fts.shot_id
                JOIN media_files m ON m.clip_id = s.clip_id
                WHERE shots_fts MATCH ?
                  AND m.source_status IN ('active', 'current', 'new')
                  {status_clause}
                ORDER BY rank
                LIMIT ?
            """
            rows = conn.execute(sql, [fts_query(query), *params, limit]).fetchall()
        else:
            like = f"%{query}%"
            sql = f"""
                SELECT
                  s.shot_id, s.clip_id, m.file_path, m.file_name, m.media_type,
                  s.source_in, s.source_out, s.summary, s.camera, s.editorial_uses,
                  s.verification_status, s.summary AS snippet, 0.0 AS rank
                FROM shots s
                JOIN media_files m ON m.clip_id = s.clip_id
                WHERE (s.searchable_text LIKE ? OR m.file_name LIKE ?)
                  AND m.source_status IN ('active', 'current', 'new')
                  {status_clause}
                ORDER BY m.file_name, s.source_in
                LIMIT ?
            """
            rows = conn.execute(sql, [like, like, *params, limit]).fetchall()
        return {
            "success": True,
            "index": str(index),
            "query": query,
            "expanded_query_terms": expanded_query_terms(query),
            "count": len(rows),
            "results": [row_dict(row) for row in rows],
        }
    finally:
        conn.close()


def search_local_semantic_index_for_app(
    index: Path,
    contract_path: Path,
    query: str,
    *,
    limit: int,
    media_root: Path,
) -> dict[str, Any]:
    """Project verified FTS rows within the selected root into recall results."""
    identity = validate_local_semantic_index(index, contract_path)
    if not isinstance(query, str) or not query.strip():
        raise ValueError("query must contain non-whitespace text")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
        raise ValueError("limit must be an integer within 1..1000")
    if media_root.is_symlink() or not media_root.is_absolute() or not media_root.is_dir():
        raise ValueError("media_root must be an existing absolute non-symlink directory")
    media_root = media_root.resolve()
    # Scope the indexed absolute path before ranking/limit. A terminating
    # separator avoids sibling prefix collisions; escape LIKE metacharacters
    # so an ordinary directory name cannot broaden the requested source root.
    source_prefix = str(media_root).rstrip("/") + "/"
    source_pattern = source_prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    index = index.resolve()
    connection = _open_immutable(index)
    try:
        rows = connection.execute("""
            SELECT s.shot_id,s.clip_id,m.file_path,m.file_name,m.source_sha256,
                   s.source_in,s.source_out,s.summary,s.camera,bm25(shots_fts) AS rank
            FROM shots_fts
            JOIN shots s ON s.shot_id=shots_fts.shot_id
            JOIN media_files m ON m.clip_id=s.clip_id
            WHERE shots_fts MATCH ?
              AND s.verification_status='verified' AND m.verification_status='verified'
              AND m.source_status='active'
              AND m.file_path LIKE ? ESCAPE '\\'
              AND substr(m.file_path,1,?) = ? COLLATE BINARY
            ORDER BY rank
            LIMIT ?
        """, (fts_query(query), source_pattern, len(source_prefix), source_prefix, limit)).fetchall()
        results = []
        for position, row in enumerate(rows, 1):
            source_path = Path(row["file_path"])
            try:
                relative = source_path.resolve().relative_to(media_root)
            except ValueError as exc:
                raise ValueError(
                    f"indexed source is outside media_root: {source_path}"
                ) from exc
            source_in = float(row["source_in"] or 0.0)
            source_out = float(row["source_out"] or 0.0)
            if source_in < 0 or source_out <= source_in:
                raise ValueError(f"indexed shot has invalid source range: {row['shot_id']}")
            results.append({
                "clip_id": row["clip_id"],
                "rank": position,
                "similarity": 0.0,
                "source": {
                    "relative_path": relative.as_posix(),
                    "source_sha256": row["source_sha256"],
                },
                "start_seconds": source_in,
                "end_seconds": source_out,
                "index_status": "verified_local",
                "review_mode": "local_verified",
                "semantic_status": "verified",
                "conflict_count": 0,
                "adjudication_reasons": [],
                "conflicts": [],
                "recall_only": True,
                "editing_authorized": False,
                "auto_edit": False,
                "retrieval_kind": "local_verified",
                "candidate_id": f"local:{row['clip_id']}:{row['shot_id']}",
                "summary": row["summary"],
                "camera": row["camera"] or "",
            })
    finally:
        connection.close()
    return {
        "format": "montage-local-semantic-search-1",
        "database": {
            "path": str(index),
            "sha256": identity["database_sha256"],
        },
        "query": query,
        "expanded_query_terms": expanded_query_terms(query),
        "result_count": len(results),
        "results": results,
        "recall_only": True,
        "editing_authorized": False,
        "auto_edit": False,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--index", required=True, type=Path)
    parser.add_argument("--query", required=True)
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--status", choices=SEARCHABLE_STATUSES, default="any")
    args = parser.parse_args()
    try:
        result = search(args.index.expanduser().resolve(), args.query, limit=max(1, args.limit), status=args.status)
    except Exception as exc:
        print(json.dumps({"success": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
