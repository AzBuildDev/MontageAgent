"""Opt-in, bounded Resolve Console host for a private local request session.

Importing this module starts nothing. A reviewed Console bootstrap must supply
the existing native ``resolve`` and ``bmd`` objects, an exact session digest,
source digests, and an explicit Python 3.14 dependency directory. The host never
connects through the external SDK or starts a listener or worker thread.
"""
from __future__ import annotations

import hashlib
import importlib.util
import asyncio
import json
import math
import os
from pathlib import Path
import re
import stat
import sys
import threading
import time
import types


ROOT = Path(__file__).resolve().parents[1]
HOST_PATH = ROOT / "scripts" / "resolve_internal_host.py"
QUEUE_PATH = ROOT / "scripts" / "resolve_internal_queue.py"
SERVER_PATH = ROOT / "vendor" / "davinci-resolve-mcp" / "src" / "server.py"
VENDOR_ROOT = SERVER_PATH.parent.parent
READ_ONLY_ALLOWLIST = {
    "resolve_control": frozenset({"get_version"}),
    "internal_host": frozenset({"get_context"}),
}
BUSINESS_TOOL = "openmontage_business"
BUSINESS_ALLOWLIST = {BUSINESS_TOOL: frozenset({
    "inspect_source_color", "prepare_source_color", "apply_source_color",
    "assemble", "inspect_live", "capture_picture", "commit_picture_review", "apply_music",
    "render_final", "reinspect_final", "reinspect_music", "finish_connection",
})}
HOST_ALLOWLIST = {**READ_ONLY_ALLOWLIST, **BUSINESS_ALLOWLIST}
# These are reachable only from pinned high-level business source. A request
# cannot directly enqueue these lower-level calls or supply a function name.
INSPECT_NATIVE_ALLOWLIST = {
    "resolve_control": frozenset({"launch"}),
    "project_manager": frozenset({"get_current", "project_settings_snapshot"}),
    "timeline": frozenset({"get_current", "get_setting", "get_items",
                            "probe_timeline_structure", "export"}),
    "media_pool": frozenset({"phase18a_inventory_snapshot"}),
    "timeline_item": frozenset({"get_unique_id", "get_source_start_frame",
                                 "get_source_end_frame", "get_right_offset",
                                 "get_transform", "get_crop", "get_source_start_time", "get_source_end_time"}),
    "timeline_item_color": frozenset({"grade_boundary_report"}),
}


def _merge_actions(*groups):
    merged = {}
    for group in groups:
        for tool, actions in group.items():
            merged[tool] = merged.get(tool, frozenset()) | frozenset(actions)
    return merged


CAPTURE_NATIVE_ALLOWLIST = _merge_actions(INSPECT_NATIVE_ALLOWLIST, {
    "resolve_control": {"get_page", "open_page"},
    "timeline": {"candidate_review_capture"},
})
MUSIC_NATIVE_ALLOWLIST = _merge_actions(INSPECT_NATIVE_ALLOWLIST, {
    "project_manager": {"save", "export_project"},
    "media_pool": {"safe_import_media", "append_to_timeline"},
    "media_pool_item": {"get_clip_property"},
    "timeline": {"list", "set_current", "get_track_count", "add_track",
                 "get_track_enabled", "get_track_locked", "get_track_sub_type"},
    "timeline_item": {"get_source_start_time", "get_source_end_time"},
})
MUSIC_REINSPECT_NATIVE_ALLOWLIST = _merge_actions(INSPECT_NATIVE_ALLOWLIST, {
    "media_pool_item": {"get_clip_property"},
    "timeline": {"get_track_count", "get_track_enabled", "get_track_sub_type"},
})
REINSPECT_NATIVE_ALLOWLIST = _merge_actions(INSPECT_NATIVE_ALLOWLIST, {
    "project_manager": {"export_project"},
    "media_pool_item": {"get_clip_property"},
    "timeline": {"list", "set_current", "get_track_count", "get_track_enabled"},
    "timeline_item": {"get_media_pool_item", "get_source_start_time", "get_source_end_time"},
})
RENDER_NATIVE_ALLOWLIST = _merge_actions(REINSPECT_NATIVE_ALLOWLIST, {
    "render": {"safe_execute_delivery"},
})
ASSEMBLY_NATIVE_ALLOWLIST = _merge_actions(INSPECT_NATIVE_ALLOWLIST, {
    "project_manager": {"probe_project_lifecycle", "safe_project_create", "load", "save", "export_project", "safe_set_project_settings"},
    "timeline": {"list", "set_current", "duplicate"},
    "media_pool": {"safe_import_media", "create_timeline_from_clips", "append_to_timeline"},
})
SOURCE_COLOR_PREDUPLICATE_ALLOWLIST = _merge_actions(INSPECT_NATIVE_ALLOWLIST, {
    "timeline": {"list", "get_track_count"},
    "media_pool_item": {"get_clip_property"},
    "timeline_item": {"get_media_pool_item"},
})
SOURCE_COLOR_INSPECT_ALLOWLIST = _merge_actions(INSPECT_NATIVE_ALLOWLIST, {
    "timeline_item": {"get_media_pool_item"}, "media_pool_item": {"get_clip_property"},
})
SOURCE_COLOR_PREPARE_ALLOWLIST = _merge_actions(SOURCE_COLOR_INSPECT_ALLOWLIST, {
    "timeline_item_color": {"get_current_version"},
})
SOURCE_COLOR_APPLY_ALLOWLIST = _merge_actions(SOURCE_COLOR_PREPARE_ALLOWLIST, {
    "project_manager": {"export_project", "save"},
    "resolve_control": {"get_page", "open_page"},
    "timeline": {"get_track_count", "list", "set_current", "duplicate", "candidate_review_capture", "get_track_enabled", "get_track_locked", "get_track_sub_type"},
    "timeline_item_color": {"add_version", "safe_apply_drx"},
    "timeline_markers": {"set_current_timecode", "get_current_video_item"},
    "gallery_stills": {"grab_and_export"},
})
SOURCE_COLOR_ISOLATION_ALLOWLIST = _merge_actions(SOURCE_COLOR_PREPARE_ALLOWLIST, {
    "resolve_control": {"get_page", "open_page"},
    "timeline": {"list", "set_current"},
    "timeline_markers": {"set_current_timecode", "get_current_video_item"},
    "gallery_stills": {"grab_and_export"},
})
NATIVE_ACTIONS_BY_BUSINESS = {
    "inspect_preduplicate_color": SOURCE_COLOR_PREDUPLICATE_ALLOWLIST,
    "isolate_source_color": SOURCE_COLOR_ISOLATION_ALLOWLIST,
    "inspect_source_color": SOURCE_COLOR_INSPECT_ALLOWLIST,
    "prepare_source_color": SOURCE_COLOR_PREPARE_ALLOWLIST,
    "apply_source_color": SOURCE_COLOR_APPLY_ALLOWLIST,
    "assemble": ASSEMBLY_NATIVE_ALLOWLIST,
    "inspect_live": INSPECT_NATIVE_ALLOWLIST,
    "capture_picture": CAPTURE_NATIVE_ALLOWLIST,
    "commit_picture_review": INSPECT_NATIVE_ALLOWLIST,
    "apply_music": MUSIC_NATIVE_ALLOWLIST,
    "reinspect_music": MUSIC_REINSPECT_NATIVE_ALLOWLIST,
    "render_final": RENDER_NATIVE_ALLOWLIST,
    "reinspect_final": REINSPECT_NATIVE_ALLOWLIST,
}
NATIVE_TOOL_NAMES = frozenset(
    tool for group in NATIVE_ACTIONS_BY_BUSINESS.values() for tool in group)


class HostError(ValueError):
    """The explicit startup or session contract could not be verified."""


def _forget_modules(names):
    """Remove both import-cache entries and package attributes for owned imports."""
    for name in sorted(names, key=lambda value: value.count("."), reverse=True):
        module = sys.modules.pop(name, None)
        parent, _, child = name.rpartition(".")
        package = sys.modules.get(parent)
        if module is not None and package is not None and getattr(package, child, None) is module:
            delattr(package, child)


def _clear_orphan_script_attributes():
    package = sys.modules.get("scripts")
    if package is not None:
        for name, value in list(vars(package).items()):
            if (isinstance(value, types.ModuleType)
                    and value.__name__.startswith("scripts.")
                    and value.__name__ not in sys.modules):
                delattr(package, name)


def _pending_drx_confirmation(tool, action, result):
    return (tool == "timeline_item_color" and action == "safe_apply_drx"
            and isinstance(result, dict) and result.get("status") == "confirmation_required"
            and isinstance(result.get("error"), dict)
            and result["error"].get("code") == "CONFIRMATION_REQUIRED"
            and result["error"].get("category") == "pending_user_decision"
            and isinstance(result.get("confirm_token"), str)
            and re.fullmatch(r"[0-9a-f]{32}", result["confirm_token"]) is not None)


def _source_paths():
    # Bind helper imports as well as server.py. A new/deleted helper invalidates
    # the source set until a new reviewed bootstrap and session are prepared.
    return {*(ROOT / "scripts").glob("*.py"), *SERVER_PATH.parent.rglob("*.py")}


def _read_source(path):
    if not path.is_absolute() or ".." in path.parts:
        raise HostError("absolute source path required")
    if any(parent.is_symlink() for parent in (path, *path.parents)):
        raise HostError("symlink source path refused")
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > 8 * 1024 * 1024:
            raise HostError("source is not a bounded regular file")
        with os.fdopen(descriptor, "rb", closefd=False) as handle:
            source = handle.read(8 * 1024 * 1024 + 1)
        if len(source) > 8 * 1024 * 1024:
            raise HostError("source exceeds size limit")
        return source
    finally:
        os.close(descriptor)


def startup_code_hashes():
    """Prepare source pins for the trusted launcher; this does not approve them."""
    return {str(path): hashlib.sha256(_read_source(path)).hexdigest()
            for path in sorted(_source_paths())}


def verify_code_hashes(expected):
    paths = _source_paths()
    if (not isinstance(expected, dict) or set(expected) != {str(path) for path in paths}
            or any(not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value)
                   for value in expected.values())):
        raise HostError("exact startup source manifest required")
    for path in paths:
        if hashlib.sha256(_read_source(path)).hexdigest() != expected[str(path)]:
            raise HostError("startup source changed")


def _runtime_check(dependency_directory):
    if sys.version_info[:2] != (3, 14) or sys.platform != "darwin" or sys.maxsize <= 2**32:
        raise HostError("this internal host requires Resolve's macOS 64-bit Python 3.14")
    path = Path(dependency_directory)
    if (not path.is_absolute() or ".." in path.parts or not path.is_dir()
            or any(parent.is_symlink() for parent in (path, *path.parents))):
        raise HostError("explicit existing Python 3.14 dependency directory required")
    # Do not execute .pth files through site.addsitedir, search other interpreters,
    # install packages, or silently borrow an external Python environment.
    return str(path)


def _exec_pinned_module(name, path, digest, *, bootstrap=None):
    source = _read_source(path)
    if hashlib.sha256(source).hexdigest() != digest:
        raise HostError("module source changed before loading")
    if name in sys.modules:
        raise HostError("startup module name already loaded")
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None:
        raise HostError("cannot construct startup module")
    module = importlib.util.module_from_spec(spec)
    if bootstrap is not None:
        module._INTERNAL_RESOLVE_BOOTSTRAP = bootstrap
    sys.modules[name] = module
    try:
        # Execute the exact verified bytes, not a second filesystem read or an
        # old .pyc. Only fixed startup sources reach compile/exec, never requests.
        exec(compile(source, str(path), "exec"), module.__dict__)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return module


def read_context(resolve_object):
    """Return exact queue gate IDs without changing the active project/timeline."""
    if resolve_object is None:
        raise HostError("native Resolve handle is unavailable")
    manager = resolve_object.GetProjectManager()
    project = manager.GetCurrentProject() if manager is not None else None
    timeline = project.GetCurrentTimeline() if project is not None else None
    if project is None or timeline is None:
        raise HostError("an existing project and timeline are required")
    values = {"project_id": project.GetUniqueId(), "timeline_id": timeline.GetUniqueId()}
    if any(not isinstance(value, str) or not value or len(value) > 256
           for value in values.values()):
        raise HostError("native context IDs are invalid")
    return values


def dispatch_read_only(server, tool, action, params):
    """Closed high-level registry. No request can select native attributes/code."""
    if action not in READ_ONLY_ALLOWLIST.get(tool, ()) or params != {}:
        raise HostError("read-only operation or parameters are not allowed")
    if tool == "resolve_control" and action == "get_version":
        return server.resolve_control("get_version", {})
    if tool == "internal_host" and action == "get_context":
        return read_context(server.get_resolve())
    raise HostError("operation is not implemented")


def prepare_business_binding(workspace, plan_path, approved_sha256):
    """Prepare immutable job pins; native startup still validates load_job()."""
    workspace, path = Path(workspace), Path(plan_path)
    from scripts.resolve_source_color_postclaim import reject_quarantined_job
    reject_quarantined_job(path.parent)
    if (workspace != ROOT or path.name != "assembly-plan.json"
            or path.parent.parent != ROOT / "work"
            or not path.parent.name.startswith("openmontage-app-")
            or not isinstance(approved_sha256, str)
            or not re.fullmatch(r"[0-9a-f]{64}", approved_sha256)):
        raise HostError("business binding requires this workspace's exact generated job")
    from scripts.resolve_source_color_preduplicate import reject_retired_job
    reject_retired_job(path.parent)
    receipt_path = path.parent / "resolve-receipt.json"
    if not os.path.lexists(receipt_path):
        from scripts.resolve_internal_bootstrap import binding
        return binding(workspace, plan_path, approved_sha256, _read_source)
    receipt = json.loads(_read_source(receipt_path))
    files = {path, receipt_path}
    for variant, name in (("source_color_variant", "source-color-operation.json"),
                          ("effects_variant", "effects-job-operation.json"),
                          ("retime_variant", "retime-job-operation.json")):
        if receipt.get(variant):
            files.add(path.parent / name)
    return {"workspace": str(workspace), "plan_path": str(path),
            "plan_sha256": approved_sha256,
            "artifact_sha256": {str(item): hashlib.sha256(_read_source(item)).hexdigest()
                                for item in sorted(files)}}


def verify_business_binding(binding, context):
    if isinstance(binding, dict) and binding.get("mode") == "failed_music_readback":
        from scripts.resolve_music_recovery import failed_binding
        expected = failed_binding(ROOT, binding['plan_path'], binding['plan_sha256'], binding['origin'], _read_source)
        if Path(binding['workspace']) != ROOT or expected != binding or context != binding['context']:
            raise HostError('failed soundtrack evidence changed')
        return None
    if isinstance(binding, dict) and binding.get("mode") in {"failed_first_assembly_readback", "failed_source_color_readback", "failed_source_color_postclaim_readback", "failed_picture_review_readback", "failed_source_color_preduplicate_readback"}:
        from scripts.resolve_internal_bootstrap import failed_binding, context as fresh_context
        if Path(binding["workspace"]) != ROOT:
            raise HostError("recovery belongs to another workspace")
        expected = failed_binding(ROOT, binding["plan_path"], binding["plan_sha256"], binding["origin"], _read_source)
        expected_context = (binding["context"] if binding["mode"] in {"failed_source_color_readback", "failed_source_color_postclaim_readback", "failed_picture_review_readback", "failed_source_color_preduplicate_readback"}
                            else fresh_context(binding["plan_path"], binding["plan_sha256"]))
        if expected != binding or context != expected_context:
            raise HostError("failed assembly evidence changed")
        return None
    if isinstance(binding, dict) and binding.get("mode") == "first_assembly":
        from scripts.resolve_internal_bootstrap import context as fresh_context
        expected = prepare_business_binding(binding["workspace"], binding["plan_path"], binding["plan_sha256"])
        if expected != binding or context != fresh_context(binding["plan_path"], binding["plan_sha256"]):
            raise HostError("first assembly binding changed")
        return None
    if not isinstance(binding, dict) or set(binding) != {
            "workspace", "plan_path", "plan_sha256", "artifact_sha256"}:
        raise HostError("closed business job binding required")
    current = prepare_business_binding(binding["workspace"], binding["plan_path"],
                                       binding["plan_sha256"])
    if current != binding:
        raise HostError("business job artifact changed")
    from scripts.openmontage_preview import load_job
    job, plan, receipt = load_job(Path(binding["workspace"]), binding["plan_path"],
                                  binding["plan_sha256"])
    expected = {"project_id": receipt["project"]["id"],
                "timeline_id": receipt["working_timeline"]["id"]}
    if context != expected or job != Path(binding["plan_path"]).parent:
        raise HostError("business job differs from the locked session context")
    return job, plan, receipt


class InternalHost:
    """Same-thread timer controller; no work is dispatched on an empty tick."""

    def __init__(self, native_resolve, bmd, queue, server, *, session_sha256,
                 code_guard, lifetime_seconds=30.0, max_requests=1,
                 poll_interval_ms=100, business_binding=None, inspector_python=None):
        if (type(lifetime_seconds) not in (int, float)
                or not math.isfinite(lifetime_seconds)
                or not 0.1 <= lifetime_seconds <= 3600):
            raise HostError("finite session lifetime between 0.1 and 3600 seconds required")
        if type(max_requests) is not int or not 1 <= max_requests <= 1000:
            raise HostError("request limit between 1 and 1000 required")
        if type(poll_interval_ms) is not int or not 50 <= poll_interval_ms <= 2000:
            raise HostError("timer interval between 50 and 2000 ms required")
        for tool, actions in queue.allowlist.items():
            if not set(actions) <= HOST_ALLOWLIST.get(tool, frozenset()):
                raise HostError("session exceeds the fixed host allowlist")
        if BUSINESS_TOOL in queue.allowlist:
            verify_business_binding(business_binding, queue.context)
        elif business_binding is not None:
            raise HostError("business binding without an explicit business session")
        self.business_binding = business_binding
        self.failed_readback = bool(business_binding and business_binding.get("mode") == "failed_first_assembly_readback")
        self.failed_music_readback = bool(business_binding and business_binding.get("mode") == "failed_music_readback")
        if self.failed_music_readback and queue.allowlist != {BUSINESS_TOOL: ["inspect_live"]}:
            raise HostError('soundtrack recovery is inspect-only')
        self.failed_preduplicate_readback = bool(business_binding and business_binding.get("mode") == "failed_source_color_preduplicate_readback")
        if self.failed_preduplicate_readback and queue.allowlist != {BUSINESS_TOOL: ["inspect_live"]}:
            raise HostError("preduplicate recovery is inspect-only")
        self.failed_picture_readback = bool(business_binding and business_binding.get("mode") == "failed_picture_review_readback")
        if self.failed_picture_readback and queue.allowlist != {BUSINESS_TOOL: ["inspect_live"]}:
            raise HostError("picture recovery is inspect-only")
        self.failed_color_readback = bool(business_binding and business_binding.get("mode") in {"failed_source_color_readback", "failed_source_color_postclaim_readback"})
        if self.failed_color_readback and queue.allowlist != {BUSINESS_TOOL: ["inspect_live"]}:
            raise HostError("color recovery is inspect-only")
        self.first_assembly = bool(business_binding and business_binding.get("mode") in {"first_assembly", "failed_first_assembly_readback"})
        self.initial_native_context = None
        if self.first_assembly:
            from scripts.resolve_internal_bootstrap import native_context
            if not self.failed_readback:
                from scripts.resolve_internal_bootstrap import verify_software_bootstrap
                verify_software_bootstrap(native_resolve, queue.directory.parent)
            self.initial_native_context = native_context(native_resolve)
            if self.failed_readback and (self.initial_native_context != business_binding["native_context"]
                    or queue.allowlist != {BUSINESS_TOOL: ["inspect_live"]}):
                raise HostError("recovery must be read-only and preserve the original native context")
        self._active_business_action = None
        self._assembly_dispatched = False
        self._context_changing_dispatched = False
        self._finish_connection_requested = False
        if inspector_python is not None:
            if business_binding is None:
                raise HostError("independent inspector belongs to an explicit business session")
            from scripts.resolve_internal_transport import _checked_inspector_python
            _checked_inspector_python(inspector_python)
            inspector_python = dict(inspector_python)
        self.inspector_python = inspector_python
        if business_binding and business_binding.get("mode") == "failed_source_color_postclaim_readback":
            code_guard()
            queue.verify_session(session_sha256)
            from scripts.resolve_source_color_postclaim import select_recovery_parent
            select_recovery_parent(native_resolve, business_binding)
        self.native_resolve, self.bmd = native_resolve, bmd
        self.queue, self.server = queue, server
        self.session_sha256, self.code_guard = session_sha256, code_guard
        self.lifetime_seconds, self.max_requests = lifetime_seconds, max_requests
        self.poll_interval_ms = poll_interval_ms
        self.owner = threading.current_thread()
        self.timer = self.dispatcher = self.window = None
        self.done = False
        self.claimed = False
        self.started_at = None
        self.report = {"status": "prepared", "session_id": queue.session_id,
                       "stage": "prepared",
                       "session_sha256": session_sha256, "ticks": 0,
                       "processed_requests": 0, "last_response_status": None,
                       "error_type": None, "cleanup_errors": [],
                       "lifetime_seconds": lifetime_seconds,
                       "max_requests": max_requests,
                       "poll_interval_ms": poll_interval_ms,
                       "transport": "same_thread_timer_private_file_queue",
                       "native_provenance": "requires_main_agent_native_acceptance"}

    def _owner_check(self):
        if threading.current_thread() is not self.owner:
            raise HostError("native dispatch refused outside startup thread")

    def _guard(self):
        self._owner_check()
        self.code_guard()
        self.queue.verify_session(self.session_sha256)
        if self.queue.get_host_record("cancelled") is not None:
            raise HostError("session was cancelled; prepare a new session")
        if self.inspector_python is not None:
            from scripts.resolve_internal_transport import _checked_inspector_python
            _checked_inspector_python(self.inspector_python)

    def _context(self):
        self._guard()
        if self.first_assembly:
            from scripts.resolve_internal_bootstrap import native_context
            if native_context(self.server.get_resolve()) != self.initial_native_context:
                raise HostError("native project changed after first-assembly connection startup")
            return dict(self.queue.context)
        return read_context(self.server.get_resolve())

    def _dispatch(self, tool, action, params):
        self._guard()
        if tool == BUSINESS_TOOL:
            try:
                return self._dispatch_business(action, params)
            except Exception as error:
                self.report["business_error_type"] = type(error).__name__[:80]
                self.report["failed_business_action"] = action
                raise
        return dispatch_read_only(self.server, tool, action, params)

    async def _business_call(self, tool, action, params=None):
        # Guard identity/session/source without checking active timeline again:
        # complete business operations own their temporary source/restore flow.
        self._guard()
        allowed = NATIVE_ACTIONS_BY_BUSINESS.get(self._active_business_action, {})
        if (action not in allowed.get(tool, ())
                or params is not None and not isinstance(params, dict)):
            raise HostError("business native tool/action is not allowed")
        if tool not in NATIVE_TOOL_NAMES:
            raise HostError("native tool is outside the fixed registry")
        native_tool = getattr(self.server, tool, None)
        if not callable(native_tool):
            raise HostError("registered native tool unavailable")
        if self.first_assembly and tool == "project_manager" and action == "safe_project_create":
            self._context()
        result = native_tool(action, params or {})
        if _pending_drx_confirmation(tool, action, result):
            return result
        if not isinstance(result, dict) or result.get("success") is False or "error" in result:
            self.report["failed_native_call"] = {"tool": tool, "action": action,
                                                   "failure": "native_result_rejected"}
            raise HostError("native business operation returned a failed or non-object result")
        return result

    def _dispatch_business(self, action, params):
        if (action not in BUSINESS_ALLOWLIST[BUSINESS_TOOL]
                or self.business_binding is None
                or action not in self.queue.allowlist.get(BUSINESS_TOOL, ())
                or self._active_business_action is not None):
            raise HostError("business operation is not authorized by this host session")
        from scripts.resolve_internal_transport import (
            execute_business_with_call, validate_business_params)
        validate_business_params(action, params)
        if (params["plan_path"] != self.business_binding["plan_path"]
                or params["plan_sha256"] != self.business_binding["plan_sha256"]):
            raise HostError("request plan differs from startup-approved job")
        verify_business_binding(self.business_binding, self.queue.context)
        if action == 'finish_connection':
            if self.business_binding.get('mode') is not None:
                raise HostError('recovery or first-assembly connection cannot be handed off')
            from scripts.openmontage_preview import load_job, final_state
            job, _, _ = load_job(Path(self.business_binding['workspace']), params['plan_path'], params['plan_sha256'])
            if final_state(job, params['plan_sha256'])['final_status'] != 'completed':
                raise HostError('only an accepted completed task may release its idle connection')
            self._context()
            self.queue.seal_for_completed_handoff()
            self._finish_connection_requested = True
            return {'status': 'completed_task_connection_finished', 'plan_path': params['plan_path'],
                    'plan_sha256': params['plan_sha256'], 'native_edits_performed': False, 'final_film': False}
        if self.failed_music_readback:
            if action != "inspect_live":
                raise HostError('failed soundtrack recovery cannot execute business mutations')
            from scripts.resolve_music_recovery import inspect_failed
            self._context()
            self._context_changing_dispatched = True
            self._active_business_action = 'reinspect_music'
            try:
                return asyncio.run(inspect_failed(self._business_call, self.business_binding, _read_source))
            finally:
                self._active_business_action = None
        if self.failed_preduplicate_readback:
            if action != "inspect_live":
                raise HostError("preduplicate recovery cannot execute business mutations")
            from scripts.resolve_source_color_preduplicate import inspect_failed
            self._context()
            self._context_changing_dispatched = True
            self._active_business_action = "inspect_preduplicate_color"
            try:
                return asyncio.run(inspect_failed(self._business_call, self.business_binding, _read_source))
            finally:
                self._active_business_action = None
        if self.failed_picture_readback:
            if action != "inspect_live":
                raise HostError("failed picture recovery cannot execute business mutations")
            from scripts.resolve_picture_review_recovery import inspect_failed
            self._context()
            self._context_changing_dispatched = True
            self._active_business_action = "inspect_live"
            try:
                return asyncio.run(inspect_failed(self._business_call, self.business_binding, _read_source))
            finally:
                self._active_business_action = None
        if self.failed_color_readback:
            if action != "inspect_live":
                raise HostError("failed color recovery cannot execute business mutations")
            from scripts.resolve_source_color_recovery import inspect_failed
            self._context()
            self._context_changing_dispatched = True  # End this inspect-only session afterward.
            postclaim = self.business_binding.get("mode") == "failed_source_color_postclaim_readback"
            self._active_business_action = "isolate_source_color" if postclaim else "prepare_source_color"
            try:
                if postclaim:
                    from scripts.resolve_source_color_isolation import inspect_failed_with_call
                    return asyncio.run(inspect_failed_with_call(self._business_call, self.business_binding))
                return asyncio.run(inspect_failed(self._business_call, self.business_binding, _read_source))
            finally:
                self._active_business_action = None
        if self.first_assembly and action == "inspect_live":
            self._context()
            if self.failed_readback:
                from scripts.resolve_internal_bootstrap import inspect_library_projects
                library_projects = inspect_library_projects(self.native_resolve)
                target = "_mcp_OpenMontage_" + Path(params["plan_path"]).parent.name.removeprefix("openmontage-app-")[:16]
                if target in [row["name"] for row in library_projects]:
                    raise HostError("failed assembly may have created a project; preserve and inspect manually")
                self._context()
                self._context_changing_dispatched = True
                return {"status": "first_assembly_failed_no_project", "context": dict(self.queue.context),
                        "native_context": self.initial_native_context, "target_project": target,
                        "target_project_absent": True, "native_project_names": [row["name"] for row in library_projects],
                        "library_projects": library_projects, "library_coverage": "all_folders",
                        "failed_request_id": self.business_binding["failed_request_id"], "final_film": False}
            return {"status": "first_assembly_ready", "context": dict(self.queue.context),
                    "native_context": self.initial_native_context, "final_film": False}
        if self.first_assembly != (action == "assemble"):
            if self.first_assembly or action == "assemble":
                raise HostError("operation incompatible with connection stage")
        # asyncio.run executes the existing async business function on this
        # owner thread. There is no executor, worker, nested transport or replay.
        self._active_business_action = action
        if action == "assemble":
            self._assembly_dispatched = True
        if action == "apply_source_color":
            self._context_changing_dispatched = True
        try:
            return asyncio.run(execute_business_with_call(
                self._business_call, ROOT, action, params,
                inspector_python=self.inspector_python))
        finally:
            self._active_business_action = None

    def stop(self, reason):
        self._owner_check()
        if not self.done:
            self.done = True
            self.report["status"] = reason
        for label, target, method in (("timer", self.timer, "Stop"),
                                      ("dispatcher", self.dispatcher, "ExitLoop")):
            if target is not None:
                try:
                    getattr(target, method)()
                except Exception as error:
                    self.report["cleanup_errors"].append(label + ":" + type(error).__name__[:80])

    def _on_timeout(self, event):
        # A mismatched event is not an authorization to consume a request.
        if self.done or event["who"] != "ResolveInternalHostTimer":
            return
        try:
            self.report["stage"] = "verify_tick_integrity"
            self._guard()
            self.report["ticks"] += 1
            if time.monotonic() - self.started_at >= self.lifetime_seconds:
                self.stop("lifetime_expired")
                return
            self.report["stage"] = "process_one_high_level_request"
            response = self.queue.process_one(self._context, self._dispatch)
            if response is not None:
                self.report["processed_requests"] += 1
                self.report["last_response_status"] = response["status"]
                if self._finish_connection_requested:
                    self.stop('completed_task_connection_finished')
                if self._context_changing_dispatched:
                    self.stop("new_working_copy_reconnect_required")
                if self.first_assembly and self._assembly_dispatched:
                    self.stop("first_assembly_finished_reconnect_required")
                if response["status"] != "ok":
                    self.stop("request_" + response["status"])
                elif self.report["processed_requests"] >= self.max_requests:
                    self.stop("request_limit_reached")
        except Exception as error:
            self.report["error_type"] = type(error).__name__[:80]
            self.stop("failed_closed")

    def run(self):
        self._guard()
        try:
            # This no-clobber publication is the single-host startup claim.
            # Acquire it before constructing UI or consuming any requests.
            self.report["status"] = "starting"
            self.report["stage"] = "claim_session_host"
            wallclock = time.time()
            self.report["started_at"] = wallclock
            self.report["expires_at"] = wallclock + self.lifetime_seconds
            self.queue.publish_host_record("started", dict(self.report))
            self.claimed = True
            self.report["stage"] = "get_native_ui_manager"
            ui = self.native_resolve.Fusion().UIManager
            self.report["stage"] = "construct_dispatcher"
            self.dispatcher = self.bmd.UIDispatcher(ui)
            self.report["stage"] = "construct_window"
            self.window = self.dispatcher.AddWindow(
                {"ID": "ResolveInternalHostWindow", "WindowTitle": "Local Resolve Host",
                 "Geometry": [100, 100, 400, 110]},
                ui.VGroup([ui.Label({"Text": "Private local session; close to stop."}),
                           ui.Button({"ID": "StopInternalHost", "Text": "Stop session"})]))
            self.window.On.ResolveInternalHostWindow.Close = lambda _ev: self.stop("window_closed")
            self.window.On.StopInternalHost.Clicked = lambda _ev: self.stop("stop_button")
            self.report["stage"] = "construct_timer"
            self.timer = ui.Timer({"ID": "ResolveInternalHostTimer",
                                   "Interval": self.poll_interval_ms, "SingleShot": False})
            if self.timer is None:
                raise HostError("native Timer constructor returned None")
            self.dispatcher.On.Timeout = self._on_timeout
            self.report["stage"] = "show_window_and_start_timer"
            self.window.Show()
            self.timer.Start()
            self.started_at = time.monotonic()
            self.report["status"] = "running"
            self.report["stage"] = "bounded_nonblocking_event_pump"
            # Official installed Python UIDispatcher.StepLoop(False) uses
            # UIManager.GetEvent(False). This bounds polling even if no timer
            # event arrives. A stuck native call itself cannot be preempted.
            max_steps = math.ceil(self.lifetime_seconds / 0.01) + 1
            steps = 0
            while not self.done and steps < max_steps:
                if time.monotonic() - self.started_at >= self.lifetime_seconds:
                    self.stop("lifetime_expired")
                    break
                self._owner_check()
                steps += 1
                if self.dispatcher.StepLoop(False) and not self.done:
                    self.stop("dispatcher_stopped")
                if not self.done:
                    time.sleep(0.01)
            if not self.done:
                self.stop("step_limit_reached")
        except Exception as error:
            self.report["error_type"] = type(error).__name__[:80]
            self.stop("failed_closed")
        finally:
            self.stop(self.report["status"])
            if self.window is not None:
                try:
                    self.window.Hide()
                except Exception as error:
                    self.report["cleanup_errors"].append("window:" + type(error).__name__[:80])
            if self.started_at is not None:
                self.report["elapsed_seconds"] = round(time.monotonic() - self.started_at, 6)
            if self.claimed:
                try:
                    self.queue.publish_host_record("stopped", dict(self.report))
                except Exception as error:
                    # A tampered/closed session cannot receive a trusted final record.
                    self.report["record_error_type"] = type(error).__name__[:80]
        return dict(self.report)


def run_host(native_resolve, bmd, *, session_directory, expected_session_sha256,
             expected_code_hashes, dependency_directory, lifetime_seconds=30.0,
             max_requests=1, poll_interval_ms=100, business_binding=None,
             inspector_python=None):
    raise HostError('旧 MCP 已停用；不能启动历史内部连接。请使用官方连接。')
    if any(name == "src" or name.startswith("src.") for name in sys.modules):
        raise HostError("a src package is already loaded; do not mix server runtimes")
    verify_code_hashes(expected_code_hashes)
    instance_path = ROOT / "scripts/resolve_internal_instance.py"
    instance = _exec_pinned_module("_montage_internal_instance", instance_path,
                                  expected_code_hashes[str(instance_path)])
    try:
        with instance.host_instance(ROOT):
            return _run_host_locked(native_resolve, bmd, session_directory=session_directory,
                expected_session_sha256=expected_session_sha256, expected_code_hashes=expected_code_hashes,
                dependency_directory=dependency_directory, lifetime_seconds=lifetime_seconds,
                max_requests=max_requests, poll_interval_ms=poll_interval_ms,
                business_binding=business_binding, inspector_python=inspector_python)
    finally:
        if sys.modules.get("_montage_internal_instance") is instance:
            sys.modules.pop("_montage_internal_instance", None)


def _run_host_locked(native_resolve, bmd, *, session_directory, expected_session_sha256,
                     expected_code_hashes, dependency_directory, lifetime_seconds=30.0,
                     max_requests=1, poll_interval_ms=100, business_binding=None,
                     inspector_python=None):
    """Run only when explicitly called by a reviewed Resolve Console bootstrap."""
    raise HostError('旧 MCP 已停用；不能启动历史内部连接。请使用官方连接。')
    _clear_orphan_script_attributes()
    if not isinstance(expected_session_sha256, str) or not re.fullmatch(
            r"[0-9a-f]{64}", expected_session_sha256):
        raise HostError("exact session SHA256 required")
    verify_code_hashes(expected_code_hashes)
    dependencies = _runtime_check(dependency_directory)
    if native_resolve is None or bmd is None:
        raise HostError("existing Console resolve and bmd objects required")
    if any(name == "src" or name.startswith("src.") for name in sys.modules):
        raise HostError("a src package is already loaded; do not mix server runtimes")
    if business_binding is not None and any(
            name.startswith("scripts.") and name not in {
                "scripts.resolve_internal_host", "scripts.resolve_internal_instance"}
            for name in sys.modules):
        raise HostError("business helpers are already loaded; do not reuse cached job code")
    queue_name = "_resolve_internal_queue_" + expected_session_sha256[:16]
    before_modules = set(sys.modules)
    previous_sys_path = list(sys.path)
    queue = None
    stage = "prepare_import_paths"
    try:
        for path in (dependencies, str(VENDOR_ROOT), str(ROOT)):
            if path not in sys.path:
                sys.path.insert(0, path)
        stage = "load_pinned_queue_module"
        queue_module = _exec_pinned_module(
            queue_name, QUEUE_PATH, expected_code_hashes[str(QUEUE_PATH)])
        stage = "open_and_verify_queue_session"
        queue = queue_module.FileQueue.open(session_directory)
        queue.verify_session(expected_session_sha256)
        # Install the native bootstrap before executing any server source.
        stage = "load_native_only_server"
        server = _exec_pinned_module(
            "src.server", SERVER_PATH, expected_code_hashes[str(SERVER_PATH)],
            bootstrap=native_resolve)
        if (getattr(server, "_INTERNAL_RESOLVE_ENABLED", False) is not True
                or getattr(server, "_INTERNAL_RESOLVE_HOST", None) is not native_resolve):
            raise HostError("server did not retain the internal native-only bootstrap")
        stage = "prepare_same_thread_controller"
        controller = InternalHost(
            native_resolve, bmd, queue, server, session_sha256=expected_session_sha256,
            code_guard=lambda: verify_code_hashes(expected_code_hashes),
            lifetime_seconds=lifetime_seconds, max_requests=max_requests,
            poll_interval_ms=poll_interval_ms, business_binding=business_binding,
            inspector_python=inspector_python)
        if inspector_python is not None:
            # Startup-only descriptor; never recovered from request params or
            # Resolve's own sys.executable (which points to the GUI executable).
            controller.report["inspector_python"] = dict(inspector_python)
        if business_binding is not None:
            controller.report["business_plan_path"] = business_binding["plan_path"]
            controller.report["business_plan_sha256"] = business_binding["plan_sha256"]
        controller.report["startup_manifest_sha256"] = hashlib.sha256(
            "\n".join(key + ":" + expected_code_hashes[key]
                      for key in sorted(expected_code_hashes)).encode("utf-8")).hexdigest()
        controller.report["dependency_directory"] = dependencies
        controller.report["python_version"] = list(sys.version_info[:3])
        stage = "run_same_thread_controller"
        return controller.run()
    except Exception as error:
        raise HostError("internal host startup failed at " + stage
                        + " (" + type(error).__name__ + ")") from error
    finally:
        if queue is not None:
            queue.close()
        _forget_modules({name for name in set(sys.modules) - before_modules
            if (name == queue_name or name == "src" or name.startswith("src.")
                    or name == "scripts" or name.startswith("scripts."))})
        # The embedded server also inserts its src directory. Restore the exact
        # caller path, including order and duplicates, after this finite host.
        sys.path[:] = previous_sys_path
