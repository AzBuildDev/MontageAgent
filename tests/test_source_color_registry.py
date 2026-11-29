import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from scripts.source_color_registry import load_verified_recipe, resolve_source_color_template, REGISTRY_ROOT


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve() / 'registry'
        self.root.mkdir()
        self.manifest = json.loads((REGISTRY_ROOT / 'manifest.json').read_text())
        self.manifest.update(status='native_verified', packaging_allowed=True, native_apply_verified=True)
        for a in self.manifest['assets']:
            a['native_apply_verified'] = True
            content = ('synthetic test-only DRX ' + a['profile']).encode()
            (self.root / a['file']).write_bytes(content)
            a['sha256'] = hashlib.sha256(content).hexdigest()
            a['verification_file'] = a['profile'] + '.native-verification.json'
            receipt = dict(schema_version=1, profile=a['profile'], target_pipeline='rec709_gamma24_sdr',
                template_sha256=a['sha256'], export_drx_sha256=a['sha256'], native_readback_verified=True,
                resolve_version='synthetic-test-only', fixture_identity='synthetic-test-only',
                export_file=a['profile'] + '.native-export.drx')
            (self.root / receipt['export_file']).write_bytes(content)
            raw = json.dumps(receipt).encode()
            (self.root / a['verification_file']).write_bytes(raw)
            a['verification_sha256'] = hashlib.sha256(raw).hexdigest()
        self.save()

    def save(self):
        (self.root / 'manifest.json').write_text(json.dumps(self.manifest))

    def load(self):
        return load_verified_recipe('sony_sgamut3cine_slog3', registry_root=self.root)

    def test_isolated_verified_binding_returns_small_result(self):
        result = self.load()
        self.assertTrue(Path(result['path']).is_absolute())
        self.assertNotIn('content', result)
        self.assertEqual(len(result['verification_sha256']), 64)

    def test_actual_native_registry_verified_and_HDR_unknown_rejected(self):
        self.assertTrue(load_verified_recipe('sony_sgamut3cine_slog3')['native_apply_verified'])
        self.assertTrue(load_verified_recipe('apple_native_log2_space_log_gamma')['native_apply_verified'])
        with self.assertRaises(ValueError): load_verified_recipe('unknown', registry_root=self.root)
        with self.assertRaises(ValueError): resolve_source_color_template('sony_sgamut3cine_slog3', target_pipeline='PQ')

    def test_flags_schema_profiles_duplicate_paths_and_HDR_rejected(self):
        original = copy.deepcopy(self.manifest)
        edits = [lambda m: m.update(packaging_allowed=False), lambda m: m.update(native_apply_verified=1),
            lambda m: m.update(schema_version=True), lambda m: m.update(target_pipeline='PQ'),
            lambda m: m['assets'][0].update(profile='unknown'),
            lambda m: m['assets'][0].update(file='../escape.drx'),
            lambda m: m['assets'][0].update(native_apply_verified=False),
            lambda m: m['assets'].append(m['assets'][0]),
            lambda m: m['assets'][1].update(profile=m['assets'][0]['profile']),
            lambda m: m.update(extra='unsupported'),
            lambda m: m['assets'][0].pop('verification_sha256')]
        for edit in edits:
            self.manifest = copy.deepcopy(original); edit(self.manifest); self.save()
            with self.subTest(edit=edit), self.assertRaises(ValueError): self.load()

    def test_asset_receipt_and_export_tampering_rejected(self):
        for key in ('file', 'verification_file'):
            p = self.root / self.manifest['assets'][0][key]
            before = p.read_bytes(); p.write_bytes(b'tampered')
            with self.subTest(key=key), self.assertRaises(ValueError): self.load()
            p.write_bytes(before)
        p = self.root / (self.manifest['assets'][0]['profile'] + '.native-export.drx')
        p.write_bytes(b'tampered')
        with self.assertRaises(ValueError): self.load()

    def test_semantically_invalid_receipt_even_when_hash_rebound(self):
        a = self.manifest['assets'][0]; p = self.root / a['verification_file']
        original = json.loads(p.read_text())
        for updates in ({'native_readback_verified': False}, {'fixture_identity': ''}, {'target_pipeline': 'PQ'},
                        {'template_sha256': 'a'*64}, {'export_file': '../export.drx'}):
            receipt = {**original, **updates}; raw = json.dumps(receipt).encode(); p.write_bytes(raw)
            a['verification_sha256'] = hashlib.sha256(raw).hexdigest(); self.save()
            with self.subTest(updates=updates), self.assertRaises(ValueError): self.load()

    def test_symlink_and_duplicate_JSON_keys_rejected(self):
        p = self.root / self.manifest['assets'][0]['file']; content = p.read_bytes(); p.unlink()
        target = self.root / 'target'; target.write_bytes(content); p.symlink_to(target)
        with self.assertRaises(ValueError): self.load()
        p.unlink(); p.write_bytes(content)
        manifest = self.root / 'manifest.json'; raw = manifest.read_text()
        manifest.write_text(raw.replace('"schema_version": 1', '"schema_version": 1, "schema_version": 1'))
        with self.assertRaises(ValueError): self.load()


if __name__ == '__main__': unittest.main()
