import unittest
import copy
from types import SimpleNamespace
from scripts.resolve_production_actions import ACTION, compile_production_action, compile_navigation_action

from scripts.resolve_navigation_state import NavigationSequence, run_navigation_flow


class NavigationSequenceTests(unittest.TestCase):
    project = {'id':'target-id', 'name':'Target'}
    timeline = {'id':'work-id', 'name':'Working'}
    current = {'id':'other-id', 'name':'Other'}
    rows = [{'id':'source-id','name':'Source','index':1}, {'id':'work-id','name':'Working','index':2}]

    def sequence(self):
        return NavigationSequence(self.project,self.timeline,'source-id')

    def test_project_switch_requires_save_then_exact_readbacks(self):
        s=self.sequence();s.start(self.current,['Target','Other'],False)
        with self.assertRaises(ValueError): s.begin('load')
        s.begin('save');s.acknowledge('save',True,self.current)
        s.begin('load');s.acknowledge('load',True,self.project)
        self.assertEqual(s.observe_timelines(self.project,self.rows),2)
        s.begin('select');s.acknowledge('select',True,self.project,self.timeline)
        result=s.result();self.assertTrue(result['project_switched']);self.assertTrue(result['previous_project_saved'])

    def test_same_project_does_not_save_or_load(self):
        s=self.sequence();s.start(self.project,[],False)
        with self.assertRaises(ValueError):s.begin('save')
        s.observe_timelines(self.project,self.rows);s.begin('select')
        s.acknowledge('select',True,self.project,self.timeline)
        self.assertFalse(s.result()['project_switched'])

    def test_ambiguous_or_unverified_current_project_cannot_start_switch(self):
        for current,folder,rendering in [(self.current,['Target','Target','Other'],False),
                (self.current,['Target'],False), ({'id':'other','name':'Target'},['Target'],False),
                (self.current,['Target','Other'],True)]:
            with self.subTest(current=current,folder=folder,rendering=rendering),self.assertRaises(ValueError):
                self.sequence().start(current,folder,rendering)

    def test_failed_or_uncertain_dispatched_action_is_never_replayed(self):
        for failure in ('uncertain','wrong_project','failed'):
            s=self.sequence();s.start(self.current,['Target','Other'],False);s.begin('save')
            if failure=='uncertain':s.uncertain()
            else:
                with self.assertRaises(ValueError):
                    s.acknowledge('save',failure!='failed',self.project if failure=='wrong_project' else self.current)
            with self.assertRaises(ValueError):s.begin('save')
            with self.assertRaises(ValueError):s.result()

    def test_foreign_or_ambiguous_timeline_never_selects(self):
        for rows in ([{'id':'work-id','name':'Wrong','index':2}],
                     self.rows+[{'id':'other','name':'Working','index':3}],
                     self.rows+[{'id':'other','name':'Third','index':2}]):
            s=self.sequence();s.start(self.project,[],False)
            with self.assertRaises(ValueError):s.observe_timelines(self.project,rows)
            with self.assertRaises(ValueError):s.begin('select')

    def test_wrong_post_selection_identity_is_unknown_not_success(self):
        s=self.sequence();s.start(self.project,[],False);s.observe_timelines(self.project,self.rows);s.begin('select')
        with self.assertRaises(ValueError):s.acknowledge('select',True,self.project,{'id':'source-id','name':'Source'})
        with self.assertRaises(ValueError):s.begin('select')
        with self.assertRaises(ValueError):s.result()

    def test_fixed_load_template_checks_library_folder_and_postload_identity(self):
        target=SimpleNamespace(GetUniqueId=lambda:'target-id',GetName=lambda:'Target')
        old=SimpleNamespace(GetUniqueId=lambda:'other-id',GetName=lambda:'Other')
        class Manager:
            database={'DbType':'Disk','DbName':'Local'}; folder='Root'; names=['Target','Other']; loaded=target
            calls=0; current=old
            def GetCurrentDatabase(self): return self.database
            def GetCurrentFolder(self): return self.folder
            def GetProjectListInCurrentFolder(self): return self.names
            def LoadProject(self,name): self.calls+=1;self.current=self.loaded;return self.loaded
            def GetCurrentProject(self): return self.current
        params={'name':'Target','expected_project_id':'target-id','database_name':'Local','folder_name':'Root'}
        spec,_,_=compile_production_action('project_manager','load_existing_bound',params,
                                            {'project_id':'other-id','timeline_id':'old'},preflight={})
        def execute(manager):
            local={'manager':manager,'p':old,'data':params,'rendering':lambda:False}
            exec(spec.body,local);return local['value']
        manager=Manager();self.assertEqual(execute(manager)['project'],self.project);self.assertEqual(manager.calls,1)
        for field,value in [('database',{'DbType':'Disk','DbName':'Other'}),('folder','Different'),
                            ('names',['Target','Target','Other'])]:
            manager=Manager();setattr(manager,field,value)
            with self.assertRaises(ValueError):execute(manager)
            self.assertEqual(manager.calls,0)
        manager=Manager();manager.loaded=SimpleNamespace(GetUniqueId=lambda:'wrong-id',GetName=lambda:'Target')
        with self.assertRaisesRegex(ValueError,'exact target identity'):execute(manager)
        self.assertEqual(manager.calls,1, 'a post-dispatch mismatch remains unknown and must not be retried')

    def test_navigation_write_embeds_exact_preflight_and_forbids_other_actions(self):
        expected={'project_id':'other-id','timeline_id':None}
        observation={'project':self.current,'projects':['Target','Other'],'rendering':False,
            'database':'Local','folder':'Root','timelines':[], 'timeline':None}
        native={'context':expected,'project':self.current,'timelines':[],'rendering':False,
                'inventory':{},'settings':{},'structure':None}
        spec, script, digest=compile_navigation_action('project_manager','save',{},expected,
            preflight=native,navigation_preflight=observation)
        self.assertTrue(spec.writes);self.assertEqual(len(digest),64)
        compile(script,'<navigation>','exec')
        self.assertLess(script.index('navigation state changed before mutation'),script.index('manager.SaveProject()'))
        wrong=copy.deepcopy(observation);wrong['rendering']=True
        with self.assertRaises(ValueError):compile_navigation_action('project_manager','save',{},expected,
            preflight=native,navigation_preflight=wrong)
        with self.assertRaises(ValueError):compile_navigation_action('timeline','duplicate',{'name':'x'},expected,
            preflight=native,navigation_preflight=observation)
        with self.assertRaises(ValueError):compile_navigation_action('project_manager','save',{},expected,
            preflight={},navigation_preflight=observation)
        bound={'project_id':'other-id','timeline_id':'timeline-id'}
        nav={**observation,'timeline':{'id':'timeline-id','name':'Visible'},
             'timelines':[{'id':'timeline-id','name':'Visible','index':1}]}
        inconsistent={**native,'context':bound,'timelines':nav['timelines'],
                      'structure':{'id':'timeline-id','name':'Different'}}
        with self.assertRaisesRegex(ValueError,'full context-bound'):
            compile_navigation_action('project_manager','save',{},bound,preflight=inconsistent,navigation_preflight=nav)

    def test_compiled_navigation_load_refuses_changed_folder_before_dispatch(self):
        class Project:
            def GetUniqueId(self):return 'target-id'
            def GetName(self):return 'Target'
            def GetCurrentTimeline(self):return None
        class Manager:
            def __init__(self):self.current=None;self.folder='Root';self.calls=0
            def GetCurrentDatabase(self):return {'DbType':'Disk','DbName':'Local'}
            def GetCurrentFolder(self):return self.folder
            def GetCurrentProject(self):return self.current
            def GetProjectListInCurrentFolder(self):return ['Target']
            def LoadProject(self,name):self.calls+=1;self.current=Project();return self.current
        expected={'project_id':None,'timeline_id':None}
        native={'context':expected,'project':None,'rendering':False,'timelines':[],
                'inventory':None,'structure':None,'settings':None}
        observation={'project':None,'projects':['Target'],'rendering':False,'database':'Local',
                     'folder':'Root','timelines':[], 'timeline':None}
        params={'name':'Target','expected_project_id':'target-id','database_name':'Local','folder_name':'Root'}
        _,script,_=compile_navigation_action('project_manager','load_existing_bound',params,expected,
                                            preflight=native,navigation_preflight=observation)
        for folder,should_load in [('Other',False),('Root',True)]:
            manager=Manager();manager.folder=folder
            scope={'resolve':SimpleNamespace(GetProjectManager=lambda:manager)}
            if should_load:
                exec(script,scope);self.assertEqual(scope['result']['value']['project'],self.project)
            else:
                with self.assertRaisesRegex(ValueError,'navigation state changed'):exec(script,scope)
            self.assertEqual(manager.calls,int(should_load))


class NavigationFlowTests(unittest.IsolatedAsyncioTestCase):
    project=NavigationSequenceTests.project; timeline=NavigationSequenceTests.timeline
    class Backend:
        def __init__(self):
            self.value={'project':{'id':'other-id','name':'Other'},'projects':['Target','Other'],
                'rendering':False,'database':'Local','folder':'Root','timelines':[], 'timeline':None}
            self.calls=[];self.fail=None;self.active=None;self.unknown=[]
        async def observe(self): return copy.deepcopy(self.value)
        async def dispatch_step(self,action,params,before):
            self.calls.append(action);self.active=action
            if self.fail==action: raise TimeoutError('unknown native outcome')
            if action=='load':
                self.value['project']={'id':'target-id','name':'Target'}
                self.value['timelines']=copy.deepcopy(NavigationSequenceTests.rows)
            if action=='select':self.value['timeline']={'id':'work-id','name':'Working'}
            return action, {'success':True}
        async def commit_step(self,token,after):
            if self.active!=token:raise ValueError('wrong authority')
            self.active=None
        async def mark_unknown(self,token):self.unknown.append(token)

    async def test_cross_project_flow_preserves_order_and_exact_target(self):
        backend=self.Backend()
        result=await run_navigation_flow(backend,self.project,self.timeline,'source-id')
        self.assertEqual(backend.calls,['save','load','select'])
        self.assertEqual(result['working_timeline'],self.timeline)
        self.assertTrue(result['previous_project_saved'])

    async def test_unknown_load_stops_without_timeline_selection_or_retry(self):
        backend=self.Backend();backend.fail='load'
        with self.assertRaises(TimeoutError):await run_navigation_flow(backend,self.project,self.timeline,'source-id')
        self.assertEqual(backend.calls,['save','load'])
        self.assertEqual(backend.active,'load')

    async def test_folder_change_after_dispatch_stops_before_next_mutation(self):
        backend=self.Backend();write=backend.dispatch_step
        async def changed(action,params,before):
            value=await write(action,params,before)
            if action=='save':backend.value['folder']='Other'
            return value
        backend.dispatch_step=changed
        with self.assertRaisesRegex(ValueError,'library, folder or rendering'):
            await run_navigation_flow(backend,self.project,self.timeline,'source-id')
        self.assertEqual(backend.calls,['save'])
        self.assertEqual(backend.active,'save')
        self.assertEqual(backend.unknown,['save'])

    async def test_project_list_change_before_save_prevents_any_mutation(self):
        backend=self.Backend();observe=backend.observe;count=0
        async def changed():
            nonlocal count
            count+=1;value=await observe()
            if count>1:value['projects'].append('Target')
            return value
        backend.observe=changed
        with self.assertRaisesRegex(ValueError,'library, folder or rendering'):
            await run_navigation_flow(backend,self.project,self.timeline,'source-id')
        self.assertEqual(backend.calls,[])

    async def test_failed_commit_retains_authority_and_stops_flow(self):
        backend=self.Backend()
        async def fail_commit(token,after):raise OSError('journal failure')
        backend.commit_step=fail_commit
        with self.assertRaisesRegex(OSError,'journal failure'):
            await run_navigation_flow(backend,self.project,self.timeline,'source-id')
        self.assertEqual(backend.calls,['save'])
        self.assertEqual(backend.active,'save')
        self.assertEqual(backend.unknown,['save'])

    async def test_timeline_change_after_save_stops_project_load(self):
        backend=self.Backend();commit=backend.commit_step
        async def changed(token,after):
            await commit(token,after)
            if token=='save':backend.value['timeline']={'id':'new','name':'Changed'}
        backend.commit_step=changed
        with self.assertRaisesRegex(ValueError,'changed after save'):
            await run_navigation_flow(backend,self.project,self.timeline,'source-id')
        self.assertEqual(backend.calls,['save'])

    async def test_timeline_inventory_change_prevents_wrong_index_dispatch(self):
        backend=self.Backend();observe=backend.observe;seen=0
        async def changed():
            nonlocal seen
            value=await observe()
            if value['project']==self.project:
                seen+=1
                if seen>=3:value['timelines'].reverse()
            return value
        backend.observe=changed
        with self.assertRaisesRegex(ValueError,'inventory changed'):
            await run_navigation_flow(backend,self.project,self.timeline,'source-id')
        self.assertEqual(backend.calls,['save','load'])
