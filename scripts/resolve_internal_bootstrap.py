"""Plan-bound first assembly, separate from an existing timeline session."""
from pathlib import Path
import hashlib
import json
import os


def load_fresh_plan(workspace, plan_path, digest, *, failed_readback=False):
    from scripts.openmontage_resolve import plan_sha256
    workspace, path = Path(workspace).resolve(strict=True), Path(plan_path)
    if (not path.is_absolute() or path.resolve(strict=True) != path
            or path.parent.parent != workspace / "work"
            or not path.parent.name.startswith("openmontage-app-")
            or path.name != "assembly-plan.json"):
        raise ValueError("first assembly requires an exact generated task")
    for name in ("resolve-receipt.json", "execution-attempt.json",
                 "native-recovery-intent.json", "native-recovery-current.json",
                 "recovery-publication-pending.json", "source-color-recovery.json", "recovery-publication.json"):
        if name == "execution-attempt.json" and failed_readback:
            continue
        if os.path.lexists(path.parent / name):
            raise ValueError("task already attempted; inspect retained results, never replay")
    plan = json.loads(path.read_bytes())
    if (plan.get("format") != "openmontage-resolve-assembly-1"
            or plan.get("plan_sha256") != digest or plan_sha256(plan) != digest):
        raise ValueError("first assembly plan changed")
    return path.parent, plan


def context(plan_path, digest):
    # Explicit task namespace, never represented as an existing native timeline.
    return {"project_id": "new-task:" + Path(plan_path).parent.name,
            "timeline_id": "new-plan:" + digest}


def binding(workspace, plan_path, digest, read):
    job, _ = load_fresh_plan(workspace, plan_path, digest)
    files = [job / name for name in ("assembly-plan.json", "asset_manifest.json",
             "edit_decisions.json", "checkpoints/assets.json", "checkpoints/edit.json")]
    files += [job / name for name in ("brief.json", "scene_plan.json") if (job / name).exists()]
    return {"workspace": str(workspace), "plan_path": str(plan_path),
            "plan_sha256": digest, "mode": "first_assembly",
            "artifact_sha256": {str(p): hashlib.sha256(read(p)).hexdigest() for p in files}}


def native_context(resolve):
    manager = resolve.GetProjectManager()
    if manager is None:
        raise ValueError("Resolve project manager unavailable")
    database = manager.GetCurrentDatabase()
    if (not isinstance(database, dict) or database.get("DbType") != "Disk"
            or not isinstance(database.get("DbName"), str) or not database["DbName"]):
        raise ValueError("first assembly requires a verified local Disk project library")
    project = manager.GetCurrentProject()
    timeline = project.GetCurrentTimeline() if project else None
    return {"database": database, "project_id": project.GetUniqueId() if project else None,
            "timeline_id": timeline.GetUniqueId() if timeline else None}


def verify_software_bootstrap(resolve, connection_directory):
    """Validate the retained UI-created empty project before accepting its host."""
    import re
    directory = Path(connection_directory)
    attempt = directory / "software-bootstrap-attempt.json"
    if not os.path.lexists(attempt):
        return
    if (directory.resolve(strict=True) != directory or attempt.is_symlink()
            or re.fullmatch(r"resolve-connection-[0-9a-f]{32}", directory.name) is None):
        raise ValueError("invalid bootstrap creation evidence")
    record = json.loads(attempt.read_text())
    name = "_mcp_Montage_Connection_" + directory.name[-32:]
    if (not isinstance(record, dict) or record.get("project_name") != name
            or record.get("launcher_sha256") != hashlib.sha256((directory / "console_launcher.py").read_bytes()).hexdigest()):
        raise ValueError("bootstrap creation evidence changed")
    native_context(resolve)  # Proves a local Disk library before readiness.
    project = resolve.GetProjectManager().GetCurrentProject()
    if project is None or project.GetName() != name or project.GetTimelineCount() != 0:
        raise ValueError("bootstrap project identity or timeline contents changed")
    pool = project.GetMediaPool()
    folder = pool.GetRootFolder() if pool else None
    if folder is None or folder.GetClipList() != [] or folder.GetSubFolderList() != []:
        raise ValueError("bootstrap project is not empty")


def failed_binding(workspace, plan_path, digest, origin, read):
    """Read-only recovery for a failed first assembly; never authorizes a retry."""
    from scripts.resolve_internal_queue import FileQueue
    workspace = Path(workspace).resolve(strict=True)
    if os.path.lexists(Path(plan_path).parent / "resolve-receipt.json"):
        # Probe the exact failed action; the specialized binder validates the
        # complete retained queue before admitting this narrow recovery.
        from scripts.resolve_internal_queue import FileQueue
        if isinstance(origin, dict) and set(origin) == {"session_directory", "session_sha256"}:
            with FileQueue.open(origin["session_directory"]) as old_queue:
                old_queue.verify_session(origin["session_sha256"])
                old_stop = old_queue.get_host_record("stopped")
                if old_stop and old_stop["details"].get("failed_business_action") == "apply_music":
                    from scripts.resolve_music_recovery import failed_binding as music_binding
                    return music_binding(workspace, plan_path, digest, origin, read)
                if old_stop and old_stop["details"].get("failed_business_action") == "commit_picture_review":
                    from scripts.resolve_picture_review_recovery import failed_binding as picture_binding
                    return picture_binding(workspace, plan_path, digest, origin, read)
        if os.path.lexists(Path(plan_path).parent / "source-color-execution-claim.json"):
            # Only the separately audited complete legacy code set is eligible.
            # Its binder rejects artifacts from already-mutated child attempts.
            from scripts.resolve_source_color_preduplicate import failed_binding as preduplicate_binding
            try:
                return preduplicate_binding(workspace, plan_path, digest, origin, read)
            except (ValueError, OSError, KeyError, TypeError):
                from scripts.resolve_source_color_postclaim import bind_failed_origin
                return bind_failed_origin(workspace, plan_path, digest, origin)
        from scripts.resolve_source_color_recovery import failed_binding as failed_color_binding
        return failed_color_binding(workspace, plan_path, digest, origin, read)
    if not isinstance(origin, dict) or set(origin) != {"session_directory", "session_sha256"}:
        raise ValueError("exact failed-session origin required")
    job, _ = load_fresh_plan(workspace, plan_path, digest, failed_readback=True)
    directory = Path(origin["session_directory"])
    if (directory.resolve(strict=True) != directory or directory.name != "session"
            or directory.parent.parent != workspace / "work"
            or not directory.parent.name.startswith("resolve-connection-")):
        raise ValueError("recovery origin must be a retained workspace connection")
    attempt = json.loads(read(job / "execution-attempt.json"))
    if (attempt.get("status") != "execution_failed_requires_inspection"
            or attempt.get("plan_sha256") != digest):
        raise ValueError("only a retained failed first assembly can be inspected")
    expected = {"plan_path": str(plan_path), "plan_sha256": digest}
    snapshot, failed = None, []
    files = [Path(plan_path), job / "execution-attempt.json"]
    with FileQueue.open(directory) as queue:
        queue.verify_session(origin["session_sha256"])
        if queue.context != context(plan_path, digest) or queue.get_host_record("stopped") is None:
            raise ValueError("failed first assembly host must be stopped")
        for path in sorted(directory.glob("request-*.json")):
            request = queue._request(queue._read(path.name))
            response = queue._response(request)
            if response is None or request["payload"]["params"] != expected:
                raise ValueError("recovery refuses pending or foreign requests")
            files.extend([path, directory / ("response-" + request["request_id"] + ".json")])
            action = request["payload"]["action"]
            if action == "inspect_live" and response["status"] == "ok":
                result = response["result"]
                if result.get("status") == "first_assembly_ready":
                    snapshot = result.get("native_context")
            elif action == "assemble" and response["status"] == "unknown":
                failed.append(request["request_id"])
            else:
                raise ValueError("origin contains unsupported operations")
    if len(failed) != 1 or not isinstance(snapshot, dict) or "database" not in snapshot:
        raise ValueError("original native startup snapshot and one failed assembly required")
    return {"workspace": str(workspace), "plan_path": str(plan_path),
            "plan_sha256": digest, "mode": "failed_first_assembly_readback",
            "origin": origin, "native_context": snapshot,
            "failed_request_id": failed[0],
            "artifact_sha256": {str(p): hashlib.sha256(read(p)).hexdigest() for p in files}}


def inspect_library_projects(resolve):
    """Enumerate the local library, restoring folder navigation; never open/write a project."""
    before = native_context(resolve)
    manager = resolve.GetProjectManager()
    original_name = manager.GetCurrentFolder()
    parents = []
    rows, visited = [], 0
    try:
        for _ in range(64):
            child = manager.GetCurrentFolder()
            if not isinstance(child, str):
                raise ValueError("project folder name unavailable")
            if not manager.GotoParentFolder():
                break
            parents.append(child)
        else:
            raise ValueError("project folder depth exceeds readback limit")
        alleged_root = manager.GetCurrentFolder()
        if not manager.GotoRootFolder() or manager.GetCurrentFolder() != alleged_root:
            raise ValueError("cannot prove root navigation or the original folder path")
        def walk(path):
            nonlocal visited
            visited += 1
            if visited > 512 or len(path) > 64 or native_context(resolve) != before:
                raise ValueError("project library changed or exceeds readback limit")
            projects = manager.GetProjectListInCurrentFolder()
            folders = manager.GetFolderListInCurrentFolder()
            if (not isinstance(projects, list) or not isinstance(folders, list)
                    or any(not isinstance(n, str) or not n for n in projects + folders)
                    or len(set(folders)) != len(folders)):
                raise ValueError("project library enumeration unavailable")
            rows.extend({"folder": list(path), "name": name} for name in projects)
            if len(rows) > 10000:
                raise ValueError("project count exceeds readback limit")
            for name in folders:
                if not manager.OpenFolder(name):
                    raise ValueError("could not inspect project folder")
                try:
                    walk([*path, name])
                finally:
                    if not manager.GotoParentFolder():
                        raise ValueError("could not return from inspected project folder")
        walk([])
    finally:
        if not manager.GotoRootFolder():
            raise ValueError("could not restore project folder navigation")
        for name in reversed(parents):
            if not manager.OpenFolder(name):
                raise ValueError("could not restore original project folder")
        if manager.GetCurrentFolder() != original_name or native_context(resolve) != before:
            raise ValueError("project context changed during readback")
    return rows
