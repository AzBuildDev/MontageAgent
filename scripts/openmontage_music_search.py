"""Proposal music search and selected acquisition through pinned OpenMontage.

Search never downloads audio. Acquisition accepts a stored candidate identity,
not an arbitrary URL or output path, and only registers a probed new local file.
Neither operation prepares music, touches Resolve, or grants listening approval.
"""
from __future__ import annotations

import fcntl
import json
import math
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import quote, urlsplit
import uuid

from scripts.candidate_geometry_plan import write_json
from scripts.openmontage_audio import audio_probe
from scripts.openmontage_project import engine_root

LICENSE_URL = 'https://pixabay.com/service/license-summary/'
_WORKER = """
import json, os, ssl, sys
if not ssl.get_default_verify_paths().cafile and not os.environ.get('SSL_CERT_FILE'):
    import certifi
    os.environ['SSL_CERT_FILE'] = certifi.where()
sys.path.insert(0, sys.argv[1])
from tools.audio.pixabay_music import PixabayMusic
request = json.load(sys.stdin)
tool = PixabayMusic()
try:
    if request['action'] == 'search':
        value = tool._search(request['inputs'])
    elif request['action'] == 'download':
        value = str(tool._download(request['track'], request['inputs']))
    else:
        raise ValueError('Unknown music operation')
    print(json.dumps({'ok': True, 'value': value}))
except Exception as exc:
    print(json.dumps({'ok': False, 'error': type(exc).__name__ + ': ' + str(exc)}))
"""


def upstream_music(workspace: Path, request: dict):
    root = engine_root(workspace)
    if root is None:
        raise ValueError('Local OpenMontage engine is required for online music')
    result = subprocess.run([str(root / '.venv/bin/python'), '-c', _WORKER, str(root)],
        input=json.dumps(request), cwd=root, capture_output=True, text=True, timeout=120,
        env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'})
    if result.returncode:
        raise ValueError('OpenMontage online music worker failed')
    value = json.loads(result.stdout)
    if not value['ok']:
        raise ValueError('Pixabay music search/download failed: ' + value['error'])
    return value['value']


def validate_search(query, min_duration, max_duration):
    if not isinstance(query, str) or not 1 <= len(query.strip()) <= 300:
        raise ValueError('Music query must contain 1..300 characters')
    if any(type(v) not in (int, float) or not math.isfinite(v) for v in (min_duration, max_duration)):
        raise ValueError('Music durations must be finite numbers')
    if not 1 <= min_duration <= max_duration <= 600:
        raise ValueError('Music durations must satisfy 1 <= minimum <= maximum <= 600')


def library_root(workspace: Path) -> Path:
    root = (workspace / 'music_library').resolve()
    if not root.is_relative_to(workspace.resolve()):
        raise ValueError('Music library must stay in selected workspace')
    return root


def checked_audio_url(value) -> str:
    if not isinstance(value, str):
        raise ValueError('Missing provider audio URL')
    if value.startswith('//'):
        value = 'https:' + value
    url = urlsplit(value)
    if (url.scheme != 'https' or url.netloc != 'cdn.pixabay.com'
            or not url.path.startswith('/audio/') or not url.path.endswith('.mp3')):
        raise ValueError('Candidate is not a Pixabay audio download')
    return value


def search_music(workspace: Path, query: str, min_duration: float, max_duration: float) -> dict:
    validate_search(query, min_duration, max_duration)
    root = library_root(workspace)
    query = query.strip()
    rows = upstream_music(workspace, {'action': 'search', 'inputs': {
        'query': query, 'min_duration': min_duration, 'max_duration': max_duration}})
    source_url = 'https://pixabay.com/music/search/' + quote(re.sub(r'\s+', '-', query.lower()), safe='-') + '/'
    tracks, retained, seen = [], {}, set()
    for row in rows:
        identity, duration = row.get('pixabay_id'), row.get('duration')
        if (type(identity) is not int or identity <= 0 or identity in seen
                or type(duration) not in (int, float) or not math.isfinite(duration)
                or not min_duration <= duration <= max_duration):
            continue
        try:
            audio_url = checked_audio_url(row.get('audio_url'))
        except ValueError:
            continue
        seen.add(identity)
        track_id = str(identity)
        track = {'id': track_id, 'title': str(row.get('title') or 'Unknown'),
            'artist': str(row.get('artist') or 'Unknown'), 'duration_seconds': duration,
            'source_url': source_url, 'license_url': LICENSE_URL,
            'rights_basis': 'provider_metadata_not_independent_license_check'}
        tracks.append(track)
        retained[track_id] = {**track, 'audio_url': audio_url}
        if len(tracks) == 10:
            break
    search_id = uuid.uuid4().hex
    receipt = root / 'searches' / search_id / 'search.json'
    receipt.parent.mkdir(parents=True)
    result = {'status': 'music_candidates', 'provider': 'pixabay_music', 'search_id': search_id,
        'query': query, 'min_duration': min_duration, 'max_duration': max_duration,
        'tracks': tracks, 'audio_review': 'audio_not_reviewed', 'receipt_path': str(receipt)}
    write_json(receipt, {**result, 'download_candidates': retained})
    return result


def download_music(workspace: Path, search_id: str, track_id: str, rights_confirmed: bool) -> dict:
    if rights_confirmed is not True:
        raise ValueError('Confirm selected music download and review its rights first')
    if not isinstance(search_id, str) or not re.fullmatch(r'[0-9a-f]{32}', search_id):
        raise ValueError('Invalid music search identity')
    root = library_root(workspace)
    receipt = (root / 'searches' / search_id / 'search.json').resolve()
    if not receipt.is_relative_to(root):
        raise ValueError('Music search receipt is outside selected workspace')
    search = json.loads(receipt.read_text())
    if search['search_id'] != search_id or search['provider'] != 'pixabay_music':
        raise ValueError('Music search identity changed')
    candidate = search['download_candidates'].get(track_id)
    if candidate is None:
        raise ValueError('Selected music is not a stored search candidate')
    if candidate['id'] != track_id:
        raise ValueError('Music search candidate identity changed')
    public = {k: v for k, v in candidate.items() if k != 'audio_url'}
    if public not in search['tracks']:
        raise ValueError('Music search candidate binding changed')
    audio_url = checked_audio_url(candidate['audio_url'])
    acquisition_id = uuid.uuid4().hex
    attempt = workspace / 'work' / ('music-download-' + acquisition_id)
    attempt.mkdir(parents=True)
    output = attempt / 'Track.mp3'
    operation = {'status': 'downloading', 'search_id': search_id, 'track_id': track_id,
        'output_path': str(output), 'audio_review': 'audio_not_reviewed', 'final_film': False}
    write_json(attempt / 'operation.json', operation)
    try:
        returned = upstream_music(workspace, {'action': 'download',
            'track': {'title': candidate['title'], 'audio_url': audio_url},
            'inputs': {'output_path': str(output)}})
        if Path(returned).resolve() != output.resolve():
            raise ValueError('Music worker returned a different file')
        probe = audio_probe(output)
        if not search['min_duration'] <= probe['duration_seconds'] <= search['max_duration']:
            raise ValueError('Downloaded music duration is outside the selected search range')
        metadata = {'title': candidate['title'], 'artist': candidate['artist'],
            'description': f"Pixabay search: {search['query']}; provider track {track_id}. Not auditioned.",
            'source_url': candidate['source_url'], 'license_url': candidate['license_url'],
            'credit': f"{candidate['title']} by {candidate['artist']} via Pixabay. Check track rights before publication.",
            'modifications': 'Downloaded MP3; no editorial processing.'}
        catalog = root / 'catalog.json'
        with (root / '.acquisition.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            entries = json.loads(catalog.read_text()) if catalog.exists() else {}
            published = root / 'downloads' / (acquisition_id + '.mp3')
            published.parent.mkdir(parents=True, exist_ok=True)
            entries[published.relative_to(root).as_posix()] = metadata
            temporary = attempt / 'catalog.pending.json'
            write_json(temporary, entries)
            output.replace(published)
            try:
                temporary.replace(catalog)
            except OSError:
                published.replace(output)
                raise
        track = {'name': published.name, 'path': str(published), 'duration_seconds': probe['duration_seconds'],
            'metadata': metadata}
        operation.update(status='downloaded_registered_not_reviewed', output_path=str(published), track=track,
            source_metadata=public, measured_audio=probe)
        write_json(attempt / 'operation.json', operation)
        return track
    except Exception as exc:
        operation.update(status='failed', error=str(exc))
        write_json(attempt / 'operation.json', operation)
        raise
