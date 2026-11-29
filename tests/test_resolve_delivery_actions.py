"""Fixed official delivery templates; no Resolve process is used."""
import unittest
import tempfile
from pathlib import Path

from scripts.resolve_production_actions import ACTION, ProductionActionError, compile_production_action, DELIVERY_JOB_FIELDS


class DeliveryActionTests(unittest.TestCase):
    def test_create_is_bounded_and_adds_exactly_one_job(self):
        context = {'project_id': 'project', 'timeline_id': 'timeline'}
        params = {'output_directory': '/tmp/render', 'fps': 24.0, 'with_audio': True}
        spec, _, _ = compile_production_action('render', 'delivery_create_job', params, context, preflight={})
        self.assertTrue(spec.writes)
        for change in ({'output_directory': '../escape'}, {'fps': float('nan')}, {'fps': True}, {'with_audio': 1}):
            with self.subTest(change=change), self.assertRaises(ProductionActionError):
                compile_production_action('render', 'delivery_create_job', {**params, **change}, context, preflight={})
        class Project:
            def __init__(self): self.ids = ['existing']; self.settings = None
            def GetRenderJobList(self):
                return [{'JobId': identifier} if identifier == 'existing' else {'JobId': identifier,
                    'TargetDir': '/tmp/render', 'OutputFilename': 'Film.mp4', 'TimelineName': 'timeline',
                    'RenderMode': 'Single clip', 'MarkIn': 100, 'MarkOut': 123, 'IsExportVideo': True,
                    'IsExportAudio': True, 'FormatWidth': 1920, 'FormatHeight': 1080, 'FrameRate': '24',
                    'VideoFormat':'MP4', 'VideoCodec':'H.264'}
                    for identifier in self.ids]
            def GetRenderFormats(self): return {'MP4':'mp4', 'QuickTime':'mov'}
            def GetRenderCodecs(self, fmt): return {'H.264':'H264'} if fmt == 'mp4' else {}
            def SetCurrentRenderFormatAndCodec(self, fmt, codec): return (fmt, codec) == ('mp4', 'H264')
            def GetCurrentRenderFormatAndCodec(self): return {'format': 'mp4', 'codec': 'H264'}
            def SetCurrentRenderMode(self, mode): return mode == 1
            def GetCurrentRenderMode(self): return 1
            def SetRenderSettings(self, settings):
                self.settings = settings
                # Actual 21.1 rejects this documented flag for this MP4 path.
                if 'ReplaceExistingFilesInPlace' in settings: return False
                viewer.page = 'deliver'; timeline.timecode = '01:00:00:23'
                return True
            def AddRenderJob(self): self.ids.append('new'); return 'new'
            def GetCurrentTimeline(self): return timeline
        class Timeline:
            timecode = '01:00:00:00'
            def GetName(self): return 'timeline'
            def GetUniqueId(self): return 'timeline'
            def GetCurrentTimecode(self): return self.timecode
            def SetCurrentTimecode(self, value): self.timecode = value; return True
            def GetStartFrame(self): return 100
            def GetEndFrame(self): return 124
        class Viewer:
            page = 'edit'
            def GetCurrentPage(self): return self.page
            def OpenPage(self, value): self.page = value; return True
        viewer = Viewer(); timeline = Timeline()
        def scope_for(project):
            return {'p': project, 't': timeline, 'resolve':viewer, 'integer':int,
                'data':params, 'rendering':lambda:False,
                'preflight':{'view':{'page':'edit','timecode':'01:00:00:00'}}}
        project = Project(); scope = scope_for(project)
        exec(ACTION['render', 'delivery_create_job'].body, scope)
        self.assertEqual(scope['value']['job_id'], 'new')
        self.assertEqual(scope['value']['format_binding']['codec_label'], 'H.264')
        self.assertEqual(project.settings['CustomName'], 'Film')
        self.assertNotIn('ReplaceExistingFilesInPlace',project.settings)
        self.assertEqual(viewer.page,'edit')
        self.assertEqual(timeline.timecode,'01:00:00:00')
        self.assertTrue(project.settings['ExportAudio'])
        self.assertEqual(project.settings['AudioCodec'], 'aac')
        self.assertEqual(project.settings['AudioSampleRate'], 48000)
        # Resolve reports the exclusive end before enqueue, but clamps a seek
        # to that position once the Deliver page has initialized the queue.
        boundary = {'view': {'page': 'edit', 'timecode': '00:00:05:04'},
                    'structure': {'start_frame': 100, 'end_frame': 124, 'start_timecode': '00:00:04:04'},
                    'inspection': {'timeline_frame_rate': '24'}}
        last = {**params, 'restore_timecode': '00:00:05:03'}
        updated, _, _ = compile_production_action('render', 'delivery_create_job', last, context, preflight=boundary)
        timeline.timecode = boundary['view']['timecode']
        clamped = Project()
        scope = {**scope_for(clamped), 'data': last, 'preflight': boundary}
        exec(updated.body, scope)
        self.assertEqual(clamped.ids, ['existing', 'new'])
        self.assertEqual(timeline.timecode, '00:00:05:03')
        self.assertEqual(viewer.page, 'edit')
        self.assertEqual(scope['value']['job']['MarkOut'], 123)
        for rejected in ('00:00:05:04', '00:00:05:02'):
            with self.assertRaisesRegex(ProductionActionError, 'exact last picture'):
                compile_production_action('render', 'delivery_create_job', {**last, 'restore_timecode': rejected},
                                          context, preflight=boundary)
        timeline.timecode = '01:00:00:00'
        class AmbiguousProject(Project):
            def GetRenderCodecs(self, fmt): return {'H.264':'H264', 'Other H264':'H264'}
        ambiguous = AmbiguousProject()
        with self.assertRaisesRegex(ValueError, 'label is ambiguous'):
            exec(ACTION['render', 'delivery_create_job'].body,
                 scope_for(ambiguous))
        self.assertIsNone(ambiguous.settings)
        with self.assertRaisesRegex(ValueError, 'while rendering'):
            exec(ACTION['render', 'delivery_create_job'].body,
                 {'p': Project(), 't': Timeline(), 'integer': int, 'data': params, 'rendering': lambda: True})

    def test_start_targets_only_the_one_bound_job(self):
        folder = tempfile.TemporaryDirectory(); self.addCleanup(folder.cleanup)
        directory = Path(folder.name).resolve(); st = directory.stat()
        bound = {'JobId': 'target', 'TargetDir': str(directory), 'OutputFilename': 'Film.mp4',
                 'TimelineName': 'timeline', 'RenderMode': 'Single clip', 'MarkIn': 100, 'MarkOut': 123,
                 'IsExportVideo': True, 'IsExportAudio': True, 'FormatWidth': 1920, 'FormatHeight': 1080,
                 'FrameRate': '24', 'VideoCodec': 'H.264', 'VideoFormat': 'MP4'}
        class Project:
            def __init__(self): self.started = []
            def GetRenderJobList(self): return [dict(bound), {'JobId': 'other'}]
            def StartRendering(self, identifier): self.started.append(identifier); return True
        data = {'job_id': 'target', 'bound_job': bound, 'directory_identity': {'device': st.st_dev, 'inode': st.st_ino}}
        project = Project(); scope = {'p': project, 'data': data, 'rendering': lambda: False}
        exec(ACTION['render', 'delivery_start_job'].body, scope)
        self.assertEqual(project.started, ['target'])
        with self.assertRaisesRegex(ValueError, 'missing or ambiguous'):
            exec(ACTION['render', 'delivery_start_job'].body,
                 {'p': Project(), 'data': {**data, 'job_id': 'missing'}, 'rendering': lambda: False})
        changed = {**bound, 'MarkOut': 122}
        with self.assertRaisesRegex(ValueError, 'changed since creation'):
            exec(ACTION['render', 'delivery_start_job'].body,
                 {'p': Project(), 'data': {**data, 'bound_job': changed}, 'rendering': lambda: False})
        # The host checks the private output immediately before this native API-only script.
        self.assertNotIn('import os', ACTION['render', 'delivery_start_job'].body)
        self.assertNotIn('pathlib', ACTION['render', 'delivery_start_job'].body)
        adopted = {**data, 'adopted_ready_job': True}
        context = {'project_id': 'project', 'timeline_id': 'timeline'}
        template, _, _ = compile_production_action('render', 'delivery_start_job', adopted, context, preflight={})
        class AdoptedProject(Project):
            def __init__(self, jobs, status):
                super().__init__()
                self.jobs = jobs
                self.status = status
            def GetRenderJobList(self): return self.jobs
            def GetRenderJobStatus(self, identifier): return self.status
        ready = {'JobStatus': 'Ready', 'CompletionPercentage': 0}
        for queue, status in (([dict(bound), {'JobId': 'other'}], ready),
                              ([dict(bound)], {**ready, 'CompletionPercentage': 1}),
                              ([dict(bound)], {**ready, 'JobStatus': 'Rendering'})):
            blocked = AdoptedProject(queue, status)
            with self.assertRaisesRegex(ValueError, 'unique unstarted job'):
                exec(template.body, {'p': blocked, 'data': adopted, 'rendering': lambda: False})
            self.assertEqual(blocked.started, [])
        eligible = AdoptedProject([dict(bound)], ready)
        exec(template.body, {'p': eligible, 'data': adopted, 'rendering': lambda: False})
        self.assertEqual(eligible.started, ['target'])

        class StatusProject(Project):
            def GetRenderJobStatus(self, identifier):
                return {'JobStatus': 'Complete', 'CompletionPercentage': 100}
        status_scope = {'p': StatusProject(), 'data': {'job_id': 'target', 'bound_job': bound}, 'rendering': lambda: False}
        exec(ACTION['render', 'delivery_job_status'].body, status_scope)
        self.assertEqual(status_scope['value']['status']['JobStatus'], 'Complete')
        status_scope['data'] = {'job_id': 'target', 'bound_job': changed}
        with self.assertRaisesRegex(ValueError, 'changed or is missing'):
            exec(ACTION['render', 'delivery_job_status'].body, status_scope)


    def test_native_action_imports_respect_the_installed_official_sandbox(self):
        import ast,zipfile
        binary=Path('/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Applications/ResolveMCP')
        if not binary.exists():self.skipTest('official SDK binary unavailable')
        with zipfile.ZipFile(binary) as archive:
            tree=ast.parse(archive.read('resolve_mcp_server/tools_script.py').decode())
        assignment=next(n for n in tree.body if isinstance(n,ast.Assign) and any(
            isinstance(t,ast.Name) and t.id=='_SANDBOX_SCRIPT' for t in n.targets))
        import textwrap
        sandbox=ast.parse(textwrap.dedent(ast.literal_eval(assignment.value.args[0])))
        blocked_node=next(n for n in ast.walk(sandbox) if isinstance(n,ast.Assign) and any(
            isinstance(t,ast.Name) and t.id=='_BLOCKED_IMPORTS' for t in n.targets))
        blocked=set(ast.literal_eval(blocked_node.value.args[0]))
        for key,action in ACTION.items():
            imports=[]
            for node in ast.walk(ast.parse(action.body)):
                if isinstance(node,ast.Import):imports.extend(a.name.split('.')[0] for a in node.names)
                elif isinstance(node,ast.ImportFrom):imports.append((node.module or '').split('.')[0])
            self.assertFalse(set(imports)&blocked,(key,set(imports)&blocked))

if __name__ == '__main__': unittest.main()


class RetainedReadyDeliveryActionTests(unittest.TestCase):
    def setUp(self):
        import copy,json
        self.copy=copy;self.json=json
        folder=tempfile.TemporaryDirectory();self.addCleanup(folder.cleanup)
        self.directory=Path(folder.name).resolve()
        self.old={'JobId':'old','TargetDir':str(self.directory/'old'),'OutputFilename':'Film.mp4','TimelineName':'timeline',
            'RenderMode':'Single clip','MarkIn':100,'MarkOut':123,'IsExportVideo':True,'IsExportAudio':True,
            'FormatWidth':1920,'FormatHeight':1080,'FrameRate':'24','VideoCodec':'H.264','VideoFormat':'MP4','NativeExtra':'preserve'}
        self.retained=[{'row':copy.deepcopy(self.old),'status':{'JobStatus':'Ready','CompletionPercentage':0}}]
        outer=self
        class Timeline:
            timecode='01:00:00:00'
            def GetName(self):return 'timeline'
            def GetUniqueId(self):return 'timeline'
            def GetStartFrame(self):return 100
            def GetEndFrame(self):return 124
            def GetCurrentTimecode(self):return self.timecode
            def SetCurrentTimecode(self,value):self.timecode=value;return True
        class Viewer:
            page='edit'
            def GetCurrentPage(self):return self.page
            def OpenPage(self,value):self.page=value;return True
        self.timeline=Timeline();self.viewer=Viewer()
        class Project:
            def __init__(self):self.rows=[copy.deepcopy(outer.old)];self.started=[];self.created=0;self.bad_percent=False;self.change_after_create=False
            def GetRenderJobList(self):return copy.deepcopy(self.rows)
            def GetRenderJobStatus(self,identifier):
                return {'JobStatus':'Ready','CompletionPercentage':1 if self.bad_percent else 0} if identifier=='old' else {'JobStatus':'Rendering','CompletionPercentage':50}
            def GetRenderFormats(self):return {'MP4':'mp4'}
            def GetRenderCodecs(self,kind):return {'H.264':'H264'}
            def SetCurrentRenderFormatAndCodec(self,kind,codec):return True
            def GetCurrentRenderFormatAndCodec(self):return {'format':'mp4','codec':'H264'}
            def SetCurrentRenderMode(self,mode):return True
            def GetCurrentRenderMode(self):return 1
            def SetRenderSettings(self,settings):self.settings=settings;return True
            def GetCurrentTimeline(self):return outer.timeline
            def AddRenderJob(self):
                self.created+=1
                self.rows.append({**{k:v for k,v in outer.old.items() if k!='NativeExtra'},'JobId':'new','TargetDir':self.settings['TargetDir']})
                if self.change_after_create:self.rows[0]['MarkOut']=122
                return 'new'
            def StartRendering(self,identifier):self.started.append(identifier);return True
        self.project=Project();self.context={'project_id':'project','timeline_id':'timeline'}
        self.before={'view':{'page':'edit','timecode':'01:00:00:00'}}

    def run_action(self,action,params,*,rendering=False):
        spec,_,_=compile_production_action('render',action,params,self.context,preflight=self.before)
        scope={'p':self.project,'t':self.timeline,'resolve':self.viewer,'data':params,'integer':int,
            'preflight':self.before,'rendering':lambda:rendering,'json':self.json}
        exec(spec.body,scope)
        return scope['value']

    def create_params(self):return {'output_directory':str(self.directory/'new'),'fps':24.0,'with_audio':True,'retained_jobs':self.retained}

    def test_create_start_and_status_keep_old_ready_and_target_new_id_only(self):
        value=self.run_action('delivery_create_job',self.create_params())
        self.assertEqual(value['before_job_ids'],['old']);self.assertEqual(set(value['after_job_ids']),{'old','new'})
        self.assertEqual(self.project.rows[0],self.old)
        params={'job_id':'new','bound_job':value['job'],'directory_identity':{'device':1,'inode':2},'retained_jobs':self.retained}
        ack=self.run_action('delivery_start_job',params)
        self.assertEqual(ack,{'success':True,'job_id':'new'});self.assertEqual(self.project.started,['new'])
        params.pop('directory_identity');status=self.run_action('delivery_job_status',params,rendering=True)
        self.assertEqual(status['status']['JobStatus'],'Rendering');self.assertTrue(status['rendering'])
        self.assertEqual(self.project.rows[0],self.old)

    def test_foreign_queue_changed_old_row_and_nonzero_progress_reject_before_create(self):
        for kind in ('extra','changed','progress','missing','duplicate'):
            with self.subTest(kind=kind):
                self.project.rows=[self.copy.deepcopy(self.old)];self.project.bad_percent=False
                if kind=='extra':self.project.rows.append({'JobId':'foreign'})
                if kind=='changed':self.project.rows[0]['NativeExtra']='changed'
                if kind=='progress':self.project.bad_percent=True
                if kind=='missing':self.project.rows=[]
                if kind=='duplicate':self.project.rows.append(self.copy.deepcopy(self.old))
                with self.assertRaises(ValueError):self.run_action('delivery_create_job',self.create_params())
                self.assertEqual(self.project.created,0);self.assertEqual(self.project.started,[])

    def test_post_create_guard_retains_unknown_without_starting_if_old_row_changes(self):
        self.project.change_after_create=True
        with self.assertRaisesRegex(ValueError,'old delivery queue row changed'):
            self.run_action('delivery_create_job',self.create_params())
        self.assertEqual(self.project.created,1);self.assertEqual(self.project.started,[])

    def test_old_id_can_never_be_started_and_retained_schema_is_closed(self):
        from scripts.resolve_production_actions import ProductionActionError
        params={'job_id':'old','bound_job':{k:self.old[k] for k in DELIVERY_JOB_FIELDS},
            'directory_identity':{'device':1,'inode':2},'retained_jobs':self.retained}
        with self.assertRaisesRegex(ProductionActionError,'cannot target'):
            self.run_action('delivery_start_job',params)
        for invalid in ([],[{}],[{'row':self.old,'status':{'JobStatus':'Ready','CompletionPercentage':False}}]):
            with self.assertRaises((ValueError,TypeError)):
                self.run_action('delivery_create_job',{**self.create_params(),'retained_jobs':invalid})
        self.assertEqual(self.project.started,[]);self.assertEqual(self.project.created,0)
