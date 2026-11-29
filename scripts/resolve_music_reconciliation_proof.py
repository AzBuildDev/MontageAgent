"""Two fixed diagnostic exports for an acknowledged, unreplayed music append.

No operation here retires the original global authority or publishes a music
application. A lost or partial proof stays claimed and cannot export again.
"""
from __future__ import annotations

import copy
import fcntl
import os
from pathlib import Path
import re
import stat
import uuid

from scripts.resolve_backend import canonical
from scripts.resolve_music_reconciliation import (AUDITED_BINARY, Evidence, _digest, _inventory,
    _journal_stamp, music_clock_inputs, verify_unknown_music_prefix)
from scripts.resolve_pending_recovery_proof import PendingProofExports
from scripts.resolve_production_actions import compile_production_action
from scripts.resolve_production_backend import _event, _sha, _drp_artifact, operation_failure_evidence
from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE, OFFICIAL_NATIVE_SESSION
from scripts.resolve_internal_transport import client_code_sha256
from scripts.resolve_official_mcp import OfficialMCP, OFFICIAL_BINARY

CLAIM = 'music-reconciliation-proof-claim.json'
DIRECTORY = r'native-official-music-reconciliation-proof-[0-9a-f]{32}'
SNAPSHOT_PARAMS = {'full':True,'inspection':True,'view':True,'source_color':True,'grades':True,'gallery':True}
# Future code migrations must explicitly audit a previously accepted proof
# runtime before adding its immutable code-set hash here.
AUDITED_PROOF_CODESETS = frozenset({
    # Signed candidate81: both fixed exports and complete closure were saved.
    # Its file-only postflight rejected Resolve's 0777 XML package directory.
    '8142172750cd45722fdc0acd82ef2ab47828c11f760e8aaf14b9516105e0602a',
    # Signed candidate82 completed independent publication and authority
    # retirement, then passed the independent packaged consumer verification.
    'e11395daea6cb55766c57f7489b8595d215bbea7ea03902104775bc94313159c',
    # Signed candidate that verified and published the Mavic 4p soundtrack.
    '4cfd08315342e6fd1d25010f324ba275501f58105b373993a581966b487a4ded',
    # Signed workbench candidate that verified the late append and published the bound track.
    'cd1e6735be3eb6689a27aed19702a907d6680917bbf377434f96f207a5ce880a',
})


def _same(a,b):
    return canonical(a) == canonical(b)


def _stamp(path):
    s=Path(path).lstat()
    if Path(path).resolve(strict=True)!=Path(path) or not stat.S_ISREG(s.st_mode):
        raise ValueError('music proof input is not a canonical regular file')
    return (s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns,s.st_mode,s.st_uid,s.st_nlink)


def _authority_hashes(workspace,prefix):
    return {str(Path(workspace)/'work'/ACTIVE_NATIVE_WRITE):prefix['active_authority_sha256'],
            str(Path(workspace)/'work'/OFFICIAL_NATIVE_SESSION):prefix['session_authority_sha256']}


def _normalized_prefix(workspace,prefix):
    """A historical archive changes file locations, never the original authority."""
    value=copy.deepcopy(prefix)
    # Current media identities protect each live read, while historical proof
    # remains usable after the already-supported external-drive remount.
    value.pop('runtime_source_stamps',None)
    for kind,name in (('active',ACTIVE_NATIVE_WRITE),('session',OFFICIAL_NATIVE_SESSION)):
        old=value['authority_paths'][kind]; original=str(Path(workspace)/'work'/name)
        digest=value['anchors'].pop(old)
        if original in value['anchors'] and value['anchors'][original]!=digest:
            raise ValueError('music proof authority alias is ambiguous')
        value['anchors'][original]=digest; value['authority_paths'][kind]=original
    return value


def _prefix_matches(current, saved, *, historical, device):
    if _same(current, saved):
        return True
    actual, previous = current.get('journal_stamp'), saved.get('journal_stamp')
    if (not historical or type(actual) not in {list, tuple} or type(previous) not in {list, tuple}
            or len(actual) != 6 or len(previous) != 6
            or any(type(value) is not int for value in (*actual, *previous))
            or actual[0] != device or actual[0] == previous[0]):
        return False
    return _same(current, {**saved, 'journal_stamp': [actual[0], *previous[1:]]})


def _check_old_inventory(prefix):
    if _inventory(Path(prefix['journal_directory'])) != (set(prefix['journal_inventory']),tuple(prefix['journal_stamp'])):
        raise ValueError('old music journal changed during diagnostic proof')


def _check_prefix_sources(prefix):
    from scripts.resolve_pending_quarantine import _file_stamp
    if set(prefix['runtime_source_stamps'])!=set(prefix['source_bindings']):
        raise ValueError('music proof current source identities are incomplete')
    if any(_file_stamp(Path(p))!=tuple(stamp) for p,stamp in prefix['runtime_source_stamps'].items()):
        raise ValueError('music proof current source identity changed')


class _ProofBasis:
    def __init__(self,workspace,prefix):
        self.workspace=Path(workspace);self.prefix=prefix;self.job=self.workspace/'work'/prefix['job_id']
        self.digest=prefix['plan_sha256'];self.expected_context=copy.deepcopy(prefix['context'])
        self.owned_project_id=self.expected_context['project_id'];self.receipt=copy.deepcopy(prefix['receipt'])
        self.grade_inputs=copy.deepcopy(prefix['grade_inputs']);self.sources=dict(prefix['source_bindings'])
        self.media=copy.deepcopy(prefix['picture_media']);self.evidence=Evidence();self.lease_check=lambda:None
        self.evidence.directory(self.workspace);self.evidence.directory(self.job)
        self.evidence.directory(Path(prefix['journal_directory']))
        for name,digest in prefix['anchors'].items():
            self.evidence.pin(Path(name),json_file=False,limit=128*1024*1024)
            if self.evidence.anchors[name]!=digest:raise ValueError('music prefix changed before proof binding')
        _check_old_inventory(prefix)

    def _snapshot_params(self):return dict(SNAPSHOT_PARAMS)

    def _check_anchors(self):
        self.lease_check()
        self.evidence.check();_check_old_inventory(self.prefix);self.evidence.check_identities()
        if _journal_stamp(Path(self.prefix['journal_directory']))!=tuple(self.prefix['journal_stamp']):
            raise ValueError('old music journal changed after input identity checks')
        _check_prefix_sources(self.prefix)
        self.lease_check()


class MusicProofExports(PendingProofExports):
    """Only inherited grade/clock exports and fixed snapshot/track/time reads."""
    def __init__(self,backend,directory,client,prefix):
        self.prefix=prefix;self.latest_readback=None;self.generated={};self.artifact_stamps={}
        super().__init__(backend,directory,client,prefix['observed_snapshot'],
                         _authority_hashes(backend.workspace,prefix))

    def verify_sources(self):
        # The independently rederived prefix hashed every original source.
        # Hold those complete identities across each await instead of reading
        # the same immutable source videos again for each diagnostic export.
        _check_prefix_sources(self.prefix)

    def adopt(self,path,value):
        from scripts.resolve_navigation_verifier import _stable_read
        stored,digest=_stable_read(path)
        if not _same(stored,value):raise ValueError('music proof initial record changed')
        self.anchors[str(path)]=digest;self.generated[str(path)]=_stamp(path)

    def record(self,path,value):
        super().record(path,value)
        self.generated[str(path)]=_stamp(path)

    def artifact_file(self,path,limit):
        result=super().artifact_file(path,limit)
        name=str(path)
        if name in self.anchors and name in self.artifact_stamps and _stamp(path)!=self.artifact_stamps[name]:
            raise ValueError('music proof exported artifact identity changed')
        self.artifact_stamps[name]=_stamp(path)
        return result

    def check(self):
        super().check()
        if self._source_stamps()!=self.source_stamps:
            raise ValueError('music proof source identity changed during final checks')
        for name in self.anchors:
            if name in self.artifact_stamps:
                expected=self.artifact_stamps[name]
            else:
                if name not in self.generated and name.endswith('.retired-diagnostic-authority.json'):
                    previous=name.replace('.retired-diagnostic-authority.json','.diagnostic-authority.json')
                    if previous not in self.generated:raise ValueError('music proof diagnostic authority is unbound')
                    old=self.generated[previous];current=_stamp(name)
                    # rename changes ctime on macOS; preserve every other file
                    # identity field and the independently checked byte hash.
                    if (os.path.lexists(previous) or any(current[i]!=old[i] for i in (0,1,2,3,5,6,7))
                            or current[4]<old[4]):
                        raise ValueError('music proof diagnostic authority identity changed during retirement')
                    self.generated[name]=current;del self.generated[previous]
                if name not in self.generated:raise ValueError('music proof generated evidence identity is unbound')
                expected=self.generated[name]
            if _stamp(name)!=expected:raise ValueError('music proof generated evidence identity changed')
        self.backend.evidence.check_identities();_check_old_inventory(self.prefix)
        self.backend.lease_check()
        self.backend.evidence.check_identities()
        if _journal_stamp(Path(self.prefix['journal_directory']))!=tuple(self.prefix['journal_stamp']):
            raise ValueError('old music journal changed after final diagnostic checks')

    async def _read_fixed(self,tool,action,params):
        if (tool,action) not in {('timeline','music_track_state'),('timeline_item','music_get_source_times')}:
            raise ValueError('music proof permits only fixed audio fact getters')
        index=self.prefix['track_index'];media=self.prefix['media_pool_item_id']
        identifier=self.prefix['structural_proof']['timeline_item_id']
        wanted=({'index':index} if tool=='timeline' else
                {'track_index':index,'clip_id':media,'timeline_item_id':identifier})
        if params!=wanted:raise ValueError('music proof getter target differs')
        self.check();_,script,template=compile_production_action(tool,action,params,self.backend.expected_context)
        response=await self.client._fixed_script(script);self.check()
        if (type(response) is not dict or set(response)!={'context','value'}
                or not _same(response['context'],self.backend.expected_context)):
            raise ValueError('music proof getter native context differs')
        return {'params':params,'template_sha256':template,'response':response}

    async def read_soundtrack(self,stage):
        if (self.unknown or (self.sequence,stage) not in {(0,'before'),(2,'after')}
                or (self.directory/(stage+'-audio-readback.json')).exists()):
            raise ValueError('music proof audio readback is outside its one-shot stage')
        first=await self.snapshot()
        track=await self._read_fixed('timeline','music_track_state',{'index':self.prefix['track_index']})
        source=await self._read_fixed('timeline_item','music_get_source_times',{
            'track_index':self.prefix['track_index'],'clip_id':self.prefix['media_pool_item_id'],
            'timeline_item_id':self.prefix['structural_proof']['timeline_item_id']})
        second=await self.snapshot()
        raw={'snapshots':[first,second],'track':track['response']['value'],'source_times':source['response']['value']}
        _,_,clocks=music_clock_inputs(self.prefix,raw,self.backend.media)
        self.check()
        if self.latest_readback is not None and (not _same(track,self.latest_readback['track'])
                or not _same(source,self.latest_readback['source_time'])
                or not _same(clocks,self.latest_readback['audio_sample_clocks'])):
            raise ValueError('music proof audio changed across its exports')
        _,_,snapshot_template=compile_production_action('production','snapshot',SNAPSHOT_PARAMS,self.backend.expected_context)
        record={'format':'montage-music-reconciliation-readback-1','stage':stage,'job_id':self.backend.job.name,
            'plan_sha256':self.backend.digest,'expected_context':self.backend.expected_context,
            'native_exports':self.sequence,'snapshots':[first,second],
            'snapshot_template_sha256':snapshot_template,'track':track,'source_time':source,
            'audio_sample_clocks':clocks,'audio_review':'audio_not_reviewed','final_film':False}
        self.record(self.directory/(stage+'-audio-readback.json'),record);self.latest_readback=record
        return record

    def clock_inputs(self):
        if self.latest_readback is None:raise ValueError('music clock requires fresh audio facts before exports')
        record=self.latest_readback
        raw={'snapshots':record['snapshots'],'track':record['track']['response']['value'],
             'source_times':record['source_time']['response']['value']}
        return music_clock_inputs(self.prefix,raw,self.backend.media)


def _binding(workspace,plan_path,digest,directory,prefix,code,binary):
    return {'format':'montage-music-reconciliation-proof-binding-1','job_id':plan_path.parent.name,
        'plan_path':str(plan_path),'plan_sha256':digest,'journal_directory':str(directory),
        'original_journal_directory':prefix['journal_directory'],'original_claim_sha256':prefix['claim_sha256'],
        'original_authority_sha256':_authority_hashes(workspace,prefix),
        'prefix_sha256':_digest(_normalized_prefix(workspace,prefix)),
        'expected_context':prefix['context'],'expected_snapshot_sha256':_digest(prefix['observed_snapshot']),
        'client_code_sha256':code,'official_binary_sha256':binary,
        'original_outcome':'unknown','original_retry_allowed':False,'authority_retirement_allowed':False}


def _result(plan_path,digest,directory,prefix,grade,clock):
    return {'format':'montage-music-reconciliation-proof-result-1',
        'status':'fresh_music_grade_and_clock_verified_original_unknown','job_id':plan_path.parent.name,
        'plan_sha256':digest,'journal_directory':str(directory),'original_journal_directory':prefix['journal_directory'],
        'original_claim_sha256':prefix['claim_sha256'],'grade_artifact':grade,'clock_artifact':clock,
        'native_exports':2,'new_appends':0,'original_outcome':'unknown','original_retry_allowed':False,
        'original_authority_preserved':True,'authority_retirement_allowed':False,
        'current_live_verified':False,'audio_review':'audio_not_reviewed','final_film':False}


async def prepare_music_reconciliation_proof(workspace,plan_path,digest):
    """Hold the host lease, export one fresh grade then one clock, never replay."""
    workspace,plan_path=Path(workspace),Path(plan_path)
    if (workspace.resolve(strict=True)!=workspace or plan_path.resolve(strict=True)!=plan_path
            or plan_path.parent.parent!=workspace/'work'):
        raise ValueError('music proof requires its exact canonical task')
    fd=os.open(workspace/'work/.resolve-internal-host.lock',os.O_RDWR|os.O_NOFOLLOW|os.O_NONBLOCK)
    directory=None;exports=None;claimed=False
    try:
        info=os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid() or info.st_nlink!=1 or info.st_mode&0o077:
            raise ValueError('unsafe music proof host lock')
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        lock_path=workspace/'work/.resolve-internal-host.lock'
        lock_identity=lambda s:(s.st_dev,s.st_ino,s.st_mode,s.st_uid,s.st_nlink)
        original_lock=lock_identity(info)
        def check_lease():
            if (lock_path.resolve(strict=True)!=lock_path or lock_identity(os.fstat(fd))!=original_lock
                    or lock_identity(lock_path.lstat())!=original_lock):
                raise ValueError('music proof host lock identity changed')
        check_lease()
        claim_path=plan_path.parent/CLAIM
        if os.path.lexists(claim_path):
            from scripts.resolve_navigation_verifier import _stable_read
            claim=_stable_read(claim_path)[0]
            completed=verify_music_reconciliation_proof(workspace,plan_path,digest,Path(claim.get('journal_directory','')))
            check_lease()
            return completed['result']
        prefix=verify_unknown_music_prefix(workspace,plan_path,digest)
        owner=prefix['original_session']['owner_pid']
        try:os.kill(owner,0)
        except ProcessLookupError:pass
        else:raise ValueError('original music owner is still alive; no diagnostic export')
        if _sha(OFFICIAL_BINARY)!=AUDITED_BINARY:raise ValueError('music proof official binary differs from audited synchronous runtime')
        check_lease();backend=_ProofBasis(workspace,prefix);backend.lease_check=check_lease
        directory=plan_path.parent/('native-official-music-reconciliation-proof-'+uuid.uuid4().hex);directory.mkdir(mode=0o700)
        code=client_code_sha256();binary=_sha(OFFICIAL_BINARY)
        binding=_binding(workspace,plan_path,digest,directory,prefix,code,binary)
        normalized=_normalized_prefix(workspace,prefix)
        _event(directory/'binding.json',binding);_event(directory/'prefix.json',normalized)
        claim={'format':'montage-music-reconciliation-proof-claim-1','job_id':plan_path.parent.name,
            'plan_sha256':digest,'journal_directory':str(directory),'original_journal_directory':prefix['journal_directory'],
            'original_claim_sha256':prefix['claim_sha256'],'binding_sha256':_digest(binding),
            'owner_pid':os.getpid(),'automatic_retry_allowed':False}
        _event(claim_path,claim);claimed=True
        async with OfficialMCP() as client:
            exports=MusicProofExports(backend,directory,client,prefix)
            if exports.code_sha!=code or exports.binary_sha!=binary:raise ValueError('music proof runtime changed before client start')
            exports.adopt(directory/'binding.json',binding);exports.adopt(directory/'prefix.json',normalized)
            exports.adopt(claim_path,claim)
            await exports.snapshot();await exports.snapshot()
            await exports.read_soundtrack('before')
            grade,_=await exports.export('grade');clock,_=await exports.export('clock')
            await exports.read_soundtrack('after')
            exports.check();exports.verify_sources();await exports.snapshot();exports.check()
        close=client.close_evidence()
        if close.get('client_close_completed') is not True or close.get('parent_exit_observed') is not True:
            raise ValueError('music proof client closure is incomplete')
        exports.record(directory/'client-close.json',close);exports.check()
        result=_result(plan_path,digest,directory,prefix,grade,clock)
        exports.record(directory/'business-result.json',result)
        checked=verify_music_reconciliation_proof(workspace,plan_path,digest,directory)
        exports.check()
        return checked['result']
    except BaseException as error:
        if directory is not None and claimed:
            _event(directory/'proof-failure.json',{'status':'incomplete','failure':operation_failure_evidence(error),
                'original_outcome':'unknown','original_authority_retirement_attempted':False,'automatic_retry_allowed':False})
        raise
    finally:os.close(fd)


def _validated_readback(record,stage,prefix,media):
    context=prefix['context'];index=prefix['track_index'];identifier=prefix['structural_proof']['timeline_item_id']
    if (type(record) is not dict or set(record)!={'format','stage','job_id','plan_sha256','expected_context',
            'native_exports','snapshots','snapshot_template_sha256','track','source_time','audio_sample_clocks','audio_review','final_film'}
            or record.get('format')!='montage-music-reconciliation-readback-1' or record.get('stage')!=stage
            or record.get('job_id')!=prefix['job_id'] or record.get('plan_sha256')!=prefix['plan_sha256']
            or not _same(record.get('expected_context'),context)
            or type(record.get('native_exports')) is not int or record['native_exports']!={'before':0,'after':2}[stage]
            or record.get('audio_review')!='audio_not_reviewed' or record.get('final_film') is not False):
        raise ValueError('music proof audio readback binding differs')
    _,_,template=compile_production_action('production','snapshot',SNAPSHOT_PARAMS,context)
    if record['snapshot_template_sha256']!=template:raise ValueError('music proof snapshot template differs')
    for key,tool,action,params in (
            ('track','timeline','music_track_state',{'index':index}),
            ('source_time','timeline_item','music_get_source_times',{'track_index':index,
                'clip_id':prefix['media_pool_item_id'],'timeline_item_id':identifier})):
        part=record[key];_,_,template=compile_production_action(tool,action,params,context)
        if (type(part) is not dict or set(part)!={'params','template_sha256','response'}
                or not _same(part['params'],params) or part['template_sha256']!=template
                or type(part['response']) is not dict or set(part['response'])!={'context','value'}
                or not _same(part['response']['context'],context)):
            raise ValueError('music proof fixed getter readback differs')
    raw={'snapshots':record['snapshots'],'track':record['track']['response']['value'],
         'source_times':record['source_time']['response']['value']}
    structure,all_media,clocks=music_clock_inputs(prefix,raw,media)
    if not _same(clocks,record['audio_sample_clocks']):raise ValueError('music proof recorded PCM clock differs')
    return structure,all_media,clocks


def verify_music_reconciliation_proof(workspace,plan_path,digest,directory,*,authority_directory=None,candidate=None,_lease=None):
    """Independent file-only proof loader; historical archives grant no live authority."""
    from scripts.resolve_color_checkpoint import verify_color_checkpoint
    from scripts.openmontage_source_clock import verify_source_clock,SOURCE_CLOCK_POLICY
    workspace,plan_path,directory=map(Path,(workspace,plan_path,directory))
    if _lease is not None:
        from scripts.resolve_music_backend import _check_soundtrack_lease
        _check_soundtrack_lease(_lease,workspace,plan_path.parent,digest)
    if (workspace.resolve(strict=True)!=workspace or plan_path.resolve(strict=True)!=plan_path
            or plan_path.parent.parent!=workspace/'work' or directory.parent!=plan_path.parent
            or directory.resolve(strict=True)!=directory or not re.fullmatch(DIRECTORY,directory.name)):
        raise ValueError('music proof loader requires its canonical task directory')
    expected={'binding.json','prefix.json','business-result.json','before-audio-readback.json',
        'after-audio-readback.json','client-close.json','grade-proof.json','clock-proof.json',
        'CurrentGradeReadback.drp','SourceClock.fcpxml'}
    expected.update(f'operation-{number:04d}.{suffix}.json' for number in (1,2)
                    for suffix in ('prepared','dispatched','observed','verified','retired-diagnostic-authority'))
    inventory=_inventory(directory)
    # Preserve a postflight failure only alongside the entire closed successful
    # export chain. Every record is independently reconstructed below; missing
    # ACKs, incomplete exports or client closure still fail before acceptance.
    retained_failure = 'proof-failure.json' in inventory[0]
    if retained_failure: expected.add('proof-failure.json')
    if inventory[0]!=expected:raise ValueError('music proof has missing, unknown or extra records')
    prefix=verify_unknown_music_prefix(workspace,plan_path,digest,candidate=candidate,authority_directory=authority_directory, **({} if _lease is None else {'_lease':_lease}))
    evidence=Evidence();evidence.directory(workspace);evidence.directory(plan_path.parent);evidence.directory(directory)
    if retained_failure:
        failure=evidence.pin(directory/'proof-failure.json')
        if not _same(failure,{'status':'incomplete','failure':{'kind':'local_or_transport_failure'},
                'original_outcome':'unknown','original_authority_retirement_attempted':False,
                'automatic_retry_allowed':False}):
            raise ValueError('music proof retained failure history differs')
    for name,sha in prefix['anchors'].items():
        evidence.pin(Path(name),json_file=False,limit=128*1024*1024)
        if evidence.anchors[name]!=sha:raise ValueError('music proof original prefix changed')
    binding=evidence.pin(directory/'binding.json');saved_prefix=evidence.pin(directory/'prefix.json')
    code = binding.get('client_code_sha256', '')
    if (not _prefix_matches(_normalized_prefix(workspace,prefix), saved_prefix,
                historical=authority_directory is not None, device=workspace.stat().st_dev)
            or not re.fullmatch('[0-9a-f]{64}',str(code))
            or code not in AUDITED_PROOF_CODESETS | {client_code_sha256()}):
        raise ValueError('music proof binding or original prefix differs')
    expected_binding = _binding(workspace,plan_path,digest,directory,prefix,code,AUDITED_BINARY)
    expected_binding['prefix_sha256'] = _digest(saved_prefix)
    if not _same(binding, expected_binding):
        raise ValueError('music proof binding or original prefix differs')
    claim=evidence.pin(plan_path.parent/CLAIM)
    if (set(claim)!={'format','job_id','plan_sha256','journal_directory','original_journal_directory',
            'original_claim_sha256','binding_sha256','owner_pid','automatic_retry_allowed'}
            or claim.get('format')!='montage-music-reconciliation-proof-claim-1'
            or claim.get('job_id')!=plan_path.parent.name or claim.get('plan_sha256')!=digest
            or claim.get('journal_directory')!=str(directory)
            or claim.get('original_journal_directory')!=prefix['journal_directory']
            or claim.get('original_claim_sha256')!=prefix['claim_sha256']
            or claim.get('binding_sha256')!=evidence.anchors[str(directory/'binding.json')]
            or type(claim.get('owner_pid')) is not int or claim['owner_pid']<=0
            or claim.get('automatic_retry_allowed') is not False):
        raise ValueError('music proof exclusive claim differs')
    before=evidence.pin(directory/'before-audio-readback.json')
    structure,media,clocks=_validated_readback(before,'before',prefix,prefix['picture_media'])
    after=evidence.pin(directory/'after-audio-readback.json')
    after_inputs=_validated_readback(after,'after',prefix,prefix['picture_media'])
    if (not _same((structure,media,clocks),after_inputs) or not _same(before['track'],after['track'])
            or not _same(before['source_time'],after['source_time'])):
        raise ValueError('music proof soundtrack changed between fixed exports')
    snapshot=prefix['observed_snapshot'];context=prefix['context'];artifacts={}
    grade_path=directory/'CurrentGradeReadback.drp';clock_path=directory/'SourceClock.fcpxml'
    xml_inventory=None
    if clock_path.is_dir():
        evidence.directory(clock_path,native_artifact=True)
        xml_inventory=_inventory(clock_path)
        if xml_inventory[0]!={'Info.fcpxml'}:
            raise ValueError('music proof XML package has unexpected files')
        xml=clock_path/'Info.fcpxml'
    else:xml=clock_path
    evidence.pin(grade_path,json_file=False,limit=128*1024*1024)
    evidence.pin(xml,json_file=False,limit=8*1024*1024)
    saved_grade=evidence.pin(directory/'grade-proof.json');saved_clock=evidence.pin(directory/'clock-proof.json')
    grade_artifact=_drp_artifact(grade_path,context['project_id'])
    fresh_grade=verify_color_checkpoint(workspace,
        checkpoint={'path':str(grade_path),'sha256':evidence.anchors[str(grade_path)]},**prefix['grade_inputs'])
    without_stamps=lambda v:{k:x for k,x in v.items() if k!='input_stamps'}
    if fresh_grade.get('all_grade_bodies_match') is not True or not _same(without_stamps(fresh_grade),without_stamps(saved_grade)):
        raise ValueError('music proof fresh grade or preserved parent proof differs')
    video=structure['tracks']['video']['tracks']
    if len(video)!=1:raise ValueError('music proof clock requires the exact one video track')
    native=[{'timeline_item_id':row['timeline_item_id'],'source_start':row['source_start'],
             'source_end':row['native_source_end'],'right_offset':row['right_offset']} for row in video[0]['items']]
    ranges=verify_source_clock(xml,prefix['receipt']['shots'],media,structure,
        snapshot['inspection']['timeline_frame_rate'],native,audio_clock_evidence=clocks)
    expected_clock={'policy':SOURCE_CLOCK_POLICY,'ranges':ranges,'shot_count':len(ranges),
                    'picture_approved':False,'audio_sample_clocks':clocks}
    if not _same(saved_clock,expected_clock):raise ValueError('music proof audio/video source clock differs')
    clock_artifact={'path':str(xml),'sha256':evidence.anchors[str(xml)],'format':'fcpxml'}
    for number,kind,tool,action,params,artifact,proof_name,ack in (
            (1,'grade','project_manager','export_recovery_project',{'name':prefix['receipt']['project']['name'],
                'path':str(grade_path),'expected_project_id':context['project_id']},grade_artifact,'grade-proof.json',
                {'success':True,'project_id':context['project_id'],'with_stills_and_luts':True}),
            (2,'clock','timeline','export',{'path':str(clock_path),'format':'fcpxml'},clock_artifact,'clock-proof.json',
                {'success':True,'export_type':'EXPORT_FCPXML_1_10','export_subtype':'EXPORT_NONE'})):
        stem=f'operation-{number:04d}';_,_,template=compile_production_action(tool,action,params,context,preflight=snapshot)
        wanted={'format':'montage-pending-recovery-export-1','job_id':prefix['job_id'],'plan_sha256':digest,
            'operation_id':stem,'tool':tool,'action':action,'params':params,'template_sha256':template,
            'preflight':snapshot,'authority_sha256':_authority_hashes(workspace,prefix),
            'client_code_sha256':binding['client_code_sha256'],'official_binary_sha256':AUDITED_BINARY}
        response={'value':ack,'context':context}
        exact={'prepared':wanted,'dispatched':wanted,'observed':{'response':response,'snapshot':snapshot},
            'verified':{**wanted,'status':'verified','response':response,'readback':snapshot,'artifact':artifact,
                        'proof_sha256':evidence.anchors[str(directory/proof_name)]},
            'retired-diagnostic-authority':wanted}
        for suffix,value in exact.items():
            saved=evidence.pin(directory/(stem+'.'+suffix+'.json'))
            if not _same(saved,value):raise ValueError('music proof fixed export record differs: '+stem+'.'+suffix)
        artifacts[kind]=artifact
    close=evidence.pin(directory/'client-close.json')
    if (set(close)!={'client_close_completed','parent_exit_observed','process_group_cleanup_attempted',
                     'all_children_exit_verified','resolve_side_quiescence_verified'}
            or any(type(v) is not bool for v in close.values()) or close['client_close_completed'] is not True
            or close['parent_exit_observed'] is not True or close['process_group_cleanup_attempted'] is not True
            or close['all_children_exit_verified'] is not False or close['resolve_side_quiescence_verified'] is not False):
        raise ValueError('music proof client closure facts differ')
    result=evidence.pin(directory/'business-result.json')
    if not _same(result,_result(plan_path,digest,directory,prefix,artifacts['grade'],artifacts['clock'])):
        raise ValueError('music proof result differs from independently reconstructed exports')
    evidence.check();_check_prefix_sources(prefix);_check_old_inventory(prefix)
    if _inventory(directory)!=inventory:raise ValueError('music proof inventory changed during validation')
    if xml_inventory is not None and _inventory(clock_path)!=xml_inventory:
        raise ValueError('music proof XML inventory changed during validation')
    evidence.check_identities()
    if (_journal_stamp(directory)!=inventory[1]
            or _journal_stamp(Path(prefix['journal_directory']))!=tuple(prefix['journal_stamp'])
            or xml_inventory is not None and _journal_stamp(clock_path)!=xml_inventory[1]):
        raise ValueError('music proof directory changed after final identity checks')
    if _lease is not None:_check_soundtrack_lease(_lease,workspace,plan_path.parent,digest)
    return {'status':'music_reconciliation_diagnostic_verified','result':result,'prefix':prefix,
        'final_snapshot':copy.deepcopy(snapshot),'input_binding':copy.deepcopy(prefix['input_binding']),
        'readback':after,'readback_path':str(directory/'after-audio-readback.json'),
        'readback_sha256':evidence.anchors[str(directory/'after-audio-readback.json')],
        'anchors':dict(evidence.anchors),'authority_mode':'retained' if authority_directory is None else 'archived',
        'retained_postflight_failure_sha256':evidence.anchors.get(str(directory/'proof-failure.json')),
        'current_live_verified':False,'authority_retirement_allowed':False,'audio_review':'audio_not_reviewed','final_film':False}
