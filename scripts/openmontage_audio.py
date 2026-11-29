"""Local soundtrack preparation through the separate OpenMontage engine.

Only fixed upstream energy, mixer and read-only music-library tools are callable.
Prepared soundtracks can be imported once into the verified Resolve duplicate. No downloads, source writes,
unapproved reference audio, or inferred listening approval.
"""
from __future__ import annotations

from fractions import Fraction
import copy
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import uuid

from mcp import ClientSession
from mcp.client.stdio import stdio_client

from scripts.candidate_geometry_plan import write_json
from scripts.direct_v2_resolve import _server_from_config, _tool_json
from scripts.openmontage_preview import checked_picture, inspect_live, load_job
from scripts.openmontage_project import engine_root

OPTIONS = {"start_mode", "offset_seconds", "loop", "fade_in_seconds", "fade_out_seconds", "target_lufs"}
AUDIO_SUFFIXES = {".wav", ".mp3", ".m4a", ".aac", ".flac", ".aif", ".aiff", ".ogg"}


def run_command(argv: list[str], *, timeout: int = 180) -> subprocess.CompletedProcess:
    result = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", timeout=timeout)
    if result.returncode:
        raise ValueError("local audio operation failed: " + result.stderr[-3000:])
    return result


def soundtrack_digest(path: Path) -> str:
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def audio_probe(path: Path, *, allow_video: bool = False) -> dict:
    raw = json.loads(run_command(["ffprobe", "-v", "error", "-show_streams", "-show_format",
        "-of", "json", str(path)], timeout=30).stdout)
    streams = raw["streams"]
    audio = [row for row in streams if row["codec_type"] == "audio"]
    duration = float(raw["format"]["duration"])
    if (len(audio) != 1 or (not allow_video and any(row["codec_type"] == "video" and not row.get("disposition", {}).get("attached_pic") for row in streams))
            or not math.isfinite(duration) or duration <= 0):
        raise ValueError("reference video must contain one audio stream and a positive duration" if allow_video
            else "select a local music file with one audio stream and no video")
    return {"duration_seconds": duration, "sample_rate": int(audio[0]["sample_rate"]),
        "channels": audio[0]["channels"], "codec": audio[0]["codec_name"], "size_bytes": path.stat().st_size}


def prepare_reference_music(workspace: Path, plan_path: str, approved_sha: str, rights_confirmed: bool, options: dict, *, remove_vocals: bool = False) -> dict:
    if rights_confirmed is not True:
        raise ValueError("confirm permission to use the reference audio before preparation")
    from scripts.openmontage_style import reference_inputs
    _, plan, _ = load_job(workspace, plan_path, approved_sha)
    mechanical, _ = reference_inputs(workspace, plan)
    source = mechanical["reference_file"]["absolute_path"]
    return prepare_music(workspace, plan_path, approved_sha, source, options, reference_audio=True, remove_vocals=remove_vocals)


def upstream_audio(workspace: Path, tool: str, inputs: dict) -> dict:
    modules = {"library": ("tools.audio.music_library", "MusicLibrary"),
               "energy": ("tools.analysis.audio_energy", "AudioEnergy"),
               "mix": ("tools.audio.audio_mixer", "AudioMixer")}
    module, name = modules[tool]
    root = engine_root(workspace)
    if root is None:
        raise ValueError("local OpenMontage engine is required for music")
    script = ("import importlib,json,sys; sys.path.insert(0,sys.argv[1]); "
        "tool=getattr(importlib.import_module(sys.argv[2]),sys.argv[3])(); "
        "r=tool.execute(json.load(sys.stdin)); "
        "print(json.dumps({'success':r.success,'data':r.data,'error':r.error}))")
    result = subprocess.run([str(root / ".venv/bin/python"), "-c", script, str(root), module, name],
        input=json.dumps(inputs), cwd=root, capture_output=True, text=True, encoding="utf-8", timeout=240,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    if result.returncode:
        raise ValueError("OpenMontage audio worker failed: " + result.stderr[-3000:])
    value = json.loads(result.stdout)
    if value["success"] is not True:
        raise ValueError("OpenMontage audio tool failed: " + str(value["error"]))
    return value["data"]


def music_metadata(workspace: Path, source: Path) -> dict:
    """Registered descriptions/rights are source data, not listening evidence."""
    library = (workspace / "music_library").resolve()
    if not source.resolve().is_relative_to(library):
        return {}
    catalog = library / "catalog.json"
    if not catalog.is_file():
        return {}
    row = json.loads(catalog.read_text(encoding="utf-8")).get(source.resolve().relative_to(library).as_posix(), {})
    fields = {"title", "artist", "description", "source_url", "license_url", "credit", "modifications"}
    if not isinstance(row, dict) or any(key in row and not isinstance(row[key], str) for key in fields):
        raise ValueError("music catalog metadata must contain text fields")
    return {key: row[key] for key in fields if key in row}


def list_music_library(workspace: Path) -> dict:
    library = (workspace / "music_library").resolve()
    if not library.is_relative_to(workspace.resolve()):
        raise ValueError("music library must stay in the selected workspace")
    result = upstream_audio(workspace, "library", {"library_dir": str(library)})
    tracks = []
    for row in result["tracks"]:
        path = Path(row["path"])
        if path.suffix.lower() in AUDIO_SUFFIXES and path.resolve().is_relative_to(library):
            tracks.append({**row, "metadata": music_metadata(workspace, path)})
    durations = [row["duration_seconds"] for row in tracks if row["duration_seconds"] is not None]
    return {**result, "tracks": tracks, "track_count": len(tracks),
        "total_duration_seconds": round(sum(durations), 2) if durations else None,
        "audio_review": "audio_not_reviewed", "rights_basis": "registered_metadata_not_independent_license_check"}


def write_music_credits(output: Path, music: dict) -> Path:
    metadata = music.get("source_metadata", {})
    options = music.get("options", {})
    lines = ["# Music credits", "", metadata.get("credit", "No attribution registered. Confirm music rights before publication."), ""]
    for key in ("source_url", "license_url", "modifications"):
        if metadata.get(key):
            lines.append(f"{key}: {metadata[key]}")
    lines += ["", f"Local source: {music.get('source_path', 'not recorded')}",
        f"Source kind: {music.get('source_kind', 'local_music')}; rights basis: {music.get('rights_basis', 'not recorded')}.",
        f"Excerpt starts at {music.get('offset_seconds', 'not recorded')} seconds; duration {music.get('duration_seconds', 'not recorded')} seconds.",
        f"Fades: {options.get('fade_in_seconds', 'not recorded')} / {options.get('fade_out_seconds', 'not recorded')} seconds; target {options.get('target_lufs', 'not recorded')} LUFS.",
        "This is a trimmed/processed derivative. Include required credits and license links in the publication description.",
        "Registered metadata does not establish listening or final-film approval."]
    if music.get("reference_audio_treatment") == "reduce_vocals":
        lines.append("Local Demucs accompaniment candidate (drums + bass + other). Speech/ambience may remain; separation is not listening or publication approval.")
        lines.append("Separation receipt: " + music["separation"]["receipt_path"])
    elif music.get("source_kind") == "reference_audio":
        lines.append("Reference audio retains the original mixed sound, including possible speech/ambience. No music stem separation was performed.")
    path = output / "CREDITS.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _loudness_analysis(path: Path, target_lufs: float) -> dict:
    result = run_command(["ffmpeg", "-hide_banner", "-i", str(path), "-vn", "-af",
        f"loudnorm=I={target_lufs}:LRA=11:TP=-1.5:print_format=json", "-f", "null", "-"])
    # FFmpeg may append its final progress/summary after the JSON block.
    raw, _ = json.JSONDecoder().raw_decode(result.stderr[result.stderr.rfind("{"):])
    return raw


def measure_loudness(path: Path, target_lufs: float) -> dict:
    raw = _loudness_analysis(path, target_lufs)
    values = {"integrated_lufs": float(raw["input_i"]), "true_peak_dbfs": float(raw["input_tp"]),
        "loudness_range_lu": float(raw["input_lra"])}
    if any(not math.isfinite(value) for value in values.values()):
        raise ValueError("music has no measurable finite loudness")
    return values


def normalize_soundtrack(source: Path, output: Path, duration: float, target_lufs: float) -> dict:
    """Finish upstream's faded mix with measured two-pass FFmpeg normalization."""
    if output.exists():
        raise ValueError("normalization output already exists; previous soundtrack is preserved")
    raw = _loudness_analysis(source, target_lufs)
    measured = {key: float(raw[key]) for key in ("input_i", "input_lra", "input_tp", "input_thresh", "target_offset")}
    if not all(math.isfinite(value) for value in measured.values()):
        raise ValueError("music has no measurable finite loudness")
    linear = measured["input_tp"] + target_lufs - measured["input_i"] <= -1.5
    # A first-pass dynamic offset must not be added to linear gain: that would
    # overshoot the requested LUFS. Preserve measured dynamics when peak permits.
    lra = max(11, measured["input_lra"]) if linear else 11
    offset = 0 if linear else measured["target_offset"]
    filter_value = (f"loudnorm=I={target_lufs}:LRA={lra}:TP=-1.5:"
        f"measured_I={measured['input_i']}:measured_LRA={measured['input_lra']}:"
        f"measured_TP={measured['input_tp']}:measured_thresh={measured['input_thresh']}:"
        f"offset={offset}:linear={'true' if linear else 'false'}")
    if not linear:
        # Dynamic loudnorm's block timestamps can shift the final output trim.
        # Rebase timestamps to the actual resampled samples, without padding or
        # discarding audio, before the duration-limited encoder receives them.
        filter_value += ",aresample=48000,asetpts=N/SR/TB"
    run_command(["ffmpeg", "-v", "error", "-n", "-i", str(source), "-vn", "-af", filter_value,
        "-ar", "48000", "-ac", "2", "-t", str(duration), "-c:a", "pcm_s24le", str(output)])
    return {"method": "ffmpeg_measured_two_pass_loudnorm", "input_measurement": measured,
        "target_lufs": target_lufs, "true_peak_target_dbfs": -1.5,
        "requested_mode": "linear" if linear else "dynamic_peak_limited", "applied_offset_db": offset}


def timeline_duration(receipt: dict) -> tuple[float, dict]:
    # Resolve reports rounded NTSC labels, while rendered frames use /1001.
    label = float(receipt["timeline_fps"])
    rate = {23.976: Fraction(24000, 1001), 29.97: Fraction(30000, 1001),
            59.94: Fraction(60000, 1001)}.get(label, Fraction(str(label)))
    items = receipt["timeline_items"]
    frames = items[-1]["end"] - items[0]["start"]
    if rate <= 0 or frames <= 0:
        raise ValueError("soundtrack requires a positive assembled frame range")
    return float(frames / rate), {"numerator": rate.numerator, "denominator": rate.denominator, "frames": frames}


def validate_options(options: dict, duration: float) -> None:
    if set(options) != OPTIONS or options["start_mode"] not in {"best_window", "from_start", "manual"} or type(options["loop"]) is not bool:
        raise ValueError("music requires the fixed start, loop, fade and loudness options")
    for key in OPTIONS - {"start_mode", "loop"}:
        value = options[key]
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError("music options must contain finite numbers")
    if (options["offset_seconds"] < 0 or min(options["fade_in_seconds"], options["fade_out_seconds"]) < 0
            or options["fade_in_seconds"] + options["fade_out_seconds"] > duration
            or not -30 <= options["target_lufs"] <= -10):
        raise ValueError("music offset/fades/loudness are outside the supported range")


def prepare_music(workspace: Path, plan_path: str, approved_sha: str, music_path: str, options: dict, *, reference_audio: bool = False, remove_vocals: bool = False) -> dict:
    if type(remove_vocals) is not bool or (remove_vocals and not reference_audio):
        raise ValueError("vocal reduction is an explicit reference-audio option only")
    job, plan, receipt = load_job(workspace, plan_path, approved_sha)
    if (plan.get("finishing_intent") or {}).get("delivery") == "dolby_vision":
        from scripts.resolve_hdr_managed_creative import hdr_creative_stage, hdr_dolby_stage
        stage=hdr_dolby_stage(job,hdr_creative_stage(job,plan,receipt,approved_sha),approved_sha)
        if stage.get("hdr_dolby_status") == "hdr_dolby_metadata_paired_for_pq_reference":
            delivery=Path(stage["hdr_dolby_receipt_path"]).parent/"delivery"
            if os.path.lexists(delivery/"master-intent.json"):
                raise ValueError("HDR master export has already bound its prepared soundtrack")
    if (job / "final-current.json").exists():
        raise ValueError("this picture has an export attempt; create a new music version without changing the exported timeline")
    if (job / "music-apply-attempt.json").exists():
        raise ValueError("this job already attempted soundtrack import; inspect its existing timeline before replacing music")
    source = Path(music_path)
    if not source.is_absolute() or not source.is_file() or (not reference_audio and source.suffix.lower() not in AUDIO_SUFFIXES):
        raise ValueError("select an existing absolute local music file")
    source = source.resolve()
    duration, rate = timeline_duration(receipt)
    validate_options(options, duration)
    source_before = source.stat()
    source_probe = audio_probe(source, allow_video=True) if reference_audio else audio_probe(source)
    metadata = music_metadata(workspace, source) if not reference_audio else {
        "description": "Complete reference audio, including any speech and ambience; no stem separation performed.",
        "modifications": "Local excerpt, fades and loudness processing; confirm original soundtrack credits before publication."}
    output = job / ("music-" + uuid.uuid4().hex)
    output.mkdir()
    result = {"job_id": job.name, "plan_sha256": approved_sha, "status": "started",
        "source_path": str(source), "options": options, "timeline_rate": rate, "duration_seconds": duration,
        "source_metadata": metadata,
        "source_kind": "reference_audio" if reference_audio else ("registered_library" if metadata else "provided_music"),
        "rights_basis": "user_confirmed_reference_permission" if reference_audio else ("registered_metadata_not_independent_license_check" if metadata else "unknown"),
        "audio_review": "audio_not_reviewed", "final_film": False, "soundtrack_path": None}
    write_json(output / "operation.json", result)
    try:
        if remove_vocals:
            from scripts.openmontage_audio_separation import runtime
            runtime(workspace)  # Missing optional setup fails before audio processing.
        energy = upstream_audio(workspace, "energy", {"input_path": str(source),
            "video_duration_seconds": max(1, math.ceil(duration))})
        write_json(output / "upstream-energy.json", energy)
        offset = {"from_start": 0, "manual": options["offset_seconds"],
                  "best_window": energy["recommended_offset_seconds"]}[options["start_mode"]]
        available = source_probe["duration_seconds"]
        if options["start_mode"] == "best_window" and available >= duration:
            offset = min(offset, available - duration)
        if offset < 0 or offset >= available or (not options["loop"] and available - offset + 0.001 < duration):
            raise ValueError("music is too short from this offset; choose another offset or explicitly enable looping")
        excerpt = output / "excerpt.wav"
        # Trim/loop only a new derivative. Upstream mixing operates on this exact
        # duration, so its fade-out follows the film ending, not the source end.
        argv = ["ffmpeg", "-v", "error", "-n"]
        if options["loop"]:
            argv += ["-stream_loop", "-1"]
        argv += ["-i", str(source), "-ss", str(offset), "-t", str(duration),
            "-vn", "-ar", "48000", "-ac", "2", "-c:a", "pcm_s24le", str(excerpt)]
        run_command(argv)
        mix_source = excerpt
        if remove_vocals:
            from scripts.openmontage_audio_separation import separate_audio
            separation = separate_audio(workspace, excerpt, output / "separation")
            mix_source = Path(separation["stems"]["accompaniment"]["path"])
            result.update(reference_audio_treatment="reduce_vocals", separation=separation)
            result["source_metadata"] = {
                "description": "Local reference accompaniment candidate; speech or ambience may remain.",
                "modifications": "Selected reference excerpt, local Demucs vocal reduction, fades and loudness processing; confirm original credits."}
        mixed = output / "mixed.wav"
        mix = upstream_audio(workspace, "mix", {"operation": "mix", "tracks": [{"path": str(mix_source),
            "role": "music", "fade_in_seconds": options["fade_in_seconds"],
            "fade_out_seconds": options["fade_out_seconds"]}], "normalize": False,
            "loudnorm_target": options["target_lufs"], "output_path": str(mixed)})
        write_json(output / "upstream-mix.json", mix)
        soundtrack = output / "Soundtrack.wav"
        normalization = normalize_soundtrack(mixed, soundtrack, duration, options["target_lufs"])
        write_json(output / "loudness-normalization.json", normalization)
        probe = audio_probe(soundtrack)
        if probe["sample_rate"] != 48000 or probe["channels"] != 2 or abs(probe["duration_seconds"] - duration) > 2 / 48000:
            raise ValueError("prepared soundtrack does not match the assembled duration")
        loudness = measure_loudness(soundtrack, options["target_lufs"])
        if abs(loudness["integrated_lufs"] - options["target_lufs"]) > 1 or loudness["true_peak_dbfs"] > -1.0:
            raise ValueError("prepared soundtrack is outside its loudness/peak target")
        after = source.stat()
        if (after.st_ino, after.st_size, after.st_mtime_ns) != (source_before.st_ino, source_before.st_size, source_before.st_mtime_ns):
            raise ValueError("source music changed during preparation")
        result.update(status="soundtrack_ready_for_listening", soundtrack_path=str(soundtrack), offset_seconds=offset,
            soundtrack_sha256=soundtrack_digest(soundtrack),
            source_probe=source_probe, technical_probe=probe, receipt_path=str(output / "operation.json"),
            loudness_measurement=loudness,
            loudness_normalization=normalization,
            energy_method="upstream_loudness_window_not_beat_detection")
        result["credits_path"] = str(write_music_credits(output, result))
        write_json(output / "operation.json", result)
        write_json(job / "music-current.json", result)
        return result
    except BaseException as error:
        result["status"] = "failed_requires_inspection"
        result["error"] = str(error)
        write_json(output / "operation.json", result)
        raise


def music_state(job: Path, approved_sha: str) -> dict:
    pointer = job / "music-current.json"
    if not pointer.exists():
        return {"music_status": None, "soundtrack_path": None, "music_receipt_path": None}
    value = json.loads(pointer.read_text(encoding="utf-8"))
    path = Path(value["soundtrack_path"])
    receipt = Path(value["receipt_path"])
    soundtrack_job = job.resolve()
    inherited = value.get("inherited_preparation")
    if inherited:
        parent = job.parent / inherited["parent_job_id"]
        original_receipt = Path(inherited["receipt_path"])
        original = inherited["preparation"]
        if (not parent.name.startswith("openmontage-app-") or parent.is_symlink()
                or parent.resolve().parent != job.parent.resolve() or original_receipt.is_symlink()
                or original_receipt.parent.parent.resolve() != parent.resolve()
                or original.get("inherited_preparation") or original["job_id"] != parent.name
                or original["plan_sha256"] != approved_sha or original["receipt_path"] != str(original_receipt)
                or original["status"] != "soundtrack_ready_for_listening"
                or json.loads(original_receipt.read_text(encoding="utf-8")) != original
                or value["soundtrack_path"] != original["soundtrack_path"]
                or value["technical_probe"] != original["technical_probe"]):
            raise ValueError("inherited soundtrack no longer matches its exact original preparation")
        soundtrack_job = parent.resolve()
    if (pointer.is_symlink() or value["job_id"] != job.name or value["plan_sha256"] != approved_sha
            or value["status"] != "soundtrack_ready_for_listening" or path.is_symlink() or receipt.is_symlink()
            or path.parent.parent.resolve() != soundtrack_job or receipt.parent.parent.resolve() != job.resolve()
            or (not inherited and receipt.parent != path.parent)
            or not path.is_file() or path.stat().st_size != value["technical_probe"]["size_bytes"]
            or json.loads(receipt.read_text(encoding="utf-8")) != value):
        raise ValueError("music readback does not match this prepared soundtrack")
    if value.get('soundtrack_sha256') and soundtrack_digest(path) != value['soundtrack_sha256']:
        raise ValueError('prepared soundtrack content changed')
    return {"music_status": value["status"], "soundtrack_path": str(path), "music_receipt_path": str(receipt),
            "music_loop": value.get("options", {}).get("loop"),
            "music_source_kind": value.get("source_kind"),
            "music_reference_audio_treatment": value.get("reference_audio_treatment", "full_mix")
                if value.get("source_kind") == "reference_audio" else None}


async def inherit_applied_music(call, parent: Path, job: Path, receipt: dict, sha: str, *,
                                binding_method: str = 'native_effect_import_inherited_track_no_audio_append') -> None:
    """Bind the already imported track in a new effect child, without append."""
    from scripts.openmontage_preview import final_audio_binding
    tracks = await audio_tracks(call)
    state = applied_music_state(parent, sha)
    if not any(track["items"] for track in tracks):
        if state["music_apply_status"] is not None:
            raise ValueError("effect child lost its parent's imported soundtrack")
        return
    music = music_state(parent, sha)
    if state["music_apply_status"] != "soundtrack_applied_pending_listening_render":
        raise ValueError("inherited audio requires an exact verified parent soundtrack")
    original = json.loads(Path(music["music_receipt_path"]).read_text(encoding="utf-8"))
    if original.get("inherited_preparation"):
        raise ValueError("nested inherited music requires a new independently prepared version")
    applied = json.loads(Path(state["music_apply_receipt_path"]).read_text(encoding="utf-8"))
    output = job / ("music-inherited-" + uuid.uuid4().hex)
    output.mkdir()
    prepared = {**copy.deepcopy(original), "job_id": job.name, "receipt_path": str(output / "preparation.json"),
        "audio_review": "audio_not_reviewed", "final_film": False,
        "inherited_preparation": {"parent_job_id": parent.name, "receipt_path": original["receipt_path"], "preparation": original}}
    write_json(output / "preparation.json", prepared)
    write_json(job / "music-current.json", prepared)
    index = applied["track_index"]
    item = tracks[index - 1]["items"][0]
    locator = {"track_type": "audio", "track_index": index, "item_index": 0}
    identity = (await call("timeline_item", "get_unique_id", locator))["id"]
    native_start = (await call("timeline_item", "get_source_start_frame", locator))["frame"]
    native_end = (await call("timeline_item", "get_source_end_frame", locator))["frame"]
    rebinding = {**copy.deepcopy(applied), "job_id": job.name, "receipt_path": str(output / "application.json"),
        "music_receipt_path": prepared["receipt_path"], "working_timeline_id": receipt["working_timeline"]["id"],
        "timeline_item": item, "after_audio": tracks, "audio_review": "audio_not_reviewed", "final_film": False,
        "binding_method": binding_method,
        "parent_application_receipt_path": applied["receipt_path"],
        "native_audio_readback": {"id": identity, "source_start": native_start, "source_end_native": native_end}}
    for key in ("append_response", "import_response", "media_properties", "project_backup", "before_audio",
                "original_unchanged", "picture_unchanged"):
        rebinding.pop(key, None)
    write_json(output / "application.json", rebinding)
    write_json(job / "music-apply-attempt.json", rebinding)
    await final_audio_binding(call, job, receipt, sha, "prepared_music", await call("timeline", "get_current"))


async def audio_tracks(call) -> list[dict]:
    count = (await call("timeline", "get_track_count", {"track_type": "audio"}))["count"]
    return [{"index": index, "items": (await call("timeline", "get_items", {
        "track_type": "audio", "index": index}))["items"]} for index in range(1, count + 1)]


async def source_snapshot(call, receipt: dict) -> dict:
    """Read the original without editing it; restore the exact working duplicate."""
    rows = (await call("timeline", "list"))["timelines"]
    identities = {}
    for key in ("source_timeline", "working_timeline"):
        matches = [row for row in rows if row["id"] == receipt[key]["id"] and row["name"] == receipt[key]["name"]]
        if len(matches) != 1:
            raise ValueError("original/duplicate timeline identity changed")
        identities[key] = matches[0]
    try:
        await call("timeline", "set_current", {"index": identities["source_timeline"]["index"]})
        if (await call("timeline", "get_current"))["id"] != receipt["source_timeline"]["id"]:
            raise ValueError("original timeline selection failed")
        return await call("timeline", "probe_timeline_structure")
    finally:
        await call("timeline", "set_current", {"index": identities["working_timeline"]["index"]})
        if (await call("timeline", "get_current"))["id"] != receipt["working_timeline"]["id"]:
            raise ValueError("working duplicate selection failed")


def applied_music_state(job: Path, approved_sha: str) -> dict:
    pointer = job / "music-apply-attempt.json"
    from scripts.resolve_task_backend import _has_backend_marker
    if (_has_backend_marker(job / 'assembly-plan.json')
            and (os.path.lexists(job / 'music-reconciliation-intent.json')
                 or os.path.lexists(job / 'music-native-attempt.json') and not os.path.lexists(pointer))):
        from scripts.resolve_music_reconciliation_publication import reconciliation_advice
        return reconciliation_advice(job, approved_sha)
    if not pointer.exists():
        if os.path.lexists(pointer):
            raise ValueError('soundtrack import pointer is invalid or dangling')
        return {"music_apply_status": None, "music_apply_receipt_path": None}
    value = json.loads(pointer.read_text(encoding="utf-8"))
    if pointer.is_symlink() or value["job_id"] != job.name or value["plan_sha256"] != approved_sha:
        raise ValueError("soundtrack import readback belongs to another job")
    path = Path(value["receipt_path"])
    if (path.is_symlink() or path.parent.is_symlink() or path.parent.parent.resolve() != job
            or json.loads(path.read_text(encoding="utf-8")) != value):
        raise ValueError("soundtrack import receipt changed")
    from scripts.resolve_task_backend import _has_backend_marker
    if _has_backend_marker(job / 'assembly-plan.json'):
        receipt = json.loads((job / 'resolve-receipt.json').read_text(encoding='utf-8'))
        variant = receipt.get('source_color_variant')
        if 'source_color_variant' in receipt:
            from scripts.resolve_music_publication import validated_music_publication
            validated_music_publication(job.parent.parent, job, approved_sha, value)
            return {'music_apply_status': value['status'], 'music_apply_receipt_path': str(path)}
        raise ValueError('official soundtrack publication has not been independently verified')
    from scripts.openmontage_audio_recovery import recovered_application
    recovered = recovered_application(job, approved_sha, value)
    if recovered is not None:
        return {"music_apply_status": recovered["status"], "music_apply_receipt_path": recovered["receipt_path"]}
    return {"music_apply_status": value["status"], "music_apply_receipt_path": str(path)}


def verify_audio_binding(item: dict, bound_item: dict, identity: str, source_start: int,
                         source_end_native: int, clip_id: str, appended_id: str, current: dict, frames: int,
                         *, source_start_time: float, source_end_time: float, technical_probe: dict) -> dict:
    # Audio source-frame getters are not the timeline's half-open frame range:
    # real 899/900-frame WAVs report 897/899 respectively in Resolve 21.1.
    # Bind the actual native audio time to the measured WAV's sample length.
    # ffprobe rounds duration to six decimals; half a sample is the precision
    # limit, not a whole-frame tolerance. Keep raw frame readbacks as evidence.
    sample_rate = technical_probe["sample_rate"]
    duration = technical_probe["duration_seconds"]
    if (identity != item["id"] or identity != appended_id
            or bound_item["timeline_item_id"] != identity or bound_item["media_pool_item_id"] != clip_id
            or source_start != 0 or bound_item["source_start"] != 0 or bound_item["source_end"] != frames
            or item["start"] != current["start_frame"] or item["end"] != current["end_frame"]
            or item["duration"] != frames or sample_rate != 48000
            or technical_probe["channels"] != 2
            or not all(math.isfinite(value) for value in (source_start_time, source_end_time, duration))
            or source_start_time != 0 or duration <= 0
            or abs(source_end_time - duration) > 0.5 / sample_rate):
        raise ValueError("soundtrack actual source/record ranges differ from the prepared plan")
    return {"source_start_frame": 0, "source_end_frame": frames,
        "source_end_native": source_end_native, "source_start_seconds": source_start_time,
        "source_end_seconds": source_end_time, "source_range_verification": "native_audio_sample_time"}


async def apply_prepared_music(call, job: Path, receipt: dict, approved_sha: str, music_receipt_path: str) -> dict:
    if (job / "final-current.json").exists():
        raise ValueError("this picture has an export attempt; create a new music version without changing the exported timeline")
    state = music_state(job, approved_sha)
    if state["music_receipt_path"] != music_receipt_path:
        raise ValueError("selected soundtrack changed; refresh the job before import")
    music = json.loads(Path(music_receipt_path).read_text(encoding="utf-8"))
    checked = checked_picture(job, receipt)
    if checked is None:
        raise ValueError("finish picture checks before importing the soundtrack")
    if (job / "music-apply-attempt.json").exists():
        raise ValueError("soundtrack import was already attempted; inspect it instead of repeating")
    current, candidates, geometry = await inspect_live(call, receipt)
    expected_geometry = [{"transform": row["picture_repair"]["transform_after"],
                          "crop": row["picture_repair"]["crop_after"]} for row in checked["candidates"]]
    if geometry != expected_geometry:
        raise ValueError("picture geometry changed; extract and confirm fresh frames")
    before_audio = await audio_tracks(call)
    if any(track["items"] for track in before_audio):
        raise ValueError("existing timeline audio must be reviewed separately; automatic soundtrack import will not overwrite or mix it")
    original = await source_snapshot(call, receipt)
    output = job / ("music-apply-" + uuid.uuid4().hex)
    output.mkdir()
    path = output / "operation.json"
    result = {"job_id": job.name, "plan_sha256": approved_sha, "status": "started",
        "receipt_path": str(path), "music_receipt_path": music_receipt_path,
        "soundtrack_path": state["soundtrack_path"], "working_timeline_id": current["id"],
        "audio_review": "audio_not_reviewed", "final_film": False}
    # Exclusive attempt file makes a lost response non-repeatable. No rollback of
    # an uncertain append, source media writes, or reuse of an approval token.
    with (job / "music-apply-attempt.json").open("x", encoding="utf-8") as stream:
        json.dump(result, stream)
    write_json(path, result)
    try:
        backup = output / "BeforeSoundtrack.drp"
        await call("project_manager", "save")
        await call("project_manager", "export_project", {"name": receipt["project"]["name"],
            "path": str(backup), "with_stills_and_luts": False})
        if not backup.is_file() or backup.stat().st_size == 0:
            raise ValueError("recoverable pre-soundtrack project export is missing")
        result["project_backup"] = str(backup)
        imported = await call("media_pool", "safe_import_media", {"paths": [state["soundtrack_path"]]})
        result["import_response"] = imported
        if imported["imported"] != 1 or len(imported["clips"]) != 1:
            raise ValueError("Resolve did not import exactly one prepared soundtrack")
        clip = imported["clips"][0]
        properties = (await call("media_pool_item", "get_clip_property", {"clip_id": clip["id"]}))["properties"]
        result["media_properties"] = properties
        duration, rate = timeline_duration(receipt)
        # WAV source frame units must be supplied by Resolve, not guessed from
        # the sample rate or a filename. The initial route supports matching FPS.
        fps = float(properties["FPS"])
        if (properties["File Path"] != state["soundtrack_path"] or not math.isfinite(fps)
                or abs(fps - receipt["timeline_fps"]) > 0.001
                or music["timeline_rate"] != rate or abs(music["duration_seconds"] - duration) > 2 / 48000):
            raise ValueError("imported soundtrack source-frame units/duration do not match this timeline")
        # Resolve 21 leaves Frames empty for audio-only WAVs. The measured
        # duration above and the native source-range readback below bind length.
        # Recheck immediately before the first timeline write.
        fresh, fresh_candidates, fresh_geometry = await inspect_live(call, receipt)
        if (fresh, fresh_candidates, fresh_geometry) != (current, candidates, geometry) or await audio_tracks(call) != before_audio:
            raise ValueError("working timeline changed before soundtrack append")
        track_index = len(before_audio) + 1
        await call("timeline", "add_track", {"track_type": "audio", "options": {"index": track_index, "audio_type": "stereo"}})
        if await audio_tracks(call) != [*before_audio, {"index": track_index, "items": []}]:
            raise ValueError("new stereo audio track did not read back empty")
        track_params = {"track_type": "audio", "index": track_index}
        if ((await call("timeline", "get_track_sub_type", track_params))["sub_type"].casefold() != "stereo"
                or (await call("timeline", "get_track_enabled", track_params))["enabled"] is not True
                or (await call("timeline", "get_track_locked", track_params))["locked"] is not False):
            raise ValueError("soundtrack needs an enabled, unlocked stereo track")
        append = await call("media_pool", "append_to_timeline", {"clip_infos": [{
            "media_pool_item_id": clip["id"], "start_frame": 0, "end_frame": rate["frames"],
            "record_frame": 0, "track_index": track_index, "media_type": 2}]})
        result["append_response"] = append
        after_audio = await audio_tracks(call)
        if (append.get("count") != 1 or append.get("verified_operation", {}).get("verification_status") != "readback_verified"
                or len(after_audio) != track_index or len(after_audio[-1]["items"]) != 1
                or after_audio[:-1] != before_audio):
            raise ValueError("soundtrack append did not verify exactly one audio item")
        item = after_audio[-1]["items"][0]
        locator = {"track_type": "audio", "track_index": track_index, "item_index": 0}
        identity = (await call("timeline_item", "get_unique_id", locator))["id"]
        source_start = (await call("timeline_item", "get_source_start_frame", locator))["frame"]
        source_end_native = (await call("timeline_item", "get_source_end_frame", locator))["frame"]
        source_start_time = (await call("timeline_item", "get_source_start_time", locator))["time"]
        source_end_time = (await call("timeline_item", "get_source_end_time", locator))["time"]
        bound = await call("timeline", "probe_timeline_structure")
        bound_item = bound["tracks"]["audio"]["tracks"][track_index - 1]["items"][0]
        result["native_audio_readback"] = {"timeline_item": item, "structure_item": bound_item,
            "id": identity, "source_start": source_start, "source_end_native": source_end_native}
        if not all(math.isfinite(value) for value in (source_start_time, source_end_time)):
            result["invalid_audio_source_times"] = repr((source_start_time, source_end_time))
            raise ValueError("soundtrack actual source/record ranges contain nonfinite audio times")
        result["native_audio_readback"].update(source_start_seconds=source_start_time, source_end_seconds=source_end_time)
        binding = verify_audio_binding(item, bound_item, identity, source_start, source_end_native,
            clip["id"], append["items"][0]["timeline_item_id"], current, rate["frames"],
            source_start_time=source_start_time, source_end_time=source_end_time,
            technical_probe=music["technical_probe"])
        after, after_candidates, after_geometry = await inspect_live(call, receipt)
        if (after, after_candidates, after_geometry) != (current, candidates, geometry) or await source_snapshot(call, receipt) != original:
            raise ValueError("picture or original timeline changed during soundtrack import")
        if music_state(job, approved_sha) != state:
            raise ValueError("prepared soundtrack changed during import")
        await call("project_manager", "save")
        result.update(status="soundtrack_applied_pending_listening_render", timeline_item=item,
            media_pool_item_id=clip["id"], track_index=track_index, **binding,
            original_unchanged=True, picture_unchanged=True, before_audio=before_audio, after_audio=after_audio)
    except BaseException as error:
        result.update(status="failed_requires_inspection", error=str(error))
        raise
    finally:
        write_json(path, result)
        write_json(job / "music-apply-attempt.json", result)
    return result


async def apply_music(workspace: Path, plan_path: str, approved_sha: str, music_receipt_path: str) -> dict:
    from scripts.resolve_internal_transport import maybe_execute_internal_business
    internal = await maybe_execute_internal_business(workspace, "apply_music", {
        "plan_path": plan_path, "plan_sha256": approved_sha, "music_receipt_path": music_receipt_path})
    if internal is not None:
        return internal
    job, _, receipt = load_job(workspace, plan_path, approved_sha)
    async with stdio_client(_server_from_config(workspace / ".claude/montage-mcp.json")) as (read, write):
        async with ClientSession(read, write) as client:
            await client.initialize()
            async def call(tool, action, params=None):
                return _tool_json(await client.call_tool(tool, {"action": action, "params": params or {}}))
            return await apply_prepared_music(call, job, receipt, approved_sha, music_receipt_path)
