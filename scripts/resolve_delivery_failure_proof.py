"""Fixed getter-only terminal-failure proof; no retirement or retry selection."""
from __future__ import annotations
import copy,fcntl,json,os,re,stat,uuid
from pathlib import Path
from scripts.resolve_delivery_failure import verify_failed_delivery_render
from scripts.resolve_delivery_restart import _same,_digest,_checked_close,_normalized_prefix,AUDITED_BINARY
from scripts.resolve_music_reconciliation import Evidence,_inventory,_journal_stamp
from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION
from scripts.resolve_internal_transport import client_code_sha256
from scripts.resolve_official_mcp import OfficialMCP,OFFICIAL_BINARY
from scripts.resolve_official_actions import compile_action
from scripts.resolve_production_actions import compile_production_action
from scripts.resolve_production_backend import _event,_sha
from scripts.resolve_pending_quarantine import _file_stamp,_sync

CLAIM='delivery-failure-proof-claim.json'
DIRECTORY=r'native-official-delivery-failure-proof-[0-9a-f]{32}'
AUDITED_PROOF_CODESETS=frozenset()
SNAPSHOT={'full':True,'inspection':True,'view':True,'source_color':True,'grades':True,'gallery':True}


def _requests(prefix):
    old=prefix['prior_retained_jobs'][0]['row'];new=prefix['created_job']
    from scripts.resolve_delivery_backend import DELIVERY_JOB_FIELDS
    old_params={'job_id':old['JobId'],'bound_job':{k:old[k] for k in DELIVERY_JOB_FIELDS}}
    new_params={'job_id':new['JobId'],'bound_job':new}
    return [('connection',False,'connection','context',{}),
        ('snapshot_before',True,'production','snapshot',SNAPSHOT),
        ('queue_before',False,'capability','render_jobs',prefix['context']),
        ('old_before',True,'render','delivery_job_status',old_params),
        ('new_before',True,'render','delivery_job_status',new_params),
        ('snapshot_after',True,'production','snapshot',SNAPSHOT),
        ('queue_after',False,'capability','render_jobs',prefix['context']),
        ('old_after',True,'render','delivery_job_status',old_params),
        ('new_after',True,'render','delivery_job_status',new_params)]


def _compiled(prefix):
    rows=[]
    for name,production,tool,action,params in _requests(prefix):
        spec,script,sha=(compile_production_action(tool,action,params,prefix['context']) if production
                         else compile_action(tool,action,params))
        if spec.writes:raise ValueError('terminal failure proof cannot mutate Resolve')
        rows.append((name,script,sha))
    return rows


def _validate_readbacks(value,prefix):
    from scripts.resolve_delivery_backend import DELIVERY_JOB_FIELDS
    from scripts.resolve_production_actions import validate_retained_jobs
    if (type(value) is not dict or set(value)!={'format','job_id','plan_sha256','readbacks','client_close','native_mutations'}
            or value['format']!='montage-delivery-terminal-failure-readback-1' or value['job_id']!=prefix['job_id']
            or value['plan_sha256']!=prefix['plan_sha256'] or type(value['native_mutations']) is not int
            or value['native_mutations']!=0 or type(value['readbacks']) is not dict
            or set(value['readbacks'])!={n for n,s,h in _compiled(prefix)}):
        raise ValueError('terminal failure readback envelope differs')
    old=prefix['prior_retained_jobs'][0];new=prefix['created_job'];context=prefix['context']
    queues=[];snapshots=[];statuses=[]
    for name,script,sha in _compiled(prefix):
        row=value['readbacks'][name]
        if type(row) is not dict or set(row)!={'template_sha256','response'} or row['template_sha256']!=sha:
            raise ValueError('terminal failure getter template differs')
        response=row['response']
        if name=='connection':
            if (type(response) is not dict or set(response)!={'identity','database_type','resolve_version'}
                    or response['database_type']!='Disk' or response['resolve_version']!='21.1.0.14'
                    or response.get('identity',{}).get('project_id')!=context['project_id']
                    or response['identity'].get('timeline_id')!=context['timeline_id']):
                raise ValueError('terminal failure local context differs')
        elif name.startswith('snapshot'):
            if type(response) is not dict or set(response)!={'value','context'} or not _same(response['context'],context):
                raise ValueError('terminal failure snapshot context differs')
            snapshot=response['value'];before=prefix['preflight']
            if (type(snapshot) is not dict or not _same({k:v for k,v in snapshot.items() if k!='view'},
                    {k:v for k,v in before.items() if k!='view'})
                    or snapshot.get('view')!={'page':'deliver','timecode':before['structure']['start_timecode']}):
                raise ValueError('terminal failure changed unrelated state or its known failed-frame view')
            snapshots.append(snapshot)
        elif name.startswith('queue'):
            if (type(response) is not dict or set(response)!={'jobs'} or type(response['jobs']) is not list
                    or len(response['jobs'])!=2 or any(type(r) is not dict for r in response['jobs'])
                    or {r.get('JobId') for r in response['jobs']}!={old['row']['JobId'],new['JobId']}):
                raise ValueError('terminal failure queue has other or missing jobs')
            rows={r['JobId']:r for r in response['jobs']};old_row=rows[old['row']['JobId']];new_row=rows[new['JobId']]
            validate_retained_jobs([{'row':old_row,'status':old['status']}],context)
            if (not _same(old_row,old['row']) or not DELIVERY_JOB_FIELDS<=set(new_row) or len(new_row)>64
                    or any(type(k) is not str or not k or len(k)>128 for k in new_row)
                    or len(json.dumps(new_row,allow_nan=False).encode())>65536
                    or not _same({k:new_row[k] for k in DELIVERY_JOB_FIELDS},new)):
                raise ValueError('terminal failure bound queue rows changed')
            queues.append(response['jobs'])
        else:
            job=old['row']['JobId'] if name.startswith('old') else new['JobId']
            if (type(response) is not dict or set(response)!={'value','context'} or not _same(response['context'],context)
                    or type(response['value']) is not dict or set(response['value'])!={'job_id','status','rendering'}
                    or response['value']['job_id']!=job or response['value']['rendering'] is not False):
                raise ValueError('terminal failure status is not the same idle job')
            status=response['value']['status']
            if name.startswith('old'):
                if not _same(status,old['status']):raise ValueError('retained old Ready job status changed')
            elif (type(status) is not dict or set(status)!={'JobStatus','CompletionPercentage'}
                    or status['JobStatus']!='Failed' or type(status['CompletionPercentage']) is not int
                    or not 0<=status['CompletionPercentage']<=100):
                raise ValueError('new delivery has no typed terminal Failed status')
            else:statuses.append(status)
    if (not _same(queues[0],queues[1]) or not _same(snapshots[0],snapshots[1]) or not _same(statuses[0],statuses[1])):
        raise ValueError('terminal failure changed during fixed getter observation')
    _checked_close(value['client_close'])
    return {'snapshot':copy.deepcopy(snapshots[0]),'queue':copy.deepcopy(queues[0]),
        'failed_status':copy.deepcopy(statuses[0]),'terminal_failure_verified':True,'native_mutations':0,
        'current_live_verified':False,'authority_retirement_authorized':False,
        'new_render_authorized':False,'original_outcome':'unknown','original_retry_allowed':False,'final_film':False}


def _claim(workspace,plan_path,digest,evidence):
    job=plan_path.parent;value=evidence.pin(job/CLAIM);directory=Path(value.get('directory',''))
    if (set(value)!={'format','job_id','plan_path','plan_sha256','directory','prefix_sha256','authority_sha256',
                    'client_code_sha256','official_binary_sha256','native_mutations'}
            or value['format']!='montage-delivery-terminal-failure-claim-1' or value['job_id']!=job.name
            or value['plan_path']!=str(plan_path) or value['plan_sha256']!=digest or directory.parent!=job
            or not re.fullmatch(DIRECTORY,directory.name) or value['official_binary_sha256']!=AUDITED_BINARY
            or value['client_code_sha256'] not in AUDITED_PROOF_CODESETS|{client_code_sha256()}
            or type(value['native_mutations']) is not int or value['native_mutations']!=0
            or set(value['authority_sha256'])!={'active','session'}):
        raise ValueError('terminal failure proof claim differs')
    evidence.directory(directory)
    roots=list(job.glob('native-official-delivery-failure-proof-*'))
    if roots!=[directory]:raise ValueError('terminal failure has a duplicate or foreign proof directory')
    return value,directory


def verify_delivery_failure_proof(workspace,plan_path,digest,*,authority_directory=None):
    workspace,plan_path=Path(workspace),Path(plan_path);job=plan_path.parent;evidence=Evidence()
    prefix=verify_failed_delivery_render(workspace,plan_path,digest,authority_directory=authority_directory)
    normalized=_normalized_prefix(workspace,prefix);claim,directory=_claim(workspace,plan_path,digest,evidence)
    wanted={'active':prefix['active_authority_sha256'],'session':prefix['session_authority_sha256']}
    if claim['prefix_sha256']!=_digest(normalized) or not _same(claim['authority_sha256'],wanted):
        raise ValueError('terminal failure proof lost its original prefix or pair')
    inventory=_inventory(directory)
    if inventory[0]!={'binding.json','prefix.json','current-readback.json','proof.json'}:
        raise ValueError('terminal failure proof is incomplete or contains extra records')
    if not _same(evidence.pin(directory/'binding.json'),claim) or not _same(evidence.pin(directory/'prefix.json'),normalized):
        raise ValueError('terminal failure saved prefix differs')
    readback=evidence.pin(directory/'current-readback.json');observed=_validate_readbacks(readback,prefix)
    expected={'format':'montage-delivery-terminal-failure-proof-1','job_id':job.name,'plan_sha256':digest,
        'claim_sha256':evidence.anchors[str(job/CLAIM)],'readback_sha256':evidence.anchors[str(directory/'current-readback.json')],
        'prefix_sha256':claim['prefix_sha256'],'partial_output':prefix['partial_output'],**observed}
    if not _same(evidence.pin(directory/'proof.json'),expected):raise ValueError('terminal failure proof closure differs')
    for name,sha in prefix['anchors'].items():
        evidence.pin(Path(name),json_file=False,limit=2*1024*1024*1024)
        if evidence.anchors[name]!=sha:raise ValueError('terminal failure prefix changed during proof validation')
    evidence.check()
    if any(_inventory(Path(name))!=(set(v['names']),tuple(v['stamp'])) for name,v in prefix['inventories'].items()):
        raise ValueError('terminal failure original inventory changed during proof validation')
    if _inventory(directory)!=inventory:raise ValueError('terminal failure proof inventory changed')
    evidence.check_identities()
    if (_journal_stamp(directory)!=inventory[1] or any(_journal_stamp(Path(name))!=tuple(v['stamp'])
            for name,v in prefix['inventories'].items())):
        raise ValueError('terminal failure proof directory changed after final check')
    return {**expected,'proof_directory':str(directory),'anchors':dict(evidence.anchors)}


async def prepare_delivery_failure_proof(workspace,plan_path,digest):
    """Read exactly the current failed/idle state; keep both global markers."""
    workspace,plan_path=Path(workspace),Path(plan_path);job=plan_path.parent
    if (workspace.resolve(strict=True)!=workspace or plan_path.resolve(strict=True)!=plan_path
            or job.parent!=workspace/'work'):
        raise ValueError('terminal failure proof requires its exact canonical task')
    lock=workspace/'work/.resolve-internal-host.lock';fd=os.open(lock,os.O_RDWR|os.O_NOFOLLOW|os.O_NONBLOCK)
    try:
        info=os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid() or info.st_nlink!=1 or info.st_mode&0o077:
            raise ValueError('unsafe terminal failure host lock')
        identity=lambda s:(s.st_dev,s.st_ino,s.st_mode,s.st_uid,s.st_nlink)
        original=identity(info)
        def lease():
            if (lock.resolve(strict=True)!=lock or identity(os.fstat(fd))!=original
                    or identity(lock.lstat())!=original):
                raise ValueError('terminal failure host lock path or held descriptor changed')
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB);lease();stamp=_file_stamp(lock)
        if os.path.lexists(job/CLAIM):
            result=verify_delivery_failure_proof(workspace,plan_path,digest);lease()
            if _file_stamp(lock)!=stamp:raise ValueError('terminal failure host lock changed during existing proof read')
            return result
        if any(job.glob('native-official-delivery-failure-proof-*')):
            raise ValueError('unclaimed terminal failure proof directory must be inspected')
        prefix=verify_failed_delivery_render(workspace,plan_path,digest);normalized=_normalized_prefix(workspace,prefix)
        try:os.kill(prefix['original_session']['owner_pid'],0)
        except ProcessLookupError:pass
        else:raise ValueError('failed native owner still exists')
        code=client_code_sha256()
        if _sha(OFFICIAL_BINARY)!=AUDITED_BINARY:raise ValueError('terminal failure official runtime changed')
        evidence=Evidence()
        for name,sha in prefix['anchors'].items():
            evidence.pin(Path(name),json_file=False,limit=2*1024*1024*1024)
            if evidence.anchors[name]!=sha:raise ValueError('terminal failure prefix changed before reads')
        def check():
            lease()
            if (_file_stamp(lock)!=stamp or client_code_sha256()!=code or _sha(OFFICIAL_BINARY)!=AUDITED_BINARY):
                raise ValueError('terminal failure proof runtime or lease changed')
            evidence.check()
            if any(_inventory(Path(name))!=(set(v['names']),tuple(v['stamp'])) for name,v in prefix['inventories'].items()):
                raise ValueError('terminal failure original inventory changed')
            evidence.check_identities()
            if any(_journal_stamp(Path(name))!=tuple(v['stamp']) for name,v in prefix['inventories'].items()):
                raise ValueError('terminal failure original directory changed after check')
        directory=job/('native-official-delivery-failure-proof-'+uuid.uuid4().hex)
        claim={'format':'montage-delivery-terminal-failure-claim-1','job_id':job.name,'plan_path':str(plan_path),
            'plan_sha256':digest,'directory':str(directory),'prefix_sha256':_digest(normalized),
            'authority_sha256':{'active':prefix['active_authority_sha256'],'session':prefix['session_authority_sha256']},
            'client_code_sha256':code,'official_binary_sha256':AUDITED_BINARY,'native_mutations':0}
        check();directory.mkdir(mode=0o700);_sync(job);_event(job/CLAIM,claim)
        _event(directory/'binding.json',claim);_event(directory/'prefix.json',normalized)
        reads={}
        async with OfficialMCP() as client:
            for name,script,sha in _compiled(prefix):
                check();response=await client._fixed_script(script);check()
                reads[name]={'template_sha256':sha,'response':response}
        check();readback={'format':'montage-delivery-terminal-failure-readback-1','job_id':job.name,'plan_sha256':digest,
            'readbacks':reads,'client_close':client.close_evidence(),'native_mutations':0}
        observed=_validate_readbacks(readback,prefix);_event(directory/'current-readback.json',readback)
        _event(directory/'proof.json',{'format':'montage-delivery-terminal-failure-proof-1','job_id':job.name,'plan_sha256':digest,
            'claim_sha256':_sha(job/CLAIM),'readback_sha256':_sha(directory/'current-readback.json'),
            'prefix_sha256':claim['prefix_sha256'],'partial_output':prefix['partial_output'],**observed})
        result=verify_delivery_failure_proof(workspace,plan_path,digest);check();return result
    finally:os.close(fd)
