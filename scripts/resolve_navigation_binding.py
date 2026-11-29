"""Bind navigation to a proven official assembly or completed/recovered child.

This prepares no native authority and performs no Resolve calls. The caller
must hold the host lease while using and rechecking the returned proof.
"""
from __future__ import annotations

from pathlib import Path

from scripts.resolve_navigation_state import NavigationSequence
from scripts.resolve_navigation_verifier import _stable_read
from scripts.resolve_official_mcp import OFFICIAL_BINARY
from scripts.resolve_production_backend import _sha
from scripts.resolve_task_backend import OFFICIAL


def _check_sources(proof):
    for path, digest in proof.sources.items():
        try:
            actual = _sha(Path(path))
        except (FileNotFoundError, NotADirectoryError) as error:
            raise ValueError('找不到任务素材：' + path + '。请连接原素材所在的硬盘，并确认文件仍在原位置。') from error
        except PermissionError as error:
            raise ValueError('无法读取任务素材：' + path + '。请检查硬盘访问权限。') from error
        if actual != digest:
            raise ValueError('navigation source media changed')


def prepare_navigation_binding(workspace, plan_path, digest, journal):
    from scripts.openmontage_preview import load_job
    from scripts.resolve_internal_transport import client_code_sha256
    from scripts.resolve_timeline_backend import OfficialTimelineBackend

    workspace, plan_path, journal = Path(workspace), Path(plan_path), Path(journal)
    if (workspace.resolve(strict=True) != workspace or plan_path.resolve(strict=True) != plan_path
            or journal.resolve(strict=True) != journal or not journal.is_dir()
            or journal.parent != plan_path.parent or not journal.name.startswith('native-official-navigation-')):
        raise ValueError('navigation binding requires an exact new task journal')
    job = plan_path.parent
    receipt, receipt_sha = _stable_read(job/'resolve-receipt.json', 4*1024*1024)
    variants = {key for key in receipt if key.endswith('_variant')}
    if not variants:
        loaded_job, plan, loaded_receipt = load_job(workspace, str(plan_path), digest)
        if loaded_job != job or plan.get('resolve_backend') != OFFICIAL or loaded_receipt != receipt:
            raise ValueError('navigation receipt changed or task is not bound to official backend')
        proof = OfficialTimelineBackend(workspace, str(plan_path), digest)
    elif variants == {'source_color_variant'}:
        from scripts.resolve_recovered_timeline_backend import RecoveredTimelineBackend
        proof = RecoveredTimelineBackend(workspace, str(plan_path), digest)
        if proof.job != job or proof.plan.get('resolve_backend') != OFFICIAL:
            raise ValueError('navigation requires the bound recovered official task')
    else:
        raise ValueError('navigation child publication requires its own provenance proof')
    proof._check_anchors()
    _check_sources(proof)
    current_receipt, current_sha = _stable_read(job/'resolve-receipt.json', 4*1024*1024)
    if current_receipt != receipt or current_sha != receipt_sha or proof.receipt != receipt:
        raise ValueError('navigation receipt changed while proving assembly')
    project = receipt['project']
    working = receipt['working_timeline']
    timeline = {'id': working['id'], 'name': working['name']}
    source_id = receipt['source_timeline']['id']
    NavigationSequence(project, timeline, source_id)
    binding = {'format':'montage-official-navigation-binding-1', 'backend':OFFICIAL,
        'job_id':job.name, 'plan_path':str(plan_path), 'plan_sha256':digest,
        'journal_directory':str(journal), 'project':dict(project), 'timeline':timeline,
        'source_timeline_id':source_id, 'receipt_sha256':receipt_sha,
        'client_code_sha256':client_code_sha256(), 'official_binary_sha256':_sha(OFFICIAL_BINARY)}
    proof._check_anchors()
    if _stable_read(job/'resolve-receipt.json', 4*1024*1024)[1] != receipt_sha:
        raise ValueError('navigation receipt changed during binding')
    _check_sources(proof)
    return binding, proof
