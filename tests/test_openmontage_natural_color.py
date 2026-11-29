import copy
from pathlib import Path
import tempfile
import unittest
from unittest import mock
from scripts import openmontage_natural_color as natural
from scripts.resolve_internal_transport import validate_business_params, InternalTransportError


class NaturalColorTests(unittest.TestCase):
    def test_retained_workspace_template_is_readonly_and_content_bound(self):
        from scripts.source_color_registry import _read_regular
        spec = natural.recipe('sony_sgamut3cine_slog3', target_pipeline='rec709_gamma24_sdr')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            path = root / (spec['profile'] + '.drx')
            path.write_bytes(_read_regular(Path(spec['source_conversion']['path']), 8 * 1024 * 1024))
            retained = copy.deepcopy(spec);retained['source_conversion']['path'] = str(path)
            cuts = [{'recipe':retained}]
            value = dict(look=natural.LOOK, target_pipeline='rec709_gamma24_sdr', cuts=cuts,
                         **natural.preparation_policy(cuts))
            with self.assertRaisesRegex(ValueError, 'recipe changed'):
                natural.validate_preparation(value)
            natural.validate_preparation(value, retained_template_root=root)
            changed = copy.deepcopy(value)
            changed['cuts'][0]['recipe']['source_conversion']['sha256'] = 'a' * 64
            with self.assertRaisesRegex(ValueError, 'recipe changed'):
                natural.validate_preparation(changed, retained_template_root=root)
            with self.assertRaisesRegex(ValueError, 'recipe changed'):
                natural.validate_preparation(value, retained_template_root=root/'other')
            path.write_bytes(b'changed CST')
            with self.assertRaisesRegex(ValueError, 'recipe changed'):
                natural.validate_preparation(value, retained_template_root=root)

    def graph(self):
        return {"nodes": [
            {"id": 10, "enabled": True, "keyframed": False, "params": {}},
            {"id": 20, "enabled": True, "keyframed": False,
             "params": {"gain": dict(r=1.025, g=1.025, b=1.025)}},
            {"id": 30, "enabled": True, "keyframed": False,
             "params": {"offset": dict(r=-.008, g=-.008, b=-.008)}}],
            "connections": [
                dict(from_=10, to=20, sourcePort=64, targetPort=64),
                dict(from_=20, to=30, sourcePort=64, targetPort=64)]}

    def test_disconnected_reversed_disabled_or_identity_grades_rejected(self):
        graph = self.graph()
        for row in graph["connections"]:
            row["from"] = row.pop("from_")
        natural.verify_graph(graph)
        changes = [
            lambda x: x["connections"].pop(),
            lambda x: x["connections"][0].update({"from": 20, "to": 10}),
            lambda x: x["connections"][0].update(targetPort=65),
            lambda x: x["nodes"][1].update(enabled=False),
            lambda x: x["nodes"][2].update(keyframed=True),
            lambda x: x["nodes"][1]["params"]["gain"].update(r=1),
            lambda x: x["nodes"][2]["params"]["offset"].update(b=float("nan")),
        ]
        for change in changes:
            value = copy.deepcopy(graph); change(value)
            with self.assertRaises(ValueError):
                natural.verify_graph(value)

    def test_no_hdr_log_arbitrary_look_or_recipe_substitution(self):
        for profile, target in [("apple_log", "rec709_gamma24_sdr"),
                                 ("apple_native_log2_space_log_gamma", "pq"),
                                 ("tagged_rec709", "pq"), ("unknown", "rec709_gamma24_sdr")]:
            with self.assertRaises(ValueError):
                natural.recipe(profile, target_pipeline=target)
        recipe = natural.recipe("tagged_rec709", target_pipeline="rec709_gamma24_sdr")
        value = dict(look=natural.LOOK, color_policy=natural.POLICY,
                     target_pipeline="rec709_gamma24_sdr", style_card=natural.CARD,
                     style_card_sha256=natural.digest(natural.CARD), cuts=[{"recipe": recipe}])
        natural.validate_preparation(value)
        for key in ("look", "color_policy", "style_card_sha256"):
            bad = copy.deepcopy(value); bad[key] = "substituted"
            with self.assertRaises(ValueError):
                natural.validate_preparation(bad)
        params = dict(plan_path="/work/job/assembly-plan.json", plan_sha256="a"*64,
                      inspection_receipt_path="/work/job/inspection.json", look="natural_sdr")
        validate_business_params("prepare_source_color", params)
        params["look"] = "arbitrary"
        with self.assertRaises(InternalTransportError):
            validate_business_params("prepare_source_color", params)


    def test_mixed_source_recipes_bind_verified_cst_without_rec709_conversion(self):
        sony = natural.recipe("sony_sgamut3cine_slog3", target_pipeline="rec709_gamma24_sdr")
        rec709 = natural.recipe("tagged_rec709", target_pipeline="rec709_gamma24_sdr")
        self.assertTrue(sony["source_conversion"]["native_apply_verified"])
        self.assertNotIn("source_conversion", rec709)
        cuts = [{"recipe": sony}, {"recipe": rec709}]
        value = dict(look=natural.LOOK, target_pipeline="rec709_gamma24_sdr", cuts=cuts,
                     **natural.preparation_policy(cuts))
        natural.validate_preparation(value)
        self.assertEqual(value["color_policy"], natural.MIXED_POLICY)
        for change in (
            lambda x: x.update(source_conversion_applied=False),
            lambda x: x["cuts"][0]["recipe"]["source_conversion"].update(sha256="a"*64),
            lambda x: x["cuts"][1]["recipe"].update(source_conversion_applied=True),
            lambda x: x["cuts"][0]["recipe"].update(profile="tagged_rec709"),
        ):
            bad = copy.deepcopy(value); change(bad)
            with self.assertRaises(ValueError): natural.validate_preparation(bad)

    def test_apple_mixed_look_binds_exact_verified_cst_and_rejects_substitution(self):
        apple = natural.recipe("apple_native_log2_space_log_gamma", target_pipeline="rec709_gamma24_sdr")
        sony = natural.recipe("sony_sgamut3cine_slog3", target_pipeline="rec709_gamma24_sdr")
        rec709 = natural.recipe("tagged_rec709", target_pipeline="rec709_gamma24_sdr")
        self.assertTrue(apple["source_conversion"]["native_apply_verified"])
        self.assertEqual(apple["source_conversion"]["profile"], apple["profile"])
        self.assertNotEqual(apple["source_conversion"]["sha256"], sony["source_conversion"]["sha256"])
        self.assertEqual(apple["nodes"], rec709["nodes"])
        cuts = [{"recipe": copy.deepcopy(r)} for r in [sony]*4 + [rec709]*4 + [apple]]
        value = dict(look=natural.LOOK, target_pipeline="rec709_gamma24_sdr", cuts=cuts,
                     **natural.preparation_policy(cuts))
        natural.validate_preparation(value)
        for change in (
            lambda x: x["cuts"][8]["recipe"].update(source_conversion=sony["source_conversion"]),
            lambda x: x["cuts"][8]["recipe"].update(source_conversion_applied=False),
            lambda x: x["cuts"][8]["recipe"]["source_conversion"].update(native_apply_verified=False),
        ):
            bad = copy.deepcopy(value); change(bad)
            with self.assertRaises(ValueError): natural.validate_preparation(bad)
        with mock.patch("scripts.source_color_registry.resolve_source_color_template", side_effect=ValueError("unverified")):
            with self.assertRaises(ValueError):
                natural.recipe("apple_native_log2_space_log_gamma", target_pipeline="rec709_gamma24_sdr")
