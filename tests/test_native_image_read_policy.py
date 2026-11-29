from __future__ import annotations

import importlib.util
import tempfile
import unittest
from pathlib import Path

from scripts.configure_montage_workspace import build_documents


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("image_hook", ROOT / ".claude/hooks/require_local_vision.py")
hook = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hook)


class NativeImageReadPolicyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.image = self.root / "frame.png"
        self.image.write_bytes(b"policy-only fixture")
        self.env = {
            "MONTAGE_NATIVE_VISION": "deepseek-flash",
            "ANTHROPIC_MODEL": "deepseek-flash",
            "ANTHROPIC_BASE_URL": "https://api.deepseek.com/anthropic",
            "MONTAGE_NATIVE_VISION_ROOT": str(self.root),
        }

    def test_exact_native_route_and_explicit_root_are_required(self):
        self.assertTrue(hook.native_image_allowed(self.image, self.env))
        for key in self.env:
            changed = dict(self.env)
            del changed[key]
            self.assertFalse(hook.native_image_allowed(self.image, changed), key)
        for model in ("deepseek-v4-pro", "deepseek-chat", "unknown"):
            self.assertFalse(hook.native_image_allowed(self.image, {**self.env, "ANTHROPIC_MODEL": model}))
        for url in ("https://api.deepseek.com.evil/anthropic", "http://api.deepseek.com/anthropic"):
            self.assertFalse(hook.native_image_allowed(self.image, {**self.env, "ANTHROPIC_BASE_URL": url}))

    def test_outside_missing_and_unsupported_images_are_not_allowed(self):
        self.assertFalse(hook.native_image_allowed(self.image, {**self.env, "MONTAGE_NATIVE_VISION_ROOT": str(self.root / "other")}))
        self.assertFalse(hook.native_image_allowed(self.root / "missing.png", self.env))
        self.assertFalse(hook.native_image_allowed(Path("frame.png"), self.env))
        tiff = self.root / "frame.tiff"
        tiff.write_bytes(b"fixture")
        self.assertFalse(hook.native_image_allowed(tiff, self.env))
        nested = self.root / "nested"
        nested.mkdir()
        link = nested / "link.png"
        link.symlink_to(self.image)
        self.assertFalse(hook.native_image_allowed(link, {**self.env, "MONTAGE_NATIVE_VISION_ROOT": str(nested)}))

    def test_generator_opt_in_does_not_store_secrets_or_grant_extra_tools(self):
        args = dict(workspace=self.root, python=Path('/usr/bin/python3'), node=Path('/usr/bin/node'), resolve_mcp_root=self.root / 'vendor')
        _, local = build_documents(**args)
        self.assertNotIn("env", local)
        _, native = build_documents(**args, native_deepseek_vision=True)
        self.assertEqual(native["env"]["ANTHROPIC_MODEL"], "deepseek-flash")
        self.assertEqual(native["permissions"], local["permissions"])
        self.assertFalse(any('TOKEN' in key or 'API_KEY' in key for key in native["env"]))


if __name__ == "__main__":
    unittest.main()
