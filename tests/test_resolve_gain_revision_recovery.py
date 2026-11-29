import copy
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts.resolve_gain_revision_recovery import (ACTIVE_NATIVE_WRITE, EMPTY_NATIVE_VERSION_REPLY, OFFICIAL,
    OFFICIAL_NATIVE_SESSION, PREFIX, RECOVERY, _topology, pending_gain_recovery, validate_snapshot)


class GainReadbackTests(unittest.TestCase):
    def test_only_target_node_graph_may_change(self):
        params = {'timeline_item_id':'cut2','media_pool_item_id':'source2','item_index':0,
                  'expected_nodes':2,
                  'expected_version':{'versionName':'Montage SDR Exposure Gain test','versionType':0}}
        before = {'view':{'page':'color'}, 'structure':{'tracks':{'video':{'tracks':[{'items':[
            {'timeline_item_id':'cut2','media_pool_item_id':'source2'}]}]}}},
            'grades':{'cut2':{'item':{'versions':{'current':params['expected_version']},
                        'node_graph':{'num_nodes':2,'nodes':[{}, {'label':'Montage Exposure Match'}]}}}}}
        after = copy.deepcopy(before)
        after['grades']['cut2']['item']['node_graph']['nodes'][-1]['label']='Montage Exposure Gain'
        validate_snapshot(before,after,params)
        after['view']['timecode']='01:00:04:24'
        with self.assertRaises(ValueError):
            validate_snapshot(before,after,params)

    def test_remapped_node_ids_do_not_change_topology(self):
        graph = {'nodes':[{'id':3,'label':'Existing Node 1'},{'id':4,'label':'Montage Exposure Gain'}],
                 'connections':[{'from':3,'to':4,'sourcePort':64,'targetPort':64,'index':1}]}
        expected = _topology(graph)
        graph['nodes'][0]['id'] = 1
        graph['connections'][0]['from'] = 1
        self.assertEqual(_topology(graph), expected)
        graph['connections'][0]['targetPort'] = 65
        with self.assertRaises(ValueError):
            _topology(graph)

    def test_only_stopped_bound_gain_is_eligible_for_workbench_continuation(self):
        with TemporaryDirectory() as root:
            workspace = Path(root).resolve()
            work = workspace / 'work'
            job = work / ('openmontage-app-' + 'a' * 32)
            journal = job / (PREFIX + 'b' * 32)
            child = work / ('openmontage-app-' + 'c' * 32)
            receipt = child / 'gain-revision/operation.json'
            plan = job / 'assembly-plan.json'
            digest = 'd' * 64

            def save(path, body):
                path.parent.mkdir(exist_ok=True, parents=True)
                content = json.dumps(body).encode()
                path.write_bytes(content)
                return hashlib.sha256(content).hexdigest()

            save(plan, {})
            failure = {'plan_sha256': digest, 'status': 'failed_requires_inspection', 'native_operations': 10,
                       'grade_applied': False, 'changed_cuts': []}
            save(receipt, failure)
            save(job / 'color-balance-gain-revision.json', {'journal_directory': str(journal), 'receipt_path': str(receipt)})
            shared = {'plan_sha256': digest, 'job_id': job.name, 'journal_directory': str(journal)}
            context = {'project_id': 'project', 'timeline_id': 'work'}
            active = save(work / ACTIVE_NATIVE_WRITE, {**shared, 'operation_id': 'operation-0010',
                                                        'expected_context': context})
            session = save(work / OFFICIAL_NATIVE_SESSION, {**shared, 'owner_pid': 123})
            save(journal / 'binding.json', {'purpose': 'revise_color_balance_exposure', 'backend': OFFICIAL})
            save(journal / 'operation-0010.prepared.json', {'tool': 'timeline_item_color', 'action': 'apply_bound_drx',
                                                           'expected_context': context})
            save(journal / 'operation-0010.unknown.json', {'status': 'unknown', 'automatic_retry_allowed': False,
                                                          'failure': EMPTY_NATIVE_VERSION_REPLY})
            save(journal / 'unknown-client-close.json', {'active_authority_sha256': active, 'session_authority_sha256': session,
                'client': {'client_close_completed': True, 'parent_exit_observed': True}})
            with patch('scripts.resolve_gain_revision_recovery.os.kill', return_value=None):
                self.assertIsNone(pending_gain_recovery(workspace, plan, digest))
            with patch('scripts.resolve_gain_revision_recovery.os.kill', side_effect=ProcessLookupError):
                self.assertEqual(pending_gain_recovery(workspace, plan, digest), 'active')
                self.assertIsNone(pending_gain_recovery(workspace, plan, 'e' * 64))
                save(journal / 'operation-0010.verified.json', {})
                self.assertIsNone(pending_gain_recovery(workspace, plan, digest))
            (work / ACTIVE_NATIVE_WRITE).unlink()
            (work / OFFICIAL_NATIVE_SESSION).unlink()
            save(journal / RECOVERY / 'retirement.json', {'status': 'exact_gain_readback_preserved', 'replayed': False,
                                                        'failure': failure})
            self.assertEqual(pending_gain_recovery(workspace, plan, digest), 'retired')
            save(job / 'color-balance-gain-revision-continuation.json', {})
            self.assertIsNone(pending_gain_recovery(workspace, plan, digest))
