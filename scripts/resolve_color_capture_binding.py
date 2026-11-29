"""Pure closed-capture checks for a completed color child's current frames.

Historical publication and current capture are separate evidence roots. These
checks confer neither picture approval nor native execution authority.
"""
from pathlib import Path
import re

from scripts.resolve_backend import canonical


def _need(ok,message):
    if not ok:raise ValueError('completed color capture: '+message)


def _tree(root,files,child,native):
    files.directory(root)
    names=[]
    for index,path in enumerate(root.rglob('*')):
        _need(index<1024,'evidence directory exceeds bound')
        _need(not path.is_symlink() and path.resolve(strict=True)==path,'linked evidence')
        names.append(str(path))
        if path.is_dir():files.directory(path,native_artifact=str(path/'Info.fcpxml') in native)
        else:files.read(path,root=child,expected=native.get(str(path)),native_artifact=str(path) in native)
    for name in files.directories:files.directory(Path(name),native_artifact=name in files.native_directories)
    return tuple(sorted(names))


def _native_settle_artifacts(files,journal,child,digest,context,frames,dimensions):
    """Only exact hidden PNGs from closed, fixed native frame exports."""
    from scripts.resolve_production_actions import compile_production_action
    from scripts.resolve_capture_backend import png_artifact
    expected={frame['path'] for frame in frames};result={}
    count=files.obj(journal/'business-result.json',child)['native_operations']
    for index in range(1,count+1):
        record=files.obj(journal/f'operation-{index:04d}.verified.json',child)
        if (record.get('tool'),record.get('action'))!=('timeline','capture_frame'):continue
        artifact=record.get('artifact',{});settle=artifact.get('settle')
        if settle is None:
            _need('settle_path' not in record.get('params',{}),'missing native settle export artifact')
            continue  # Historical exports without a settle path grant no exception.
        _need(type(settle) is dict and type(artifact.get('output')) is dict,
              'invalid native settle export artifact')
        output=artifact.get('output',{});path=Path(output.get('path',''));params=record.get('params',{})
        target=path.with_name('.'+path.stem+'-settle.png')
        _need(record.get('status')=='verified' and record.get('job_id')==child.name
              and record.get('plan_sha256')==digest and record.get('expected_context')==context
              and str(path) in expected and params.get('path')==str(path)
              and params.get('settle_path')==str(target) and settle.get('path')==str(target)
              and artifact.get('kind')=='native_frame_export','foreign native settle export')
        _,_,template=compile_production_action('timeline','capture_frame',params,context,
                                                preflight=record['preflight'])
        _need(record.get('template_sha256')==template,'unrecognized native settle export template')
        try:actual=png_artifact(target,dimensions)
        except OSError as error:
            raise ValueError('completed color capture: native settle PNG is invalid') from error
        _need(canonical(actual)==canonical(settle),
              'native settle PNG differs from its verified artifact')
        # Pin native file identity before walking the containing tree.
        files.read(target,root=child,expected=settle['sha256'],native_artifact=True)
        result[str(target)]=settle['sha256']
    return result


def bind_current_color_capture(files,child,digest,current,historical,grade_inputs,baseline,plan,*,parent_binding=None):
    """Validate a newer guarded capture without rebuilding a backend or lineage."""
    from scripts.resolve_recovered_timeline_backend import validate_recovered_capture_publication
    from scripts.resolve_color_checkpoint import verify_color_checkpoint
    from scripts.openmontage_source_clock import verify_source_clock
    from scripts.resolve_capture_backend import png_artifact

    child=Path(child)
    if canonical(current)==canonical(historical):
        _need(not any(child.glob('native-official-capture-*')),
              'current pointer rolled back or capture publication is incomplete')
        return {'kind':'original_color_capture','picture_approved':False}
    path=Path(current.get('frame_capture_receipt',''))
    _need(path.is_absolute() and path.parent.parent==child and path.name=='operation.json'
          and re.fullmatch(r'preview-[0-9a-f]{32}',path.parent.name),'current receipt left its task')
    capture=files.obj(path,child)
    _need(canonical({k:v for k,v in current.items() if k!='picture_preview'})==
          canonical({k:v for k,v in capture.items() if k!='picture_preview'}) and capture.get('job_id')==child.name
          and capture.get('plan_sha256')==digest and capture.get('operation')=='frames'
          and capture.get('status')=='frames_ready_for_review' and capture.get('final_film') is False
          and capture.get('picture_verification') in {'pending','verified_existing_geometry'},'current capture is not an unapproved frame result')
    if current.get('picture_preview') is not None:
        files.read(Path(current['picture_preview']),root=child,large_artifact=True)
    for key in ('review_timeline','review_geometry'):
        _need(canonical(capture.get(key))==canonical(historical.get(key)),'current picture geometry or timeline changed')
    frames=capture.get('frames');old=historical['frames']
    _need(isinstance(frames,list) and len(frames)==len(old)
          and all(canonical({k:f.get(k) for k in ('cut_index','record_frame')})==
                  canonical({k:o.get(k) for k in ('cut_index','record_frame')}) for f,o in zip(frames,old)),
          'current capture does not cover the original frame positions')
    _need([c.get('timeline_item_id') for c in capture.get('review_candidates',[])]==grade_inputs['expected_items'],
          'current capture candidate identities changed')
    journals=list(child.glob('native-official-capture-*'))
    _need(len(journals)<=64,'capture journal inventory exceeds bound')
    matches=[]
    for journal in journals:
        _need(journal.resolve(strict=True)==journal and journal.is_dir()
              and re.fullmatch(r'native-official-capture-[0-9a-f]{32}',journal.name)
              and not list(journal.glob('*.unknown.json')),'unresolved or unsafe capture journal')
        business=journal/'business-result.json'
        if business.exists() and files.obj(business,child).get('result')==capture:matches.append(journal)
    _need(len(matches)==1,'current capture requires one closed journal')
    journal=matches[0]
    from types import SimpleNamespace
    from scripts.resolve_owned_capture import known_native_exports,completed_native_exports
    context={'project_id':baseline['context']['project_id'],'timeline_id':baseline['context']['timeline_id']}
    native_files=known_native_exports(SimpleNamespace(job=child,digest=digest,expected_context=context))
    if parent_binding is not None:
        inherited=completed_native_exports(child,digest,context,parent_binding)
        _need(all(k not in native_files or native_files[k]==v for k,v in inherited.items()),
              "conflicting inherited native clock export")
        native_files.update(inherited)
    prepared=files.obj(journal/'capture-publication.prepared.json',child)
    native_files[str(journal/'CurrentGradeReadback.drp')]=prepared['grade_before_sha256']
    native_files[str(journal/'AfterCaptureGradeReadback.drp')]=prepared['grade_after_sha256']
    for frame in frames:native_files[frame['path']]=prepared['frame_sha256'][frame['path']]
    initial_proof=validate_recovered_capture_publication(child,digest,current)
    dimensions=tuple(int(baseline['settings'][k]) for k in ('timelineResolutionWidth','timelineResolutionHeight'))
    native_files.update(_native_settle_artifacts(files,journal,child,digest,context,frames,dimensions))
    roots=(journal,path.parent,child/'live-source-clock-evidence')
    inventories={str(root):_tree(root,files,child,native_files) for root in roots[:2]}
    # Other sessions may add their own clock cache entries. Read/pin them for
    # this observation, but do not turn them into this capture's lineage hash.
    # Its three exact native exports remain authoritative dependencies.
    count=files.obj(journal/'business-result.json',child)['native_operations']
    for index in range(1,count+1):
        record=files.obj(journal/f'operation-{index:04d}.verified.json',child)
        if (record.get('tool'),record.get('action'))==('timeline','export'):
            artifact=record['artifact'];files.read(artifact['path'],root=child,
                expected=artifact['sha256'],native_artifact=True)
    before_clock=set(files.hashes)
    inventories[str(roots[2])]=_tree(roots[2],files,child,native_files)
    files.transient_caches.update(set(files.hashes)-before_clock)
    proof=validate_recovered_capture_publication(child,digest,current)
    _need(proof==initial_proof,'capture proof changed before its files were pinned')
    _need(proof.get('journal_directory')==str(journal) and proof.get('receipt_path')==str(path)
          and proof.get('picture_approved') is False,'closed capture proof has a different identity')
    for checkpoint,receipt in [('CurrentGradeReadback.drp','checkpoint-proof.json'),
                               ('AfterCaptureGradeReadback.drp','after-capture-grade-proof.json')]:
        artifact=journal/checkpoint
        actual=verify_color_checkpoint(child.parent.parent,
            checkpoint={'path':str(artifact),'sha256':files.hashes[str(artifact)]},**grade_inputs)
        from scripts.resolve_color_child_binding import _canonical_checkpoint_equal
        _need(_canonical_checkpoint_equal(actual,files.obj(journal/receipt,child),child),'current capture grade bracket does not rederive')
    rows=[r for track in baseline['structure']['tracks']['video']['tracks'] for r in track['items']]
    native=[{'timeline_item_id':r['timeline_item_id'],'source_start':r['source_start'],
             'source_end':r['native_source_end'],'right_offset':r['right_offset']} for r in rows]
    media={r['file_path']:dict(r) for r in baseline['inventory']['clips']}
    prepared=files.obj(journal/'capture-publication.prepared.json',child)
    clock=files.obj(Path(prepared['source_clock_receipt']['path']),child)
    count=files.obj(journal/'business-result.json',child)['native_operations']
    for index in range(1,count+1):
        prefix=f'operation-{index:04d}'
        intent=files.obj(journal/(prefix+'.prepared.json'),child)
        observed=files.obj(journal/(prefix+'.observed.json'),child)
        for snapshot in (intent['preflight'],observed['snapshot']):
            view=snapshot.get('view',{})
            _need(set(view)=={'page','timecode'} and view['page'] in
                  {'media','cut','edit','fusion','color','fairlight','deliver'}
                  and isinstance(view['timecode'],str) and view['timecode']
                  and canonical({k:v for k,v in snapshot.items() if k!='view'})==
                      canonical({k:v for k,v in baseline.items() if k!='view'}),'capture changed the bound native state')
        if (intent['tool'],intent['action'])==('timeline','export'):
            done=files.obj(journal/(prefix+'.verified.json'),child)
            xml=Path(done['artifact']['path'])
            _need(str(xml) in files.hashes,'clock export is outside pinned evidence')
            qc=verify_source_clock(xml,plan['shots'],media,baseline['structure'],
                                   baseline['inspection']['timeline_frame_rate'],native)
            _need(canonical(qc)==canonical(clock['ranges']),'capture source clock does not rederive')
    for frame in frames:
        image=Path(frame['path'])
        _need(image.parent==path.parent/'frames' and str(image) in files.hashes,'current frame outside pinned capture')
        _need(png_artifact(image,dimensions)['sha256']==files.hashes[str(image)],'current PNG changed')
    _need(validate_recovered_capture_publication(child,digest,current)==proof,'capture proof changed while binding')
    for root in roots:
        _need(_tree(root,files,child,native_files)==inventories[str(root)],'capture inventory changed while binding')
    _need(tuple(sorted(str(p) for p in child.glob('native-official-capture-*')))==
          tuple(sorted(str(p) for p in journals)),'capture journal inventory changed while binding')
    return {'kind':'guarded_color_capture','journal_directory':str(journal),
            'receipt_path':str(path),'picture_approved':False}
