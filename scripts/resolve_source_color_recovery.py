"""Read-only inspection of an audited legacy color failure before its claim.

Never erases an unknown response or authorizes replay of its preparation.
"""
import hashlib
import json
import os
from pathlib import Path

MODE = "failed_source_color_readback"
STATUS = "source_color_failed_before_claim"
# Legacy hosts did not retain a precise exception phase. Admit only the audited
# complete code set whose exclusive claim precedes persistent native mutations.
AUDITED_CODESET = "9185b8ec2ff9aa4b4ae309119f6212c1c559509d77f6b746e97904896598165d"


def no_claim(job):
    for name in ("source-color-execution-claim.json", "source-color-execution-current.json"):
        if os.path.lexists(job / name):
            raise ValueError("color execution may have mutated a timeline; pre-claim recovery refused")


def failed_binding(workspace, plan_path, digest, origin, read):
    from scripts.openmontage_preview import load_job
    from scripts.resolve_internal_queue import FileQueue
    from scripts.openmontage_source_color_preparation import READY
    workspace = Path(workspace).resolve(strict=True)
    job, _, receipt = load_job(workspace, plan_path, digest)
    no_claim(job)
    if any(receipt.get(k) for k in ("source_color_variant", "retime_variant", "effects_variant", "style_variant")):
        raise ValueError("only the original assembled parent is eligible")
    if not isinstance(origin, dict) or set(origin) != {"session_directory", "session_sha256"}:
        raise ValueError("exact recovery origin required")
    directory = Path(origin["session_directory"])
    if (directory.resolve(strict=True) != directory or directory.name != "session"
            or directory.parent.parent != workspace / "work"
            or not directory.parent.name.startswith("resolve-connection-")):
        raise ValueError("recovery origin outside retained connections")
    manifest_path = directory.parent / "launch_manifest.json"
    manifest_bytes = read(manifest_path)
    manifest = json.loads(manifest_bytes)
    if (manifest.get("session_directory") != str(directory)
            or manifest.get("expected_session_sha256") != origin["session_sha256"]
            or manifest.get("business_binding", {}).get("plan_path") != str(plan_path)
            or manifest.get("business_binding", {}).get("plan_sha256") != digest):
        raise ValueError("failed manifest does not bind the retained task and session")
    pins = {str(Path(k).relative_to(workspace)): v for k, v in manifest["expected_code_hashes"].items()}
    if hashlib.sha256(json.dumps(pins, sort_keys=True, separators=(",", ":")).encode()).hexdigest() != AUDITED_CODESET:
        raise ValueError("failed host code set has not been audited for pre-claim recovery")
    context = {"project_id": receipt["project"]["id"], "timeline_id": receipt["working_timeline"]["id"]}
    files = [Path(plan_path), job / "resolve-receipt.json", manifest_path]
    failed = []
    with FileQueue.open(directory) as queue:
        queue.verify_session(origin["session_sha256"])
        stopped, started = queue.get_host_record("stopped"), queue.get_host_record("started")
        if queue.context != context or stopped is None or started is None:
            raise ValueError("original color host must be stopped in the bound parent context")
        code_digest = hashlib.sha256("\n".join(k + ":" + manifest["expected_code_hashes"][k]
            for k in sorted(manifest["expected_code_hashes"])).encode("utf-8")).hexdigest()
        if (started["details"].get("startup_manifest_sha256") != code_digest
                or stopped["details"].get("failed_business_action") != "apply_source_color"
                or stopped["details"].get("business_error_type") != "AttributeError"):
            raise ValueError("legacy failure provenance is not eligible")
        files.extend([directory / "host-started.json", directory / "host-stopped.json"])
        for path in sorted(directory.glob("request-*.json")):
            request = queue._request(queue._read(path.name))
            response = queue._response(request)
            payload = request["payload"]
            if payload.get("tool") != "openmontage_business":
                raise ValueError("foreign tool prevents color recovery")
            params = payload["params"]
            if (response is None or params.get("plan_path") != str(plan_path)
                    or params.get("plan_sha256") != digest):
                raise ValueError("pending or foreign request prevents recovery")
            action = payload["action"]
            if action == "apply_source_color" and response["status"] == "unknown":
                if set(params) != {"plan_path", "plan_sha256", "prepared_receipt_path"}:
                    raise ValueError("invalid failed color parameters")
                failed.append((request["request_id"], params["prepared_receipt_path"]))
            elif action not in {"inspect_live", "prepare_source_color"} or response["status"] != "ok":
                raise ValueError("origin includes other mutations or unresolved requests")
            files.extend([path, directory / ("response-" + request["request_id"] + ".json")])
    if len(failed) != 1:
        raise ValueError("one exact failed color request required")
    request_id, prepared_path = failed[0]
    target = Path(prepared_path)
    if target.parent != job or target.resolve(strict=True) != target or not target.name.startswith("source-color-preparation-"):
        raise ValueError("preparation is outside the parent job")
    prepared_bytes = read(target)
    prepared = json.loads(prepared_bytes)
    if prepared.get("status") != READY or prepared.get("plan_sha256") != digest:
        raise ValueError("failed preparation does not bind this plan")
    files.append(target)
    return {"workspace": str(workspace), "plan_path": str(plan_path), "plan_sha256": digest,
            "mode": MODE, "origin": origin, "context": context,
            "failed_request_id": request_id, "prepared_receipt_path": prepared_path,
            "prepared_sha256": hashlib.sha256(prepared_bytes).hexdigest(),
            "artifact_sha256": {str(p): hashlib.sha256(read(p)).hexdigest() for p in files}}


async def inspect_failed(call, binding, read):
    from scripts.openmontage_preview import load_job
    from scripts.openmontage_source_color_preparation import prepare_source_color
    from scripts.source_color_receipts import publish_json
    workspace = Path(binding["workspace"])
    expected = failed_binding(workspace, binding["plan_path"], binding["plan_sha256"], binding["origin"], read)
    if expected != binding:
        raise ValueError("failed color evidence changed")
    job, plan, receipt = load_job(workspace, binding["plan_path"], binding["plan_sha256"])
    prepared = json.loads(read(Path(binding["prepared_receipt_path"])))
    actual = await prepare_source_color(call, workspace, job, plan, receipt,
        binding["plan_sha256"], prepared["inspection_receipt_path"], publish=False, look=prepared.get("look"))
    if actual != prepared or failed_binding(workspace, binding["plan_path"], binding["plan_sha256"], binding["origin"], read) != binding:
        raise ValueError("parent grade, source, geometry or failed evidence changed")
    result = {"status": STATUS, "failed_request_id": binding["failed_request_id"],
              "prepared_receipt_path": binding["prepared_receipt_path"],
              "prepared_sha256": binding["prepared_sha256"], "plan_sha256": binding["plan_sha256"],
              "context": binding["context"], "parent_unchanged": True,
              "claim_absent": True, "original_preparation_replay_forbidden": True, "final_film": False,
              "origin": binding["origin"]}
    # Durable invalidation must exist before the recovery connection can unlock.
    target = job / ("source-color-failed-preparation-" + binding["failed_request_id"] + ".json")
    if target.exists():
        if json.loads(read(target)) != result:
            raise ValueError("failed preparation invalidation changed")
    else:
        publish_json(target, result)
    return result


def reject_replay(job, path, sha):
    from scripts.resolve_source_color_postclaim import reject_quarantined_job
    reject_quarantined_job(job)
    from scripts.source_color_receipts import read_object_with_sha
    for record in job.glob("source-color-failed-preparation-*.json"):
        value, _ = read_object_with_sha(record)
        if value.get("plan_sha256") != sha or value.get("status") != STATUS:
            raise ValueError("invalid failed preparation registry")
        if value.get("prepared_receipt_path") == path:
            raise ValueError("failed preparation is permanently retired; prepare a new receipt after readback")
