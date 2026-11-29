"""Real offline Advanced codec, not a mocked Film Grain writer."""
import json
from pathlib import Path
import subprocess
import unittest

from scripts import openmontage_style as style


class OpenMontageTextureAuthorTests(unittest.TestCase):
    def test_preset_uses_only_the_native_fixture_controls(self):
        node = style.texture_node(style.SUBTLE_GRAIN)["params"]["ofx"]
        self.assertEqual(node["options"], {"version": "3.3"})
        self.assertEqual(node["params"], {"filmGrainPresets": "GRAIN_PRE_CUSTOM", "GrainStrength": 0.12})
        self.assertNotIn("IsGrainOnly", node["params"])

    def test_existing_advanced_author_generates_and_merges_the_exact_grain(self):
        root = Path(__file__).resolve().parents[1]
        module = root / "vendor/davinci-resolve-mcp/resolve-advanced/server/tools/drx.mjs"
        node = style.texture_node(style.SUBTLE_GRAIN)
        program = r"""
import {readFileSync} from 'node:fs';
const request = JSON.parse(readFileSync(0, 'utf8'));
const {drxTool} = await import(request.module);
const base = await drxTool.handler({action:'generate', args:{gradeParams:{space:'drx',
    gain:{r:1.02,g:1,b:0.98,master:1}}}});
const merged = await drxTool.handler({action:'merge', args:{baseContent:base.content,
    newNodes:[request.node]}});
const a = await drxTool.handler({action:'parse', args:{content:base.content}});
const b = await drxTool.handler({action:'parse', args:{content:merged.content}});
process.stdout.write('\nRESULT ' + JSON.stringify({base:a,merged:b}) + '\n');
"""
        config = json.loads((root / ".claude/montage-mcp.json").read_text())
        result = subprocess.run([config["mcpServers"]["davinci-resolve-advanced"]["command"],
            "--input-type=module", "-e", program], input=json.dumps({"module": module.as_uri(), "node": node}),
            text=True, capture_output=True, timeout=45)
        self.assertEqual(result.returncode, 0, result.stderr)
        compiled = json.loads(result.stdout.rsplit("RESULT ", 1)[1])
        self.assertEqual(len(compiled["merged"]["nodes"]), len(compiled["base"]["nodes"]) + 1)
        self.assertEqual(style.grade_content(compiled["merged"])[:-1], style.grade_content(compiled["base"]))
        style.verify_texture_node(compiled["merged"]["nodes"][-1], style.SUBTLE_GRAIN)
        self.assertEqual(compiled["merged"]["nodes"][-1]["ofxTools"][0]["params"], {
            "filmGrainPresets": "GRAIN_PRE_CUSTOM", "GrainStrength": 0.12, "resolvefxVersion": "3.3"})

    def test_missing_bypassed_or_changed_native_plugin_is_not_texture(self):
        params = {**style.texture_node(style.SUBTLE_GRAIN)["params"]["ofx"]["params"], "resolvefxVersion": "3.3"}
        good = {"ofxTools": [{"pluginId": style.GRAIN_PLUGIN, "enabled": True,
            "instanceId": "OfxImageEffectContextFilter", "params": params}]}
        style.verify_texture_node(good, style.SUBTLE_GRAIN)
        for field, value in (("enabled", False), ("pluginId", "lut"), ("instanceId", "invented"),
                ("params", {**params, "GrainStrength": 1}),
                ("params", {**params, "resolvefxVersion": "3.2"})):
            invalid = {"ofxTools": [{**good["ofxTools"][0], field: value}]}
            with self.assertRaises(ValueError):
                style.verify_texture_node(invalid, style.SUBTLE_GRAIN)
        with self.assertRaises(ValueError):
            style.verify_texture_node({"ofxTools": []}, style.SUBTLE_GRAIN)


if __name__ == "__main__":
    unittest.main()
