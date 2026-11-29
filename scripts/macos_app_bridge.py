"""Canonical JSON stdin/stdout bridge for the local Montage Agent app.

This is a process boundary around the public API. The direct-v2 edit command
is the one explicitly approved Resolve-writing route; arbitrary Resolve and
shell passthrough remain unavailable. Never expose tracebacks on stdout.
"""
from __future__ import annotations

import copy
import asyncio
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import math
import os
import re
import shutil
import stat
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.editing_blueprint import BlueprintError, canonical_sha256, route
from scripts.candidate_geometry_job import (
    RESULT_FILENAME as CANDIDATE_GEOMETRY_RESULT_FILENAME,
    CandidateGeometryJobError,
    build_job as build_candidate_geometry_job,
    validate_result as validate_candidate_geometry_result,
)
from scripts.candidate_geometry_plan import (
    CAPTURE_BUNDLE_FILENAME as CANDIDATE_CAPTURE_BUNDLE_FILENAME,
    REPAIR_PLAN_FILENAME as CANDIDATE_REPAIR_PLAN_FILENAME,
    write_json as write_candidate_json,
)
from scripts.candidate_review_workspace import (
    build_candidate_review_assembly_handoff,
    build_candidate_review_bootstrap_handoff,
    build_candidate_review_capture_bundle,
    build_candidate_review_capture_handoff,
    build_candidate_review_duplicate_handoff,
    build_candidate_review_repair_handoff,
    build_candidate_review_workspace_receipt,
)
from scripts.candidate_vision_job import (
    GEMMA_MODEL_ID as CANDIDATE_REVIEWER_MODEL_ID,
    GEMMA_MODEL_REVISION as CANDIDATE_REVIEWER_MODEL_REVISION,
    RESULT_FILENAME as CANDIDATE_VISION_RESULT_FILENAME,
    CandidateVisionJobError,
    build_job as build_candidate_vision_job,
    load_result as load_candidate_vision_result,
)
from scripts.candidate_vision_plan import (
    BUNDLE_FILENAME as CANDIDATE_REVIEW_BUNDLE_FILENAME,
    CandidateVisionPlanError,
    assemble_candidate_review_bundle,
)
from scripts.idea_planner import IdeaPlannerError, build_brief
from scripts.macos_environment import inspect_environment
from scripts.openmontage_configuration import read_configuration, save_configuration
from scripts.openmontage_native_history import NativeRecoveryMediaUnavailable
from scripts.intent_compilers import discover_directions, discover_shot_structure
from scripts.macos_app_phase21e_b1 import validate_and_project_phase18b1
from scripts.macos_app_phase21e_b2 import validate_and_project_phase18b2
from scripts.macos_app_phase21e_delivery import validate_and_project_delivery
from scripts.material_inventory import build_material_inventory, sha256_file, write_material_inventory
from scripts.mac_windows_deepseek_review import (
    build_windows_review_intake,
    confirmation_queue,
    record_human_decisions,
    supplemental_requests,
)
from scripts.deepseek_candidate_supplement import review_request
from scripts.direct_v2_cut import build_cut_plan, rough_select, run_review
from scripts.native_video_retrieval_v2 import (
    validate_retrieval_v2_delivery_path,
)
from scripts.local_qwen_vision_provider import (
    DEFAULT_MODEL_ID as LOCAL_QWEN_MODEL_ID,
    DEFAULT_MODEL_REVISION as LOCAL_QWEN_MODEL_REVISION,
)
from scripts.local_vision_job import (
    LocalVisionJobError,
    RESULT_FILENAME as LOCAL_VISION_RESULT_FILENAME,
    load_result as load_local_vision_result,
    local_vision_status,
)
from scripts.phase17_contracts import (
    validate_candidate_frame_manifest,
    validate_reference_frame_review,
    validate_reference_mechanical_analysis,
)
from scripts.reference_brief_planner import ReferenceBriefPlannerError, build_reference_brief
from scripts.reference_frame_review_commit import (
    DEFAULT_REVIEWER,
    MAX_INTERPRETATION_BYTES,
    MAX_MECHANICAL_BYTES,
    NEXT_ACTION,
    REVIEW_FILENAME,
    SIDECAR_GATE_SCOPE,
    SIDECAR_FILENAME,
    UNDERSTANDING_STATUS,
    ReferenceReviewCommitError,
    commit_reference_frame_review,
)
from scripts.reference_vision_plan import (
    ReferenceVisionPlanError,
    build_reference_vision_plan,
)
from scripts.reference_video_analyzer import (
    ARTIFACT_FILENAME,
    RECEIPT_FILENAME,
    AnalyzerError,
    analyze_reference_video,
    validate_source_input,
)
from scripts.production_run import (
    PROFILES,
    MODES,
    attach_phase17_review,
    build_phase18a_bootstrap_handoff,
    build_phase18a_duplicate_handoff,
    build_phase18a_live_handoff,
    candidate_review_plan,
    create_production_run,
    import_phase18a_live_execution_result,
    prepare_phase18a_from_live_bootstrap,
    prepare_phase18a_dry_run,
    record_approval,
    resume_production_run,
    save_checkpoint,
    save_production_run,
    validate_production_run_manifest,
    _parse_artifact,
    _phase18a_context,
)
from scripts.phase18a_live_workspace import (
    build_phase18a_picture_capture_handoff,
    build_phase18a_picture_repair_handoff,
    complete_phase18a_picture_capture,
    complete_phase18a_picture_repairs,
)
from scripts.phase18b2_live_workspace import (
    build_phase18b2_prepare_handoff,
    complete_phase18b2_grade_execution,
    complete_phase18b2_prepare,
    import_phase18b2_visual_result,
)
from scripts.phase18b2_visual_plan import RESULT_FILENAME as PHASE18B2_VISUAL_RESULT_FILENAME
from scripts.phase18b1_live_workspace import (
    build_phase18b1_review_handoff,
    complete_phase18b1_live_workspace,
)
from scripts.phase18b_delivery_workspace import (
    build_delivery_live_handoff,
    complete_delivery_live_workspace,
    prepare_delivery_live_profile,
)

DEFAULT_RUN_ROOT = ROOT / ".montage-agent-runs"
BRIDGE_VERSION = "phase21m.macos.bridge.v1"
RUN_ID_RE = re.compile(r"^run-[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
ANALYSIS_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
REFERENCE_ANALYSIS_DIRNAME = ".reference-analysis"
CANDIDATE_REVIEW_DIRNAME = "candidate-review"
PHASE18A_LIVE_DIRNAME = "phase18a-live"
PHASE18B1_LIVE_DIRNAME = "phase18b1"
PHASE18B_DELIVERY_DIRNAME = "phase18b-delivery"
PHASE18B1_BUNDLE_FILENAME = "phase18b1_verified_bundle.json"
PHASE18B2_BUNDLE_FILENAME = "phase18b2_verified_bundle.json"
PHASE18B_DELIVERY_BUNDLE_FILENAME = "delivery_verified_bundle.json"
CANDIDATE_WORKSPACE_RECEIPT_FILENAME = "candidate_review_workspace_receipt.json"
WINDOWS_CONFIRMATION_QUEUE_FILENAME = "windows_deepseek_confirmation_queue.json"
WINDOWS_HUMAN_DECISIONS_FILENAME = "windows_human_decisions.json"
DIRECT_V2_DIR_PREFIX = "direct-v2-app-"
_FILESYSTEM_ROOT = Path(os.path.sep)
_READBACK_MAX_REVIEW_BYTES = 64 * 1024 * 1024
_READBACK_MAX_SIDECAR_BYTES = 1024 * 1024
_READBACK_MAX_SOURCE_BYTES = 8 * 1024 * 1024 * 1024
_READBACK_MAX_FRAME_BYTES = 64 * 1024 * 1024


def search_retrieval_v2_readonly(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """Load the v2 search backend only when the v2 Bridge command is used.

    The Bridge must keep its legacy process boundary usable on runtimes that
    do not have the numerical search dependencies installed.  More
    importantly, this wrapper gives the command one fixed backend entry: the
    command below never imports or accepts a caller-supplied encoder.
    """
    from scripts.search_native_video_retrieval_v2 import (
        search_retrieval_v2_readonly as backend,
    )

    return backend(*args, **kwargs)


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _response(ok: bool, result: Any = None, error: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"ok": ok, "result": result if ok else None, "error": None if ok else error}


def _error(code: str, message: str) -> dict[str, Any]:
    return {"code": code, "message": message}


def _safe_workspace(value: Any) -> Path:
    path = Path(value) if isinstance(value, str) else ROOT
    if not path.is_absolute() or path.is_symlink() or not path.exists() or not path.is_dir():
        raise BlueprintError("workspace_root must be an existing absolute regular directory")
    return path


def _inside(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _safe_run_root(value: Any, workspace: Path, *, create: bool) -> Path:
    if not isinstance(value, str) or not value:
        path = DEFAULT_RUN_ROOT
    else:
        path = Path(value)
    if not path.is_absolute():
        raise BlueprintError("run_root must be an absolute path")
    if not _inside(path, workspace):
        raise BlueprintError("run_root must remain inside workspace_root")
    if path.exists() and (path.is_symlink() or not path.is_dir()):
        raise BlueprintError("run_root must be a non-symlink directory")
    if create:
        path.mkdir(parents=True, exist_ok=True)
    if not path.exists() or path.is_symlink() or not path.is_dir():
        raise BlueprintError("run_root is unavailable")
    return path


def _safe_json_file(value: Any, workspace: Path, label: str) -> tuple[Path, dict[str, Any]]:
    if not isinstance(value, str) or not value:
        raise BlueprintError(f"{label} is required")
    path = Path(value)
    if not path.is_absolute() or path.is_symlink() or not path.exists() or not path.is_file() or path.stat().st_nlink != 1:
        raise BlueprintError(f"{label} must be an absolute regular non-symlink file")
    if not _inside(path, workspace):
        raise BlueprintError(f"{label} must remain inside workspace_root")
    try:
        raw = path.read_text(encoding="utf-8")
        value = json.loads(raw)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise BlueprintError(f"{label} is not readable canonical JSON") from exc
    if not isinstance(value, dict):
        raise BlueprintError(f"{label} must contain a JSON object")
    try:
        _canonical(value)  # reject NaN/Infinity; ordinary pretty JSON is valid input
    except ValueError as exc:
        raise BlueprintError(f"{label} must not contain NaN or Infinity") from exc
    return path, value


def _reject_nul(value: Any) -> None:
    """Reject NUL bytes anywhere inside a parsed JSON structure."""
    if isinstance(value, str):
        if "\x00" in value:
            raise BlueprintError("interpretations_json must not contain NUL bytes")
    elif isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str) and "\x00" in key:
                raise BlueprintError("interpretations_json must not contain NUL bytes")
            _reject_nul(item)
    elif isinstance(value, list):
        for item in value:
            _reject_nul(item)


def _safe_interpretations_json(value: Any) -> list[dict[str, Any]]:
    """Strictly parse the wire-encoded interpretations JSON string into a list.

    The commit API owns the deep canonical per-shot validation; this boundary
    only rejects non-string / malformed / non-list payloads, NaN/Infinity,
    NUL bytes and oversized payloads before any commit happens.
    """
    if not isinstance(value, str) or not value:
        raise BlueprintError("interpretations_json is required as a UTF-8 JSON string")
    if len(value.encode("utf-8")) > MAX_INTERPRETATION_BYTES:
        raise BlueprintError("interpretations_json exceeds the size cap")
    if "\x00" in value:
        raise BlueprintError("interpretations_json must not contain NUL bytes")
    try:
        parsed = json.loads(value)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise BlueprintError("interpretations_json is not readable JSON") from exc
    if not isinstance(parsed, list):
        raise BlueprintError("interpretations_json must decode to a JSON list")
    try:
        _canonical(parsed)  # reject NaN/Infinity
    except ValueError as exc:
        raise BlueprintError("interpretations_json must not contain NaN or Infinity") from exc
    _reject_nul(parsed)
    return parsed


def _safe_database(value: Any, workspace: Path) -> Path:
    if not isinstance(value, str) or not value:
        raise BlueprintError("database_path is required")
    path = Path(value)
    if not path.is_absolute() or path.is_symlink() or not path.exists() or not path.is_file() or path.stat().st_nlink != 1:
        raise BlueprintError("database_path must be an absolute regular non-symlink file")
    if path.suffix.lower() not in {".sqlite", ".db"}:
        raise BlueprintError("database_path must be a SQLite database file")
    if not _inside(path, workspace):
        raise BlueprintError("database_path must remain inside workspace_root")
    return path


def _safe_explicit_workspace(value: Any) -> Path:
    """Resolve a v2 command workspace only when the caller supplies it."""
    if not isinstance(value, str) or not value:
        raise BlueprintError("workspace_root is required for Retrieval v2 commands")
    return _safe_workspace(value).resolve()


def _safe_v2_path(
    value: Any,
    workspace: Path,
    label: str,
    *,
    directory: bool = False,
    suffixes: frozenset[str] | None = None,
) -> Path:
    """Validate one explicit, read-only Retrieval v2 path.

    Retrieval v2 Bridge inputs are deliberately narrower than the legacy
    Bridge inputs: every path is explicit, absolute, canonicalized inside the
    requested workspace, and final-file symlinks/hardlinks are refused.  The
    backend owns contract/database semantics; this helper owns only the
    process-boundary path policy.
    """
    if not isinstance(value, str) or not value:
        raise BlueprintError(f"{label} is required")
    if "\x00" in value:
        raise BlueprintError(f"{label} must not contain NUL bytes")
    try:
        supplied = Path(value)
    except (OSError, TypeError, ValueError) as exc:
        raise BlueprintError(f"{label} is not a valid path") from exc
    if not supplied.is_absolute():
        raise BlueprintError(f"{label} must be an absolute path")
    if supplied.is_symlink():
        raise BlueprintError(f"{label} must not be a symlink")
    try:
        resolved = supplied.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise BlueprintError(f"{label} does not exist") from exc
    if not _inside(resolved, workspace):
        raise BlueprintError(f"{label} must remain inside workspace_root")
    if directory:
        if not resolved.is_dir():
            raise BlueprintError(f"{label} must be an existing regular directory")
        return resolved
    if not resolved.is_file():
        raise BlueprintError(f"{label} must be an existing regular file")
    try:
        if resolved.stat().st_nlink != 1:
            raise BlueprintError(f"{label} must have exactly one hard link")
    except OSError as exc:
        raise BlueprintError(f"{label} is not readable") from exc
    if suffixes and resolved.suffix.lower() not in suffixes:
        expected = ", ".join(sorted(suffixes))
        raise BlueprintError(f"{label} must use one of these suffixes: {expected}")
    return resolved


def _validate_v2_bridge_result(value: Any, label: str) -> dict[str, Any]:
    """Keep the v2 result projection recall-only at the Bridge boundary."""
    if not isinstance(value, dict):
        raise BlueprintError(f"{label} returned a non-object result")
    if value.get("format") != "native-video-retrieval-contract-2":
        raise BlueprintError(f"{label} returned a non-v2 result")
    if value.get("recall_only") is not True:
        raise BlueprintError(f"{label} result is not recall-only")
    if value.get("editing_authorized") is not False:
        raise BlueprintError(f"{label} result grants editing authorization")
    if value.get("test_only") is not False:
        raise BlueprintError(f"{label} result is not production-ready")
    if value.get("production_ready") is not True:
        raise BlueprintError(f"{label} result is not production-ready")
    if value.get("frozen_retrieval_v1_compatible") is True:
        raise BlueprintError(f"{label} mixed v1-compatible retrieval into v2")

    if value.get("review_mode") == "fast":
        if value.get("index_status") != "index_limited":
            raise BlueprintError("fast Retrieval v2 result must remain index_limited")
        if value.get("auto_edit") is not False:
            raise BlueprintError("fast Retrieval v2 result must keep auto_edit=false")
        eligibility_values = [
            value[key]
            for key in ("auto_edit_eligible", "producer_auto_edit_eligible")
            if key in value
        ]
        if not eligibility_values or any(item is not False for item in eligibility_values):
            raise BlueprintError(
                "fast Retrieval v2 result must keep auto_edit_eligible=false"
            )
        if value.get("producer_auto_edit") is True:
            raise BlueprintError("fast Retrieval v2 result must keep producer auto_edit=false")
        capabilities = value.get("producer_capabilities")
        if isinstance(capabilities, dict):
            if capabilities.get("index_status") != "index_limited":
                raise BlueprintError(
                    "fast Retrieval v2 producer capability must remain index_limited"
                )
            if capabilities.get("auto_edit") is not False:
                raise BlueprintError(
                    "fast Retrieval v2 producer capability must keep auto_edit=false"
                )
    return value


def _match_production_media_scope(workspace: Path, media: Any) -> dict[str, Any]:
    from scripts.openmontage_local_index import active_local_binding, require_indexed_media_in_scope
    if not isinstance(media, str) or not media.startswith("/") or "\0" in media:
        raise BlueprintError("请选择素材文件夹。")
    requested = Path(media)
    if requested.is_symlink() or not requested.is_dir():
        raise BlueprintError("素材文件夹当前不可用。")
    root = requested.resolve(strict=True)
    local, _, _ = _local_semantic_pointer(workspace)
    if local.is_file():
        try:
            identity = active_local_binding(local, str(root))
            require_indexed_media_in_scope(identity)
        except (OSError, ValueError):
            pass
        else:
            keys = ("database_path", "contract_path", "database_sha256", "contract_sha256", "media_root")
            return {"media_root": str(root), "local_binding": {"workspace": str(workspace),
                    **{key: identity[key] for key in keys}}}
    pointer, data, _ = _retrieval_import_pointer(workspace)
    config_path = workspace / "config/openmontage-engine.json"
    if data is not None and config_path.is_file():
        _, config = _safe_json_file(str(config_path), workspace, "OpenMontage settings")
        configured = config.get("media_root")
        if isinstance(configured, str) and Path(configured).is_absolute() and Path(configured).resolve() == root:
            _, selected = _safe_json_file(str(pointer), workspace, "active Windows index")
            digest = selected.get("database_sha256")
            if (selected.get("format") != "native-video-retrieval-v2-active-database-1"
                    or selected.get("recall_only") is not True or selected.get("editing_authorized") is not False
                    or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)):
                raise BlueprintError("当前 Windows 索引需要重新导入。")
            database = _safe_v2_path(selected.get("database_path"), workspace, "Windows index",
                                     suffixes=frozenset({".sqlite"}))
            from scripts.material_inventory import build_material_inventory
            from scripts.native_video_retrieval_v2 import sha256_file, validate_retrieval_v2_database_readonly
            contract = _safe_v2_path(str(database.parent / "RETRIEVAL_V2_CONTRACT.json"), workspace,
                                     "Windows index contract", suffixes=frozenset({".json"}))
            validate_retrieval_v2_database_readonly(database, contract=contract, expected_database_sha256=digest)
            inventory = build_material_inventory(database, expected_sha256=digest)
            for clip in inventory["clips"]:
                relative = Path(clip["relative_path"])
                if relative.is_absolute() or ".." in relative.parts:
                    continue
                path = (root / relative).resolve()
                if path.is_relative_to(root) and path.is_file() and sha256_file(path) == clip["source_sha256"]:
                    return {"media_root": str(root), "windows_database": str(database), "windows_sha256": digest}
    raise BlueprintError("这个文件夹还没有匹配的素材索引。可导入 Windows 索引，或选择已有本地索引覆盖的目录。")


def _retrieval_import_pointer(workspace: Path) -> tuple[Path, bytes | None, str]:
    root = workspace / "semantic_databases"
    pointer = root / "native-video-retrieval-v2-active.json"
    if root.is_symlink() or pointer.is_symlink():
        raise BlueprintError("索引安装目录和当前索引指针不能是链接")
    data = pointer.read_bytes() if pointer.exists() else None
    return pointer, data, hashlib.sha256(data).hexdigest() if data is not None else "missing"


def _retrieval_import_command(params: dict[str, Any], workspace: Path, *, activate: bool) -> dict[str, Any]:
    from scripts.native_video_v9_import import (
        inspect_retrieval_v2_source, import_retrieval_v2_delivery,
        retrieval_v2_active_payload, atomic_write_json,
    )
    required = {"workspace_root", "source_path"}
    if activate:
        required |= {"expected_contract_sha256", "expected_database_sha256", "expected_active_revision"}
    if set(params) != required:
        raise BlueprintError("索引导入只接受所选交接包和当前校验绑定")
    source = params["source_path"]
    if not isinstance(source, str) or not source.startswith("/") or "\0" in source:
        raise BlueprintError("请选择本地交接包 ZIP 或两文件目录的绝对路径")
    source = Path(source)
    pointer, old_data, revision = _retrieval_import_pointer(workspace)
    if activate and params["expected_active_revision"] != revision:
        raise BlueprintError("当前索引选择已改变；请重新检查，不会覆盖新选择")
    inspection = inspect_retrieval_v2_source(source)
    if not activate:
        return {**inspection, "source_path": str(source), "workspace_root": str(workspace), "active_revision": revision}
    expected = (params["expected_contract_sha256"], params["expected_database_sha256"])
    if (inspection["retrieval_contract_sha256"], inspection["database_sha256"]) != expected:
        raise BlueprintError("交接包在检查后已改变；未导入或切换索引")
    result = import_retrieval_v2_delivery(source, workspace / "semantic_databases", activate=False)
    if (result["retrieval_contract_sha256"], result["database_sha256"]) != expected:
        raise BlueprintError("导入期间交接包已改变；只保留快照，未切换当前索引")
    _, current_data, current_revision = _retrieval_import_pointer(workspace)
    if current_revision != revision:
        raise BlueprintError("导入期间当前索引选择已改变；快照保留，未覆盖新选择")
    backup = None
    if current_data is not None:
        backup = pointer.with_name("native-video-retrieval-v2-active.backup-" + uuid.uuid4().hex + ".json")
        with backup.open("xb") as output:
            output.write(old_data)
        backup.chmod(0o600)
    atomic_write_json(pointer, retrieval_v2_active_payload(result))
    return {**result, "activated": True, "workspace_root": str(workspace),
            "source_path": str(source), "backup_path": str(backup) if backup else None,
            "active_revision": _retrieval_import_pointer(workspace)[2]}


def _local_semantic_pointer(workspace: Path) -> tuple[Path, bytes | None, str]:
    root = workspace / "semantic_databases"
    snapshots = root / "local-verified"
    pointer = root / "local-semantic-active.json"
    if root.is_symlink() or snapshots.is_symlink() or pointer.is_symlink():
        raise BlueprintError("本地已验证索引目录、快照目录和当前索引指针不能是链接")
    data = pointer.read_bytes() if pointer.exists() else None
    return pointer, data, hashlib.sha256(data).hexdigest() if data is not None else "missing"


def _local_semantic_source_paths(source: Path) -> tuple[Path, Path]:
    from scripts.semantic_search import INDEX_FILENAME, LOCAL_CONTRACT_FILENAME
    if source.is_symlink() or not source.exists():
        raise BlueprintError("请选择现有的本地已验证索引目录或数据库")
    if source.is_dir():
        database = source / INDEX_FILENAME
        contract = source / LOCAL_CONTRACT_FILENAME
    elif source.is_file() and source.name == INDEX_FILENAME:
        database = source
        contract = source.with_name(LOCAL_CONTRACT_FILENAME)
    else:
        raise BlueprintError("本地已验证索引必须是目录或 semantic-index.sqlite")
    return database, contract


def _local_semantic_inspection(source: Path) -> dict[str, Any]:
    from scripts.semantic_search import validate_local_semantic_index
    database, contract = _local_semantic_source_paths(source)
    try:
        result = validate_local_semantic_index(database, contract)
    except Exception as exc:
        raise BlueprintError(f"本地已验证索引检查失败：{exc}") from exc
    return {
        **result,
        "format": "montage-local-semantic-import-result-1",
        "state": "ready",
        "database_path": None,
        "database_installed": False,
        "activated": False,
        "reused_existing_database": False,
    }


def _local_semantic_import_command(params: dict[str, Any], workspace: Path, *, activate: bool) -> dict[str, Any]:
    from scripts.native_video_v9_import import atomic_write_json
    required = {"workspace_root", "source_path"}
    if activate:
        required |= {"expected_contract_sha256", "expected_database_sha256", "expected_active_revision"}
    if set(params) != required:
        raise BlueprintError("本地已验证索引导入只接受所选索引和当前校验绑定")
    source_value = params.get("source_path")
    if not isinstance(source_value, str) or not source_value.startswith("/") or "\0" in source_value:
        raise BlueprintError("请选择本地已验证索引目录或数据库的绝对路径")
    source = Path(source_value)
    pointer, old_data, revision = _local_semantic_pointer(workspace)
    if activate and params["expected_active_revision"] != revision:
        raise BlueprintError("当前本地索引选择已改变；请重新检查，不会覆盖新选择")
    inspection = _local_semantic_inspection(source)
    base = {**inspection, "source_path": str(source), "workspace_root": str(workspace),
            "active_revision": revision}
    if not activate:
        return base
    expected = (params["expected_contract_sha256"], params["expected_database_sha256"])
    if (inspection["contract_sha256"], inspection["database_sha256"]) != expected:
        raise BlueprintError("本地索引在检查后已改变；未导入或切换")
    source_database, source_contract = _local_semantic_source_paths(source)
    snapshot_name = (
        inspection["database_sha256"][:16] + "-" + inspection["contract_sha256"][:16]
    )
    destination_root = workspace / "semantic_databases" / "local-verified" / snapshot_name
    if destination_root.is_symlink():
        raise BlueprintError("本地索引快照目录不能是链接")
    destination_root.mkdir(parents=True, exist_ok=True)
    destination_database = destination_root / source_database.name
    destination_contract = destination_root / source_contract.name
    reused = destination_database.exists() or destination_contract.exists()
    if reused:
        try:
            copied = _local_semantic_inspection(destination_root)
        except BlueprintError as exc:
            raise BlueprintError("现有本地索引快照不完整或已改变") from exc
        if (copied["contract_sha256"], copied["database_sha256"]) != expected:
            raise BlueprintError("现有本地索引快照与所选索引不同")
    else:
        temporary = destination_root.with_name(destination_root.name + ".tmp-" + uuid.uuid4().hex)
        temporary.mkdir(parents=True)
        try:
            shutil.copyfile(source_database, temporary / source_database.name)
            shutil.copyfile(source_contract, temporary / source_contract.name)
            copied = _local_semantic_inspection(temporary)
            if (copied["contract_sha256"], copied["database_sha256"]) != expected:
                raise BlueprintError("本地索引复制后校验不一致")
            destination_root.rmdir()
            temporary.replace(destination_root)
        except Exception:
            shutil.rmtree(temporary, ignore_errors=True)
            raise
    _, current_data, current_revision = _local_semantic_pointer(workspace)
    if current_revision != revision:
        raise BlueprintError("导入期间当前本地索引选择已改变；快照保留，未覆盖新选择")
    backup = None
    if current_data is not None:
        backup = pointer.with_name("local-semantic-active.backup-" + uuid.uuid4().hex + ".json")
        with backup.open("xb") as output:
            output.write(old_data)
        backup.chmod(0o600)
    payload = {
        "format": "montage-local-semantic-active-1",
        "database_path": str(destination_database),
        "contract_path": str(destination_contract),
        "database_sha256": inspection["database_sha256"],
        "contract_sha256": inspection["contract_sha256"],
        "recall_only": True,
        "editing_authorized": False,
    }
    atomic_write_json(pointer, payload)
    return {
        **base,
        "database_path": str(destination_database),
        "contract_path": str(destination_contract),
        "database_installed": True,
        "activated": True,
        "reused_existing_database": reused,
        "backup_path": str(backup) if backup else None,
        "active_revision": _local_semantic_pointer(workspace)[2],
    }


def _search_local_semantic_command(params: dict[str, Any]) -> dict[str, Any]:
    allowed = {"workspace_root", "database_path", "contract_path", "media_root", "query", "top_k"}
    if set(params) != allowed:
        raise BlueprintError("本地已验证索引搜索只接受数据库、合同、素材根目录、查询和返回数量")
    workspace = _safe_explicit_workspace(params.get("workspace_root"))
    database = _safe_v2_path(params.get("database_path"), workspace, "database_path",
                             suffixes=frozenset({".sqlite"}))
    contract = _safe_v2_path(params.get("contract_path"), workspace, "contract_path",
                             suffixes=frozenset({".json"}))
    media_root_value = params.get("media_root")
    if not isinstance(media_root_value, str) or not media_root_value.startswith("/") or "\0" in media_root_value:
        raise BlueprintError("media_root 必须是本地素材根目录的绝对路径")
    query = params.get("query")
    top_k = params.get("top_k")
    try:
        from scripts.semantic_search import search_local_semantic_index_for_app
        return search_local_semantic_index_for_app(
            database, contract, query, limit=top_k, media_root=Path(media_root_value)
        )
    except Exception as exc:
        raise BlueprintError(f"本地已验证索引搜索失败：{exc}") from exc


def _store_local_candidate_handoff(
    workspace: Path, artifact: dict[str, Any],
) -> tuple[Path, str, bool]:
    handoff_sha256 = artifact.get("handoff_sha256")
    if (not isinstance(handoff_sha256, str) or len(handoff_sha256) != 64
            or any(ch not in "0123456789abcdef" for ch in handoff_sha256)):
        raise BlueprintError("本地候选交接缺少有效内容哈希")
    root = workspace / "local_candidate_handoffs"
    if root.exists() or root.is_symlink():
        if root.is_symlink() or not root.is_dir():
            raise BlueprintError("本地候选交接目录必须是工作区内的普通目录")
    else:
        root.mkdir(mode=0o700)
    target = root / handoff_sha256
    destination = target / "local-candidate-review-preparation-handoff.json"
    payload = (json.dumps(
        artifact, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False,
    ) + "\n").encode("utf-8")
    payload_sha256 = hashlib.sha256(payload).hexdigest()

    def verify_existing() -> None:
        if (target.is_symlink() or not target.is_dir() or destination.is_symlink()
                or not destination.is_file() or destination.stat().st_nlink != 1
                or destination.read_bytes() != payload
                or set(target.iterdir()) != {destination}):
            raise BlueprintError("现有本地候选交接与请求内容不一致")

    if target.exists() or target.is_symlink():
        verify_existing()
        return destination, payload_sha256, True
    temporary = root / (".tmp-" + uuid.uuid4().hex)
    temporary.mkdir(mode=0o700)
    try:
        with (temporary / destination.name).open("xb") as output:
            output.write(payload)
        (temporary / destination.name).chmod(0o600)
        try:
            temporary.replace(target)
        except FileExistsError:
            shutil.rmtree(temporary, ignore_errors=True)
            verify_existing()
            return destination, payload_sha256, True
    except Exception:
        shutil.rmtree(temporary, ignore_errors=True)
        raise
    return destination, payload_sha256, False


def _prepare_local_candidate_review_handoff_command(
    params: dict[str, Any], workspace: Path,
) -> dict[str, Any]:
    allowed = {
        "workspace_root", "database_path", "contract_path", "media_root",
        "query", "selections",
    }
    if set(params) != allowed:
        raise BlueprintError("本地候选严格复核交接只接受索引、素材根目录、查询和所选候选")
    database = _safe_v2_path(
        params.get("database_path"), workspace, "database_path",
        suffixes=frozenset({".sqlite"}),
    )
    contract = _safe_v2_path(
        params.get("contract_path"), workspace, "contract_path",
        suffixes=frozenset({".json"}),
    )
    media_root = params.get("media_root")
    if not isinstance(media_root, str) or not media_root.startswith("/") or "\0" in media_root:
        raise BlueprintError("media_root 必须是本地素材根目录的绝对路径")
    try:
        from scripts.semantic_search import build_local_candidate_review_handoff
        artifact = build_local_candidate_review_handoff(
            database,
            contract,
            params.get("query"),
            params.get("selections"),
            media_root=Path(media_root),
        )
        destination, file_sha256, reused = _store_local_candidate_handoff(workspace, artifact)
    except BlueprintError:
        raise
    except Exception as exc:
        raise BlueprintError(f"本地候选严格复核交接失败：{exc}") from exc
    authority = artifact["authority"]
    return {
        "format": artifact["format"],
        "status": artifact["status"],
        "handoff_path": str(destination),
        "handoff_sha256": artifact["handoff_sha256"],
        "handoff_file_sha256": file_sha256,
        "database_sha256": artifact["local_index"]["database_sha256"],
        "contract_sha256": artifact["local_index"]["contract_sha256"],
        "candidate_count": artifact["candidate_count"],
        "candidate_ids": [row["candidate_id"] for row in artifact["candidates"]],
        "recall_only": authority["recall_only"],
        "editing_authorized": authority["editing_authorized"],
        "phase17_compatible": authority["phase17_compatible"],
        "run_created": authority["run_created"],
        "next_action": artifact["next_action"]["kind"],
        "reused_existing": reused,
    }


def _inspect_local_candidate_native_v9_coverage_command(
    params: dict[str, Any], workspace: Path,
) -> dict[str, Any]:
    allowed = {
        "workspace_root", "handoff_path", "expected_handoff_sha256",
        "expected_handoff_file_sha256",
    }
    if set(params) != allowed:
        raise BlueprintError("native-v9 覆盖检查只接受已绑定的本地候选交接")
    expected_handoff = params.get("expected_handoff_sha256")
    expected_file = params.get("expected_handoff_file_sha256")
    for value, label in ((expected_handoff, "expected_handoff_sha256"), (expected_file, "expected_handoff_file_sha256")):
        if (not isinstance(value, str) or len(value) != 64
                or any(ch not in "0123456789abcdef" for ch in value)):
            raise BlueprintError(f"{label} 必须是小写 SHA-256")
    handoff_path, handoff = _safe_json_file(
        params.get("handoff_path"), workspace, "handoff_path",
    )
    expected_directory = (
        workspace / "local_candidate_handoffs" / expected_handoff
    ).resolve()
    if (handoff_path.resolve().parent != expected_directory
            or handoff_path.name != "local-candidate-review-preparation-handoff.json"
            or hashlib.sha256(handoff_path.read_bytes()).hexdigest() != expected_file
            or handoff.get("handoff_sha256") != expected_handoff):
        raise BlueprintError("本地候选交接的路径或字节身份不匹配")
    pointer_path = workspace / "semantic_databases" / "native-video-v9-active.json"
    _, pointer = _safe_json_file(str(pointer_path), workspace, "native_video_v9_active")
    required_pointer = {"format", "database_path", "database_sha256"}
    optional_pointer = {"retrieval_contract_version", "retrieval_model_key"}
    if (not required_pointer.issubset(pointer)
            or set(pointer) - required_pointer - optional_pointer
            or pointer.get("format") != "native-video-active-database-1"):
        raise BlueprintError("当前 native-v9 索引指针格式无效")
    database_sha256 = pointer.get("database_sha256")
    if (not isinstance(database_sha256, str) or len(database_sha256) != 64
            or any(ch not in "0123456789abcdef" for ch in database_sha256)):
        raise BlueprintError("当前 native-v9 数据库哈希无效")
    database = _safe_v2_path(
        pointer.get("database_path"), workspace, "native_v9_database_path",
        suffixes=frozenset({".sqlite", ".db"}),
    )
    try:
        from scripts.local_candidate_v9_coverage import inspect_local_candidate_native_v9_coverage
        if sha256_file(database) != database_sha256:
            raise BlueprintError("当前 native-v9 数据库与指针哈希不一致")
        inventory = build_material_inventory(database, expected_sha256=database_sha256)
        return inspect_local_candidate_native_v9_coverage(
            handoff, inventory, database_path=str(database),
        )
    except BlueprintError:
        raise
    except Exception as exc:
        raise BlueprintError(f"native-v9 覆盖检查失败：{exc}") from exc


def _inspect_retrieval_v2_delivery_command(params: dict[str, Any]) -> dict[str, Any]:
    allowed = frozenset({"workspace_root", "delivery_path"})
    unknown = set(params) - allowed
    if unknown:
        raise BlueprintError(
            "inspect_retrieval_v2_delivery accepts only delivery_path"
        )
    workspace = _safe_explicit_workspace(params.get("workspace_root"))
    delivery = _safe_v2_path(
        params.get("delivery_path"),
        workspace,
        "delivery_path",
        directory=True,
    )
    try:
        result = validate_retrieval_v2_delivery_path(delivery)
    except Exception as exc:
        raise BlueprintError(f"Retrieval v2 delivery inspection failed: {exc}") from exc
    return _validate_v2_bridge_result(result, "Retrieval v2 delivery inspection")


def _search_retrieval_v2_command(params: dict[str, Any]) -> dict[str, Any]:
    allowed = frozenset(
        {
            "workspace_root",
            "database_path",
            "contract_path",
            "query",
            "model_bundle_lock",
            "top_k",
        }
    )
    unknown = set(params) - allowed
    if unknown:
        raise BlueprintError("search_retrieval_v2 accepts only database_path, contract_path, query, model_bundle_lock and top_k")
    workspace = _safe_explicit_workspace(params.get("workspace_root"))
    database = _safe_v2_path(
        params.get("database_path"),
        workspace,
        "database_path",
        suffixes=frozenset({".sqlite", ".db"}),
    )
    contract = _safe_v2_path(
        params.get("contract_path"),
        workspace,
        "contract_path",
        suffixes=frozenset({".json"}),
    )
    model_bundle_lock = _safe_v2_path(
        params.get("model_bundle_lock"),
        workspace,
        "model_bundle_lock",
    )
    query = params.get("query")
    if not isinstance(query, str) or not query.strip():
        raise BlueprintError("query must contain non-whitespace text")
    top_k = params.get("top_k")
    if isinstance(top_k, bool) or not isinstance(top_k, int) or not 1 <= top_k <= 1000:
        raise BlueprintError("top_k must be an integer within 1..1000")
    try:
        # Deliberately omit ``encoder`` and every test-only/backend override.
        # The v2 search module therefore takes only its exact local SigLIP2
        # production path from this Bridge command.
        result = search_retrieval_v2_readonly(
            database,
            contract=contract,
            query=query,
            top_k=top_k,
            model_bundle_lock=model_bundle_lock,
        )
    except Exception as exc:
        raise BlueprintError(f"Retrieval v2 search failed: {exc}") from exc
    return _validate_v2_bridge_result(result, "Retrieval v2 search")


def _finite_duration(value: Any, label: str = "target_duration_seconds") -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise BlueprintError(f"{label} must be a finite number within 0..3600")
    duration = float(value)
    if math.isnan(duration) or math.isinf(duration) or not 0 < duration <= 3600:
        raise BlueprintError(f"{label} must be a finite number within 0..3600")
    return duration


def _discover_limit(value: Any) -> int:
    if value is None:
        return 3
    if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 10:
        raise BlueprintError("limit must be an integer within 1..10")
    return value


def _match_discover_direction(inventory: dict[str, Any], profile: str, direction_id: Any, expected_sha: Any) -> dict[str, Any]:
    if not isinstance(direction_id, str) or not direction_id.strip():
        raise BlueprintError("direction_id is required")
    if not isinstance(expected_sha, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", expected_sha):
        raise BlueprintError("material_inventory_sha256 must be a SHA-256 hex string")
    directions = discover_directions(inventory, profile=profile, limit=10)
    if expected_sha.casefold() != inventory["material_inventory_sha256"]:
        raise BlueprintError("discover direction is expired: material inventory SHA does not match the current inventory")
    matches = [direction for direction in directions if direction["direction_id"] == direction_id]
    if not matches:
        raise BlueprintError("discover direction does not exist for the current inventory")
    direction = matches[0]
    if direction.get("production_profile") != profile or direction.get("material_inventory_sha256") != inventory["material_inventory_sha256"]:
        raise BlueprintError("discover direction is not bound to the requested profile and inventory")
    if direction.get("blocking_gaps") or not direction.get("requirements"):
        raise BlueprintError("discover direction is a gap direction and cannot be compiled")
    return direction


def _discover_entry(direction: dict[str, Any], duration: float, inventory: dict[str, Any]) -> dict[str, Any]:
    """Split the total output duration into real per-shot slot durations."""
    structure_and_slots = discover_shot_structure(direction, inventory, duration)
    return {"direction": direction, "structure": structure_and_slots["structure"], "slots": structure_and_slots["slots"]}


def _inventory_from_params(params: dict[str, Any], workspace: Path, run_root: Path) -> tuple[dict[str, Any], str]:
    inventory_path = params.get("inventory_path")
    database_path = params.get("database_path")
    if bool(inventory_path) == bool(database_path):
        raise BlueprintError("supply exactly one of inventory_path or database_path")
    if inventory_path:
        _, inventory = _safe_json_file(inventory_path, workspace, "inventory_path")
        return inventory, "inventory_json"
    database = _safe_database(database_path, workspace)
    expected = params.get("expected_database_sha256")
    if expected is not None and (not isinstance(expected, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", expected)):
        raise BlueprintError("expected_database_sha256 must be a SHA-256 hex string")
    before = sha256_file(database)
    inventory = build_material_inventory(database, expected_sha256=expected)
    after = sha256_file(database)
    if before != after:
        raise BlueprintError("database changed during read-only inventory build")
    generated_dir = run_root / ".generated-inventory"
    generated_dir.mkdir(parents=True, exist_ok=True)
    generated_path = generated_dir / f"{inventory['material_inventory_sha256']}.json"
    if generated_path.exists() and (generated_path.is_symlink() or generated_path.stat().st_nlink != 1):
        raise BlueprintError("generated inventory path is unsafe")
    if not generated_path.exists():
        write_material_inventory(inventory, generated_path)
    return inventory, "database_readonly_generated_inventory"


def _run_path(run_root: Path, run_id: Any) -> Path:
    if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
        raise BlueprintError("run_id is invalid")
    path = run_root / run_id / "manifest.json"
    if path.parent.is_symlink() or path.is_symlink():
        raise BlueprintError("run manifest path is symlinked")
    return path


def _candidate_set_summary(manifest: dict[str, Any]) -> dict[str, Any] | None:
    """Return bounded candidate facts derived from already-validated artifacts.

    RunSummary must not expose the full candidate set, but the App needs enough
    information at the intake gate to explain whether anything can proceed
    automatically.  This projection remains tied to the immutable candidate
    set hash and never changes ranking or review eligibility.
    """
    stage = manifest.get("stages", {}).get("candidate_set")
    if not isinstance(stage, dict):
        return None
    row = next((
        item for item in stage.get("artifacts", [])
        if item.get("state") == "attached"
        and item.get("artifact_kind") == "candidate_set"
        and isinstance(item.get("artifact_json"), str)
    ), None)
    if row is None:
        return None
    try:
        candidate_set = json.loads(row["artifact_json"])
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    slots = candidate_set.get("slots")
    if not isinstance(slots, list):
        return None
    candidates = [
        candidate
        for slot in slots if isinstance(slot, dict)
        for candidate in slot.get("candidates", []) if isinstance(candidate, dict)
    ]
    return {
        "candidate_set_sha256": candidate_set.get("candidate_set_sha256"),
        "slot_count": len(slots),
        "review_required_slot_count": sum(slot.get("review_required") is True for slot in slots if isinstance(slot, dict)),
        "candidate_count": len(candidates),
        "unique_clip_count": len({candidate.get("clip_id") for candidate in candidates if candidate.get("clip_id")}),
        "unique_source_count": len({candidate.get("source_sha256") for candidate in candidates if candidate.get("source_sha256")}),
        "exploratory_only_count": sum(candidate.get("candidate_tier") == "exploratory_only" for candidate in candidates),
        "automatic_eligible_count": sum(candidate.get("automatic_eligible") is True for candidate in candidates),
    }


def _summary(manifest: dict[str, Any], path: Path | None = None) -> dict[str, Any]:
    stages = {
        name: {
            "status": stage["status"],
            "evidence_context": stage["evidence_context"],
            "gaps": stage["gaps"],
            "artifact_kinds": [row["artifact_kind"] for row in stage["artifacts"]],
            "artifact_summaries": [
                {
                    "artifact_kind": row["artifact_kind"],
                    "artifact_sha256": row["artifact_sha256"],
                    "source": row["source"],
                    "state": row["state"],
                    "reason": row["reason"],
                }
                for row in stage["artifacts"]
            ],
        }
        for name, stage in manifest["stages"].items()
    }
    result = {
        "run_id": manifest["run_id"],
        "mode": manifest["mode"],
        "production_profile": manifest["production_profile"],
        "execution_context": manifest["execution_context"],
        "current_stage": manifest["current_stage"],
        "next_action": manifest["next_action"],
        "truth_status": "test_only_pending" if manifest["execution_context"] == "test_only" else "local_contract_pending",
        "gaps": manifest["gaps"],
        "stages": stages,
        "approval_history": manifest["approval_history"],
        "checkpoint_count": len(manifest["checkpoint_history"]),
        "manifest_path": str(path) if path else None,
        "manifest_sha256": manifest.get("production_run_manifest_sha256"),
    }
    candidate_summary = _candidate_set_summary(manifest)
    if candidate_summary is not None:
        result["candidate_set_summary"] = candidate_summary
    preview = _phase18a_preview(manifest)
    if preview is not None:
        result["phase18a_preview"] = preview
    live = _phase18a_live_status(manifest)
    if live is not None:
        result["phase18a_live_status"] = live
    return result


def _phase18a_preview(manifest: dict[str, Any]) -> dict[str, Any] | None:
    stage = manifest.get("stages", {}).get("phase18a")
    if not isinstance(stage, dict) or not stage.get("artifacts"):
        return None
    rows: dict[str, dict[str, Any]] = {}
    for row in stage["artifacts"]:
        if row.get("state") == "attached" and isinstance(row.get("artifact_json"), str):
            rows[row["artifact_kind"]] = row
    required = ("resolve_media_inventory", "bound_resolve_edit_plan", "resolve_execution_request", "resolve_execution_receipt")
    if not all(kind in rows for kind in required):
        return None
    try:
        bound = json.loads(rows["bound_resolve_edit_plan"]["artifact_json"])
        request = json.loads(rows["resolve_execution_request"]["artifact_json"])
        receipt = json.loads(rows["resolve_execution_receipt"]["artifact_json"])
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    planned_placements = []
    for track in bound["tracks"]:
        for item in track["placements"]:
            planned_placements.append({
                "execution_placement_id": item["execution_placement_id"],
                "slot_id": item["slot_id"],
                "media_pool_item_id": item["media_pool_item_id"],
                "track_index": item["track_index"],
                "source_start_frame": item["source_start_frame"],
                "source_end_frame": item["source_end_frame"],
                "record_start_frame": item["record_start_frame"],
                "record_end_frame": item["record_end_frame"],
                "record_start_frame_absolute": item["record_start_frame_absolute"],
                "record_end_frame_absolute": item["record_end_frame_absolute"],
            })
    return {
        "phase_status": stage["status"],
        "evidence_context": stage["evidence_context"],
        "verified": stage["status"] == "verified",
        "request_sha256": request["resolve_execution_request_sha256"],
        "receipt_status": receipt["status"],
        "original_timeline": {key: bound["original_timeline"][key] for key in ("timeline_id", "timeline_name", "timeline_index")},
        "duplicate_timeline": {key: bound["duplicate_timeline"][key] for key in ("timeline_id", "timeline_name", "timeline_index")},
        "track_creation_steps": bound["track_creation_steps"],
        "planned_placements": planned_placements,
        "request_actions": [
            {"sequence": step["sequence"], "tool": step["tool"], "action": step["action"], "target_timeline_id": step["target_timeline_id"], "readback_required": step["readback_required"]}
            for step in request["steps"]
        ],
        "post_append_picture_repair_required": request["post_append_picture_repair_required"],
        "approval_policy": request["approval_policy"],
    }


def _phase18a_live_status(manifest: dict[str, Any]) -> dict[str, Any] | None:
    """Compact production-only Phase 18A live state derived from the validated manifest.

    A validated manifest derives the phase18a stage status exactly from the
    attached receipt status, so pending + pending_review means the dry-run
    receipt and verified + production_readback means executed_verified.  The
    result never contains raw artifact JSON or any confirm token value, and it
    is only present for production runs.
    """
    if manifest.get("execution_context") != "production":
        return None
    stage = manifest.get("stages", {}).get("phase18a")
    if not isinstance(stage, dict) or not stage.get("artifacts"):
        return None
    rows: dict[str, dict[str, Any]] = {}
    for row in stage["artifacts"]:
        if row.get("state") == "attached" and isinstance(row.get("artifact_json"), str):
            rows[row["artifact_kind"]] = row
    required = ("resolve_media_inventory", "bound_resolve_edit_plan", "resolve_execution_request", "resolve_execution_receipt")
    if not all(kind in rows for kind in required):
        return None
    try:
        media = json.loads(rows["resolve_media_inventory"]["artifact_json"])
        request = json.loads(rows["resolve_execution_request"]["artifact_json"])
        receipt = json.loads(rows["resolve_execution_receipt"]["artifact_json"])
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(media, dict) or not isinstance(request, dict) or not isinstance(receipt, dict):
        return None
    receipt_status = receipt.get("status")
    result: dict[str, Any] = {
        "execution_context": "production",
        "receipt_status": receipt_status,
        "phase_status": stage.get("status"),
        "evidence_context": stage.get("evidence_context"),
        "verified": receipt_status == "executed_verified",
        "ready_for_controlled_execution": False,
        "manifest_sha256": manifest.get("production_run_manifest_sha256"),
        "request_sha256": request.get("resolve_execution_request_sha256"),
    }
    if receipt_status == "dry_run_verified":
        policy = request.get("approval_policy")
        if not isinstance(policy, dict):
            return None
        result["live_state"] = "ready_for_controlled_execution"
        result["ready_for_controlled_execution"] = True
        result.update({
            "original_timeline_id": request.get("original_timeline_id"),
            "original_timeline_name": media.get("original_timeline", {}).get("timeline_name"),
            "duplicate_timeline_id": request.get("duplicate_timeline_id"),
            "duplicate_timeline_name": media.get("duplicate_timeline", {}).get("timeline_name"),
            "requires_explicit_human_confirmation": bool(policy.get("human_approval_required")),
            "ephemeral_confirm_token_required": bool(policy.get("ephemeral_confirm_token_required_at_execution")),
            "confirm_token_persisted": bool(policy.get("confirm_token_persisted")),
            "live_executor": "davinci-resolve-pro",
        })
    elif receipt_status == "executed_verified":
        result["live_state"] = "executed_verified"
        result["verified"] = True
    else:
        return None
    return result


_PHASE17_VISUAL_FIELDS = ("subject", "action", "timing", "composition", "movement", "lighting", "quality_control", "editorial_use")


def _phase17_bundle_batches(review_bundle: dict[str, Any]) -> list[dict[str, Any]]:
    legacy_keys = {"review_target", "review_results", "manifests"}
    if isinstance(review_bundle, dict) and set(review_bundle) == legacy_keys:
        return [review_bundle]
    if isinstance(review_bundle, dict) and set(review_bundle) == {"schema_version", "batches"} and review_bundle.get("schema_version") == 1 and isinstance(review_bundle.get("batches"), list):
        batches = review_bundle["batches"]
        if batches and all(isinstance(batch, dict) and set(batch) == legacy_keys for batch in batches):
            return batches
    raise BlueprintError("Phase 17 review bundle must contain exactly review_target, review_results, and manifests, or exactly schema_version=1 and batches")


def _phase17_review_workbench(manifest: dict[str, Any], review_bundle: dict[str, Any], updated: dict[str, Any]) -> dict[str, Any]:
    """Compact closed preview of the in-memory Phase 17 replay.

    The bundle was already fully validated by attach_phase17_review in memory;
    this projection only copies frame-grounded evidence.  Rejected and gap
    candidates never receive invented frames, shots, or visual analysis, and
    the response never contains raw artifact JSON.
    """
    bundle_batches = _phase17_bundle_batches(review_bundle)
    target_artifacts = [batch["review_target"] for batch in bundle_batches]
    if any(not isinstance(target, dict) or not isinstance(target.get("targets"), list) for target in target_artifacts):
        raise BlueprintError("Phase 17 preview target shape is invalid")
    results = [result for batch in bundle_batches for result in batch["review_results"]]
    manifests: dict[str, dict[str, Any]] = {}
    for batch in bundle_batches:
        if not isinstance(batch["review_results"], list) or not isinstance(batch["manifests"], dict):
            raise BlueprintError("Phase 17 preview results/manifests shape is invalid")
        for candidate_id, frame_manifest in batch["manifests"].items():
            if candidate_id in manifests:
                raise BlueprintError("preview frame manifest identity is duplicated across batches")
            manifests[candidate_id] = frame_manifest
    target_rows = [row for target in target_artifacts for row in target["targets"]]
    target_by_id: dict[str, dict[str, Any]] = {}
    for row in target_rows:
        if not isinstance(row, dict) or not isinstance(row.get("candidate_id"), str) or not row["candidate_id"] or row["candidate_id"] in target_by_id:
            raise BlueprintError("preview target identity is invalid or duplicated")
        target_by_id[row["candidate_id"]] = row
    result_by_id: dict[str, dict[str, Any]] = {}
    for result in results:
        candidate_id = result.get("candidate_id") if isinstance(result, dict) else None
        if not isinstance(candidate_id, str) or not candidate_id or candidate_id in result_by_id:
            raise BlueprintError("preview review result identity is invalid or duplicated")
        if candidate_id not in target_by_id:
            raise BlueprintError("preview review result is outside the target")
        if result.get("status") not in {"accepted", "rejected", "blocking_gap"}:
            raise BlueprintError("preview review result status is not legal")
        result_by_id[candidate_id] = result
    for candidate_id in manifests:
        if candidate_id not in target_by_id:
            raise BlueprintError("preview frame manifest is outside the target")
    blueprint = json.loads(next(row for row in manifest["stages"]["blueprint"]["artifacts"] if row["artifact_kind"] == "editing_blueprint")["artifact_json"])
    required_slots = {slot["id"] for slot in blueprint["slots"] if slot.get("required")}
    slot_map = json.loads(next(row for row in updated["stages"]["slot_map"]["artifacts"] if row["artifact_kind"] == "slot_map")["artifact_json"])
    accepted_slots = {entry["slot_id"] for entry in slot_map["entries"] if entry["status"] == "accepted"}
    plan = json.loads(next(row for row in updated["stages"]["edit_plan"]["artifacts"] if row["artifact_kind"] == "deterministic_edit_plan")["artifact_json"])
    handoff = json.loads(next(row for row in updated["stages"]["phase17_handoff"]["artifacts"] if row["artifact_kind"] == "phase17_execution_handoff")["artifact_json"])
    candidates = []
    for row in target_rows:
        candidate_id = row["candidate_id"]
        result = result_by_id.get(candidate_id)
        base = {
            "candidate_id": candidate_id,
            "slot_id": row["slot_id"],
            "rank": row["candidate_set_rank"],
            "tier": row["candidate_tier"],
            "relative_path": row["relative_path"],
            "candidate_source_start": row["source_start_seconds"],
            "candidate_source_end": row["source_end_seconds"],
            "accepted_source_start": None,
            "accepted_source_end": None,
            "accepted_frame_indices": None,
        }
        if result is None:
            if row["slot_id"] in required_slots and row["slot_id"] not in accepted_slots:
                raise BlueprintError("required preview slot lacks an accepted candidate")
            base.update({
                "result_status": "pending", "reason": None, "reviewer": None,
                "slot_reasoning": None, "transition_notes": None, "quality": None,
                "frame_manifest_sha": None, "frame_origin": None, "use_context": None,
                "resolve_binding": None, "frames": [], "shots": [],
            })
            candidates.append(base)
            continue
        status = result["status"]
        if status == "accepted":
            frame_manifest_row = manifests.get(candidate_id)
            if frame_manifest_row is None:
                raise BlueprintError("accepted preview result lacks its frame manifest")
            validate_candidate_frame_manifest(frame_manifest_row, row)
            analysis = result["visual_analysis"]
            reads = {read.get("index"): read for read in analysis["frames"]}
            accepted_indices = set(result["accepted_frame_indices"])
            frames = []
            for frame in frame_manifest_row["frames"]:
                read = reads.get(frame["index"])
                if read is None or read.get("read") is not True:
                    raise BlueprintError("accepted preview frame lacks read evidence")
                frames.append({
                    "index": frame["index"], "time_seconds": frame["time_seconds"],
                    "absolute_path": frame["absolute_path"], "bytes_sha256": frame["bytes_sha256"],
                    "read": True, "observation": read["observation"],
                    "accepted_in_result": frame["index"] in accepted_indices,
                })
            quality = result["quality_artifact"]
            base.update({
                "result_status": "accepted", "reason": None, "reviewer": result["reviewer"],
                "slot_reasoning": result["slot_reasoning"], "transition_notes": result["transition_notes"],
                "accepted_source_start": result["source_start_seconds"],
                "accepted_source_end": result["source_end_seconds"],
                "accepted_frame_indices": result["accepted_frame_indices"],
                "quality": {"status": quality["status"], "passed": quality["passed"], "quality_artifact_sha256": quality["quality_artifact_sha256"]},
                "frame_manifest_sha": frame_manifest_row["candidate_frame_manifest_sha256"],
                "frame_origin": frame_manifest_row["frame_origin"], "use_context": frame_manifest_row["use_context"],
                "resolve_binding": frame_manifest_row.get("resolve_binding"),
                "frames": frames,
                "shots": [{key: shot[key] for key in ("shot_id", "frame_indices") + _PHASE17_VISUAL_FIELDS} for shot in analysis["shots"]],
            })
        else:
            base.update({
                "result_status": status, "reason": result["reason"], "reviewer": None,
                "slot_reasoning": None, "transition_notes": None, "quality": None,
                "frame_manifest_sha": None, "frame_origin": None, "use_context": None,
                "resolve_binding": None, "frames": [], "shots": [],
            })
        candidates.append(base)
    candidate_by_id = {candidate["candidate_id"]: candidate for candidate in candidates}
    batch_previews = [{
        "batch_id": target["batch_id"],
        "batch_size": target["batch_size"],
        "is_tail_batch": target["is_tail_batch"],
        "candidate_review_target_sha256": target["candidate_review_target_sha256"],
        "candidates": [candidate_by_id[candidate_id] for candidate_id in target["candidate_ids"]],
    } for target in target_artifacts]
    target_binding = target_artifacts[0]["candidate_review_target_sha256"] if len(target_artifacts) == 1 else canonical_sha256([target["candidate_review_target_sha256"] for target in target_artifacts])
    return {
        "bundle_sha256": canonical_sha256(review_bundle),
        "batch_id": target_artifacts[0]["batch_id"] if len(target_artifacts) == 1 else "multiple",
        "batch_size": len(candidates),
        "is_tail_batch": len(target_artifacts) == 1 and target_artifacts[0]["is_tail_batch"],
        "candidate_review_target_sha256": target_binding,
        "batches": batch_previews,
        "import_ready": True,
        "accepted_count": sum(1 for item in candidates if item["result_status"] == "accepted"),
        "rejected_count": sum(1 for item in candidates if item["result_status"] == "rejected"),
        "blocking_gap_count": sum(1 for item in candidates if item["result_status"] == "blocking_gap"),
        "deterministic_edit_plan_sha256": plan["deterministic_edit_plan_sha256"],
        "phase17_handoff_sha256": handoff["phase17_execution_handoff_sha256"],
        "candidates": candidates,
    }


def _require_production(manifest: dict[str, Any]) -> None:
    if manifest.get("execution_context") != "production":
        raise BlueprintError("Phase 18A live bridge commands require execution_context=production")


def _phase21e_gate(manifest: dict[str, Any], gate_action: str, stage_name: str, label: str) -> None:
    """Enforce the exact Phase 21E action gate with an untouched stage.

    A valid manifest reaches each Phase 21E boundary exactly once: the target
    stage is still empty and ``next_action`` is the deterministic projection of
    that boundary.  Rejecting anything else forbids overwriting or duplicating
    attached artifacts.
    """
    if manifest.get("next_action") != gate_action:
        raise BlueprintError(f"{label} requires the exact {gate_action} boundary")
    stage = manifest.get("stages", {}).get(stage_name)
    if not isinstance(stage, dict) or not isinstance(stage.get("artifacts"), list) or stage["artifacts"]:
        raise BlueprintError(f"{label} requires the {stage_name} stage to have no attached artifacts; overwrite and duplicate imports are forbidden")


def _phase21e_bundle_command(
    command: str,
    label: str,
    gate_action: str,
    stage_name: str,
    helper: Any,
    params: dict[str, Any],
    workspace: Path,
) -> dict[str, Any]:
    """Shared Phase 21E preview/import dispatch for a bundle helper.

    Preview replays the helper fully in memory and never saves; its summary is
    projected from the untouched on-disk manifest.  Import re-reads the bundle
    file and re-runs the helper, refuses to persist anything unless the
    validated workbench reports ``import_ready``, and only then saves and
    resumes.  Any failure, tamper, unsafe path, wrong action, or duplicate
    leaves the manifest bytes untouched because nothing is written before the
    final save.
    """
    _, path, manifest = _load(params)
    _phase21e_gate(manifest, gate_action, stage_name, label)
    _, bundle = _safe_json_file(params.get("bundle_path"), workspace, "bundle_path")
    updated, workbench = helper(manifest, bundle)
    if command.startswith("import_"):
        if workbench.get("import_ready") is not True:
            raise BlueprintError(f"{label} import requires the validated bundle workbench to be import_ready")
        save_production_run(path, updated)
        return _summary(resume_production_run(path), path)
    return {"workbench": workbench, "summary": _summary(manifest, path)}


def _delivery_bundle_command(command: str, params: dict[str, Any], workspace: Path) -> dict[str, Any]:
    """Preview/import either the first delivery bundle or its verified live upgrade."""
    _, path, manifest = _load(params)
    _, bundle = _safe_json_file(params.get("bundle_path"), workspace, "bundle_path")
    if manifest.get("next_action") == "attach_delivery_dry_run_artifacts":
        _phase21e_gate(manifest, "attach_delivery_dry_run_artifacts", "delivery", "Phase 18B2 delivery")
    elif manifest.get("next_action") == "await_delivery_readback":
        stage = manifest.get("stages", {}).get("delivery")
        if not isinstance(stage, dict) or not stage.get("artifacts"):
            raise BlueprintError("delivery live upgrade requires an attached deferred delivery bundle")
        if not isinstance(bundle, dict) or (bundle.get("receipt") or {}).get("status") != "verified":
            raise BlueprintError(
                "await_delivery_readback accepts only a verified live delivery upgrade; "
                "attach_delivery_dry_run_artifacts is already complete"
            )
    else:
        raise BlueprintError(
            "Phase 18B2 delivery requires the exact attach_delivery_dry_run_artifacts "
            "or await_delivery_readback boundary"
        )
    updated, workbench = validate_and_project_delivery(manifest, bundle)
    if command.startswith("import_"):
        if workbench.get("import_ready") is not True:
            raise BlueprintError("Phase 18B2 delivery import requires an import_ready workbench")
        save_production_run(path, updated)
        return _summary(resume_production_run(path), path)
    return {"workbench": workbench, "summary": _summary(manifest, path)}


def _phase18b1_bundle_command(command: str, params: dict[str, Any], workspace: Path) -> dict[str, Any]:
    """Preview/import the initial B1 bundle or one verified live upgrade."""
    _, path, manifest = _load(params)
    _, bundle = _safe_json_file(params.get("bundle_path"), workspace, "bundle_path")
    stage = manifest.get("stages", {}).get("audio_captions")
    if manifest.get("next_action") != "attach_phase18b1_artifacts" or not isinstance(stage, dict):
        raise BlueprintError("Phase 18B1 bundle requires the exact attach_phase18b1_artifacts boundary")
    if stage.get("artifacts"):
        receipt_status = (bundle.get("receipt") or {}).get("status") if isinstance(bundle, dict) else None
        if receipt_status not in {"applied_verified", "reviewed_no_change_verified"}:
            raise BlueprintError("an attached pending B1 stage accepts only a verified live upgrade")
    updated, workbench = validate_and_project_phase18b1(manifest, bundle)
    if command.startswith("import_"):
        if workbench.get("import_ready") is not True:
            raise BlueprintError("Phase 18B1 import requires an import_ready workbench")
        save_production_run(path, updated)
        return _summary(resume_production_run(path), path)
    return {"workbench": workbench, "summary": _summary(manifest, path)}


def _phase18b2_bundle_command(command: str, params: dict[str, Any], workspace: Path) -> dict[str, Any]:
    """Preview/import the B2 plan bundle or its verified live-grade upgrade."""
    _, path, manifest = _load(params)
    _, bundle = _safe_json_file(params.get("bundle_path"), workspace, "bundle_path")
    stage = manifest.get("stages", {}).get("style_hdr_qc")
    if manifest.get("next_action") != "await_live_grade_or_visual_qc" or not isinstance(stage, dict):
        raise BlueprintError("Phase 18B2 bundle requires the exact await_live_grade_or_visual_qc boundary")
    if stage.get("artifacts"):
        grade_status = (bundle.get("grade_receipt") or {}).get("status") if isinstance(bundle, dict) else None
        qc_status = (bundle.get("qc") or {}).get("status") if isinstance(bundle, dict) else None
        if grade_status != "executed_verified" or qc_status != "verified":
            raise BlueprintError("an attached pending B2 stage accepts only a verified live grade/QC upgrade")
    updated, workbench = validate_and_project_phase18b2(manifest, bundle)
    if command.startswith("import_"):
        if workbench.get("import_ready") is not True:
            raise BlueprintError("Phase 18B2 import requires an import_ready workbench")
        save_production_run(path, updated)
        return _summary(resume_production_run(path), path)
    return {"workbench": workbench, "summary": _summary(manifest, path)}
def _load(request: dict[str, Any], *, create_root: bool = False) -> tuple[Path, Path, dict[str, Any]]:
    workspace = _safe_workspace(request.get("workspace_root"))
    run_root = _safe_run_root(request.get("run_root"), workspace, create=create_root)
    path = _run_path(run_root, request.get("run_id"))
    return workspace, path, resume_production_run(path)


_CANDIDATE_BASE_PARAMS = frozenset({"workspace_root", "run_root", "run_id"})


def _candidate_command_params(params: dict[str, Any], extra: set[str], label: str) -> None:
    if set(params) - (_CANDIDATE_BASE_PARAMS | extra):
        raise BlueprintError(f"{label} contains unsupported parameters")


def _candidate_review_context(params: dict[str, Any], workspace: Path) -> tuple[Path, dict[str, Any], dict[str, Any]]:
    loaded_workspace, manifest_path, manifest = _load(params)
    if loaded_workspace.resolve() != workspace.resolve():
        raise BlueprintError("candidate review workspace changed")
    _require_production(manifest)
    plan = candidate_review_plan(manifest)
    return manifest_path, manifest, plan


def _candidate_review_root(manifest_path: Path, workspace: Path, *, create: bool) -> Path:
    root = manifest_path.parent / CANDIDATE_REVIEW_DIRNAME
    if not _inside(root, workspace) or root.is_symlink():
        raise BlueprintError("candidate review root is unsafe")
    if create:
        root.mkdir(parents=True, exist_ok=True)
    if not root.is_dir() or root.is_symlink():
        raise BlueprintError("candidate review root is unavailable")
    return root.resolve()


def _candidate_execution(params: dict[str, Any], key: str) -> dict[str, Any]:
    value = params.get(key)
    if not isinstance(value, dict):
        raise BlueprintError(f"{key} must be the App-captured execution object")
    return value


def _candidate_review_bootstrap_command(params: dict[str, Any], workspace: Path) -> dict[str, Any]:
    _candidate_command_params(params, set(), "candidate review bootstrap")
    path, manifest, _ = _candidate_review_context(params, workspace)
    return {
        "handoff": build_candidate_review_bootstrap_handoff(manifest),
        "summary": _summary(manifest, path),
    }


def _candidate_review_duplicate_command(params: dict[str, Any], workspace: Path) -> dict[str, Any]:
    _candidate_command_params(params, {"preflight_execution"}, "candidate review duplicate")
    path, manifest, _ = _candidate_review_context(params, workspace)
    handoff = build_candidate_review_duplicate_handoff(
        manifest,
        _candidate_execution(params, "preflight_execution"),
    )
    return {"handoff": handoff, "summary": _summary(manifest, path)}


def _candidate_review_assembly_command(params: dict[str, Any], workspace: Path) -> dict[str, Any]:
    _candidate_command_params(
        params,
        {"preflight_execution", "duplicate_execution"},
        "candidate review assembly",
    )
    path, manifest, _ = _candidate_review_context(params, workspace)
    root = _candidate_review_root(path, workspace, create=True)
    handoff = build_candidate_review_assembly_handoff(
        manifest,
        _candidate_execution(params, "preflight_execution"),
        _candidate_execution(params, "duplicate_execution"),
        output_root=root / "raw_frames",
    )
    return {"handoff": handoff, "summary": _summary(manifest, path)}


def _canonical_candidate_capture_handoff(
    params: dict[str, Any],
    workspace: Path,
) -> tuple[Path, dict[str, Any], dict[str, Any], dict[str, Any]]:
    path, manifest, plan = _candidate_review_context(params, workspace)
    root = _candidate_review_root(path, workspace, create=True)
    assembly = build_candidate_review_assembly_handoff(
        manifest,
        _candidate_execution(params, "preflight_execution"),
        _candidate_execution(params, "duplicate_execution"),
        output_root=root / "raw_frames",
    )
    capture = build_candidate_review_capture_handoff(
        assembly,
        _candidate_execution(params, "assembly_execution"),
    )
    return root, manifest, plan, capture


def _candidate_review_capture_command(params: dict[str, Any], workspace: Path) -> dict[str, Any]:
    _candidate_command_params(
        params,
        {"preflight_execution", "duplicate_execution", "assembly_execution"},
        "candidate review capture",
    )
    _, manifest_path, _ = _load(params)
    _, manifest, _, handoff = _canonical_candidate_capture_handoff(params, workspace)
    return {"handoff": handoff, "summary": _summary(manifest, manifest_path)}


def _complete_candidate_review_capture_command(params: dict[str, Any], workspace: Path) -> dict[str, Any]:
    _candidate_command_params(
        params,
        {"preflight_execution", "duplicate_execution", "assembly_execution", "capture_execution"},
        "complete candidate review capture",
    )
    manifest_path, _, _ = _load(params)
    root, manifest, plan, handoff = _canonical_candidate_capture_handoff(params, workspace)
    capture_bundle = build_candidate_review_capture_bundle(
        handoff,
        _candidate_execution(params, "capture_execution"),
    )
    capture_path = write_candidate_json(root / CANDIDATE_CAPTURE_BUNDLE_FILENAME, capture_bundle)
    try:
        job = build_candidate_geometry_job(
            job_id=f"candidate-geometry-{manifest['run_id'].removeprefix('run-')}",
            review_plan=plan,
            capture_bundle_path=capture_path,
        )
    except CandidateGeometryJobError as exc:
        raise BlueprintError(str(exc)) from exc
    return {
        "status": "captured_frames_verified",
        "capture_bundle_path": str(capture_path),
        "job": job,
        "summary": _summary(manifest, manifest_path),
    }


def _candidate_geometry_artifacts(
    params: dict[str, Any], workspace: Path
) -> tuple[Path, Path, dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
    manifest_path, manifest, plan = _candidate_review_context(params, workspace)
    root = _candidate_review_root(manifest_path, workspace, create=False)
    capture_path, capture = _safe_json_file(
        str(root / CANDIDATE_CAPTURE_BUNDLE_FILENAME), workspace, "candidate capture bundle"
    )
    result_path, result = _safe_json_file(
        params.get("result_path"), workspace, "candidate geometry result"
    )
    expected_result_path = root / CANDIDATE_GEOMETRY_RESULT_FILENAME
    if result_path.resolve() != expected_result_path.resolve():
        raise BlueprintError(
            f"candidate geometry result must be the fixed {CANDIDATE_GEOMETRY_RESULT_FILENAME}"
        )
    try:
        normalized, validated_capture = validate_candidate_geometry_result(result, capture_path)
    except CandidateGeometryJobError as exc:
        raise BlueprintError(str(exc)) from exc
    if validated_capture != capture or normalized["review_plan"] != plan:
        raise BlueprintError("candidate geometry result is stale for the current run")
    repair_path, repair_plan = _safe_json_file(
        str(root / CANDIDATE_REPAIR_PLAN_FILENAME), workspace, "candidate repair plan"
    )
    if Path(normalized["repair_plan_path"]).resolve() != repair_path.resolve():
        raise BlueprintError("candidate geometry result points to a different repair plan")
    return manifest_path, root, manifest, plan, capture, repair_plan


def _import_candidate_geometry_result_command(params: dict[str, Any], workspace: Path) -> dict[str, Any]:
    _candidate_command_params(params, {"result_path"}, "import candidate geometry result")
    path, _, manifest, plan, capture, repair_plan = _candidate_geometry_artifacts(params, workspace)
    handoff = build_candidate_review_repair_handoff(
        review_plan=plan,
        capture_bundle=capture,
        repair_plan=repair_plan,
    )
    unresolved = sum(
        1 for row in repair_plan["decisions"] if row["status"] == "unresolved_rejected"
    )
    return {
        "status": "ready_for_controlled_repair",
        "handoff": handoff,
        "unresolved_count": unresolved,
        "conflict_count": len(repair_plan["conflicts"]),
        "summary": _summary(manifest, path),
    }


def _complete_candidate_review_repairs_command(params: dict[str, Any], workspace: Path) -> dict[str, Any]:
    _candidate_command_params(
        params, {"result_path", "repair_execution"}, "complete candidate review repairs"
    )
    path, root, manifest, plan, capture, repair_plan = _candidate_geometry_artifacts(params, workspace)
    receipt = build_candidate_review_workspace_receipt(
        review_plan=plan,
        capture_bundle=capture,
        repair_plan=repair_plan,
        repair_execution=_candidate_execution(params, "repair_execution"),
    )
    receipt_path = write_candidate_json(
        root / CANDIDATE_WORKSPACE_RECEIPT_FILENAME, receipt
    )
    try:
        job = build_candidate_vision_job(
            job_id=f"candidate-vision-{manifest['run_id'].removeprefix('run-')}",
            review_plan=plan,
            workspace_receipt_path=receipt_path,
        )
    except CandidateVisionJobError as exc:
        raise BlueprintError(str(exc)) from exc
    return {
        "status": "repaired_frames_verified",
        "workspace_receipt_path": str(receipt_path),
        "job": job,
        "summary": _summary(manifest, path),
    }


def _preview_windows_evidence_review_command(params: dict[str, Any], workspace: Path) -> dict[str, Any]:
    _candidate_command_params(params, set(), "Windows evidence review preview")
    manifest_path, manifest, plan = _candidate_review_context(params, workspace)
    root = _candidate_review_root(manifest_path, workspace, create=False)
    _, receipt = _safe_json_file(
        str(root / CANDIDATE_WORKSPACE_RECEIPT_FILENAME), workspace,
        "candidate workspace receipt",
    )
    pointer_path = workspace / "semantic_databases" / "native-video-retrieval-v2-active.json"
    _, pointer = _safe_json_file(str(pointer_path), workspace, "active Retrieval v2 pointer")
    if pointer.get("format") != "native-video-retrieval-v2-active-database-1":
        raise BlueprintError("active Retrieval v2 pointer has the wrong format")
    if pointer.get("recall_only") is not True or pointer.get("editing_authorized") is not False:
        raise BlueprintError("active Retrieval v2 pointer cannot authorize editing")
    database_path = Path(pointer["database_path"]).expanduser()
    if database_path.name != "semantic-index.sqlite" or database_path.is_symlink():
        raise BlueprintError("active Retrieval v2 database path is unsafe")
    if not _inside(database_path, workspace):
        raise BlueprintError("active Retrieval v2 database is outside the workspace")
    contract_path = database_path.parent / "RETRIEVAL_V2_CONTRACT.json"
    if contract_path.is_symlink() or not _inside(contract_path, workspace):
        raise BlueprintError("active Retrieval v2 contract path is unsafe")
    intake = build_windows_review_intake(
        review_plan=plan, workspace_receipt=receipt,
        contract_path=contract_path, database_path=database_path,
    )
    if pointer.get("database_sha256") != intake["database_sha256"]:
        raise BlueprintError("active Retrieval v2 pointer does not match the validated database")
    if pointer.get("review_mode") != intake["review_mode"]:
        raise BlueprintError("active Retrieval v2 pointer review mode differs from the contract")
    return {
        "status": "awaiting_supplemental_review",
        "intake": intake,
        "supplemental_requests": supplemental_requests(intake),
        "summary": _summary(manifest, manifest_path),
    }


def _review_windows_evidence_disputes_command(params: dict[str, Any], workspace: Path) -> dict[str, Any]:
    """Review only disputed repaired frames, never grant editing permission."""
    preview = _preview_windows_evidence_review_command(params, workspace)
    requests = preview["supplemental_requests"]
    token = os.environ.get("ANTHROPIC_AUTH_TOKEN") or os.environ.get("DEEPSEEK_API_KEY") or ""
    if requests and not token:
        raise BlueprintError("DeepSeek credential is missing for disputed-frame review")
    results = [review_request(row, workspace_root=workspace, token=token) for row in requests]
    queue = confirmation_queue(preview["intake"], results)
    manifest_path, _, _ = _candidate_review_context(params, workspace)
    root = _candidate_review_root(manifest_path, workspace, create=False)
    queue_path = write_candidate_json(root / WINDOWS_CONFIRMATION_QUEUE_FILENAME, queue)
    return {
        "status": "awaiting_human_confirmation",
        "confirmation_queue": queue,
        "confirmation_queue_path": str(queue_path),
        "supplemental_review_count": len(results),
        "summary": preview["summary"],
    }


def _confirm_windows_evidence_command(params: dict[str, Any], workspace: Path) -> dict[str, Any]:
    """Record explicit user decisions against a fresh readback of the same evidence."""
    _candidate_command_params(params, {"decisions_json"}, "Windows evidence confirmation")
    manifest_path, _, _ = _candidate_review_context(params, workspace)
    root = _candidate_review_root(manifest_path, workspace, create=False)
    _, saved_queue = _safe_json_file(
        str(root / WINDOWS_CONFIRMATION_QUEUE_FILENAME), workspace, "Windows confirmation queue"
    )
    preview = _preview_windows_evidence_review_command(
        {key: value for key, value in params.items() if key != "decisions_json"}, workspace
    )
    saved_by_id = {row["candidate_id"]: row for row in saved_queue["candidates"]}
    results = []
    for request in preview["supplemental_requests"]:
        row = saved_by_id.get(request["candidate_id"])
        if row is None or row.get("deepseek_output") is None:
            raise BlueprintError("Windows confirmation queue lacks required DeepSeek review")
        results.append({
            "candidate_id": request["candidate_id"], "model_id": "deepseek-flash",
            "frame_sha256": row["frame_sha256"], "output": row["deepseek_output"],
        })
    current_queue = confirmation_queue(preview["intake"], results)
    if saved_queue != current_queue:
        raise BlueprintError("Windows confirmation queue is stale for the current repaired frames or database")
    try:
        decisions = json.loads(params["decisions_json"])
    except (KeyError, TypeError, ValueError) as exc:
        raise BlueprintError("decisions_json must be a JSON decision list") from exc
    receipt = record_human_decisions(current_queue, decisions)
    receipt_path = write_candidate_json(root / WINDOWS_HUMAN_DECISIONS_FILENAME, receipt)
    return {
        "status": "confirmed_pending_phase17",
        "human_decisions_path": str(receipt_path),
        "human_decisions": receipt,
        "editing_authorized": False,
        "summary": preview["summary"],
    }


def _prepare_direct_v2_edit_command(params: dict[str, Any], workspace: Path) -> dict[str, Any]:
    if set(params) != {"workspace_root", "media_root", "idea", "candidate_limit"}:
        raise BlueprintError("direct edit preparation needs media_root, idea and candidate_limit")
    media_root = Path(params["media_root"]).expanduser()
    if not media_root.is_absolute() or not media_root.is_dir():
        raise BlueprintError("direct edit media_root must be an existing absolute directory")
    idea = params["idea"]
    limit = params["candidate_limit"]
    if not isinstance(idea, str) or not idea.strip() or len(idea) > 1000:
        raise BlueprintError("direct edit idea must be non-empty and at most 1000 characters")
    if type(limit) is not int or not 1 <= limit <= 15:
        raise BlueprintError("direct edit candidate_limit must be 1..15")
    token = os.environ.get("ANTHROPIC_AUTH_TOKEN") or os.environ.get("DEEPSEEK_API_KEY") or ""
    if not token:
        raise BlueprintError("DeepSeek credential is missing")
    pointer = workspace / "semantic_databases/native-video-retrieval-v2-active.json"
    if not pointer.is_file():
        raise BlueprintError("accepted Windows v2 pointer is missing")
    output = workspace / "work" / f"{DIRECT_V2_DIR_PREFIX}{uuid.uuid4().hex}"
    plan = run_review(pointer, media_root, output, idea=idea.strip(), token=token, limit=limit)
    candidates = {row["candidate_id"]: row for row in rough_select(pointer, media_root, limit=limit)}
    review_record = json.loads((output / "reviews.json").read_text(encoding="utf-8"))
    reviewed = {row["candidate_id"]: row for row in review_record["reviews"]}
    plan_path = output / "cut-plan.json"
    return {
        "status": "cut_plan_ready",
        "plan_path": str(plan_path),
        "plan_sha256": sha256_file(plan_path),
        "database_sha256": plan["database_sha256"],
        "duration_seconds": plan["duration_seconds"],
        "shots": [{"source_path": row["source_path"],
                   "candidate_id": row["candidate_id"],
                   "source_in_seconds": row["source_in_seconds"],
                   "source_out_seconds": row["source_out_seconds"],
                   "description": row["description"],
                   "windows_disputed_facts": candidates[row["candidate_id"]]["disputed_facts"],
                   "deepseek_frame_reads": reviewed[row["candidate_id"]]["cut"]["frame_reads"],
                   "frame_evidence": row["frame_evidence"]} for row in plan["shots"]],
        "human_confirmation_required": True,
        "editing_authorized": False,
    }


def _openmontage_packet(project: Path, workspace: Path) -> tuple[dict[str, Any], ...]:
    return tuple(_safe_json_file(str(project / name), workspace, "OpenMontage " + name)[1]
                 for name in ("asset_manifest.json", "edit_decisions.json",
                              "checkpoints/assets.json", "checkpoints/edit.json"))


def _openmontage_reference_context(params: dict[str, Any], workspace: Path) -> dict[str, Any]:
    from scripts.openmontage_reference import reference_project_context
    mechanical_path, mechanical = _safe_json_file(params.get("mechanical_analysis_path"), workspace, "mechanical_analysis_path")
    review_path, review = _safe_json_file(params.get("reference_frame_review_path"), workspace, "reference_frame_review_path")
    return reference_project_context(mechanical, review, mechanical_path=str(mechanical_path),
        review_path=str(review_path), mode=params.get("mode", "remake"),
        profile=params.get("profile", "story_montage"), duration=params.get("target_duration_seconds"),
        idea=params.get("idea"))


def _openmontage_reference_binding(documents: dict[str, Any], workspace: Path) -> dict[str, Any] | None:
    binding = documents["brief"].get("metadata", {}).get("mac_reference")
    if binding is None:
        return None
    if not isinstance(binding, dict):
        raise BlueprintError("mac_reference must contain the current reference binding")
    from scripts.openmontage_reference import validate_reference_project
    context = _openmontage_reference_context(binding, workspace)
    validate_reference_project(documents, context)
    return context["reference_binding"]


def _prepare_openmontage_edit_command(params: dict[str, Any], workspace: Path) -> dict[str, Any]:
    from scripts.openmontage_resolve import build_assembly_plan
    from scripts.semantic_acceptance import load_semantic_policy
    policy = load_semantic_policy(workspace)
    documents = None
    reference_binding = None
    inventory_options = {}
    if set(params) == {"workspace_root", "project_path"}:
        raw_project = Path(params["project_path"])
        if not raw_project.is_absolute():
            raise BlueprintError("OpenMontage project_path must be absolute")
        packet = _openmontage_packet(raw_project, workspace)
        if any((raw_project / name).exists() for name in ("brief.json", "scene_plan.json")):
            from scripts.openmontage_project import validate_documents
            brief = _safe_json_file(str(raw_project / "brief.json"), workspace, "OpenMontage brief")[1]
            scenes = _safe_json_file(str(raw_project / "scene_plan.json"), workspace, "OpenMontage scene plan")[1]
            documents = {"brief": brief, "scene_plan": scenes,
                "asset_manifest": packet[0], "edit_decisions": packet[1]}
            validate_documents(workspace, documents)
    elif set(params) in ({"workspace_root", "project_json"}, {"workspace_root", "reference_choices_json"},
                         {"workspace_root", "idea_choices_json"}, {"workspace_root", "local_idea_choices_json"}):
        from scripts.openmontage_project import validate_documents
        if policy is None:
            raise BlueprintError("project JSON requires the user's Mac development policy")
        if "reference_choices_json" in params or "idea_choices_json" in params:
            from scripts.material_inventory import request_inventory_reader
            inventory_options = {"_inventory_reader": request_inventory_reader()}
        if "local_idea_choices_json" in params:
            from scripts.openmontage_local_index import compile_local_choices
            documents = compile_local_choices(workspace, json.loads(params["local_idea_choices_json"]))
            inventory_options = {"local_pointer_path": workspace / "semantic_databases/local-semantic-active.json"}
        elif "reference_choices_json" in params:
            from scripts.openmontage_project import reference_choice_candidates
            from scripts.openmontage_reference import compile_reference_choices
            request = json.loads(params["reference_choices_json"])
            if not isinstance(request, dict) or not isinstance(request.get("reference_binding"), dict):
                raise BlueprintError("reference choices require the canonical reference binding")
            context = _openmontage_reference_context(request["reference_binding"], workspace)
            pointer = _safe_json_file(str(workspace / "semantic_databases/native-video-retrieval-v2-active.json"), workspace, "active retrieval pointer")[1]
            documents = compile_reference_choices(context, request,
                reference_choice_candidates(workspace, request, **inventory_options), database_sha256=pointer["database_sha256"])
            reference_binding = context["reference_binding"]
        elif "idea_choices_json" in params:
            from scripts.openmontage_project import compile_idea_choices, reference_choice_candidates
            request = json.loads(params["idea_choices_json"])
            if not isinstance(request, dict):
                raise BlueprintError("idea choices require a JSON object")
            pointer = _safe_json_file(str(workspace / "semantic_databases/native-video-retrieval-v2-active.json"), workspace, "active retrieval pointer")[1]
            documents = compile_idea_choices(workspace, request,
                reference_choice_candidates(workspace, request, **inventory_options), database_sha256=pointer["database_sha256"])
        else:
            documents = json.loads(params["project_json"])
        validate_documents(workspace, documents)
        manifest, edit = documents["asset_manifest"], documents["edit_decisions"]
        if not inventory_options and edit.get("metadata", {}).get("local_index_binding") is not None:
            inventory_options = {"local_pointer_path": workspace / "semantic_databases/local-semantic-active.json"}
        project_id = "mac-openmontage-" + uuid.uuid4().hex
        checkpoints = [{"version": "1.0", "project_id": project_id,
            "pipeline_type": "documentary-montage", "stage": stage,
            "status": "awaiting_human", "timestamp": datetime.now(timezone.utc).isoformat(),
            "human_approved": False, "artifacts": {name: artifact}}
            for stage, name, artifact in (("assets", "asset_manifest", manifest), ("edit", "edit_decisions", edit))]
        packet = (manifest, edit, *checkpoints)
    else:
        raise BlueprintError("OpenMontage preparation needs exactly one project, Windows choices or local_idea_choices_json input")
    if documents is not None and reference_binding is None:
        reference_binding = _openmontage_reference_binding(documents, workspace)
    if not inventory_options and packet[1].get("metadata", {}).get("local_index_binding") is not None:
        inventory_options = {"local_pointer_path": workspace / "semantic_databases/local-semantic-active.json"}
    reference_options = {"reference_binding": reference_binding} if reference_binding is not None else {}
    plan = build_assembly_plan(*packet,
        workspace / "semantic_databases/native-video-retrieval-v2-active.json",
        semantic_policy=policy, **reference_options, **inventory_options)
    from scripts.production_model import environment_binding, environment_picture_setting
    return _store_openmontage_plan(workspace, packet, plan, documents, production_model=environment_binding(),
                                  picture_model=environment_picture_setting())


def _openmontage_finishing_intent(documents: dict | None, shot_count: int) -> dict | None:
    metadata = (documents or {}).get("brief", {}).get("metadata", {})
    if not isinstance(metadata, dict) or "montage_finishing" not in metadata:
        return None
    value = metadata["montage_finishing"]
    required = {"film_type", "evidence_cuts", "creative_direction", "delivery"}
    if type(value) is not dict or not required <= set(value) <= required | {"style_card", "timeline_frame_rate", "export_format", "music_mode", "music_mood"}:
        raise BlueprintError("制作简报的片型、依据、风格与交付格式字段不完整。")
    film_type, direction = value["film_type"], value["creative_direction"]
    if any(not isinstance(text, str) or not 0 < len(text.strip()) <= limit or "\0" in text
           for text, limit in ((film_type, 64), (direction, 600))):
        raise BlueprintError("片型或风格说明为空、过长或包含无效字符。")
    cuts = value["evidence_cuts"]
    if (type(cuts) is not list or len(cuts) > shot_count
            or any(type(index) is not int or not 1 <= index <= shot_count for index in cuts)
            or len(set(cuts)) != len(cuts)):
        raise BlueprintError("片型依据必须指向当前制作计划中不重复的镜头。")
    delivery = value["delivery"]
    if delivery not in ("sdr", "dolby_vision"):
        raise BlueprintError("制作简报的交付格式必须为 sdr 或 dolby_vision。")
    intent = {"film_type": film_type.strip(), "evidence_cuts": list(cuts),
              "creative_direction": direction.strip(), "delivery": delivery}
    if "music_mode" in value:
        if value["music_mode"] not in ("local", "online"):
            raise BlueprintError("配乐方式必须是本地自动配乐或自动找音乐。")
        intent["music_mode"] = value["music_mode"]
        mood = value.get("music_mood", "cinematic ambient")
        if mood not in ("cinematic ambient", "gentle piano", "warm acoustic", "upbeat indie", "energetic electronic", "documentary ambient"):
            raise BlueprintError("配乐关键词必须从通用曲风选项中选择。")
        intent["music_mood"] = mood
    elif "music_mood" in value:
        raise BlueprintError("配乐关键词需要已选择的配乐方式。")
    if "timeline_frame_rate" in value:
        from scripts.direct_v2_resolve import PRODUCTION_FRAME_RATES
        rate = value["timeline_frame_rate"]
        if not isinstance(rate, str) or rate not in PRODUCTION_FRAME_RATES:
            raise BlueprintError("时间线帧率必须从开始制作时提供的选项中选择。")
        intent["timeline_frame_rate"] = rate
    if "export_format" in value:
        codec = value["export_format"]
        choices = ("hevc", "prores") if delivery == "dolby_vision" else ("hevc", "h264")
        if codec not in choices:
            raise BlueprintError("所选编码与当前交付格式不匹配。")
        intent["export_format"] = codec
    if "style_card" in value:
        card = value["style_card"]
        fields = {"palette", "white_balance", "contrast_density", "black_point", "highlight_behavior",
                  "saturation", "skin_handling", "texture"}
        if (type(card) is not dict or set(card) != fields
                or any(not isinstance(item, str) or not 0 < len(item.strip()) <= 240 or "\0" in item
                       for item in card.values())):
            raise BlueprintError("风格卡需要完整描述色彩、明暗、肤色和纹理目标。")
        intent["style_card"] = {**{key: item.strip() for key, item in card.items()},
            "reference_source": direction.strip(),
            "hdr_constraints": ("仅在已核验的 HDR 副本上执行，保留高光并逐镜核验，禁用 SDR LUT。"
                                if delivery == "dolby_vision" else "按已核验的 SDR 输出和输入转换执行。")}
    return intent


def _openmontage_finishing_evidence(plan: dict, intent: dict) -> dict:
    clips = []
    seen_summaries = set()
    for index in intent["evidence_cuts"]:
        shot = plan["shots"][index - 1]
        semantic = shot.get("semantic_selection")
        if not isinstance(semantic, dict):
            continue
        if semantic.get("source") == "local_verified":
            summary = semantic.get("summary")
        elif semantic.get("status") in ("accepted_qwen4b", "accepted_existing_qwen4b_unavailable"):
            report = semantic.get("report")
            summary = report.get("summary") if isinstance(report, dict) else None
        else:
            continue
        if not isinstance(summary, str) or not summary.strip() or "\0" in summary:
            continue
        if semantic.get("source") == "local_verified":
            # The local catalog joins per-frame observations using this delimiter.
            if summary.endswith(" has local visual observations.") or summary.startswith("technical inventory for "):
                continue
            summary = " / ".join(dict.fromkeys(part.strip() for part in summary.split(" / ") if part.strip()))
        normalized = " ".join(summary.casefold().split())
        if not normalized or normalized in seen_summaries:
            continue
        seen_summaries.add(normalized)
        clips.append({"cut_index": index, "summary": summary.strip()[:360],
                      "source_in_seconds": shot["source_in_seconds"],
                      "source_out_seconds": shot["source_out_seconds"]})
    return {"clips": clips, "requested_cut_count": len(intent["evidence_cuts"])}


def _store_openmontage_plan(workspace: Path, packet: tuple, plan: dict, documents: dict | None,
                           recovery: dict | None = None, *, production_model: dict | None = None,
                           picture_model: dict | None = None) -> dict:
    from scripts.resolve_task_backend import deployment_backend, bind_new_job
    from scripts.openmontage_resolve import plan_sha256
    from scripts.resolve_task_backend import OFFICIAL
    backend = deployment_backend(workspace)
    if "resolve_backend" in plan and plan["resolve_backend"] != backend:
        raise BlueprintError("new task backend differs from deployment policy")
    # Missing marker is the immutable legacy plan version. Keep its existing
    # reconstruction/hash contract until the official production deployment.
    # Only the explicit official route introduces a new hashed marker and pin.
    plan = dict(plan)
    finishing = _openmontage_finishing_intent(documents, len(plan["shots"]))
    if finishing is not None and finishing["delivery"] == "dolby_vision" and backend != OFFICIAL:
        raise BlueprintError("Dolby Vision 任务需要官方 Resolve 制作入口。")
    if (production_model is not None or picture_model is not None) and backend != OFFICIAL:
        raise BlueprintError("自选制作模型需要官方 Resolve 制作入口。")
    if production_model is not None:
        plan["production_model"] = production_model
    if picture_model is not None:
        plan["picture_model"] = picture_model
    if backend == OFFICIAL:
        if finishing is not None:
            plan["finishing_intent"] = finishing
            plan["finishing_evidence"] = _openmontage_finishing_evidence(plan, finishing)
        plan["resolve_backend"] = backend
        plan["plan_sha256"] = plan_sha256(plan)
    output = workspace / "work" / ("openmontage-app-" + uuid.uuid4().hex)
    output.mkdir(parents=True)
    # Preserve the exact upstream packet without inventing checkpoint approvals.
    for name, artifact in zip(("asset_manifest.json", "edit_decisions.json",
                               "checkpoints/assets.json", "checkpoints/edit.json"), packet):
        write_candidate_json(output / name, artifact)
    write_candidate_json(output / "assembly-plan.json", plan)
    if backend == OFFICIAL:
        bind_new_job(workspace, str(output / "assembly-plan.json"), plan["plan_sha256"])
    if documents is not None:
        for name in ("brief", "scene_plan"):
            write_candidate_json(output / (name + ".json"), documents[name])
    if recovery is not None:
        write_candidate_json(output / "history-recovery.json", {**recovery, "plan_path": str(output / "assembly-plan.json"),
                                                              "plan_sha256": plan["plan_sha256"]})
    result = {"status": "assembly_plan_ready", "plan_path": str(output / "assembly-plan.json"),
            "resolve_backend": backend,
            "plan_sha256": plan["plan_sha256"], "shot_count": len(plan["shots"]),
            "duration_seconds": plan["duration_seconds"], "shots": plan["shots"],
            "semantic_policy": plan.get("semantic_policy"), "semantic_confirmation_required": plan.get("semantic_confirmation_required", True),
            "human_confirmation_required": True, "editing_authorized": False,
            "deferred_components": plan["deferred_components"]}
    if "finishing_intent" in plan:
        result["finishing_intent"] = plan["finishing_intent"]
        result["finishing_evidence"] = plan["finishing_evidence"]
    if "production_model" in plan:
        result["production_model"] = plan["production_model"]
    if "picture_model" in plan:
        result["picture_model"] = plan["picture_model"]
    return result


def _recover_openmontage_history(params: dict[str, Any], workspace: Path, *, native: bool = False) -> dict:
    if set(params) != {"workspace_root", "job_id", "revision"}:
        raise BlueprintError("history recovery accepts only job_id and the exact archive revision")
    if native:
        from scripts.resolve_task_backend import deployment_backend, OFFICIAL
        if deployment_backend(workspace) == OFFICIAL:
            raise BlueprintError("原生历史恢复尚未迁移到 Resolve 直连；未创建任务，也不会回退旧连接。")
    from scripts.montage_history import recovery_packet
    from scripts.openmontage_resolve import build_assembly_plan
    from scripts.semantic_acceptance import load_semantic_policy
    packet, documents, binding, provenance = recovery_packet(workspace, params["job_id"], params["revision"])
    plan = build_assembly_plan(*packet, workspace / "semantic_databases/native-video-retrieval-v2-active.json",
                              semantic_policy=load_semantic_policy(workspace), reference_binding=binding,
                              **({"local_pointer_path": workspace / "semantic_databases/local-semantic-active.json"}
                                 if packet[1].get("metadata", {}).get("local_index_binding") is not None else {}))
    result = _store_openmontage_plan(workspace, packet, plan, documents, provenance)
    if native:
        from scripts.openmontage_native_history import prepare_native_recovery
        job = Path(result["plan_path"]).parent
        # Persist the requested route before preparation. A preparation failure
        # must not turn full native recovery into ordinary hard-cut assembly.
        intent = {"job_id": job.name, "plan_sha256": result["plan_sha256"],
            "status": "native_recovery_preparing", "history_job_id": params["job_id"],
            "approvals_transferred": False}
        write_candidate_json(job / "native-recovery-intent.json", intent)
        try:
            prepared = prepare_native_recovery(workspace, result["plan_path"], result["plan_sha256"])
        except Exception as error:
            write_candidate_json(job / "native-recovery-intent.json", {**intent,
                "status": "native_recovery_preparation_failed", "failure_message": _exception_message(error)})
            raise
        result.update(native_recovery_status=prepared["status"],
            native_recovery_receipt_path=prepared["receipt_path"],
            native_recovery_preparation_sha256=prepared["preparation_sha256"])
    return result


def _execute_openmontage_native_recovery(params: dict[str, Any], workspace: Path) -> dict:
    if set(params) != {"workspace_root", "plan_path", "plan_sha256", "preparation_path", "preparation_sha256"}:
        raise BlueprintError("native recovery accepts only the exact plan and preparation binding")
    from scripts.openmontage_native_history import run_native_recovery
    with ThreadPoolExecutor(max_workers=1) as worker:
        return worker.submit(lambda: asyncio.run(run_native_recovery(workspace,
            params["plan_path"], params["plan_sha256"], params["preparation_path"], params["preparation_sha256"]))).result()


def _execute_openmontage_edit_command(params: dict[str, Any], workspace: Path) -> dict[str, Any]:
    async def execute():
        from scripts.resolve_production_backend import execute_official_business
        from scripts.resolve_task_backend import TaskBackendError, task_backend, OFFICIAL, _has_backend_marker
        official_task = False
        try:
            if _has_backend_marker(params['plan_path']):
                official_task = task_backend(workspace, params['plan_path'], params['plan_sha256'])['backend'] == OFFICIAL
        except TaskBackendError as exc:
            raise BlueprintError("OpenMontage approved plan or backend rejected: " + str(exc)) from exc
        if official_task:
            output = Path(params['plan_path']).parent
            attempt = output/'execution-attempt.json'
            from scripts.resolve_task_backend import _task_lock
            with _task_lock(output):
                if os.path.lexists(attempt) or os.path.lexists(output/'resolve-receipt.json'):
                    raise BlueprintError('OpenMontage job was already executed or attempted; inspect it before preparing a new job')
                # Native preparation owns its durable intent/session before any
                # dispatch. Do not create the legacy start record before its
                # fresh-plan gate; record the business outcome after it returns.
                try:
                    official = await execute_official_business(workspace, 'assemble', {
                        'plan_path':params['plan_path'], 'plan_sha256':params['plan_sha256']})
                    if official is None:
                        raise BlueprintError('official execution returned no result; no fallback is allowed')
                except Exception as exc:
                    write_candidate_json(attempt, {'status':'execution_failed_requires_inspection',
                        'plan_sha256':params['plan_sha256'], 'failure_message':_exception_message(exc)})
                    raise
                write_candidate_json(attempt, {'status':'execution_returned', 'plan_sha256':params['plan_sha256']})
                return official
        from scripts.resolve_internal_transport import maybe_execute_internal_business
        from scripts.resolve_task_backend import TaskBackendError
        try:
            internal = await maybe_execute_internal_business(workspace, "assemble", {
                "plan_path": params["plan_path"], "plan_sha256": params["plan_sha256"]})
        except TaskBackendError as exc:
            raise BlueprintError("OpenMontage approved plan or backend rejected: " + str(exc)) from exc
        if internal is not None:
            return internal
        return await _execute_openmontage_edit_async(params, workspace)
    if set(params) != {"workspace_root", "plan_path", "plan_sha256"}:
        raise BlueprintError("OpenMontage execution needs plan_path and plan_sha256")
    with ThreadPoolExecutor(max_workers=1) as worker:
        return worker.submit(lambda: asyncio.run(execute())).result()


async def _execute_openmontage_edit_async(params: dict[str, Any], workspace: Path) -> dict[str, Any]:
    from scripts.openmontage_resolve import execute_assembly_plan, plan_sha256
    from scripts.semantic_acceptance import load_semantic_policy
    if set(params) != {"workspace_root", "plan_path", "plan_sha256"}:
        raise BlueprintError("OpenMontage execution needs plan_path and plan_sha256")
    plan_path, plan = _safe_json_file(params["plan_path"], workspace, "OpenMontage assembly plan")
    output = plan_path.parent
    if (plan_path.name != "assembly-plan.json" or not output.name.startswith("openmontage-app-")
            or output.parent != (workspace / "work").resolve()):
        raise BlueprintError("OpenMontage plan must be in a generated workspace job")
    if any((output / name).exists() or (output / name).is_symlink() for name in (
            "native-recovery-intent.json", "native-recovery-current.json")):
        raise BlueprintError("这是原生项目恢复任务，不能改走基础硬切组装；请检查恢复准备与执行记录")
    packet = _openmontage_packet(output, workspace)
    if params["plan_sha256"] != plan.get("plan_sha256") or plan_sha256(plan) != params["plan_sha256"]:
        raise BlueprintError("OpenMontage approved plan changed")
    reference_options = {}
    if "finishing_intent" in plan or "finishing_evidence" in plan:
        reference_options["finishing_brief"] = _safe_json_file(str(output / "brief.json"), workspace, "OpenMontage brief")[1]
    if plan.get("reference_style_binding") is not None:
        brief = _safe_json_file(str(output / "brief.json"), workspace, "OpenMontage brief")[1]
        scenes = _safe_json_file(str(output / "scene_plan.json"), workspace, "OpenMontage scene plan")[1]
        binding = _openmontage_reference_binding({"brief": brief, "scene_plan": scenes,
            "asset_manifest": packet[0], "edit_decisions": packet[1]}, workspace)
        if binding != plan["reference_style_binding"]:
            raise BlueprintError("OpenMontage reference binding changed before execution")
        reference_options["reference_binding"] = binding
    attempt_path = output / "execution-attempt.json"
    if attempt_path.exists() or (output / "resolve-receipt.json").exists():
        raise BlueprintError("OpenMontage job was already executed or attempted; inspect it before preparing a new job")
    async def run_resolve() -> dict[str, Any]:
        return await execute_assembly_plan(
            plan, approved_plan_sha256=params["plan_sha256"],
            asset_manifest=packet[0], edit_decisions=packet[1],
            assets_checkpoint=packet[2], edit_checkpoint=packet[3],
            pointer_path=workspace / "semantic_databases/native-video-retrieval-v2-active.json",
            config_path=workspace / ".claude/montage-mcp.json",
            project_name="_mcp_OpenMontage_" + output.name.removeprefix("openmontage-app-")[:16],
            output_root=output, semantic_policy=load_semantic_policy(workspace), **reference_options)
    write_candidate_json(attempt_path, {"status": "execution_started", "plan_sha256": params["plan_sha256"]})
    try:
        receipt = await run_resolve()
    except Exception as exc:
        # Keep the cause with this attempted job. A failure can follow partial
        # Resolve mutations, so recording it never makes the plan retryable.
        write_candidate_json(attempt_path, {"status": "execution_failed_requires_inspection",
            "plan_sha256": params["plan_sha256"], "failure_message": _exception_message(exc)})
        raise
    write_candidate_json(attempt_path, {"status": "execution_returned", "plan_sha256": params["plan_sha256"]})
    return {"status": receipt["status"], "project": receipt["project"],
            "working_timeline": receipt["working_timeline"],
            "shot_count": len(receipt["timeline_items"]),
            "project_export": receipt["project_export"],
            "receipt_path": str(output / "resolve-receipt.json"),
            "semantic_confirmation_required": receipt["semantic_confirmation_required"],
            "human_confirmation_required": True, "editing_authorized": False}


def _pending_official_job_readback(workspace,output,plan,job):
    """Display only recovery eligibility while ordinary evidence is blocked."""
    from scripts.resolve_internal_instance import native_write_pending
    claimed=os.path.lexists(output/'music-native-attempt.json')
    intent_path=output/'music-reconciliation-intent.json'
    pending=claimed and not os.path.lexists(output/'music-apply-attempt.json')
    if os.path.lexists(intent_path):
        pending=True
        try:
            _,intent=_safe_json_file(str(intent_path),workspace,'music recovery intent')
            archive=Path(intent.get('journal_directory',''))
            sealed=(archive.parent==output and archive.name.startswith('native-official-music-reconciliation-')
                and (archive/'publication-seal.json').is_file() and not (archive/'publication-seal.json').is_symlink())
            pending=not sealed
        except (ValueError,OSError,KeyError,TypeError):pass
    if not native_write_pending(workspace) and not pending:return False
    receipt_path=output/'resolve-receipt.json'
    if not receipt_path.is_file():return False
    _,receipt=_safe_json_file(str(receipt_path),workspace,'pending official task receipt')
    job.update(status=receipt.get('status','partial_execution_requires_inspection'),
        project_name=receipt.get('project',{}).get('name'),project_id=receipt.get('project',{}).get('id'),
        timeline_name=receipt.get('working_timeline',{}).get('name'),
        working_timeline_id=receipt.get('working_timeline',{}).get('id'),
        official_color_delivery=False,official_recovered_delivery=False,
        picture_check_status='pending',picture_frames=[],picture_preview=None,
        is_source_color_variant=bool(receipt.get('source_color_variant')),
        music_apply_status=None,music_reconciliation_state=None)
    if plan.get('finishing_intent',{}).get('delivery')=='dolby_vision':
        from scripts.resolve_hdr_pq_review_backend import pq_pending_advice
        job.update(pq_pending_advice(workspace,output,plan['plan_sha256']))
    from scripts.resolve_color_recovery_publication import interrupted_color_advice
    color = interrupted_color_advice(workspace,output/'assembly-plan.json',plan['plan_sha256'])
    if color is not None:
        job.update(color)
        return True
    variant = receipt.get('source_color_variant', {})
    if (isinstance(variant, dict) and variant.get('technical_baseline') is True
            and isinstance(variant.get('operation_receipt_path'), str)
            and receipt.get('openmontage_plan_sha256') == plan['plan_sha256']):
        from scripts.openmontage_color_balance import color_balance_state
        balance = color_balance_state(output.resolve(), plan['plan_sha256'])
        if balance.get('color_balance_execution_status') in {'balance_gain_ready_to_resume', 'balance_save_ready_to_resume'}:
            job.update(balance, technical_baseline_receipt_path=variant['operation_receipt_path'])
            return True
        from scripts.openmontage_creative_finishing import creative_finishing_state
        creative=creative_finishing_state(output.resolve(),plan['plan_sha256'],balance)
        if creative.get('creative_finishing_status')=='creative_apply_ready_to_resume':
            job.update(balance,**creative,technical_baseline_receipt_path=variant['operation_receipt_path'])
            return True
    from scripts.resolve_completed_delivery import recovery_advice
    completed = recovery_advice(workspace, output / 'assembly-plan.json', plan['plan_sha256'])
    if completed is not None:
        job.update(completed)
        return True
    if pending:
        from scripts.resolve_music_reconciliation_publication import reconciliation_advice
        job.update(reconciliation_advice(output.resolve(),plan['plan_sha256']))
    return True


def _list_openmontage_jobs(params: dict[str, Any], workspace: Path) -> dict[str, Any]:
    selection = params.get("selected_job_id")
    if (set(params) not in ({"workspace_root"}, {"workspace_root", "selected_job_id"})
            or "selected_job_id" in params and (
                not isinstance(selection, str) or selection != "latest"
                and not re.fullmatch(r"openmontage-app-[0-9a-f]{32}", selection))):
        raise BlueprintError("OpenMontage listing requires workspace_root and an optional selected job ID")
    from scripts.resolve_color_child_binding import canonical_color_file_read
    with canonical_color_file_read(workspace):
        return _read_openmontage_jobs(workspace, selection)


def _openmontage_listing_plans(workspace: Path):
    from scripts.openmontage_resolve import plan_sha256
    from scripts.resolve_task_backend import creative_publication_incomplete
    for output in sorted((workspace / "work").glob("openmontage-app-*"), key=lambda path: path.name):
        if not output.is_dir() or output.is_symlink():
            continue
        if creative_publication_incomplete(output):
            continue
        if os.path.lexists(output/'capture-continuation-pending.json') and not os.path.lexists(output/'capture-continuation-publication.json'):
            continue
        plan_path = output / "assembly-plan.json"
        if os.path.lexists(output/'recovery-publication-pending.json') and not os.path.lexists(output/'recovery-publication.json'):
            continue
        if not plan_path.is_file():
            continue
        _, plan = _safe_json_file(str(plan_path), workspace, "OpenMontage plan")
        if (plan.get("format") != "openmontage-resolve-assembly-1"
                or plan_sha256(plan) != plan.get("plan_sha256")):
            raise BlueprintError("OpenMontage prepared plan changed: " + output.name)
        yield output, plan_path, plan


def _read_openmontage_jobs(workspace: Path, selection: str | None) -> dict[str, Any]:
    """Validate full task evidence on demand; other entries carry plan metadata only."""
    from scripts.resolve_internal_instance import native_write_pending
    plans = _openmontage_listing_plans(workspace)
    selected_digest = None
    if selection is not None:
        plans = sorted(plans, key=lambda row: (row[1].stat().st_mtime_ns, row[0].name))
        chosen = next((row for row in plans if row[0].name == selection), plans[-1] if plans else None)
        selected_digest = chosen[2]["plan_sha256"] if chosen else None
    jobs = []
    for output, plan_path, plan in plans:
        needs_details = selection is None or plan["plan_sha256"] == selected_digest
        recovery_marked = needs_details and any(os.path.lexists(output/name) for name in
            ('recovery-publication.json','source-color-recovery.json','recovery-publication-pending.json'))
        if recovery_marked:
            from scripts.openmontage_preview import load_job
            load_job(workspace, str(plan_path), plan['plan_sha256'])
        job = {"job_id": output.name, "plan_path": str(plan_path),
            "plan_sha256": plan["plan_sha256"], "status": "assembly_plan_ready",
            "shot_count": len(plan["shots"]), "duration_seconds": plan["duration_seconds"],
            "deferred_components": plan["deferred_components"],
            "semantic_confirmation_required": plan.get("semantic_confirmation_required", True),
            "reference_style_available": bool(plan.get("reference_style_binding")),
            "project_name": None, "timeline_name": None, "project_export": None}
        if not needs_details:
            job["status"] = "history_metadata_only"
            jobs.append(job)
            continue
        if "finishing_intent" in plan:
            job["finishing_intent"] = plan["finishing_intent"]
            if "finishing_evidence" in plan:
                job["finishing_evidence"] = plan["finishing_evidence"]
        if "production_model" in plan:
            from scripts.production_model import plan_binding
            job["production_model"] = plan_binding(plan)
        if "picture_model" in plan:
            from scripts.production_model import picture_plan_setting
            job["picture_model"] = picture_plan_setting(plan)
        from scripts.resolve_task_backend import task_backend, LEGACY, OFFICIAL, PIN
        # Legacy shape/hash was already verified above. Its missing marker
        # fixes the legacy route without an additional provider-policy read.
        job["resolve_backend"] = (task_backend(workspace, str(plan_path), plan["plan_sha256"])["backend"]
            if "resolve_backend" in plan or os.path.lexists(output / PIN) else LEGACY)
        if job['resolve_backend']==OFFICIAL and _pending_official_job_readback(workspace,output,plan,job):
            jobs.append(job)
            continue
        from scripts.openmontage_rhythm import rhythm_state
        job.update(rhythm_state(output.resolve(), plan["plan_sha256"]))
        from scripts.openmontage_source_color_job import inspection_state, inspection_target
        job.update(inspection_state(output.resolve(), plan["plan_sha256"], target_pipeline=inspection_target(plan)))
        from scripts.openmontage_source_color_preparation import preparation_state
        job.update(preparation_state(output.resolve(), plan["plan_sha256"]))
        from scripts.openmontage_source_color_execution import execution_state as source_color_execution_state
        job.update(source_color_execution_state(output.resolve(), plan["plan_sha256"]))
        if job['resolve_backend'] == OFFICIAL and job['source_color_execution_status'] == 'failed_requires_inspection':
            from scripts.resolve_applied_color_continuation import applied_color_advice
            from scripts.resolve_original_color_checkpoint import resumable_original_color_archive
            if resumable_original_color_archive(output.resolve(), plan['plan_sha256']) is not None:
                job['source_color_resume_phase'] = 'originals_verified_pending_duplication'
            elif applied_color_advice(output.resolve(), plan['plan_sha256']):
                job['source_color_resume_phase'] = 'grades_verified_pending_picture'
        from scripts.openmontage_native_history import recovery_state
        job.update(recovery_state(output.resolve(), plan["plan_sha256"]))
        intent_path = output / "native-recovery-intent.json"
        if intent_path.exists() and job["native_recovery_status"] is None:
            _, intent = _safe_json_file(str(intent_path), workspace, "native recovery intent")
            if intent["job_id"] != output.name or intent["plan_sha256"] != plan["plan_sha256"]:
                raise BlueprintError("native recovery intent does not belong to this plan")
            job.update(status=intent["status"], native_recovery_status=intent["status"],
                execution_record_path=str(intent_path), execution_failure_message=intent.get("failure_message"))
        verified_final_receipts = []
        receipt_path = output / "resolve-receipt.json"
        speed_operation_path = output / "retime-job-operation.json"
        if speed_operation_path.is_file():
            _, speed_operation = _safe_json_file(str(speed_operation_path), workspace, "speed job operation")
            if (speed_operation["retime_job_id"] != output.name
                    or speed_operation["plan_sha256"] != plan["plan_sha256"]):
                raise BlueprintError("speed job operation belongs to another child or plan")
            if speed_operation["status"] == "failed_requires_inspection":
                job.update(status="execution_failed_requires_inspection", execution_record_path=str(speed_operation_path),
                    execution_failure_message=speed_operation.get("error"))
                jobs.append(job)
                continue
        attempt_path = output / "execution-attempt.json"
        attempt = None
        if attempt_path.is_file():
            _, attempt = _safe_json_file(str(attempt_path), workspace, "OpenMontage execution attempt")
            job["status"] = attempt["status"]
        if receipt_path.is_file():
            _, receipt = _safe_json_file(str(receipt_path), workspace, "OpenMontage receipt")
            if receipt.get("openmontage_plan_sha256") != plan["plan_sha256"]:
                # A partial Resolve operation is visible but never executable again.
                job["status"] = "partial_execution_requires_inspection"
            else:
                job.update(status=receipt["status"], project_name=receipt["project"]["name"],
                           timeline_name=receipt["working_timeline"]["name"],
                           project_id=receipt["project"]["id"],
                           working_timeline_id=receipt["working_timeline"]["id"])
                if receipt.get("effects_variant"):
                    from scripts.openmontage_preview import load_job
                    from scripts.openmontage_retime_effects import review_frame_counts
                    load_job(workspace, str(plan_path), plan["plan_sha256"])
                    job.update(is_effects_variant=True,
                        effects_parent_job_id=receipt["effects_variant"]["parent_job_id"],
                        effects_count=len(receipt["effects_variant"]["effects"]),
                        effects_frame_count=review_frame_counts(receipt)[0])
                if receipt.get("retime_variant"):
                    from scripts.openmontage_preview import load_job
                    from scripts.openmontage_retime_effects import review_frame_counts
                    load_job(workspace, str(plan_path), plan["plan_sha256"])
                    job.update(is_retime_variant=True,
                        retime_style_applied=bool(receipt.get('style_variant') and
                            receipt['retime_variant'].get('reference_style_baseline', {}).get('status') ==
                            'native_reference_grade_transition_verified'),
                        retime_parent_job_id=receipt["retime_variant"]["parent_job_id"],
                        retime_count=len(receipt["retime_variant"]["curves"]),
                        retime_frame_count=review_frame_counts(receipt)[1])
                technical_variant = receipt.get('source_color_variant')
                job['official_color_delivery'] = False
                if job['resolve_backend']==OFFICIAL and 'source_color_variant' in receipt:
                    from scripts.openmontage_preview import load_job
                    from scripts.resolve_color_lineage import bind_color_lineage
                    color_job,color_plan,color_receipt=load_job(workspace,str(plan_path),plan['plan_sha256'])
                    bind_color_lineage(workspace,color_job,color_plan,plan['plan_sha256'],color_receipt)
                    job['official_color_delivery']=True
                    if technical_variant.get('technical_baseline') is True:
                        job['technical_baseline_receipt_path'] = technical_variant['operation_receipt_path']
                        from scripts.openmontage_color_balance import color_balance_state
                        from scripts.openmontage_creative_finishing import creative_finishing_state
                        balance = color_balance_state(output.resolve(),plan['plan_sha256'])
                        job.update(balance)
                        job.update(creative_finishing_state(output.resolve(),plan['plan_sha256'],balance))
                job['official_recovered_delivery'] = (job['resolve_backend'] == OFFICIAL
                    and isinstance(technical_variant, dict) and technical_variant.get('publication_kind') == 'checkpoint_recovery')
                if recovery_marked or job['official_recovered_delivery']:
                    from scripts.openmontage_preview import load_job
                    if not recovery_marked:
                        load_job(workspace, str(plan_path), plan['plan_sha256'])
                    job.update(source_color_recovery_status='checkpoint_bound_pending_fresh_picture_review',
                        source_color_recovery_origin_job_id=technical_variant['failed_child_job_id'])
                    _,recovery = _safe_json_file(str(output/'source-color-recovery.json'),workspace,'color recovery receipt')
                    checkpoint_dir = Path(recovery.get('origin',{}).get('export_directory',''))
                    if checkpoint_dir.parent.name == 'interrupted-version-cut-continuation':
                        job['source_color_resume_parent_id'] = recovery['parent_job_id']
                    from scripts.resolve_capture_continuation import continuation_advice
                    job.update(continuation_advice(output))
                export = receipt.get("project_export")
                if export:
                    exported = Path(export)
                    if exported.parent != output or not exported.is_file() or exported.is_symlink():
                        raise BlueprintError("OpenMontage DRP receipt does not name an existing job export")
                    job["project_export"] = export
                from scripts.openmontage_preview import final_state, preview_state
                if plan.get('finishing_intent',{}).get('delivery')=='dolby_vision':
                    from scripts.openmontage_hdr_technical import hdr_technical_state
                    from scripts.resolve_hdr_managed_work import hdr_managed_stage
                    job.update(hdr_managed_stage(output.resolve(),plan,receipt,plan['plan_sha256']))
                    hdr_state=hdr_technical_state(output.resolve(),plan,receipt,plan['plan_sha256'])
                    job.update(hdr_state)
                    if hdr_state.get('hdr_technical_receipt_path'):
                        from scripts.resolve_hdr_technical_backend import hdr_native_state
                        native_hdr=hdr_native_state(output.resolve(),Path(hdr_state['hdr_technical_receipt_path']),
                                                    plan['plan_sha256'])
                        job.update(native_hdr)
                        if native_hdr.get('hdr_native_status')=='hdr_cst_native_roundtrip_pending_pq_render':
                            from scripts.resolve_hdr_pq_review_backend import pq_review_state
                            job.update(pq_review_state(output.resolve(),plan['plan_sha256']))
                job.update(preview_state(output.resolve(), receipt, plan["plan_sha256"]))
                from scripts.openmontage_picture_ai import ai_state
                job.update(ai_state(output.resolve(), plan["plan_sha256"]))
                job.update(final_state(output.resolve(), plan["plan_sha256"], _verified_receipt_sink=verified_final_receipts))
                from scripts.openmontage_compact_export import compact_export_state
                job.update(compact_export_state(output.resolve(), plan["plan_sha256"]))
                from scripts.openmontage_audio import applied_music_state, music_state
                job.update(music_state(output.resolve(), plan["plan_sha256"]))
                job.update(applied_music_state(output.resolve(), plan["plan_sha256"]))
                from scripts.openmontage_effects import effects_state
                job.update(effects_state(output.resolve(), plan["plan_sha256"]))
                from scripts.openmontage_retime_job import retime_state
                job.update(retime_state(output.resolve(), plan["plan_sha256"]))
                from scripts.openmontage_style import style_state, execution_state, comparison_state, rejected_style
                job.update(style_state(output.resolve(), plan["plan_sha256"]))
                job.update(execution_state(output.resolve(), plan["plan_sha256"]))
                job.update(comparison_state(output.resolve(), receipt, plan["plan_sha256"]))
                job["is_style_variant"] = bool(receipt.get("style_variant"))
                job["is_source_color_variant"] = bool(receipt.get("source_color_variant"))
                job["revision_parent_job_id"] = receipt.get("revision_parent", {}).get("job_id")
                if job["is_style_variant"]:
                    job["style_framing_policy"] = receipt["style_variant"].get("framing_policy", "follow_reference")
                    job["style_layout_count"] = len(receipt["style_variant"].get("layout_readback", []))
                    job["style_layout_status"] = "readback_verified_pending_picture_review" if job["style_layout_count"] else "not_required"
                    job["style_texture_policy"] = receipt["style_variant"].get("texture_policy", "none")
                    job["style_texture_count"] = receipt["style_variant"].get("texture_count", 0)
                    job["style_review_status"] = (rejected_style(output.resolve(), plan["plan_sha256"]) or {}).get("status")
        if job["status"] in {"execution_started", "execution_failed_requires_inspection", "partial_execution_requires_inspection"}:
            job["execution_record_path"] = str(receipt_path if receipt_path.is_file() else attempt_path) if receipt_path.is_file() or attempt is not None else None
            failure = (attempt or {}).get("failure_message")
            if job["status"] != "execution_started" and isinstance(failure, str):
                job["execution_failure_message"] = failure
        from scripts.openmontage_rhythm_qc import alignment_state
        alignment_options = {'_skip_final': job.get('final_status') in {'publication_recovery_pending', 'publication_recovery_blocked'}}
        if verified_final_receipts:
            alignment_options['_verified_final'] = verified_final_receipts[0]
        job.update(alignment_state(output.resolve(), plan["plan_sha256"], **alignment_options))
        jobs.append(job)
    color_children = {}
    for job in jobs:
        parent_id = job.get('source_color_resume_parent_id')
        if parent_id and job.get('official_recovered_delivery'):
            color_children.setdefault(parent_id,[]).append(job)
    for job in jobs:
        children = color_children.get(job['job_id'],[])
        if (len(children) == 1 and children[0]['plan_sha256'] == job['plan_sha256']
                and job.get('source_color_execution_status') == 'failed_requires_inspection'):
            job.update(source_color_resume_phase='published',source_color_child_plan_path=children[0]['plan_path'])
    # The App reverses this oldest-first list. UUID order is not chronology;
    # render/check receipts must not move old plans ahead of newly prepared ones.
    jobs.sort(key=lambda job: (Path(job["plan_path"]).stat().st_mtime_ns, job["job_id"]))
    return {"jobs": jobs, "native_write_pending": native_write_pending(workspace)}


def _preview_openmontage_command(params: dict[str, Any], workspace: Path, operation: str) -> dict[str, Any]:
    from scripts.openmontage_preview import run_preview
    if set(params) != {"workspace_root", "plan_path", "plan_sha256"}:
        raise BlueprintError("OpenMontage preview accepts only the exact job plan")
    with ThreadPoolExecutor(max_workers=1) as worker:
        return worker.submit(lambda: asyncio.run(run_preview(
            workspace, params["plan_path"], params["plan_sha256"], operation))).result()


def _execute_direct_v2_edit_command(params: dict[str, Any], workspace: Path) -> dict[str, Any]:
    if set(params) != {"workspace_root", "plan_path", "plan_sha256"}:
        raise BlueprintError("direct edit execution needs exact plan_path and plan_sha256")
    plan_input = Path(params["plan_path"])
    output = plan_input.parent
    if (not plan_input.is_absolute() or plan_input.name != "cut-plan.json"
            or not output.name.startswith(DIRECT_V2_DIR_PREFIX)
            or output.parent.resolve() != (workspace / "work").resolve()):
        raise BlueprintError("direct edit plan must be in a generated workspace job directory")
    plan_path, plan = _safe_json_file(str(plan_input), workspace, "direct edit plan")
    if sha256_file(plan_path) != params["plan_sha256"]:
        raise BlueprintError("direct edit plan changed after approval")
    _, review_record = _safe_json_file(str(output / "reviews.json"), workspace, "direct edit reviews")
    _, sequence = _safe_json_file(str(output / "sequence.json"), workspace, "direct edit sequence")
    if plan != build_cut_plan(review_record["reviews"], selected_ids=sequence["candidate_ids"]):
        raise BlueprintError("direct edit plan differs from reviewed DeepSeek sequence")
    from scripts.direct_v2_resolve import execute_cut, validate_cut_plan
    pointer = workspace / "semantic_databases/native-video-retrieval-v2-active.json"
    validate_cut_plan(plan, pointer)
    project_name = "_mcp_Direct_V2_" + output.name.removeprefix(DIRECT_V2_DIR_PREFIX)[:16]
    def run_resolve() -> dict[str, Any]:
        return asyncio.run(execute_cut(
            plan, pointer_path=pointer,
            config_path=workspace / ".claude/montage-mcp.json",
            project_name=project_name, output_root=output,
        ))

    with ThreadPoolExecutor(max_workers=1) as worker:
        receipt = worker.submit(run_resolve).result()
    return {
        "status": receipt["status"], "project": receipt["project"],
        "working_timeline": receipt["working_timeline"],
        "shot_count": len(receipt["timeline_items"]),
        "project_export": receipt["project_export"],
        "receipt_path": str(output / "resolve-receipt.json"),
        "human_confirmation_required": True,
        "editing_authorized": False,
    }


def _import_candidate_vision_result_command(params: dict[str, Any], workspace: Path) -> dict[str, Any]:
    _candidate_command_params(params, {"result_path"}, "import candidate vision result")
    manifest_path, manifest, plan = _candidate_review_context(params, workspace)
    root = _candidate_review_root(manifest_path, workspace, create=False)
    receipt_path, workspace_receipt = _safe_json_file(
        str(root / CANDIDATE_WORKSPACE_RECEIPT_FILENAME),
        workspace,
        "candidate workspace receipt",
    )
    result_path, _ = _safe_json_file(
        params.get("result_path"), workspace, "candidate vision result"
    )
    expected_result_path = root / CANDIDATE_VISION_RESULT_FILENAME
    if result_path.resolve() != expected_result_path.resolve():
        raise BlueprintError(
            f"candidate vision result must be the fixed {CANDIDATE_VISION_RESULT_FILENAME}"
        )
    try:
        result, validated_receipt = load_candidate_vision_result(result_path, receipt_path)
    except CandidateVisionJobError as exc:
        raise BlueprintError(str(exc)) from exc
    if validated_receipt != workspace_receipt or result["review_plan"] != plan:
        raise BlueprintError("candidate vision result is stale for the current run")
    try:
        bundle = assemble_candidate_review_bundle(
            review_plan=plan,
            workspace_receipt=workspace_receipt,
            vision_plan=result["plan"],
            generator_outputs=result["generator_outputs"],
            reviewer_outputs=result["blind_review_outputs"],
            output_directory=root / "phase17",
            reviewer_model_id=CANDIDATE_REVIEWER_MODEL_ID,
            reviewer_model_revision=CANDIDATE_REVIEWER_MODEL_REVISION,
        )
    except CandidateVisionPlanError as exc:
        raise BlueprintError(str(exc)) from exc
    bundle_path = write_candidate_json(root / CANDIDATE_REVIEW_BUNDLE_FILENAME, bundle)
    updated = attach_phase17_review(manifest, bundle)
    workbench = _phase17_review_workbench(manifest, bundle, updated)
    return {
        "status": "phase17_bundle_preview_ready",
        "review_bundle_path": str(bundle_path),
        "review_workbench": workbench,
        "conflict_count": len(result["conflicts"]),
        "summary": _summary(manifest, manifest_path),
    }


def _phase18a_live_root(manifest_path: Path, workspace: Path, *, create: bool) -> Path:
    root = manifest_path.parent / PHASE18A_LIVE_DIRNAME
    if not _inside(root, workspace) or root.is_symlink():
        raise BlueprintError("Phase 18A live output root is unsafe")
    if create:
        root.mkdir(parents=True, exist_ok=True)
    if not root.is_dir() or root.is_symlink():
        raise BlueprintError("Phase 18A live output root is unavailable")
    return root.resolve()


def _phase18a_post_context(params: dict[str, Any], workspace: Path, *, create: bool):
    loaded_workspace, path, manifest = _load(params)
    if loaded_workspace.resolve() != workspace.resolve():
        raise BlueprintError("Phase 18A live workspace changed")
    _require_production(manifest)
    if manifest["next_action"] != "attach_phase18a_execution_artifacts":
        raise BlueprintError("Phase 18A post-assembly requires the exact execution-artifact boundary")
    root = _phase18a_live_root(path, workspace, create=create)
    return path, manifest, root


def _build_phase18a_picture_capture_command(params: dict[str, Any], workspace: Path) -> dict[str, Any]:
    _candidate_command_params(params, {"assembly_execution"}, "Phase 18A picture capture")
    path, manifest, root = _phase18a_post_context(params, workspace, create=True)
    handoff = build_phase18a_picture_capture_handoff(
        manifest,
        _candidate_execution(params, "assembly_execution"),
        output_root=root,
    )
    return {"handoff": handoff, "summary": _summary(manifest, path)}


def _complete_phase18a_picture_capture_command(params: dict[str, Any], workspace: Path) -> dict[str, Any]:
    _candidate_command_params(
        params, {"assembly_execution", "capture_execution"}, "complete Phase 18A picture capture"
    )
    path, manifest, root = _phase18a_post_context(params, workspace, create=True)
    completed = complete_phase18a_picture_capture(
        manifest,
        _candidate_execution(params, "assembly_execution"),
        _candidate_execution(params, "capture_execution"),
        output_root=root,
    )
    return {**completed, "summary": _summary(manifest, path)}


def _import_phase18a_geometry_result_command(params: dict[str, Any], workspace: Path) -> dict[str, Any]:
    _candidate_command_params(
        params,
        {"assembly_execution", "capture_execution", "result_path"},
        "import Phase 18A geometry result",
    )
    path, manifest, root = _phase18a_post_context(params, workspace, create=False)
    result_path, _ = _safe_json_file(params.get("result_path"), workspace, "Phase 18A geometry result")
    handoff = build_phase18a_picture_repair_handoff(
        manifest,
        _candidate_execution(params, "assembly_execution"),
        _candidate_execution(params, "capture_execution"),
        geometry_result_path=result_path,
        output_root=root,
    )
    return {
        "status": "ready_for_final_picture_repair",
        "handoff": handoff,
        "summary": _summary(manifest, path),
    }


def _complete_phase18a_picture_repairs_command(params: dict[str, Any], workspace: Path) -> dict[str, Any]:
    _candidate_command_params(
        params,
        {"assembly_execution", "capture_execution", "repair_execution", "result_path"},
        "complete Phase 18A picture repairs",
    )
    path, manifest, root = _phase18a_post_context(params, workspace, create=False)
    result_path, _ = _safe_json_file(params.get("result_path"), workspace, "Phase 18A geometry result")
    updated, result_bundle, bundle_path = complete_phase18a_picture_repairs(
        manifest,
        _candidate_execution(params, "assembly_execution"),
        _candidate_execution(params, "capture_execution"),
        _candidate_execution(params, "repair_execution"),
        geometry_result_path=result_path,
        output_root=root,
    )
    saved = save_production_run(path, updated)
    return {
        "status": "executed_verified",
        "result_bundle_path": str(bundle_path),
        "receipt_sha256": result_bundle["receipt"]["resolve_execution_receipt_sha256"],
        "summary": _summary(saved, path),
    }


def _phase18b2_live_root(manifest_path: Path, workspace: Path, *, require: bool) -> Path:
    root = manifest_path.parent / "phase18b2"
    if not _inside(root, workspace) or root.is_symlink():
        raise BlueprintError("Phase18B2 live root is unsafe")
    if require and (not root.is_dir() or root.is_symlink()):
        raise BlueprintError("Phase18B2 live root is unavailable")
    return root.resolve(strict=False)


def _phase18b_directive(
    handoff: dict[str, Any],
    next_action: str,
    *,
    kind: str | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    steps = handoff.get("request_steps")
    if not isinstance(steps, list) or not steps:
        raise BlueprintError("Phase18B handoff has no executable steps")
    resolved_kind = kind or handoff.get("kind")
    resolved_run_id = run_id or handoff.get("run_id")
    if not isinstance(resolved_kind, str) or not resolved_kind or not isinstance(resolved_run_id, str) or not resolved_run_id:
        raise BlueprintError("Phase18B handoff lacks a run/kind identity")
    return {
        "schema_version": 1,
        "kind": resolved_kind,
        "run_id": resolved_run_id,
        "next_action": next_action,
        "steps": copy.deepcopy(steps),
    }


def _attached_artifact(manifest: dict[str, Any], stage_name: str, artifact_kind: str) -> dict[str, Any]:
    stage = manifest.get("stages", {}).get(stage_name)
    if not isinstance(stage, dict):
        raise BlueprintError(f"{stage_name} stage is unavailable")
    matches = [
        row for row in stage.get("artifacts", [])
        if row.get("artifact_kind") == artifact_kind and row.get("state") == "attached"
    ]
    if len(matches) != 1:
        raise BlueprintError(f"{stage_name} requires exactly one attached {artifact_kind}")
    value = _parse_artifact(matches[0], manifest["run_id"])
    if value is None:
        raise BlueprintError(f"{artifact_kind} is not attached")
    return value


def _verified_b2_from_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    stage = manifest.get("stages", {}).get("style_hdr_qc")
    if not isinstance(stage, dict) or stage.get("status") != "verified":
        raise BlueprintError("delivery requires the verified Phase18B2 stage")
    return {
        "style_card": _attached_artifact(manifest, "style_hdr_qc", "style_card"),
        "grade_plan": _attached_artifact(manifest, "style_hdr_qc", "hdr_grade_plan"),
        "grade_request": _attached_artifact(manifest, "style_hdr_qc", "grade_execution_request"),
        "grade_execution": _attached_artifact(manifest, "style_hdr_qc", "grade_execution_receipt"),
        "qc": _attached_artifact(manifest, "style_hdr_qc", "visual_qc_receipt"),
    }


def _phase18b1_live_root(manifest_path: Path, workspace: Path, *, create: bool) -> Path:
    root = manifest_path.parent / PHASE18B1_LIVE_DIRNAME
    if not _inside(root, workspace) or root.is_symlink():
        raise BlueprintError("Phase18B1 live root is unsafe")
    if create:
        root.mkdir(parents=True, exist_ok=True)
    if not root.is_dir() or root.is_symlink():
        raise BlueprintError("Phase18B1 live root is unavailable")
    return root.resolve()


def _phase18b1_boundary(params: dict[str, Any], workspace: Path) -> tuple[Path, dict[str, Any]]:
    loaded_workspace, path, manifest = _load(params)
    if loaded_workspace.resolve() != workspace.resolve():
        raise BlueprintError("Phase18B1 workspace changed")
    _require_production(manifest)
    if manifest.get("next_action") != "attach_phase18b1_artifacts":
        raise BlueprintError("Phase18B1 live work requires the attach_phase18b1_artifacts boundary")
    if manifest.get("stages", {}).get("phase18a", {}).get("status") != "verified":
        raise BlueprintError("Phase18B1 live work requires verified Phase18A")
    return path, manifest


def _build_phase18b1_review_command(params: dict[str, Any], workspace: Path) -> dict[str, Any]:
    _candidate_command_params(params, set(), "build Phase18B1 review")
    path, manifest = _phase18b1_boundary(params, workspace)
    handoff = build_phase18b1_review_handoff(manifest)
    root = _phase18b1_live_root(path, workspace, create=True)
    handoff_path = write_candidate_json(root / "review_handoff.json", handoff)
    return {
        "handoff_path": str(handoff_path),
        "directive": _phase18b_directive(handoff, manifest["next_action"]),
        "summary": _summary(manifest, path),
    }


def _complete_phase18b1_review_command(params: dict[str, Any], workspace: Path) -> dict[str, Any]:
    _candidate_command_params(params, {"handoff_path", "execution_log"}, "complete Phase18B1 review")
    path, manifest = _phase18b1_boundary(params, workspace)
    handoff_path, handoff = _safe_json_file(params.get("handoff_path"), workspace, "handoff_path")
    root = _phase18b1_live_root(path, workspace, create=False)
    if handoff_path.resolve() != (root / "review_handoff.json").resolve():
        raise BlueprintError("handoff_path must be the fixed Phase18B1 review handoff")
    completed = complete_phase18b1_live_workspace(manifest, handoff, _execution_log(params))
    bundle_path = write_candidate_json(root / PHASE18B1_BUNDLE_FILENAME, completed["bundle"])
    _, workbench = validate_and_project_phase18b1(manifest, completed["bundle"])
    if workbench.get("import_ready") is not True:
        raise BlueprintError("Phase18B1 live review did not produce an import-ready bundle")
    return {
        "status": completed["status"],
        "bundle_path": str(bundle_path),
        "workbench": workbench,
        "summary": _summary(manifest, path),
    }


def _phase18b2_boundary(params: dict[str, Any], workspace: Path) -> tuple[Path, dict[str, Any]]:
    _, path, manifest = _load(params)
    _require_production(manifest)
    if manifest.get("next_action") != "await_live_grade_or_visual_qc":
        raise BlueprintError("Phase18B2 live work requires the await_live_grade_or_visual_qc boundary")
    return path, manifest


def _build_phase18b2_prepare_command(params: dict[str, Any], workspace: Path) -> dict[str, Any]:
    _candidate_command_params(params, {"style_name", "reference_words"}, "build Phase18B2 prepare")
    path, manifest = _phase18b2_boundary(params, workspace)
    style_name = params.get("style_name", "restrained documentary")
    reference_words = params.get("reference_words")
    if not isinstance(style_name, str) or not style_name.strip() or (reference_words is not None and not isinstance(reference_words, str)):
        raise BlueprintError("Phase18B2 style name/reference words are invalid")
    handoff = build_phase18b2_prepare_handoff(
        manifest,
        run_root=path.parent.resolve(),
        style_name=style_name,
        reference_words=reference_words,
    )
    root = _phase18b2_live_root(path, workspace, require=True)
    handoff_path = write_candidate_json(root / "prepare_handoff.json", handoff)
    return {
        "handoff_path": str(handoff_path),
        "directive": _phase18b_directive(handoff, manifest["next_action"]),
        "summary": _summary(manifest, path),
    }


def _phase18b2_file(params: dict[str, Any], workspace: Path, key: str, filename: str) -> tuple[Path, dict[str, Any]]:
    path, value = _safe_json_file(params.get(key), workspace, key)
    _, manifest_path, _ = _load(params)
    expected = _phase18b2_live_root(manifest_path, workspace, require=True) / filename
    if path.resolve() != expected.resolve():
        raise BlueprintError(f"{key} must be the fixed Phase18B2 {filename}")
    return path, value


def _execution_log(params: dict[str, Any]) -> dict[str, Any]:
    value = params.get("execution_log")
    if not isinstance(value, dict):
        raise BlueprintError("execution_log must be the App-captured Phase18B log")
    return value


def _complete_phase18b2_prepare_command(params: dict[str, Any], workspace: Path) -> dict[str, Any]:
    _candidate_command_params(params, {"handoff_path", "execution_log"}, "complete Phase18B2 prepare")
    path, manifest = _phase18b2_boundary(params, workspace)
    _, handoff = _phase18b2_file(params, workspace, "handoff_path", "prepare_handoff.json")
    grade_handoff = complete_phase18b2_prepare(manifest, handoff, _execution_log(params))
    root = _phase18b2_live_root(path, workspace, require=True)
    handoff_path = write_candidate_json(root / "grade_handoff.json", grade_handoff)
    return {
        "handoff_path": str(handoff_path),
        "directive": _phase18b_directive(grade_handoff, manifest["next_action"]),
        "summary": _summary(manifest, path),
    }


def _complete_phase18b2_grade_command(params: dict[str, Any], workspace: Path) -> dict[str, Any]:
    _candidate_command_params(params, {"handoff_path", "execution_log"}, "complete Phase18B2 grade")
    path, manifest = _phase18b2_boundary(params, workspace)
    _, handoff = _phase18b2_file(params, workspace, "handoff_path", "grade_handoff.json")
    state = complete_phase18b2_grade_execution(manifest, handoff, _execution_log(params))
    root = _phase18b2_live_root(path, workspace, require=True)
    state_path = write_candidate_json(root / "pending_visual_workspace.json", state)
    return {
        "status": state["status"],
        "workspace_path": str(state_path),
        "job": state["visual_job"],
        "summary": _summary(manifest, path),
    }


def _import_phase18b2_visual_command(params: dict[str, Any], workspace: Path) -> dict[str, Any]:
    _candidate_command_params(params, {"workspace_path", "result_path"}, "import Phase18B2 visual result")
    path, manifest = _phase18b2_boundary(params, workspace)
    _, state = _phase18b2_file(params, workspace, "workspace_path", "pending_visual_workspace.json")
    result_path, result = _safe_json_file(params.get("result_path"), workspace, "result_path")
    expected = _phase18b2_live_root(path, workspace, require=True) / "visual" / PHASE18B2_VISUAL_RESULT_FILENAME
    if result_path.resolve() != expected.resolve():
        raise BlueprintError(f"result_path must be the fixed {PHASE18B2_VISUAL_RESULT_FILENAME}")
    bundle = import_phase18b2_visual_result(manifest, state, result)
    bundle_path = write_candidate_json(_phase18b2_live_root(path, workspace, require=True) / PHASE18B2_BUNDLE_FILENAME, bundle)
    _, workbench = validate_and_project_phase18b2(manifest, bundle)
    if workbench.get("import_ready") is not True:
        raise BlueprintError("verified Phase18B2 visual result did not produce an import-ready bundle")
    return {
        "status": "verified",
        "bundle_path": str(bundle_path),
        "workbench": workbench,
        "summary": _summary(manifest, path),
    }


def _phase18b_delivery_root(manifest_path: Path, workspace: Path, *, create: bool) -> Path:
    root = manifest_path.parent / PHASE18B_DELIVERY_DIRNAME
    if not _inside(root, workspace) or root.is_symlink():
        raise BlueprintError("Phase18B delivery root is unsafe")
    if create:
        root.mkdir(parents=True, exist_ok=True)
    if not root.is_dir() or root.is_symlink():
        raise BlueprintError("Phase18B delivery root is unavailable")
    return root.resolve()


def _phase18b_delivery_boundary(
    params: dict[str, Any], workspace: Path, *, actions: set[str]
) -> tuple[Path, dict[str, Any], dict[str, Any], dict[str, Any]]:
    loaded_workspace, path, manifest = _load(params)
    if loaded_workspace.resolve() != workspace.resolve():
        raise BlueprintError("Phase18B delivery workspace changed")
    _require_production(manifest)
    if manifest.get("next_action") not in actions:
        raise BlueprintError("Phase18B delivery is outside its canonical action boundary")
    context = _phase18a_context(manifest)
    return path, manifest, context, _verified_b2_from_manifest(manifest)


def _delivery_profile_subject(
    path: Path, manifest: dict[str, Any], context: dict[str, Any], workspace: Path
) -> tuple[Path, dict[str, Any]]:
    root = _phase18b_delivery_root(path, workspace, create=True)
    output_root = root / "master-pq"
    output_root.mkdir(parents=True, exist_ok=True)
    prepared = prepare_delivery_live_profile(context, output_root=str(output_root))
    subject_path = write_candidate_json(root / "profile_subject.json", prepared)
    return subject_path, prepared


def _prepare_phase18b_delivery_profile_command(params: dict[str, Any], workspace: Path) -> dict[str, Any]:
    _candidate_command_params(params, set(), "prepare Phase18B delivery profile")
    path, manifest, context, _ = _phase18b_delivery_boundary(
        params, workspace, actions={"attach_delivery_dry_run_artifacts"}
    )
    subject_path, prepared = _delivery_profile_subject(path, manifest, context, workspace)
    return {
        "subject_path": str(subject_path),
        "subject_sha256": prepared["subject_sha256"],
        "profile": prepared["profile"],
        "summary": _summary(manifest, path),
    }


def _build_phase18b_delivery_handoff_command(params: dict[str, Any], workspace: Path) -> dict[str, Any]:
    _candidate_command_params(
        params, {"approved_subject_sha256"}, "build Phase18B delivery handoff"
    )
    path, manifest, context, b2 = _phase18b_delivery_boundary(
        params, workspace, actions={"attach_delivery_dry_run_artifacts"}
    )
    approved_subject = params.get("approved_subject_sha256")
    _, prepared = _delivery_profile_subject(path, manifest, context, workspace)
    if not isinstance(approved_subject, str) or approved_subject != prepared["subject_sha256"]:
        raise BlueprintError("delivery approval does not match the current immutable profile subject")
    row = {
        "id": "montage-app-delivery-approval",
        "revision": 1,
        "actor": "human",
        "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "decision": "human_approval",
        "payload": {
            "stage": "delivery_profile",
            "subject_sha256": approved_subject,
            "approved": True,
        },
        "prev_hash": "0" * 64,
    }
    row["entry_hash"] = canonical_sha256(row)
    root = _phase18b_delivery_root(path, workspace, create=True)
    handoff = build_delivery_live_handoff(
        context,
        b2,
        run_id=manifest["run_id"],
        run_root=str(path.parent.resolve()),
        output_root=prepared["profile"]["output_root"],
        decision_log=[row],
    )
    handoff_path = write_candidate_json(root / "delivery_handoff.json", handoff)
    return {
        "handoff_path": str(handoff_path),
        "directive": _phase18b_directive(handoff, manifest["next_action"]),
        "summary": _summary(manifest, path),
    }


def _complete_phase18b_delivery_command(params: dict[str, Any], workspace: Path) -> dict[str, Any]:
    _candidate_command_params(
        params, {"handoff_path", "execution_log"}, "complete Phase18B delivery"
    )
    path, manifest, context, b2 = _phase18b_delivery_boundary(
        params, workspace, actions={"attach_delivery_dry_run_artifacts", "await_delivery_readback"}
    )
    handoff_path, handoff = _safe_json_file(params.get("handoff_path"), workspace, "handoff_path")
    root = _phase18b_delivery_root(path, workspace, create=False)
    if handoff_path.resolve() != (root / "delivery_handoff.json").resolve():
        raise BlueprintError("handoff_path must be the fixed Phase18B delivery handoff")
    completed = complete_delivery_live_workspace(context, b2, handoff, _execution_log(params))
    bundle_path = write_candidate_json(root / PHASE18B_DELIVERY_BUNDLE_FILENAME, completed["bundle"])
    _, workbench = validate_and_project_delivery(manifest, completed["bundle"])
    if workbench.get("import_ready") is not True:
        raise BlueprintError("verified delivery readback did not produce an import-ready bundle")
    return {
        "status": "verified",
        "bundle_path": str(bundle_path),
        "output_files": completed["output_files"],
        "workbench": workbench,
        "summary": _summary(manifest, path),
    }


def _build_idea_brief(idea: Any, profile: str, duration: float) -> dict[str, Any]:
    """Deterministic multi-shot normalized brief via scripts.idea_planner.build_brief.

    The idea is search-only recall; the planner is not an LLM and never claims
    to understand the idea beyond its query text.  Planner boundary errors are
    reported as bridge errors, not internal failures.
    """
    if profile not in PROFILES:
        raise BlueprintError("unknown production profile")
    try:
        return build_brief(idea, profile, duration)
    except IdeaPlannerError as exc:
        raise BlueprintError(str(exc)) from exc


def _safe_analysis_id(value: Any) -> str:
    if value is None:
        return "analysis-" + uuid.uuid4().hex
    if not isinstance(value, str) or not ANALYSIS_ID_RE.fullmatch(value):
        raise BlueprintError("analysis_id must be an alphanumeric identifier without path separators")
    return value


def _bind_directory(path: Path, label: str) -> int:
    """Open a directory through O_DIRECTORY|O_NOFOLLOW so later dir_fd
    operations stay bound to the validated inode even if the public path is
    swapped."""
    try:
        return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise BlueprintError(f"{label} is not a bound non-symlink directory: {exc}") from exc


def _verify_bound_identity(fd: int, public: Path, label: str) -> None:
    """Fail when the public path no longer names the bound directory inode."""
    try:
        bound = os.fstat(fd)
        current = os.stat(public, follow_symlinks=False)
    except OSError as exc:
        raise BlueprintError(f"{label} identity cannot be verified: {exc}") from exc
    if (bound.st_dev, bound.st_ino) != (current.st_dev, current.st_ino):
        raise BlueprintError(f"{label} was replaced while binding; refusing the race")


def _cleanup_created_child(parent_fd: int, analysis_id: str, created: os.stat_result) -> None:
    """Remove the exact inode created by this call while it is still empty.

    rmdir never follows symlinks and only removes empty directories, so a
    replaced or non-empty path is left untouched.
    """
    try:
        current = os.stat(analysis_id, dir_fd=parent_fd, follow_symlinks=False)
    except OSError:
        return
    if (current.st_dev, current.st_ino) != (created.st_dev, created.st_ino):
        return
    try:
        os.rmdir(analysis_id, dir_fd=parent_fd)
    except OSError:
        pass


def _analysis_container(run_root: Path, analysis_id: str) -> Path:
    """Create a brand-new analysis container inside the bound run root.

    The run root and the ``.reference-analysis`` parent are bound through
    O_DIRECTORY|O_NOFOLLOW descriptors, so the child can only be created in
    the directory that was validated to live inside the workspace.  Public
    path swaps are detected by dev/ino identity checks; cleanup removes only
    the exact inode created by this call while it is still empty.
    """
    root_fd = _bind_directory(run_root, "run_root")
    parent_fd: int | None = None
    created_child: os.stat_result | None = None
    try:
        _verify_bound_identity(root_fd, run_root, "run_root")
        try:
            os.mkdir(REFERENCE_ANALYSIS_DIRNAME, mode=0o755, dir_fd=root_fd)
        except FileExistsError:
            pass
        except OSError as exc:
            raise BlueprintError(f".reference-analysis cannot be created: {exc}") from exc
        try:
            parent_fd = os.open(REFERENCE_ANALYSIS_DIRNAME, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd)
        except OSError as exc:
            raise BlueprintError(f".reference-analysis must be a non-symlink directory: {exc}") from exc
        try:
            _verify_bound_identity(parent_fd, run_root / REFERENCE_ANALYSIS_DIRNAME, ".reference-analysis")
            try:
                os.mkdir(analysis_id, mode=0o755, dir_fd=parent_fd)
            except FileExistsError as exc:
                raise BlueprintError("analysis container already exists; choose a new analysis_id") from exc
            except OSError as exc:
                raise BlueprintError(f"analysis container cannot be created: {exc}") from exc
            try:
                child_fd = os.open(analysis_id, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
            except OSError as exc:
                raise BlueprintError(f"analysis container cannot be opened after creation: {exc}") from exc
            try:
                created_child = os.fstat(child_fd)
                _verify_bound_identity(child_fd, run_root / REFERENCE_ANALYSIS_DIRNAME / analysis_id, "analysis container")
            finally:
                os.close(child_fd)
        except BaseException:
            if parent_fd is not None and created_child is not None:
                _cleanup_created_child(parent_fd, analysis_id, created_child)
            raise
        return run_root / REFERENCE_ANALYSIS_DIRNAME / analysis_id
    finally:
        if parent_fd is not None:
            os.close(parent_fd)
        os.close(root_fd)


def _discard_empty_analysis_container(run_root: Path, analysis_id: str, container: Path) -> None:
    """Best-effort removal of a this-run-created, still-empty container.

    Identity-guarded against public-path swaps; never touches non-empty
    directories, so analyzer diagnostics survive a failed run.
    """
    try:
        root_fd = os.open(run_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return
    try:
        try:
            parent_fd = os.open(REFERENCE_ANALYSIS_DIRNAME, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd)
        except OSError:
            return
        try:
            try:
                current = os.stat(analysis_id, dir_fd=parent_fd, follow_symlinks=False)
                public = os.stat(container, follow_symlinks=False)
            except OSError:
                return
            if (current.st_dev, current.st_ino) != (public.st_dev, public.st_ino):
                return
            try:
                os.rmdir(analysis_id, dir_fd=parent_fd)
            except OSError:
                pass
        finally:
            os.close(parent_fd)
    finally:
        os.close(root_fd)


def _read_stable_json_file(path: Path, label: str) -> dict[str, Any]:
    """Read a JSON object through O_NOFOLLOW and reject non-finite numbers."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        raise BlueprintError(f"{label} cannot be opened: {exc}") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise BlueprintError(f"{label} must be a regular non-symlink file")
        chunks = []
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            chunks.append(chunk)
        raw = b"".join(chunks)
    finally:
        os.close(fd)
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise BlueprintError(f"{label} is not readable canonical JSON") from exc
    if not isinstance(value, dict):
        raise BlueprintError(f"{label} must contain a JSON object")
    try:
        _canonical(value)
    except ValueError as exc:
        raise BlueprintError(f"{label} must not contain NaN or Infinity") from exc
    return value


def _validate_analyzer_receipt(receipt: dict[str, Any], artifact: dict[str, Any]) -> None:
    """Bind the analyzer receipt to the disk-validated mechanical artifact."""
    if receipt.get("kind") != "reference_video_analyzer_receipt":
        raise BlueprintError("analyzer receipt kind must be reference_video_analyzer_receipt")
    if receipt.get("reference_mechanical_analysis_sha256") != artifact["reference_mechanical_analysis_sha256"]:
        raise BlueprintError("analyzer receipt is not bound to the mechanical analysis artifact")
    unsigned = {key: value for key, value in receipt.items() if key != "receipt_sha256"}
    if not isinstance(receipt.get("receipt_sha256"), str) or receipt["receipt_sha256"] != canonical_sha256(unsigned):
        raise BlueprintError("analyzer receipt is not canonically self-hashed")


def _reference_shots_projection(artifact: dict[str, Any]) -> list[dict[str, Any]]:
    """Closed, mechanical-only shot projection; never a visual interpretation."""
    return [
        {
            "id": shot["id"],
            "in_seconds": shot["in_seconds"],
            "out_seconds": shot["out_seconds"],
            "frames": [
                {"index": frame["index"], "time_seconds": frame["time_seconds"], "absolute_path": frame["absolute_path"], "sha256": frame["bytes_sha256"]}
                for frame in shot["frames"]
            ],
        }
        for shot in artifact["detected_shots"]
    ]


def _reference_analysis_projection(
    analysis_id: str,
    container: Path,
    artifact_path: Path,
    receipt_path: Path,
    artifact: dict[str, Any],
) -> dict[str, Any]:
    """Return the one mechanical-only App/Agent projection shape."""
    return {
        "analysis_id": analysis_id,
        "analysis_container_path": str(container),
        "mechanical_analysis_path": str(artifact_path),
        "analyzer_receipt_path": str(receipt_path),
        "reference_source_path": artifact["reference_file"]["absolute_path"],
        "reference_file_sha256": artifact["reference_file"]["bytes_sha256"],
        "mechanical_analysis_sha256": artifact["reference_mechanical_analysis_sha256"],
        "shots": _reference_shots_projection(artifact),
        "audio_status": "audio_not_reviewed",
        "understanding_status": "mechanical_only",
        "next_action": "agent_frame_review_required",
    }


def _analyze_reference_video_command(params: dict[str, Any], workspace: Path) -> dict[str, Any]:
    run_root = _safe_run_root(params.get("run_root"), workspace, create=True)
    source_value = params.get("source_path")
    if not isinstance(source_value, str) or not source_value:
        raise BlueprintError("source_path is required")
    try:
        source = validate_source_input(source_value)
    except AnalyzerError as exc:
        raise BlueprintError(str(exc)) from exc
    analysis_id = _safe_analysis_id(params.get("analysis_id"))
    container = _analysis_container(run_root, analysis_id)
    if not _inside(container, workspace):
        raise BlueprintError("analysis container must remain inside workspace_root")
    try:
        try:
            artifact = analyze_reference_video(
                source,
                container,
                scene_threshold=0.15,
                frames_per_shot=3,
            )
        except AnalyzerError as exc:
            raise BlueprintError(f"reference analysis failed: {exc}") from exc
        artifact_path = container / ARTIFACT_FILENAME
        receipt_path = container / RECEIPT_FILENAME
        if container.parent.is_symlink() or container.is_symlink() or not container.is_dir() or not _inside(container, workspace):
            raise BlueprintError("analysis container was replaced during analysis")
        disk_artifact = _read_stable_json_file(artifact_path, "mechanical analysis artifact")
        if disk_artifact != artifact:
            raise BlueprintError("analyzer return value does not match the on-disk mechanical analysis artifact")
        validate_reference_mechanical_analysis(disk_artifact)
        if Path(disk_artifact["reference_file"]["absolute_path"]).resolve() != source.resolve():
            raise BlueprintError("analyzer produced an artifact for a different source file")
        receipt = _read_stable_json_file(receipt_path, "analyzer receipt")
        _validate_analyzer_receipt(receipt, disk_artifact)
    except BaseException:
        _discard_empty_analysis_container(run_root, analysis_id, container)
        raise
    return _reference_analysis_projection(
        analysis_id,
        container,
        artifact_path,
        receipt_path,
        disk_artifact,
    )


def _inspect_reference_analysis_command(params: dict[str, Any], workspace: Path) -> dict[str, Any]:
    """Read back one canonical mechanical analysis without rerunning ffmpeg."""
    allowed = frozenset({"workspace_root", "run_root", "mechanical_analysis_path"})
    if set(params) - allowed:
        raise BlueprintError("inspect_reference_analysis accepts only mechanical_analysis_path")
    run_root = _safe_run_root(params.get("run_root"), workspace, create=False)
    mechanical_path, mechanical = _safe_json_file(
        params.get("mechanical_analysis_path"), workspace, "mechanical_analysis_path"
    )
    if not _inside(mechanical_path, run_root):
        raise BlueprintError("mechanical_analysis_path must remain inside run_root")
    container = mechanical_path.parent
    analysis_id = container.name
    if (
        mechanical_path.name != ARTIFACT_FILENAME
        or container.parent.name != REFERENCE_ANALYSIS_DIRNAME
        or not ANALYSIS_ID_RE.fullmatch(analysis_id)
    ):
        raise BlueprintError("mechanical_analysis_path is not a reference analysis artifact")
    validate_reference_mechanical_analysis(mechanical)
    receipt_path = container / RECEIPT_FILENAME
    receipt = _read_stable_json_file(receipt_path, "analyzer receipt")
    _validate_analyzer_receipt(receipt, mechanical)
    return _reference_analysis_projection(
        analysis_id,
        container,
        mechanical_path,
        receipt_path,
        mechanical,
    )


def _find_reference_analysis_command(params: dict[str, Any], workspace: Path) -> dict[str, Any]:
    """Reuse the newest matching canonical review, without inference or writes."""
    if set(params) - {"workspace_root", "run_root", "source_path"}:
        raise BlueprintError("find_reference_analysis accepts only source_path")
    run_root = _safe_run_root(params.get("run_root"), workspace, create=False)
    source = validate_source_input(params.get("source_path")).resolve()
    matches = []
    for root, directories, _ in os.walk(run_root, followlinks=False):
        directories[:] = [name for name in directories if not (Path(root) / name).is_symlink()]
        if Path(root).name != REFERENCE_ANALYSIS_DIRNAME:
            continue
        for name in directories:
            container = Path(root) / name
            mechanical_path = container / ARTIFACT_FILENAME
            review_path = container / "reference_frame_review.json"
            if not ANALYSIS_ID_RE.fullmatch(name) or not mechanical_path.is_file() or not review_path.is_file():
                continue
            mechanical = _read_stable_json_file(mechanical_path, "reference analysis")
            if mechanical.get("reference_file", {}).get("absolute_path") == str(source):
                matches.append((review_path.stat().st_mtime_ns, mechanical_path, review_path))
        directories[:] = []
    if not matches:
        return {"status": "not_found", "analysis": None, "review": None}
    _, mechanical_path, review_path = max(matches, key=lambda item: (item[0], str(item[1])))
    common = {"run_root": str(run_root)}
    analysis = _inspect_reference_analysis_command(
        {**common, "mechanical_analysis_path": str(mechanical_path)}, workspace
    )
    review = _inspect_reference_frame_review_command(
        {**common, "mechanical_analysis_path": str(mechanical_path), "reference_frame_review_path": str(review_path)},
        workspace,
    )
    return {"status": "found", "analysis": analysis, "review": review}


def _create_reference_run_command(params: dict[str, Any], workspace: Path) -> dict[str, Any]:
    mode = params.get("mode")
    profile = params.get("profile")
    if mode not in {"remake", "hybrid"}:
        raise BlueprintError("create_reference_run requires mode=remake or mode=hybrid")
    if profile not in PROFILES:
        raise BlueprintError("unknown production profile")
    route(mode, profile)
    run_root = _safe_run_root(params.get("run_root"), workspace, create=True)
    inventory, inventory_source = _inventory_from_params(params, workspace, run_root)
    _, mechanical = _safe_json_file(params.get("mechanical_analysis_path"), workspace, "mechanical_analysis_path")
    _, review = _safe_json_file(params.get("frame_review_path"), workspace, "frame_review_path")
    target_value = params.get("target_duration_seconds")
    target_duration = _finite_duration(target_value) if target_value is not None else None
    idea = params.get("idea")
    if mode == "hybrid":
        if not isinstance(idea, str) or not idea.strip():
            raise BlueprintError("hybrid requires a non-empty idea")
        user_idea = idea
    else:
        if idea is not None:
            raise BlueprintError("remake must not carry an idea; use mode=hybrid for a search-only user idea")
        user_idea = None
    try:
        brief = build_reference_brief(mechanical, review, profile, mode=mode, user_idea=user_idea, target_duration_seconds=target_duration)
    except ReferenceBriefPlannerError as exc:
        raise BlueprintError(str(exc)) from exc
    if mode == "remake":
        entry = {"mechanical_analysis": mechanical, "frame_review": review, "structure": brief["structure"], "slots": brief["slots"]}
    else:
        entry = {"brief": brief, "mechanical_analysis": mechanical, "frame_review": review}
    run_id = params.get("run_id")
    if run_id is None:
        run_id = "run-" + uuid.uuid4().hex
    elif not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
        raise BlueprintError("run_id is invalid")
    manifest = create_production_run(str(run_root), run_id=run_id, mode=mode, production_profile=profile, entry_artifact=entry, inventory=inventory, execution_context="production")
    path = _run_path(run_root, run_id)
    resumed = resume_production_run(path)
    if resumed["next_action"] != "await_approval:intake":
        raise BlueprintError("reference run must stop at await_approval:intake")
    result = _summary(resumed, path)
    result["inventory_source"] = inventory_source
    result["reference_binding"] = {
        "mechanical_analysis_sha256": mechanical["reference_mechanical_analysis_sha256"],
        "reference_frame_review_sha256": review["reference_frame_review_sha256"],
        "reference_source_sha256": mechanical["reference_file"]["bytes_sha256"],
        "shot_count": len(mechanical["detected_shots"]),
    }
    return result


def _commit_reference_frame_review_command(params: dict[str, Any], workspace: Path) -> dict[str, Any]:
    """Closed strict frame review commit into an existing analysis container.

    workspace_root/run_root are resolved exactly like every other command
    (fixed, fail-closed); the only additional inputs are
    ``mechanical_analysis_path`` and ``interpretations_json``.  Any other key
    (``reviewer``, ``output_path``, run/analysis ids, ...) is refused, so the
    agent can never override the reviewer, the outputs or the workspace.  The
    canonical commit API owns deep validation and returns its raw closed
    receipt; no run projection or timeline/delivery claim is added here.
    """
    allowed = frozenset({"workspace_root", "run_root", "mechanical_analysis_path", "interpretations_json"})
    unknown = set(params) - allowed
    if unknown:
        raise BlueprintError("commit_reference_frame_review accepts only mechanical_analysis_path and interpretations_json")
    run_root = _safe_run_root(params.get("run_root"), workspace, create=False)
    mech_value = params.get("mechanical_analysis_path")
    if not isinstance(mech_value, str) or not mech_value:
        raise BlueprintError("mechanical_analysis_path is required")
    mech_path = Path(mech_value)
    if not mech_path.is_absolute() or mech_path.is_symlink() or not mech_path.is_file():
        raise BlueprintError("mechanical_analysis_path must be an absolute regular non-symlink file")
    if not _inside(mech_path, run_root):
        raise BlueprintError("mechanical_analysis_path must remain inside run_root")
    if not _inside(mech_path, workspace):
        raise BlueprintError("mechanical_analysis_path must remain inside workspace_root")
    interpretations = _safe_interpretations_json(params.get("interpretations_json"))
    try:
        return commit_reference_frame_review(
            workspace_root=workspace,
            run_root=run_root,
            mechanical_analysis_path=mech_path,
            interpretations=interpretations,
        )
    except ReferenceReviewCommitError as exc:
        raise BlueprintError(str(exc)) from exc


def _prepare_reference_vision_job_command(params: dict[str, Any], workspace: Path) -> dict[str, Any]:
    """Project a mechanical analysis into the fixed local-Qwen frame job.

    This command is read-only.  It does not run MLX and does not create a
    canonical frame review; the App passes this closed plan to its separate
    long-running vision process and later commits the completed observations
    through the existing reference review boundary.
    """
    allowed = frozenset({"workspace_root", "run_root", "mechanical_analysis_path"})
    if set(params) - allowed:
        raise BlueprintError("prepare_reference_vision_job accepts only mechanical_analysis_path")
    run_root = _safe_run_root(params.get("run_root"), workspace, create=False)
    mechanical_path, mechanical = _safe_json_file(
        params.get("mechanical_analysis_path"), workspace, "mechanical_analysis_path"
    )
    if not _inside(mechanical_path, run_root):
        raise BlueprintError("mechanical_analysis_path must remain inside run_root")
    try:
        plan = build_reference_vision_plan(mechanical)
    except ReferenceVisionPlanError as exc:
        raise BlueprintError(str(exc)) from exc
    return {
        "schema_version": 1,
        "job_kind": "reference_frame_review",
        "job_id": f"reference-{mechanical_path.parent.name}",
        "provider": "local_qwen",
        "model_id": LOCAL_QWEN_MODEL_ID,
        "model_revision": LOCAL_QWEN_MODEL_REVISION,
        "input_kind": "frames",
        "mechanical_analysis_path": str(mechanical_path.resolve()),
        "mechanical_analysis_sha256": plan["mechanical_analysis_sha256"],
        "reference_file_sha256": plan["reference_file_sha256"],
        "total_items": plan["total_shots"],
        "batch_count": plan["batch_count"],
        "plan": plan,
    }


def _import_reference_vision_result_command(params: dict[str, Any], workspace: Path) -> dict[str, Any]:
    """Validate a completed local job and commit only a conflict-free review."""
    allowed = frozenset(
        {"workspace_root", "run_root", "mechanical_analysis_path", "result_path"}
    )
    if set(params) - allowed:
        raise BlueprintError(
            "import_reference_vision_result accepts only mechanical_analysis_path and result_path"
        )
    run_root = _safe_run_root(params.get("run_root"), workspace, create=False)
    mechanical_path, _ = _safe_json_file(
        params.get("mechanical_analysis_path"), workspace, "mechanical_analysis_path"
    )
    if not _inside(mechanical_path, run_root):
        raise BlueprintError("mechanical_analysis_path must remain inside run_root")
    result_value = params.get("result_path")
    if not isinstance(result_value, str) or not result_value:
        raise BlueprintError("result_path is required")
    result_path = Path(result_value)
    if not result_path.is_absolute() or result_path.is_symlink() or not result_path.is_file():
        raise BlueprintError("result_path must be an absolute regular non-symlink file")
    if not _inside(result_path, run_root) or not _inside(result_path, workspace):
        raise BlueprintError("result_path must remain inside run_root and workspace_root")
    expected_path = mechanical_path.resolve().parent / LOCAL_VISION_RESULT_FILENAME
    if result_path.resolve() != expected_path:
        raise BlueprintError(
            f"result_path must be the fixed {LOCAL_VISION_RESULT_FILENAME} beside the mechanical analysis"
        )
    try:
        result, assembly = load_local_vision_result(result_path, mechanical_path)
    except LocalVisionJobError as exc:
        raise BlueprintError(str(exc)) from exc
    conflicts = result["conflicts"]
    advisories = result["advisories"]
    if result["status"] == "review_conflict":
        return {
            "status": "review_conflict",
            "job_id": result["job_id"],
            "conflict_count": len(conflicts),
            "conflicts": conflicts,
            "advisory_count": len(advisories),
            "advisories": advisories,
            "canonical_review_created": False,
        }
    try:
        receipt = commit_reference_frame_review(
            workspace_root=workspace,
            run_root=run_root,
            mechanical_analysis_path=mechanical_path,
            interpretations=assembly["interpretations"],
        )
    except ReferenceReviewCommitError as exc:
        raise BlueprintError(str(exc)) from exc
    return {
        **receipt,
        "vision_job_id": result["job_id"],
        "vision_status": result["status"],
        "conflict_count": len(conflicts),
        "conflicts": conflicts,
        "advisory_count": len(advisories),
        "advisories": advisories,
        "canonical_review_created": True,
    }


def _reject_path_symlink_components(path: Path, label: str) -> None:
    """Reject a path whose leaf or any parent component is a symlink.

    Direct children of the filesystem root (for example macOS ``/var`` ->
    ``/private/var``) are system-managed shims users cannot create, so they
    are allowed; every other symlink component fails closed.  This mirrors
    the canonical reference commit contract.
    """
    current = Path(os.path.normpath(str(path)))
    while True:
        if current.is_symlink() and current.parent != _FILESYSTEM_ROOT:
            raise BlueprintError(f"{label} must not contain symlink components")
        parent = current.parent
        if parent == current:
            break
        current = parent


def _readback_snapshot(path: Path, label: str, cap: int) -> tuple[bytes, tuple[int, int, int, int, int]]:
    """Read a file strictly through O_NOFOLLOW and return bytes + identity.

    The public lstat identity must match the opened inode, and dev/ino/size/
    mtime must stay stable while the file is read; any change fails closed.
    """
    try:
        before = path.lstat()
    except OSError as exc:
        raise BlueprintError(f"{label} cannot be inspected") from exc
    if stat.S_ISLNK(before.st_mode) or not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise BlueprintError(f"{label} must be an absolute regular non-symlink file with a single hard link")
    if before.st_size > cap:
        raise BlueprintError(f"{label} exceeds the readback size cap")
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        raise BlueprintError(f"{label} cannot be opened") from exc
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1:
            raise BlueprintError(f"{label} must be a regular single-link file")
        if (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino):
            raise BlueprintError(f"{label} identity changed while opening")
        chunks = []
        offset = 0
        remaining = opened.st_size
        while remaining > 0:
            chunk = os.pread(fd, min(1024 * 1024, remaining), offset)
            if not chunk:
                raise BlueprintError(f"{label} shrank while being read")
            chunks.append(chunk)
            offset += len(chunk)
            remaining -= len(chunk)
        after = os.fstat(fd)
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
        ):
            raise BlueprintError(f"{label} changed while being read")
    finally:
        os.close(fd)
    snapshot = (before.st_dev, before.st_ino, before.st_nlink, before.st_size, before.st_mtime_ns)
    return b"".join(chunks), snapshot


def _readback_verify(
    path: Path,
    snapshot: tuple[int, int, int, int, int],
    original: bytes,
    label: str,
    cap: int,
) -> None:
    """Re-read after validation; any byte or identity/mtime change fails."""
    current, current_snapshot = _readback_snapshot(path, label, cap)
    if current != original or current_snapshot != snapshot:
        raise BlueprintError(f"{label} changed during the readback")


def _parse_readback_json(raw: bytes, label: str) -> dict[str, Any]:
    if b"\x00" in raw:
        raise BlueprintError(f"{label} contains NUL bytes")
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BlueprintError(f"{label} is not readable canonical JSON") from exc
    if not isinstance(value, dict):
        raise BlueprintError(f"{label} must contain a JSON object")
    try:
        _canonical(value)
    except ValueError as exc:
        raise BlueprintError(f"{label} must not contain NaN or Infinity") from exc
    if "\x00" in json.dumps(value, ensure_ascii=False):
        raise BlueprintError(f"{label} must not contain NUL bytes")
    return value


def _streaming_media_snapshot(path: Path, label: str, cap: int) -> tuple[str, tuple[int, int, int, int, int]]:
    """Stream-hash a media file through O_NOFOLLOW without loading it whole.

    Returns (sha256, (dev, ino, nlink, size, mtime_ns)); the public lstat
    identity must match the opened inode and stay stable while reading, so a
    mid-read replace or shrink fails closed.
    """
    try:
        before = path.lstat()
    except OSError as exc:
        raise BlueprintError(f"{label} cannot be inspected") from exc
    if stat.S_ISLNK(before.st_mode) or not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise BlueprintError(f"{label} must be a regular non-symlink file with a single hard link")
    if before.st_size > cap:
        raise BlueprintError(f"{label} exceeds the readback size cap")
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        raise BlueprintError(f"{label} cannot be opened") from exc
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1:
            raise BlueprintError(f"{label} must be a regular single-link file")
        if (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino):
            raise BlueprintError(f"{label} identity changed while opening")
        digest = hashlib.sha256()
        offset = 0
        remaining = opened.st_size
        while remaining > 0:
            chunk = os.pread(fd, min(1024 * 1024, remaining), offset)
            if not chunk:
                raise BlueprintError(f"{label} shrank while being read")
            digest.update(chunk)
            offset += len(chunk)
            remaining -= len(chunk)
        after = os.fstat(fd)
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
        ):
            raise BlueprintError(f"{label} changed while being read")
    finally:
        os.close(fd)
    return digest.hexdigest(), (before.st_dev, before.st_ino, before.st_nlink, before.st_size, before.st_mtime_ns)


def _verify_media_stable(entry: dict[str, Any], label: str, cap: int) -> None:
    """Re-stream-hash a media entry after validation; any change fails."""
    current_sha, current_snapshot = _streaming_media_snapshot(entry["path"], label, cap)
    if current_sha != entry["sha"] or current_snapshot != entry["snapshot"]:
        raise BlueprintError(f"{label} changed during the readback")


def _readback_media_snapshots(mechanical: dict[str, Any], container: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Pre-check and snapshot every source/frame media file.

    The source is canonicalized after rejecting user-controlled symlink
    components, then must remain an absolute, regular, single-link file and
    is size bounded.  Every mechanical frame must be a stable regular single-link
    file canonically inside the analysis container, matching the commit
    contract so readback can never follow media outside the fixed container.
    Each file is stream-hashed exactly once here and its identity captured so
    a post-validation re-hash can prove nothing changed during the readback.
    """
    source_raw = mechanical["reference_file"]["absolute_path"]
    if not isinstance(source_raw, str) or not source_raw.strip():
        raise BlueprintError("reference source path in the mechanical analysis must be a nonblank string")
    source = Path(source_raw).expanduser()
    if not source.is_absolute():
        raise BlueprintError("reference source must be an absolute regular non-symlink file")
    _reject_path_symlink_components(source, "reference source")
    source = source.resolve()
    if not source.is_absolute() or source.is_symlink() or not source.is_file():
        raise BlueprintError("reference source must be an absolute regular non-symlink file")
    source_sha, source_snapshot = _streaming_media_snapshot(source, "reference source", _READBACK_MAX_SOURCE_BYTES)
    source_entry = {"path": source, "sha": source_sha, "snapshot": source_snapshot}
    frame_entries: list[dict[str, Any]] = []
    for shot in mechanical["detected_shots"]:
        frames = shot.get("frames")
        if not isinstance(frames, list):
            raise BlueprintError("mechanical analysis shot frames must be a list")
        for frame in frames:
            raw = frame.get("absolute_path")
            if not isinstance(raw, str) or not raw.strip():
                raise BlueprintError("frame path in the mechanical analysis must be a nonblank string")
            frame_path = Path(raw).expanduser()
            if not frame_path.is_absolute():
                raise BlueprintError("frame must be an absolute path")
            _reject_path_symlink_components(frame_path, "frame")
            resolved = frame_path.resolve()
            try:
                resolved.relative_to(container)
            except ValueError:
                raise BlueprintError("mechanical frame must be bound inside its analysis container") from None
            frame_sha, frame_snapshot = _streaming_media_snapshot(resolved, "frame", _READBACK_MAX_FRAME_BYTES)
            frame_entries.append({"path": resolved, "sha": frame_sha, "snapshot": frame_snapshot})
    return source_entry, frame_entries


def _inspect_reference_frame_review_command(params: dict[str, Any], workspace: Path) -> dict[str, Any]:
    """Bridge-internal canonical readback of a committed strict frame review.

    This command exists only for the App Bridge to re-verify committed
    reference artifacts strictly from disk after a Chat commit receipt; it
    never trusts tool previews.  It is intentionally NOT exposed through the
    montage-engine MCP server.  Params are closed to the injected
    workspace_root/run_root plus ``mechanical_analysis_path`` and
    ``reference_frame_review_path``; reviewer/output/sidecar overrides are
    refused.  The command is strictly read-only: nothing is created, and any
    inconsistency (path escape, tamper, swap, broken hashes) fails closed.
    The returned projection is closed: canonical statuses and per-shot
    evidence only, with no raw files and no run/timeline/delivery claims.
    ``reference_source_path`` binds the snapshot-verified source entry so
    the app can never project an older review onto a newly selected video;
    ``gate_scope`` reports the sidecar gate scope verified against the fixed
    commit constant so the app can label the structure gate honestly.
    """
    allowed = frozenset({"workspace_root", "run_root", "mechanical_analysis_path", "reference_frame_review_path"})
    unknown = set(params) - allowed
    if unknown:
        raise BlueprintError("inspect_reference_frame_review accepts only mechanical_analysis_path and reference_frame_review_path")
    run_root = _safe_run_root(params.get("run_root"), workspace, create=False)
    mech_value = params.get("mechanical_analysis_path")
    review_value = params.get("reference_frame_review_path")
    if not isinstance(mech_value, str) or not mech_value:
        raise BlueprintError("mechanical_analysis_path is required")
    if not isinstance(review_value, str) or not review_value:
        raise BlueprintError("reference_frame_review_path is required")
    mech_path = Path(mech_value).expanduser()
    review_path = Path(review_value).expanduser()
    if not mech_path.is_absolute() or not review_path.is_absolute():
        raise BlueprintError("mechanical_analysis_path and reference_frame_review_path must be absolute")
    _reject_path_symlink_components(mech_path, "mechanical_analysis_path")
    _reject_path_symlink_components(review_path, "reference_frame_review_path")
    mech_resolved = mech_path.resolve()
    review_resolved = review_path.resolve()
    run_resolved = run_root.resolve()
    workspace_resolved = workspace.resolve()
    if run_resolved == workspace_resolved:
        raise BlueprintError("run_root must be strictly inside workspace_root")
    for resolved, label in ((mech_resolved, "mechanical_analysis_path"), (review_resolved, "reference_frame_review_path")):
        try:
            resolved.relative_to(run_resolved)
            resolved.relative_to(workspace_resolved)
        except ValueError:
            raise BlueprintError(f"{label} must remain canonically inside run_root and workspace_root") from None
    container = mech_resolved.parent
    if review_resolved != container / REVIEW_FILENAME:
        raise BlueprintError("reference_frame_review_path must be the fixed reference_frame_review.json inside the mechanical analysis container")
    try:
        container.relative_to(run_resolved)
    except ValueError:
        raise BlueprintError("analysis container must remain inside run_root") from None
    container_fd = -1
    try:
        container_fd = _bind_directory(container, "analysis container")
        _verify_bound_identity(container_fd, container, "analysis container")
        mech_bytes, mech_snapshot = _readback_snapshot(mech_resolved, "mechanical analysis", MAX_MECHANICAL_BYTES)
        review_bytes, review_snapshot = _readback_snapshot(review_resolved, "frame review", _READBACK_MAX_REVIEW_BYTES)
        mechanical = _parse_readback_json(mech_bytes, "mechanical analysis")
        review = _parse_readback_json(review_bytes, "frame review")
        source_entry, frame_entries = _readback_media_snapshots(mechanical, container)
        if source_entry["sha"] != mechanical["reference_file"]["bytes_sha256"]:
            raise BlueprintError("reference source bytes changed")
        expected_frames = [frame["bytes_sha256"] for shot in mechanical["detected_shots"] for frame in shot["frames"]]
        if len(frame_entries) != len(expected_frames):
            raise BlueprintError("mechanical frame count mismatch")
        for entry, expected in zip(frame_entries, expected_frames):
            if entry["sha"] != expected:
                raise BlueprintError("reference frame bytes changed")
        try:
            validate_reference_mechanical_analysis(mechanical, verify_files=True)
        except BlueprintError:
            raise
        except Exception as exc:
            raise BlueprintError("canonical mechanical validation rejected the artifact") from exc
        unsigned = {key: value for key, value in review.items() if key != "reference_frame_review_sha256"}
        if review["reference_frame_review_sha256"] != canonical_sha256(unsigned):
            raise BlueprintError("frame review is not canonically self-hashed")
        if review["reviewer"] != DEFAULT_REVIEWER:
            raise BlueprintError("frame review reviewer is not the fixed agent_visual_review")
        quality = review["quality_artifact"]
        sidecar_raw = quality["sidecar_path"]
        if not isinstance(sidecar_raw, str) or not sidecar_raw.strip():
            raise BlueprintError("quality sidecar path in the review must be a nonblank string")
        sidecar_path = Path(sidecar_raw).expanduser()
        if not sidecar_path.is_absolute():
            raise BlueprintError("quality sidecar path in the review must be absolute")
        _reject_path_symlink_components(sidecar_path, "quality sidecar path in the review")
        fixed_sidecar = container / SIDECAR_FILENAME
        if sidecar_path != fixed_sidecar or sidecar_path.resolve() != fixed_sidecar.resolve():
            raise BlueprintError("quality sidecar must be the fixed reference_quality_sidecar.json inside the analysis container")
        sidecar_resolved = sidecar_path.resolve()
        sidecar_bytes, sidecar_snapshot = _readback_snapshot(sidecar_resolved, "quality sidecar", _READBACK_MAX_SIDECAR_BYTES)
        sidecar = _parse_readback_json(sidecar_bytes, "quality sidecar")
        if hashlib.sha256(sidecar_bytes).hexdigest() != quality["sidecar_sha256"]:
            raise BlueprintError("quality sidecar bytes do not match the review")
        if sidecar.get("gate_scope") != SIDECAR_GATE_SCOPE:
            raise BlueprintError(f"quality sidecar gate_scope must equal {SIDECAR_GATE_SCOPE}")
        try:
            validate_reference_frame_review(review, mechanical)
        except BlueprintError:
            raise
        except Exception as exc:
            raise BlueprintError("canonical review validation rejected the artifact") from exc
        _readback_verify(mech_resolved, mech_snapshot, mech_bytes, "mechanical analysis", MAX_MECHANICAL_BYTES)
        _readback_verify(review_resolved, review_snapshot, review_bytes, "frame review", _READBACK_MAX_REVIEW_BYTES)
        _readback_verify(sidecar_resolved, sidecar_snapshot, sidecar_bytes, "quality sidecar", _READBACK_MAX_SIDECAR_BYTES)
        _verify_media_stable(source_entry, "reference source", _READBACK_MAX_SOURCE_BYTES)
        for entry in frame_entries:
            _verify_media_stable(entry, "frame", _READBACK_MAX_FRAME_BYTES)
        _verify_bound_identity(container_fd, container, "analysis container")
        shot_count = len(mechanical["detected_shots"])
        frame_count = sum(len(shot["frames"]) for shot in mechanical["detected_shots"])
        review_rows = {row["shot_id"]: row for row in review["shots"]}
        shots = []
        for shot in mechanical["detected_shots"]:
            row = review_rows[shot["id"]]
            shots.append({
                "id": shot["id"],
                "in_seconds": shot["in_seconds"],
                "out_seconds": shot["out_seconds"],
                "frame_indices": [frame["index"] for frame in shot["frames"]],
                "frame_reads": [
                    {"index": item["index"], "read": True, "observation": item["observation"]}
                    for item in row["frame_reads"]
                ],
                "subject": row["subject"],
                "action": row["action"],
                "timing": row["timing"],
                "composition": row["composition"],
                "movement": row["movement"],
                "lighting": row["lighting"],
                "quality_control": row["quality_control"],
                "editorial_use": row["editorial_use"],
            })
        return {
            "schema_version": 1,
            "status": review["status"],
            "understanding_status": UNDERSTANDING_STATUS,
            "next_action": NEXT_ACTION,
            "audio_status": review["audio_status"],
            "reviewer": review["reviewer"],
            "mechanical_analysis_path": str(mech_resolved),
            "mechanical_analysis_sha256": mechanical["reference_mechanical_analysis_sha256"],
            "reference_file_sha256": mechanical["reference_file"]["bytes_sha256"],
            "reference_source_path": str(source_entry["path"]),
            "quality_sidecar_path": str(sidecar_resolved),
            "quality_sidecar_sha256": quality["sidecar_sha256"],
            "gate_scope": sidecar["gate_scope"],
            "reference_frame_review_path": str(review_resolved),
            "reference_frame_review_sha256": review["reference_frame_review_sha256"],
            "shot_count": shot_count,
            "frame_count": frame_count,
            "shots": shots,
        }
    except BlueprintError:
        raise
    except Exception as exc:
        raise BlueprintError("reference review readback failed closed") from exc
    finally:
        if container_fd >= 0:
            os.close(container_fd)


def _bounded_recovery_result(value):
    """Keep full proof dependencies on disk, outside the model tool payload."""
    if not isinstance(value,dict) or not isinstance(value.get('anchors'),dict):return value
    allowed=('status','mode','job_id','plan_sha256','attempt_path','output_path','original_outcome',
        'original_retry_allowed','new_render_authorized','final_film','audio_review')
    summary={key:value[key] for key in allowed if key in value}
    summary['anchor_count']=len(value['anchors'])
    binding=value.get('selection_binding')
    if isinstance(binding,dict):
        summary['publication_path']=binding.get('publication_path')
        summary['publication_sha256']=binding.get('publication_sha256')
    return summary


def _command(request: dict[str, Any]) -> dict[str, Any]:
    command = request.get("command")
    params = request.get("params", {})
    if not isinstance(command, str) or not isinstance(params, dict):
        raise BlueprintError("request requires command and object params")
    if command == "capabilities":
        result = {
            "bridge_version": BRIDGE_VERSION,
            "workspace_root": str(ROOT),
            "default_run_root": str(DEFAULT_RUN_ROOT),
            # inspect_reference_analysis / inspect_reference_frame_review are
            # bridge-internal canonical readback commands; neither is exposed by the
            # montage-engine MCP server.
            "commands": ["prepare_direct_v2_edit", "execute_direct_v2_edit", "confirm_windows_evidence", "review_windows_evidence_disputes", "capabilities", "list_runs", "inspect_run", "create_idea_run", "create_artifact_run", "analyze_reference_video", "inspect_reference_analysis", "prepare_reference_vision_job", "import_reference_vision_result", "commit_reference_frame_review", "inspect_reference_frame_review", "inspect_retrieval_v2_delivery", "search_retrieval_v2", "search_local_semantic_index", "prepare_local_candidate_review_handoff", "inspect_local_candidate_native_v9_coverage", "create_reference_run", "list_discover_directions", "create_discover_run", "preview_candidate_review_plan", "build_candidate_review_bootstrap_handoff", "build_candidate_review_duplicate_handoff", "build_candidate_review_assembly_handoff", "build_candidate_review_capture_handoff", "complete_candidate_review_capture", "import_candidate_geometry_result", "complete_candidate_review_repairs", "preview_windows_evidence_review", "import_candidate_vision_result", "attach_phase17_review", "preview_phase17_review_bundle", "build_phase18a_bootstrap_handoff", "build_phase18a_duplicate_handoff", "complete_phase18a_live_bootstrap", "prepare_phase18a_dry_run", "build_phase18a_live_handoff", "build_phase18a_picture_capture_handoff", "complete_phase18a_picture_capture", "import_phase18a_geometry_result", "complete_phase18a_picture_repairs", "import_phase18a_live_result", "build_phase18b1_review_handoff", "complete_phase18b1_live_execution", "build_phase18b2_prepare_handoff", "complete_phase18b2_prepare", "complete_phase18b2_grade_execution", "import_phase18b2_visual_result", "prepare_phase18b_delivery_profile", "build_phase18b_delivery_live_handoff", "complete_phase18b_delivery_live_execution", "preview_phase18b1_bundle", "import_phase18b1_bundle", "preview_phase18b2_bundle", "import_phase18b2_bundle", "preview_delivery_bundle", "import_delivery_bundle", "approve", "revoke", "checkpoint"],
            "modes": sorted(MODES),
            "profiles": sorted(PROFILES),
            "live_resolve": False,
            "direct_v2_live_resolve": True,
            "deepseek_frame_api": True,
            "cloud": False,
            "local_vision": local_vision_status(),
        }
        result["commands"].extend(["find_reference_analysis", "prepare_openmontage_edit", "execute_openmontage_edit", "inspect_openmontage_source_color", "prepare_openmontage_source_color", "execute_openmontage_source_color", "list_openmontage_jobs", "read_openmontage_guidance", "inspect_openmontage_picture", "commit_openmontage_picture_review", "render_openmontage_preview", "prepare_openmontage_music", "apply_openmontage_music", "prepare_openmontage_style", "execute_openmontage_style", "render_openmontage_final", "reinspect_openmontage_final", "commit_openmontage_final_review"])
        result["openmontage_live_resolve"] = True
        result["commands"].extend(["inspect_openmontage_effects", "prepare_openmontage_effects", "execute_openmontage_effects"])
        result["commands"].extend(["inspect_openmontage_retimes", "prepare_openmontage_retimes", "execute_openmontage_retimes"])
        result["commands"].append("new_openmontage_style_variant_after_failure")
        result["commands"].append("new_openmontage_style_variant_after_completion")
        result["commands"].append("reject_openmontage_style")
        result["commands"].append("prepare_openmontage_energy_rhythm")
        result["commands"].append("prepare_openmontage_beat_rhythm")
        result["commands"].append("new_openmontage_music_version")
        result["commands"].append("reinspect_openmontage_music")
        result["commands"].extend(["resume_openmontage_source_color", "reconcile_openmontage_music", "reconcile_openmontage_delivery_settings", "reconcile_openmontage_delivery_start", "reconcile_openmontage_completed_delivery"])
        result["commands"].append("list_openmontage_music_library")
        result["commands"].extend(["search_openmontage_music", "download_openmontage_music"])
        result["commands"].append("prepare_openmontage_reference_music")
        result["commands"].extend(["inspect_openmontage_audio_separation_runtime", "prepare_openmontage_audio_separation_runtime"])
        result["commands"].append("open_openmontage_working_copy")
        result["commands"].append("create_openmontage_capture_continuation")
        result["commands"].extend(["list_openmontage_history", "recover_openmontage_history",
            "recover_openmontage_native_history", "execute_openmontage_native_recovery"])
        result["commands"].extend(["review_openmontage_picture_ai", "adopt_openmontage_picture_ai"])
        result["commands"].extend(["inspect_retrieval_import_source", "import_retrieval_source",
                                   "inspect_local_semantic_import_source", "import_local_semantic_source"])
        result["commands"].extend(["inspect_environment", "bind_local_production_source", "match_production_media_scope"])
        result["commands"].extend(["read_openmontage_configuration", "save_openmontage_configuration"])
        return result
    if command in {"read_openmontage_configuration", "save_openmontage_configuration"} and not isinstance(params.get("workspace_root"), str):
        raise BlueprintError("configuration commands require an explicit workspace_root")
    workspace = _safe_workspace(params.get("workspace_root"))
    from scripts.resolve_task_backend import guard_bridge_command
    internal_connection_commands = {"inspect_internal_resolve_connection", "prepare_internal_resolve_connection",
        "verify_internal_resolve_connection", "install_internal_resolve_menu", "cancel_internal_resolve_connection",
        "prepare_failed_assembly_readback", "finish_completed_internal_connection"}
    if command not in internal_connection_commands:
        guard_bridge_command(workspace, command, params)
    if command in {"inspect_resolve_connection", "connect_resolve_connection"}:
        from scripts.resolve_connection import inspect_connection
        if set(params) not in ({"workspace_root"}, {"workspace_root", "plan_path", "plan_sha256"}):
            raise BlueprintError("connection command requires exact workspace or task binding")
        return asyncio.run(inspect_connection(workspace, plan_path=params.get("plan_path"),
            plan_sha256=params.get("plan_sha256"), launch=command == "connect_resolve_connection"))
    if command == 'create_openmontage_capture_continuation':
        if set(params)!={'workspace_root','plan_path','plan_sha256'}:
            raise BlueprintError('capture continuation requires exact task binding')
        from scripts.resolve_capture_continuation import publish_capture_continuation
        return publish_capture_continuation(workspace,params['plan_path'],params['plan_sha256'])
    if command in {"inspect_internal_resolve_connection", "prepare_internal_resolve_connection",
                   "verify_internal_resolve_connection", "install_internal_resolve_menu",
                   "cancel_internal_resolve_connection", "prepare_failed_assembly_readback", "finish_completed_internal_connection"}:
        from scripts import resolve_internal_connection as connection
        job_command = command in {"prepare_internal_resolve_connection", "verify_internal_resolve_connection", "prepare_failed_assembly_readback", "finish_completed_internal_connection"}
        expected = {"workspace_root", "plan_path", "plan_sha256"} if job_command else {"workspace_root"}
        if set(params) != expected or not isinstance(params.get("workspace_root"), str):
            raise BlueprintError("internal connection command requires exact explicit fields")
        guard_bridge_command(workspace, command, params)
        if command == "inspect_internal_resolve_connection":
            return connection.inspect(workspace)
        raise BlueprintError('旧 MCP 已停用；历史连接记录可查看，制作请使用官方连接。')
    if command in {"inspect_retrieval_import_source", "import_retrieval_source"}:
        return _retrieval_import_command(params, workspace, activate=command == "import_retrieval_source")
    if command in {"inspect_local_semantic_import_source", "import_local_semantic_source"}:
        return _local_semantic_import_command(
            params, workspace, activate=command == "import_local_semantic_source"
        )
    if command == "inspect_environment":
        return inspect_environment(workspace)
    if command == "read_openmontage_configuration":
        if set(params) != {"workspace_root"}:
            raise BlueprintError("configuration read accepts only workspace_root")
        return read_configuration(workspace)
    if command == "save_openmontage_configuration":
        if set(params) != {"workspace_root", "paths", "expected_revision"}:
            raise BlueprintError("configuration save accepts only workspace_root, paths and expected_revision")
        return save_configuration(workspace, params["paths"], params["expected_revision"])
    if command == "list_runs":
        # Listing is read-only with respect to manifests, but creating the
        # configured empty container makes the first app launch deterministic.
        root = _safe_run_root(params.get("run_root"), workspace, create=True)
        records = []
        for child in sorted(root.iterdir(), key=lambda item: item.name):
            manifest_path = child / "manifest.json"
            if not child.is_dir() or child.is_symlink() or not manifest_path.exists():
                continue
            try:
                records.append(_summary(resume_production_run(manifest_path), manifest_path))
            except Exception as exc:
                records.append({"valid": False, "run_id": child.name, "manifest_path": str(manifest_path), "error": {"code": "invalid_manifest", "message": str(exc)}})
        return {"run_root": str(root), "runs": records}
    if command in {"inspect_run", "approve", "revoke", "checkpoint"}:
        _, path, manifest = _load(params)
        if command == "inspect_run":
            return _summary(manifest, path)
        if command in {"approve", "revoke"}:
            gate = params.get("gate")
            updated = record_approval(manifest, gate, approved=command == "approve")
        else:
            updated = save_checkpoint(manifest)
        updated = save_production_run(path, updated)
        return _summary(resume_production_run(path), path)
    if command == "preview_candidate_review_plan":
        _, path, manifest = _load(params)
        return {"candidate_review_plan": candidate_review_plan(manifest), "summary": _summary(manifest, path)}
    if command == "build_candidate_review_bootstrap_handoff":
        return _candidate_review_bootstrap_command(params, workspace)
    if command == "build_candidate_review_duplicate_handoff":
        return _candidate_review_duplicate_command(params, workspace)
    if command == "build_candidate_review_assembly_handoff":
        return _candidate_review_assembly_command(params, workspace)
    if command == "build_candidate_review_capture_handoff":
        return _candidate_review_capture_command(params, workspace)
    if command == "complete_candidate_review_capture":
        return _complete_candidate_review_capture_command(params, workspace)
    if command == "import_candidate_geometry_result":
        return _import_candidate_geometry_result_command(params, workspace)
    if command == "complete_candidate_review_repairs":
        return _complete_candidate_review_repairs_command(params, workspace)
    if command == "preview_windows_evidence_review":
        return _preview_windows_evidence_review_command(params, workspace)
    if command == "review_windows_evidence_disputes":
        return _review_windows_evidence_disputes_command(params, workspace)
    if command == "confirm_windows_evidence":
        return _confirm_windows_evidence_command(params, workspace)
    if command == "prepare_direct_v2_edit":
        return _prepare_direct_v2_edit_command(params, workspace)
    if command == "read_openmontage_guidance":
        from scripts.openmontage_project import project_guidance
        reference_keys = {"mechanical_analysis_path", "reference_frame_review_path", "mode", "profile", "target_duration_seconds", "idea", "reference_part", "reference_start"}
        if set(params) - {"workspace_root", "section"} - reference_keys:
            raise BlueprintError("OpenMontage guidance accepts only section and documented reference inputs")
        extras = set(params) & reference_keys
        if extras and params["section"] != "reference":
            raise BlueprintError("reference inputs require the reference guidance section")
        part = params.get("reference_part", "overview")
        result = project_guidance(workspace, params["section"]) if not extras or part == "overview" else {"section": "reference"}
        if extras:
            from scripts.openmontage_reference import reference_context_part
            result["reference_part"] = part
            result["reference_context"] = reference_context_part(_openmontage_reference_context(params, workspace), part,
                start=params.get("reference_start"))
        return result
    if command == "prepare_openmontage_edit":
        return _prepare_openmontage_edit_command(params, workspace)
    if command == "execute_openmontage_edit":
        return _execute_openmontage_edit_command(params, workspace)
    if command == "list_openmontage_jobs":
        return _list_openmontage_jobs(params, workspace)
    if command == "list_openmontage_history":
        if set(params) != {"workspace_root"}:
            raise BlueprintError("history listing accepts only workspace_root")
        from scripts.montage_history import list_history
        return list_history(workspace)
    if command == "recover_openmontage_history":
        return _recover_openmontage_history(params, workspace)
    if command == "recover_openmontage_native_history":
        return _recover_openmontage_history(params, workspace, native=True)
    if command == "execute_openmontage_native_recovery":
        return _execute_openmontage_native_recovery(params, workspace)
    if command == "open_openmontage_working_copy":
        from scripts.openmontage_preview import run_open_working_copy
        if set(params) != {"workspace_root", "plan_path", "plan_sha256"}:
            raise BlueprintError("open working copy accepts only the exact job plan")
        with ThreadPoolExecutor(max_workers=1) as worker:
            return worker.submit(lambda: asyncio.run(run_open_working_copy(
                workspace, params["plan_path"], params["plan_sha256"]))).result()
    if command == "list_openmontage_music_library":
        from scripts.openmontage_audio import list_music_library
        if set(params) != {"workspace_root"}:
            raise BlueprintError("music discovery accepts only the fixed workspace")
        return list_music_library(workspace)
    if command == "inspect_openmontage_audio_separation_runtime":
        from scripts.openmontage_audio_separation import inspect_runtime
        if set(params) != {"workspace_root"}:
            raise BlueprintError("audio separation inspection accepts only the fixed workspace")
        return inspect_runtime(workspace)
    if command == "prepare_openmontage_audio_separation_runtime":
        from scripts.openmontage_audio_separation import setup_runtime, inspect_runtime
        if set(params) != {"workspace_root", "base_python", "allow_downloads"}:
            raise BlueprintError("audio separation setup accepts only workspace, selected Python and download confirmation")
        setup_runtime(workspace, Path(params["base_python"]), allow_downloads=params["allow_downloads"])
        return inspect_runtime(workspace)
    if command == "search_openmontage_music":
        from scripts.openmontage_music_search import search_music
        if set(params) != {"workspace_root", "query", "min_duration", "max_duration"}:
            raise BlueprintError("music search accepts only query and duration range")
        return search_music(workspace, params["query"], params["min_duration"], params["max_duration"])
    if command == "download_openmontage_music":
        from scripts.openmontage_music_search import download_music
        if set(params) != {"workspace_root", "search_id", "track_id", "rights_confirmed"}:
            raise BlueprintError("music download accepts only stored search/track identities and confirmation")
        return download_music(workspace, params["search_id"], params["track_id"], params["rights_confirmed"])
    if command == "new_openmontage_music_version":
        from scripts.openmontage_revision import run_music_version
        if set(params) != {"workspace_root", "plan_path", "plan_sha256"}:
            raise BlueprintError("music version accepts only the exact exported job plan")
        with ThreadPoolExecutor(max_workers=1) as worker:
            return worker.submit(lambda: asyncio.run(run_music_version(
                workspace, params["plan_path"], params["plan_sha256"]))).result()
    if command == "inspect_openmontage_source_color":
        from scripts.openmontage_source_color_job import run_source_color_inspection
        if set(params) != {"workspace_root", "plan_path", "plan_sha256"}:
            raise BlueprintError("source color inspection accepts only the exact assembled job plan")
        with ThreadPoolExecutor(max_workers=1) as worker:
            return worker.submit(lambda: asyncio.run(run_source_color_inspection(
                workspace, params["plan_path"], params["plan_sha256"]))).result()
    if command == "prepare_openmontage_source_color":
        from scripts.openmontage_source_color_preparation import run_source_color_preparation
        required = {"workspace_root", "plan_path", "plan_sha256", "inspection_receipt_path"}
        if not required <= set(params) <= required | {"look"} or params.get("look") not in (None, "natural_sdr", "technical_sdr"):
            raise BlueprintError("source color preparation accepts only its exact job and inspection receipt")
        with ThreadPoolExecutor(max_workers=1) as worker:
            return worker.submit(lambda: asyncio.run(run_source_color_preparation(
                workspace, params["plan_path"], params["plan_sha256"], params["inspection_receipt_path"],
                look=params.get("look")))).result()
    if command == "execute_openmontage_source_color":
        if set(params) != {"workspace_root", "plan_path", "plan_sha256", "prepared_receipt_path"}:
            raise BlueprintError("source color execution accepts only its exact job and prepared receipt")
        from scripts.openmontage_source_color_execution import run_source_color_execution
        with ThreadPoolExecutor(max_workers=1) as worker:
            return worker.submit(lambda: asyncio.run(run_source_color_execution(
                workspace, params["plan_path"], params["plan_sha256"], params["prepared_receipt_path"]))).result()
    if command == "resume_openmontage_source_color":
        if set(params) != {"workspace_root", "plan_path", "plan_sha256"}:
            raise BlueprintError("source color recovery accepts only its exact task plan and SHA")
        from scripts.resolve_color_recovery_publication import resume_interrupted_color
        from scripts.resolve_applied_color_continuation import applied_color_advice, continue_applied_color
        from scripts.resolve_original_color_checkpoint import continue_original_color_checkpoint, resumable_original_color_archive
        archive = resumable_original_color_archive(Path(params['plan_path']).parent, params['plan_sha256'])
        with ThreadPoolExecutor(max_workers=1) as worker:
            if archive is not None:
                return worker.submit(lambda: asyncio.run(continue_original_color_checkpoint(
                    workspace, params['plan_path'], params['plan_sha256'], archive))).result()
            if applied_color_advice(Path(params['plan_path']).parent, params['plan_sha256']):
                return worker.submit(lambda: asyncio.run(continue_applied_color(
                    workspace, params['plan_path'], params['plan_sha256']))).result()
            return worker.submit(lambda: asyncio.run(resume_interrupted_color(
                workspace, params["plan_path"], params["plan_sha256"]))).result()
    if command == "prepare_openmontage_color_balance":
        from scripts.openmontage_color_balance import prepare_color_balance
        if set(params) != {"workspace_root", "plan_path", "plan_sha256", "cloud_images_approved"}:
            raise BlueprintError("曝光匹配需要当前技术基线任务和图片请求许可。")
        with ThreadPoolExecutor(max_workers=1) as worker:
            return worker.submit(lambda: asyncio.run(prepare_color_balance(workspace, params['plan_path'],
                params['plan_sha256'], cloud_images_approved=params['cloud_images_approved']))).result()
    if command == "apply_openmontage_color_balance":
        from scripts.resolve_color_balance_backend import execute_color_balance
        if set(params) != {"workspace_root", "plan_path", "plan_sha256", "prepared_receipt_path"}:
            raise BlueprintError("写入曝光匹配需要当前任务和对应准备记录。")
        with ThreadPoolExecutor(max_workers=1) as worker:
            return worker.submit(lambda: asyncio.run(execute_color_balance(workspace, params['plan_path'],
                params['plan_sha256'], params['prepared_receipt_path']))).result()
    if command == "check_openmontage_color_balance":
        from scripts.resolve_color_balance_backend import check_balance_response
        if set(params) != {"workspace_root", "plan_path", "plan_sha256"}:
            raise BlueprintError("核对曝光匹配需要当前任务和计划哈希。")
        with ThreadPoolExecutor(max_workers=1) as worker:
            return worker.submit(lambda: asyncio.run(check_balance_response(workspace, params['plan_path'],
                params['plan_sha256']))).result()
    if command == "revise_openmontage_color_balance":
        from scripts.resolve_color_balance_backend import revise_balance_exposure
        if set(params) != {"workspace_root", "plan_path", "plan_sha256"}:
            raise BlueprintError("修订曝光匹配需要当前任务及已核验的原生响应。")
        with ThreadPoolExecutor(max_workers=1) as worker:
            return worker.submit(lambda: asyncio.run(revise_balance_exposure(workspace, params['plan_path'],
                params['plan_sha256']))).result()
    if command == "review_openmontage_color_balance":
        from scripts.resolve_color_balance_backend import review_balance_gain
        if set(params) != {"workspace_root", "plan_path", "plan_sha256", "cloud_images_approved"}:
            raise BlueprintError("匹配前后图检需要当前任务和图片请求许可。")
        with ThreadPoolExecutor(max_workers=1) as worker:
            return worker.submit(lambda: asyncio.run(review_balance_gain(workspace, params['plan_path'],
                params['plan_sha256'], cloud_images_approved=params['cloud_images_approved']))).result()
    if command in {"prepare_openmontage_creative_finishing", "apply_openmontage_creative_finishing"}:
        from scripts.openmontage_creative_finishing import apply_creative_finishing, prepare_creative_finishing
        from scripts.openmontage_preview import load_job
        required={"workspace_root", "plan_path", "plan_sha256"}
        if not required <= set(params) <= required|{"cloud_images_approved", "texture_policy"}:
            raise BlueprintError("创意调色需要当前已匹配的任务及计划哈希。")
        _,plan,_=load_job(workspace,params['plan_path'],params['plan_sha256'])
        preparing=command=='prepare_openmontage_creative_finishing'
        hdr=plan.get('finishing_intent',{}).get('delivery')=='dolby_vision'
        kwargs={}
        if "cloud_images_approved" in params:
            if not (hdr and preparing and type(params["cloud_images_approved"]) is bool):
                raise BlueprintError("Flash 图片许可只用于 HDR 风格准备。")
            kwargs["cloud_images_approved"]=params["cloud_images_approved"]
        if "texture_policy" in params:
            if hdr or not preparing:
                raise BlueprintError("胶片颗粒只能在准备 SDR 创意调色时选择。")
            from scripts.openmontage_style import validate_texture_policy
            kwargs["texture_policy"]=validate_texture_policy(params["texture_policy"])
        if hdr:
            from scripts.resolve_hdr_managed_creative import apply_hdr_creative,prepare_hdr_creative
            operation=prepare_hdr_creative if preparing else apply_hdr_creative
        else:
            operation=prepare_creative_finishing if preparing else apply_creative_finishing
        with ThreadPoolExecutor(max_workers=1) as worker:
            return worker.submit(lambda: asyncio.run(operation(workspace, params['plan_path'],
                params['plan_sha256'],**kwargs))).result()
    if command == "review_openmontage_creative_finishing":
        from scripts.openmontage_creative_review import review_creative_finishing
        from scripts.openmontage_preview import load_job
        if set(params) != {"workspace_root", "plan_path", "plan_sha256", "cloud_images_approved"}:
            raise BlueprintError("创意调色图检需要当前任务和图片许可。")
        _,plan,_=load_job(workspace,params['plan_path'],params['plan_sha256'])
        operation=review_creative_finishing
        if plan.get('finishing_intent',{}).get('delivery')=='dolby_vision':
            from scripts.resolve_hdr_managed_creative import review_hdr_creative
            operation=review_hdr_creative
        with ThreadPoolExecutor(max_workers=1) as worker:
            return worker.submit(lambda: asyncio.run(operation(workspace, params['plan_path'],
                params['plan_sha256'], cloud_images_approved=params['cloud_images_approved']))).result()
    if command == "publish_openmontage_creative_delivery":
        from scripts.openmontage_creative_publication import publish_creative_job
        if set(params) != {"workspace_root", "plan_path", "plan_sha256"}:
            raise BlueprintError("发布创意调色交付需要当前技术任务和计划哈希。")
        with ThreadPoolExecutor(max_workers=1) as worker:
            return worker.submit(lambda: asyncio.run(publish_creative_job(
                workspace, params['plan_path'], params['plan_sha256']))).result()
    if command in {"render_openmontage_hdr_pq_review","reconcile_openmontage_hdr_pq_queue"}:
        from scripts.openmontage_hdr_technical import MANAGED_POINTER
        from scripts.resolve_hdr_managed_review import reconcile_hdr_managed_queue, render_hdr_managed_review
        from scripts.resolve_hdr_pq_review_backend import reconcile_hdr_pq_queue, render_hdr_pq_review
        if set(params) != {"workspace_root", "plan_path", "plan_sha256"}:
            raise BlueprintError("HDR PQ 核验需要当前任务和计划哈希。")
        managed=os.path.lexists(Path(params['plan_path']).parent/MANAGED_POINTER)
        if command=="reconcile_openmontage_hdr_pq_queue":
            operation=reconcile_hdr_managed_queue if managed else reconcile_hdr_pq_queue
        else:
            operation=render_hdr_managed_review if managed else render_hdr_pq_review
        with ThreadPoolExecutor(max_workers=1) as worker:
            result = worker.submit(lambda: asyncio.run(operation(
                workspace, params['plan_path'], params['plan_sha256']))).result()
        if command=="reconcile_openmontage_hdr_pq_queue" and not managed:
            return {key:result[key] for key in ('status','timeline_id','new_job_creates','new_render_starts',
                                               'receipt_path','output_path','reference_white_verified') if key in result}
        return result
    if command == "apply_openmontage_hdr_technical_candidates":
        from scripts.openmontage_hdr_technical import MANAGED_POINTER
        from scripts.resolve_hdr_managed_work import apply_hdr_managed_work
        from scripts.resolve_hdr_technical_backend import apply_hdr_technical_candidates
        if set(params) != {"workspace_root", "plan_path", "plan_sha256"}:
            raise BlueprintError("HDR 原生核验需要当前任务和计划哈希。")
        apply=apply_hdr_managed_work if os.path.lexists(Path(params['plan_path']).parent/MANAGED_POINTER) else apply_hdr_technical_candidates
        with ThreadPoolExecutor(max_workers=1) as worker:
            return worker.submit(lambda: asyncio.run(apply(
                workspace, params['plan_path'], params['plan_sha256']))).result()
    if command == "revise_openmontage_hdr_pq_peak":
        from scripts.resolve_hdr_managed_review import revise_hdr_managed_peak
        if set(params) != {"workspace_root", "plan_path", "plan_sha256"}:
            raise BlueprintError("HDR 高光修正需要当前任务和计划哈希。")
        with ThreadPoolExecutor(max_workers=1) as worker:
            return worker.submit(lambda: asyncio.run(revise_hdr_managed_peak(
                workspace, params['plan_path'], params['plan_sha256']))).result()
    if command == "prepare_openmontage_hdr_technical_candidates":
        from scripts.openmontage_hdr_technical import prepare_hdr_managed_plan
        if set(params) != {"workspace_root", "plan_path", "plan_sha256"}:
            raise BlueprintError("HDR 转换候选需要当前任务和计划哈希。")
        with ThreadPoolExecutor(max_workers=1) as worker:
            return worker.submit(lambda: asyncio.run(prepare_hdr_managed_plan(
                workspace, params['plan_path'], params['plan_sha256']))).result()
    if command == "analyze_openmontage_hdr_creative_dolby":
        from scripts.resolve_hdr_managed_creative import analyze_hdr_creative_dolby
        if set(params) != {"workspace_root", "plan_path", "plan_sha256"}:
            raise BlueprintError("Dolby Vision 分析需要当前任务和计划哈希。")
        with ThreadPoolExecutor(max_workers=1) as worker:
            return worker.submit(lambda: asyncio.run(analyze_hdr_creative_dolby(
                workspace, params["plan_path"], params["plan_sha256"]))).result()
    if command == "export_openmontage_hdr_master":
        from scripts.resolve_hdr_managed_creative import export_hdr_master
        if set(params) != {"workspace_root", "plan_path", "plan_sha256"}:
            raise BlueprintError("HDR 母版导出需要当前任务和计划哈希。")
        return export_hdr_master(workspace,params["plan_path"],params["plan_sha256"])
    if command == "confirm_openmontage_hdr_master":
        from scripts.resolve_hdr_managed_creative import confirm_hdr_master
        if set(params) != {"workspace_root", "plan_path", "plan_sha256", "receipt_path", "review"}:
            raise BlueprintError("HDR 播放确认需要当前任务、母版回执和实际播放记录。")
        return confirm_hdr_master(workspace,params["plan_path"],params["plan_sha256"],params["receipt_path"],params["review"])
    if command == "export_openmontage_compact_delivery":
        from scripts.openmontage_compact_export import export_compact_delivery
        if set(params) != {"workspace_root", "plan_path", "plan_sha256"}:
            raise BlueprintError("H.265 交付需要当前任务和计划哈希。")
        return export_compact_delivery(workspace,params["plan_path"],params["plan_sha256"])
    if command == "inspect_openmontage_hdr_managed_plan":
        from scripts.resolve_hdr_managed_work import hdr_managed_stage
        from scripts.openmontage_preview import load_job
        if set(params) != {"workspace_root", "plan_path", "plan_sha256"}:
            raise BlueprintError("HDR 方案核验需要当前任务和计划哈希。")
        job,plan,receipt=load_job(workspace,params['plan_path'],params['plan_sha256'])
        return {'job_id':job.name,'plan_path':str(job/'assembly-plan.json'),'plan_sha256':plan['plan_sha256'],
                **hdr_managed_stage(job,plan,receipt,plan['plan_sha256'])}
    if command == "inspect_openmontage_creative_delivery_inputs":
        from scripts.openmontage_creative_review import bind_creative_delivery_inputs
        if set(params) != {"workspace_root", "plan_path", "plan_sha256"}:
            raise BlueprintError("创意版本交付检查需要指定技术任务和计划哈希。")
        with ThreadPoolExecutor(max_workers=1) as worker:
            inputs = worker.submit(lambda: asyncio.run(bind_creative_delivery_inputs(
                workspace, params['plan_path'], params['plan_sha256']))).result()
        return {"status": "creative_delivery_inputs_checked", "timeline_id": inputs["roles"]["child"],
                "execution_sha256": inputs["execution_sha256"], "picture_review": inputs["picture_review"],
                "grade_count": len(inputs["grade_exports"]), "frame_count": len(inputs["after_frames"])}
    if command == "prepare_openmontage_style":
        from scripts.openmontage_style import (run_style_preparation, validate_framing_policy, UNIFORM_FRAMING,
            validate_texture_policy, NO_TEXTURE)
        required = {"workspace_root", "plan_path", "plan_sha256"}
        if not required <= set(params) or set(params) - required - {"framing_policy", "texture_policy"}:
            raise BlueprintError("style preparation accepts only the exact reference job plan")
        framing_policy = validate_framing_policy(params.get("framing_policy", UNIFORM_FRAMING))
        texture_policy = validate_texture_policy(params.get("texture_policy", NO_TEXTURE))
        with ThreadPoolExecutor(max_workers=1) as worker:
            return worker.submit(lambda: asyncio.run(run_style_preparation(
                workspace, params["plan_path"], params["plan_sha256"],
                framing_policy=framing_policy, texture_policy=texture_policy))).result()
    if command in {"inspect_openmontage_effects", "prepare_openmontage_effects", "execute_openmontage_effects"}:
        from scripts.openmontage_effects import run_dissolve_inspection, run_dissolve_preparation, run_dissolve_execution
        option = {"inspect_openmontage_effects": "duration_frames", "prepare_openmontage_effects": "requests",
                  "execute_openmontage_effects": "effects_receipt_path"}[command]
        if set(params) != {"workspace_root", "plan_path", "plan_sha256", option}:
            raise BlueprintError("effects accept only the exact job and explicit transition option")
        operation = {"inspect_openmontage_effects": run_dissolve_inspection,
            "prepare_openmontage_effects": run_dissolve_preparation, "execute_openmontage_effects": run_dissolve_execution}[command]
        with ThreadPoolExecutor(max_workers=1) as worker:
            return worker.submit(lambda: asyncio.run(operation(
                workspace, params["plan_path"], params["plan_sha256"], params[option]))).result()
    if command in {"inspect_openmontage_retimes", "prepare_openmontage_retimes", "execute_openmontage_retimes"}:
        from scripts.openmontage_retime_job import run_retime_inspection, run_retime_preparation, run_retime_execution
        option = {"inspect_openmontage_retimes": None, "prepare_openmontage_retimes": "requests",
                  "execute_openmontage_retimes": "retime_receipt_path"}[command]
        expected = {"workspace_root", "plan_path", "plan_sha256"} | ({option} if option else set())
        if set(params) != expected:
            raise BlueprintError("speed commands accept only the exact job and explicit curve option")
        operation = {"inspect_openmontage_retimes": run_retime_inspection,
            "prepare_openmontage_retimes": run_retime_preparation, "execute_openmontage_retimes": run_retime_execution}[command]
        arguments = (workspace, params["plan_path"], params["plan_sha256"]) + ((params[option],) if option else ())
        with ThreadPoolExecutor(max_workers=1) as worker:
            return worker.submit(lambda: asyncio.run(operation(*arguments))).result()
    if command == "reject_openmontage_style":
        from scripts.openmontage_style import reject_style
        if set(params) != {"workspace_root", "plan_path", "plan_sha256", "observation"}:
            raise BlueprintError("style rejection accepts only the exact job and visible observation")
        return reject_style(workspace, params["plan_path"], params["plan_sha256"], params["observation"])
    if command in {"execute_openmontage_style", "new_openmontage_style_variant_after_failure", "new_openmontage_style_variant_after_completion"}:
        from scripts.openmontage_style import run_style_execution
        if set(params) != {"workspace_root", "plan_path", "plan_sha256", "style_receipt_path"}:
            raise BlueprintError("style execution accepts only the exact job and prepared style receipt")
        with ThreadPoolExecutor(max_workers=1) as worker:
            return worker.submit(lambda: asyncio.run(run_style_execution(
                workspace, params["plan_path"], params["plan_sha256"], params["style_receipt_path"],
                new_variant_after_failure=command == "new_openmontage_style_variant_after_failure",
                new_variant_after_completion=command == "new_openmontage_style_variant_after_completion"))).result()
    if command == "prepare_openmontage_reference_music":
        from scripts.openmontage_audio import prepare_reference_music
        required = {"workspace_root", "plan_path", "plan_sha256", "rights_confirmed", "options"}
        if not required <= set(params) or set(params) - required - {"remove_vocals"}:
            raise BlueprintError("reference music accepts only the exact job, permission confirmation and music options")
        if "remove_vocals" in params:
            return prepare_reference_music(workspace, params["plan_path"], params["plan_sha256"],
                                           params["rights_confirmed"], params["options"], remove_vocals=params["remove_vocals"])
        return prepare_reference_music(workspace, params["plan_path"], params["plan_sha256"], params["rights_confirmed"], params["options"])
    if command == "prepare_openmontage_music":
        from scripts.openmontage_audio import prepare_music
        if set(params) != {"workspace_root", "plan_path", "plan_sha256", "music_path", "options"}:
            raise BlueprintError("music preparation accepts only the exact job and local music options")
        return prepare_music(workspace, params["plan_path"], params["plan_sha256"], params["music_path"], params["options"])
    if command == "prepare_openmontage_energy_rhythm":
        from scripts.openmontage_rhythm import prepare_energy_rhythm
        if set(params) != {"workspace_root", "plan_path", "plan_sha256", "music_receipt_path"}:
            raise BlueprintError("energy rhythm accepts only the exact job and prepared music receipt")
        return prepare_energy_rhythm(workspace, params["plan_path"], params["plan_sha256"],
            params["music_receipt_path"], lambda inputs: _prepare_openmontage_edit_command(inputs, workspace))
    if command == "prepare_openmontage_beat_rhythm":
        from scripts.openmontage_rhythm import prepare_beat_rhythm
        if set(params) != {"workspace_root", "plan_path", "plan_sha256", "music_receipt_path"}:
            raise BlueprintError("beat rhythm accepts only the exact job and prepared music receipt")
        return prepare_beat_rhythm(workspace, params["plan_path"], params["plan_sha256"],
            params["music_receipt_path"], lambda inputs: _prepare_openmontage_edit_command(inputs, workspace))
    if command == "reconcile_openmontage_delivery_settings":
        from scripts.resolve_delivery_restart import recover_delivery_settings
        if set(params) != {"workspace_root", "plan_path", "plan_sha256"}:
            raise BlueprintError("delivery settings recovery accepts only the exact task plan and SHA")
        with ThreadPoolExecutor(max_workers=1) as worker:
            return _bounded_recovery_result(worker.submit(lambda: asyncio.run(recover_delivery_settings(
                workspace, params["plan_path"], params["plan_sha256"]))).result())
    if command == "reconcile_openmontage_delivery_start":
        from scripts.resolve_delivery_start_restart import recover_delivery_start
        if set(params) != {"workspace_root", "plan_path", "plan_sha256"}:
            raise BlueprintError("delivery start recovery accepts only the exact task plan and SHA")
        with ThreadPoolExecutor(max_workers=1) as worker:
            return _bounded_recovery_result(worker.submit(lambda: asyncio.run(recover_delivery_start(
                workspace, params["plan_path"], params["plan_sha256"]))).result())
    if command == "reconcile_openmontage_completed_delivery":
        from scripts.resolve_completed_delivery import reconcile_completed_delivery
        if set(params) != {"workspace_root", "plan_path", "plan_sha256"}:
            raise BlueprintError("completed delivery recovery accepts only exact plan and SHA")
        with ThreadPoolExecutor(max_workers=1) as worker:
            return worker.submit(lambda: asyncio.run(reconcile_completed_delivery(
                workspace, params["plan_path"], params["plan_sha256"]))).result()
    if command == "reconcile_openmontage_music":
        from scripts.resolve_music_reconciliation_publication import reconcile_music
        if set(params) != {"workspace_root", "plan_path", "plan_sha256"}:
            raise BlueprintError("music reconciliation accepts only the exact task plan and SHA")
        with ThreadPoolExecutor(max_workers=1) as worker:
            return _bounded_recovery_result(worker.submit(lambda: asyncio.run(reconcile_music(
                workspace, params["plan_path"], params["plan_sha256"]))).result())
    if command == "apply_openmontage_music":
        from scripts.openmontage_audio import apply_music
        if set(params) != {"workspace_root", "plan_path", "plan_sha256", "music_receipt_path"}:
            raise BlueprintError("music import accepts only the exact job and prepared soundtrack receipt")
        with ThreadPoolExecutor(max_workers=1) as worker:
            return worker.submit(lambda: asyncio.run(apply_music(
                workspace, params["plan_path"], params["plan_sha256"], params["music_receipt_path"]))).result()
    if command == "reinspect_openmontage_music":
        from scripts.openmontage_audio_recovery import reinspect_music
        if set(params) != {"workspace_root", "plan_path", "plan_sha256", "failed_receipt_path"}:
            raise BlueprintError("music recovery requires the exact job and failed import receipt")
        with ThreadPoolExecutor(max_workers=1) as worker:
            return worker.submit(lambda: asyncio.run(reinspect_music(
                workspace, params["plan_path"], params["plan_sha256"], params["failed_receipt_path"]))).result()
    if command == "inspect_openmontage_picture":
        return _preview_openmontage_command(params, workspace, "frames")
    if command == "render_openmontage_preview":
        return _preview_openmontage_command(params, workspace, "render")
    if command == "render_openmontage_final":
        from scripts.openmontage_preview import run_final_render
        if set(params) != {"workspace_root", "plan_path", "plan_sha256", "audio_mode"}:
            raise BlueprintError("final render accepts only the exact job and explicit audio mode")
        with ThreadPoolExecutor(max_workers=1) as worker:
            return worker.submit(lambda: asyncio.run(run_final_render(
                workspace, params["plan_path"], params["plan_sha256"], params["audio_mode"]))).result()
    if command == "commit_openmontage_final_review":
        from scripts.openmontage_preview import commit_final_review
        if set(params) != {"workspace_root", "plan_path", "plan_sha256", "render_receipt_path", "review"}:
            raise BlueprintError("final confirmation requires the current render and explicit playback observation")
        return commit_final_review(workspace, params["plan_path"], params["plan_sha256"],
            params["render_receipt_path"], params["review"])
    if command == "reinspect_openmontage_final":
        from scripts.openmontage_preview import run_final_reinspection
        if set(params) != {"workspace_root", "plan_path", "plan_sha256", "render_receipt_path"}:
            raise BlueprintError("reinspection accepts only the current job and completed render receipt")
        with ThreadPoolExecutor(max_workers=1) as worker:
            return worker.submit(lambda: asyncio.run(run_final_reinspection(
                workspace, params["plan_path"], params["plan_sha256"], params["render_receipt_path"]))).result()
    if command == "review_openmontage_picture_ai":
        from scripts.openmontage_picture_ai import review_picture
        if set(params) != {"workspace_root", "plan_path", "plan_sha256", "frame_capture_receipt", "cloud_images_approved"}:
            raise BlueprintError("AI picture inspection requires the current capture and explicit cloud-image consent")
        return review_picture(workspace, params["plan_path"], params["plan_sha256"],
            params["frame_capture_receipt"], cloud_images_approved=params["cloud_images_approved"])
    if command == "adopt_openmontage_picture_ai":
        from scripts.openmontage_picture_ai import accepted_ai_reviews
        from scripts.openmontage_preview import commit_picture_review
        if set(params) != {"workspace_root", "plan_path", "plan_sha256", "ai_report_path"}:
            raise BlueprintError("AI picture adoption requires the current saved report; caller observations are not accepted")
        reviews = accepted_ai_reviews(workspace, params["plan_path"], params["plan_sha256"], params["ai_report_path"])
        with ThreadPoolExecutor(max_workers=1) as worker:
            return worker.submit(lambda: asyncio.run(commit_picture_review(workspace, params["plan_path"],
                params["plan_sha256"], reviews, ai_report_path=params["ai_report_path"]))).result()
    if command == "commit_openmontage_picture_review":
        from scripts.openmontage_preview import commit_picture_review
        if set(params) != {"workspace_root", "plan_path", "plan_sha256", "reviews"}:
            raise BlueprintError("picture confirmation requires the exact job and frame observations")
        with ThreadPoolExecutor(max_workers=1) as worker:
            return worker.submit(lambda: asyncio.run(commit_picture_review(
                workspace, params["plan_path"], params["plan_sha256"], params["reviews"]))).result()
    if command == "execute_direct_v2_edit":
        return _execute_direct_v2_edit_command(params, workspace)
    if command == "import_candidate_vision_result":
        return _import_candidate_vision_result_command(params, workspace)
    if command == "attach_phase17_review":
        workspace, path, manifest = _load(params)
        if manifest["next_action"] != "attach_phase17_strict_review":
            raise BlueprintError("Phase 17 review import is not the current legal action")
        _, review_bundle = _safe_json_file(params.get("review_bundle_path"), workspace, "review_bundle_path")
        _phase17_bundle_batches(review_bundle)
        updated = attach_phase17_review(manifest, review_bundle)
        save_production_run(path, updated)
        return _summary(resume_production_run(path), path)
    if command == "preview_phase17_review_bundle":
        workspace, path, manifest = _load(params)
        if manifest["next_action"] != "attach_phase17_strict_review":
            raise BlueprintError("Phase 17 review preview is not the current legal action")
        _, review_bundle = _safe_json_file(params.get("review_bundle_path"), workspace, "review_bundle_path")
        _phase17_bundle_batches(review_bundle)
        updated = attach_phase17_review(manifest, review_bundle)
        return {"review_workbench": _phase17_review_workbench(manifest, review_bundle, updated), "summary": _summary(manifest, path)}
    if command == "build_phase18a_bootstrap_handoff":
        workspace, path, manifest = _load(params)
        _require_production(manifest)
        handoff = build_phase18a_bootstrap_handoff(manifest)
        return {"handoff": handoff, "summary": _summary(manifest, path)}
    if command == "build_phase18a_duplicate_handoff":
        workspace, path, manifest = _load(params)
        _require_production(manifest)
        preflight_execution = params.get("preflight_execution")
        if not isinstance(preflight_execution, dict):
            raise BlueprintError("preflight_execution must be the App-captured bootstrap result object")
        handoff = build_phase18a_duplicate_handoff(manifest, preflight_execution)
        return {"handoff": handoff, "summary": _summary(manifest, path)}
    if command == "complete_phase18a_live_bootstrap":
        workspace, path, manifest = _load(params)
        _require_production(manifest)
        preflight_execution = params.get("preflight_execution")
        duplicate_execution = params.get("duplicate_execution")
        if not isinstance(preflight_execution, dict) or not isinstance(duplicate_execution, dict):
            raise BlueprintError("complete live bootstrap requires App-captured preflight and duplicate result objects")
        updated = prepare_phase18a_from_live_bootstrap(manifest, preflight_execution, duplicate_execution)
        save_production_run(path, updated)
        resumed = resume_production_run(path)
        return {"handoff": build_phase18a_live_handoff(resumed), "summary": _summary(resumed, path)}
    if command == "prepare_phase18a_dry_run":
        workspace, path, manifest = _load(params)
        if manifest["next_action"] != "attach_phase18a_execution_artifacts":
            raise BlueprintError("Phase 18A dry-run prepare requires the exact attach_phase18a_execution_artifacts boundary")
        if any(row.get("state") == "attached" for row in manifest["stages"]["phase18a"]["artifacts"]):
            raise BlueprintError("Phase 18A already has attached artifacts; dry-run prepare must not run twice")
        _, media_inventory = _safe_json_file(params.get("media_inventory_path"), workspace, "media_inventory_path")
        updated = prepare_phase18a_dry_run(manifest, media_inventory)
        save_production_run(path, updated)
        return _summary(resume_production_run(path), path)
    if command == "build_phase18a_live_handoff":
        workspace, path, manifest = _load(params)
        _require_production(manifest)
        handoff = build_phase18a_live_handoff(manifest)
        return {"handoff": handoff, "summary": _summary(manifest, path)}
    if command == "build_phase18a_picture_capture_handoff":
        return _build_phase18a_picture_capture_command(params, workspace)
    if command == "complete_phase18a_picture_capture":
        return _complete_phase18a_picture_capture_command(params, workspace)
    if command == "import_phase18a_geometry_result":
        return _import_phase18a_geometry_result_command(params, workspace)
    if command == "complete_phase18a_picture_repairs":
        return _complete_phase18a_picture_repairs_command(params, workspace)
    if command == "import_phase18a_live_result":
        workspace, path, manifest = _load(params)
        _require_production(manifest)
        _, result_bundle = _safe_json_file(params.get("result_bundle_path"), workspace, "result_bundle_path")
        updated = import_phase18a_live_execution_result(manifest, result_bundle)
        save_production_run(path, updated)
        return _summary(resume_production_run(path), path)
    if command == "build_phase18b1_review_handoff":
        return _build_phase18b1_review_command(params, workspace)
    if command == "complete_phase18b1_live_execution":
        return _complete_phase18b1_review_command(params, workspace)
    if command == "build_phase18b2_prepare_handoff":
        return _build_phase18b2_prepare_command(params, workspace)
    if command == "complete_phase18b2_prepare":
        return _complete_phase18b2_prepare_command(params, workspace)
    if command == "complete_phase18b2_grade_execution":
        return _complete_phase18b2_grade_command(params, workspace)
    if command == "import_phase18b2_visual_result":
        return _import_phase18b2_visual_command(params, workspace)
    if command == "prepare_phase18b_delivery_profile":
        return _prepare_phase18b_delivery_profile_command(params, workspace)
    if command == "build_phase18b_delivery_live_handoff":
        return _build_phase18b_delivery_handoff_command(params, workspace)
    if command == "complete_phase18b_delivery_live_execution":
        return _complete_phase18b_delivery_command(params, workspace)
    if command in {"preview_phase18b1_bundle", "import_phase18b1_bundle"}:
        return _phase18b1_bundle_command(command, params, workspace)
    if command in {"preview_phase18b2_bundle", "import_phase18b2_bundle"}:
        return _phase18b2_bundle_command(command, params, workspace)
    if command in {"preview_delivery_bundle", "import_delivery_bundle"}:
        return _delivery_bundle_command(command, params, workspace)
    if command in {"create_idea_run", "create_artifact_run"}:
        run_root = _safe_run_root(params.get("run_root"), workspace, create=True)
        inventory, inventory_source = _inventory_from_params(params, workspace, run_root)
        if command == "create_idea_run":
            profile = params.get("profile")
            duration = _finite_duration(params.get("target_duration_seconds"))
            brief = _build_idea_brief(params.get("idea"), profile, duration)
            entry = {"brief": brief}
            mode = "create"
        else:
            mode = params.get("mode")
            profile = params.get("profile")
            if mode not in {"create", "discover", "remake", "hybrid"} or profile not in PROFILES:
                raise BlueprintError("create_artifact_run requires a supported mode and profile")
            route(mode, profile)
            _, entry = _safe_json_file(params.get("entry_path"), workspace, "entry_path")
        run_id = params.get("run_id")
        if run_id is None:
            run_id = "run-" + uuid.uuid4().hex
        elif not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
            raise BlueprintError("run_id is invalid")
        manifest = create_production_run(str(run_root), run_id=run_id, mode=mode, production_profile=profile, entry_artifact=entry, inventory=inventory, execution_context="production")
        path = _run_path(run_root, run_id)
        resumed = resume_production_run(path)
        if resumed["next_action"] != "await_approval:intake":
            raise BlueprintError(f"{mode} run must stop at await_approval:intake")
        result = _summary(resumed, path)
        result["inventory_source"] = inventory_source
        return result
    if command == "analyze_reference_video":
        return _analyze_reference_video_command(params, workspace)
    if command == "inspect_retrieval_v2_delivery":
        return _inspect_retrieval_v2_delivery_command(params)
    if command == "search_retrieval_v2":
        return _search_retrieval_v2_command(params)
    if command == "match_production_media_scope":
        if set(params) != {"workspace_root", "media_root"}:
            raise BlueprintError("自动匹配素材只接受当前工作区和素材文件夹。")
        return _match_production_media_scope(_safe_explicit_workspace(params.get("workspace_root")), params["media_root"])
    if command == "bind_local_production_source":
        if set(params) != {"workspace_root", "media_root"}:
            raise BlueprintError("local source binding requires only workspace_root and media_root")
        workspace = _safe_explicit_workspace(params.get("workspace_root"))
        pointer, _, _ = _local_semantic_pointer(workspace)
        from scripts.openmontage_local_index import active_local_binding, require_indexed_media_in_scope
        identity = active_local_binding(pointer, params.get("media_root"))
        require_indexed_media_in_scope(identity)
        return {"workspace": str(workspace), **{key: identity[key] for key in (
            "database_path", "contract_path", "database_sha256", "contract_sha256", "media_root")}}
    if command == "search_local_semantic_index":
        return _search_local_semantic_command(params)
    if command == "prepare_local_candidate_review_handoff":
        return _prepare_local_candidate_review_handoff_command(params, workspace)
    if command == "inspect_local_candidate_native_v9_coverage":
        return _inspect_local_candidate_native_v9_coverage_command(params, workspace)
    if command == "inspect_reference_analysis":
        return _inspect_reference_analysis_command(params, workspace)
    if command == "find_reference_analysis":
        return _find_reference_analysis_command(params, workspace)
    if command == "prepare_reference_vision_job":
        return _prepare_reference_vision_job_command(params, workspace)
    if command == "import_reference_vision_result":
        return _import_reference_vision_result_command(params, workspace)
    if command == "commit_reference_frame_review":
        return _commit_reference_frame_review_command(params, workspace)
    if command == "inspect_reference_frame_review":
        return _inspect_reference_frame_review_command(params, workspace)
    if command == "create_reference_run":
        return _create_reference_run_command(params, workspace)
    if command == "list_discover_directions":
        run_root = _safe_run_root(params.get("run_root"), workspace, create=True)
        profile = params.get("profile")
        if profile not in PROFILES:
            raise BlueprintError("unknown production profile")
        inventory, inventory_source = _inventory_from_params(params, workspace, run_root)
        directions = discover_directions(inventory, profile=profile, limit=_discover_limit(params.get("limit")))
        return {"directions": directions, "material_inventory_sha256": inventory["material_inventory_sha256"], "inventory_source": inventory_source}
    if command == "create_discover_run":
        run_root = _safe_run_root(params.get("run_root"), workspace, create=True)
        profile = params.get("profile")
        if profile not in PROFILES:
            raise BlueprintError("unknown production profile")
        duration = _finite_duration(params.get("target_duration_seconds"))
        inventory, inventory_source = _inventory_from_params(params, workspace, run_root)
        direction = _match_discover_direction(inventory, profile, params.get("direction_id"), params.get("material_inventory_sha256"))
        entry = _discover_entry(direction, duration, inventory)
        run_id = params.get("run_id")
        if run_id is None:
            run_id = "run-" + uuid.uuid4().hex
        elif not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
            raise BlueprintError("run_id is invalid")
        manifest = create_production_run(str(run_root), run_id=run_id, mode="discover", production_profile=profile, entry_artifact=entry, inventory=inventory, execution_context="production")
        path = _run_path(run_root, run_id)
        resumed = resume_production_run(path)
        if resumed["next_action"] != "await_approval:intake":
            raise BlueprintError("discover run must stop at await_approval:intake")
        result = _summary(resumed, path)
        result["inventory_source"] = inventory_source
        return result
    raise BlueprintError("unsupported command")


def _exception_message(exc: Exception) -> str:
    # Async MCP scopes wrap actionable errors in nested task groups. Do not hide
    # the actual failure behind 'unhandled errors in a TaskGroup'.
    if isinstance(exc, BaseExceptionGroup):
        return "; ".join(_exception_message(child) for child in exc.exceptions)
    return str(exc) or "request failed"


def handle_line(line: str) -> str:
    try:
        try:
            request = json.loads(line)
        except json.JSONDecodeError as exc:
            return _canonical(_response(False, error=_error("malformed_json", "request is not valid JSON")))
        if not isinstance(request, dict):
            raise BlueprintError("request must be a JSON object")
        result = _command(request)
        return _canonical(_response(True, result=result))
    except NativeRecoveryMediaUnavailable as exc:
        return _canonical(_response(False, error=_error("native_recovery_media_unavailable", str(exc))))
    except Exception as exc:
        code = "bridge_error" if isinstance(exc, BlueprintError) else "internal_error"
        return _canonical(_response(False, error=_error(code, _exception_message(exc))))


def main() -> int:
    # BridgeClient launches one Python process per request.  Exit immediately
    # after the first non-empty line instead of relying on stdin EOF: a GUI
    # Foundation Pipe can keep its write endpoint alive after the request has
    # been sent, which would otherwise leave this short-lived child waiting for
    # a second request until the App timeout kills it.
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            print(handle_line(line), flush=True)
        except Exception:
            print(_canonical(_response(False, error=_error("bridge_error", "request failed"))), flush=True)
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
