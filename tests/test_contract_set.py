from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from scripts.verify_contract_set import DEFAULT_MANIFEST, ROOT, verify


class ContractSetTests(unittest.TestCase):
    def test_checked_in_contract_set_is_frozen_and_verified(self) -> None:
        document = json.loads(DEFAULT_MANIFEST.read_text(encoding="utf-8"))
        self.assertEqual(document["contract_set"], "montage-cross-platform-contract-1")
        self.assertEqual(document["status"], "frozen")
        self.assertEqual(document["compatibility"]["mac_import_policy"], "read-only")
        self.assertEqual(verify(), [])

    def test_changed_contract_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            temp_root = Path(tmp)
            manifest = json.loads(DEFAULT_MANIFEST.read_text(encoding="utf-8"))
            first = manifest["files"][0]
            target = temp_root / first["path"]
            target.parent.mkdir(parents=True)
            target.write_text("changed", encoding="utf-8")
            local_manifest = temp_root / "contracts" / "CONTRACT_SET.json"
            local_manifest.write_text(json.dumps(manifest), encoding="utf-8")
            errors = verify(local_manifest, temp_root)
            self.assertIn(f"hash mismatch: {first['path']}", errors)


if __name__ == "__main__":
    unittest.main()
