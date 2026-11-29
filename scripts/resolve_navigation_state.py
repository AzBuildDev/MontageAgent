"""Pure state contract for navigating to one existing Resolve working copy.

This does not call Resolve, persist a journal, or authorize a native write.
The eventual adapter must hold the host lease and journal each dispatched step.
"""
from __future__ import annotations
import copy


def _identity(value):
    return (type(value) is dict and set(value) == {'id', 'name'}
            and all(type(value[k]) is str and value[k] for k in ('id', 'name')))


class NavigationSequence:
    def __init__(self, project, timeline, source_timeline_id):
        if (not _identity(project) or not _identity(timeline)
                or type(source_timeline_id) is not str or not source_timeline_id
                or timeline['id'] == source_timeline_id):
            raise ValueError('navigation requires exact distinct project and working timeline identities')
        self.project = dict(project); self.timeline = dict(timeline)
        self.phase = 'initial'; self.pending = None; self.previous = None; self.index = None
        self.saved = False; self.switched = False

    def start(self, current, folder_projects, rendering):
        if self.phase != 'initial': raise ValueError('navigation already started')
        if (current is not None and not _identity(current) or type(rendering) is not bool
                or type(folder_projects) is not list
                or any(type(name) is not str or not name for name in folder_projects)):
            raise ValueError('invalid project or folder readback')
        if rendering: raise ValueError('render in progress prevents project navigation')
        self.previous = dict(current) if current is not None else None
        self.switched = current is None or current['id'] != self.project['id']
        if not self.switched:
            if current != self.project: raise ValueError('current project name or identity differs')
            self.phase = 'timelines'; return
        if (current is not None and current['name'] == self.project['name']
                or folder_projects.count(self.project['name']) != 1):
            raise ValueError('target project is missing, ambiguous or conflicts with current identity')
        if current is not None and folder_projects.count(current['name']) != 1:
            raise ValueError('current project is not uniquely saved in this folder')
        self.phase = 'save' if current is not None else 'load'

    def begin(self, action):
        if self.pending is not None or self.phase not in {'save', 'load', 'select'} or action != self.phase:
            raise ValueError('navigation action is not the next authorized step')
        self.pending = action

    def uncertain(self):
        if self.pending is None: raise ValueError('no dispatched navigation action')
        self.pending = None; self.phase = 'unknown'

    def acknowledge(self, action, success, project, timeline=None):
        if self.pending != action or self.phase != action:
            raise ValueError('navigation acknowledgement has no matching dispatch')
        self.pending = None
        try:
            if success is not True: raise ValueError('native navigation did not acknowledge success')
            if action == 'save':
                if project != self.previous: raise ValueError('current project changed during save')
                self.saved = True; self.phase = 'load'
            elif action == 'load':
                if project != self.project: raise ValueError('loaded project identity differs')
                self.phase = 'timelines'
            elif action == 'select':
                if project != self.project or timeline != self.timeline:
                    raise ValueError('selected timeline or current project differs')
                self.phase = 'verified'
            else: raise ValueError('unsupported navigation acknowledgement')
        except BaseException:
            self.phase = 'unknown'
            raise

    def observe_timelines(self, project, rows):
        if self.phase != 'timelines' or self.pending is not None or project != self.project:
            raise ValueError('timeline listing is not bound to the selected project')
        if (type(rows) is not list or any(type(row) is not dict or set(row) != {'id','name','index'}
                or not _identity({'id': row.get('id'), 'name': row.get('name')})
                or type(row.get('index')) is not int or row['index'] < 1 for row in rows)):
            raise ValueError('invalid timeline inventory')
        matches = [row for row in rows if row['id'] == self.timeline['id'] or row['name'] == self.timeline['name']]
        if (len(matches) != 1 or matches[0]['id'] != self.timeline['id']
                or matches[0]['name'] != self.timeline['name']
                or len({row['id'] for row in rows}) != len(rows)
                or len({row['index'] for row in rows}) != len(rows)):
            raise ValueError('working timeline is absent or ambiguous')
        self.index = matches[0]['index']; self.phase = 'select'
        return self.index

    def result(self):
        if self.phase != 'verified' or self.pending is not None:
            raise ValueError('navigation has no verified native readback')
        return {'status':'opened_existing_working_copy', 'project':dict(self.project),
                'working_timeline':dict(self.timeline), 'project_switched':self.switched,
                'previous_project_saved':self.saved}


async def run_navigation_flow(backend, project, timeline, source_timeline_id):
    """Coordinate verified observations; this alone does not authorize writes.

    `backend` must eventually provide host locking, task/receipt/code binding,
    and durable dispatch and unknown-outcome protection. `dispatch_step` must
    bind the exact supplied preflight inside the native script and retain native
    authority until `commit_step` verifies and durably records the postcondition.
    It must itself retain authority if it raises before returning a token. This
    helper does not provide or imply any of those native guarantees.
    """
    state = NavigationSequence(project, timeline, source_timeline_id)
    initial = await backend.observe()
    if (type(initial) is not dict or set(initial) != {'project','projects','rendering','database','folder','timelines','timeline'}
            or type(initial['database']) is not str or not initial['database']
            or type(initial['folder']) is not str):
        raise ValueError('navigation observation is incomplete')
    initial = copy.deepcopy(initial)
    database, folder = initial['database'], initial['folder']
    state.start(initial['project'],initial['projects'],initial['rendering'])
    selection_rows = None

    def stable(value, expected_project):
        if (type(value) is not dict or set(value) != set(initial) or value['database'] != database
                or value['folder'] != folder or value['project'] != expected_project
                or value['projects'] != initial['projects']
                or value['rendering'] is not False):
            raise ValueError('navigation project, local library, folder or rendering state changed')

    async def step(action, params, expected_project, expected_timeline=None):
        current = await backend.observe()
        before_project = state.previous if action in {'save','load'} else project
        stable(current,before_project)
        if action == 'save' and (current['timeline'] != initial['timeline']
                                 or current['timelines'] != initial['timelines']):
            raise ValueError('current timeline changed before save')
        if action == 'load' and state.previous is not None and (current['timeline'] != initial['timeline']
                or current['timelines'] != initial['timelines']):
            raise ValueError('current timeline changed after save and before load')
        if action == 'select' and current['timelines'] != selection_rows:
            raise ValueError('timeline inventory changed before selection')
        state.begin(action)
        token = None
        try:
            token, result = await backend.dispatch_step(action,params,current)
            if token is None:
                raise ValueError('native dispatch has no durable authority token')
            after = await backend.observe()
            stable(after,expected_project)
            if action == 'save' and (after['timeline'] != initial['timeline']
                                     or after['timelines'] != initial['timelines']):
                raise ValueError('current timeline changed during save')
            state.acknowledge(action, result.get('success') if type(result) is dict else None,
                              after['project'],after['timeline'] if action == 'select' else None)
            if action == 'select' and after['timeline'] != expected_timeline:
                raise ValueError('navigation timeline changed during verification')
            await backend.commit_step(token,after)
        except BaseException:
            if state.pending is not None: state.uncertain()
            else: state.phase = 'unknown'
            if token is not None:
                try:
                    await backend.mark_unknown(token)
                except Exception:
                    # Authority must already remain pending even if the
                    # supplementary unknown record cannot be written.
                    pass
            raise

    if state.phase == 'save':
        await step('save',{},state.previous)
    if state.phase == 'load':
        await step('load',{'name':project['name'],'expected_project_id':project['id'],
                           'database_name':database,'folder_name':folder},project)
    current = await backend.observe(); stable(current,project)
    index = state.observe_timelines(current['project'],current['timelines'])
    selection_rows = copy.deepcopy(current['timelines'])
    await step('select',{'index':index,'timeline_id':timeline['id']},project,timeline)
    return state.result()
