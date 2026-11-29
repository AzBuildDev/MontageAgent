"""Closed music evidence shared by audio state and subsequent delivery gates."""
from pathlib import Path

from scripts.resolve_backend import canonical
from scripts.resolve_music_reconciliation import Evidence


def validated_music_publication(workspace, job, digest, candidate, *, _lease=None):
    if _lease is not None:
        from scripts.resolve_music_backend import _check_soundtrack_lease
        _check_soundtrack_lease(_lease,workspace,job,digest)
    proof = candidate.get('official_music') if type(candidate) is dict else None
    kind = proof.get('format') if type(proof) is dict else None
    if kind == 'montage-recovered-music-publication-1':
        from scripts.resolve_music_backend import validate_published_recovered_music
        result = validate_published_recovered_music(workspace, job, digest, candidate, _return_evidence=True, **({} if _lease is None else {'_lease':_lease}))
    elif kind == 'montage-reconciled-music-publication-1':
        from scripts.resolve_music_reconciliation_publication import validate_reconciled_music
        result = validate_reconciled_music(workspace, job, digest, candidate, **({} if _lease is None else {'_lease':_lease}))
    else:
        raise ValueError('unknown official music publication type')
    if canonical(result['candidate']) != canonical(candidate):
        raise ValueError('validated music candidate differs')
    evidence = Evidence()
    for path, sha in result['anchors'].items():
        limit = 128 * 1024 * 1024
        if path == result['input_binding']['soundtrack_path']:
            size = result['input_binding']['audio_probe'].get('size_bytes')
            if type(size) is int and size > 0: limit = max(limit, size)
        evidence.pin(Path(path), json_file=False, limit=limit)
        if evidence.anchors[path] != sha:
            raise ValueError('music publication changed after independent validation')
    evidence.check_identities()
    if _lease is not None:_check_soundtrack_lease(_lease,workspace,job,digest)
    return result
