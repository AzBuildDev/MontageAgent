"""Embedded Resolve may use ASCII locale despite UTF-8 workspace records."""

import ast
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from scripts.candidate_geometry_plan import write_json
from scripts.openmontage_resolve import plan_sha256


ROOT = Path(__file__).resolve().parents[1]
MODULES = (
    "openmontage_preview", "openmontage_audio", "openmontage_picture_ai",
    "openmontage_native_history", "openmontage_style", "openmontage_rhythm_qc",
    "resolve_internal_transport",
)


class InternalUtf8Tests(unittest.TestCase):
    def test_business_text_io_declares_utf8(self):
        for name in MODULES:
            path = ROOT / "scripts" / (name + ".py")
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if not isinstance(node, ast.Call):
                    continue
                keywords = {item.arg: item.value for item in node.keywords}
                method = node.func.attr if isinstance(node.func, ast.Attribute) else None
                text_path = method in {"read_text", "write_text"}
                text_process = (method in {"run", "Popen"}
                    and isinstance(keywords.get("text"), ast.Constant) and keywords["text"].value is True)
                text_open = (method == "open" and node.args and isinstance(node.args[0], ast.Constant)
                    and node.args[0].value in {"r", "w", "x", "a"})
                if text_path or text_process or text_open:
                    encoding = keywords.get("encoding")
                    self.assertTrue(isinstance(encoding, ast.Constant) and encoding.value == "utf-8",
                        f"{name}:{node.lineno} lacks explicit UTF-8")

    def test_non_ascii_business_records_roundtrip_under_forced_ascii_locale(self):
        with tempfile.TemporaryDirectory(prefix="resolve-utf8-") as temporary:
            workspace = Path(temporary).resolve() / "中文工作区"
            job = workspace / "work" / "openmontage-app-中文"
            job.mkdir(parents=True)
            plan = {"format": "openmontage-resolve-assembly-1", "shots": [], "note": "冬季海岸"}
            sha = plan_sha256(plan)
            plan["plan_sha256"] = sha
            write_json(job / "assembly-plan.json", plan)
            write_json(job / "resolve-receipt.json", {"status": "assembled_pending_audio_render",
                "openmontage_plan_sha256": sha, "shots": [], "source_timeline": {"id": "source"},
                "working_timeline": {"id": "working"}, "project": {"id": "project"}, "note": "原片保留"})
            music = job / "music-中文"
            music.mkdir()
            soundtrack = music / "配乐.wav"
            soundtrack.write_bytes(b"fixture")
            prepared = {"job_id": job.name, "plan_sha256": sha, "status": "soundtrack_ready_for_listening",
                "soundtrack_path": str(soundtrack), "receipt_path": str(music / "operation.json"),
                "technical_probe": {"size_bytes": 7}, "note": "安静钢琴"}
            write_json(music / "operation.json", prepared)
            write_json(job / "music-current.json", prepared)
            final = job / "final-中文"
            final.mkdir()
            rendered = {"job_id": job.name, "plan_sha256": sha, "receipt_path": str(final / "operation.json"),
                "status": "rendered_pending_review", "note": "等待试听"}
            write_json(final / "operation.json", rendered)
            write_json(job / "final-current.json", rendered)
            recovery = job / "native-recovery-中文"
            recovery.mkdir()
            recovered = {"job_id": job.name, "plan_sha256": sha, "receipt_path": str(recovery / "operation.json"),
                "status": "prepared_pending_native_import", "note": "保留原生快照"}
            write_json(recovery / "operation.json", recovered)
            write_json(job / "native-recovery-current.json", recovered)
            ai = job / "picture-ai-中文"
            ai.mkdir()
            write_json(ai / "operation.json", {"job_id": job.name, "plan_sha256": sha,
                "model_id": "deepseek-flash", "status": "checking", "completed_batches": 0,
                "batch_count": 1, "frame_capture_receipt": str(job / "missing-capture.json"),
                "results": [{"observation": "仅测试编码，未检查真实画面"}]})
            write_json(job / "picture-ai-current.json", {"plan_sha256": sha, "receipt_path": str(ai / "operation.json")})
            engine = workspace / "engine-fixture" / "tools" / "video"
            engine.mkdir(parents=True)
            (engine / "video_compose.py").write_text(
                "class VideoCompose:\n"
                "    def _run_final_review(self, output):\n"
                "        import locale, sys\n"
                "        return {'locale': locale.getpreferredencoding(False), "
                "'utf8_mode': sys.flags.utf8_mode, 'output': str(output)}\n", encoding="utf-8")
            code = r'''
import json, locale, pathlib, subprocess, sys, types
sdk = types.ModuleType("DaVinciResolveScript")
sdk.scriptapp = lambda *args: None
sys.modules["DaVinciResolveScript"] = sdk
from scripts import openmontage_preview as preview, openmontage_audio as audio
from scripts import openmontage_native_history as history, openmontage_picture_ai as picture_ai
from scripts.candidate_geometry_plan import write_json
from scripts.resolve_internal_transport import _config, client_code_sha256
assert locale.getpreferredencoding(False).lower() in {"ascii", "us-ascii", "ansi_x3.4-1968"}
workspace = pathlib.Path(sys.argv[1])
job = next((workspace / "work").glob("openmontage-app-*"))
sha = sys.argv[2]
assert preview.load_job(workspace, str(job / "assembly-plan.json"), sha)[1]["note"] == "".join(map(chr, [0x51ac, 0x5b63, 0x6d77, 0x5cb8]))
assert audio.music_state(job, sha)["music_status"] == "soundtrack_ready_for_listening"
assert preview.load_final_receipt(job, sha)["status"] == "rendered_pending_review"
assert history.recovery_state(job, sha)["native_recovery_status"] == "prepared_pending_native_import"
assert picture_ai.ai_state(job, sha)["picture_ai"]["status"] == "stale"
write_json(workspace / "work" / "resolve-internal-transport.json", {
    "format": "resolve-internal-transport-1", "session_directory": str(job / "session"),
    "session_sha256": "a" * 64, "client_code_sha256": client_code_sha256()})
assert _config(workspace)["session_directory"].endswith("session")
result = audio.run_command([sys.executable, "-c", "import sys;sys.stdout.buffer.write(bytes.fromhex('e4b8ade69687'))"])
assert result.stdout == "".join(map(chr, [0x4e2d, 0x6587]))
write_json(job / "utf8-roundtrip.json", {"text": result.stdout})
assert json.loads((job / "utf8-roundtrip.json").read_bytes())["text"] == result.stdout
preview.engine_root = lambda _: workspace / "engine-fixture"
inspection = preview.probe_preview(workspace, job / "Film.mp4")
assert inspection["utf8_mode"] == 1
assert inspection["locale"].lower().replace("-", "") == "utf8"
assert inspection["output"] == str(job / "Film.mp4")
assert locale.getpreferredencoding(False).lower() in {"ascii", "us-ascii", "ansi_x3.4-1968"}
print("ASCII locale UTF-8 business reads, writes and subprocess output passed")
'''
            result = subprocess.run([sys.executable, "-c", code, str(workspace), sha], cwd=ROOT,
                env={**os.environ, "LC_ALL": "C", "LANG": "C", "PYTHONUTF8": "0",
                    "PYTHONCOERCECLOCALE": "0", "PYTHONDONTWRITEBYTECODE": "1"},
                capture_output=True, text=True, encoding="utf-8", timeout=40)
            self.assertEqual(result.returncode, 0, (result.stdout + result.stderr)[-3500:])


if __name__ == "__main__":
    unittest.main()
