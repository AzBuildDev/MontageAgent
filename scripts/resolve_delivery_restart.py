"""Independent no-enqueue evidence for a rejected delivery-settings batch.

Historical scripts are reconstructed for hashes only, never executed. The old
unknown and failed attempt remain immutable; a restart needs its own publication.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

from scripts.resolve_production_actions import compile_production_action

PUBLICATION = 'delivery-preenqueue-recovery.json'
AUDITED_CREATE_CODE = 'e11395daea6cb55766c57f7489b8595d215bbea7ea03902104775bc94313159c'
AUDITED_BINARY = 'f1fa87874bd3c8e50aa5b01369cce3dd3d79fe7be7ef9593fbd819f6e9616535'
REJECTED_SETTINGS = 'fixed delivery render settings were rejected'

CREATE_V1_BODY = '\nif rendering():\n    raise ValueError("cannot create a delivery job while rendering")\njobs = p.GetRenderJobList()\nif not isinstance(jobs, list) or len(jobs) > 1000:\n    raise ValueError("delivery job inventory is unavailable or unbounded")\nbefore_ids = [row.get("JobId") for row in jobs if isinstance(row, dict)]\nif len(before_ids) != len(jobs) or any(not isinstance(i, str) or not i for i in before_ids) or len(before_ids) != len(set(before_ids)):\n    raise ValueError("delivery job identities are missing or ambiguous")\nformats = p.GetRenderFormats()\ncodecs = p.GetRenderCodecs("mp4")\nif (not isinstance(formats, dict) or not isinstance(codecs, dict) or len(formats) > 1000 or len(codecs) > 1000):\n    raise ValueError("delivery format and codec capabilities are unavailable")\nformat_names = [name for name, extension in formats.items() if extension == "mp4" and isinstance(name, str) and name]\ncodec_names = [name for name, codec in codecs.items() if codec == "H264" and isinstance(name, str) and name]\nif (len(format_names) != 1 or len(codec_names) != 1\n        or any(len(name) > 128 or "\\x00" in name for name in format_names + codec_names)):\n    raise ValueError("delivery format or codec label is ambiguous")\nif not p.SetCurrentRenderFormatAndCodec("mp4", "H264"):\n    raise ValueError("delivery format or codec is unavailable")\nselected = p.GetCurrentRenderFormatAndCodec()\nif not isinstance(selected, dict) or selected.get("format") != "mp4" or selected.get("codec") != "H264":\n    raise ValueError("delivery format and codec did not roundtrip")\nif not p.SetCurrentRenderMode(1) or p.GetCurrentRenderMode() != 1:\n    raise ValueError("single-clip delivery mode did not roundtrip")\nsettings = {"TargetDir": data["output_directory"], "CustomName": "Film", "SelectAllFrames": True,\n    "ExportVideo": True, "ExportAudio": data["with_audio"], "FormatWidth": 1920, "FormatHeight": 1080,\n    "FrameRate": data["fps"], "ReplaceExistingFilesInPlace": False}\nif data["with_audio"]:\n    settings.update({"AudioCodec": "aac", "AudioSampleRate": 48000})\nif not p.SetRenderSettings(settings):\n    raise ValueError("fixed delivery render settings were rejected")\njob_id = p.AddRenderJob()\nif not isinstance(job_id, str) or not job_id or job_id in before_ids:\n    raise ValueError("new delivery job identity is missing or already existed")\nafter = p.GetRenderJobList()\nif not isinstance(after, list) or len(after) != len(jobs) + 1:\n    raise ValueError("new delivery job inventory did not roundtrip")\nafter_ids = [row.get("JobId") for row in after if isinstance(row, dict)]\nif len(after_ids) != len(after) or len(after_ids) != len(set(after_ids)) or set(after_ids) != set(before_ids) | {job_id}:\n    raise ValueError("delivery job inventory changed beyond the new job")\nrow = next(row for row in after if row["JobId"] == job_id)\nimport math\ntry:\n    fps = float(row.get("FrameRate"))\nexcept (TypeError, ValueError):\n    raise ValueError("delivery job frame rate is unavailable")\nif (row.get("TargetDir") != data["output_directory"] or row.get("OutputFilename") != "Film.mp4"\n        or row.get("TimelineName") != t.GetName() or row.get("RenderMode") != "Single clip"\n        or type(row.get("MarkIn")) is not int or row["MarkIn"] != integer(t.GetStartFrame())\n        or type(row.get("MarkOut")) is not int or row["MarkOut"] != integer(t.GetEndFrame()) - 1\n        or row.get("IsExportVideo") is not True or row.get("IsExportAudio") is not data["with_audio"]\n        or type(row.get("FormatWidth")) is not int or row["FormatWidth"] != 1920\n        or type(row.get("FormatHeight")) is not int or row["FormatHeight"] != 1080\n        or row.get("VideoFormat") != format_names[0] or row.get("VideoCodec") != codec_names[0]\n        or not math.isfinite(fps) or abs(fps - data["fps"]) > 0.001):\n    raise ValueError("created delivery job differs from fixed target or timeline settings")\nfields = ("JobId", "TargetDir", "OutputFilename", "TimelineName", "RenderMode", "MarkIn", "MarkOut",\n          "IsExportVideo", "IsExportAudio", "FormatWidth", "FormatHeight", "FrameRate", "VideoCodec", "VideoFormat")\nvalue = {"success": True, "job_id": job_id, "before_job_ids": before_ids,\n         "format_binding": {"format": "mp4", "codec": "H264", "format_label": format_names[0], "codec_label": codec_names[0]},\n         "after_job_ids": after_ids, "job": {key: row.get(key) for key in fields}}\n'


def stopped_before_enqueue_digest(params, context, preflight):
    """Reconstruct only control-flow digests; never expose a runnable old write."""
    spec, script, _ = compile_production_action('render','delivery_create_job',params,context,preflight=preflight)
    needle='\n'+spec.body+'\nresult = {"value": value, "context": context()}\n'
    if script.count(needle)!=1:
        raise ValueError('historical delivery create body is ambiguous')
    script=script.replace(needle,'\n'+CREATE_V1_BODY+'\nresult = {"value": value, "context": context()}\n',1)
    lines=script.splitlines()
    stopped=[i for i,line in enumerate(lines,1) if line.strip()=='raise ValueError("'+REJECTED_SETTINGS+'")']
    enqueues=[i for i,line in enumerate(lines,1) if 'p.AddRenderJob()' in line]
    if len(stopped)!=1 or len(enqueues)!=1 or enqueues[0]<=stopped[0]:
        raise ValueError('historical delivery failure is not before its sole enqueue')
    number=stopped[0]
    error=('Traceback (most recent call last):\n  File "<script>", line '+str(number)+', in <module>\n'
        +'    '+lines[number-1].strip()+'\nValueError: '+REJECTED_SETTINGS+'\n')
    return {'template_sha256':hashlib.sha256(script.encode()).hexdigest(),
        'error_sha256':hashlib.sha256(error.encode()).hexdigest(),
        'stopped_line':number,'enqueue_line':enqueues[0]}


def _same(a,b):
    from scripts.resolve_backend import canonical
    return canonical(a)==canonical(b)


def _digest(value):
    from scripts.resolve_backend import canonical
    return hashlib.sha256(canonical(value)).hexdigest()


def _settings_probe_script(context,settings):
    """Reconstruct the four retained single-setting diagnostic templates only."""
    import json
    encoded=json.dumps({'context':context,'settings':settings},sort_keys=True)
    return ('import json\ndata=json.loads('+repr(encoded)+')\np=resolve.GetProjectManager().GetCurrentProject()\nt=p.GetCurrentTimeline() if p else None\n'
        'if not p or not t or {"project_id":p.GetUniqueId(),"timeline_id":t.GetUniqueId()}!=data["context"] or p.IsRenderingInProgress() or p.GetRenderJobList()!=[]:\n'
        '    raise ValueError("diagnostic target changed or queue is not empty")\nvalue=p.SetRenderSettings(data["settings"])\n'
        'if type(value) is not bool or p.GetRenderJobList()!=[] or p.IsRenderingInProgress():\n'
        '    raise ValueError("diagnostic settings response or queue changed")\n'
        'result={"context":data["context"],"settings":data["settings"],"accepted":value,"rendering":False,"jobs":[]}\n')


def _checked_close(value):
    expected={'client_close_completed':True,'parent_exit_observed':True,'process_group_cleanup_attempted':True,
        'all_children_exit_verified':False,'resolve_side_quiescence_verified':False}
    if not _same(value,expected):raise ValueError('delivery restart client closure facts differ')


def verify_failed_delivery_create(workspace,plan_path,digest,*,authority_directory=None):
    """File-only control-flow proof; never a grade, render or retry approval."""
    import math,os,re
    from scripts.resolve_music_reconciliation import Evidence,_inventory,_journal_stamp
    from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION
    from scripts.resolve_production_backend import MAX_EVENT
    from scripts.resolve_task_backend import _plan,task_backend,OFFICIAL
    from scripts.resolve_recovered_timeline_backend import RecoveredGradeCheckpointBackend
    workspace,plan_path=Path(workspace),Path(plan_path)
    if workspace.resolve(strict=True)!=workspace or plan_path.resolve(strict=True)!=plan_path or plan_path.parent.parent!=workspace/'work':
        raise ValueError('delivery restart requires its exact canonical task')
    _,plan=_plan(workspace,plan_path,digest)
    if task_backend(workspace,str(plan_path),digest)['backend']!=OFFICIAL:
        raise ValueError('delivery restart requires the immutable official task')
    job=plan_path.parent;evidence=Evidence();evidence.directory(workspace);evidence.directory(job)
    aliases={}
    if authority_directory is None:
        active_path=workspace/'work'/ACTIVE_NATIVE_WRITE;session_path=workspace/'work'/OFFICIAL_NATIVE_SESSION
    else:
        archive=Path(authority_directory)
        if (archive.name!='authority' or archive.parent.parent!=job
                or not re.fullmatch(r'native-official-delivery-preenqueue-recovery-[0-9a-f]{32}',archive.parent.name)):
            raise ValueError('delivery restart authority archive is outside its task')
        evidence.directory(archive.parent);evidence.directory(archive)
        active_path=archive/'original-active-authority.json';session_path=archive/'original-session-authority.json'
        aliases={str(workspace/'work'/ACTIVE_NATIVE_WRITE):str(active_path),str(workspace/'work'/OFFICIAL_NATIVE_SESSION):str(session_path)}
    active=evidence.pin(active_path);session=evidence.pin(session_path)
    journal=Path(active.get('journal_directory',''))
    if journal.parent!=job or not re.fullmatch(r'native-official-recovered-delivery-[0-9a-f]{32}',journal.name):
        raise ValueError('delivery restart original native journal is outside its task')
    evidence.directory(journal);binding=evidence.pin(journal/'binding.json')
    backend=RecoveredGradeCheckpointBackend(workspace,str(plan_path),digest);backend._bind_environment();backend._check_anchors()
    expected={'format':'montage-official-timeline-1','backend':OFFICIAL,'job_id':job.name,'plan_path':str(plan_path),
        'plan_sha256':digest,'purpose':'deliver_recovered_music','client_code_sha256':AUDITED_CREATE_CODE,
        'official_binary_sha256':AUDITED_BINARY,'resolve_version':'21.1',
        'assembly_evidence_sha256':_digest(backend.anchors),'source_bindings_sha256':_digest(backend.sources)}
    if not _same(binding,expected):raise ValueError('delivery restart old runtime or task binding is unaudited')
    for p,sha in backend.anchors.items():
        evidence.pin(Path(p),json_file=False,limit=128*1024*1024)
        if evidence.anchors[p]!=sha:raise ValueError('delivery restart original lineage changed')
    context=backend.expected_context
    wanted_active={'format':'montage-active-native-write-1','backend':OFFICIAL,'job_id':job.name,'plan_sha256':digest,
        'operation_id':'operation-0003','journal_directory':str(journal),'expected_context':context}
    if (not _same(active,wanted_active) or type(session) is not dict
            or set(session)!={'format','job_id','plan_sha256','journal_directory','owner_pid'}
            or session.get('format')!='montage-official-native-session-1' or session.get('job_id')!=job.name
            or session.get('plan_sha256')!=digest or session.get('journal_directory')!=str(journal)
            or type(session.get('owner_pid')) is not int or session['owner_pid']<=0):
        raise ValueError('delivery restart original authority pair differs')
    clocks=list(journal.glob('source-clock-proof-*.json'))
    if len(clocks)!=1:raise ValueError('delivery restart requires one original source-clock receipt')
    names={'binding.json','initial-native-context.json','CurrentGradeReadback.drp','checkpoint-proof.json','delivery-track-readback.json',
        'unknown-client-close.json',clocks[0].name}
    for i in (1,2):names.update('operation-'+str(i).zfill(4)+'.'+s+'.json' for s in ('prepared','dispatched','observed','verified','authority'))
    names.update('operation-0003.'+s+'.json' for s in ('prepared','dispatched','unknown'))
    inventory=_inventory(journal)
    if inventory[0]!=names:raise ValueError('delivery restart original journal has extra or incomplete operations')
    initial=evidence.pin(journal/'initial-native-context.json')
    if not _same(initial,{'database_type':'Disk','identity':{**context,
            'project_name':backend.receipt['project']['name'],'timeline_name':backend.receipt['working_timeline']['name']},
            'resolve_version':'21.1.0.14'}):
        raise ValueError('delivery restart initial native connection differs')
    previous=None;records={}
    keys=[('project_manager','export_recovery_project'),('timeline','export'),('render','delivery_create_job')]
    for i,key in enumerate(keys,1):
        stem='operation-'+str(i).zfill(4);p=evidence.pin(journal/(stem+'.prepared.json'));d=evidence.pin(journal/(stem+'.dispatched.json'))
        if (set(p)!=set(binding)|{'operation_id','tool','action','params','expected_context','template_sha256','preflight','source_clock_gate'}
                or any(not _same(p[k],v) for k,v in binding.items()) or p['operation_id']!=stem
                or (p['tool'],p['action'])!=key or not _same(p['expected_context'],context)
                or not _same(p['source_clock_gate'],plan.get('source_clock_validation'))
                or type(p.get('preflight')) is not dict or p['preflight'].get('rendering') is not False
                or not _same(p['preflight'].get('context'),context)
                or previous is not None and not _same(p['preflight'],previous)
                or set(d)!=set(p)|{'dispatched_at'}
                or not _same({k:v for k,v in d.items() if k!='dispatched_at'},p)
                or type(d['dispatched_at']) not in (float,int) or not math.isfinite(d['dispatched_at']) or d['dispatched_at']<=0):
            raise ValueError('delivery restart old operation chain differs')
        if i==3:
            trace=stopped_before_enqueue_digest(p['params'],context,p['preflight'])
            if p['template_sha256']!=trace['template_sha256']:raise ValueError('delivery restart historical create template differs')
            unknown=evidence.pin(journal/(stem+'.unknown.json'))
            wanted={'status':'unknown','automatic_retry_allowed':False,'failure':{'kind':'official_protocol_error',
                'diagnostic':{'reason':'official_script_error','exception_type':'ValueError',
                    'error_sha256':trace['error_sha256'],'reported_fixed_assertion':None}}}
            if not _same(unknown,wanted):raise ValueError('delivery restart failure is not the exact synchronous pre-enqueue assertion')
            records[i]=(p,None);break
        _,_,template=compile_production_action(*key,p['params'],context,preflight=p['preflight'])
        o=evidence.pin(journal/(stem+'.observed.json'));v=evidence.pin(journal/(stem+'.verified.json'));a=evidence.pin(journal/(stem+'.authority.json'))
        if (p['template_sha256']!=template or type(o) is not dict or set(o)!={'value','snapshot'}
                or not _same(o['snapshot'],p['preflight']) or v.get('status')!='verified'
                or set(v)!=set(p)|{'status','value','readback','verified_at','range_acceptance','artifact'}
                or any(not _same(v.get(k),x) for k,x in p.items())
                or not _same(v.get('value'),o['value']) or not _same(v.get('readback'),o['snapshot'])
                or type(v.get('verified_at')) not in (float,int) or not math.isfinite(v['verified_at']) or v['verified_at']<d['dispatched_at']
                or not _same(a,{**wanted_active,'operation_id':stem})):
            raise ValueError('delivery restart initial exports are not a closed verified prefix')
        artifact=v.get('artifact');path=Path(artifact.get('path','')) if type(artifact) is dict else Path()
        if i==1:
            if path!=journal/'CurrentGradeReadback.drp' or p['params']!={'name':backend.receipt['project']['name'],
                    'path':str(path),'expected_project_id':context['project_id']}:
                raise ValueError('delivery restart grade export target differs')
            ack={'success':True,'project_id':context['project_id'],'with_stills_and_luts':True}
            evidence.pin(path,json_file=False,limit=128*1024*1024)
            evidence.pin(journal/'checkpoint-proof.json')
            if artifact.get('grade_proof_sha256')!=evidence.anchors[str(journal/'checkpoint-proof.json')]:
                raise ValueError('delivery restart original grade proof changed')
        else:
            target=Path(p['params'].get('path',''))
            if (p['params'].get('format')!='fcpxml' or target.parent!=job/'live-source-clock-evidence'
                    or not re.fullmatch(r'native-source-clock-[0-9a-f]{32}\.fcpxml',target.name)
                    or path not in (target,target/'Info.fcpxml')):
                raise ValueError('delivery restart source-clock export target differs')
            ack={'success':True,'export_type':'EXPORT_FCPXML_1_10','export_subtype':'EXPORT_NONE'}
            evidence.pin(path,json_file=False,limit=8*1024*1024)
            clock=evidence.pin(clocks[0])
            if clock.get('clock',{}).get('xml_path')!=str(path) or clock['clock'].get('xml_sha256')!=artifact.get('sha256'):
                raise ValueError('delivery restart original source-clock receipt changed')
        if not _same(o['value'],ack) or evidence.anchors[str(path)]!=artifact.get('sha256'):
            raise ValueError('delivery restart initial export ACK or artifact changed')
        previous=o['snapshot'];records[i]=(p,v)
    track=evidence.pin(journal/'delivery-track-readback.json')
    if (track.get('job_id')!=job.name or track.get('plan_sha256')!=digest or not _same(track.get('context'),context)
            or track.get('snapshot_sha256')!=_digest(previous)):
        raise ValueError('delivery restart original track readback differs')
    attempt=job/'native-official-delivery';evidence.directory(attempt);attempt_inventory=_inventory(attempt)
    if attempt_inventory[0]!={'binding.json','create-dispatched.json'}:
        raise ValueError('delivery restart original attempt already has an enqueue ACK, start or extra work')
    state=evidence.pin(attempt/'binding.json');dispatch=evidence.pin(attempt/'create-dispatched.json')
    p=records[3][0];output=Path(state.get('output_path',''));folder=output.parent
    evidence.directory(folder);output_inventory=_inventory(folder)
    if (output_inventory[0] or output.name!='Film.mp4' or folder.parent!=job
            or set(state)!={'format','plan_sha256','job_path','output_path','directory_identity',
                'timeline_id','timeline_name','start_frame','end_frame','fps','with_audio'}
            or not re.fullmatch(r'final-[0-9a-f]{32}',folder.name)
            or state.get('format')!='montage-official-delivery-attempt-1' or state.get('job_path')!=str(job)
            or state.get('plan_sha256')!=digest or state.get('timeline_id')!=context['timeline_id']
            or state.get('timeline_name')!=backend.receipt['working_timeline']['name'] or state.get('with_audio') is not True
            or not _same(state.get('fps'),backend.receipt['timeline_fps'])
            or state.get('start_frame')!=p['preflight']['structure']['start_frame'] or state.get('end_frame')!=p['preflight']['structure']['end_frame']
            or state.get('directory_identity')!={'device':folder.stat().st_dev,'inode':folder.stat().st_ino}
            or not _same(p['params'],{'output_directory':str(folder),'fps':state['fps'],'with_audio':True})
            or not _same(dispatch,{'intent':p['params'],'automatic_retry_allowed':False})):
        raise ValueError('delivery restart original output or create claim differs')
    close=evidence.pin(journal/'unknown-client-close.json');_checked_close(close.get('client'))
    expected_close={'format':'montage-official-unknown-client-close-1','job_id':job.name,'plan_sha256':digest,
        'journal_directory':str(journal),'operation_outcome':'unknown','automatic_retry_allowed':False,
        'active_authority_sha256':evidence.anchors[str(active_path)],'session_authority_sha256':evidence.anchors[str(session_path)],
        'client':close['client']}
    if not _same(close,expected_close):raise ValueError('delivery restart original client closure binding differs')
    # Diagnostic setters are separate calls, never a successful enqueue. Their
    # records stay immutable and must be accounted for before any retirement.
    diagnostic=_verify_settings_diagnostic(job,digest,context,p['preflight'],evidence,aliases,p['params']['fps'])
    backend._check_anchors();evidence.check()
    watched={journal:inventory,attempt:attempt_inventory,folder:output_inventory}
    if diagnostic is not None:watched[Path(diagnostic['directory'])]=diagnostic['inventory']
    if any(_inventory(path)!=inv for path,inv in watched.items()):raise ValueError('delivery restart old inventory changed')
    evidence.check_identities()
    if any(_journal_stamp(path)!=inv[1] for path,inv in watched.items()):raise ValueError('delivery restart old directory changed')
    return {'format':'montage-delivery-no-enqueue-prefix-1','job_id':job.name,'plan_sha256':digest,'context':context,
        'original_journal':str(journal),'original_attempt':str(attempt),'original_output':str(output),
        'original_session':session,'authority_paths':{'active':str(active_path),'session':str(session_path)},
        'active_authority_sha256':evidence.anchors[str(active_path)],'session_authority_sha256':evidence.anchors[str(session_path)],
        'preflight':p['preflight'],'trace':trace,'anchors':dict(evidence.anchors),
        'inventories':{str(path):{'names':sorted(inv[0]),'stamp':list(inv[1])} for path,inv in watched.items()},
        'diagnostic':None if diagnostic is None else diagnostic['directory'],
        'original_outcome':'unknown','original_retry_allowed':False,'old_enqueue_not_reached':True,
        'current_grade_verified':False,'render_globals_unchanged':False,'new_render_authorized':False}


def _postflight_matches(snapshot,preflight):
    from scripts.resolve_capture_backend import frame_timecode
    if type(snapshot) is not dict or snapshot.get('rendering') is not False:
        return False
    if not _same({k:v for k,v in snapshot.items() if k!='view'},
                 {k:v for k,v in preflight.items() if k!='view'}):
        return False
    view=snapshot.get('view');structure=preflight.get('structure',{})
    if type(view) is not dict or set(view)!={'page','timecode'}:return False
    end=structure.get('end_frame');start=structure.get('start_timecode')
    if type(end) is not int or type(start) is not str:return False
    expected={'page':'deliver','timecode':frame_timecode(end-1,
        preflight['inspection']['timeline_frame_rate'],drop=';' in start)}
    return _same(view,preflight.get('view')) or _same(view,expected)


def _verify_settings_diagnostic(job,digest,context,preflight,evidence,aliases,fps):
    import os,re
    from scripts.resolve_music_reconciliation import _inventory
    claim_path=job/'delivery-settings-diagnostic-claim.json'
    if not os.path.lexists(claim_path):return None
    claim=evidence.pin(claim_path);directory=Path(claim.get('journal_directory',''))
    if (directory.parent!=job
            or not re.fullmatch(r'native-official-delivery-settings-diagnostic-[0-9a-f]{32}',directory.name)):
        raise ValueError('delivery settings diagnostic is outside its exact task')
    evidence.directory(directory)
    pairs=[{'FrameRate':fps},
        {'ReplaceExistingFilesInPlace':False},{'AudioCodec':'aac'},{'AudioSampleRate':48000}]
    expected={'format':'montage-delivery-settings-diagnostic-claim-1','job_id':job.name,'plan_sha256':digest,
        'journal_directory':str(directory),'settings':pairs,'new_job_creates':0,'new_starts':0,'automatic_retry_allowed':False}
    if not _same(claim,expected):raise ValueError('delivery settings diagnostic exclusive claim differs')
    inventory=_inventory(directory);names={'binding.json','before-snapshot.json','client-close.json','business-result.json'}
    for i in range(1,5):names.update('operation-'+str(i).zfill(4)+'.'+s+'.json' for s in ('prepared','dispatched','observed','verified'))
    if inventory[0]!=names:raise ValueError('delivery settings diagnostic has incomplete or extra operations')
    binding=evidence.pin(directory/'binding.json');journal=Path(binding.get('original_journal',''))
    if journal.parent!=job or not re.fullmatch(r'native-official-recovered-delivery-[0-9a-f]{32}',journal.name):
        raise ValueError('delivery settings diagnostic original journal differs')
    expected_anchors={str(p):evidence.anchors.get(str(p)) for p in journal.iterdir() if p.is_file()}
    for original,archived in aliases.items():expected_anchors[original]=evidence.anchors.get(archived)
    if not aliases:
        from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION
        for name in (ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION):
            p=job.parent/name;expected_anchors[str(p)]=evidence.anchors.get(str(p))
    if any(v is None for v in expected_anchors.values()):raise ValueError('delivery settings diagnostic lacks original anchors')
    wanted={'format':'montage-delivery-settings-diagnostic-1','job_id':job.name,'plan_sha256':digest,
        'original_journal':str(journal),'expected_context':context,'anchors':expected_anchors,
        'official_binary_sha256':AUDITED_BINARY,'original_outcome':'unknown','original_authority_retirement_allowed':False}
    if not _same(binding,wanted):raise ValueError('delivery settings diagnostic runtime or original anchors differ')
    before=evidence.pin(directory/'before-snapshot.json')
    if not _postflight_matches(before,preflight):raise ValueError('delivery settings diagnostic initial snapshot differs')
    rows=[]
    for i,(settings,accepted) in enumerate(zip(pairs,(True,False,True,True)),1):
        stem='operation-'+str(i).zfill(4);intent={'expected_context':context,'settings':settings,
            'script_sha256':hashlib.sha256(_settings_probe_script(context,settings).encode()).hexdigest(),
            'no_enqueue_or_start':True}
        for suffix in ('prepared','dispatched'):
            if not _same(evidence.pin(directory/(stem+'.'+suffix+'.json')),intent):
                raise ValueError('delivery settings diagnostic fixed single-key dispatch differs')
        observed=evidence.pin(directory/(stem+'.observed.json'))
        row={'context':context,'settings':settings,'accepted':accepted,'rendering':False,'jobs':[]}
        if (type(observed) is not dict or set(observed)!={'response','snapshot'}
                or not _same(observed['response'],row) or not _postflight_matches(observed['snapshot'],preflight)):
            raise ValueError('delivery settings diagnostic typed readback differs')
        verified={'settings':settings,'accepted':accepted,'native_queue_unchanged':True,'old_outcome':'unknown'}
        if not _same(evidence.pin(directory/(stem+'.verified.json')),verified):
            raise ValueError('delivery settings diagnostic verified result differs')
        rows.append(row)
    _checked_close(evidence.pin(directory/'client-close.json'))
    wanted={'status':'bounded_delivery_settings_diagnostic_completed','settings':rows,'original_authority_preserved':True,
        'original_outcome':'unknown','new_job_creates':0,'new_starts':0,'authority_retirement_allowed':False,'final_film':False}
    if not _same(evidence.pin(directory/'business-result.json'),wanted):
        raise ValueError('delivery settings diagnostic completion differs')
    return {'directory':str(directory),'inventory':inventory}


RESTART_DIRECTORY = r'native-official-delivery-preenqueue-recovery-[0-9a-f]{32}'
INTENT = 'delivery-restart-intent.json'
AUDITED_RESTART_CODESETS = frozenset({
    # Signed candidate83 recovery independently verified before later source work.
    '5bf6ca482b871fdc49bd93debc01e63ac76fe4cf5497de16f347eda6afeb77e6',
})


def _normalized_prefix(workspace,prefix):
    import copy
    from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION
    value=copy.deepcopy(prefix)
    for key,name in (('active',ACTIVE_NATIVE_WRITE),('session',OFFICIAL_NATIVE_SESSION)):
        source=value['authority_paths'][key];original=str(Path(workspace)/'work'/name)
        sha=value['anchors'].pop(source);value['anchors'][original]=sha;value['authority_paths'][key]=original
    return value


def _ensure(path,value):
    import os
    from scripts.resolve_music_reconciliation import Evidence
    from scripts.resolve_production_backend import _event
    if os.path.lexists(path):
        if not _same(Evidence().pin(path),value):raise ValueError('delivery restart immutable transaction record differs')
    else:_event(path,value)


def _intent(workspace,plan_path,digest,evidence):
    import os,re
    from scripts.resolve_internal_transport import client_code_sha256
    job=plan_path.parent;value=evidence.pin(job/INTENT);directory=Path(value.get('journal_directory',''))
    if (set(value)!={'format','job_id','plan_path','plan_sha256','journal_directory','new_attempt_directory',
            'new_output_directory','prefix_sha256','authority_sha256','authority_stamps','client_code_sha256',
            'official_binary_sha256','original_outcome','original_retry_allowed','new_job_creates','new_starts'}
            or value['format']!='montage-delivery-preenqueue-recovery-intent-1'
            or value['job_id']!=job.name or value['plan_path']!=str(plan_path) or value['plan_sha256']!=digest
            or directory.parent!=job or not re.fullmatch(RESTART_DIRECTORY,directory.name)
            or value['client_code_sha256'] not in AUDITED_RESTART_CODESETS|{client_code_sha256()}
            or value['official_binary_sha256']!=AUDITED_BINARY or value['original_outcome']!='unknown'
            or value['original_retry_allowed'] is not False or type(value['new_job_creates']) is not int
            or value['new_job_creates']!=0 or type(value['new_starts']) is not int or value['new_starts']!=0
            or set(value['authority_sha256'])!={'active','session'} or set(value['authority_stamps'])!={'active','session'}):
        raise ValueError('delivery restart transaction task, runtime or identity differs')
    for key in ('active','session'):
        if (not re.fullmatch('[0-9a-f]{64}',str(value['authority_sha256'][key]))
                or type(value['authority_stamps'][key]) is not list or len(value['authority_stamps'][key])!=8
                or any(type(n) is not int for n in value['authority_stamps'][key])):
            raise ValueError('delivery restart original authority stamp differs')
    attempt=Path(value['new_attempt_directory']);output=Path(value['new_output_directory'])
    if (attempt.parent!=job or not re.fullmatch(r'native-official-delivery-restart-[0-9a-f]{32}',attempt.name)
            or output.parent!=job or not re.fullmatch(r'final-[0-9a-f]{32}',output.name)
            or attempt.resolve()!=attempt or output.resolve()!=output):
        raise ValueError('delivery restart selected paths escape the exact task')
    evidence.directory(directory)
    return value,directory,attempt,output


def _rename_exclusive(source,target):
    """Atomic no-overwrite move on the supported local host platforms."""
    import ctypes,errno,os,sys
    libc=ctypes.CDLL(None,use_errno=True)
    if sys.platform=='darwin':
        call=libc.renameatx_np;flags=4
    elif sys.platform.startswith('linux'):
        call=libc.renameat2;flags=1
    else:raise ValueError('atomic exclusive authority retirement is unavailable')
    call.argtypes=[ctypes.c_int,ctypes.c_char_p,ctypes.c_int,ctypes.c_char_p,ctypes.c_uint]
    call.restype=ctypes.c_int
    if call(-2 if sys.platform=='darwin' else -100,os.fsencode(source),
            -2 if sys.platform=='darwin' else -100,os.fsencode(target),flags):
        error=ctypes.get_errno();raise OSError(error,os.strerror(error),str(source))


def _marker_matches(path,intent,key,*,moved=False):
    from scripts.resolve_pending_quarantine import _file_stamp
    from scripts.resolve_navigation_verifier import _stable_read
    expected=intent['authority_stamps'][key]
    first=list(_file_stamp(path));sha=_stable_read(path)[1];last=list(_file_stamp(path))
    indices=[i for i in range(8) if not moved or i!=4]  # rename changes ctime, never inode or content.
    return first==last and all(first[i]==expected[i] for i in indices) and sha==intent['authority_sha256'][key]


def _pair_state(workspace,intent):
    import os
    from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION
    present={};stage=Path(intent['journal_directory'])/'retired-authority'
    for key,name in (('active',ACTIVE_NATIVE_WRITE),('session',OFFICIAL_NATIVE_SESSION)):
        path=workspace/'work'/name;target=stage/(key+'.json');present[key]=os.path.lexists(path)
        if present[key] and (os.path.lexists(target) or not _marker_matches(path,intent,key)):
            raise ValueError('delivery restart refuses changed or foreign global authority')
        if os.path.lexists(target) and not _marker_matches(target,intent,key,moved=True):
            raise ValueError('delivery restart staged authority differs')
        if not present[key] and not os.path.lexists(target):
            raise ValueError('delivery restart original authority is missing from both locations')
    if present['session'] and not present['active']:raise ValueError('delivery restart authority retirement order differs')
    return present


def _blocker_value(intent):
    return {'format':'montage-delivery-retirement-blocker-1','intent_sha256':_digest(intent),
            'journal_directory':intent['journal_directory'],'job_id':intent['job_id'],'plan_sha256':intent['plan_sha256']}


def _retire_blocker(workspace,directory,intent):
    import os
    from scripts.resolve_internal_instance import DELIVERY_RETIREMENT_BLOCKER
    from scripts.resolve_music_reconciliation import Evidence
    from scripts.resolve_pending_quarantine import _sync
    source=workspace/'work'/DELIVERY_RETIREMENT_BLOCKER;target=directory/'retired-blocker.json'
    value=_blocker_value(intent)
    if os.path.lexists(target):
        if not _same(Evidence().pin(target),value):raise ValueError('retired delivery blocker differs')
        if os.path.lexists(source):raise ValueError('foreign retirement blocker remains after sealed recovery')
        return
    from scripts.resolve_pending_quarantine import _file_stamp
    original_stamp=_file_stamp(source)
    proof=Evidence();proof.pin(source)
    if not _same(proof.pin(source),value):raise ValueError('foreign delivery retirement blocker')
    proof.check();_rename_exclusive(source,target);_sync(source.parent);_sync(directory)
    try:
        if not _same(Evidence().pin(target),value) or (target.stat().st_dev,target.stat().st_ino)!=original_stamp[:2]:
            raise ValueError('delivery blocker changed during retirement')
    except BaseException:
        if not os.path.lexists(source):_rename_exclusive(target,source);_sync(source.parent);_sync(directory)
        raise


def _read_requests(prefix):
    return [('connection','capability_context','connection','context',{}),
        ('before','production','production','snapshot',{'full':True,'inspection':True,'view':True,'source_color':True,'grades':True,'gallery':True}),
        ('queue_before','capability','capability','render_jobs',prefix['context']),
        ('after','production','production','snapshot',{'full':True,'inspection':True,'view':True,'source_color':True,'grades':True,'gallery':True}),
        ('queue_after','capability','capability','render_jobs',prefix['context'])]


def _check_observation(value,prefix):
    from scripts.resolve_official_actions import compile_action
    if (type(value) is not dict or set(value)!={'format','job_id','plan_sha256','readbacks','client_close',
            'new_job_creates','new_starts','original_outcome','current_grade_verified','render_globals_unchanged'}
            or value['format']!='montage-delivery-preenqueue-readback-1' or value['job_id']!=prefix['job_id']
            or value['plan_sha256']!=prefix['plan_sha256'] or type(value['new_job_creates']) is not int
            or value['new_job_creates']!=0 or type(value['new_starts']) is not int or value['new_starts']!=0
            or value['original_outcome']!='unknown' or value['current_grade_verified'] is not False
            or value['render_globals_unchanged'] is not False or type(value['readbacks']) is not dict
            or set(value['readbacks'])!={r[0] for r in _read_requests(prefix)}):
        raise ValueError('delivery restart native observation differs')
    snapshots=[]
    for name,kind,tool,action,params in _read_requests(prefix):
        if kind=='production':_,_,template=compile_production_action(tool,action,params,prefix['context'])
        else:_,_,template=compile_action(tool,action,params)
        row=value['readbacks'][name]
        if type(row) is not dict or set(row)!={'template_sha256','response'} or row['template_sha256']!=template:
            raise ValueError('delivery restart fixed getter template differs')
        response=row['response']
        if kind=='production':
            if (type(response) is not dict or set(response)!={'value','context'}
                    or not _same(response['context'],prefix['context']) or not _postflight_matches(response['value'],prefix['preflight'])):
                raise ValueError('delivery restart native snapshot changed unrelated task state')
            snapshots.append(response['value'])
        elif name.startswith('queue'):
            if not _same(response,{'jobs':[]}):raise ValueError('delivery restart observed a nonempty native queue')
        else:
            if (type(response) is not dict or set(response)!={'identity','database_type','resolve_version'}
                    or response['database_type']!='Disk' or response['resolve_version']!='21.1.0.14'
                    or response.get('identity',{}).get('project_id')!=prefix['context']['project_id']
                    or response['identity'].get('timeline_id')!=prefix['context']['timeline_id']):
                raise ValueError('delivery restart current local connection changed')
    if not _same(snapshots[0],snapshots[1]):raise ValueError('delivery restart changed during its read-only observation')
    _checked_close(value['client_close'])


def _publication(intent,prefix,observation,output_record):
    return {'format':'montage-delivery-preenqueue-recovery-publication-1','job_id':prefix['job_id'],
        'plan_sha256':prefix['plan_sha256'],'journal_directory':intent['journal_directory'],
        'intent_sha256':_digest(intent),'prefix_sha256':intent['prefix_sha256'],
        'original_journal':prefix['original_journal'],'original_attempt':prefix['original_attempt'],
        'authority_sha256':intent['authority_sha256'],'observation_sha256':_digest(observation),
        'new_attempt_directory':intent['new_attempt_directory'],'new_output_directory':intent['new_output_directory'],
        'new_output_identity':output_record['identity'],'original_outcome':'unknown','original_retry_allowed':False,
        'old_enqueue_not_reached':True,'new_job_creates':0,'new_starts':0,'current_grade_verified':False,
        'render_globals_unchanged':False,'new_render_authorized':False,'audio_review':'audio_not_reviewed','final_film':False}


def _seal(publication):
    return {'format':'montage-delivery-preenqueue-recovery-seal-1','publication_sha256':_digest(publication),
        'original_authority_retired':True,'original_outcome':'unknown','original_retry_allowed':False,
        'old_enqueue_not_reached':True,'new_job_creates':0,'new_starts':0,'final_film':False}


def validate_delivery_restart_publication(workspace,plan_path,digest,*,_pending=False,_retiring_blocker=False,_scope_sink=None):
    """Resolve a distinct attempt only from a sealed, independently checked proof."""
    import os
    from scripts.resolve_music_reconciliation import Evidence,_inventory,_journal_stamp
    workspace,plan_path=Path(workspace),Path(plan_path);job=plan_path.parent
    if workspace.resolve(strict=True)!=workspace or plan_path.resolve(strict=True)!=plan_path or job.parent!=workspace/'work':
        raise ValueError('delivery restart publication requires its canonical task')
    evidence=Evidence();evidence.directory(workspace);evidence.directory(job)
    intent,directory,attempt,output=_intent(workspace,plan_path,digest,evidence)
    archive=evidence.directory(directory/'authority');inventory=_inventory(directory);archive_inventory=_inventory(archive)
    names={'authority','retired-authority','retired-blocker.json','prefix.json','current-readback.json','new-output.json','publication-ready.json','publication-seal.json'}
    if _pending:
        names.remove('publication-seal.json');names.remove('retired-blocker.json')
    elif _retiring_blocker:names.remove('retired-blocker.json')
    if inventory[0]!=names or archive_inventory[0]!={'original-active-authority.json','original-session-authority.json'}:
        raise ValueError('delivery restart publication has incomplete or extra evidence')
    retired=evidence.directory(directory/'retired-authority')
    retired_inventory=_inventory(retired)
    if not _pending:
        if retired_inventory[0]!={'active.json','session.json'}:raise ValueError('delivery retirement lacks both original authorities')
        for key in ('active','session'):
            if not _marker_matches(retired/(key+'.json'),intent,key,moved=True):raise ValueError('retired authority differs')
        if _retiring_blocker:
            from scripts.resolve_internal_instance import DELIVERY_RETIREMENT_BLOCKER
            blocker=evidence.pin(workspace/'work'/DELIVERY_RETIREMENT_BLOCKER)
        else:blocker=evidence.pin(directory/'retired-blocker.json')
        if not _same(blocker,_blocker_value(intent)):
            raise ValueError('retired blocker differs')
    elif not retired_inventory[0].issubset({'active.json','session.json'}):
        raise ValueError('delivery staging has extra authority')
    prefix=verify_failed_delivery_create(workspace,plan_path,digest,authority_directory=archive)
    normalized=_normalized_prefix(workspace,prefix)
    if not _same(evidence.pin(directory/'prefix.json'),normalized) or _digest(normalized)!=intent['prefix_sha256']:
        raise ValueError('delivery restart original prefix changed')
    for key in ('active','session'):
        if prefix[key+'_authority_sha256']!=intent['authority_sha256'][key]:
            raise ValueError('delivery restart archived original authority changed')
    for path,sha in prefix['anchors'].items():
        evidence.pin(Path(path),json_file=False,limit=128*1024*1024)
        if evidence.anchors[path]!=sha:raise ValueError('delivery restart bound input changed')
    evidence.directory(output);record=evidence.pin(directory/'new-output.json')
    identity={'device':output.stat().st_dev,'inode':output.stat().st_ino}
    if not _same(record,{'format':'montage-delivery-restart-output-1','path':str(output),'identity':identity}):
        raise ValueError('delivery restart output directory was replaced')
    observation=evidence.pin(directory/'current-readback.json');_check_observation(observation,prefix)
    publication=_publication(intent,prefix,observation,record)
    for path in (directory/'publication-ready.json',job/PUBLICATION):
        if not _same(evidence.pin(path),publication):raise ValueError('delivery restart publication pointer differs')
    if not _pending and not _same(evidence.pin(directory/'publication-seal.json'),_seal(publication)):
        raise ValueError('delivery restart authority retirement seal differs')
    if os.path.lexists(attempt):
        if _pending:raise ValueError('delivery restart attempt appeared before its recovery was sealed')
        evidence.directory(attempt)
    orphans=list(job.glob('native-official-delivery-restart-*'))
    if len(orphans)>1 or any(p!=attempt for p in orphans):raise ValueError('delivery restart has an unbound or duplicate attempt')
    evidence.check()
    if (_inventory(directory)!=inventory or _inventory(archive)!=archive_inventory
            or _inventory(retired)!=retired_inventory):
        raise ValueError('delivery restart publication inventory changed')
    from scripts.resolve_music_reconciliation import _inventory as scan
    for path,inv in prefix['inventories'].items():
        if scan(Path(path))!=(set(inv['names']),tuple(inv['stamp'])):raise ValueError('delivery restart original history changed')
    evidence.check_identities()
    if (_journal_stamp(directory)!=inventory[1] or _journal_stamp(archive)!=archive_inventory[1]
            or any(_journal_stamp(Path(path))!=tuple(inv['stamp']) for path,inv in prefix['inventories'].items())):
        raise ValueError('delivery restart directory changed after final file checks')
    if _scope_sink is not None:
        if _pending or _retiring_blocker or type(_scope_sink) is not list or _scope_sink:
            raise ValueError('delivery selection scope requires one fully sealed fresh proof')
        watched={str(directory):inventory,str(archive):archive_inventory,str(retired):retired_inventory}
        watched.update({path:(set(inv['names']),tuple(inv['stamp'])) for path,inv in prefix['inventories'].items()})
        # Retired marker content is an internal dependency too. Keep the public
        # selection anchors stable while requiring hash and full identity on hits.
        retired_evidence=Evidence()
        for key in ('active','session'):
            retired_evidence.pin(retired/(key+'.json'))
            if not _marker_matches(retired/(key+'.json'),intent,key,moved=True):
                raise ValueError('retired authority changed while capturing selection scope')
        retired_evidence.check()
        _scope_sink.append((evidence,watched,retired_evidence))
    selection={'format':'montage-delivery-attempt-selection-1','publication_path':str(job/PUBLICATION),
        'publication_sha256':evidence.anchors[str(job/PUBLICATION)],'attempt_path':str(attempt),
        'output_path':str(output/'Film.mp4'),'output_directory_identity':identity}
    return {'status':'old_delivery_no_enqueue_recovery_verified','mode':'restart','attempt_path':str(attempt),
        'output_path':str(output/'Film.mp4'),'selection_binding':selection,'anchors':dict(evidence.anchors),
        'original_outcome':'unknown','original_retry_allowed':False,'new_render_authorized':False,'final_film':False}


async def recover_delivery_settings(workspace,plan_path,digest):
    """Archive one stopped-before-enqueue attempt; never create or start a job."""
    import fcntl,os,re,stat,uuid
    from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION,DELIVERY_RETIREMENT_BLOCKER
    from scripts.resolve_internal_transport import client_code_sha256
    from scripts.resolve_music_reconciliation import Evidence,_inventory,_journal_stamp
    from scripts.resolve_pending_quarantine import _file_stamp,_preserve_bytes,_sync
    from scripts.resolve_production_backend import _event,_sha
    from scripts.resolve_official_actions import compile_action
    from scripts.resolve_official_mcp import OfficialMCP,OFFICIAL_BINARY
    workspace,plan_path=Path(workspace),Path(plan_path);job=plan_path.parent
    if workspace.resolve(strict=True)!=workspace or plan_path.resolve(strict=True)!=plan_path or job.parent!=workspace/'work':
        raise ValueError('delivery settings recovery requires its exact canonical task')
    lock=workspace/'work/.resolve-internal-host.lock';fd=os.open(lock,os.O_RDWR|os.O_NOFOLLOW|os.O_NONBLOCK)
    try:
        original=os.fstat(fd);identity=lambda s:(s.st_dev,s.st_ino,s.st_mode,s.st_uid,s.st_nlink)
        if not stat.S_ISREG(original.st_mode) or original.st_uid!=os.getuid() or original.st_nlink!=1 or original.st_mode&0o077:
            raise ValueError('unsafe delivery settings recovery host lock')
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        def lease():
            if lock.resolve(strict=True)!=lock or identity(lock.lstat())!=identity(original) or identity(os.fstat(fd))!=identity(original):
                raise ValueError('delivery settings recovery host lease changed')
        lease()
        if not os.path.lexists(job/INTENT):
            prefix=verify_failed_delivery_create(workspace,plan_path,digest)
            directory=job/('native-official-delivery-preenqueue-recovery-'+uuid.uuid4().hex);directory.mkdir(mode=0o700);_sync(job)
            intent={'format':'montage-delivery-preenqueue-recovery-intent-1','job_id':job.name,'plan_path':str(plan_path),
                'plan_sha256':digest,'journal_directory':str(directory),
                'new_attempt_directory':str(job/('native-official-delivery-restart-'+uuid.uuid4().hex)),
                'new_output_directory':str(job/('final-'+uuid.uuid4().hex)),
                'prefix_sha256':_digest(_normalized_prefix(workspace,prefix)),
                'authority_sha256':{k:prefix[k+'_authority_sha256'] for k in ('active','session')},
                'authority_stamps':{k:list(_file_stamp(workspace/'work'/name)) for k,name in
                    (('active',ACTIVE_NATIVE_WRITE),('session',OFFICIAL_NATIVE_SESSION))},
                'client_code_sha256':client_code_sha256(),'official_binary_sha256':AUDITED_BINARY,
                'original_outcome':'unknown','original_retry_allowed':False,'new_job_creates':0,'new_starts':0}
            _event(job/INTENT,intent)
        evidence=Evidence();intent,directory,attempt,output=_intent(workspace,plan_path,digest,evidence)
        if os.path.lexists(directory/'publication-seal.json'):
            validate_delivery_restart_publication(workspace,plan_path,digest,
                _retiring_blocker=not os.path.lexists(directory/'retired-blocker.json'))
            _retire_blocker(workspace,directory,intent)
            result=validate_delivery_restart_publication(workspace,plan_path,digest);lease();return result
        if intent['client_code_sha256']!=client_code_sha256() or _sha(OFFICIAL_BINARY)!=AUDITED_BINARY:
            raise ValueError('delivery settings recovery runtime changed')
        blocker=workspace/'work'/DELIVERY_RETIREMENT_BLOCKER
        _ensure(blocker,_blocker_value(intent))
        stage=directory/'retired-authority'
        if not os.path.lexists(stage):stage.mkdir(mode=0o700);_sync(directory)
        evidence.directory(stage)
        present=_pair_state(workspace,intent)
        if os.path.lexists(attempt):raise ValueError('delivery restart attempt exists before retirement was sealed')
        archive=directory/'authority'
        if not os.path.lexists(archive):archive.mkdir(mode=0o700);_sync(directory)
        evidence.directory(archive)
        for key,name,saved in (('active',ACTIVE_NATIVE_WRITE,'original-active-authority.json'),
                               ('session',OFFICIAL_NATIVE_SESSION,'original-session-authority.json')):
            target=archive/saved
            if os.path.lexists(target):
                evidence.pin(target)
                if evidence.anchors[str(target)]!=intent['authority_sha256'][key]:raise ValueError('delivery restart archive changed')
            else:
                if not all(present.values()):raise ValueError('delivery restart partial retirement lacks its archive')
                _preserve_bytes(workspace/'work'/name,target,intent['authority_sha256'][key])
        prefix=verify_failed_delivery_create(workspace,plan_path,digest,authority_directory=archive)
        normalized=_normalized_prefix(workspace,prefix)
        if _digest(normalized)!=intent['prefix_sha256']:raise ValueError('delivery restart prefix changed after preservation')
        for path,sha in prefix['anchors'].items():
            evidence.pin(Path(path),json_file=False,limit=128*1024*1024)
            if evidence.anchors[path]!=sha:raise ValueError('delivery restart archive input changed')
        try:os.kill(prefix['original_session']['owner_pid'],0)
        except ProcessLookupError:pass
        else:raise ValueError('original stopped delivery owner is still alive')
        if not os.path.lexists(output):output.mkdir(mode=0o700);_sync(job)
        evidence.directory(output)
        if list(output.iterdir()):raise ValueError('delivery restart fresh output directory is not empty')
        output_record={'format':'montage-delivery-restart-output-1','path':str(output),
            'identity':{'device':output.stat().st_dev,'inode':output.stat().st_ino}}
        _ensure(directory/'new-output.json',output_record);_ensure(directory/'prefix.json',normalized)
        def check():
            lease();evidence.check_identities()
            if client_code_sha256()!=intent['client_code_sha256'] or _sha(OFFICIAL_BINARY)!=AUDITED_BINARY:
                raise ValueError('delivery settings recovery runtime changed before retirement')
            for path,inv in prefix['inventories'].items():
                if _inventory(Path(path))!=(set(inv['names']),tuple(inv['stamp'])):
                    raise ValueError('delivery settings recovery original inventory changed')
            if list(output.iterdir()):raise ValueError('delivery settings recovery output is no longer empty')
            if os.path.lexists(attempt):raise ValueError('delivery restart attempt appeared before its recovery was sealed')
            evidence.check_identities()
            if any(_journal_stamp(Path(path))!=tuple(inv['stamp']) for path,inv in prefix['inventories'].items()):
                raise ValueError('delivery settings recovery original directory changed')
            lease();_pair_state(workspace,intent)
            if not _same(Evidence().pin(blocker),_blocker_value(intent)):
                raise ValueError('delivery retirement blocker changed')
        if not all(present.values()) and not os.path.lexists(directory/'publication-ready.json'):
            raise ValueError('delivery restart partial retirement has no durable readiness')
        reads={}
        async with OfficialMCP() as client:
            for name,kind,tool,action,params in _read_requests(prefix):
                check()
                if kind=='production':spec,script,template=compile_production_action(tool,action,params,prefix['context'])
                else:spec,script,template=compile_action(tool,action,params)
                if spec.writes:raise ValueError('delivery recovery observer cannot mutate Resolve')
                response=await client._fixed_script(script);check()
                reads[name]={'template_sha256':template,'response':response}
        check()
        observation={'format':'montage-delivery-preenqueue-readback-1','job_id':job.name,'plan_sha256':digest,
            'readbacks':reads,'client_close':client.close_evidence(),'new_job_creates':0,'new_starts':0,
            'original_outcome':'unknown','current_grade_verified':False,'render_globals_unchanged':False}
        _check_observation(observation,prefix);_ensure(directory/'current-readback.json',observation)
        publication=_publication(intent,prefix,observation,output_record)
        _ensure(directory/'publication-ready.json',publication);_ensure(job/PUBLICATION,publication)
        verified=validate_delivery_restart_publication(workspace,plan_path,digest,_pending=True)
        for path,sha in verified['anchors'].items():
            evidence.pin(Path(path),json_file=False,limit=128*1024*1024)
            if evidence.anchors[path]!=sha:raise ValueError('delivery recovery publication changed before retirement')
        check();evidence.check();present=_pair_state(workspace,intent)
        for key,name in (('session',OFFICIAL_NATIVE_SESSION),('active',ACTIVE_NATIVE_WRITE)):
            check()
            if present[key]:
                source=workspace/'work'/name;target=stage/(key+'.json')
                _rename_exclusive(source,target);_sync(source.parent);_sync(stage)
                if not _marker_matches(target,intent,key,moved=True):
                    if not os.path.lexists(source):
                        _rename_exclusive(target,source);_sync(source.parent);_sync(stage)
                    raise ValueError('foreign global authority moved during retirement; preserved without deletion')
        check();_ensure(directory/'publication-seal.json',_seal(publication))
        validate_delivery_restart_publication(workspace,plan_path,digest,_retiring_blocker=True)
        _retire_blocker(workspace,directory,intent)
        result=validate_delivery_restart_publication(workspace,plan_path,digest);lease();return result
    finally:os.close(fd)


def _select_delivery_attempt_uncached(job,digest,*,_scope_sink=None):
    """Select history, never reopen it or confer native write permission."""
    import os
    job=Path(job)
    from scripts.resolve_delivery_start_restart import has_recovery_artifacts,validate_delivery_start_restart_publication
    if has_recovery_artifacts(job):
        return validate_delivery_start_restart_publication(job.parent.parent,job/'assembly-plan.json',digest,_scope_sink=_scope_sink)
    recovery_present=(any(os.path.lexists(job/name) for name in (INTENT,PUBLICATION))
        or any(job.glob('native-official-delivery-preenqueue-recovery-*'))
        or any(job.glob('native-official-delivery-restart-*')))
    if not recovery_present:
        return {'mode':'initial','attempt_path':str(job/'native-official-delivery'),
                'selection_binding':None,'anchors':{}}
    return validate_delivery_restart_publication(job.parent.parent,job/'assembly-plan.json',digest,_scope_sink=_scope_sink)


def selected_delivery_directory(job,digest):
    return Path(select_delivery_attempt(job,digest)['attempt_path'])


def delivery_restart_recovery_state(job,digest,*,_read_scope=None):
    """Advice only; revalidation under the host lease remains mandatory."""
    import os
    from scripts.resolve_music_reconciliation import Evidence
    job=Path(job);workspace=job.parent.parent
    try:
        if os.path.lexists(job/INTENT):
            evidence=Evidence();intent,directory,attempt,output=_intent(workspace,job/'assembly-plan.json',digest,evidence)
            if os.path.lexists(directory/'publication-seal.json') and os.path.lexists(directory/'retired-blocker.json'):
                if _read_scope is None:
                    validate_delivery_restart_publication(workspace,job/'assembly-plan.json',digest)
                elif _selection_from_final_read(_read_scope,job,digest)['mode'] not in {'restart','restart_after_no_start'}:
                    raise ValueError('closed settings recovery has no verified restart selection')
                return None
            if os.path.lexists(attempt) or os.path.lexists(job/'final-current.json'):
                return 'publication_recovery_blocked'
            archive=directory/'authority'
            prefix=verify_failed_delivery_create(workspace,job/'assembly-plan.json',digest,
                authority_directory=archive if os.path.lexists(archive/'original-session-authority.json') else None)
            if _digest(_normalized_prefix(workspace,prefix))!=intent['prefix_sha256']:
                return 'publication_recovery_blocked'
            _pair_state(workspace,intent)
            evidence.check()
        else:
            verify_failed_delivery_create(workspace,job/'assembly-plan.json',digest)
        return 'delivery_settings_recovery_required'
    except (OSError,ValueError,TypeError,KeyError):
        return 'publication_recovery_blocked'


# Only synchronous verification stacks share this object. It contains no native
# client or permission, is never serialized, and cannot cross a native dispatch.
from contextvars import ContextVar
from contextlib import contextmanager
from functools import wraps
import copy as _copy

_SELECTION_SCOPE = ContextVar('delivery_selection_verification_scope',default=None)


class _FinalSelectionRead:
    """One synchronous final-state read; acquire a complete proof only if used."""
    def __init__(self,job,digest):
        from contextlib import ExitStack
        self.job=Path(job);self.digest=digest;self.stack=ExitStack()
        self.active=False;self.closed=False;self.started=False

    def __enter__(self):
        import os,threading
        if self.active or self.closed:raise ValueError('final selection read cannot be reused')
        self.owner=(os.getpid(),threading.get_ident(),_selection_task());self.active=True
        return self

    def select(self,job,digest):
        import os,threading
        if (not self.active or self.closed or self.job!=Path(job) or self.digest!=digest
                or self.owner!=(os.getpid(),threading.get_ident(),_selection_task())):
            raise ValueError('final selection read belongs to another task or lifetime')
        if not self.started:
            self.stack.enter_context(_delivery_selection_scope(self.job,self.digest));self.started=True
        return select_delivery_attempt(self.job,self.digest)

    def __exit__(self,*exc):
        try:return self.stack.__exit__(*exc)
        finally:self.active=False;self.closed=True


def _selection_from_final_read(read,job,digest):
    if type(read) is not _FinalSelectionRead:
        raise ValueError('final selection sharing requires its private active read')
    return read.select(job,digest)


def _selection_task():
    import asyncio
    try:return asyncio.current_task()
    except RuntimeError:return None


class _SelectionVerification:
    def __init__(self,job,digest):
        from scripts.resolve_internal_transport import client_code_sha256
        import os,threading
        self.owner=(os.getpid(),threading.get_ident());self.task=_selection_task()
        self.job=Path(job);self.digest=digest;self.runtime=client_code_sha256()
        sink=[]
        self.value=_select_delivery_attempt_uncached(self.job,digest,_scope_sink=sink)
        self.proof=sink[0] if self.value['mode'] in {'restart','restart_after_no_start'} and len(sink)==1 else None
        if self.value['mode']!='initial' and self.proof is None:
            raise ValueError('delivery selection scope has no complete internal evidence')
        self.closed=False

    def check(self):
        import os
        from scripts.resolve_internal_transport import client_code_sha256
        from scripts.resolve_music_reconciliation import _inventory,_journal_stamp
        import threading
        if (self.closed or self.owner!=(os.getpid(),threading.get_ident()) or self.task is not _selection_task()
                or client_code_sha256()!=self.runtime):
            raise ValueError('delivery verification scope runtime or lifetime changed')
        from scripts.resolve_delivery_start_restart import has_recovery_artifacts
        if self.value['mode']!='restart_after_no_start' and has_recovery_artifacts(self.job):
            raise ValueError('no-start recovery selection appeared during earlier verification')
        if self.proof is None:
            if (any(os.path.lexists(self.job/name) for name in (INTENT,PUBLICATION))
                    or any(self.job.glob('native-official-delivery-preenqueue-recovery-*'))
                    or any(self.job.glob('native-official-delivery-restart-*'))):
                raise ValueError('delivery recovery selection appeared during initial verification')
            return
        evidence,watched,retired_evidence=self.proof
        # Re-read all bound content and identities on every use. Only deep
        # historical reconstruction is shared, never a stat-only success flag.
        evidence.check();retired_evidence.check()
        for name,inventory in watched.items():
            if _inventory(Path(name))!=inventory:
                raise ValueError('delivery historical inventory changed inside verification scope')
        attempt=Path(self.value['attempt_path'])
        if os.path.lexists(attempt):evidence.directory(attempt)
        orphans=list(self.job.glob('native-official-delivery-restart-*'))
        first_attempt=Path(self.value.get('retained_attempt_path',str(attempt)))
        if len(orphans)>1 or any(p!=first_attempt for p in orphans):
            raise ValueError('delivery verification scope has a foreign or duplicate attempt')
        second=list(self.job.glob('native-official-delivery-start-restart-*'))
        if self.value['mode']=='restart_after_no_start' and (len(second)>1 or any(p!=attempt for p in second)):
            raise ValueError('delivery verification scope has an unbound second attempt')
        evidence.check_identities();retired_evidence.check_identities()
        if any(_journal_stamp(Path(name))!=inv[1] for name,inv in watched.items()):
            raise ValueError('delivery history directory changed after final scope inventory')
        if client_code_sha256()!=self.runtime:
            raise ValueError('delivery verification scope runtime changed during content checks')


def select_delivery_attempt(job,digest):
    current=_SELECTION_SCOPE.get()
    if (current is not None and current.job==Path(job) and current.digest==digest):
        current.check()
        return _copy.deepcopy(current.value)
    return _select_delivery_attempt_uncached(job,digest)


@contextmanager
def _delivery_selection_scope(job,digest):
    """Fresh reconstruction before and after one synchronous semantic stage."""
    current=_SELECTION_SCOPE.get()
    if current is not None and current.job==Path(job) and current.digest==digest:
        current.check();yield
        current.check();return
    bound=_SelectionVerification(job,digest);token=_SELECTION_SCOPE.set(bound)
    try:
        bound.check();yield
        bound.check()
        # Independent reconstruction at the boundary catches semantic drift as
        # well as content drift; production results are never a validation input.
        if _select_delivery_attempt_uncached(bound.job,digest)!=bound.value:
            raise ValueError('delivery selection changed after its verification stage')
        bound.check()
    finally:
        bound.closed=True;_SELECTION_SCOPE.reset(token)


def _reuse_selection_from_state(function):
    import inspect
    if inspect.iscoroutinefunction(function) or inspect.isgeneratorfunction(function) or inspect.isasyncgenfunction(function):
        raise TypeError('delivery selection sharing is synchronous only')
    @wraps(function)
    def checked(state,*args,**kwargs):
        with _delivery_selection_scope(state.job,state.digest):
            return function(state,*args,**kwargs)
    return checked


def _reuse_selection_from_plan(function):
    import inspect
    if inspect.iscoroutinefunction(function) or inspect.isgeneratorfunction(function) or inspect.isasyncgenfunction(function):
        raise TypeError('delivery selection sharing is synchronous only')
    @wraps(function)
    def checked(workspace,plan_path,digest,*args,**kwargs):
        with _delivery_selection_scope(Path(plan_path).parent,digest):
            return function(workspace,plan_path,digest,*args,**kwargs)
    return checked
