"""One fresh grade/clock diagnostic while preserving unknown capture authority.

The two fixed exports do not edit the timeline. This module cannot retire the
original markers, retry capture, change a grade, or publish picture approval.
"""
from __future__ import annotations
import asyncio
import fcntl
import os
from pathlib import Path
import stat
import uuid

from scripts.resolve_recovery_environment import inspect_recovery_environment
from scripts.resolve_navigation_verifier import _stable_read
from scripts.resolve_navigation_binding import _check_sources
from scripts.resolve_recovered_timeline_backend import RecoveredGradeCheckpointBackend
from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE, OFFICIAL_NATIVE_SESSION
from scripts.resolve_production_actions import compile_production_action
from scripts.resolve_production_backend import _event, _sha, _drp_artifact, operation_failure_evidence
from scripts.resolve_official_mcp import OfficialMCP, OFFICIAL_BINARY
from scripts.resolve_internal_transport import client_code_sha256
from scripts.resolve_backend import canonical
import hashlib
import math


def _dispatch_matches(prepared,dispatched):
    if type(prepared) is not dict or type(dispatched) is not dict:return False
    return (set(dispatched)==set(prepared)|{'dispatched_at'}
        and type(dispatched.get('dispatched_at')) in (int,float)
        and math.isfinite(dispatched['dispatched_at']) and dispatched['dispatched_at']>0
        and {k:v for k,v in dispatched.items() if k!='dispatched_at'}==prepared)


class PendingProofExports:
    """Caller holds the lock; this adapter permits exactly grade then clock."""
    def __init__(self, backend, directory, client, expected, authority_hashes):
        self.backend=backend;self.directory=Path(directory);self.client=client;self.expected=expected
        self.authority_hashes=dict(authority_hashes);self.code_sha=client_code_sha256();self.binary_sha=_sha(OFFICIAL_BINARY)
        self.sequence=0;self.unknown=False;self.anchors={};self._exporting=False
        self.sources=dict(backend.sources);self.source_stamps=self._source_stamps()
        self.verify_sources()
        if self._source_stamps()!=self.source_stamps:raise ValueError('pending proof sources changed while binding')

    def _source_stamps(self):
        result={}
        for name in self.sources:
            path=Path(name);info=path.lstat()
            if not stat.S_ISREG(info.st_mode) or path.resolve(strict=True)!=path:
                raise ValueError('pending proof source is not a canonical regular file')
            result[name]=(info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns)
        return result

    def verify_sources(self):
        _check_sources(self.backend)

    def check(self):
        self.backend._check_anchors()
        if (any(_stable_read(Path(p))[1]!=h for p,h in self.authority_hashes.items())
                or self.backend.sources!=self.sources or self._source_stamps()!=self.source_stamps
                or any(_sha(Path(p))!=h for p,h in self.anchors.items())
                or client_code_sha256()!=self.code_sha or _sha(OFFICIAL_BINARY)!=self.binary_sha):
            raise ValueError('pending proof authority, inputs or code changed')

    def record(self,path,value):
        _event(path,value)
        stored,digest=_stable_read(path)
        expected=hashlib.sha256(canonical(value)).hexdigest()
        if stored!=value or digest!=expected:raise ValueError('pending proof record changed while publishing')
        self.anchors[str(path)]=expected

    def artifact_file(self,path,limit):
        info=path.lstat()
        if (path.resolve(strict=True)!=path or not stat.S_ISREG(info.st_mode)
                or info.st_uid!=os.getuid() or info.st_nlink!=1 or not 0<info.st_size<=limit):
            raise ValueError('pending proof artifact is not an owned bounded regular file')
        return (info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns)

    def clock_inputs(self):
        """Default capture diagnostics contain only their bound picture sources."""
        return self.expected['structure'], self.backend.media, {}

    async def snapshot(self):
        self.check()
        _,script,_=compile_production_action('production','snapshot',self.backend._snapshot_params(),self.backend.expected_context)
        result=await self.client._fixed_script(script)
        self.check()
        if (type(result) is not dict or set(result)!={'context','value'}
                or canonical(result['context'])!=canonical(self.backend.expected_context)
                or canonical(result['value'])!=canonical(self.expected)):
            raise ValueError('pending proof native state changed')
        return result['value']

    async def export(self, kind):
        if self._exporting:raise ValueError('another pending proof export is in progress')
        self._exporting=True
        try:return await self._export(kind)
        finally:self._exporting=False

    async def _export(self, kind):
        if self.unknown or (self.sequence,kind) not in {(0,'grade'),(1,'clock')}:
            raise ValueError('pending proof permits one grade then one source-clock export')
        await self.snapshot();await self.snapshot();self.check()
        tool,action=('project_manager','export_recovery_project') if kind=='grade' else ('timeline','export')
        target=self.directory/('CurrentGradeReadback.drp' if kind=='grade' else 'SourceClock.fcpxml')
        if self.directory.resolve(strict=True)!=self.directory or os.path.lexists(target):
            raise ValueError('pending proof output must be new and canonical')
        params=({'name':self.backend.receipt['project']['name'],'path':str(target),
                 'expected_project_id':self.backend.owned_project_id} if kind=='grade'
                else {'path':str(target),'format':'fcpxml'})
        _,script,template=compile_production_action(tool,action,params,self.backend.expected_context,preflight=self.expected)
        number=self.sequence+1;prefix=self.directory/f'operation-{number:04d}'
        record={'format':'montage-pending-recovery-export-1','job_id':self.backend.job.name,
            'plan_sha256':self.backend.digest,'operation_id':prefix.name,'tool':tool,'action':action,
            'params':params,'template_sha256':template,'preflight':self.expected,
            'authority_sha256':self.authority_hashes,'client_code_sha256':self.code_sha,
            'official_binary_sha256':self.binary_sha}
        self.record(prefix.with_suffix('.prepared.json'),record)
        local=prefix.with_suffix('.diagnostic-authority.json');self.record(local,record)
        try:
            self.check();self.record(prefix.with_suffix('.dispatched.json'),record)
            response=await self.client._fixed_script(script)
            after=await self.snapshot();self.record(prefix.with_suffix('.observed.json'),{'response':response,'snapshot':after})
            ack=({'success':True,'project_id':self.backend.owned_project_id,'with_stills_and_luts':True}
                 if kind=='grade' else {'success':True,'export_type':'EXPORT_FCPXML_1_10','export_subtype':'EXPORT_NONE'})
            if canonical(response)!=canonical({'value':ack,'context':self.backend.expected_context}):
                raise ValueError('pending proof export acknowledgement differs')
            leaf=target/'Info.fcpxml' if kind=='clock' and target.is_dir() else target
            limit=128*1024*1024 if kind=='grade' else 8*1024*1024
            previous=None
            for _ in range(30):
                self.check()
                try:current=self.artifact_file(leaf,limit)
                except FileNotFoundError:current=None
                if current is not None and current==previous:break
                previous=current;await asyncio.sleep(.1)
            else:raise ValueError('pending proof artifact did not settle')
            if kind=='grade':
                from scripts.resolve_color_checkpoint import verify_color_checkpoint
                artifact=_drp_artifact(target,self.backend.owned_project_id)
                proof=verify_color_checkpoint(self.backend.workspace,
                    checkpoint={'path':str(target),'sha256':artifact['sha256']},**self.backend.grade_inputs)
                if proof.get('all_grade_bodies_match') is not True:raise ValueError('pending proof grade bodies differ')
            else:
                from scripts.openmontage_source_clock import verify_source_clock, SOURCE_CLOCK_POLICY
                xml=leaf
                xml_stamp=self.artifact_file(xml,8*1024*1024);xml_sha=_sha(xml)
                structure,media,audio_clocks=self.clock_inputs();tracks=structure['tracks']['video']['tracks']
                if len(tracks)!=1:raise ValueError('pending clock requires exactly one video track')
                native=[{'timeline_item_id':r['timeline_item_id'],'source_start':r['source_start'],
                         'source_end':r['native_source_end'],'right_offset':r['right_offset']} for r in tracks[0]['items']]
                ranges=verify_source_clock(xml,self.backend.receipt['shots'],media,structure,
                    self.expected['inspection']['timeline_frame_rate'],native,
                    audio_clock_evidence=audio_clocks)
                if self.artifact_file(xml,8*1024*1024)!=xml_stamp or _sha(xml)!=xml_sha:
                    raise ValueError('pending proof source-clock artifact changed during verification')
                artifact={'path':str(xml),'sha256':xml_sha,'format':'fcpxml'}
                proof={'policy':SOURCE_CLOCK_POLICY,'ranges':ranges,'shot_count':len(ranges),'picture_approved':False}
                if audio_clocks:proof['audio_sample_clocks']=audio_clocks
            self.anchors[artifact['path']]=artifact['sha256']
            proof_path=self.directory/(kind+'-proof.json');self.record(proof_path,proof)
            await self.snapshot();self.check();self.verify_sources()
            self.record(prefix.with_suffix('.verified.json'),{**record,'status':'verified','response':response,
                'readback':after,'artifact':artifact,'proof_sha256':_sha(proof_path)})
            self.check()
            retired=prefix.with_suffix('.retired-diagnostic-authority.json')
            if os.path.lexists(retired):raise ValueError('pending proof authority already retired')
            authority_sha=self.anchors[str(local)]
            os.rename(local,retired)
            del self.anchors[str(local)];self.anchors[str(retired)]=authority_sha
            fd=os.open(self.directory,os.O_RDONLY|os.O_NOFOLLOW)
            try:os.fsync(fd)
            finally:os.close(fd)
            self.sequence=number
            self.check()
            return artifact,proof
        except BaseException as error:
            self.unknown=True
            _event(prefix.with_suffix('.unknown.json'),{'status':'unknown','failure':operation_failure_evidence(error),
                'automatic_retry_allowed':False})
            raise


async def prepare_pending_recovery_proof(workspace, plan_path, digest):
    """Export one fresh DRP and FCPXML; original capture remains quarantined."""
    from scripts.resolve_recovery_environment import observe_recovery_environment
    workspace,plan_path=Path(workspace),Path(plan_path)
    observation=await observe_recovery_environment(workspace,plan_path,digest)
    lock=workspace/'work/.resolve-internal-host.lock';fd=os.open(lock,os.O_RDWR|os.O_NOFOLLOW|os.O_NONBLOCK)
    try:
        import stat
        info=os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid() or info.st_nlink!=1 or info.st_mode&0o077):
            raise ValueError('unsafe pending proof lock')
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        paths={name:workspace/'work'/name for name in (ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION)}
        active,active_sha=_stable_read(paths[ACTIVE_NATIVE_WRITE]);session,session_sha=_stable_read(paths[OFFICIAL_NATIVE_SESSION])
        hashes={str(paths[ACTIVE_NATIVE_WRITE]):active_sha,str(paths[OFFICIAL_NATIVE_SESSION]):session_sha}
        if (observation['authority_sha256']!={'active':active_sha,'session':session_sha}
                or observation['job_id']!=plan_path.parent.name or observation['plan_sha256']!=digest
                or observation['client_code_sha256']!=client_code_sha256()):
            raise ValueError('pending authority changed before proof preparation')
        backend=RecoveredGradeCheckpointBackend(workspace,str(plan_path),digest)
        if (session.get('journal_directory')!=active.get('journal_directory')
                or active.get('expected_context')!=backend.expected_context):
            raise ValueError('pending proof task or context differs')
        old=Path(active['journal_directory']);claim=old/'post-reboot-proof-claim.json'
        if (old.parent!=backend.job or old.resolve(strict=True)!=old
                or not old.name.startswith('native-official-capture-') or os.path.lexists(claim)):
            raise ValueError('pending proof already claimed or outside the task; no automatic retry')
        retained={}
        for name in ('binding.json','operation-0005.prepared.json','operation-0005.dispatched.json','operation-0005.unknown.json'):
            value,sha=_stable_read(old/name);retained[name]=value;hashes[str(old/name)]=sha
        original=retained['binding.json'];prepared=retained['operation-0005.prepared.json']
        if (original.get('job_id')!=backend.job.name or original.get('plan_sha256')!=digest
                or original.get('purpose')!='capture_picture'
                or prepared.get('operation_id')!='operation-0005' or prepared.get('expected_context')!=backend.expected_context
                or (prepared.get('tool'),prepared.get('action'))!=('timeline','capture_frame')
                or not _dispatch_matches(prepared,retained['operation-0005.dispatched.json'])
                or retained['operation-0005.unknown.json'].get('status')!='unknown'
                or retained['operation-0005.unknown.json'].get('automatic_retry_allowed') is not False
                or os.path.lexists(old/'operation-0005.verified.json')):
            raise ValueError('original pending capture records differ')
        expected=observation['readbacks'][0]
        inspect_recovery_environment(backend.baseline,observation['readbacks'])
        backend._check_scope(expected);backend._check_anchors();_check_sources(backend)
        directory=backend.job/('native-official-post-reboot-proof-'+uuid.uuid4().hex);directory.mkdir(mode=0o700)
        binding={'format':'montage-pending-recovery-proof-binding-1','job_id':backend.job.name,
            'plan_path':str(plan_path),'plan_sha256':digest,'journal_directory':str(directory),
            'original_journal_directory':str(old),'original_authority_sha256':hashes,
            'expected_context':backend.expected_context,'environment_observation':observation,
            'client_code_sha256':client_code_sha256(),'official_binary_sha256':_sha(OFFICIAL_BINARY),
            'original_attempt_retry_allowed':False,'original_authority_retirement_allowed':False}
        _event(directory/'binding.json',binding)
        binding_sha=hashlib.sha256(canonical(binding)).hexdigest()
        if _stable_read(directory/'binding.json')!=(binding,binding_sha):
            raise ValueError('pending proof binding changed while publishing')
        async with OfficialMCP() as client:
            exports=PendingProofExports(backend,directory,client,expected,hashes)
            if exports.code_sha!=binding['client_code_sha256'] or exports.binary_sha!=binding['official_binary_sha256']:
                raise ValueError('pending proof runtime changed while opening the client')
            exports.anchors[str(directory/'binding.json')]=binding_sha
            await exports.snapshot();await exports.snapshot()
            exports.record(claim,{'format':'montage-pending-recovery-proof-claim-1','journal_directory':str(directory),
                'job_id':backend.job.name,'plan_sha256':digest,'owner_pid':os.getpid(),'automatic_retry_allowed':False})
            grade,grade_proof=await exports.export('grade')
            clock,clock_proof=await exports.export('clock')
            exports.check();await exports.snapshot();_check_sources(backend)
        exports.check()
        result={'format':'montage-pending-recovery-proof-result-1',
            'status':'fresh_grade_and_clock_verified_original_capture_unknown',
            'job_id':backend.job.name,'plan_sha256':digest,'journal_directory':str(directory),
            'grade_artifact':grade,'clock_artifact':clock,'native_exports':2,'grade_mutations':0,
            'clip_grade_count':len(grade_proof['grade_bindings']),'clock_shot_count':clock_proof['shot_count'],
            'original_authority_preserved':True,'original_attempt_retry_allowed':False,
            'original_authority_retirement_allowed':False,'picture_approved':False,'final_film':False}
        _event(directory/'business-result.json',result)
        return result
    finally:os.close(fd)
