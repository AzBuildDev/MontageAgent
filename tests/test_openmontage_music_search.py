import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts import macos_app_bridge as bridge
from scripts import openmontage_music_search as music


class OnlineMusicTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.library = self.root / 'music_library'
        self.library.mkdir()
        (self.library / 'old.wav').write_bytes(b'old music')
        (self.library / 'catalog.json').write_text(json.dumps({'old.wav': {'credit': 'Existing credit'}}))
        self.source = self.root / 'original.mp4'
        self.source.write_bytes(b'original source')
        self.db = self.root / 'semantic-index.sqlite'
        self.db.write_bytes(b'unchanged test database boundary')
        self.before = {p: p.read_bytes() for p in (self.source, self.db, self.library / 'old.wav')}

    def row(self, identity=10, duration=45, **changes):
        return {'pixabay_id': identity, 'title': 'Quiet piano', 'artist': 'Composer',
            'duration': duration, 'audio_url': 'https://cdn.pixabay.com/audio/test/track.mp3', **changes}

    def search(self, rows=None):
        with patch.object(music, 'upstream_music', return_value=rows or [self.row()]) as worker:
            value = music.search_music(self.root, ' quiet piano ', 30, 120)
        worker.assert_called_once_with(self.root, {'action': 'search', 'inputs': {
            'query': 'quiet piano', 'min_duration': 30, 'max_duration': 120}})
        return value

    def download(self, search, *, measured=45):
        def worker(workspace, request):
            self.assertEqual(request['action'], 'download')
            self.assertEqual(request['track']['audio_url'], self.row()['audio_url'])
            output = Path(request['inputs']['output_path'])
            self.assertTrue(output.is_relative_to(self.root / 'work'))
            output.write_bytes(b'new downloaded audio')
            return str(output)
        with patch.object(music, 'upstream_music', side_effect=worker), patch.object(music, 'audio_probe', return_value={
                'duration_seconds': measured, 'sample_rate': 48000, 'channels': 2, 'codec': 'mp3', 'size_bytes': 20}):
            return music.download_music(self.root, search['search_id'], '10', True)

    def assert_preserved(self):
        for path, data in self.before.items():
            self.assertEqual(path.read_bytes(), data)
        self.assertFalse(list(self.root.rglob('music-current.json')))
        self.assertFalse(list(self.root.rglob('final-review-current.json')))

    def test_search_is_metadata_only_exact_duration_not_upstream_first_result_fallback(self):
        value = self.search([self.row(1, 10), self.row(10), self.row(10), self.row(20, None),
            self.row(30, float('nan')), self.row(40, 121), self.row(None),
            self.row(50, audio_url='file:///etc/passwd'), self.row(60, audio_url='https://evil.test/audio/a.mp3')])
        self.assertEqual([t['id'] for t in value['tracks']], ['10'])
        self.assertEqual(value['audio_review'], 'audio_not_reviewed')
        self.assertNotIn('audio_url', value['tracks'][0])
        self.assertTrue(Path(value['receipt_path']).is_file())
        self.assertEqual([p.name for p in self.library.rglob('*.wav')], ['old.wav'])
        self.assertFalse(list(self.library.rglob('*.mp3')))
        self.assert_preserved()

    def test_empty_search_never_relaxes_duration_or_changes_catalog(self):
        with patch.object(music, 'upstream_music', return_value=[self.row(duration=1)]):
            value = music.search_music(self.root, 'piano', 30, 120)
        self.assertEqual(value['tracks'], [])
        self.assertEqual(json.loads((self.library / 'catalog.json').read_text()), {'old.wav': {'credit': 'Existing credit'}})

    def test_validation_happens_before_provider_call(self):
        with patch.object(music, 'upstream_music') as worker:
            for query, low, high in [('', 1, 100), (' ' * 10, 1, 100), ('x' * 301, 1, 100),
                    ('piano', True, 120), ('piano', 1, float('inf')), ('piano', 121, 120), ('piano', 0, 120), ('piano', 1, 601)]:
                with self.subTest(query=query, low=low, high=high), self.assertRaises(ValueError):
                    music.search_music(self.root, query, low, high)
            worker.assert_not_called()

    def test_success_registers_measured_file_credits_without_preparation(self):
        result = self.download(self.search())
        self.assertTrue(Path(result['path']).is_relative_to(self.library / 'downloads'))
        self.assertEqual(Path(result['path']).read_bytes(), b'new downloaded audio')
        catalog = json.loads((self.library / 'catalog.json').read_text())
        self.assertEqual(catalog['old.wav'], {'credit': 'Existing credit'})
        metadata = catalog[Path(result['path']).relative_to(self.library).as_posix()]
        self.assertEqual(metadata, result['metadata'])
        self.assertIn('Check track rights', metadata['credit'])
        operation = json.loads(next((self.root / 'work').glob('music-download-*/operation.json')).read_text())
        self.assertEqual(operation['status'], 'downloaded_registered_not_reviewed')
        self.assertEqual(operation['output_path'], result['path'])
        self.assertFalse(operation['final_film'])
        self.assert_preserved()

    def test_catalog_publication_failure_returns_audio_to_attempt_not_library(self):
        search = self.search()
        before = (self.library / 'catalog.json').read_bytes()
        original = Path.replace
        def replace(path, target):
            if path.name == 'catalog.pending.json':
                raise OSError('catalog publication refused')
            return original(path, target)
        with patch.object(Path, 'replace', replace), self.assertRaisesRegex(OSError, 'publication refused'):
            self.download(search)
        self.assertFalse(list(self.library.rglob('*.mp3')))
        self.assertEqual((self.library / 'catalog.json').read_bytes(), before)
        self.assertEqual(len(list((self.root / 'work').glob('music-download-*/Track.mp3'))), 1)
        self.assert_preserved()

    def test_worker_delegates_only_search_or_selected_download_and_keeps_tls_verification(self):
        module = self.root / 'tools/audio'
        module.mkdir(parents=True)
        (self.root / 'tools/__init__.py').write_text('')
        (module / '__init__.py').write_text('')
        (module / 'pixabay_music.py').write_text('''
import os
class PixabayMusic:
    def execute(self, *args):
        raise AssertionError('auto-first execute must never run')
    def _search(self, inputs):
        return {'action': 'search', 'inputs': inputs, 'cafile': os.environ.get('SSL_CERT_FILE')}
    def _download(self, track, inputs):
        return 'chosen-' + track['title']
''')
        prefix = "import ssl, types, sys\nssl.get_default_verify_paths = lambda: types.SimpleNamespace(cafile=None)\nsys.modules['certifi'] = types.SimpleNamespace(where=lambda: '/verified/cacert.pem')\n"
        for action, configured in [('search', None), ('search', '/caller/cacert.pem'), ('download', None), ('unknown', None)]:
            environment = dict(os.environ)
            environment.pop('SSL_CERT_FILE', None)
            if configured:
                environment['SSL_CERT_FILE'] = configured
            request = {'action': action, 'inputs': {'query': 'piano'}, 'track': {'title': 'exact'}}
            result = subprocess.run([sys.executable, '-B', '-c', prefix + music._WORKER, str(self.root)],
                input=json.dumps(request), cwd=self.root, env=environment, capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            payload = json.loads(result.stdout)
            if action == 'search':
                self.assertTrue(payload['ok'])
                self.assertEqual(payload['value']['cafile'], configured or '/verified/cacert.pem')
                self.assertEqual(payload['value']['inputs'], request['inputs'])
            elif action == 'download':
                self.assertEqual(payload['value'], 'chosen-exact')
            else:
                self.assertFalse(payload['ok'])
                self.assertIn('Unknown music operation', payload['error'])
        self.assertNotIn('_create_unverified_context', music._WORKER)

    def test_wrong_duration_retains_failure_outside_library_and_old_catalog(self):
        value = self.search()
        before = (self.library / 'catalog.json').read_bytes()
        with self.assertRaisesRegex(ValueError, 'duration'):
            self.download(value, measured=10)
        self.assertEqual((self.library / 'catalog.json').read_bytes(), before)
        self.assertFalse(list(self.library.rglob('*.mp3')))
        operation = json.loads(next((self.root / 'work').glob('music-download-*/operation.json')).read_text())
        self.assertEqual(operation['status'], 'failed')
        self.assert_preserved()

    def test_rejects_unconfirmed_unknown_or_rebound_candidate_without_download(self):
        value = self.search()
        with patch.object(music, 'upstream_music') as worker:
            for confirmed in (False, 1, 'true', None):
                with self.assertRaisesRegex(ValueError, 'Confirm'):
                    music.download_music(self.root, value['search_id'], '10', confirmed)
            for identity in ('../escape', '/tmp/search', 'x' * 32):
                with self.assertRaisesRegex(ValueError, 'identity'):
                    music.download_music(self.root, identity, '10', True)
            with self.assertRaisesRegex(ValueError, 'stored'):
                music.download_music(self.root, value['search_id'], '999', True)
            path = Path(value['receipt_path'])
            stored = json.loads(path.read_text())
            stored['tracks'][0]['title'] = 'Different candidate'
            path.write_text(json.dumps(stored))
            with self.assertRaisesRegex(ValueError, 'binding'):
                music.download_music(self.root, value['search_id'], '10', True)
            worker.assert_not_called()

    def test_provider_failure_does_not_publish_candidates_or_try_other_provider(self):
        with patch.object(music, 'upstream_music', side_effect=ValueError('HTTP403')) as worker:
            with self.assertRaisesRegex(ValueError, 'HTTP403'):
                music.search_music(self.root, 'piano', 30, 120)
            self.assertEqual(worker.call_count, 1)
        self.assertFalse((self.library / 'searches').exists())
        self.assert_preserved()

    def test_library_and_receipt_cannot_escape_workspace(self):
        value = self.search()
        receipt = Path(value['receipt_path'])
        outside = self.root.parent / (self.root.name + '-outside.json')
        outside.write_text(receipt.read_text())
        self.addCleanup(outside.unlink)
        receipt.unlink(); receipt.symlink_to(outside)
        with patch.object(music, 'upstream_music') as worker:
            with self.assertRaisesRegex(ValueError, 'outside'):
                music.download_music(self.root, value['search_id'], '10', True)
            worker.assert_not_called()

    def test_top_ten_candidates_keep_provider_order_and_have_known_identity(self):
        value = self.search([self.row(i) for i in range(1, 20)])
        self.assertEqual([t['id'] for t in value['tracks']], [str(i) for i in range(1, 11)])
        self.assertEqual(music.checked_audio_url('//cdn.pixabay.com/audio/a.mp3'), 'https://cdn.pixabay.com/audio/a.mp3')

    def test_bridge_contract_never_accepts_url_path_provider_or_shell_overrides(self):
        search = {'workspace_root': str(self.root), 'query': 'piano', 'min_duration': 30, 'max_duration': 120}
        download = {'workspace_root': str(self.root), 'search_id': 'a' * 32, 'track_id': '10', 'rights_confirmed': True}
        with patch.object(music, 'search_music', return_value={'tracks': []}) as searching, patch.object(music, 'download_music', return_value={'path': '/new/file'}) as acquiring:
            bridge._command({'command': 'search_openmontage_music', 'params': search})
            bridge._command({'command': 'download_openmontage_music', 'params': download})
            for command, params in (('search_openmontage_music', search), ('download_openmontage_music', download)):
                for key in ('output_path', 'provider', 'url', 'shell', 'run_root'):
                    with self.assertRaises(bridge.BlueprintError):
                        bridge._command({'command': command, 'params': {**params, key: '/tmp'}})
            searching.assert_called_once_with(self.root, 'piano', 30, 120)
            acquiring.assert_called_once_with(self.root, 'a' * 32, '10', True)
