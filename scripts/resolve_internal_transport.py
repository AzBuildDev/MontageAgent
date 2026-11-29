"""Explicit high-level file transport; missing configuration keeps stdio intact.

This module never starts Resolve or a worker. A pinned session must already be
running inside Resolve. Transport completion is not delivery or human approval.
"""
from __future__ import annotations

import asyncio
from contextvars import ContextVar
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import sys
import time

from scripts.resolve_internal_queue import FileQueue, canonical_sha256


CONFIG_FILENAME = "resolve-internal-transport.json"
BUSINESS_TOOL = "openmontage_business"
CLIENT_CODE_FILES = (
    "scripts/resolve_completed_delivery.py",
    "scripts/resolve_pending_recovery_verify.py",
    "scripts/resolve_pending_quarantine.py",
    "scripts/resolve_capture_continuation.py",
    "scripts/resolve_pending_recovery_proof.py",
    "scripts/resolve_recovery_environment.py",
    "scripts/resolve_source_color_isolation.py",
    "scripts/resolve_offline_drx.py", "scripts/resolve_offline_drx.mjs",
    "scripts/resolve_navigation_state.py", "scripts/resolve_navigation_journal.py", "scripts/resolve_navigation_verifier.py", "scripts/resolve_navigation_native_io.py", "scripts/resolve_navigation_binding.py", "scripts/resolve_navigation_backend.py",
    "scripts/resolve_delivery_backend.py",
    "scripts/resolve_delivery_restart.py",
    "scripts/resolve_delivery_start_restart.py",
    "scripts/resolve_recovered_delivery_backend.py",
    "scripts/resolve_recovered_timeline_backend.py",
    "scripts/resolve_music_backend.py",
    "scripts/resolve_music_reconciliation.py",
    "scripts/resolve_music_reconciliation_proof.py",
    "scripts/resolve_music_reconciliation_publication.py",
    "scripts/resolve_music_publication.py",
    "scripts/resolve_internal_bootstrap.py",
    "vendor/davinci-resolve-mcp/resolve-advanced/vendor/drp-format/keyed-dict.js",
    "scripts/resolve_color_recovery_publication.py",
    "scripts/resolve_applied_color_continuation.py",
    "scripts/resolve_original_color_checkpoint.py",
    "scripts/resolve_color_checkpoint.py",
    "scripts/resolve_color_child_binding.py",
    "scripts/resolve_color_lineage.py",
    "scripts/resolve_color_file_read.py",
    "scripts/resolve_color_capture_binding.py",
    "scripts/resolve_owned_capture.py",
    "scripts/resolve_color_review_binding.py",
    "scripts/native_grade_bound_identity.mjs",
    "scripts/native_grade_body.mjs",
    "scripts/native_gain_body_read.mjs",
    "scripts/native_grade_dci.mjs",
    "scripts/resolve_dci_xml.py",
    "scripts/resolve_dci_file_verify.py",
    "scripts/source_color_template.mjs",
    "scripts/source_color_hdr_template.mjs",
    "scripts/resolve_color_apply_backend.py",
    "scripts/resolve_color_execution_backend.py",
    "scripts/openmontage_source_color_execution.py",
    "scripts/openmontage_dji_color.py",
    "scripts/openmontage_source_color_preparation.py",
    "scripts/openmontage_source_color_job.py",
    "scripts/openmontage_source_color.py",
    "scripts/openmontage_natural_color.py",
    "scripts/openmontage_color_balance.py",
    "scripts/resolve_color_balance_backend.py",
    "scripts/resolve_balance_save_recovery.py",
    "scripts/resolve_creative_apply_recovery.py",
    "scripts/resolve_gain_revision_recovery.py",
    "scripts/openmontage_creative_finishing.py",
    "scripts/openmontage_creative_review.py",
    "scripts/openmontage_hdr_technical.py",
    "scripts/resolve_hdr_technical_backend.py",
    "scripts/resolve_hdr_managed_work.py",
    "scripts/resolve_hdr_managed_review.py",
    "scripts/resolve_hdr_managed_creative.py",
    "scripts/resolve_hdr_flash.py",
    "scripts/resolve_hdr_pq_review_backend.py",
    "scripts/openmontage_hdr_pq_measurement.py",
    "scripts/openmontage_creative_publication.py",
    "scripts/source_color_registry.py",
    "scripts/source_color_receipts.py",
    "scripts/source_color_native_verify.mjs",
    "scripts/resolve_gallery_recovery.py",
    "scripts/resolve_gallery_backend.py",
    "scripts/resolve_grade_actions.py",
    "scripts/resolve_color_preparation_backend.py",
    "scripts/resolve_source_color_backend.py",
    "scripts/resolve_picture_backend.py",
    "scripts/resolve_capture_recovery.py",
    "scripts/resolve_capture_backend.py",
    "scripts/resolve_timeline_backend.py",
    "scripts/resolve_production_backend.py", "scripts/resolve_production_actions.py",
    "scripts/openmontage_resolve.py", "scripts/direct_v2_resolve.py", "scripts/openmontage_style.py",
    "scripts/resolve_task_backend.py", "scripts/resolve_connection.py",
    "scripts/resolve_backend.py", "scripts/resolve_official_mcp.py", "scripts/resolve_official_actions.py",
    "scripts/macos_app_bridge.py", "scripts/resolve_internal_transport.py",
    "scripts/resolve_internal_queue.py", "scripts/openmontage_audio.py",
    "scripts/openmontage_audio_recovery.py", "scripts/openmontage_source_clock.py",
    "scripts/openmontage_preview.py",
    "scripts/openmontage_picture_ai.py", "scripts/openmontage_rhythm_qc.py",
    "scripts/openmontage_effects.py", "scripts/openmontage_retime_job.py",
    "scripts/openmontage_revision.py", "scripts/openmontage_native_history.py",
    "scripts/resolve_internal_connection.py", "scripts/resolve_internal_instance.py",
)
_ACTION_KEYS = {
    "inspect_source_color": {"plan_path", "plan_sha256"},
    "prepare_source_color": {"plan_path", "plan_sha256", "inspection_receipt_path"},
    "apply_source_color": {"plan_path", "plan_sha256", "prepared_receipt_path"},
    "assemble": {"plan_path", "plan_sha256"},
    "inspect_live": {"plan_path", "plan_sha256"},
    "capture_picture": {"plan_path", "plan_sha256"},
    "apply_music": {"plan_path", "plan_sha256", "music_receipt_path"},
    "reinspect_music": {"plan_path", "plan_sha256", "failed_receipt_path"},
    "finish_connection": {"plan_path", "plan_sha256"},
    "render_final": {"plan_path", "plan_sha256", "audio_mode"},
    "reinspect_final": {"plan_path", "plan_sha256", "render_receipt_path"},
    "commit_picture_review": {"plan_path", "plan_sha256", "reviews", "ai_report_path"},
}
def native_business_call():
    runtime = _BUSINESS_RUNTIME.get()
    return runtime.get("call") if runtime else None


_BUSINESS_RUNTIME = ContextVar("resolve_internal_business_runtime", default=None)


class InternalTransportError(ValueError):
    pass


def _checked_inspector_python(value: dict) -> Path:
    if (not isinstance(value, dict) or set(value) != {"path", "sha256"}
            or not isinstance(value["path"], str) or not isinstance(value["sha256"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", value["sha256"])):
        raise InternalTransportError("internal inspector requires an explicit pinned Python executable")
    path = Path(value["path"])
    if (not path.is_absolute() or ".." in path.parts or not path.is_file()
            or not os.access(path, os.X_OK)
            or not re.fullmatch(r"python(?:[0-9]+(?:\.[0-9]+)*)?", path.resolve().name, flags=re.I)
            or hashlib.sha256(path.read_bytes()).hexdigest() != value["sha256"]):
        raise InternalTransportError("internal inspector Python path or binary pin is invalid")
    return path


def business_inspector_python() -> Path:
    """Keep App behavior; an embedded host must supply a separate interpreter."""
    runtime = _BUSINESS_RUNTIME.get()
    if runtime is None:
        return Path(sys.executable)
    if runtime["inspector_python"] is None:
        raise InternalTransportError("internal render inspection requires a pinned independent Python executable")
    return _checked_inspector_python(runtime["inspector_python"])


def client_code_sha256() -> str:
    """Pin the actual executing candidate's bridge and business modules."""
    root = Path(__file__).resolve().parent.parent
    hashes = {}
    for name in CLIENT_CODE_FILES:
        path = root / name
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 4 * 1024 * 1024:
            raise InternalTransportError("candidate code file is unavailable")
        hashes[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return canonical_sha256(hashes)


def _config(workspace: Path, *, verify_client: bool = True) -> dict | None:
    workspace = Path(workspace).resolve(strict=True)
    path = workspace / "work" / CONFIG_FILENAME
    if not os.path.lexists(path):
        return None
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o022 or info.st_size > 16384 or path.resolve() != path):
        raise InternalTransportError("unsafe internal transport configuration")

    def unique(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise InternalTransportError("duplicate configuration field")
            value[key] = item
        return value

    try:
        value = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique)
    except (OSError, ValueError, UnicodeError) as exc:
        raise InternalTransportError("invalid internal transport configuration") from exc
    if (not isinstance(value, dict) or set(value) != {
            "format", "session_directory", "session_sha256", "client_code_sha256"}
            or value["format"] != "resolve-internal-transport-1"):
        raise InternalTransportError("invalid internal transport configuration fields")
    for key in ("session_sha256", "client_code_sha256"):
        if not isinstance(value[key], str) or not re.fullmatch(r"[0-9a-f]{64}", value[key]):
            raise InternalTransportError("invalid internal transport code or session pin")
    directory = value["session_directory"]
    if not isinstance(directory, str):
        raise InternalTransportError("invalid session directory")
    directory = Path(directory)
    work = workspace / "work"
    if (not directory.is_absolute() or ".." in directory.parts or directory == work
            or not directory.is_relative_to(work) or directory.resolve() != directory):
        raise InternalTransportError("internal session must remain within workspace/work")
    if verify_client and value["client_code_sha256"] != client_code_sha256():
        raise InternalTransportError("internal transport configuration belongs to different candidate code")
    return value


def validate_business_params(action: str, params: dict) -> None:
    """Closed operation shape shared with the trusted internal host dispatcher."""
    optional_look = (action == "prepare_source_color" and isinstance(params, dict)
                     and params.get("look") in ("natural_sdr", "technical_sdr")
                     and set(params) == _ACTION_KEYS[action] | {"look"})
    if not isinstance(action, str) or action not in _ACTION_KEYS or not isinstance(params, dict) or (set(params) != _ACTION_KEYS[action] and not optional_look):
        raise InternalTransportError("unknown internal business operation or fields")
    if (not isinstance(params["plan_path"], str) or not Path(params["plan_path"]).is_absolute()
            or not isinstance(params["plan_sha256"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", params["plan_sha256"])):
        raise InternalTransportError("internal business request requires the exact job plan")
    for key in ("music_receipt_path", "render_receipt_path", "inspection_receipt_path", "prepared_receipt_path", "failed_receipt_path"):
        if key in params and (not isinstance(params[key], str) or not Path(params[key]).is_absolute()):
            raise InternalTransportError("business receipt path must be absolute")
    if action == "render_final" and (not isinstance(params["audio_mode"], str)
                                     or params["audio_mode"] not in {"prepared_music", "picture_only"}):
        raise InternalTransportError("invalid explicit final audio mode")
    if action == "commit_picture_review":
        if not isinstance(params["reviews"], list) or any(not isinstance(row, dict) for row in params["reviews"]):
            raise InternalTransportError("picture review requires explicit observation objects")
        if params["ai_report_path"] is not None and (
                not isinstance(params["ai_report_path"], str) or not Path(params["ai_report_path"]).is_absolute()):
            raise InternalTransportError("AI report path must be absolute")


async def execute_business_with_call(call, workspace: Path, action: str, params: dict,
                                     *, inspector_python: dict | None = None,
                                     picture_review_guard=None, source_color_publication_guard=None,
                                     capture_publication_guard=None, dci_basis_guard=None) -> dict:
    """Trusted host entrypoint: fixed business operations, existing validations.

    ``call`` is created by the host from its native server allowlist; neither it
    nor any module/function name can arrive through a queue request.
    """
    validate_business_params(action, params)
    if picture_review_guard is not None and (action != 'commit_picture_review' or not callable(picture_review_guard)):
        raise InternalTransportError('picture publication guard is a trusted commit-only callback')
    if source_color_publication_guard is not None and (action!='apply_source_color' or not callable(source_color_publication_guard)):
        raise InternalTransportError('source color publication guard is a trusted execution-only callback')
    if dci_basis_guard is not None and (action != 'apply_source_color' or not callable(dci_basis_guard)
                                         or source_color_publication_guard is None):
        raise InternalTransportError('DCI basis guard is a trusted source-color execution callback')
    if capture_publication_guard is not None and (action != 'capture_picture' or not callable(capture_publication_guard)):
        raise InternalTransportError('capture publication guard is a trusted capture-only callback')
    if inspector_python is not None:
        _checked_inspector_python(inspector_python)
        inspector_python = dict(inspector_python)
    token = _BUSINESS_RUNTIME.set({"inspector_python": inspector_python, "call": call})
    try:
        if action in {"render_final", "reinspect_final"}:
            business_inspector_python()  # Fail before the first native call.
        if capture_publication_guard is not None:
            return await _execute_business_with_call(call, workspace, action, params,
                capture_publication_guard=capture_publication_guard)
        if picture_review_guard is not None:
            return await _execute_business_with_call(call, workspace, action, params,
                picture_review_guard=picture_review_guard)
        if source_color_publication_guard is not None:
            return await _execute_business_with_call(call,workspace,action,params,
                source_color_publication_guard=source_color_publication_guard, dci_basis_guard=dci_basis_guard)
        return await _execute_business_with_call(call, workspace, action, params)
    finally:
        _BUSINESS_RUNTIME.reset(token)


async def _execute_business_with_call(call, workspace: Path, action: str, params: dict,
                                    *, picture_review_guard=None,source_color_publication_guard=None,
                                    capture_publication_guard=None,dci_basis_guard=None) -> dict:
    from scripts import openmontage_preview as preview
    if action == "assemble":
        from scripts.macos_app_bridge import _execute_openmontage_edit_async
        return await _execute_openmontage_edit_async({"workspace_root": str(workspace), **params}, workspace)
    if action == "capture_picture":
        options = {} if capture_publication_guard is None else {'before_publish': capture_publication_guard}
        return await preview.run_preview_with_call(call, workspace,
            params["plan_path"], params["plan_sha256"], operation="frames", **options)
    if action == "commit_picture_review":
        options = {} if picture_review_guard is None else {'before_publish': picture_review_guard}
        return await preview.commit_picture_review_with_call(call, workspace,
            params["plan_path"], params["plan_sha256"], params["reviews"],
            ai_report_path=params["ai_report_path"], **options)
    job, plan, receipt = preview.load_job(workspace, params["plan_path"], params["plan_sha256"])
    if action == "inspect_source_color":
        from scripts.openmontage_source_color_job import inspect_source_color
        return await inspect_source_color(call, workspace, job, plan, receipt, params["plan_sha256"])
    if action == "prepare_source_color":
        from scripts.openmontage_source_color_preparation import prepare_source_color
        return await prepare_source_color(call, workspace, job, plan, receipt,
            params["plan_sha256"], params["inspection_receipt_path"], look=params.get("look"))
    if action == "apply_source_color":
        from scripts.openmontage_source_color_execution import execute_source_color_with_call
        options={} if source_color_publication_guard is None else {'before_publish':source_color_publication_guard,
                                                                    'dci_basis_guard':dci_basis_guard}
        return await execute_source_color_with_call(call, workspace, job, plan, receipt,
            params["plan_sha256"], params["prepared_receipt_path"],**options)
    if action == "inspect_live":
        current, candidates, geometry = await preview.inspect_live(call, receipt)
        return {"status": "live_inspected", "current": current, "candidates": candidates,
                "geometry": geometry, "final_film": False}
    if action == "apply_music":
        from scripts.openmontage_audio import apply_prepared_music
        return await apply_prepared_music(call, job, receipt, params["plan_sha256"], params["music_receipt_path"])
    if action == "reinspect_music":
        from scripts.openmontage_audio_recovery import reinspect_applied_music
        return await reinspect_applied_music(call, job, receipt, params["plan_sha256"], params["failed_receipt_path"])
    if action == "render_final":
        return await preview.render_final(call, workspace, job, receipt, params["plan_sha256"], params["audio_mode"])
    if action == "reinspect_final":
        return await preview.reinspect_final(call, workspace, job, receipt, params["plan_sha256"], params["render_receipt_path"])
    raise InternalTransportError("unreachable internal business operation")


async def maybe_execute_internal_business(workspace: Path, action: str, params: dict) -> dict | None:
    """Route immutable official tasks first; legacy config never supplies fallback."""
    if isinstance(params, dict) and isinstance(params.get('plan_path'), str):
        path = Path(params['plan_path'])
        if path.is_file() or os.path.lexists(path.parent / 'resolve-backend.json'):
            from scripts.resolve_task_backend import require_legacy, task_backend, OFFICIAL
            if task_backend(workspace, params['plan_path'], params.get('plan_sha256'))['backend'] == OFFICIAL:
                from scripts.resolve_production_backend import execute_official_business
                result = await execute_official_business(workspace, action, params)
                if result is None:
                    raise InternalTransportError('official business returned no result; legacy fallback is forbidden')
                return result
            require_legacy(workspace, params['plan_path'], params.get('plan_sha256'))
    raise InternalTransportError('旧 MCP 已停用；制作任务必须绑定官方连接。')
