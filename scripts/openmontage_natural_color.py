"""Closed SDR density look, optionally after a separately verified source CST."""
from __future__ import annotations
import copy
import hashlib
import json
import math
import re
from pathlib import Path

POLICY = "natural_rec709_density_v1"
LOOK = "natural_sdr"
CARD = {
    "name": "自然克制 SDR",
    "reference_source": "文字要求：自然、中性、保留海水与雪地细节",
    "palette": "保留原有色相，不增加染色",
    "white_balance": "保持已检查素材的白平衡；不声称自动校正光源",
    "contrast_density": "等量 RGB gain 1.025，再加等量 offset -0.008；温和增加密度",
    "black_point": "固定小幅下调，应用后逐帧检查暗部",
    "highlight_behavior": "不重建高光；需检查雪地、天空和波浪细节",
    "saturation": "不另行改变饱和度",
    "skin_handling": "不单独检测或修改肤色",
    "texture": "不加颗粒、锐化或 LUT",
    "hdr_constraints": "仅 Rec.709 Gamma 2.4 SDR；拒绝 Log、PQ、HLG 和未知源",
}


MIXED_POLICY = "natural_verified_source_density_v2"
MIXED_CARD = {**CARD,
    "contrast_density": "明确标记的 Log 先使用已验证 CST 转至 Rec.709 Gamma 2.4，再等量 RGB gain 1.025、offset -0.008；已标记 Rec.709 不重复转换",
    "hdr_constraints": "仅 Rec.709 Gamma 2.4 SDR；Log 必须匹配本地已原生验证的 CST；拒绝 PQ、HLG 和未知源",
}


def preparation_policy(cuts: list[dict]) -> dict:
    converted = any(cut["recipe"].get("source_conversion_applied") is True for cut in cuts)
    card = MIXED_CARD if converted else CARD
    return dict(color_policy=MIXED_POLICY if converted else POLICY,
                style_card=copy.deepcopy(card), style_card_sha256=digest(card),
                source_conversion_applied=converted)


def recipe(profile: str, *, target_pipeline: str) -> dict:
    if target_pipeline != "rec709_gamma24_sdr":
        raise ValueError("natural SDR look requires the verified SDR target")
    if profile not in ("tagged_rec709", "sony_sgamut3cine_slog3",
                       "apple_native_log2_space_log_gamma"):
        raise ValueError("natural SDR source profile has not been accepted")
    if profile != "tagged_rec709":
        from scripts.source_color_registry import resolve_source_color_template
        conversion = resolve_source_color_template(profile, target_pipeline=target_pipeline)
        result = recipe("tagged_rec709", target_pipeline=target_pipeline)
        result.update(profile=profile, color_policy=MIXED_POLICY,
                      source_conversion_applied=True, style_card=copy.deepcopy(MIXED_CARD),
                      source_conversion=conversion)
        return result
    return {"profile": profile, "target_pipeline": target_pipeline,
            "color_policy": POLICY, "source_conversion_applied": False,
            "style_card": copy.deepcopy(CARD),
            "nodes": [
                {"label": "OpenMontage Natural Density",
                 "params": {"space": "drx", "gain": dict(r=1.025, g=1.025, b=1.025)}},
                {"label": "OpenMontage Natural Black",
                 "params": {"space": "drx", "offset": dict(r=-0.008, g=-0.008, b=-0.008)}},
            ]}


def digest(value: dict) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                    ensure_ascii=True).encode("ascii")).hexdigest()


def validate_preparation(value: dict, *, retained_template_root: Path | None = None) -> None:
    """Do not let a caller swap a ready CST receipt into the natural branch."""
    expected = preparation_policy(value.get("cuts", []))
    if (value.get("look") != LOOK
            or any(value.get(key) != expected[key] for key in
                   ("color_policy", "style_card", "style_card_sha256"))
            or ("source_conversion_applied" in value and
                value["source_conversion_applied"] is not expected["source_conversion_applied"])):
        raise ValueError("natural SDR policy or style card changed")
    for cut in value.get("cuts", []):
        supplied = cut.get("recipe", {})
        expected_recipe = recipe(supplied.get("profile"), target_pipeline=value["target_pipeline"])
        comparable = supplied
        # Read-only historical child loading may retain the workspace asset
        # path from before installation. Execution preparation stays exact.
        if supplied != expected_recipe and retained_template_root is not None:
            conversion = supplied.get('source_conversion', {})
            expected_conversion = expected_recipe.get('source_conversion', {})
            retained = retained_template_root / (supplied['profile'] + '.drx')
            if conversion.get('path') == str(retained) and expected_conversion:
                from scripts.source_color_registry import _read_regular
                content = _read_regular(retained, 8 * 1024 * 1024)
                if hashlib.sha256(content).hexdigest() == expected_conversion['sha256']:
                    comparable = copy.deepcopy(supplied)
                    comparable['source_conversion']['path'] = expected_conversion['path']
        if comparable != expected_recipe:
            raise ValueError("natural SDR recipe changed")


def verify_authored_nodes(nodes: list[dict]) -> None:
    if len(nodes) != 2:
        raise ValueError("natural SDR requires its two explicit nodes")
    for node, control, expected in zip(nodes, ("gain", "offset"), (1.025, -0.008)):
        if node.get("enabled") is not True or node.get("keyframed"):
            raise ValueError("natural SDR nodes must be enabled and static")
        values = node.get("params", {}).get(control, {})
        for channel in ("r", "g", "b"):
            actual = values.get(channel)
            if (type(actual) not in (int, float) or not math.isfinite(actual)
                    or abs(actual - expected) > 1e-6):
                raise ValueError("natural SDR authored controls differ from the approved card")


def verify_graph(parsed: dict) -> None:
    nodes = parsed.get("nodes", [])
    ids = [node.get("id") for node in nodes]
    if (len(ids) != 3 or any(type(n) is not int for n in ids) or len(set(ids)) != 3):
        raise ValueError("natural SDR requires neutral, density, black nodes")
    verify_authored_nodes(nodes[-2:])
    edges = parsed.get("connections", [])
    actual = [(e.get("from"), e.get("to"), e.get("sourcePort"), e.get("targetPort")) for e in edges]
    expected = [(ids[0], ids[1], 64, 64), (ids[1], ids[2], 64, 64)]
    if len(actual) != 2 or set(actual) != set(expected):
        raise ValueError("natural SDR serial node topology changed")


def validate_mixed_child(operation: dict, variant: dict, timeline_items: list[dict], job: Path) -> None:
    parent_id = operation.get("parent_job_id")
    if (not isinstance(parent_id, str) or Path(parent_id).name != parent_id
            or not parent_id.startswith("openmontage-app-")):
        raise ValueError("mixed source child parent identity changed")
    count = len(timeline_items)
    applied = operation.get("applied", [])
    if [row.get("cut_index") for row in applied] != list(range(1, count + 1)):
        raise ValueError("mixed source child cut coverage changed")
    retained_root = job.parent.parent / 'scripts/resources/source-color/native-cst-v2'
    validate_preparation({**operation, "look": LOOK,
                          "target_pipeline": "rec709_gamma24_sdr", "cuts": applied},
                         retained_template_root=retained_root)
    from scripts.source_color_receipts import read_object_with_sha
    prepared_path = Path(operation.get("prepared_receipt_path", ""))
    if (not prepared_path.is_absolute()
            or prepared_path.parent != job.parent / operation["parent_job_id"]
            or not prepared_path.name.startswith("source-color-preparation-")):
        raise ValueError("mixed source child preparation path changed")
    prepared, prepared_sha = read_object_with_sha(prepared_path)
    if (prepared_sha != operation.get("prepared_sha256")
            or prepared.get("job_id") != operation["parent_job_id"]
            or prepared.get("plan_sha256") != operation.get("plan_sha256")
            or prepared.get("status") != "source_color_prepared_pending_execution"
            or [(r.get("cut_index"), r.get("recipe")) for r in prepared.get("cuts", [])]
               != [(r.get("cut_index"), r.get("recipe")) for r in applied]):
        raise ValueError("mixed source child preparation binding changed")
    validate_preparation(prepared, retained_template_root=retained_root)
    expected = preparation_policy(applied)
    for key in ("color_policy", "style_card_sha256", "source_conversion_applied"):
        if variant.get(key) != expected[key] or operation.get(key) != expected[key]:
            raise ValueError("mixed source child policy changed")
    from scripts.source_color_registry import _read_regular
    ids = [row.get("timeline_item_id") for row in applied]
    if (any(not isinstance(x, str) or not x for x in ids)
            or len(set(ids)) != count or ids != [item.get("id") for item in timeline_items]):
        raise ValueError("mixed source child timeline items changed")
    def valid_hash(value):
        return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None
    for row in applied:
        spec, proof = row["recipe"], row.get("proof", {})
        converted = spec["source_conversion_applied"]
        if not all(valid_hash(proof.get(k)) for k in ("template_sha256", "native_export_sha256")):
            raise ValueError("mixed source child proof hashes missing")
        template = job / (str(row["cut_index"]) + ".approved.drx")
        native = Path(row.get("native_export", ""))
        if (not native.is_absolute() or native.parent.parent != job
                or native.parent.name != "applied-grade-" + str(row["cut_index"]) 
                or hashlib.sha256(_read_regular(template, 128 * 1024)).hexdigest() != proof["template_sha256"]
                or hashlib.sha256(_read_regular(native, 128 * 1024)).hexdigest() != proof["native_export_sha256"]):
            raise ValueError("mixed source child grade files changed")
        if (row.get("status") != "native_readback_verified"
                or proof.get("color_policy") != spec["color_policy"]
                or proof.get("native_readback_verified") is not True
                or proof.get("source_conversion_applied") is not converted):
            raise ValueError("mixed source child native proof changed")
        if converted:
            cst = proof.get("source_conversion_proof", {})
            if (not valid_hash(cst.get("parameter_container_sha256"))
                    or not valid_hash(cst.get("export_drx_sha256"))
                    or cst.get("native_tool_bytes_verified") is not True
                    or cst.get("template_sha256") != spec["source_conversion"]["sha256"]
                    or cst.get("export_drx_sha256") != proof.get("native_export_sha256")):
                raise ValueError("mixed source child CST proof changed")
        elif "source_conversion_proof" in proof:
            raise ValueError("Rec.709 cut must not carry a source conversion")
