"""Save the completed native state for later migration recovery.

Assembly and pre-effect backups are not final-state exports. A checkpoint binds
its own DRP to live cuts, grades, geometry, settings and soundtrack source trims.
It transfers no picture, audio or final-film approval.
"""
from __future__ import annotations

from copy import deepcopy
from fractions import Fraction
import json
import math
from pathlib import Path
import shutil
import subprocess
import uuid

from scripts.candidate_geometry_plan import write_json
from scripts.openmontage_audio import audio_tracks, source_snapshot
from scripts.openmontage_effects import (
    _archive, _parse_sequence, _content, read_audio_bindings, verify_imported_sequence,
)
from scripts.openmontage_preview import inspect_live
from scripts.openmontage_style import read_grades


class NativeRecoveryMediaUnavailable(ValueError):
    """A repairable file-path failure found before any Resolve call."""

    def __init__(self, paths: list[str]):
        super().__init__(
            "历史项目素材库文件缺失或改名，未导入项目。\n"
            "请将以下素材或配乐恢复到列出的目标路径，并保留原文件名，再重新准备完整原生恢复。\n"
            "原归档和旧确认保持不变；未完成的准备记录保留，不会自动改走基础硬切。\n"
            + "\n".join(paths)
        )


def bind_native_sequence(path: Path, receipt: dict, state: dict, *, codec_workspace: Path | None = None) -> dict:
    """Select the actual working sequence by native item IDs, never its name."""
    if receipt.get("retime_variant"):
        from scripts.openmontage_retime_native import verify_retimed_sequence
        variant = receipt["retime_variant"]
        structure = verify_retimed_sequence(codec_workspace if codec_workspace is not None else Path(variant["workspace_root"]), path,
            state["current"], state["video_probes"], variant["basis_receipt"],
            variant["basis_candidates"], variant["exported_sequence"], variant["curves"],
            state["retime_media"], **({'effects': receipt['effects_variant']['effects']}
                if receipt.get('effects_variant') else {}))
    else:
        origins = None
        if "source_clock_validation" in receipt:
            from scripts.openmontage_source_clock import SOURCE_CLOCK_POLICY, native_rate
            if receipt["source_clock_validation"].get("policy") != SOURCE_CLOCK_POLICY:
                raise ValueError("native checkpoint source clock policy changed")
            origins = []
            timeline_rate = native_rate(state["timeline_settings"]["timelineFrameRate"])
            for candidate in state["candidates"]:
                clock = candidate.get("source_clock", {})
                projection = clock.get("native_getter_projection", {})
                if (clock.get("format") != SOURCE_CLOCK_POLICY["format"]
                        or projection.get("timeline_item_id") != candidate["timeline_item_id"]
                        or projection.get("source_start") != candidate["source_start_frame"]
                        or projection.get("source_end") != candidate["source_end_frame"]
                        or Fraction(clock["timeline_rate"]) != timeline_rate):
                    raise ValueError("native checkpoint source clock binding changed")
                start, end, rate = (Fraction(clock[key]) for key in ("source_start", "source_end", "source_rate"))
                if (start < 0 or end <= start or rate <= 0
                        or (end - start) * timeline_rate / rate !=
                        candidate["record_end_frame"] - candidate["record_start_frame"]):
                    raise ValueError("native checkpoint source clock range changed")
                origins.append(start * timeline_rate / rate)
        structure = verify_imported_sequence(path, state["current"], state["video_probes"], receipt,
            state["candidates"], receipt.get("effects_variant", {}).get("effects", []),
            **({"native_in_positions": origins} if origins is not None else {}))
    root = _parse_sequence(_archive(path)[structure["entry"]])
    return {**structure, "timeline_uuid": root.attrib["DbId"]}


def native_parameter_content(root) -> tuple:
    """Compare opaque grade versions and effect parameters, not export caches.

    Resolve regenerates thumbnail IDs and opaque transition FieldsBlob state on
    each export. Those bytes are retained in the DRP, but are not evidence of
    changed grading. The existing live/XML binder verifies types and cut ranges;
    this separate comparison covers full grade/version and effect records.
    """
    return tuple(_content(element) for element in root.iter()
                 if element.tag in {"pLmVerTable", "EffectFiltersBA", "Radiometry"})


def _projection_candidate(candidate: dict) -> dict:
    """Remove only validated integer-getter projections, keeping exact clocks."""
    from scripts.openmontage_source_clock import SOURCE_CLOCK_POLICY
    value = deepcopy(candidate)
    clock = value["source_clock"]
    if clock["format"] != SOURCE_CLOCK_POLICY["format"]:
        raise ValueError("unknown exact source clock")
    projection = clock.pop("native_getter_projection")
    start, end = value.pop("source_start_frame"), value.pop("source_end_frame")
    if (type(start) is not int or type(end) is not int or start < 0 or end <= start
            or projection.pop("source_start") != start or projection.pop("source_end") != end
            or projection.get("timeline_item_id") != value["timeline_item_id"]):
        raise ValueError("integer source projection is unbound")
    clock["native_getter_identity"] = projection
    rate, timeline_rate = Fraction(clock["source_rate"]), Fraction(clock["timeline_rate"])
    duration = value["record_end_frame"] - value["record_start_frame"]
    if (rate <= 0 or timeline_rate <= 0 or duration <= 0
            or (Fraction(clock["source_end"]) - Fraction(clock["source_start"])) * timeline_rate / rate != duration):
        raise ValueError("exact source clock duration changed")
    labels = {Fraction(n, 1001): label for n, label in (
        (24000, 23.976), (30000, 29.97), (48000, 47.952), (60000, 59.94), (120000, 119.88))}
    source_fps = labels.get(rate, float(rate))
    if not value["frames"]:
        raise ValueError("missing source projection frames")
    for frame in value["frames"]:
        offset = frame["record_frame"] - value["record_start_frame"]
        expected = start + (2 * offset * (end - start) + duration) // (2 * duration)
        actual = frame.pop("expected_source_frame")
        seconds = frame.pop("source_time_seconds")
        if (type(offset) is not int or not 0 <= offset < duration or type(actual) is not int
                or actual != expected or type(seconds) not in (int, float)
                or not math.isfinite(seconds) or not math.isclose(seconds, expected / source_fps, rel_tol=0, abs_tol=1e-12)):
            raise ValueError("derived source projection frame changed")
    return value


def exact_candidate_projections_match(before: list, after: list) -> bool:
    """Recognize a paired one-frame getter truncation, never a cut tolerance."""
    if not before or len(before) != len(after):
        return False
    try:
        for old, new in zip(before, after):
            shift = new["source_start_frame"] - old["source_start_frame"]
            if (type(shift) is not int or abs(shift) > 1
                    or new["source_end_frame"] - old["source_end_frame"] != shift
                    or _projection_candidate(old) != _projection_candidate(new)):
                return False
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return False
    return True


def original_getter_projection_only(before: dict, after: dict) -> bool:
    """Eligibility only: unchanged original native content must also be proved."""
    old, new = deepcopy(before), deepcopy(after)
    try:
        a, b = old["tracks"]["video"]["tracks"], new["tracks"]["video"]["tracks"]
        if len(a) != 1 or len(b) != 1 or not a[0]["items"] or len(a[0]["items"]) != len(b[0]["items"]):
            return False
        for x, y in zip(a[0]["items"], b[0]["items"]):
            shift = y["source_start"] - x["source_start"]
            if (type(shift) is not int or abs(shift) > 1
                    or y["source_end"] - x["source_end"] != shift):
                return False
            for key in ("source_start", "source_end"):
                if type(x[key]) is not int or type(y[key]) is not int:
                    return False
                x.pop(key); y.pop(key)
        return old == new
    except (KeyError, TypeError, ValueError):
        return False


def original_native_content(root) -> tuple:
    """Keep all original native content except regenerated thumbnail IDs/save time."""
    view = deepcopy(root)
    for element in view.findall("./DbSavedTime"):
        view.remove(element)
    for element in view.findall("./VideoTrackVec/Element/Sm2TiTrack/Items/Element/Sm2TiVideoClip/Thumbnail/BtThumnail"):
        element.attrib.pop("DbId", None)
    return _content(view)


def _render_grade_probes(grades: list) -> list:
    """Shared library album listings are not a timeline item's grade contents."""
    value = deepcopy(grades)
    for row in value:
        if isinstance(row.get("gallery"), dict):
            row["gallery"].pop("power_grade_albums", None)
    return value


def _original_sequence(path: Path, original: dict):
    from scripts.openmontage_effects import SEQUENCE_ENTRY
    ids = [row["timeline_item_id"] for row in original["tracks"]["video"]["tracks"][0]["items"]]
    matches = []
    for entry, data in _archive(path).items():
        if SEQUENCE_ENTRY.search(entry):
            root = _parse_sequence(data)
            nodes = root.findall("./VideoTrackVec/Element/Sm2TiTrack/Items/Element/Sm2TiVideoClip")
            if [node.attrib.get("DbId") for node in nodes] == ids:
                matches.append(root)
    if len(matches) != 1:
        raise ValueError("original native sequence identity is ambiguous")
    return matches[0]


async def verify_reopened_render_basis(call, job: Path, receipt: dict, approved_sha: str,
                                       value: dict, fresh: tuple, original: dict) -> dict:
    """Read-only native proof for exact-clock renders whose integer getters drifted."""
    from scripts.openmontage_source_clock import SOURCE_CLOCK_POLICY
    basis = value["render_basis"]
    if (receipt.get("source_clock_validation", {}).get("policy") != SOURCE_CLOCK_POLICY
            or receipt.get("retime_variant") or receipt.get("effects_variant")
            or fresh[0] != basis["current"] or fresh[2] != basis["geometry"]
            or not exact_candidate_projections_match(basis["candidates"], fresh[1])
            or not original_getter_projection_only(basis["original"], original)):
        raise ValueError("picture, audio or original timeline changed during render or inspection")
    checkpoint_path = Path(value["native_checkpoint_path"])
    movie = Path(value["output_path"])
    if (checkpoint_path.is_symlink() or checkpoint_path.parent.is_symlink()
            or movie.parent.parent.resolve() != job.resolve() or checkpoint_path.parent != movie.parent):
        raise ValueError("reopen proof requires this render's native checkpoint")
    checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    saved = checkpoint["native_state"]
    previous = Path(checkpoint["project_export"])
    if (checkpoint.get("format") != "openmontage-native-history-checkpoint-1"
            or checkpoint.get("status") != "native_export_verified_pending_recovery"
            or checkpoint.get("job_id") != job.name or checkpoint.get("plan_sha256") != approved_sha
            or checkpoint.get("native_grade_effect_parameters_unchanged") is not True
            or {k: saved[k] for k in basis} != basis or saved["project"] != receipt["project"]
            or previous.is_symlink() or previous.parent != checkpoint_path.parent
            or previous.stat().st_size != checkpoint["export_size"]
            or previous.stat().st_mtime_ns != checkpoint["export_mtime_ns"]):
        raise ValueError("saved native checkpoint no longer binds the render basis")
    if bind_native_sequence(previous, receipt, saved) != checkpoint["sequence"]:
        raise ValueError("saved native sequence changed")
    output = movie.parent / ("basis-reinspection-" + uuid.uuid4().hex)
    output.mkdir()
    result = {"status": "started", "approvals_transferred": False, "final_film": False}
    record_path = output / "native-basis-proof.json"
    write_json(record_path, result)
    try:
        state = await read_native_state(call, receipt)
        result["native_state"] = state
        write_json(record_path, result)
        if ((state["current"], state["candidates"], state["geometry"]) != fresh
                or state["original"] != original or state["audio"] != basis["audio"]
                or state["project"] != saved["project"]
                or _render_grade_probes(state["grades"]) != _render_grade_probes(saved["grades"])
                or state["audio_sources"] != saved["audio_sources"]):
            raise ValueError("native state changed while reading reopen evidence")
        destination = output / "NativeReinspection.drp"
        response = await call("project_manager", "export_project", {
            "name": receipt["project"]["name"], "path": str(destination), "with_stills_and_luts": True})
        if response.get("success") is not True or destination.is_symlink() or not destination.is_file():
            raise ValueError("native reopen export was not confirmed")
        binding = bind_native_sequence(destination, receipt, state)
        a = _parse_sequence(_archive(previous)[checkpoint["sequence"]["entry"]])
        b = _parse_sequence(_archive(destination)[binding["entry"]])
        if (native_parameter_content(a) != native_parameter_content(b)
                or original_native_content(_original_sequence(previous, basis["original"]))
                != original_native_content(_original_sequence(destination, original))):
            raise ValueError("native grades or original source ranges/content changed")
        if await read_native_state(call, receipt) != state:
            raise ValueError("native state changed during reopen export")
        result.update(status="exact_clocks_and_native_original_verified", project_export=str(destination),
            working_sequence=binding, original_unchanged=True, receipt_path=str(record_path))
    except BaseException as error:
        result.update(status="failed_requires_inspection", error=str(error))
        raise
    finally:
        write_json(record_path, result)
    return result


async def read_native_state(call, receipt: dict) -> dict:
    current, candidates, geometry = await inspect_live(call, receipt)
    raw_items = (await call("timeline", "get_items", {"track_type": "video", "index": 1}))["items"]
    probes = []
    for index, item in enumerate(raw_items):
        locator = {"track_type": "video", "track_index": 1, "item_index": index}
        if (await call("timeline_item", "get_unique_id", locator))["id"] != item["id"]:
            raise ValueError("native checkpoint video locator changed")
        probe = {"item": item, "media": await call("timeline_item", "get_media_pool_item", locator)}
        if receipt.get("retime_variant") and probe['media'].get('id'):
            probe.update(source_start=(await call("timeline_item", "get_source_start_frame", locator))["frame"],
                source_end=(await call("timeline_item", "get_source_end_frame", locator))["frame"])
        probes.append(probe)
    audio = await audio_tracks(call)
    bindings = await read_audio_bindings(call, audio)
    audio_sources = []
    for binding in bindings:
        properties = (await call("media_pool_item", "get_clip_property", {
            "clip_id": binding["media_pool_item_id"]}))["properties"]
        audio_sources.append({**binding, "source_path": properties["File Path"]})
    state = {"project": await call("project_manager", "get_current"),
        "current": current, "candidates": candidates, "geometry": geometry, "video_probes": probes,
        "grades": await read_grades(call, candidates),
        "project_settings": (await call("project_manager", "project_settings_snapshot"))["settings"],
        "timeline_settings": (await call("timeline", "get_setting"))["settings"],
        "audio": audio, "audio_sources": audio_sources,
        "original": await source_snapshot(call, receipt)}
    if receipt.get("retime_variant"):
        state["retime_media"] = (await call("media_pool", "phase18a_inventory_snapshot"))["clips"]
    return state


async def capture_native_checkpoint(call, job: Path, receipt: dict, approved_sha: str,
                                    basis: dict, output: Path) -> dict:
    """Create one checkpoint in the new final-output directory; retain failures.

    The final-render coordinator owns the attempt and explicit authorization.
    This helper never changes clips, imports projects or duplicates timelines.
    """
    if (output.is_symlink() or output.resolve().parent != job.resolve()
            or not output.name.startswith("final-") or receipt["openmontage_plan_sha256"] != approved_sha):
        raise ValueError("native checkpoint must belong to this final-output attempt")
    path = output / "NativeProject.drp"
    record_path = output / "native-checkpoint.json"
    if path.exists() or record_path.exists():
        raise ValueError("native checkpoint already attempted; do not overwrite or retry it")
    result = {"format": "openmontage-native-history-checkpoint-1", "status": "started",
        "job_id": job.name, "plan_sha256": approved_sha, "receipt_path": str(record_path),
        "project_export": str(path), "approvals_transferred": False,
        "audio_review": "audio_not_reviewed", "final_film": False}
    write_json(record_path, result)
    try:
        state = await read_native_state(call, receipt)
        if ({key: state[key] for key in ("current", "candidates", "geometry", "audio", "original")} != basis
                or state["project"] != receipt["project"]):
            raise ValueError("native checkpoint no longer matches the final render basis")
        result["native_state"] = state
        # ExportProject captures the live project, including stills and LUTs.
        # Do not save unrelated edits or replace the earlier assembly backup.
        response = await call("project_manager", "export_project", {
            "name": receipt["project"]["name"], "path": str(path), "with_stills_and_luts": True})
        result["export_response"] = response
        if response.get("success") is not True or not path.is_file() or path.stat().st_size == 0:
            raise ValueError("native checkpoint export was not confirmed")
        result["sequence"] = bind_native_sequence(path, receipt, state)
        if await read_native_state(call, receipt) != state:
            raise ValueError("native picture, grades, settings or soundtrack changed during checkpoint")
        # The public grade graph only exposes labels/LUTs/versions, not all
        # corrector values. Compare complete native grade and effect records in
        # a second export, separately from the live/XML structural checks.
        readback = output / "NativeReadback.drp"
        response = await call("project_manager", "export_project", {
            "name": receipt["project"]["name"], "path": str(readback), "with_stills_and_luts": True})
        if response.get("success") is not True or not readback.is_file():
            raise ValueError("native checkpoint readback export was not confirmed")
        verified = bind_native_sequence(readback, receipt, state)
        before_xml = _parse_sequence(_archive(path)[result["sequence"]["entry"]])
        after_xml = _parse_sequence(_archive(readback)[verified["entry"]])
        if native_parameter_content(before_xml) != native_parameter_content(after_xml):
            raise ValueError("native grade or effect parameters changed between exports")
        result.update(status="native_export_verified_pending_recovery", export_size=path.stat().st_size,
            export_mtime_ns=path.stat().st_mtime_ns, resolve_receipt=deepcopy(receipt),
            native_readback_path=str(readback), native_grade_effect_parameters_unchanged=True)
        # Approval records are not recovery evidence and must not be transferred.
        result["resolve_receipt"].pop("picture_check_receipt", None)
        result["resolve_receipt"].pop("picture_preview", None)
    except BaseException as error:
        result.update(status="failed_requires_inspection", error=str(error))
        raise
    finally:
        write_json(record_path, result)
    return result


def checkpoint_sequence_matches(saved: dict, rebuilt: dict) -> bool:
    """Recognize the one published speed snapshot predating derived fields.

    Its curves already belong to the saved resolve_receipt and are verified
    against every native map. The newer binder also projects those curves,
    source FPS/length and raw indexes into its result. Compare every old field;
    never rewrite the checkpoint or accept missing fields in a current record.
    """
    if saved == rebuilt:
        return True
    old_keys = {"clips", "entry", "native_source_range_verified", "source_origin_pixel_verified",
        "speed_map_count", "status", "timeline_fps", "timeline_id", "timeline_uuid", "visual_speed_verified"}
    clip_keys = {"cut", "frames", "item", "media_pool_item_id", "native_in_frame", "retimed",
        "source_end_frame", "source_start_frame"}
    added = {"item_index", "source_frames", "source_fps"}
    if (set(saved) != old_keys or set(rebuilt) != old_keys | {"curves"}
            or saved["status"] != "native_speed_structure_verified"
            or not saved["clips"] or len(saved["clips"]) != len(rebuilt["clips"])
            or any(set(row) != clip_keys for row in saved["clips"])
            or any(set(row) != clip_keys | added for row in rebuilt["clips"])):
        return False
    projection = {key: value for key, value in rebuilt.items() if key != "curves"}
    projection["clips"] = [{key: value for key, value in row.items() if key not in added}
                           for row in rebuilt["clips"]]
    return saved == projection


def archived_checkpoint(archive: Path, source: Path, project: Path, original_plan: dict,
                        *, codec_workspace: Path | None = None) -> tuple[dict, Path]:
    """Read the final-state checkpoint, not the assembly/pre-music backup."""
    from scripts.montage_history import read_record
    final = read_record(project / "final-current.json", archive)
    old_path = Path(final["native_checkpoint_path"])
    old_project = source / "work" / project.name
    if (not old_path.is_absolute() or not old_path.is_relative_to(old_project)
            or old_path.name != "native-checkpoint.json" or not old_path.parent.name.startswith("final-")
            or old_path.parent.parent != old_project):
        raise ValueError("历史原生快照不属于所选项目的最终导出")
    path = archive / old_path.relative_to(source)
    checkpoint = read_record(path, archive)
    receipt = checkpoint["resolve_receipt"]
    if (checkpoint.get("format") != "openmontage-native-history-checkpoint-1"
            or checkpoint.get("status") != "native_export_verified_pending_recovery"
            or checkpoint["job_id"] != project.name or checkpoint["plan_sha256"] != original_plan["plan_sha256"]
            or checkpoint["receipt_path"] != str(old_path)
            or final["plan_sha256"] != original_plan["plan_sha256"]
            or checkpoint.get("approvals_transferred") is not False
            or checkpoint.get("native_grade_effect_parameters_unchanged") is not True
            or receipt["openmontage_plan_sha256"] != original_plan["plan_sha256"]
            or receipt["shots"] != original_plan["shots"]
            or checkpoint["native_state"]["project"] != receipt["project"]
            or checkpoint["native_state"]["current"]["id"] != receipt["working_timeline"]["id"]):
        raise ValueError("历史原生快照与原计划不一致或尚未通过验证")

    def artifact(key: str, filename: str) -> Path:
        value = Path(checkpoint[key])
        if value != old_path.with_name(filename):
            raise ValueError("历史原生快照文件绑定不一致")
        value = archive / value.relative_to(source)
        if value.is_symlink() or not value.is_file() or value.parent.resolve() != path.parent.resolve():
            raise ValueError("归档原生项目文件缺失或越界")
        return value

    native = artifact("project_export", "NativeProject.drp")
    readback = artifact("native_readback_path", "NativeReadback.drp")
    if (native.stat().st_size != checkpoint["export_size"]
            or native.stat().st_mtime_ns != checkpoint["export_mtime_ns"]):
        raise ValueError("归档原生项目文件已改变")
    bound = bind_native_sequence(native, receipt, checkpoint["native_state"], codec_workspace=codec_workspace)
    checked = bind_native_sequence(readback, receipt, checkpoint["native_state"], codec_workspace=codec_workspace)
    if not checkpoint_sequence_matches(checkpoint["sequence"], bound):
        raise ValueError("归档原生序列与保存的读回不一致")
    if native_parameter_content(_parse_sequence(_archive(native)[bound["entry"]])) != native_parameter_content(
            _parse_sequence(_archive(readback)[checked["entry"]])):
        raise ValueError("归档原生调色或效果参数读回已改变")
    return checkpoint, path


def recovery_media_target(old: str, mappings: dict, archive: Path, source: Path) -> Path:
    """Use the same explicit relocation for preflight and live pool relinking."""
    if old in mappings.values():
        return Path(old)
    if old in mappings:
        return Path(mappings[old])
    path = Path(old)
    return archive / path.relative_to(source) if path.is_relative_to(source) else path


def check_recovery_media_paths(checkpoint: dict, mappings: dict, archive: Path, source: Path) -> None:
    """Check recorded pool dependencies, including inactive historical music."""
    state = checkpoint['native_state']
    paths = {row['file_path'] for row in state.get('retime_media', []) if row.get('file_path')}
    paths.update(row['source_path'] for row in state['audio_sources'])
    missing = []
    for old in sorted(paths):
        target = recovery_media_target(old, mappings, archive, source)
        if not target.is_file() or target.name != Path(old).name:
            missing.append(f'{old} → {target}')
    if missing:
        raise NativeRecoveryMediaUnavailable(missing)


def prepare_native_recovery(workspace: Path, plan_path: str, approved_sha: str) -> dict:
    """Prepare exact media mappings; no Resolve call or old approval transfer."""
    from scripts.montage_history import archive_root, read_record, read_project, project_revision
    from scripts.openmontage_resolve import plan_sha256, _canonical_sha256
    path = Path(plan_path)
    if (path.name != "assembly-plan.json" or path.is_symlink() or path.parent.is_symlink()
            or path.parent.parent.resolve() != (workspace / "work").resolve()):
        raise ValueError("原生恢复必须使用新工作区的历史恢复计划")
    job = path.parent.resolve()
    plan = read_record(path, workspace)
    provenance = read_record(job / "history-recovery.json", workspace)
    if (plan_sha256(plan) != approved_sha or plan["plan_sha256"] != approved_sha
            or provenance["plan_path"] != str(path) or provenance["plan_sha256"] != approved_sha
            or provenance.get("approvals_transferred") is not False):
        raise ValueError("原生恢复计划或历史来源已改变")
    current = archive_root(workspace)
    if current is None:
        raise ValueError("当前工作区没有迁移历史")
    archive, migration = current
    if provenance["history_path"] != str(archive):
        raise ValueError("原生恢复计划不属于当前迁移归档")
    project, original, documents = read_project(archive, provenance["job_id"])
    if project_revision(original, documents) != provenance["revision"]:
        raise ValueError("历史项目在计划准备后已改变")
    source = Path(migration["source_workspace"])
    checkpoint, checkpoint_path = archived_checkpoint(archive, source, project, original, codec_workspace=workspace)
    rhythm = archived_rhythm(project, archive, original["plan_sha256"])
    style_basis = archived_style_basis(project, archive, source, checkpoint)
    ignored = {"source_path", "original_conflicts", "semantic_selection"}
    if (len(plan["shots"]) != len(original["shots"]) or
            [{k: v for k, v in shot.items() if k not in ignored} for shot in plan["shots"]] !=
            [{k: v for k, v in shot.items() if k not in ignored} for shot in original["shots"]]):
        raise ValueError("原生恢复不能替换原镜头选择、源范围或时序")
    mappings = {}
    for old, new in zip(original["shots"], plan["shots"]):
        if old["source_path"] in mappings and mappings[old["source_path"]] != new["source_path"]:
            raise ValueError("同一原素材有不同的恢复路径")
        if not Path(new["source_path"]).is_file() or Path(new["source_path"]).name != Path(old["source_path"]).name:
            raise NativeRecoveryMediaUnavailable([f'{old["source_path"]} → {new["source_path"]}'])
        mappings[old["source_path"]] = new["source_path"]
    music = None
    if any(track["items"] for track in checkpoint["native_state"]["audio"]):
        music = read_record(project / "music-current.json", archive)
        application = read_record(project / "music-apply-attempt.json", archive)
        if (music["job_id"] != project.name or music["plan_sha256"] != original["plan_sha256"]
                or music["status"] != "soundtrack_ready_for_listening"
                or application["status"] != "soundtrack_applied_pending_listening_render"
                or application["working_timeline_id"] != checkpoint["native_state"]["current"]["id"]
                or application["after_audio"] != checkpoint["native_state"]["audio"]
                or {row["source_path"] for row in checkpoint["native_state"]["audio_sources"]} != {music["soundtrack_path"]}):
            raise ValueError("历史配乐缺少与原生音轨一致的准备和接入记录")
        old_soundtrack = Path(music["soundtrack_path"])
        soundtrack = archive / old_soundtrack.relative_to(source) if old_soundtrack.is_relative_to(source) else old_soundtrack
        if not soundtrack.is_file():
            raise NativeRecoveryMediaUnavailable([f'{old_soundtrack} → {soundtrack}'])
        if (soundtrack.is_symlink() or soundtrack.stat().st_size != music["technical_probe"]["size_bytes"]):
            raise ValueError("历史配乐文件缺失或已改变")
    preflight_mappings = dict(mappings)
    if music is not None:
        preflight_mappings[music['soundtrack_path']] = str(soundtrack)
    check_recovery_media_paths(checkpoint, preflight_mappings, archive, source)
    if (job / "execution-attempt.json").exists() or (job / "resolve-receipt.json").exists():
        raise ValueError("该恢复计划已有执行记录，请检查现有结果，不重新导入")
    output = job / ("native-recovery-" + uuid.uuid4().hex)
    output.mkdir()
    if music is not None:
        copied = output / "Soundtrack.wav"
        shutil.copy2(soundtrack, copied)
        mappings[music["soundtrack_path"]] = str(copied)
        music = {**deepcopy(music), "soundtrack_path": str(copied),
            "inherited_preparation": None,
            "restored_preparation": {"history_path": str(project / "music-current.json"),
                "original_soundtrack_path": str(old_soundtrack), "new_audio_review": False}}
    result = {"format": "openmontage-native-history-recovery-1", "status": "prepared_pending_native_import",
        "job_id": job.name, "plan_path": str(path), "plan_sha256": approved_sha,
        "receipt_path": str(output / "preparation.json"), "checkpoint_path": str(checkpoint_path),
        "checkpoint_revision": _canonical_sha256(checkpoint), "history_path": str(archive),
        "source_workspace": str(source), "history_job_id": project.name,
        "history_revision": provenance["revision"], "material_paths": mappings,
        "music": music, "rhythm": rhythm, "style_comparison_basis": style_basis,
        "approvals_transferred": False, "requires_fresh_picture_review": True,
        "native_state_restored": False, "final_film": False}
    result["preparation_sha256"] = _canonical_sha256(result)
    write_json(output / "preparation.json", result)
    write_json(job / "native-recovery-current.json", result)
    return result


def archived_rhythm(project: Path, archive: Path, sha: str) -> dict:
    from scripts.montage_history import read_record
    from scripts.openmontage_rhythm import rhythm_artifacts
    for name in ("energy-rhythm.json", "beat-rhythm.json", "beat-analysis.json"):
        if (project / name).exists() or (project / name).is_symlink():
            read_record(project / name, archive)
    return rhythm_artifacts(project, sha)


def archived_style_basis(project: Path, archive: Path, source: Path, checkpoint: dict) -> dict | None:
    """Keep before/reference comparisons, never reuse old after-frame approval."""
    from scripts.montage_history import read_record
    receipt = checkpoint["resolve_receipt"]
    if not receipt.get("style_variant") or receipt.get("effects_variant"):
        return None  # Blend sampling does not share the old style-pair times.
    if "technical_color_policy" in receipt["style_variant"]:
        from scripts.openmontage_style import word_card_technical_variant
        if word_card_technical_variant(read_record(project / "assembly-plan.json", archive), receipt):
            return None  # Word-card technical color retains native grades, not invented image references.
    geometry = checkpoint["native_state"]["geometry"]
    if receipt.get("revision_parent"):
        parent = receipt["revision_parent"]
        if parent["geometry"] != geometry:
            raise ValueError("归档风格对照的画幅与最终原生状态不一致")
        rows = deepcopy(parent["comparison_frames"])
        before = {(row["cut_index"], row["record_frame"]): row for row in parent["picture_frames"]}
        for row in rows:
            row["before_path"] = before[(row["cut_index"], row["record_frame"])]["path"]
    else:
        operation = read_record(project / "style-variant-operation.json", archive)
        if (operation["styled_job_id"] != project.name or operation["plan_sha256"] != checkpoint["plan_sha256"]
                or operation["status"] != "styled_variant_pending_review" or operation["review_geometry"] != geometry):
            raise ValueError("归档风格对照缺少与原生状态一致的应用记录")
        refs = {row["cut_index"]: row for row in operation["pairs"] + operation["skipped"] if "cut_index" in row}
        rows = [{"cut_index": row["cut_index"], "record_frame": row["record_frame"], "before_path": row["path"],
            "reference_path": refs[row["cut_index"]]["reference"],
            "applied": any(grade["cut_index"] == row["cut_index"] for grade in operation["applied"]),
            "layout_applied": any(layout["cut_index"] == row["cut_index"] for layout in operation.get("applied_layouts", []))}
            for row in operation["before_frames"]]
    result = []
    for row in rows:
        kept = {key: row[key] for key in ("cut_index", "record_frame", "applied")}
        kept["layout_applied"] = row.get("layout_applied", False)
        for key in ("before_path", "reference_path"):
            path = Path(row[key])
            if path.is_relative_to(source):
                path = archive / path.relative_to(source)
            if (not path.is_absolute() or path.is_symlink() or not path.is_file()
                    or (path.is_relative_to(archive) and (not path.resolve().is_relative_to(archive.resolve())
                        or any(parent.is_symlink() for parent in path.parents if parent.is_relative_to(archive))))):
                raise ValueError("归档风格对照图片缺失或越界")
            kept[key] = str(path)
        result.append(kept)
    if not result or len({(row["cut_index"], row["record_frame"]) for row in result}) != len(result):
        raise ValueError("归档风格对照时间绑定缺失或重复")
    return {"geometry": geometry, "frames": result, "approvals_transferred": False}


def recovery_state(job: Path, approved_sha: str) -> dict:
    path = job / "native-recovery-current.json"
    if not path.exists():
        return {"native_recovery_status": None}
    value = json.loads(path.read_text(encoding="utf-8"))
    record = Path(value["receipt_path"])
    if (path.is_symlink() or record.is_symlink() or record.parent.is_symlink()
            or record.parent.parent.resolve() != job.resolve()
            or value["job_id"] != job.name or value["plan_sha256"] != approved_sha
            or json.loads(record.read_text(encoding="utf-8")) != value):
        raise ValueError("原生恢复回执不属于当前任务或已改变")
    return {"native_recovery_status": value["status"], "native_recovery_receipt_path": str(record),
        "native_recovery_preparation_sha256": value.get("preparation_sha256")}


def recovered_parameter_content(root) -> tuple:
    """Rebind version UUIDs by position while retaining the active version.

    Import/duplicate can regenerate identities and save time. Version order,
    selected-version binding, opaque grade bodies and effect values must agree.
    """
    result = deepcopy(root)
    for table in result.iter("ListMgt::LmVersionTable"):
        identities = {}
        for index, element in enumerate(table.iter()):
            if "DbId" in element.attrib:
                identity = element.attrib["DbId"]
                if identity in identities:
                    raise ValueError("原生调色版本身份重复")
                identities[identity] = "native-version-identity-" + str(index)
        for element in table.iter():
            if "DbId" in element.attrib:
                element.attrib["DbId"] = identities[element.attrib["DbId"]]
            if element.tag in {"pActive", "pRemoteTable"} and element.text:
                # UUID pointers belong to the same exported version table.
                if element.tag == "pActive" and element.text not in identities:
                    raise ValueError("原生调色活动版本绑定不完整")
                element.text = identities.get(element.text, "native-external-remote-table")
            if element.tag == "DbSavedTime":
                element.text = "native-version-save-time"
    return native_parameter_content(result)


def native_edit_settings(settings: dict) -> dict:
    """Exclude only Resolve's machine-local expanded cache destination.

    Import resolves an empty perfCacheClipsLocation to this Mac's default. It
    does not alter grading, delivery, FPS or geometry. Keep every other setting
    exact and retain both full snapshots in the recovery operation.
    """
    return {key: value for key, value in settings.items() if key != "perfCacheClipsLocation"}


def _decoded_recovery_roots(workspace: Path, before, after):
    """Decode copies only; preserve all opaque tools and unknown fields."""
    import re
    roots = [deepcopy(before), deepcopy(after)]
    bodies = [element for root in roots for version in root.iter("ListMgt::LmVersion")
              for element in version.findall("Body")
              if element.text and re.fullmatch(r"(?:80|81)(?:[a-fA-F0-9]{2})+", element.text)]
    if not bodies:
        return roots
    config = json.loads((workspace / ".claude/montage-mcp.json").read_text(encoding="utf-8"))["mcpServers"]["davinci-resolve-advanced"]
    process = subprocess.run([config["command"], str(Path(__file__).with_name("native_grade_body.mjs")), str(workspace)],
        input=json.dumps([element.text for element in bodies]), text=True, encoding="utf-8", capture_output=True, timeout=30)
    if process.returncode:
        raise ValueError("原生调色 Body 完整解析失败：" + process.stderr.strip())
    values = json.loads(process.stdout)
    if len(values) != len(bodies):
        raise ValueError("原生调色 Body 解析覆盖不完整")
    for element, value in zip(bodies, values):
        element.text = json.dumps(value, separators=(",", ":"))
    return roots


def compare_recovered_parameters(workspace: Path, before, after) -> bool:
    """Compare native parameters, including lossless grade Body wire content.

    IDs/save times are local identities. The Node adapter recognizes only the
    complete observed empty-grade scaffold; unknown tools remain opaque bytes.
    This is not a pixel-equivalence or a picture approval check.
    """
    if recovered_parameter_content(before) == recovered_parameter_content(after):
        return True
    roots = _decoded_recovery_roots(workspace, before, after)
    return recovered_parameter_content(roots[0]) == recovered_parameter_content(roots[1])


def imported_history_parameter_roots(workspace: Path, before, after):
    """Normalize only observed import metadata, keeping full parameter content.

    This separate directional boundary is for a verified full native import.
    Generic grade/effect comparisons must not accept a changed gallery flag.
    """
    import re
    roots = _decoded_recovery_roots(workspace, before, after)
    raw_versions = [list(root.iter("ListMgt::LmVersion")) for root in (before, after)]
    decoded_versions = [list(root.iter("ListMgt::LmVersion")) for root in roots]
    pairs, targets = [], []
    for index in range(min(map(len, raw_versions))):
        bodies = [version[index].find("Body") for version in raw_versions]
        if all(body is not None and body.text and re.fullmatch(r"(?:80|81)(?:[a-fA-F0-9]{2})+", body.text)
               for body in bodies):
            pairs.append([body.text for body in bodies])
            targets.append([version[index].find("Body") for version in decoded_versions])
    fields = [table.find("FieldsBlob") for root in roots for table in root.iter("ListMgt::LmVersionTable")
              if table.find("FieldsBlob") is not None and table.findtext("FieldsBlob")]
    if not pairs and not fields:
        return roots
    config = json.loads((workspace / ".claude/montage-mcp.json").read_text(encoding="utf-8"))["mcpServers"]["davinci-resolve-advanced"]
    process = subprocess.run([config["command"], str(Path(__file__).with_name("native_grade_body.mjs")), str(workspace)],
        input=json.dumps({"operation": "imported_history_parameters", "pairs": pairs,
                          "fields": [element.text for element in fields]}),
        text=True, encoding="utf-8", capture_output=True, timeout=30)
    if process.returncode:
        raise ValueError("导入原生版本元数据完整解析失败：" + process.stderr.strip())
    values = json.loads(process.stdout)
    for elements, pair in zip(targets, values["pairs"], strict=True):
        for element, value in zip(elements, pair, strict=True):
            element.text = json.dumps(value, separators=(",", ":"))
    for element, value in zip(fields, values["fields"], strict=True):
        element.text = json.dumps(value, separators=(",", ":"))
    return roots


def compare_imported_history_parameters(workspace: Path, before, after) -> bool:
    roots = imported_history_parameter_roots(workspace, before, after)
    return recovered_parameter_content(roots[0]) == recovered_parameter_content(roots[1])


def recovered_parameter_report(workspace: Path, before, after, *, native_import: bool = False) -> dict:
    """Explain a strict failure without weakening it or dumping tool bytes.

    Version numbers are positions in the complete exported version inventory,
    not clip numbers. Inactive versions are compared too; pixels from the
    selected version cannot certify them.
    """
    roots = ([deepcopy(before), deepcopy(after)]
             if recovered_parameter_content(before) == recovered_parameter_content(after)
             else _decoded_recovery_roots(workspace, before, after))
    if native_import:
        roots = imported_history_parameter_roots(workspace, before, after)
    versions = [list(root.iter("ListMgt::LmVersion")) for root in roots]
    changed = []
    for index in range(max(map(len, versions))):
        old = versions[0][index] if index < len(versions[0]) else None
        new = versions[1][index] if index < len(versions[1]) else None
        if (old is None or new is None
                or [node.text for node in old.findall("Body")] != [node.text for node in new.findall("Body")]
                or old.findtext("Name") != new.findtext("Name")):
            changed.append({"version_number": index + 1,
                "before_name": old.findtext("Name") if old is not None else None,
                "after_name": new.findtext("Name") if new is not None else None,
                "kind": "missing_version" if old is None or new is None else "name_or_body_changed"})
    matches = recovered_parameter_content(roots[0]) == recovered_parameter_content(roots[1])
    for root in roots:
        for version in root.iter("ListMgt::LmVersion"):
            for body in version.findall("Body"):
                body.text = "grade-body-compared-separately"
    return {"format": "openmontage-native-parameter-comparison-1", "matches": matches,
        "before_version_count": len(versions[0]), "after_version_count": len(versions[1]),
        "changed_versions": changed,
        "non_body_parameters_match": recovered_parameter_content(roots[0]) == recovered_parameter_content(roots[1]),
        "unknown_fields_ignored": False, "picture_approval": False}


def verify_recovery_parameter_readback(workspace: Path, job: Path, operation: dict, before, after,
                                      *, native_import: bool = False) -> None:
    """Keep an actionable strict failure in this recovery attempt.

    The execution coordinator persists operation on failure. This helper never
    imports, repairs a grade, creates a canonical receipt or authorizes replay.
    """
    comparator = compare_imported_history_parameters if native_import else compare_recovered_parameters
    if comparator(workspace, before, after):
        return
    report = recovered_parameter_report(workspace, before, after, native_import=native_import)
    report_path = job / "native-parameter-comparison.json"
    write_json(report_path, report)
    operation["parameter_comparison_path"] = str(report_path)
    names = [row["before_name"] or row["after_name"] or "未命名版本" for row in report["changed_versions"]]
    detail = "、".join(names[:3]) if names else "活动版本、效果或其他原生参数"
    raise ValueError("恢复后的原生调色或效果参数不同，未发布任务；不一致项：" + detail
        + "。请查看 native-parameter-comparison.json；已导入项目保留，不再次导入。")


def recovered_speed_basis(checkpoint: dict, mappings: dict, media: list[dict], workspace: Path,
                          job: Path, operation: dict, items: list[dict]) -> dict:
    """Rebind paths/media and copied live IDs; keep authoring coordinates intact."""
    from scripts.openmontage_retime import _rate
    from scripts.openmontage_revision import rebound_retime
    old = checkpoint["resolve_receipt"]
    variant = rebound_retime(old["retime_variant"], old["timeline_items"], items,
        {**operation, "parent_job_id": operation["history_job_id"]})
    old_media = {row["id"]: row for row in checkpoint["native_state"]["retime_media"]}
    if len({row["id"] for row in media}) != len(media):
        raise ValueError("恢复的素材池身份重复")
    identities = {}
    for candidate, shot in zip(variant["basis_candidates"], variant["basis_receipt"]["shots"], strict=True):
        source = old_media[candidate["media_pool_item_id"]]
        target = mappings[shot["source_path"]]
        matches = [row for row in media if row.get("file_path") == target]
        if (source["file_path"] != shot["source_path"] or len(matches) != 1
                or _rate(matches[0]["fps"]) != _rate(source["fps"])
                or int(matches[0]["frames"]) != int(source["frames"])):
            raise ValueError("恢复的变速素材路径、帧率、长度或唯一身份不一致")
        identities[source["id"]] = matches[0]["id"]
        candidate["media_pool_item_id"] = matches[0]["id"]
        shot["source_path"] = target
    for clip in variant["exported_sequence"]["clips"]:
        clip["source_path"] = mappings[clip["source_path"]]
    for curve in variant["curves"]:
        curve["source_path"] = mappings[curve["source_path"]]
        curve["media_pool_item_id"] = identities[curve["media_pool_item_id"]]
    for candidate in variant["review_candidates"]:
        candidate["media_pool_item_id"] = identities[candidate["media_pool_item_id"]]
    variant.update(workspace_root=str(workspace), operation_receipt_path=str(job / "retime-job-operation.json"),
        native_execution_receipt_path=operation["receipt_path"],
        binding_method="verified_full_native_history_recovery")
    return variant


async def bind_recovered_speed(call, workspace: Path, job: Path, checkpoint: dict,
                               checkpoint_path: Path, receipt: dict, mappings: dict,
                               operation: dict) -> None:
    """Establish a full native baseline before ordinary preview inspects speed."""
    from scripts.openmontage_retime_job import read_video_probes, review_candidates
    from scripts.openmontage_retime_effects import joint_review_candidates
    from scripts.openmontage_retime_native import verify_retimed_sequence
    from scripts.openmontage_style import read_pipeline
    media = (await call("media_pool", "phase18a_inventory_snapshot"))["clips"]
    variant = recovered_speed_basis(checkpoint, mappings, media, workspace, job, operation, receipt["timeline_items"])
    current = await call("timeline", "get_current")
    if current["id"] != receipt["working_timeline"]["id"]:
        raise ValueError("恢复变速绑定时工作副本改变")
    effects = receipt.get("effects_variant")
    probes, geometry = await read_video_probes(call, allow_transitions=bool(effects))
    if geometry != checkpoint["native_state"]["geometry"]:
        raise ValueError("恢复后的变速画幅或变换与快照不一致")
    output = Path(receipt["project_export"])
    response = await call("project_manager", "export_project", {
        "name": receipt["project"]["name"], "path": str(output), "with_stills_and_luts": True})
    if response.get("success") is not True or not output.is_file():
        raise ValueError("恢复变速项目的原生读回导出失败")
    verified = verify_retimed_sequence(workspace, output, current, probes, variant["basis_receipt"],
        variant["basis_candidates"], variant["exported_sequence"], variant["curves"], media,
        **({"effects": effects["effects"]} if effects else {}))
    if [row["item"] for row in verified["clips"]] != receipt["timeline_items"]:
        raise ValueError("恢复的变速镜头身份与新副本不一致")
    candidates = (joint_review_candidates(verified, variant["basis_candidates"], variant["curves"], effects["effects"], media)
        if effects else review_candidates(verified, variant["basis_candidates"], variant["curves"]))
    if candidates != variant["review_candidates"]:
        raise ValueError("恢复的变速源范围或画面检查时序与历史不同")
    if (await read_pipeline(call) != variant["pipeline"]
            or [row["item"] for row in await read_grades(call, candidates)] != variant["grade_readback"]):
        raise ValueError("恢复的变速色彩管线或调色版本不同")
    before = _parse_sequence(_archive(checkpoint_path.with_name("NativeProject.drp"))[checkpoint["sequence"]["entry"]])
    after = _parse_sequence(_archive(output)[verified["entry"]])
    verify_recovery_parameter_readback(workspace, job, operation, before, after, native_import=True)
    variant.update(native_readback_path=str(output), native_readback_entry=verified["entry"], geometry=geometry)
    receipt["retime_variant"] = variant
    operation["speed_structure"] = verified


async def verify_recovered_audio(call, checkpoint: dict, mappings: dict) -> None:
    """Match the complete old audio topology and raw source trims, not IDs."""
    from scripts.openmontage_revision import audio_picture
    tracks = await audio_tracks(call)
    if audio_picture(tracks) != audio_picture(checkpoint["native_state"]["audio"]):
        raise ValueError("恢复后的音轨数量、布局或参数与快照不同")
    bindings = await read_audio_bindings(call, tracks)
    actual = []
    for row in bindings:
        properties = (await call("media_pool_item", "get_clip_property", {
            "clip_id": row["media_pool_item_id"]}))["properties"]
        actual.append({**{key: value for key, value in row.items() if key != "media_pool_item_id"},
            "source_path": properties["File Path"]})
    expected = [{**{key: value for key, value in row.items() if key not in {"media_pool_item_id", "source_path"}},
        "source_path": mappings[row["source_path"]]} for row in checkpoint["native_state"]["audio_sources"]]
    if actual != expected:
        raise ValueError("恢复后的音轨素材或源范围与快照不同")


async def bind_recovery_duplicate(call, before: list[dict], after: list[dict], original: dict,
                                   response: dict, name: str) -> tuple[dict, dict | None]:
    """Allow only the explicit duplicate and a proven vendor archive side effect."""
    old = {row["id"]: row["name"] for row in before}
    actual = {row["id"]: row["name"] for row in after}
    fresh = [row for row in after if row["id"] not in old]
    matches = [row for row in fresh if row["name"] == name]
    if (response.get("success") is not True or response.get("name") != name
            or len(old) != len(before) or len(actual) != len(after) or len(matches) != 1
            or {identity: actual.get(identity) for identity in old} != old):
        raise ValueError("未确认唯一的原生工作副本，不重复创建")
    extra = [row for row in fresh if row["id"] != matches[0]["id"]]
    archive = None
    if extra:
        versioning = response.get("_versioning", {})
        if len(extra) != 1 or versioning.get("archived") is not True:
            raise ValueError("恢复副本出现未绑定的额外时间线")
        history = await call("timeline_versioning", "list_versions", {"timeline_name": original["name"]})
        rows = [row for row in history.get("versions", [])
            if row["timeline_name"] == original["name"]
            and row["version"] == versioning.get("archived_version")
            and row["analysis_run_id"] == versioning.get("analysis_run_id")
            and row["archived_timeline_name"] == extra[0]["name"]]
        if history.get("success") is not True or len(rows) != 1:
            raise ValueError("恢复副本的自动归档缺少本次操作的版本读回")
        archive = {"timeline": extra[0], "version": rows[0], "response": versioning}
    return matches[0], archive


async def execute_native_recovery(call, workspace: Path, plan_path: str, approved_sha: str,
                                  prepared_path: str, preparation_sha: str) -> dict:
    """Import once into a new project and recover an independent native copy."""
    from scripts.montage_history import archive_root, read_record, read_project, project_revision
    from scripts.openmontage_resolve import plan_sha256, _canonical_sha256
    from scripts.openmontage_revision import rebound_style, rebound_effects
    path = Path(plan_path)
    job = path.parent.resolve()
    if (path.name != "assembly-plan.json" or path.is_symlink() or path.parent.is_symlink()
            or job.parent != (workspace / "work").resolve()):
        raise ValueError("原生恢复必须使用生成的历史恢复任务")
    plan = read_record(path, workspace)
    prepared_file = Path(prepared_path)
    prepared = read_record(prepared_file, workspace)
    recovery_state(job, approved_sha)
    if (prepared_file.name != "preparation.json" or prepared_file.parent.parent.resolve() != job
            or prepared["status"] != "prepared_pending_native_import"
            or prepared["job_id"] != job.name or prepared["plan_path"] != str(path)
            or prepared["plan_sha256"] != approved_sha or plan_sha256(plan) != approved_sha
            or prepared["preparation_sha256"] != preparation_sha
            or _canonical_sha256({k: v for k, v in prepared.items() if k != "preparation_sha256"}) != preparation_sha
            or json.loads((job / "native-recovery-current.json").read_text(encoding="utf-8")) != prepared):
        raise ValueError("原生恢复准备在确认后改变，请重新读取")
    archive, migration = archive_root(workspace) or (None, None)
    if archive is None or prepared["history_path"] != str(archive):
        raise ValueError("原生恢复不属于当前迁移历史")
    original_job, original_plan, documents = read_project(archive, prepared["history_job_id"])
    if project_revision(original_plan, documents) != prepared["history_revision"]:
        raise ValueError("历史项目在原生恢复准备后改变")
    checkpoint, checkpoint_path = archived_checkpoint(archive, Path(migration["source_workspace"]), original_job,
        original_plan, codec_workspace=workspace)
    if _canonical_sha256(checkpoint) != prepared["checkpoint_revision"] or str(checkpoint_path) != prepared["checkpoint_path"]:
        raise ValueError("历史原生快照在确认后改变")
    if (archived_rhythm(original_job, archive, original_plan["plan_sha256"]) != prepared["rhythm"]
            or archived_style_basis(original_job, archive, Path(migration["source_workspace"]), checkpoint) != prepared["style_comparison_basis"]):
        raise ValueError("历史节奏或风格对照在准备后改变")
    # Use the unchanged current-index assembly validator before any native write.
    from scripts.openmontage_resolve import build_assembly_plan
    from scripts.semantic_acceptance import load_semantic_policy
    packet = tuple(read_record(job / name, workspace) for name in (
        "asset_manifest.json", "edit_decisions.json", "checkpoints/assets.json", "checkpoints/edit.json"))
    if build_assembly_plan(*packet, workspace / "semantic_databases/native-video-retrieval-v2-active.json",
            semantic_policy=load_semantic_policy(workspace), reference_binding=plan.get("reference_style_binding"),
            **({"local_pointer_path": workspace / "semantic_databases/local-semantic-active.json"}
               if plan.get("source_index_kind") == "local_verified" else {})) != plan:
        raise ValueError("当前索引或计划绑定已改变，未导入原生项目")
    for old, new in prepared["material_paths"].items():
        if not Path(new).is_file() or Path(new).name != Path(old).name:
            raise NativeRecoveryMediaUnavailable([f'{old} → {new}'])
    check_recovery_media_paths(checkpoint, prepared['material_paths'], archive, Path(prepared['source_workspace']))
    await call("resolve_control", "launch")
    lifecycle = await call("project_manager", "probe_project_lifecycle")
    previous = await call("project_manager", "get_current") if lifecycle["current_project"] is not None else None
    if previous is not None and (await call("render", "is_rendering"))["rendering"]:
        raise ValueError("Resolve 正在渲染，未导入项目")
    name = "_mcp_OpenMontage_Recovered_" + job.name[-16:]
    if name in lifecycle["projects"]:
        raise ValueError("此恢复项目已存在，请检查，不再次导入")
    if (job / "resolve-receipt.json").exists() or (job / "execution-attempt.json").exists():
        raise ValueError("该任务已有执行或不确定结果，不再次导入")
    operation = {**deepcopy(prepared), "receipt_path": str(prepared_file.parent / "execution.json"),
        "status": "execution_started", "previous_project": previous, "imported_project_name": name}
    with (job / "execution-attempt.json").open("x", encoding="utf-8") as stream:
        json.dump(operation, stream)
    def save():
        write_json(Path(operation["receipt_path"]), operation)
        write_json(job / "native-recovery-current.json", operation)
        write_json(job / "execution-attempt.json", operation)
    save()
    try:
        if previous is not None:
            if (await call("project_manager", "save"))["success"] is not True:
                raise ValueError("当前项目保存失败，未导入")
            if await call("project_manager", "get_current") != previous:
                raise ValueError("保存期间当前项目改变，未导入")
        response = await call("project_manager", "import_project", {
            "path": str(checkpoint_path.with_name("NativeProject.drp")), "name": name})
        operation["import_response"] = response
        save()
        names = (await call("project_manager", "list"))["projects"]
        if response.get("success") is not True or names.count(name) != 1 or sorted(n for n in names if n != name) != sorted(lifecycle["projects"]):
            raise ValueError("未确认唯一的新原生项目；保留结果，不重试导入")
        if (await call("project_manager", "load", {"name": name}))["success"] is not True:
            raise ValueError("新原生项目打开失败，请检查已有项目")
        project = await call("project_manager", "get_current")
        if project["name"] != name or project["id"] == checkpoint["resolve_receipt"]["project"]["id"]:
            raise ValueError("恢复项目不是独立的新项目")
        operation["imported_project"] = project
        save()
        timelines = (await call("timeline", "list"))["timelines"]
        operation["imported_timelines_before_duplicate"] = timelines
        save()
        originals = [row for row in timelines if row["name"] == checkpoint["resolve_receipt"]["working_timeline"]["name"]]
        if len(originals) != 1:
            raise ValueError("导入的原工作时间线不唯一，未创建副本")
        original = originals[0]
        await call("timeline", "set_current", {"index": original["index"]})
        if (await call("timeline", "get_current"))["id"] != original["id"]:
            raise ValueError("导入的原工作时间线选择失败")
        duplicate_name = "OpenMontage Recovered " + job.name[-12:]
        response = await call("timeline", "duplicate", {"name": duplicate_name})
        operation["duplicate_response"] = response
        save()
        after = (await call("timeline", "list"))["timelines"]
        operation["imported_timelines_after_duplicate"] = after
        save()
        duplicate, archive_binding = await bind_recovery_duplicate(call, timelines, after, original, response, duplicate_name)
        operation["duplicate_archive_binding"] = archive_binding
        operation["working_timeline"] = duplicate
        save()
        await call("timeline", "set_current", {"index": duplicate["index"]})
        if (await call("timeline", "get_current"))["id"] != duplicate["id"]:
            raise ValueError("恢复工作副本选择失败")
        pool = (await call("media_pool", "phase18a_inventory_snapshot"))["clips"]
        mappings = dict(prepared["material_paths"])
        source = Path(prepared["source_workspace"])
        for media in pool:
            old = media.get("file_path")
            if not old:
                continue
            target = recovery_media_target(old, mappings, archive, source)
            if not target.is_file() or target.name != Path(old).name:
                raise ValueError("导入项目的素材缺失，保留项目供明确重新定位：" + old)
            if str(target) != old:
                response = await call("media_pool", "safe_relink", {"clip_ids": [media["id"]], "folder_path": str(target.parent)})
                operation.setdefault("relinks", []).append({"id": media["id"], "from": old, "to": str(target), "response": response})
                save()
                if response.get("success") is not True or response.get("missing") or response.get("count") != 1:
                    raise ValueError("素材重新定位未确认，不重复调用")
                actual = (await call("media_pool_item", "get_clip_property", {"clip_id": media["id"]}))["properties"]
                if actual["File Path"] != str(target):
                    raise ValueError("素材重新定位路径读回不一致")
        raw = (await call("timeline", "get_items", {"track_type": "video", "index": 1}))["items"]
        old_receipt = checkpoint["resolve_receipt"]
        indices = [row["item_index"] for row in checkpoint["native_state"]["candidates"]]
        items = [raw[index] for index in indices]
        receipt = deepcopy(old_receipt)
        for key in ("picture_check_receipt", "picture_preview", "revision_parent"):
            receipt.pop(key, None)
        receipt.update(project=project, source_timeline=original, working_timeline=duplicate,
            timeline_items=items, shots=deepcopy(plan["shots"]), openmontage_plan_sha256=approved_sha,
            edit_decisions_sha256=plan["edit_decisions_sha256"], previous_project=previous,
            project_export=str(job / "RecoveredNative.drp"),
            native_recovery={"operation_receipt_path": operation["receipt_path"], "approvals_transferred": False})
        receipt["native_recovery"]["style_comparison_basis"] = prepared["style_comparison_basis"]
        receipt.update(editing_authorized=False, human_confirmation_required=True,
            semantic_confirmation_required=plan.get("semantic_confirmation_required", True))
        if old_receipt.get("style_variant"):
            receipt["style_variant"] = rebound_style(old_receipt["style_variant"], old_receipt["timeline_items"], items)
        if old_receipt.get("effects_variant"):
            receipt["effects_variant"] = rebound_effects(old_receipt["effects_variant"], old_receipt["timeline_items"], items, raw,
                {**operation, "parent_job_id": prepared["history_job_id"]})
            media = (await call("media_pool", "phase18a_inventory_snapshot"))["clips"]
            by_path = {row["file_path"]: row["id"] for row in media if row["file_path"]}
            for candidate, shot in zip(receipt["effects_variant"]["candidates"], plan["shots"]):
                candidate["media_pool_item_id"] = by_path[shot["source_path"]]
            for effect in receipt["effects_variant"]["effects"]:
                for side in ("left", "right"):
                    effect[side]["source_path"] = mappings[effect[side]["source_path"]]
        if old_receipt.get("retime_variant"):
            await bind_recovered_speed(call, workspace, job, checkpoint, checkpoint_path, receipt, mappings, operation)
        current, candidates, geometry = await inspect_live(call, receipt)
        if geometry != checkpoint["native_state"]["geometry"]:
            raise ValueError("恢复后的画幅或变换与快照不一致")
        settings = (await call("project_manager", "project_settings_snapshot"))["settings"]
        timeline_settings = (await call("timeline", "get_setting"))["settings"]
        operation["restored_settings"] = {"project": settings, "timeline": timeline_settings,
            "cache_location_scope": "machine_local_storage_not_picture_or_color"}
        save()
        if native_edit_settings(settings) != native_edit_settings(checkpoint["native_state"]["project_settings"]):
            raise ValueError("恢复后的项目设置与快照不一致")
        if native_edit_settings(timeline_settings) != native_edit_settings(checkpoint["native_state"]["timeline_settings"]):
            raise ValueError("恢复后的时间线设置与快照不一致")
        after_export = Path(receipt["project_export"])
        if (await call("project_manager", "export_project", {"name": name, "path": str(after_export), "with_stills_and_luts": True}))["success"] is not True:
            raise ValueError("恢复原生项目读回导出失败")
        fresh_state = await read_native_state(call, receipt)
        bound = bind_native_sequence(after_export, receipt, fresh_state)
        old_root = _parse_sequence(_archive(checkpoint_path.with_name("NativeProject.drp"))[checkpoint["sequence"]["entry"]])
        new_root = _parse_sequence(_archive(after_export)[bound["entry"]])
        verify_recovery_parameter_readback(workspace, job, operation, old_root, new_root, native_import=True)
        await verify_recovered_audio(call, checkpoint, mappings)
        if prepared["music"] is not None:
            await publish_recovered_music(call, job, receipt, approved_sha, prepared["music"])
        elif any(track["items"] for track in fresh_state["audio"]):
            raise ValueError("恢复后出现未绑定的音轨")
        if (await call("project_manager", "save"))["success"] is not True:
            raise ValueError("恢复项目保存失败")
        operation.update(status="assembled_pending_audio_render", native_state_restored=True,
            original_project_preserved=True, picture_approval_inherited=False)
        save()
        for artifact_name, value in prepared["rhythm"].items():
            value = deepcopy(value)
            if artifact_name != "beat-analysis.json":
                value.update(job_id=job.name, plan_sha256=approved_sha, variant_parent_job_id=prepared["history_job_id"],
                    status="restored_pending_fresh_check", audio_review="audio_not_reviewed", final_film=False)
            write_json(job / artifact_name, value)
        if receipt.get("effects_variant"):
            write_json(job / "effects-job-operation.json", {**operation,
                "status": "effects_variant_pending_review", "canonical_job_created": True,
                "effects_job_id": job.name, "effects_plan_path": str(path)})
        if receipt.get("retime_variant"):
            from scripts.openmontage_retime_effects import joint_speed_publication
            write_json(job / "retime-job-operation.json", joint_speed_publication(
                original_job, job, approved_sha, receipt["retime_variant"], True))
        write_json(job / "resolve-receipt.json", receipt)
        return {"job_id": job.name, "plan_path": str(path), "plan_sha256": approved_sha,
            "status": operation["status"], "project": project, "working_timeline": duplicate,
            "requires_fresh_picture_review": True, "final_film": False}
    except BaseException as error:
        operation.update(status="execution_failed_requires_inspection", error=str(error), failure_message=str(error))
        save()
        raise


async def publish_recovered_music(call, job: Path, receipt: dict, approved_sha: str, original: dict) -> None:
    """Reuse prepared PCM; prove the restored native audio, never append it again."""
    from scripts.openmontage_preview import final_audio_binding
    tracks = await audio_tracks(call)
    bindings = await read_audio_bindings(call, tracks)
    if len(bindings) != 1:
        raise ValueError("恢复的配乐应只有一个已验证的音轨素材")
    binding = bindings[0]
    index = binding["track_index"]
    item = tracks[index - 1]["items"][binding["item_index"]]
    output = Path(original["soundtrack_path"]).parent
    prepared = {**deepcopy(original), "job_id": job.name, "plan_sha256": approved_sha,
        "receipt_path": str(output / "music-preparation.json"), "audio_review": "audio_not_reviewed", "final_film": False}
    write_json(output / "music-preparation.json", prepared)
    write_json(job / "music-current.json", prepared)
    operation = {"job_id": job.name, "plan_sha256": approved_sha, "status": "soundtrack_applied_pending_listening_render",
        "receipt_path": str(output / "music-application.json"), "music_receipt_path": prepared["receipt_path"],
        "working_timeline_id": receipt["working_timeline"]["id"], "track_index": index,
        "timeline_item": item, "media_pool_item_id": binding["media_pool_item_id"], "after_audio": tracks,
        "native_audio_readback": {"id": item["id"], "source_start": binding["source_start"], "source_end_native": binding["source_end"]},
        "binding_method": "verified_native_history_import_no_audio_append", "audio_review": "audio_not_reviewed", "final_film": False}
    write_json(output / "music-application.json", operation)
    write_json(job / "music-apply-attempt.json", operation)
    await final_audio_binding(call, job, receipt, approved_sha, "prepared_music", await call("timeline", "get_current"))


async def run_native_recovery(workspace: Path, plan_path: str, approved_sha: str,
                              prepared_path: str, preparation_sha: str) -> dict:
    from scripts.resolve_task_backend import require_legacy
    require_legacy(workspace, plan_path, approved_sha)
    from mcp import ClientSession
    from mcp.client.stdio import stdio_client
    from scripts.direct_v2_resolve import _server_from_config, _tool_json
    async with stdio_client(_server_from_config(workspace / ".claude/montage-mcp.json")) as (read, write):
        async with ClientSession(read, write) as client:
            await client.initialize()
            async def call(tool, action, params=None):
                return _tool_json(await client.call_tool(tool, {"action": action, "params": params or {}}))
            return await execute_native_recovery(call, workspace, plan_path, approved_sha, prepared_path, preparation_sha)
