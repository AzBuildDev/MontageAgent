"""Official navigation of a proven assembly or completed/recovered color child.

The initial accepted assembly and sealed recovered color child have separate
provenance checks. Navigation grants no editing, grading or picture approval.
Every failure leaves any native session or active write in place; no retry.
"""
from __future__ import annotations

import os
from contextlib import ExitStack
from pathlib import Path
import stat
import uuid

from scripts.resolve_internal_instance import host_instance, ACTIVE_NATIVE_WRITE, OFFICIAL_NATIVE_SESSION
from scripts.resolve_navigation_binding import prepare_navigation_binding, _check_sources
from scripts.resolve_navigation_journal import NavigationWriteJournal
from scripts.resolve_navigation_native_io import NavigationNativeIO
from scripts.resolve_navigation_state import run_navigation_flow
from scripts.resolve_navigation_verifier import verify_navigation_prefix, _stable_read, _journal_names
from scripts.resolve_official_mcp import OfficialMCP
from scripts.resolve_production_backend import _event


class _GuardedNavigation:
    def __init__(self, journal, io, proof, read=None):
        self.journal, self.io, self.proof = journal, io, proof
        self.read=read
        self.sources = dict(proof.sources)
        self.anchors = dict(getattr(proof, 'anchors', {}))
        self.source_stamps = self._source_stamps()
        self.anchor_stamps = self._stamps(self.anchors)
        proof._check_anchors()
        _check_sources(proof)
        if self._source_stamps() != self.source_stamps or self._stamps(self.anchors) != self.anchor_stamps:
            raise ValueError('navigation source or provenance changed while establishing baseline')

    def _source_stamps(self):
        return self._stamps(self.sources)

    def _stamps(self, paths):
        stamps = {}
        for path in paths:
            try:
                info = Path(path).lstat()
            except (FileNotFoundError, NotADirectoryError) as error:
                if path in self.sources:
                    raise ValueError('找不到任务素材：' + path + '。请连接原素材所在的硬盘，并确认文件仍在原位置。') from error
                raise ValueError('navigation provenance evidence is missing') from error
            except PermissionError as error:
                if path in self.sources:
                    raise ValueError('无法读取任务素材：' + path + '。请检查硬盘访问权限。') from error
                raise ValueError('navigation provenance evidence is not accessible') from error
            if not stat.S_ISREG(info.st_mode):
                raise ValueError('navigation source media is not a regular file')
            stamps[path] = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_mode)
        return stamps

    def check(self):
        if self.read is not None and not os.path.lexists(self.journal.active):
            from scripts.resolve_color_file_read import validate_file_read
            validate_file_read(self.read,self.journal.workspace,self.journal.job.name,self.journal.binding['plan_sha256'])
        if (getattr(self.proof, 'anchors', {}) != self.anchors
                or self._stamps(self.anchors) != self.anchor_stamps):
            raise ValueError('navigation provenance evidence identity changed')
        if self.proof.sources != self.sources or self._source_stamps() != self.source_stamps:
            raise ValueError('navigation source media identity changed')
        self.journal._check_session()
        self.journal._check_anchors()

    def check_source_bytes(self):
        self.check()
        self.proof._check_anchors()
        _check_sources(self.proof)
        self.check()

    async def observe(self):
        self.check(); value = await self.io.observe(); self.check()
        return value

    async def dispatch_step(self, action, params, observation):
        self.check()
        try:
            result = await self.journal.dispatch_step(action, params, observation)
            self.check()
            return result
        except BaseException as error:
            if self.journal.pending is not None and not self.journal.unknown:
                try: await self.journal.mark_unknown(self.journal.pending['token'], error)
                except Exception: pass
            raise

    async def commit_step(self, token, after):
        self.check(); await self.journal.commit_step(token, after); self.check()

    async def mark_unknown(self, token):
        await self.journal.mark_unknown(token)


def _sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try: os.fsync(fd)
    finally: os.close(fd)


def _journal_hashes(directory):
    names = _journal_names(directory)
    hashes = {name: _stable_read(directory/name)[1] for name in names}
    if _journal_names(directory) != names:
        raise ValueError('navigation journal inventory changed while anchoring')
    return hashes


async def navigate_existing_assembly(workspace, plan_path, digest):
    """Execute one navigation with durable authority and independent readback.

    A successful result proves only the navigation, not visual or film approval.
    The public working-copy command supplies the exact bound job plan.
    """
    workspace, plan_path = Path(workspace), Path(plan_path)
    with host_instance(workspace) as host, ExitStack() as reads:
        if (workspace.resolve(strict=True) != workspace or plan_path.resolve(strict=True) != plan_path
                or plan_path.parent.parent != workspace/'work'):
            raise ValueError('navigation requires an exact workspace task')
        directory = plan_path.parent/('native-official-navigation-'+uuid.uuid4().hex)
        directory.mkdir(mode=0o700)
        binding, proof = prepare_navigation_binding(workspace, plan_path, digest, directory)
        _event(directory/'binding.json', binding)
        from scripts.resolve_recovered_timeline_backend import RecoveredTimelineBackend
        from scripts.resolve_color_file_read import navigation_basis_read
        read=None
        if isinstance(proof,RecoveredTimelineBackend):
            read=reads.enter_context(navigation_basis_read(workspace,plan_path.parent,digest,directory,proof,host))
        options={} if read is None else {'_lease':read}
        client = None
        session = workspace/'work'/OFFICIAL_NATIVE_SESSION
        active = workspace/'work'/ACTIVE_NATIVE_WRITE
        try:
            client = await OfficialMCP().__aenter__()
            _event(session, {'format':'montage-official-native-session-1', 'job_id':binding['job_id'],
                'plan_sha256':digest, 'journal_directory':str(directory), 'owner_pid':os.getpid()})
            if read is not None:
                from scripts.resolve_color_file_read import validate_file_read
                validate_file_read(read,workspace,plan_path.parent.name,digest)
            io = NavigationNativeIO(client)
            journal = NavigationWriteJournal(workspace, plan_path.parent, directory, binding,
                snapshot=io.snapshot, observe=io.observe, send=io.send)
            backend = _GuardedNavigation(journal, io, proof, read=read)
            journal.dispatch_guard = backend.check
            result = await run_navigation_flow(backend, binding['project'], binding['timeline'], binding['source_timeline_id'])
            backend.check()
            journal_hashes = _journal_hashes(directory)
            checked = verify_navigation_prefix(workspace, plan_path.parent, directory, **options)
            if not checked['recorded_sequence_complete'] or os.path.lexists(active):
                raise ValueError('navigation journal is incomplete or has active authority')
            if _journal_hashes(directory) != journal_hashes:
                raise ValueError('navigation journal changed while anchoring')
            last, _ = _stable_read(directory/f'operation-{journal.number:04d}.verified.json')
            observation = await backend.observe()
            snapshot = await io.snapshot()
            backend.check()
            if observation != last['navigation_readback'] or snapshot != last['native_readback']:
                raise ValueError('navigation changed before session close')
            backend.check_source_bytes()
            session_value, session_sha = _stable_read(session)
            if session_value.get('owner_pid') != os.getpid():
                raise ValueError('navigation session owner changed')
            await client.close(); client = None
            backend.check_source_bytes()
            if (_stable_read(session)[1] != session_sha or os.path.lexists(active)
                    or verify_navigation_prefix(workspace, plan_path.parent, directory, **options) != checked
                    or _journal_hashes(directory) != journal_hashes):
                raise ValueError('navigation evidence changed while closing the client')
            retired = directory/'retired-authority.json'
            if os.path.lexists(retired): raise ValueError('navigation authority already retired')
            os.rename(session, retired)
            try:
                _sync_dir(directory); _sync_dir(session.parent)
                if _stable_read(retired)[1] != session_sha:
                    raise ValueError('retired navigation authority differs')
                closed=verify_navigation_prefix(workspace,plan_path.parent,directory)
                if not closed['recorded_sequence_complete'] or not closed['retired_session_record_present']:
                    raise ValueError('closed navigation requires its independent lineage proof')
            except BaseException:
                if not os.path.lexists(session) and os.path.lexists(retired):
                    try: os.rename(retired,session)
                    except OSError: pass
                raise
            return dict(result, journal_directory=str(directory), visual_verified=False, final_film=False)
        finally:
            if client is not None:
                # Closing the transport is not evidence that Resolve-side work
                # stopped. The session marker remains on every failure.
                await client.close()
