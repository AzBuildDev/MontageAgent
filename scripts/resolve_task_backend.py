"""Immutable production-task routing, separate from model MCP configuration.

Only new plans consume deployment policy. An existing task never changes
backend on reconnect, policy edits, missing configuration, or native failure.
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import re
import stat

from scripts.resolve_backend import BACKEND as OFFICIAL, _create
from scripts.resolve_official_mcp import decode_json

LEGACY = 'montage-legacy-v1'
PIN = 'resolve-backend.json'
POLICY = 'resolve-backend-policy.json'
CREATIVE_PENDING = 'creative-delivery-pending.json'
CREATIVE_SEAL = 'creative-delivery-publication.json'
FORMAT = 'montage-task-resolve-backend-1'


class TaskBackendError(ValueError):
    pass


def _read(path, limit=65536):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o022 or info.st_nlink != 1 or info.st_size > limit):
            raise TaskBackendError('unsafe task backend artifact')
        with os.fdopen(fd, 'rb', closefd=False) as stream:
            data = stream.read(limit + 1)
        if len(data) > limit:
            raise TaskBackendError('task backend artifact exceeds limit')
        result = decode_json(data)
        if not isinstance(result, dict):
            raise TaskBackendError('task backend artifact must be an object')
        return result
    finally:
        os.close(fd)


def deployment_backend(workspace):
    """New tasks always use official; historical policy never enables legacy."""
    workspace = Path(workspace)
    path = workspace / 'work' / POLICY
    if not os.path.lexists(path):
        return OFFICIAL
    if path.resolve() != path:
        raise TaskBackendError('backend policy must not use symlinks')
    value = _read(path)
    if (set(value) != {'format', 'backend'} or value['format'] != 'montage-resolve-backend-policy-1'
            or not isinstance(value['backend'], str) or value['backend'] not in {OFFICIAL, LEGACY}):
        raise TaskBackendError('unknown deployment backend; no fallback')
    return OFFICIAL


def _plan(workspace, plan_path, digest):
    from scripts.openmontage_resolve import plan_sha256
    workspace, path = Path(workspace), Path(plan_path)
    if (not workspace.is_absolute() or workspace.resolve(strict=True) != workspace
            or not path.is_absolute() or path.resolve(strict=True) != path
            or path.parent.parent != workspace / 'work'
            or not re.fullmatch(r'openmontage-app-[A-Za-z0-9_-]+', path.parent.name)
            or path.name != 'assembly-plan.json'
            or not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest)):
        raise TaskBackendError('backend requires an exact generated task and plan SHA')
    plan = _read(path, 4 * 1024 * 1024)
    if (plan.get('format') != 'openmontage-resolve-assembly-1'
            or plan.get('plan_sha256') != digest or plan_sha256(plan) != digest):
        raise TaskBackendError('task plan changed; backend cannot be reassigned')
    return path, plan


def _binding(path, digest, backend):
    return {'format': FORMAT, 'backend': backend, 'job_id': path.parent.name,
            'plan_path': str(path), 'plan_sha256': digest}


def creative_publication_incomplete(job):
    return os.path.lexists(job / CREATIVE_PENDING) and not os.path.lexists(job / CREATIVE_SEAL)


def task_backend(workspace, plan_path, digest):
    path, plan = _plan(workspace, plan_path, digest)
    if creative_publication_incomplete(path.parent):
        raise TaskBackendError('创意调色副本尚未完成发布，请从技术父任务继续制作。')
    backend = plan.get('resolve_backend')
    pin = path.parent / PIN
    exists = os.path.lexists(pin)
    if 'resolve_backend' not in plan:
        if exists:
            raise TaskBackendError('backend marker removed from bound task plan')
        return {'backend': LEGACY, 'binding_status': 'legacy_unbound'}
    if not isinstance(backend, str) or backend not in {OFFICIAL, LEGACY}:
        raise TaskBackendError('unknown task backend; no fallback')
    if backend == LEGACY and not exists:
        # Historical legacy variant builders copy the hashed parent plan.
        # Its explicit legacy marker still fixes routing independently of the
        # deployment policy; it can never acquire official write readiness.
        return {'backend': LEGACY, 'binding_status': 'plan_bound_legacy'}
    if not exists or pin.resolve() != pin or _read(pin) != _binding(path, digest, backend):
        raise TaskBackendError('task backend binding missing or changed; no fallback')
    return {'backend': backend, 'binding_status': 'pinned'}


@contextmanager
def _task_lock(directory):
    fd = os.open(directory / '.resolve-backend.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_nlink != 1):
            raise TaskBackendError('unsafe task backend lock')
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield fd
    finally:
        os.close(fd)


def bind_new_job(workspace, plan_path, digest):
    path, plan = _plan(workspace, plan_path, digest)
    backend = plan.get('resolve_backend')
    if not isinstance(backend, str) or backend not in {OFFICIAL, LEGACY}:
        raise TaskBackendError('new task must bind its backend inside the hashed plan')
    with _task_lock(path.parent):
        if creative_publication_incomplete(path.parent):
            raise TaskBackendError('创意调色副本尚未完成发布，请从技术父任务继续制作。')
        pin = path.parent / PIN
        if os.path.lexists(pin):
            return task_backend(workspace, plan_path, digest)
        for name in ('resolve-receipt.json', 'execution-attempt.json',
                     'native-recovery-intent.json', 'native-recovery-current.json'):
            if os.path.lexists(path.parent / name):
                raise TaskBackendError('attempted task cannot acquire a new backend')
        _create(pin, _binding(path, digest, backend))
        return task_backend(workspace, plan_path, digest)


def require_legacy(workspace, plan_path, digest):
    raise TaskBackendError('旧 MCP 已停用；请使用官方连接创建新任务。历史任务与恢复记录保留，不能改走旧连接或重放。')


# No business mutator is claimed ready merely because diagnostics succeeded.
# Add commands here only after the corresponding fixed adapter is accepted.
OFFICIAL_BUSINESS_COMMANDS = frozenset({'execute_openmontage_edit','open_openmontage_working_copy',
    'create_openmontage_capture_continuation',
    'inspect_openmontage_picture','commit_openmontage_picture_review',
    'review_openmontage_picture_ai','adopt_openmontage_picture_ai',
    'inspect_openmontage_source_color','prepare_openmontage_source_color','execute_openmontage_source_color','resume_openmontage_source_color',
    'prepare_openmontage_color_balance','apply_openmontage_color_balance','check_openmontage_color_balance','revise_openmontage_color_balance',
    'review_openmontage_color_balance',
    'prepare_openmontage_creative_finishing','apply_openmontage_creative_finishing','review_openmontage_creative_finishing',
    'inspect_openmontage_creative_delivery_inputs','publish_openmontage_creative_delivery',
    'prepare_openmontage_hdr_technical_candidates','inspect_openmontage_hdr_managed_plan','apply_openmontage_hdr_technical_candidates',
    'render_openmontage_hdr_pq_review','reconcile_openmontage_hdr_pq_queue','revise_openmontage_hdr_pq_peak',
    'analyze_openmontage_hdr_creative_dolby','export_openmontage_hdr_master','confirm_openmontage_hdr_master',
    'export_openmontage_compact_delivery',
    'prepare_openmontage_music','apply_openmontage_music','reconcile_openmontage_music','reconcile_openmontage_delivery_settings','reconcile_openmontage_delivery_start','reconcile_openmontage_completed_delivery',
    'render_openmontage_final','commit_openmontage_final_review'})
CONNECTION_COMMANDS = frozenset({'inspect_resolve_connection', 'connect_resolve_connection'})


def _has_backend_marker(plan_path):
    path = Path(plan_path)
    if os.path.lexists(path.parent / PIN):
        return True
    if not os.path.lexists(path):
        return False
    return 'resolve_backend' in _read(path, 4 * 1024 * 1024)


def guard_bridge_command(workspace, command, params):
    from scripts.resolve_internal_instance import native_write_pending
    raw = params.get('plan_path')
    native_pending = native_write_pending(workspace)
    pending_color_recovery = False
    if command == 'resume_openmontage_source_color' and native_pending and isinstance(raw, str):
        path = Path(raw)
        if path.name == 'assembly-plan.json' and path.parent.parent == Path(workspace) / 'work':
            from scripts.resolve_color_recovery_publication import interrupted_color_advice
            pending_color_recovery = interrupted_color_advice(workspace, path, params.get('plan_sha256')) is not None
    if command == 'revise_openmontage_color_balance' and native_pending and isinstance(raw, str):
        from scripts.resolve_gain_revision_recovery import pending_gain_recovery
        pending_color_recovery = pending_gain_recovery(workspace, raw, params.get('plan_sha256')) == 'active'
    if command == 'apply_openmontage_creative_finishing' and native_pending and isinstance(raw, str):
        from scripts.resolve_creative_apply_recovery import pending_creative_apply, pending_creative_export
        digest=params.get('plan_sha256')
        pending_color_recovery=(pending_creative_apply(workspace,raw,digest)=='active'
                                or pending_creative_export(workspace,raw,digest)=='active')
    if native_pending and command not in {
            'inspect_resolve_connection', 'inspect_internal_resolve_connection',
            'list_openmontage_jobs', 'read_openmontage_configuration', 'inspect_environment',
            'list_runs', 'inspect_run', 'read_user_guidance','reconcile_openmontage_hdr_pq_queue',
            'export_openmontage_compact_delivery',
            'reconcile_openmontage_music','reconcile_openmontage_delivery_settings','reconcile_openmontage_delivery_start','reconcile_openmontage_completed_delivery'} and not pending_color_recovery:
        raise TaskBackendError('已有原生写入结果待核对；本次未派发任何写入，也不会通过新任务绕过。')
    if not isinstance(raw, str):
        return
    path = Path(raw)
    if (path.name != 'assembly-plan.json' or not path.parent.name.startswith('openmontage-app-')
            or path.parent.parent != Path(workspace) / 'work'):
        return  # Other production profiles retain their own path contracts.
    if not _has_backend_marker(raw):
        return  # Existing legacy input validation/operation guards stay intact.
    route = task_backend(workspace, raw, params.get('plan_sha256'))
    if route['backend'] == LEGACY:
        raise TaskBackendError('旧 MCP 已停用；历史任务仅供查看，请使用官方连接创建新任务。')
    if (route['backend'] == OFFICIAL and command not in CONNECTION_COMMANDS
            and command not in OFFICIAL_BUSINESS_COMMANDS):
        raise TaskBackendError('Resolve 已连接能力与制作能力分开核验；此任务的制作动作尚未迁移，未派发写入，也不会回退旧连接。')
