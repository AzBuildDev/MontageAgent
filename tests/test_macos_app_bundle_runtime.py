from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "packaging" / "macos-runtime-files.txt"
NODE_RUNTIME_ENTRIES = {"scripts/resolve_offline_drx.mjs","scripts/native_grade_body.mjs", "scripts/native_grade_dci.mjs", "scripts/native_grade_bound_identity.mjs", "scripts/native_retime_maps.mjs", "scripts/source_color_native_verify.mjs", "scripts/source_color_template.mjs"}
NODE_RUNTIME_ENTRIES.add("scripts/source_color_hdr_template.mjs")
NODE_RUNTIME_ENTRIES.add("scripts/native_gain_body_read.mjs")
COLOR_RESOURCE_ROOT = 'scripts/resources/source-color/native-cst-v2/'
COLOR_RESOURCE_ENTRIES = {COLOR_RESOURCE_ROOT+'manifest.json'} | {
    COLOR_RESOURCE_ROOT+profile+suffix
    for profile in ('sony_sgamut3cine_slog3','apple_native_log2_space_log_gamma')
    for suffix in ('.drx','.native-export.drx','.native-verification.json')}
COLOR_RESOURCE_ENTRIES.add('scripts/resources/source-color/dji-sdr-v1/dji_mavic_4_pro_dlog.drx')
LICENSE_MANIFEST = ROOT / "packaging" / "app-license-files.txt"


class MacOSAppBundleRuntimeTests(unittest.TestCase):
    def test_app_license_manifest_is_closed_and_carries_required_notices(self) -> None:
        entries = {
            line.strip() for line in LICENSE_MANIFEST.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        }
        self.assertEqual(entries, {
            "LICENSE", "THIRD_PARTY_NOTICES.md", "vendor/davinci-resolve-mcp/LICENSE",
            "packaging/licenses/Demucs-MIT.txt",
            "packaging/licenses/OpenMontage-AGPL-3.0.txt",
            "packaging/release-dependencies.json",
        })
        for entry in entries:
            path = ROOT / entry
            self.assertTrue(path.is_file(), entry)
            self.assertFalse(path.is_symlink(), entry)
        self.assertIn("GNU AFFERO GENERAL PUBLIC LICENSE",
                      (ROOT / "packaging/licenses/OpenMontage-AGPL-3.0.txt").read_text())
        self.assertIn("MIT License",
                      (ROOT / "packaging/licenses/Demucs-MIT.txt").read_text())

    def test_bundled_installer_help_closes_imports_without_checkout_or_caches(self) -> None:
        names = ("__init__", "montage_release", "montage_node_runtime", "montage_python_runtime", "configure_montage_workspace",
                 "export_public_source", "verify_contract_set")
        entries = {line for line in MANIFEST.read_text().splitlines() if line and not line.startswith("#")}
        with tempfile.TemporaryDirectory() as temp:
            staged = Path(temp) / "scripts"
            staged.mkdir()
            for name in names:
                self.assertIn(f"scripts/{name}.py", entries)
                shutil.copyfile(ROOT / f"scripts/{name}.py", staged / f"{name}.py")
            result = subprocess.run([sys.executable, "-B", str(staged / "montage_release.py"), "--help"],
                cwd=temp, capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("setup-node", result.stdout)
            self.assertIn("setup-python", result.stdout)
            self.assertIn("use-python", result.stdout)
            self.assertEqual({path.name for path in staged.iterdir()}, {f"{name}.py" for name in names})

    def test_optional_dynamic_mlx_runner_is_packaged_and_help_needs_no_model(self) -> None:
        entries = {line for line in MANIFEST.read_text().splitlines() if line and not line.startswith("#")}
        self.assertIn("scripts/native_video_mlx_runner.py", entries)
        self.assertIn("scripts/openmontage_beats.py", entries)
        with tempfile.TemporaryDirectory() as temp:
            staged = Path(temp) / "scripts"
            staged.mkdir()
            runner = staged / "native_video_mlx_runner.py"
            shutil.copyfile(ROOT / "scripts/native_video_mlx_runner.py", runner)
            result = subprocess.run([sys.executable, "-B", str(runner), "--help"],
                cwd=temp, capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("worker", result.stdout)
            self.assertIn("once", result.stdout)
            self.assertEqual({path.name for path in staged.iterdir()}, {"native_video_mlx_runner.py"})

    def test_explicit_runtime_manifest_closes_first_party_imports(self) -> None:
        entries = {
            line.strip()
            for line in MANIFEST.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        }
        self.assertIn("scripts/macos_app_bridge.py", entries)
        self.assertIn("scripts/montage_engine_mcp.py", entries)
        self.assertIn("scripts/openmontage_music_search.py", entries)
        self.assertIn("scripts/search_native_video_retrieval_v2.py", entries)
        self.assertIn("scripts/native_video_retrieval_v2.py", entries)
        self.assertEqual({entry for entry in entries if not entry.endswith('.py')}, NODE_RUNTIME_ENTRIES | COLOR_RESOURCE_ENTRIES)

        missing: set[str] = set()
        for entry in entries:
            path = ROOT / entry
            self.assertTrue(path.is_file(), entry)
            self.assertFalse(path.is_symlink(), entry)
            if entry in NODE_RUNTIME_ENTRIES | COLOR_RESOURCE_ENTRIES:
                continue  # The independent Node execution test below covers this exact helper.
            self.assertEqual(path.suffix, ".py", entry)
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=entry)
            for node in ast.walk(tree):
                if not isinstance(node, ast.ImportFrom):
                    continue
                module = node.module or ""
                if node.level == 1:
                    dependency = "scripts/" + module.replace(".", "/") + ".py"
                elif node.level == 0 and module.startswith("scripts."):
                    dependency = module.replace(".", "/") + ".py"
                else:
                    continue
                if (ROOT / dependency).is_file() and dependency not in entries:
                    missing.add(dependency)
        self.assertEqual(missing, set())

    def test_bundled_native_grade_helper_runs_without_checkout_imports(self) -> None:
        node = shutil.which('node')
        self.assertIsNotNone(node)
        fixture = json.loads((ROOT / 'tests/fixtures/native-recovery-default-grade.json').read_text())
        environment = dict(os.environ)
        environment.pop('NODE_PATH', None)
        with tempfile.TemporaryDirectory() as temp:
            helper = Path(temp) / 'scripts/native_grade_body.mjs'
            helper.parent.mkdir()
            shutil.copyfile(ROOT / 'scripts/native_grade_body.mjs', helper)
            result = subprocess.run([node, str(helper), str(ROOT)], input=json.dumps([
                fixture['empty'], fixture['expanded_active'], fixture['expanded_inactive']]),
                cwd=temp, env=environment, capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            values = json.loads(result.stdout)
            self.assertEqual(len(values), 3)
            self.assertEqual(values[0], values[1])
            self.assertEqual(values[0], values[2])
            self.assertEqual(values[0][0], 'native-identity-grade')
            self.assertEqual({path.name for path in helper.parent.iterdir()}, {'native_grade_body.mjs'})

    def test_bundled_dci_components_run_without_checkout_or_node_path(self):
        node = shutil.which('node')
        self.assertIsNotNone(node)
        fixture = json.loads((ROOT / 'tests/fixtures/dci-native-wire/wire-components.json').read_text())['samples']
        approved, native = fixture['approved.drx'], fixture['native-clean.drx']
        payload = {'approved': [approved['primary_body'], approved['track_body']],
                   'native': [native['primary_body'], native['track_body']], 'fields': native['gallery_fields']}
        script = """import fs from 'node:fs';
import {compareDciPrimaryBodies,compareDciTrackBodies,dciGalleryFieldsMatch} from './scripts/native_grade_dci.mjs';
const p=JSON.parse(fs.readFileSync(0,'utf8'));
const b={source_resolution:'4096x2160',timeline_dimensions:[1920,1080]};
console.log(JSON.stringify([
 compareDciPrimaryBodies(p.native[0],p.approved[0],b),
 compareDciTrackBodies(p.native[1],p.approved[1],432000,b),
 dciGalleryFieldsMatch(p.fields,{media_fps:[60000,1001],conform_start_timecode:'00:00:00:00',conform_end_timecode:'00:00:00:11'})
]));"""
        with tempfile.TemporaryDirectory() as temp:
            staged = Path(temp)
            for name in ('native_grade_body.mjs', 'native_grade_dci.mjs'):
                target = staged / 'scripts' / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / 'scripts' / name, target)
            closure = json.loads((ROOT / 'packaging/macos-source-color-codec.json').read_text())
            for row in closure['files']:
                target = staged / row['path']
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / row['path'], target)
            environment = dict(os.environ)
            environment.pop('NODE_PATH', None)
            result = subprocess.run([node, '--input-type=module', '-e', script],
                input=json.dumps(payload), cwd=staged, env=environment,
                capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), [True, True, True])

    def test_bundled_speed_helper_reuses_external_native_codec_from_independent_cwd(self):
        node = shutil.which('node')
        self.assertIsNotNone(node)
        environment = dict(os.environ)
        environment.pop('NODE_PATH', None)
        spec = {'keyframes': [{'recordSec': 2, 'sourceSec': 1}],
            'sourceDurationSec': 9, 'recordDurationSec': 10, 'uniqueId': 'isolated-test'}
        with tempfile.TemporaryDirectory() as temp:
            helper = Path(temp) / 'scripts/native_retime_maps.mjs'
            helper.parent.mkdir()
            shutil.copyfile(ROOT / 'scripts/native_retime_maps.mjs', helper)
            result = subprocess.run([node, str(helper), str(ROOT)], input=json.dumps([spec]),
                cwd=temp, env=environment, capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            value, = json.loads(result.stdout)
            self.assertEqual(value['keyframes'], spec['keyframes'])
            self.assertEqual({path.name for path in helper.parent.iterdir()}, {'native_retime_maps.mjs'})


if __name__ == "__main__":
    unittest.main()

class SourceColorCodecPackagingTests(unittest.TestCase):
    def test_closed_codec_checksums_and_isolated_helper(self):
        import hashlib
        manifest = json.loads((ROOT / 'packaging/macos-source-color-codec.json').read_text())
        self.assertEqual(manifest['format'], 'montage-source-color-codec-closure-1')
        paths = [row['path'] for row in manifest['files']]
        self.assertEqual(len(paths), len(set(paths)))
        self.assertFalse(any('native-cst-v2' in entry or 'uuid' in entry or 'zstd-codec' in entry for entry in paths))
        with tempfile.TemporaryDirectory(prefix='隔离 色彩 codec ') as directory:
            stage = Path(directory).resolve()
            for row in manifest['files']:
                relative = Path(row['path'])
                self.assertFalse(relative.is_absolute())
                self.assertNotIn('..', relative.parts)
                self.assertTrue(row['path'].startswith('vendor/davinci-resolve-mcp/'))
                source = ROOT / relative
                self.assertFalse(source.is_symlink())
                self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), row['sha256'])
                target = stage / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
            for name in ('source_color_template.mjs', 'source_color_native_verify.mjs'):
                target = stage / 'scripts' / name
                target.parent.mkdir(exist_ok=True)
                shutil.copy2(ROOT / 'scripts' / name, target)
            fixture = stage / '中性帧.drx'
            shutil.copy2(ROOT / 'tests/fixtures/source-color-neutral-native.drx', fixture)
            env = dict(os.environ)
            env.pop('NODE_PATH', None)
            node = shutil.which('node')
            self.assertIsNotNone(node)
            completed = subprocess.run([node, str(stage / 'scripts/source_color_native_verify.mjs'), 'neutral', str(fixture), '216120'],
                cwd=stage, env=env, capture_output=True, text=True, timeout=20)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertTrue(json.loads(completed.stdout.splitlines()[-1])['neutral_native_body_verified'])
            self.assertFalse((stage / 'scripts/resources/source-color/native-cst-v2').exists())

    def test_builder_uses_checksum_manifest_before_signing(self):
        builder = (ROOT / 'scripts/build_macos_app.sh').read_text()
        self.assertIn('macos-source-color-codec.json', builder)
        self.assertIn('codec closure checksum mismatch', builder)
        self.assertIn('codec closure must not traverse symlinks', builder)
        self.assertLess(builder.index('macos-source-color-codec.json'), builder.index('codesign "${CODESIGN_ARGS[@]}"'))
