"""Independent, read-only verification of a navigation journal prefix.

Consistent records do not prove Resolve quiescence, retire a session, or grant
any subsequent native operation. This is not wired to a production route.
"""
from __future__ import annotations
import re
import os
import stat
import hashlib
from pathlib import Path

from scripts.resolve_navigation_state import NavigationSequence
from scripts.resolve_production_actions import compile_navigation_action
from scripts.resolve_production_backend import _sha, MAX_EVENT
from scripts.resolve_task_backend import OFFICIAL, PIN, _binding
from scripts.resolve_official_mcp import OFFICIAL_BINARY, decode_json


def _stable_read(path, limit=MAX_EVENT):
    path=Path(path);fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    try:
        before=os.fstat(fd)
        if (not stat.S_ISREG(before.st_mode) or before.st_uid!=os.getuid()
                or before.st_nlink!=1 or before.st_mode&0o022 or before.st_size>limit):
            raise ValueError('unsafe or oversized navigation evidence')
        with os.fdopen(fd,'rb',closefd=False) as stream:raw=stream.read(limit+1)
        after=os.fstat(fd);current=path.lstat()
        identity=lambda s:(s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns)
        if len(raw)>limit or identity(before)!=identity(after) or identity(after)!=identity(current):
            raise ValueError('navigation evidence changed while reading')
        value=decode_json(raw)
        if not isinstance(value,dict):raise ValueError('navigation evidence must be an object')
        return value,hashlib.sha256(raw).hexdigest()
    finally:os.close(fd)


def _journal_names(journal):
    names=set()
    with os.scandir(journal) as entries:
        for entry in entries:
            names.add(entry.name)
            if len(names)>17:raise ValueError('navigation journal inventory exceeds bound')
    return names


def verify_navigation_prefix(workspace, job, journal, *, _lease=None):
    from scripts.resolve_internal_transport import client_code_sha256
    workspace=Path(workspace);job=Path(job);journal=Path(journal)
    if (workspace.resolve(strict=True)!=workspace or job.parent!=workspace/'work'
            or job.resolve(strict=True)!=job or journal.parent!=job or journal.resolve(strict=True)!=journal):
        raise ValueError('navigation verifier requires the exact canonical task journal')
    binding_path=journal/'binding.json';binding,binding_sha=_stable_read(binding_path)
    keys={'format','backend','job_id','plan_path','plan_sha256','journal_directory','project','timeline',
          'source_timeline_id','receipt_sha256','client_code_sha256','official_binary_sha256'}
    if (set(binding)!=keys or binding['format']!='montage-official-navigation-binding-1'
            or binding['backend']!=OFFICIAL or binding['job_id']!=job.name
            or binding['journal_directory']!=str(journal) or binding['plan_path']!=str(job/'assembly-plan.json')):
        raise ValueError('navigation verifier binding differs')
    from scripts.openmontage_resolve import plan_sha256
    plan_file=Path(binding['plan_path']);pin_file=job/PIN
    plan,plan_sha=_stable_read(plan_file,4*1024*1024);pin,pin_sha=_stable_read(pin_file,65536)
    receipt,receipt_sha=_stable_read(job/'resolve-receipt.json',4*1024*1024)
    if (not re.fullmatch(r'openmontage-app-[A-Za-z0-9_-]+',job.name)
            or plan.get('format')!='openmontage-resolve-assembly-1'
            or plan.get('plan_sha256')!=binding['plan_sha256'] or plan_sha256(plan)!=binding['plan_sha256']
            or plan.get('resolve_backend')!=OFFICIAL or pin!=_binding(plan_file,binding['plan_sha256'],OFFICIAL)
            or receipt_sha!=binding['receipt_sha256']
            or receipt.get('openmontage_plan_sha256')!=binding['plan_sha256']
            or receipt.get('status')!='assembled_pending_audio_render' or receipt.get('shots')!=plan.get('shots')
            or receipt.get('project')!=binding['project']
            or (receipt.get('working_timeline') or {}).get('id')!=binding['timeline']['id']
            or (receipt.get('working_timeline') or {}).get('name')!=binding['timeline']['name']
            or (receipt.get('source_timeline') or {}).get('id')!=binding['source_timeline_id']
            or client_code_sha256()!=binding['client_code_sha256'] or _sha(OFFICIAL_BINARY)!=binding['official_binary_sha256']):
        raise ValueError('navigation verifier task or code binding changed')
    variants={key for key in receipt if key.endswith('_variant')}
    if variants:
        variant=receipt.get('source_color_variant')
        if variants!={'source_color_variant'}:
            raise ValueError('navigation verifier does not support this child provenance')
        from scripts.resolve_color_lineage import bind_color_lineage
        recovery=bind_color_lineage(workspace,job,plan,binding['plan_sha256'],receipt,_lease=_lease)
        if (recovery.get('job_id')!=job.name or recovery.get('write_authorized') is not False
                or recovery.get('visual_verified') is not False
                or recovery.get('current_live_verified') is not False
                or recovery.get('context')!={'project_id':binding['project']['id'],
                                            'timeline_id':binding['timeline']['id']}
                or (recovery.get('registered_timeline_ids') or {}).get('parent')!=binding['source_timeline_id']
                or (recovery.get('registered_timeline_ids') or {}).get('child')!=binding['timeline']['id']):
            raise ValueError('navigation recovered-child provenance differs')
    if _lease is not None:
        from scripts.resolve_color_file_read import validate_file_read
        cap=validate_file_read(_lease,workspace,job.name,binding['plan_sha256'])
        if cap.purpose!='inspect_navigation_basis':raise ValueError('navigation requires its exact read capability')
    state=NavigationSequence(binding['project'],binding['timeline'],binding['source_timeline_id'])
    files=_journal_names(journal)
    prepared=sorted(name for name in files if re.fullmatch(r'operation-\d{4}\.prepared\.json',name))
    if not 1<=len(prepared)<=3 or any('unknown' in name for name in files):
        raise ValueError('navigation journal is empty, oversized or contains an unknown outcome')
    valid_name=re.compile(r'operation-\d{4}\.(?:prepared|dispatched|response|verified|authority)\.json')
    if any(name not in {'binding.json','retired-authority.json'} and not valid_name.fullmatch(name) for name in files):
        raise ValueError('navigation journal has unexpected records')
    locked={name:_stable_read(journal/name) for name in files}
    file_hashes={name:result[1] for name,result in locked.items()}
    if locked.get('binding.json')!=(binding,binding_sha):raise ValueError('navigation binding changed before verification')
    names={'binding.json'};last_native=None;last_navigation=None;tokens=set()
    retired=locked.get('retired-authority.json')
    if retired is not None:
        session=retired[0]
        if (set(session)!={'format','job_id','plan_sha256','journal_directory','owner_pid'}
                or session['format']!='montage-official-native-session-1'
                or session['job_id']!=job.name or session['plan_sha256']!=binding['plan_sha256']
                or session['journal_directory']!=str(journal)
                or type(session['owner_pid']) is not int or session['owner_pid']<1):
            raise ValueError('retired navigation session evidence differs')
        names.add('retired-authority.json')
    kinds={'save':('project_manager','save'),'load':('project_manager','load_existing_bound'),
           'select':('timeline','select_owned_timeline')}
    for number,name in enumerate(prepared,1):
        prefix=f'operation-{number:04d}'
        if name!=prefix+'.prepared.json':raise ValueError('navigation operation sequence has a gap')
        suffixes=('prepared','dispatched','response','verified','authority')
        names.update(prefix+'.'+suffix+'.json' for suffix in suffixes)
        try:
            record=locked[name][0];dispatched=locked[prefix+'.dispatched.json'][0]
            response=locked[prefix+'.response.json'][0];verified=locked[prefix+'.verified.json'][0]
            authority=locked[prefix+'.authority.json'][0]
        except KeyError as error:raise ValueError('navigation journal has incomplete records') from error
        nav=record.get('navigation_preflight');before=record.get('native_preflight');action=record.get('action')
        token=record.get('token');params=record.get('params');context=record.get('expected_context')
        if (record.get('format')!='montage-navigation-operation-1' or record.get('job_id')!=job.name
                or record.get('plan_sha256')!=binding['plan_sha256'] or record.get('operation_id')!=prefix
                or not isinstance(token,str) or not re.fullmatch(r'[0-9a-f]{32}',token) or token in tokens
                or action not in kinds or dispatched!=record or verified.get('record')!=record
                or verified.get('status')!='verified' or response!={'value':verified.get('value')}
                or not isinstance(response['value'],dict) or response['value'].get('success') is not True
                or authority!={'format':'montage-active-native-write-1','backend':OFFICIAL,'job_id':job.name,
                    'plan_sha256':binding['plan_sha256'],'journal_directory':str(journal),
                    'operation_id':prefix,'expected_context':context}):
            raise ValueError('navigation operation evidence differs')
        tokens.add(token)
        if last_native is not None and (before!=last_native or nav!=last_navigation):
            raise ValueError('navigation native or observation chain is discontinuous')
        _,_,digest=compile_navigation_action(*kinds[action],params,context,preflight=before,navigation_preflight=nav)
        if digest!=record.get('template_sha256'):raise ValueError('navigation fixed template differs')
        if state.phase=='initial':state.start(nav['project'],nav['projects'],nav['rendering'])
        if state.phase=='timelines' and action=='select':
            index=state.observe_timelines(nav['project'],nav['timelines'])
            if params!={'index':index,'timeline_id':binding['timeline']['id']}:
                raise ValueError('navigation selected target differs')
        if action=='load' and params!={'name':binding['project']['name'],'expected_project_id':binding['project']['id'],
                                     'database_name':nav['database'],'folder_name':nav['folder']}:
            raise ValueError('navigation load target differs')
        if action=='save' and params!={}:raise ValueError('navigation save parameters differ')
        state.begin(action)
        after=verified.get('navigation_readback');native=verified.get('native_readback')
        if (not isinstance(after,dict) or set(after)!=set(nav) or not isinstance(native,dict)
                or after['database']!=nav['database'] or after['folder']!=nav['folder']
                or after['projects']!=nav['projects'] or after['rendering'] is not False
                or native.get('project')!=after['project'] or native.get('timelines')!=after['timelines']
                or native.get('rendering') is not False
                or native.get('context')!={'project_id':(after['project'] or {}).get('id'),
                                           'timeline_id':(after['timeline'] or {}).get('id')}
                or after['timeline'] is not None and ((native.get('structure') or {}).get('id')!=after['timeline']['id']
                    or (native.get('structure') or {}).get('name')!=after['timeline']['name'])):
            raise ValueError('navigation verified postcondition differs')
        if action=='save' and native!=before:raise ValueError('navigation save snapshot changed')
        if action=='load' and response['value'].get('project')!=after['project']:
            raise ValueError('navigation load response differs')
        if action=='select' and (response['value'].get('timeline_id')!=binding['timeline']['id']
                or any(native.get(k)!=before.get(k) for k in ('project','inventory','settings','timelines'))):
            raise ValueError('navigation select response or project changed')
        state.acknowledge(action,True,after['project'],after['timeline'] if action=='select' else None)
        last_native=native;last_navigation=after
    if files!=names:raise ValueError('navigation journal has incomplete or unexpected records')
    if retired is not None and state.phase!='verified':
        raise ValueError('retired navigation session has an incomplete sequence')
    if (_journal_names(journal)!=files or any(_stable_read(journal/name)[1]!=sha for name,sha in file_hashes.items())
            or _stable_read(job/'resolve-receipt.json',4*1024*1024)[1]!=receipt_sha
            or _stable_read(plan_file,4*1024*1024)[1]!=plan_sha or _stable_read(pin_file,65536)[1]!=pin_sha
            or client_code_sha256()!=binding['client_code_sha256'] or _sha(OFFICIAL_BINARY)!=binding['official_binary_sha256']):
        raise ValueError('navigation evidence changed during independent verification')
    if _lease is not None:validate_file_read(_lease,workspace,job.name,binding['plan_sha256'])
    return {'status':'navigation_records_consistent_session_closure_unverified', 'verified_steps':len(prepared),
            'next_phase':state.phase, 'recorded_sequence_complete':state.phase=='verified',
            'retired_session_record_present':retired is not None,
            'native_authority_retired':False, 'visual_verified':False, 'final_film':False}
