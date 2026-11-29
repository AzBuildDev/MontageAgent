"""Source-only two-phase journal primitive for future official navigation.

The caller must own the host lease, a verified task binding and official client.
This module is not wired to public commands and does not acquire or retire a
native session. Interrupted steps retain the active authority for inspection.
"""
from __future__ import annotations
import copy
import hashlib
import os
import re
from pathlib import Path
import uuid

from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE, OFFICIAL_NATIVE_SESSION
from scripts.resolve_production_actions import compile_navigation_action
from scripts.resolve_production_backend import _event, _sha, operation_failure_evidence
from scripts.resolve_task_backend import OFFICIAL, PIN, _binding
from scripts.resolve_navigation_state import NavigationSequence
from scripts.resolve_official_mcp import OFFICIAL_BINARY
from scripts.resolve_navigation_verifier import _stable_read
from scripts.resolve_backend import canonical


class NavigationWriteJournal:
    """One already-bound task, session, journal and serial native connection."""
    def __init__(self, workspace, job, journal, binding, *, snapshot, observe, send):
        self.workspace=Path(workspace);self.job=Path(job);self.journal=Path(journal)
        if (self.workspace.resolve(strict=True)!=self.workspace or self.job.parent!=self.workspace/'work'
                or self.job.resolve(strict=True)!=self.job or self.journal.parent!=self.job
                or self.journal.resolve(strict=True)!=self.journal or not self.journal.is_dir()
                or type(binding) is not dict or set(binding)!={'format','backend','job_id','plan_path','plan_sha256',
                    'journal_directory','project','timeline','source_timeline_id','receipt_sha256',
                    'client_code_sha256','official_binary_sha256'}
                or binding.get('format')!='montage-official-navigation-binding-1' or binding.get('backend')!=OFFICIAL
                or not isinstance(binding.get('plan_sha256'),str)
                or not re.fullmatch(r'[0-9a-f]{64}',binding['plan_sha256'])
                or binding.get('plan_path')!=str(self.job/'assembly-plan.json')
                or binding.get('job_id')!=self.job.name or binding.get('journal_directory')!=str(self.journal)
                or not all(callable(x) for x in (snapshot,observe,send))):
            raise ValueError('navigation journal requires its exact existing bound task')
        self.directory_stamps=self._directory_stamps()
        stored_binding,self.binding_sha=_stable_read(self.journal/'binding.json')
        if stored_binding!=binding:raise ValueError('navigation journal binding differs')
        self.binding=copy.deepcopy(binding);self.snapshot=snapshot;self.observe=observe;self.send=send
        self.sequence=NavigationSequence(binding.get('project'),binding.get('timeline'),binding.get('source_timeline_id'))
        self.session=self.workspace/'work'/OFFICIAL_NATIVE_SESSION
        self.active=self.workspace/'work'/ACTIVE_NATIVE_WRITE
        _,self.session_sha=_stable_read(self.session)
        from scripts.resolve_internal_instance import _stamp
        self.session_stamp=_stamp(self.session.lstat())
        _,self.plan_file_sha=_stable_read(self.job/'assembly-plan.json',4*1024*1024)
        _,self.pin_file_sha=_stable_read(self.job/PIN,65536)
        self.number=0;self.pending=None;self.unknown=False
        self.dispatch_guard=lambda:None
        self.prior_hashes={}
        self.last_snapshot=None;self._dispatching=False;self._committing=False;self._check_session();self._check_anchors()

    def _check_prior_records(self):
        if any(_stable_read(path)[1]!=digest for path,digest in self.prior_hashes.items()):
            raise ValueError('previous navigation evidence changed before dispatch')
        self._check_session()

    def _check_anchors(self):
        from scripts.resolve_internal_transport import client_code_sha256
        from scripts.openmontage_resolve import plan_sha256
        plan,plan_file_sha=_stable_read(self.job/'assembly-plan.json',4*1024*1024)
        pin,pin_file_sha=_stable_read(self.job/PIN,65536)
        receipt,receipt_sha=_stable_read(self.job/'resolve-receipt.json',4*1024*1024)
        if (plan_file_sha!=self.plan_file_sha or pin_file_sha!=self.pin_file_sha
                or plan.get('format')!='openmontage-resolve-assembly-1' or plan.get('resolve_backend')!=OFFICIAL
                or plan.get('plan_sha256')!=self.binding['plan_sha256'] or plan_sha256(plan)!=self.binding['plan_sha256']
                or pin!=_binding(Path(self.binding['plan_path']),self.binding['plan_sha256'],OFFICIAL)
                or receipt_sha!=self.binding['receipt_sha256']
                or receipt.get('openmontage_plan_sha256')!=self.binding['plan_sha256']
                or receipt.get('status')!='assembled_pending_audio_render'
                or receipt.get('shots')!=plan.get('shots')
                or receipt.get('project')!=self.binding['project']
                or receipt.get('working_timeline',{}).get('id')!=self.binding['timeline']['id']
                or receipt.get('working_timeline',{}).get('name')!=self.binding['timeline']['name']
                or receipt.get('source_timeline',{}).get('id')!=self.binding['source_timeline_id']
                or client_code_sha256()!=self.binding['client_code_sha256']
                or _sha(OFFICIAL_BINARY)!=self.binding['official_binary_sha256']):
            raise ValueError('navigation task, receipt, code or official binary binding changed')

    def _directory_stamps(self):
        from scripts.resolve_internal_instance import _stamp
        import stat
        result={}
        for path in (self.workspace,self.workspace/'work',self.job,self.journal):
            info=path.lstat()
            if path.resolve(strict=True)!=path or not stat.S_ISDIR(info.st_mode):
                raise ValueError('navigation directory is not canonical')
            # APFS directory link counts change as regular records are added.
            # Pin identity/permissions; closed inventory is checked separately.
            result[str(path)]=_stamp(info)[:5]
        return result

    def _check_session(self):
        if self._directory_stamps()!=self.directory_stamps:
            raise ValueError('navigation directory identity changed')
        if next(self.journal.glob('*.unknown.json'),None) is not None:
            raise ValueError('navigation journal contains an unknown operation')
        from scripts.resolve_internal_instance import _stamp
        if _stamp(self.session.lstat())!=self.session_stamp:
            raise ValueError('navigation session file identity changed')
        value,session_sha=_stable_read(self.session)
        binding,binding_sha=_stable_read(self.journal/'binding.json')
        if (session_sha!=self.session_sha or value.get('format')!='montage-official-native-session-1'
                or value.get('job_id')!=self.job.name
                or value.get('plan_sha256')!=self.binding.get('plan_sha256')
                or value.get('journal_directory')!=str(self.journal) or value.get('owner_pid')!=os.getpid()
                or binding!=self.binding or binding_sha!=self.binding_sha):
            raise ValueError('navigation native session or task binding changed')
        if next(self.journal.glob('*.unknown.json'),None) is not None:
            raise ValueError('navigation journal changed to unknown during validation')
        if self._directory_stamps()!=self.directory_stamps:
            raise ValueError('navigation directory changed during validation')

    async def dispatch_step(self, action, params, observation):
        if self._dispatching:
            raise ValueError('another navigation dispatch is already in progress')
        self._dispatching=True
        try:
            return await self._dispatch_step(action,params,observation)
        finally:
            self._dispatching=False

    async def _dispatch_step(self, action, params, observation):
        actions={'save':('project_manager','save'), 'load':('project_manager','load_existing_bound'),
                 'select':('timeline','select_owned_timeline')}
        if self.unknown or self.pending is not None or action not in actions or os.path.lexists(self.active):
            raise ValueError('navigation already has pending or unknown native authority')
        if self.sequence.phase=='initial':
            self.sequence.start(observation['project'],observation['projects'],observation['rendering'])
        if self.sequence.phase=='timelines' and action=='select':
            self.sequence.observe_timelines(observation['project'],observation['timelines'])
        if action=='select':
            rows=observation.get('timelines')
            if (type(rows) is not list or observation.get('project')!=self.sequence.project
                    or any(type(r) is not dict or set(r)!={'id','name','index'}
                           or type(r['id']) is not str or not r['id'] or type(r['name']) is not str or not r['name']
                           or type(r['index']) is not int or r['index']<1 for r in rows)
                    or len({r['id'] for r in rows})!=len(rows) or len({r['index'] for r in rows})!=len(rows)
                    or len([r for r in rows if r['name']==self.sequence.timeline['name']])!=1
                    or params!={'index':self.sequence.index,'timeline_id':self.sequence.timeline['id']}
                    or len([r for r in rows if isinstance(r,dict) and r.get('index')==self.sequence.index
                            and r.get('id')==self.sequence.timeline['id'] and r.get('name')==self.sequence.timeline['name']])!=1):
                raise ValueError('navigation selection does not match the exact target')
        if action=='load' and params!={'name':self.sequence.project['name'],
                'expected_project_id':self.sequence.project['id'],'database_name':observation['database'],
                'folder_name':observation['folder']}:
            raise ValueError('navigation load does not match the exact target')
        if action=='save' and params!={}:raise ValueError('navigation save accepts no parameters')
        if self.sequence.phase!=action:
            raise ValueError('navigation action is not the next bound step')
        self._check_session();self._check_anchors();before=await self.snapshot();self._check_session();self._check_anchors()
        self.dispatch_guard();self._check_prior_records()
        if self.last_snapshot is not None and before!=self.last_snapshot:
            raise ValueError('native project changed after the previous verified navigation step')
        expected=before.get('context') if isinstance(before,dict) else None
        tool,name=actions[action]
        _,script,template=compile_navigation_action(tool,name,params,expected,
            preflight=before,navigation_preflight=observation)
        self.sequence.begin(action)
        self.number+=1;prefix=self.journal/f'operation-{self.number:04d}';token=uuid.uuid4().hex
        record={'format':'montage-navigation-operation-1','job_id':self.job.name,
            'plan_sha256':self.binding['plan_sha256'],'operation_id':prefix.name,'token':token,
            'action':action,'params':copy.deepcopy(params),'expected_context':copy.deepcopy(expected),
            'template_sha256':template,'native_preflight':copy.deepcopy(before),
            'navigation_preflight':copy.deepcopy(observation)}
        _event(prefix.with_suffix('.prepared.json'),record)
        authority={'format':'montage-active-native-write-1','backend':OFFICIAL,'job_id':self.job.name,
            'plan_sha256':self.binding['plan_sha256'],'journal_directory':str(self.journal),
            'operation_id':prefix.name,'expected_context':expected}
        _event(self.active,authority)
        self.pending={'token':token,'prefix':prefix,'record':record,'authority':authority,'value':None}
        try:
            _event(prefix.with_suffix('.dispatched.json'),record)
            self.dispatch_guard();self._check_prior_records()
            value=await self.send(script)
            if type(value) is not dict or value.get('success') is not True:
                raise ValueError('navigation native acknowledgement is invalid')
            self.pending['value']=copy.deepcopy(value)
            _event(prefix.with_suffix('.response.json'),{'value':value})
            return token, value
        except BaseException as error:
            await self.mark_unknown(token,error)
            raise

    async def commit_step(self, token, after):
        if self._committing:
            raise ValueError('another navigation commit is already in progress')
        self._committing=True
        try:
            return await self._commit_step(token,after)
        except BaseException as error:
            if self.pending is not None and self.pending['token']==token and not self.unknown:
                try:await self.mark_unknown(token,error)
                except Exception:pass
            raise
        finally:
            self._committing=False

    def _check_durable_prefix(self,pending):
        prefix=pending['prefix'];record=pending['record']
        for suffix,expected in (('prepared',record),('dispatched',record),('response',{'value':pending['value']})):
            value,digest=_stable_read(prefix.with_suffix('.'+suffix+'.json'))
            if value!=expected or digest!=hashlib.sha256(canonical(expected)).hexdigest():
                raise ValueError('navigation durable dispatch records changed')

    def _check_active(self,pending):
        value,digest=_stable_read(self.active)
        if value!=pending['authority'] or digest!=hashlib.sha256(canonical(pending['authority'])).hexdigest():
            raise ValueError('navigation active authority changed')

    async def _commit_step(self, token, after):
        pending=self.pending
        if self.unknown or pending is None or token!=pending['token'] or pending['value'] is None:
            raise ValueError('navigation commit requires its unconsumed native authority')
        self._check_session();self._check_anchors()
        self._check_active(pending)
        observed=await self.observe();snapshot=await self.snapshot();self._check_session();self._check_anchors()
        if self.unknown or self.pending is not pending or token!=pending['token']:
            raise ValueError('navigation authority became unknown during postcondition readback')
        self._check_durable_prefix(pending)
        if observed!=after or type(snapshot) is not dict:
            raise ValueError('navigation postcondition changed before journal commit')
        record=pending['record'];action=record['action'];before=record['native_preflight']
        context=snapshot.get('context') or {};project=after.get('project');timeline=after.get('timeline')
        if (context.get('project_id')!=(project or {}).get('id')
                or context.get('timeline_id')!=(timeline or {}).get('id')
                or snapshot.get('project')!=project or snapshot.get('timelines')!=after.get('timelines')
                or timeline is not None and ((snapshot.get('structure') or {}).get('id')!=timeline.get('id')
                    or (snapshot.get('structure') or {}).get('name')!=timeline.get('name'))
                or snapshot.get('rendering') is not False
                or after.get('database')!=record['navigation_preflight']['database']
                or after.get('folder')!=record['navigation_preflight']['folder']
                or after.get('projects')!=record['navigation_preflight']['projects']):
            raise ValueError('navigation postcondition differs from exact native context')
        if action=='save' and snapshot!=before:
            raise ValueError('save changed the bound native snapshot')
        if action=='load' and ((project or {}).get('id')!=record['params']['expected_project_id']
                or (project or {}).get('name')!=record['params']['name']
                or pending['value'].get('project')!=project):
            raise ValueError('loaded project identity differs')
        if action=='select' and ((timeline or {}).get('id')!=record['params']['timeline_id']
                or pending['value'].get('timeline_id')!=record['params']['timeline_id']
                or timeline!=self.sequence.timeline
                or any(snapshot.get(k)!=before.get(k) for k in ('project','inventory','settings','timelines'))):
            raise ValueError('selected timeline or project contents differ')
        self.sequence.acknowledge(action,True,project,timeline if action=='select' else None)
        prefix=pending['prefix'];archived=prefix.with_suffix('.authority.json')
        _event(prefix.with_suffix('.verified.json'),{'status':'verified','record':record,
            'value':pending['value'],'navigation_readback':after,'native_readback':snapshot})
        self._check_session();self._check_anchors();self._check_durable_prefix(pending)
        self._check_active(pending)
        if os.path.lexists(archived):
            raise ValueError('navigation authority changed before archival')
        os.link(self.active,archived,follow_symlinks=False)
        if _sha(self.active)!=_sha(archived):raise ValueError('navigation authority archival differs')
        descriptor=os.open(self.journal,os.O_RDONLY)
        try:os.fsync(descriptor)
        finally:os.close(descriptor)
        os.unlink(self.active)
        try:
            descriptor=os.open(self.active.parent,os.O_RDONLY)
            try:os.fsync(descriptor)
            finally:os.close(descriptor)
        except BaseException:
            # Keep at least the session barrier even if restoration itself
            # fails; restoring the exact hard-linked authority is best effort.
            if not os.path.lexists(self.active):
                try:os.link(archived,self.active,follow_symlinks=False)
                except OSError:pass
            raise
        for suffix in ('prepared','dispatched','response','verified','authority'):
            path=prefix.with_suffix('.'+suffix+'.json')
            self.prior_hashes[path]=_stable_read(path)[1]
        self.last_snapshot=copy.deepcopy(snapshot);self.pending=None

    async def mark_unknown(self, token, error=None):
        if self.pending is None or token!=self.pending['token']:
            raise ValueError('unknown navigation token')
        self.unknown=True
        self.sequence.phase='unknown';self.sequence.pending=None
        path=self.pending['prefix'].with_suffix('.unknown.json')
        if not os.path.lexists(path):
            _event(path,{'status':'unknown','automatic_retry_allowed':False,
                'failure':operation_failure_evidence(error) if error is not None else {'kind':'postcondition_unverified'}})
