"""Closed local SDR conversion recipes. Offline assets alone never authorize use.

Only a trusted, main-agent-approved installed manifest may declare native
verification. Hash validation detects corruption, not a hostile replacement of
both manifest and assets. No DRX bodies or private source metadata are returned.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat

REGISTRY_ROOT = Path(__file__).parent / "resources/source-color/native-cst-v2"
DJI_REGISTRY_ROOT = REGISTRY_ROOT.with_name("dji-sdr-v1")
RESOLVE_LUT_ROOT = Path("/Library/Application Support/Blackmagic Design/DaVinci Resolve/LUT")
TARGET_PIPELINE = "rec709_gamma24_sdr"
TECHNICAL_LOOK = "technical_sdr"
PROFILES = frozenset(("sony_sgamut3cine_slog3", "apple_native_log2_space_log_gamma"))
DJI_MAVIC_4_PRO_DLOG = "dji_mavic_4_pro_dlog"
_DJI_MAVIC_LUT = "MontageAgent Technical/Mavic-4-Pro-DLog-Rec709-ca8bc7d3bf38.cube"
_DJI_MAVIC_LUT_SHA = "ca8bc7d3bf382512ed9501137c8b88d1829ae9b22a84965d7d2e1339f615de72"
_DJI_MAVIC_DRX_SHA = "8eeb3ed286e314312ecdfbb3500b1c7975aab2fb616aae8e52fa707133a986e4"


def _read_regular(path: Path, limit: int) -> bytes:
    # Reject symlinks in every component, including fixture/installed roots.
    absolute = path.absolute()
    for parent in (absolute, *absolute.parents):
        if parent.is_symlink():
            raise ValueError("registry symlink rejected")
    fd = os.open(absolute, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_size > limit:
            raise ValueError("registry file must be bounded and regular")
        content = stream.read(limit + 1)
        after = os.fstat(stream.fileno())
    identity = lambda s: (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
    if len(content) > limit or identity(before) != identity(after) or identity(after) != identity(absolute.lstat()):
        raise ValueError("registry changed during validation")
    return content


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate manifest JSON key")
        result[key] = value
    return result


def _keys(value, expected):
    if not isinstance(value, dict) or set(value) != set(expected):
        raise ValueError("invalid registry manifest fields")


def _sha(value):
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise ValueError("invalid registry SHA-256")


def load_verified_recipe(profile: str, *, registry_root: Path | None = None) -> dict:
    """Validate the complete fixed registry and return one bounded file binding.

There is deliberately no caller-provided registry path or grade mapping.
Tests isolate REGISTRY_ROOT; production always reads the installed fixed root.
"""
    if not isinstance(profile, str) or profile not in PROFILES:
        raise ValueError("unsupported source color profile")
    root = Path(registry_root) if registry_root is not None else REGISTRY_ROOT
    raw = _read_regular(root / "manifest.json", 16384)
    manifest = json.loads(raw, object_pairs_hook=_object)
    _keys(manifest, ("schema_version", "status", "packaging_allowed", "target_pipeline",
                     "native_apply_verified", "verification_scope", "limitations", "assets"))
    if type(manifest["schema_version"]) is not int or manifest["schema_version"] != 1:
        raise ValueError("unsupported registry schema")
    if manifest["target_pipeline"] != TARGET_PIPELINE:
        raise ValueError("registry target pipeline mismatch")
    if (manifest["native_apply_verified"] is not True or manifest["packaging_allowed"] is not True):
        raise ValueError("CST registry lacks native application and packaging acceptance")
    if manifest["status"] != "native_verified":
        raise ValueError("registry status does not establish native verification")
    if manifest["verification_scope"] != "offline_single_CST_identity_only_delta_other_tool_bytes_preserved_anonymous_envelope":
        raise ValueError("unsupported registry verification scope")
    if not isinstance(manifest["limitations"], list) or any(not isinstance(x, str) for x in manifest["limitations"]):
        raise ValueError("invalid registry limitations")
    assets = manifest["assets"]
    if not isinstance(assets, list) or len(assets) != len(PROFILES):
        raise ValueError("registry requires complete closed profile set")
    seen, selected = set(), None
    for asset in assets:
        _keys(asset, ("profile", "file", "sha256", "tool_sha256", "identity_delta", "native_apply_verified", "verification_file", "verification_sha256"))
        key = asset["profile"]
        if not isinstance(key, str) or key not in PROFILES or key in seen:
            raise ValueError("unknown or duplicate registry profile")
        seen.add(key)
        if asset["file"] != key + ".drx" or asset["native_apply_verified"] is not True:
            raise ValueError("unverified or incorrectly bound registry asset")
        for field in ("sha256", "tool_sha256"):
            _sha(asset[field])
        delta = asset["identity_delta"]
        _keys(delta, ("offset", "length", "replacement_clip_version", "non_identity_sha256", "parameter_container_sha256"))
        if (type(delta["offset"]) is not int or delta["offset"] != 116
                or type(delta["length"]) is not int or delta["length"] != 36
                or delta["replacement_clip_version"] != "00000000-0000-0000-0000-000000000002"):
            raise ValueError("unsupported native identity delta")
        _sha(delta["non_identity_sha256"])
        _sha(delta["parameter_container_sha256"])
        path = root / asset["file"]
        content = _read_regular(path, 16384)
        if hashlib.sha256(content).hexdigest() != asset["sha256"]:
            raise ValueError("registry asset SHA-256 mismatch")
        if asset["verification_file"] != key + ".native-verification.json":
            raise ValueError("invalid native verification receipt binding")
        _sha(asset["verification_sha256"])
        receipt_raw = _read_regular(root / asset["verification_file"], 8192)
        if hashlib.sha256(receipt_raw).hexdigest() != asset["verification_sha256"]:
            raise ValueError("native verification receipt SHA mismatch")
        receipt = json.loads(receipt_raw, object_pairs_hook=_object)
        _keys(receipt, ("schema_version", "profile", "target_pipeline", "template_sha256", "export_drx_sha256",
                        "native_readback_verified", "resolve_version", "fixture_identity", "export_file"))
        if (type(receipt["schema_version"]) is not int or receipt["schema_version"] != 1
                or receipt["profile"] != key or receipt["target_pipeline"] != TARGET_PIPELINE
                or receipt["template_sha256"] != asset["sha256"] or receipt["native_readback_verified"] is not True):
            raise ValueError("native verification receipt does not bind this SDR template")
        for field in ("resolve_version", "fixture_identity"):
            if not isinstance(receipt[field], str) or not receipt[field].strip():
                raise ValueError("native receipt requires version and fixture identity")
        if receipt["export_file"] != key + ".native-export.drx":
            raise ValueError("invalid native export binding")
        _sha(receipt["export_drx_sha256"])
        export = _read_regular(root / receipt["export_file"], 128 * 1024)
        if hashlib.sha256(export).hexdigest() != receipt["export_drx_sha256"]:
            raise ValueError("native export SHA mismatch")
        if key == profile:
            selected = {"profile": key, "target_pipeline": TARGET_PIPELINE,
                        "path": str(path.absolute()), "sha256": asset["sha256"],
                        "native_apply_verified": True, "verification_sha256": asset["verification_sha256"]}
    return selected


def resolve_source_color_template(profile: str, *, target_pipeline: str) -> dict:
    """Fixed-root adapter retaining explicit SDR target validation."""
    if target_pipeline != TARGET_PIPELINE:
        raise ValueError("unsupported target pipeline; SDR CST cannot target HDR/PQ")
    return load_verified_recipe(profile)


def technical_source_recipe(profile: str, *, target_pipeline: str) -> dict:
    if target_pipeline != TARGET_PIPELINE:
        raise ValueError("technical SDR baseline needs its verified Rec.709 target")
    if profile == "tagged_rec709":
        return {"profile": profile, "target_pipeline": target_pipeline, "preserve_neutral_grade": True}
    if profile == DJI_MAVIC_4_PRO_DLOG:
        template = DJI_REGISTRY_ROOT / (profile + ".drx")
        if hashlib.sha256(_read_regular(template, 16384)).hexdigest() != _DJI_MAVIC_DRX_SHA:
            raise ValueError("DJI technical template SHA-256 mismatch")
        return {"profile": profile, "target_pipeline": target_pipeline, "path": str(template.absolute()),
                "sha256": _DJI_MAVIC_DRX_SHA, "lut_relative": _DJI_MAVIC_LUT,
                "lut_sha256": _DJI_MAVIC_LUT_SHA}
    return resolve_source_color_template(profile, target_pipeline=target_pipeline)


def verified_dji_lut(recipe: dict) -> bytes:
    """Check the Resolve asset before every live use; historical reads can use proofs."""
    if (recipe.get("profile") != DJI_MAVIC_4_PRO_DLOG
            or recipe.get("lut_relative") != _DJI_MAVIC_LUT or recipe.get("lut_sha256") != _DJI_MAVIC_LUT_SHA):
        raise ValueError("unsupported DJI LUT recipe")
    content = _read_regular(RESOLVE_LUT_ROOT / _DJI_MAVIC_LUT, 4 * 1024 * 1024)
    if hashlib.sha256(content).hexdigest() != _DJI_MAVIC_LUT_SHA:
        raise ValueError("installed DJI LUT SHA-256 mismatch")
    return content
