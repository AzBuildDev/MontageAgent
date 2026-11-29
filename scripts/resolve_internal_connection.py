"""Local connection setup/status. Never starts Resolve or replays a request."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import fcntl
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
import time

from scripts import resolve_internal_transport as transport
from scripts.resolve_internal_queue import FileQueue, canonical_sha256
from scripts.resolve_internal_instance import host_instance

FORMAT = "montage-internal-connection-1"
RUNTIME = "resolve-internal-runtime.json"
MENU_NAME = "Montage Local Connection.py"


async def finish_completed_connection(workspace, plan_path, plan_sha256):
    """Release only an idle, accepted old task for an exact fresh new plan."""
    from scripts.resolve_internal_bootstrap import load_fresh_plan
    from scripts.openmontage_preview import load_job, final_state
    workspace = Path(workspace)
    with _lock(workspace):
        load_fresh_plan(workspace, plan_path, plan_sha256)
        state = inspect(workspace)
        if (state['state'] != 'verified' or not state['can_verify'] or state['unresolved_count'] != 0
                or state.get('plan_path') in (None, plan_path)):
            raise ValueError('only a verified idle completed-task connection may be released')
        config = transport._config(workspace)
        directory = Path(config['session_directory'])
        manifest = _json(directory.parent / 'launch_manifest.json')
        binding = manifest.get('business_binding', {})
        old_path, old_sha = binding.get('plan_path'), binding.get('plan_sha256')
        if binding.get('mode') is not None or old_path != state['plan_path']:
            raise ValueError('cannot release a recovery or unbound connection')
        old_job, _, _ = load_job(workspace, old_path, old_sha)
        if final_state(old_job, old_sha)['final_status'] != 'completed':
            raise ValueError('old task has no exact completed playback acceptance')
        with FileQueue.open(directory) as queue:
            queue.verify_session(config['session_sha256'])
            rows = _requests(queue)
            if any(row['status'] != 'ok' for row in rows):
                raise ValueError('old connection still has unfinished or failed work')
        result = await transport.maybe_execute_internal_business(workspace, 'finish_connection',
            {'plan_path': old_path, 'plan_sha256': old_sha})
        if (not result or result.get('status') != 'completed_task_connection_finished'
                or result.get('plan_path') != old_path or result.get('plan_sha256') != old_sha
                or result.get('native_edits_performed') is not False):
            raise ValueError('completed connection release has no exact acknowledgement')
        for _ in range(40):
            fresh = inspect(workspace)
            if fresh.get('session_id') != state['session_id']:
                raise ValueError('connection changed during release; no replacement prepared')
            if fresh['can_prepare'] and fresh['state'] == 'stopped':
                return fresh
            await asyncio.sleep(0.05)
        raise ValueError('old connection stop has not yet been confirmed; inspect without replay')


def _read(path: Path, limit=1024 * 1024):
    if not path.is_absolute() or ".." in path.parts or path.resolve() != path:
        raise ValueError("connection path must be absolute without symlinks")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o022 or info.st_size > limit):
            raise ValueError("unsafe connection file")
        with os.fdopen(fd, "rb", closefd=False) as handle:
            data = handle.read(limit + 1)
        if len(data) > limit:
            raise ValueError("connection file exceeds limit")
        return data
    finally:
        os.close(fd)


def _json(path):
    def pairs(rows):
        result = {}
        for key, value in rows:
            if key in result:
                raise ValueError("duplicate connection field")
            result[key] = value
        return result
    return json.loads(_read(path), object_pairs_hook=pairs)


def _new(path, value):
    data = value if isinstance(value, bytes) else json.dumps(
        value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode("utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def _replace(path, value):
    if os.path.lexists(path):
        _read(path)
    temporary = path.with_name(".connection-" + secrets.token_hex(16))
    _new(temporary, value)
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def _lock(workspace):
    work = workspace / "work"
    if work.resolve() != work or not work.is_dir():
        raise ValueError("ordinary workspace/work directory required")
    fd = os.open(work / ".resolve-connection.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("unsafe connection lock")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def _requests(queue):
    """Read without get_response(): inspecting must not publish timeout records."""
    rows = []
    names = os.listdir(queue._fd)
    if len(names) > 4096:
        raise ValueError("connection record count exceeds limit")
    for name in sorted(names):
        if not name.startswith("request-"):
            continue
        if not re.fullmatch(r"request-[0-9a-f]{32}\.json", name):
            raise ValueError("invalid connection request filename")
        request = queue._request(queue._read(name))
        if name != "request-" + request["request_id"] + ".json":
            raise ValueError("request filename does not match record")
        response = queue._response(request)
        started = queue._started(request)
        rows.append({"id": request["request_id"], "action": request["payload"]["action"],
                     "started": started is not None, "expires_at": request["expires_at"],
                     "status": response["status"] if response else "pending",
                     "recovery_verified": bool(response and response["status"] == "ok"
                         and isinstance(response["result"], dict)
                         and response["result"].get("status") in {"first_assembly_failed_no_project", "source_color_failed_before_claim", "source_color_failed_isolated", "picture_review_failed_readback", "source_color_preduplicate_limited_retired", "music_failed_readback_verified"}
                         and _valid_inspection(response["result"], queue.context)),
                     "verified": bool(response and response["status"] == "ok"
                         and _valid_inspection(response["result"], queue.context)),
                     "completed_at": response["completed_at"] if response else None})
    return rows


def _valid_inspection(value, context):
    if isinstance(value, dict) and value.get('status') == 'music_failed_readback_verified':
        return (value.get('context') == context and value.get('original_outcome') == 'unknown'
                and value.get('original_import_replay_forbidden') is True
                and value.get('native_edits_performed') is False and value.get('execution_authorized') is False
                and value.get('final_film') is False and value.get('current', {}).get('id') == context['timeline_id']
                and isinstance(value.get('candidates'), list) and isinstance(value.get('geometry'), list))
    if isinstance(value, dict) and value.get("status") == "source_color_preduplicate_limited_retired":
        return (value.get("context") == context and value.get("original_outcome") == "unknown"
                and value.get("limited_baseline_verified") is True and value.get("target_duplicate_absent") is True
                and value.get("full_grade_parameters_verified") is False
                and value.get("source_timeline_full_state_verified") is False
                and value.get("recovery_scope") == "independent_fresh_task"
                and value.get("execution_authorized") is False and value.get("final_film") is False
                and value.get("original_preparation_replay_forbidden") is True)
    if isinstance(value, dict) and value.get("status") == "picture_review_failed_readback":
        return (value.get("context") == context and value.get("original_outcome") == "unknown"
                and value.get("execution_authorized") is False and value.get("final_film") is False
                and value.get("original_review_replay_forbidden") is True
                and value.get("picture_review_state") in {"human_review_required", "original_review_receipt_verified"}
                and isinstance(value.get("current"), dict) and value["current"].get("id") == context["timeline_id"]
                and isinstance(value.get("candidates"), list) and isinstance(value.get("geometry"), list))
    if isinstance(value, dict) and value.get("status") == "source_color_failed_isolated":
        return (value.get("context") == context and value.get("parent_unchanged") is True
                and value.get("native_isolation_verified") is True and value.get("original_outcome") == "unknown"
                and value.get("execution_authorized") is False and value.get("final_film") is False
                and value.get("original_preparation_replay_forbidden") is True
                and isinstance(value.get("failed_request_id"), str)
                and re.fullmatch(r"[0-9a-f]{32}", value["failed_request_id"]) is not None)
    if isinstance(value, dict) and value.get("status") == "source_color_failed_before_claim":
        return (value.get("context") == context and value.get("parent_unchanged") is True
                and value.get("claim_absent") is True and value.get("final_film") is False
                and value.get("original_preparation_replay_forbidden") is True
                and isinstance(value.get("failed_request_id"), str)
                and re.fullmatch(r"[0-9a-f]{32}", value["failed_request_id"]) is not None)
    if context["project_id"].startswith("new-task:"):
        if isinstance(value, dict) and value.get("status") == "first_assembly_failed_no_project":
            if (value.get("target_project_absent") is not True
                    or value.get("library_coverage") != "all_folders"
                    or not isinstance(value.get("native_project_names"), list)
                    or value.get("target_project") in value["native_project_names"]
                    or not isinstance(value.get("failed_request_id"), str)
                    or not re.fullmatch(r"[0-9a-f]{32}", value["failed_request_id"])):
                return False
        return (isinstance(value, dict) and value.get("status") in {"first_assembly_ready", "first_assembly_failed_no_project"}
                and value.get("context") == context and value.get("final_film") is False
                and isinstance(value.get("native_context"), dict))
    return (isinstance(value, dict) and value.get("status") == "live_inspected"
            and value.get("success") is not False and "error" not in value
            and value.get("final_film") is False
            and isinstance(value.get("current"), dict)
            and value["current"].get("id") == context["timeline_id"]
            and isinstance(value.get("candidates"), list)
            and isinstance(value.get("geometry"), list))


def _base(workspace):
    return {"format": FORMAT, "workspace": str(workspace), "state": "unconfigured",
            "message": "尚未准备内部连接。", "can_prepare": True, "can_verify": False,
            "can_install": False, "can_cancel": False, "session_id": None, "expires_at": None,
            "last_verified_at": None, "launcher_path": None, "console_command": None,
            "menu_path": None, "plan_path": None, "request_count": 0,
            "unresolved_count": 0}


def _assembly_handoff(workspace, queue, metadata):
    """Prove a finished first assembly; never replay it or claim live readiness."""
    from scripts.openmontage_preview import load_job
    from scripts.resolve_internal_bootstrap import context
    hashes = {}
    def unique(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError('duplicate assembly handoff field')
            value[key] = item
        return value
    def read(path):
        raw = _read(path, 8 * 1024 * 1024)
        hashes[str(path)] = hashlib.sha256(raw).hexdigest()
        return json.loads(raw, object_pairs_hook=unique)
    manifest = read(queue.directory.parent / 'launch_manifest.json')
    binding = manifest['business_binding']
    path, sha = metadata['plan_path'], metadata['plan_sha256']
    if (binding.get('mode') != 'first_assembly' or binding.get('workspace') != str(workspace)
            or binding.get('plan_path') != path or binding.get('plan_sha256') != sha
            or manifest.get('session_directory') != str(queue.directory)
            or manifest.get('session_id') != queue.session_id
            or manifest.get('expected_session_sha256') != queue.session_sha256
            or queue.context != context(path, sha)):
        raise ValueError('assembly handoff startup binding mismatch')
    pins = manifest['expected_code_hashes']
    code_sha = hashlib.sha256('\n'.join(k + ':' + pins[k] for k in sorted(pins)).encode()).hexdigest()
    started = read(queue.directory / 'host-started.json')['details']
    stopped = read(queue.directory / 'host-stopped.json')['details']
    if (stopped.get('status') != 'first_assembly_finished_reconnect_required'
            or stopped.get('cleanup_errors') != [] or stopped.get('last_response_status') != 'ok'
            or any(r.get('startup_manifest_sha256') != code_sha
                   or r.get('business_plan_path') != path or r.get('business_plan_sha256') != sha
                   for r in (started, stopped))):
        raise ValueError('assembly handoff stop provenance mismatch')
    names = sorted(queue.directory.iterdir())
    if len(names) > 4096:
        raise ValueError('assembly handoff session too large')
    for file in names:
        read(file)
    assembled, times = [], []
    expected_names = {'session.json', 'host-started.json', 'host-stopped.json'}
    for file in names:
        if not file.name.startswith('request-'):
            continue
        request = queue._request(queue._read(file.name))
        rid = request['request_id']
        if file.name != 'request-' + rid + '.json':
            raise ValueError('assembly handoff request filename mismatch')
        expected_names.update({file.name, 'started-' + rid + '.json', 'response-' + rid + '.json'})
        response, begun = queue._response(request), queue._started(request)
        payload = request['payload']
        if (response is None or begun is None or response['status'] != 'ok'
                or payload['tool'] != transport.BUSINESS_TOOL
                or payload['params'] != {'plan_path': path, 'plan_sha256': sha}
                or not request['created_at'] <= begun['started_at'] <= response['completed_at']):
            raise ValueError('assembly handoff contains unresolved or foreign work')
        times.append((payload['action'], begun['started_at'], response['completed_at']))
        if payload['action'] == 'assemble':
            assembled.append(response['result'])
        elif (payload['action'] != 'inspect_live' or not isinstance(response['result'], dict)
              or response['result'].get('status') != 'first_assembly_ready'
              or not _valid_inspection(response['result'], queue.context)):
            raise ValueError('assembly handoff contains another operation')
    if {p.name for p in names} != expected_names:
        raise ValueError('assembly handoff contains orphan records')
    if len(assembled) != 1:
        raise ValueError('assembly handoff needs one successful assembly')
    final_start = next(start for action, start, _ in times if action == 'assemble')
    if any(end > final_start for action, _, end in times if action != 'assemble'):
        raise ValueError('assembly was not the final operation')
    artifact_pins = binding['artifact_sha256']
    if not artifact_pins or path not in artifact_pins:
        raise ValueError('assembly handoff artifact pins missing')
    for raw, expected in artifact_pins.items():
        if hashlib.sha256(_read(Path(raw), 8 * 1024 * 1024)).hexdigest() != expected:
            raise ValueError('original assembly artifact changed')
        hashes[raw] = expected
    receipt_path = Path(path).parent / 'resolve-receipt.json'
    receipt_value = read(receipt_path)
    job, plan, receipt = load_job(workspace, path, sha)
    response = assembled[0]
    if (receipt_value != receipt or not isinstance(response, dict)
            or response.get('status') != 'assembled_pending_audio_render'
            or response.get('receipt_path') != str(receipt_path)
            or response.get('project') != receipt['project']
            or response.get('working_timeline') != receipt['working_timeline']
            or type(response.get('shot_count')) is not int or response['shot_count'] != len(plan['shots'])
            or receipt['working_timeline']['id'] == receipt['source_timeline']['id']):
        raise ValueError('assembly handoff receipt mismatch')
    if sorted(queue.directory.iterdir()) != names:
        raise ValueError('assembly handoff session changed')
    for raw, expected in hashes.items():
        if hashlib.sha256(_read(Path(raw), 8 * 1024 * 1024)).hexdigest() != expected:
            raise ValueError('assembly handoff evidence changed')
    return {'origin_session_id': queue.session_id, 'plan_path': path, 'plan_sha256': sha,
            'project_id': receipt['project']['id'], 'timeline_id': receipt['working_timeline']['id'],
            'receipt_sha256': hashes[str(receipt_path)]}


def inspect(workspace):
    workspace = Path(workspace).resolve(strict=True)
    result = _base(workspace)
    try:
        config = transport._config(workspace, verify_client=False)
        if config is None:
            return result
        with FileQueue.open(config["session_directory"]) as queue:
            queue.verify_session(config["session_sha256"])
            result["session_id"] = queue.session_id
            rows = _requests(queue)
            result["request_count"] = len(rows)
            started, stopped = queue.get_host_record("started"), queue.get_host_record("stopped")
            cancelled = queue.get_host_record("cancelled")
            now = time.time()
            # Any started request without a terminal response remains unresolved,
            # including after host stop. Do not turn it into a fresh operation.
            unresolved = [row for row in rows if row["status"] == "unknown"
                          or (row["started"] and row["status"] == "pending")]
            pending = [row for row in rows if row["status"] == "pending"
                       and row["expires_at"] > now]
            result["unresolved_count"] = len(unresolved)
            expiry = None
            if started:
                lifetime = started["details"]
                expiry = lifetime.get("expires_at")
                begin = lifetime.get("started_at")
                if (type(expiry) not in (float, int) or type(begin) not in (float, int)
                        or not math.isfinite(expiry) or not math.isfinite(begin)
                        or begin > now or expiry <= begin):
                    raise ValueError("invalid host lifetime")
                result["expires_at"] = expiry
            safe_terminal = stopped is not None or cancelled is not None or (expiry is not None and now >= expiry)
            result["can_prepare"] = bool(safe_terminal and not unresolved and not pending)
            if unresolved:
                result.update(state="outcome_unknown",
                    message="存在已开始但结果未确认的请求。请核对原任务回执；不能自动重试或更换会话。")
            elif cancelled:
                result.update(state="cancelled", message="未启动的连接已取消，可以准备新连接。")
            elif stopped:
                result.update(state="stopped", message="内部会话已停止。可以为当前任务准备新连接。")
            elif expiry is not None and now >= expiry:
                result.update(state="expired", message="内部会话已到期。旧回执保留，可以准备新连接。")
            elif pending:
                result.update(state="busy", message="正在等待 Resolve 处理请求；不要重复提交。")
            elif started:
                result.update(state="awaiting_verification", can_verify=True,
                              message="会话已启动，尚需核对当前 Resolve 项目与时间线。")
                checks = [r for r in rows if r["action"] == "inspect_live" and r["verified"]]
                if checks:
                    result["last_verified_at"] = max(r["completed_at"] for r in checks)
                    result.update(state="verified",
                        message="已核验本会话的项目与时间线。上次核验不保证 Resolve 此刻仍响应；可重新核验。")
                    if queue.context["project_id"].startswith("new-task:"):
                        result["message"] = "新任务首次执行连接已核验；尚未创建项目或剪辑。请返回工作台确认执行，完成后重新连接工作副本。"
            else:
                result.update(state="waiting_start", can_cancel=not rows,
                    message="连接文件已准备，请在 Resolve 内启动，再核验连接。")
            metadata = queue.directory.parent / "connection.json"
            if metadata.exists():
                data = _json(metadata)
                if (not isinstance(data, dict) or set(data) != {
                        "format", "session_id", "session_sha256", "plan_path",
                        "plan_sha256", "launcher_sha256"}
                        or data["format"] != FORMAT
                        or data.get("session_sha256") != config["session_sha256"]
                        or data.get("session_id") != queue.session_id):
                    raise ValueError("connection metadata binding mismatch")
                launcher = queue.directory.parent / "console_launcher.py"
                if hashlib.sha256(_read(launcher)).hexdigest() != data["launcher_sha256"]:
                    raise ValueError("connection launcher changed")
                result.update(plan_path=data["plan_path"], launcher_path=str(launcher),
                    console_command=_console_command(launcher), menu_path=str(_menu_path()),
                    can_install=result["state"] == "waiting_start")
                if (stopped and not cancelled and not unresolved and not pending
                        and stopped['details'].get('status') == 'first_assembly_finished_reconnect_required'):
                    result['assembly_handoff'] = _assembly_handoff(workspace, queue, data)
            recovery_origin = queue.directory.parent / "recovery-origin.json"
            if os.path.lexists(recovery_origin):
                from scripts.resolve_internal_bootstrap import failed_binding
                origin = _json(recovery_origin)
                metadata_value = _json(queue.directory.parent / "connection.json")
                origin_binding = failed_binding(workspace, metadata_value["plan_path"], metadata_value["plan_sha256"], origin,
                    lambda path: _read(path, 8 * 1024 * 1024))
                recovered = []
                for row in rows:
                    if row["action"] == "inspect_live" and row["recovery_verified"]:
                        response = queue._read("response-" + row["id"] + ".json")
                        if response["result"].get("failed_request_id") == origin_binding["failed_request_id"]:
                            recovered.append(row)
                if recovered and stopped and not unresolved and not pending:
                    if origin_binding.get('mode') == 'failed_music_readback':
                        from scripts.resolve_music_recovery import validate_recovery
                        for row in recovered:
                            validate_recovery(origin_binding, queue._read('response-' + row['id'] + '.json')['result'])
                    if origin_binding.get("mode") == "failed_source_color_postclaim_readback":
                        from scripts.resolve_source_color_postclaim import validate_retirement
                        for row in recovered:
                            validate_retirement(origin_binding, queue._read("response-" + row["id"] + ".json")["result"])
                    if origin_binding.get("mode") == "failed_source_color_readback":
                        retired = Path(metadata_value["plan_path"]).parent / ("source-color-failed-preparation-" + origin_binding["failed_request_id"] + ".json")
                        retired_value = _json(retired)
                        if (retired_value.get("prepared_receipt_path") != origin_binding["prepared_receipt_path"]
                                or retired_value.get("prepared_sha256") != origin_binding["prepared_sha256"]
                                or retired_value.get("plan_sha256") != origin_binding["plan_sha256"]
                                or retired_value.get("origin") != origin_binding["origin"]
                                or retired_value.get("failed_request_id") != origin_binding["failed_request_id"]
                                or any(queue._read("response-" + row["id"] + ".json")["result"] != retired_value
                                       for row in recovered)
                                or not _valid_inspection(retired_value, queue.context)):
                            raise ValueError("failed preparation retirement is not durable")
                    if origin_binding.get("mode") == "failed_source_color_preduplicate_readback":
                        from scripts.resolve_source_color_preduplicate import validate_retirement
                        for row in recovered:
                            validate_retirement(origin_binding, queue._read("response-" + row["id"] + ".json")["result"],
                                                lambda path: _read(path, 8 * 1024 * 1024))
                    if origin_binding.get("mode") == "failed_picture_review_readback":
                        from scripts.resolve_picture_review_recovery import validate_retirement
                        for row in recovered:
                            validate_retirement(origin_binding, queue._read("response-" + row["id"] + ".json")["result"],
                                                lambda path: _read(path, 8 * 1024 * 1024))
                    result.update(state="verified", can_prepare=True, can_verify=False,
                        last_verified_at=max(r["completed_at"] for r in recovered),
                        message="只读核对完成：首次执行没有留下目标项目，旧失败记录保留。请新建任务，不要重试旧计划。")
                    if origin_binding.get("mode") == "failed_source_color_preduplicate_readback":
                        result["recovery_scope"] = "independent_fresh_task"
                        result["message"] = "已按有限基线只读核对父时间线，未发现目标调色副本；未证明全部历史 grade 参数或原始时间线全量状态。旧 claim、未知请求和准备永久保留；仅允许独立新任务，禁止重放。"
                    if origin_binding.get("mode") == "failed_picture_review_readback":
                        result["message"] = "画面审片提交失败的只读核对已完成；旧未知请求保留且禁止重放。可以为同一任务准备新连接；仍需重新确认当前画面审片状态。"
                        result["picture_review_state"] = queue._read("response-" + recovered[-1]["id"] + ".json")["result"]["picture_review_state"]
                    if origin_binding.get('mode') == 'failed_music_readback':
                        result['message'] = '已核对原请求实际追加的单条配乐，独立恢复记录已保存；旧未知请求保留并禁止重放。可重新连接同一任务，继续导出与播放听审。'
                    if origin_binding.get("mode") == "failed_source_color_readback":
                        result["message"] = "只读核对完成：调色在执行占用记录前失败，父时间线未变。原准备回执已停用；请重新连接并生成新的调色准备，旧失败记录保留。"
                    if origin_binding.get("mode") == "failed_source_color_postclaim_readback":
                        result["recovery_scope"] = "independent_fresh_task"
                        result["message"] = "只读隔离核验完成：父时间线未变，失败副本和未知请求已保留并停用。只允许独立新任务，不重放旧调色。"
                else:
                    result["can_prepare"] = False
                    if cancelled or stopped:
                        result["unresolved_count"] = max(1, result["unresolved_count"])
            if config["client_code_sha256"] != transport.client_code_sha256():
                result.update(state="code_changed", can_verify=False, can_install=False,
                    message="候选软件代码与旧会话不一致。旧会话停止且无未决请求后，才能准备新连接。")
            return result
    except (ValueError, OSError, KeyError, TypeError) as error:
        result.update(state="invalid", can_prepare=False, can_verify=False, can_install=False,
                      message="连接记录不能安全核验：" + str(error)[:240])
        return result


def _console_command(launcher):
    return "exec(compile(open(" + repr(str(launcher)) + ", encoding='utf-8').read(), " + repr(str(launcher)) + ", 'exec'))"


def _menu_path():
    return Path.home() / "Library/Application Support/Blackmagic Design/DaVinci Resolve/Fusion/Scripts/Utility" / MENU_NAME


def _host(workspace):
    path = workspace / "scripts/resolve_internal_host.py"
    source = _read(path, 8 * 1024 * 1024)
    spec = importlib.util.spec_from_file_location("_montage_connection_host", path)
    module = importlib.util.module_from_spec(spec)
    exec(compile(source, str(path), "exec"), module.__dict__)
    return module


def _runtime(workspace):
    try:
        value = _json(workspace / "work" / RUNTIME)
    except FileNotFoundError:
        raise ValueError("尚未登记 Resolve 内部 Python 依赖；请先完成本机连接环境配置，未创建会话。") from None
    if not isinstance(value, dict) or set(value) != {"format", "dependency_directory", "inspector_python"} or value["format"] != FORMAT:
        raise ValueError("请先配置已验证的 Resolve 内部 Python 依赖。")
    directory = Path(value["dependency_directory"])
    if (not directory.is_absolute() or directory.resolve() != directory or not directory.is_dir()
            or not directory.is_relative_to(workspace / "work")):
        raise ValueError("internal dependency directory must remain in workspace/work")
    transport._checked_inspector_python(value["inspector_python"])
    return value


def prepare(workspace, plan_path, plan_sha256, *, recover_failed=False):
    from scripts.resolve_task_backend import require_legacy
    require_legacy(workspace, plan_path, plan_sha256)
    workspace = Path(workspace).resolve(strict=True)
    with _lock(workspace), host_instance(workspace):
        before = inspect(workspace)
        if not before["can_prepare"] and not recover_failed:
            raise ValueError(before["message"])
        from scripts.openmontage_preview import load_job
        if not recover_failed and before.get("recovery_scope") == "independent_fresh_task":
            from scripts.resolve_internal_bootstrap import load_fresh_plan
            load_fresh_plan(workspace, plan_path, plan_sha256)
        runtime = _runtime(workspace)
        host = _host(workspace)
        if recover_failed:
            from scripts.resolve_internal_bootstrap import failed_binding
            config = transport._config(workspace, verify_client=False)
            if config is None:
                raise ValueError("no failed connection to inspect")
            origin = {k: config[k] for k in ("session_directory", "session_sha256")}
            retained_origin = Path(origin["session_directory"]).parent / "recovery-origin.json"
            if retained_origin.exists():
                with FileQueue.open(origin["session_directory"]) as previous:
                    if (previous.get_host_record("stopped") is None
                            and previous.get_host_record("cancelled") is None):
                        raise ValueError("stop the previous readback session first")
                origin = _json(retained_origin)
            binding = failed_binding(workspace, plan_path, plan_sha256, origin, host._read_source)
        else:
            binding = host.prepare_business_binding(str(workspace), plan_path, plan_sha256)
        if binding.get("mode") in {"first_assembly", "failed_first_assembly_readback"}:
            from scripts.resolve_internal_bootstrap import context as new_context
            context = new_context(plan_path, plan_sha256)
        else:
            _, _, receipt = load_job(workspace, plan_path, plan_sha256)
            context = {"project_id": receipt["project"]["id"], "timeline_id": receipt["working_timeline"]["id"]}
        host.verify_business_binding(binding, context)
        pins = host.startup_code_hashes()
        folder = workspace / "work" / ("resolve-connection-" + secrets.token_hex(16))
        folder.mkdir(mode=0o700)
        with FileQueue.create(folder / "session", context=context,
                allowlist={transport.BUSINESS_TOOL: (["inspect_live"] if recover_failed else ["inspect_live", "assemble"] if binding.get("mode") == "first_assembly" else sorted(set(transport._ACTION_KEYS) - {"assemble"}))},
                max_bytes=16 * 1024 * 1024, max_ttl=1800) as queue:
            manifest = {"session_directory": str(queue.directory), "session_id": queue.session_id,
                "expected_session_sha256": queue.session_sha256, "expected_code_hashes": pins,
                "host_path": str(workspace / "scripts/resolve_internal_host.py"),
                "dependency_directory": runtime["dependency_directory"], "business_binding": binding,
                "inspector_python": runtime["inspector_python"]}
            if recover_failed:
                _new(folder / "recovery-origin.json", origin)
            manifest_path = folder / "launch_manifest.json"
            _new(manifest_path, manifest)
            launcher = _launcher(manifest_path, hashlib.sha256(_read(manifest_path)).hexdigest())
            _new(folder / "console_launcher.py", launcher.encode("utf-8"))
            _new(folder / "connection.json", {"format": FORMAT, "session_id": queue.session_id,
                "session_sha256": queue.session_sha256, "plan_path": plan_path,
                "plan_sha256": plan_sha256, "launcher_sha256": hashlib.sha256(launcher.encode("utf-8")).hexdigest()})
            config = {"format": "resolve-internal-transport-1", "session_directory": str(queue.directory),
                      "session_sha256": queue.session_sha256, "client_code_sha256": transport.client_code_sha256()}
            # Only terminal sessions may be replaced; their files stay intact.
            if before != inspect(workspace):
                raise ValueError("connection changed during preparation; new files retained, binding not switched")
            _replace(workspace / "work" / transport.CONFIG_FILENAME, config)
        return inspect(workspace)


def _launcher(path, digest):
    # No SDK lookup, shell, network listener, arbitrary request code or replay.
    return f'''# Montage generated internal connection launcher v1
import hashlib, importlib.util, json, os, pathlib, stat
def _montage_read(path, digest):
    p = pathlib.Path(path)
    if p.resolve() != p: raise ValueError("symlink launcher source refused")
    fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022 or info.st_size > 8388608:
            raise ValueError("unsafe launcher source")
        with os.fdopen(fd, "rb", closefd=False) as h: data = h.read(8388609)
        if hashlib.sha256(data).hexdigest() != digest: raise ValueError("launcher source changed")
        return data
    finally: os.close(fd)
def _montage_start(native_resolve, native_bmd):
    if native_resolve is None or native_bmd is None:
        raise ValueError("请在 Resolve 的 Py3 控制台运行，保留 resolve 和 bmd 原生对象")
    c = json.loads(_montage_read({str(path)!r}, {digest!r}))
    source = _montage_read(c["host_path"], c["expected_code_hashes"][c["host_path"]])
    spec = importlib.util.spec_from_file_location("_montage_native_connection", c["host_path"])
    module = importlib.util.module_from_spec(spec)
    exec(compile(source, c["host_path"], "exec"), module.__dict__)
    return module.run_host(native_resolve, native_bmd, session_directory=c["session_directory"],
        expected_session_sha256=c["expected_session_sha256"], expected_code_hashes=c["expected_code_hashes"],
        dependency_directory=c["dependency_directory"], business_binding=c["business_binding"],
        inspector_python=c["inspector_python"], lifetime_seconds=3600, max_requests=48, poll_interval_ms=100)
_montage_result = _montage_start(globals().get("resolve"), globals().get("bmd"))
print("Montage internal session:", _montage_result.get("status"))
'''


def install_menu(workspace):
    """Install only our generated launcher, with no-clobber ownership proof."""
    raise ValueError('旧 MCP 已停用；无需安装历史连接菜单。')
    workspace = Path(workspace).resolve(strict=True)
    with _lock(workspace):
        state = inspect(workspace)
        if not state["can_install"]:
            raise ValueError(state["message"])
        target = _menu_path()
        ownership = workspace / "work/resolve-internal-menu.json"
        if target.exists():
            previous = _json(ownership)
            if (not isinstance(previous, dict) or set(previous) != {"path", "sha256"}
                    or previous.get("path") != str(target)
                    or previous.get("sha256") != hashlib.sha256(_read(target)).hexdigest()):
                raise ValueError("已有同名 Resolve 脚本不属于本软件，未覆盖。")
        for parent in (target.parent, *target.parent.parents):
            if parent.is_symlink():
                raise ValueError("script menu directory contains symlink")
        target.parent.mkdir(parents=True, exist_ok=True)
        source = _read(Path(state["launcher_path"]))
        _replace(target, source)
        _replace(ownership, {"path": str(target), "sha256": hashlib.sha256(source).hexdigest()})
        return inspect(workspace)


async def verify(workspace, plan_path, plan_sha256):
    raise ValueError('旧 MCP 已停用；请使用官方连接核对任务。')
    workspace = Path(workspace).resolve(strict=True)
    state = inspect(workspace)
    if not state["can_verify"]:
        raise ValueError(state["message"])
    result = await transport.maybe_execute_internal_business(workspace, "inspect_live",
        {"plan_path": plan_path, "plan_sha256": plan_sha256})
    config = transport._config(workspace)
    with FileQueue.open(config["session_directory"]) as queue:
        valid = _valid_inspection(result, queue.context)
    if not valid:
        raise ValueError("内部连接未返回有效核验结果")
    return inspect(workspace)


def cancel_prepared(workspace):
    workspace = Path(workspace).resolve(strict=True)
    with _lock(workspace), host_instance(workspace):
        state = inspect(workspace)
        if not state["can_cancel"]:
            raise ValueError("只能取消尚未启动且没有请求的连接；运行中的会话请在 Resolve 中停止。")
        config = transport._config(workspace, verify_client=False)
        with FileQueue.open(config["session_directory"]) as queue:
            queue.verify_session(config["session_sha256"])
            if queue.get_host_record("started") is not None or _requests(queue):
                raise ValueError("会话已开始，未取消")
            queue.publish_host_record("cancelled", {"cancelled_at": time.time()})
        return inspect(workspace)
