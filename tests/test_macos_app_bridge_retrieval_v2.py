from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from scripts import macos_app_bridge as bridge


class MacOSAppBridgeRetrievalV2Tests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.workspace = Path(self._temporary.name)
        self.delivery = self.workspace / "delivery"
        self.delivery.mkdir()
        self.database = self.workspace / "semantic-index.sqlite"
        self.contract = self.workspace / "RETRIEVAL_V2_CONTRACT.json"
        self.model_bundle_lock = self.workspace / "RETRIEVAL_MODEL_BUNDLE_LOCK.json"
        self.database.write_bytes(b"database bytes")
        self.contract.write_text("{}\n", encoding="utf-8")
        self.model_bundle_lock.write_text("{}\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._temporary.cleanup()

    def call(self, command: str, **params: object) -> dict[str, object]:
        raw = bridge.handle_line(
            json.dumps(
                {"command": command, "params": params},
                ensure_ascii=False,
            )
            + "\n"
        )
        return json.loads(raw)

    def common(self) -> dict[str, str]:
        return {"workspace_root": str(self.workspace)}

    @staticmethod
    def production_result(
        *,
        review_mode: str = "standard",
        index_status: str = "index_ready",
        producer_auto_edit: bool = True,
        producer_auto_edit_eligible: bool = True,
    ) -> dict[str, object]:
        result: dict[str, object] = {
            "format": "native-video-retrieval-contract-2",
            "recall_only": True,
            "editing_authorized": False,
            "test_only": False,
            "production_ready": True,
            "review_mode": review_mode,
            "index_status": index_status,
            "auto_edit": False,
            "producer_auto_edit": producer_auto_edit,
            "producer_auto_edit_eligible": producer_auto_edit_eligible,
            "results": [],
        }
        if review_mode == "fast":
            result.update(
                {
                    "auto_edit_eligible": False,
                    "producer_capabilities": {
                        "auto_edit": False,
                        "index_status": "index_limited",
                    },
                }
            )
        return result

    def test_capabilities_expose_only_bounded_v2_inspect_and_search(self) -> None:
        response = self.call("capabilities")
        self.assertTrue(response["ok"], response)
        commands = response["result"]["commands"]
        self.assertIn("inspect_retrieval_v2_delivery", commands)
        self.assertIn("search_retrieval_v2", commands)
        self.assertNotIn("validate_retrieval_v2", commands)
        self.assertNotIn("import_retrieval_v2_delivery", commands)
        for legacy in (
            "list_runs",
            "inspect_run",
            "create_idea_run",
            "analyze_reference_video",
            "import_delivery_bundle",
        ):
            self.assertIn(legacy, commands)
        self.assertEqual(len(commands), len(set(commands)))

    def test_inspect_delivery_forwards_only_explicit_workspace_bound_path(self) -> None:
        result = self.production_result(
            review_mode="fast",
            index_status="index_limited",
            producer_auto_edit=False,
            producer_auto_edit_eligible=False,
        )
        result.update(
            {
                "auto_edit_eligible": False,
                "frozen_retrieval_v1_compatible": False,
                "producer_capabilities": {
                    "auto_edit": False,
                    "index_status": "index_limited",
                },
            }
        )
        before = sorted(path.relative_to(self.workspace).as_posix() for path in self.workspace.rglob("*"))
        with mock.patch.object(
            bridge,
            "validate_retrieval_v2_delivery_path",
            return_value=result,
        ) as validator:
            response = self.call(
                "inspect_retrieval_v2_delivery",
                **self.common(),
                delivery_path=str(self.delivery),
            )
        self.assertTrue(response["ok"], response)
        validator.assert_called_once_with(self.delivery.resolve())
        self.assertEqual(response["result"], result)
        after = sorted(path.relative_to(self.workspace).as_posix() for path in self.workspace.rglob("*"))
        self.assertEqual(before, after)

        with mock.patch.object(bridge, "validate_retrieval_v2_delivery_path") as validator:
            rejected = self.call(
                "inspect_retrieval_v2_delivery",
                **self.common(),
                delivery_path=str(self.delivery),
                database_path=str(self.database),
            )
        self.assertFalse(rejected["ok"])
        self.assertEqual(rejected["error"]["code"], "bridge_error")
        validator.assert_not_called()

    def test_inspect_delivery_rejects_missing_workspace_and_escape(self) -> None:
        with mock.patch.object(bridge, "validate_retrieval_v2_delivery_path") as validator:
            missing_workspace = self.call(
                "inspect_retrieval_v2_delivery",
                delivery_path=str(self.delivery),
            )
        self.assertFalse(missing_workspace["ok"])
        validator.assert_not_called()

        outside = self.workspace.parent / "retrieval-v2-outside"
        outside.mkdir()
        self.addCleanup(outside.rmdir)
        with mock.patch.object(bridge, "validate_retrieval_v2_delivery_path") as validator:
            escaped = self.call(
                "inspect_retrieval_v2_delivery",
                **self.common(),
                delivery_path=str(outside),
            )
        self.assertFalse(escaped["ok"])
        self.assertIn("inside workspace_root", escaped["error"]["message"])
        validator.assert_not_called()

    def test_search_command_has_closed_shape_and_no_encoder_injection_route(self) -> None:
        result = self.production_result()
        before = {
            path: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (self.database, self.contract, self.model_bundle_lock)
        }
        with mock.patch.object(
            bridge,
            "search_retrieval_v2_readonly",
            return_value=result,
        ) as search:
            response = self.call(
                "search_retrieval_v2",
                **self.common(),
                database_path=str(self.database),
                contract_path=str(self.contract),
                query="户外道路",
                model_bundle_lock=str(self.model_bundle_lock),
                top_k=3,
            )
        self.assertTrue(response["ok"], response)
        search.assert_called_once_with(
            self.database.resolve(),
            contract=self.contract.resolve(),
            query="户外道路",
            top_k=3,
            model_bundle_lock=self.model_bundle_lock.resolve(),
        )
        call_kwargs = search.call_args.kwargs
        self.assertNotIn("encoder", call_kwargs)
        self.assertNotIn("device", call_kwargs)
        self.assertNotIn("dtype", call_kwargs)
        self.assertNotIn("expected_bundle_sha256", call_kwargs)
        self.assertEqual(response["result"], result)
        self.assertEqual(
            before,
            {
                path: hashlib.sha256(path.read_bytes()).hexdigest()
                for path in before
            },
        )

        with mock.patch.object(bridge, "search_retrieval_v2_readonly") as search:
            injected = self.call(
                "search_retrieval_v2",
                **self.common(),
                database_path=str(self.database),
                contract_path=str(self.contract),
                query="road",
                model_bundle_lock=str(self.model_bundle_lock),
                top_k=1,
                encoder="caller-supplied",
                run_root=str(self.workspace / "runs"),
            )
        self.assertFalse(injected["ok"])
        self.assertIn("accepts only", injected["error"]["message"])
        search.assert_not_called()

    def test_fast_search_remains_limited_and_v1_result_is_rejected(self) -> None:
        fast = self.production_result(
            review_mode="fast",
            index_status="index_limited",
            producer_auto_edit=False,
            producer_auto_edit_eligible=False,
        )
        # The real search identity uses producer_auto_edit_eligible and does
        # not add the validator's top-level auto_edit_eligible field.
        fast.pop("auto_edit_eligible")
        with mock.patch.object(
            bridge,
            "search_retrieval_v2_readonly",
            return_value=fast,
        ):
            accepted = self.call(
                "search_retrieval_v2",
                **self.common(),
                database_path=str(self.database),
                contract_path=str(self.contract),
                query="雪地道路",
                model_bundle_lock=str(self.model_bundle_lock),
                top_k=2,
            )
        self.assertTrue(accepted["ok"], accepted)
        self.assertFalse(accepted["result"]["auto_edit"])
        self.assertFalse(accepted["result"]["producer_auto_edit_eligible"])
        self.assertFalse(accepted["result"]["editing_authorized"])

        overpromoted = copy.deepcopy(fast)
        overpromoted["producer_auto_edit_eligible"] = True
        with mock.patch.object(
            bridge,
            "search_retrieval_v2_readonly",
            return_value=overpromoted,
        ):
            rejected = self.call(
                "search_retrieval_v2",
                **self.common(),
                database_path=str(self.database),
                contract_path=str(self.contract),
                query="雪地道路",
                model_bundle_lock=str(self.model_bundle_lock),
                top_k=2,
            )
        self.assertFalse(rejected["ok"])
        self.assertIn("auto_edit_eligible=false", rejected["error"]["message"])

        v1 = copy.deepcopy(self.production_result())
        v1["format"] = "native-video-retrieval-contract-1"
        with mock.patch.object(
            bridge,
            "search_retrieval_v2_readonly",
            return_value=v1,
        ):
            mixed = self.call(
                "search_retrieval_v2",
                **self.common(),
                database_path=str(self.database),
                contract_path=str(self.contract),
                query="road",
                model_bundle_lock=str(self.model_bundle_lock),
                top_k=1,
            )
        self.assertFalse(mixed["ok"])
        self.assertIn("non-v2 result", mixed["error"]["message"])

    def test_search_requires_explicit_paths_and_rejects_symlink_or_bad_top_k(self) -> None:
        with mock.patch.object(bridge, "search_retrieval_v2_readonly") as search:
            missing = self.call(
                "search_retrieval_v2",
                **self.common(),
                database_path=str(self.database),
                contract_path=str(self.contract),
                query="road",
                model_bundle_lock=str(self.model_bundle_lock),
            )
        self.assertFalse(missing["ok"])
        self.assertIn("top_k", missing["error"]["message"])
        search.assert_not_called()

        outside_lock = self.workspace.parent / "outside-model-lock.json"
        outside_lock.write_text("{}\n", encoding="utf-8")
        self.addCleanup(outside_lock.unlink)
        with mock.patch.object(bridge, "search_retrieval_v2_readonly") as search:
            escaped = self.call(
                "search_retrieval_v2",
                **self.common(),
                database_path=str(self.database),
                contract_path=str(self.contract),
                query="road",
                model_bundle_lock=str(outside_lock),
                top_k=1,
            )
        self.assertFalse(escaped["ok"])
        self.assertIn("inside workspace_root", escaped["error"]["message"])
        search.assert_not_called()


if __name__ == "__main__":
    unittest.main()
