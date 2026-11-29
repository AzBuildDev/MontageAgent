"""Choose a closed color lineage without synthesizing recovery records.

This is file evidence only. Neither branch grants current picture approval or
native write authority; the caller must still establish its own live proofs.
"""
from __future__ import annotations

import os
from pathlib import Path


# Borrowing is read-only and limited to the exact live producer's purpose.
_COLOR_READ_PURPOSES=frozenset({'apply_recovered_music','capture_picture',
    'prepare_recovered_picture_review','inspect_recovered_child','deliver_recovered_music'})


def validate_color_read_lease(token,workspace,job,digest,*,context=None):
    from scripts.resolve_color_file_read import _FileRead,validate_file_read
    if type(token) is _FileRead:
        return validate_file_read(token,workspace,job,digest,context=context)
    from scripts.resolve_internal_instance import _validate_native_lease
    state=_validate_native_lease(token,workspace,job,digest,context=context)
    if state.purpose not in _COLOR_READ_PURPOSES:
        raise ValueError('native purpose cannot borrow color evidence')
    return state


def color_guard_read_lease(guard,purpose):
    """Derive private reader authority only from the real bound producer guard."""
    from scripts.resolve_recovered_timeline_backend import RecoveredCaptureBackend,RecoveredReviewBackend
    cls,method=({'capture_picture':(RecoveredCaptureBackend,'before_capture_publish'),
        'prepare_recovered_picture_review':(RecoveredReviewBackend,'before_review_publish')})[purpose]
    owner=getattr(guard,'__self__',None)
    if not isinstance(owner,cls):return None
    if getattr(guard,'__func__',None) is not getattr(cls,method):
        raise ValueError('color evidence reader requires its exact producer guard')
    token=getattr(owner,'_native_lease',None)
    state=validate_color_read_lease(token,owner.workspace,owner.job.name,owner.digest,context=owner.expected_context)
    if state.backend() is not owner or state.purpose!=purpose:
        raise ValueError('color evidence guard has another owner or purpose')
    return token


def bind_color_lineage(workspace, job, plan, digest, receipt, *, _lease=None):
    workspace=Path(workspace);job=Path(job)
    if _lease is not None:
        validate_color_read_lease(_lease,workspace,job.name,digest)
    variant=receipt.get('source_color_variant')
    if not isinstance(variant,dict) or not variant:
        raise ValueError('color attachment requires an explicit color child lineage')
    kind=variant.get('publication_kind')
    if kind=='creative_finishing':
        from scripts.openmontage_creative_publication import validate_creative_job
        result=validate_creative_job(workspace,job,plan,digest,receipt)
        if _lease is not None:
            validate_color_read_lease(_lease,workspace,job.name,digest,context=result['context'])
        return result
    if 'publication_kind' in variant:
        if kind!='checkpoint_recovery':
            raise ValueError('unknown color child publication kind')
        from scripts.resolve_color_recovery_publication import validate_checkpoint_recovery
        result=validate_checkpoint_recovery(workspace,job,plan,digest,receipt)
        if _lease is not None:
            validate_color_read_lease(_lease,workspace,job.name,digest,context=result['context'])
        return result
    if any(os.path.lexists(job/name) for name in
           ('recovery-publication.json','source-color-recovery.json','recovery-publication-pending.json')):
        raise ValueError('recovery child cannot be attached as ordinary completed color')
    from scripts.resolve_color_child_binding import bind_completed_color_child
    result=(bind_completed_color_child(workspace,str(job/'assembly-plan.json'),digest) if _lease is None else
            bind_completed_color_child(workspace,str(job/'assembly-plan.json'),digest,_lease=_lease))
    if result.get('plan')!=plan or result.get('receipt')!=receipt:
        raise ValueError('completed color lineage changed during selection')
    return result
