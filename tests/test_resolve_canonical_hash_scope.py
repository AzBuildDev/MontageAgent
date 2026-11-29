"""Request-local digest reuse must retain byte, identity and authority checks."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
import hashlib
import os
from pathlib import Path
import pickle
import stat
import tempfile
import unittest
from unittest.mock import patch

from scripts import resolve_color_child_binding as binding


class CanonicalHashScopeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name).resolve();self.job=self.root/'work'/'job';self.job.mkdir(parents=True)
        self.path=self.job/'artifact.bin';self.path.write_bytes(b'first')
        self.digest=hashlib.sha256(b'first').hexdigest()

    def read(self,path=None,**kw):
        return binding._Files().read(path or self.path,root=self.job,expected=self.digest,**kw)

    def test_reuses_only_inside_one_request_and_rehashes_on_exit(self):
        original=hashlib.file_digest
        with patch.object(binding.hashlib,'file_digest',wraps=original) as digest:
            with binding.canonical_color_file_read(self.root) as token:
                self.assertIsNone(token)
                self.assertEqual(self.read(),self.digest);self.assertEqual(self.read(),self.digest)
                self.assertEqual(digest.call_count,1)
            self.assertEqual(digest.call_count,2)
            with binding.canonical_color_file_read(self.root):self.read()
            self.assertEqual(digest.call_count,4)
        self.assertIsNone(binding._CANONICAL_HASHES.get())

    def test_expected_sha_and_permission_checks_still_run_on_every_read(self):
        with self.assertRaisesRegex(ValueError,'input changed'):
            with binding.canonical_color_file_read(self.root):
                self.read()
                with self.assertRaisesRegex(ValueError,'checksum'):
                    binding._Files().read(self.path,root=self.job,expected='a'*64)
                self.path.chmod(0o666)
                with self.assertRaisesRegex(ValueError,'unsafe'):self.read()
                self.path.chmod(0o600)
                with self.assertRaisesRegex(ValueError,'identity'):self.read()

    def test_source_content_rewrite_with_restored_mtime_is_rejected(self):
        with self.assertRaises(ValueError):
            with binding.canonical_color_file_read(self.root):
                self.read(source=True);old=self.path.stat()
                self.path.write_bytes(b'other');os.utime(self.path,ns=(old.st_atime_ns,old.st_mtime_ns))
                self.read(source=True)

    def test_same_bytes_atomic_replacement_is_rejected(self):
        with self.assertRaises(ValueError):
            with binding.canonical_color_file_read(self.root):
                self.read();new=self.job/'replacement';new.write_bytes(b'first');new.replace(self.path)
                self.read()

    def test_hardlink_and_symlink_do_not_become_cached_exceptions(self):
        with self.assertRaises(ValueError):
            with binding.canonical_color_file_read(self.root):
                self.read();os.link(self.path,self.job/'linked');self.read(source=True)
        (self.job/'linked').unlink()
        with self.assertRaises(ValueError):
            with binding.canonical_color_file_read(self.root):
                self.read();other=self.job/'other';self.path.rename(other);self.path.symlink_to(other);self.read()

    def test_exit_rehash_catches_change_even_when_timestamps_are_coarse(self):
        original=binding._Files.stamp;initial=original(self.path.stat())
        def coarse(info):
            value=list(original(info))
            if stat.S_ISREG(info.st_mode):value[3:5]=initial[3:5]
            return tuple(value)
        with patch.object(binding._Files,'stamp',side_effect=coarse):
            with self.assertRaisesRegex(ValueError,'content changed'):
                with binding.canonical_color_file_read(self.root):
                    self.read();self.path.write_bytes(b'other')

    def test_late_unknown_or_recovery_inventory_growth_is_rejected(self):
        for name in ('operation-0002.unknown.json','recovery-publication-pending.json','preview-current.json'):
            with self.subTest(name=name):
                with self.assertRaisesRegex(ValueError,'inventory changed'):
                    with binding.canonical_color_file_read(self.root):
                        self.read();(self.job/name).write_bytes(b'{}')
                (self.job/name).unlink()
        with self.assertRaisesRegex(ValueError,'inventory changed'):
            with binding.canonical_color_file_read(self.root):
                self.read();(self.job/'native-official-capture-new').mkdir()

    def test_native_authority_appearance_is_rejected_and_existing_pending_disables_reuse(self):
        for name in (binding.ACTIVE_NATIVE_WRITE,binding.OFFICIAL_NATIVE_SESSION,binding.DELIVERY_RETIREMENT_BLOCKER):
            marker=self.root/'work'/name
            with self.subTest(marker=name):
                with self.assertRaisesRegex(ValueError,'native authority'):
                    with binding.canonical_color_file_read(self.root):
                        self.read();marker.write_bytes(b'{}')
                original=hashlib.file_digest
                with patch.object(binding.hashlib,'file_digest',wraps=original) as digest:
                    with binding.canonical_color_file_read(self.root):
                        self.assertIsNone(binding._CANONICAL_HASHES.get());self.read();self.read()
                    self.assertEqual(digest.call_count,2)
                marker.unlink()

    def test_copied_context_cannot_be_used_after_exit_or_from_another_thread(self):
        with binding.canonical_color_file_read(self.root):
            self.read();context=copy_context()
            with ThreadPoolExecutor(max_workers=1) as executor:
                with self.assertRaisesRegex(ValueError,'another owner'):
                    executor.submit(context.run,self.read).result()
        with self.assertRaisesRegex(ValueError,'ended'):context.run(self.read)

    async def test_child_async_task_cannot_borrow_parent_scope(self):
        with binding.canonical_color_file_read(self.root):
            self.read()
            async def child():return self.read()
            with self.assertRaisesRegex(ValueError,'another owner'):await asyncio.create_task(child())

    def test_forged_scope_is_not_registered_and_scope_cannot_be_serialized(self):
        forged=binding._CanonicalHashes(self.root)
        forged.files[str(self.path)]=('a'*64,binding._Files.stamp(self.path.stat()))
        token=binding._CANONICAL_HASHES.set(forged)
        try:
            with self.assertRaisesRegex(ValueError,'another owner'):self.read()
        finally:binding._CANONICAL_HASHES.reset(token)
        with binding.canonical_color_file_read(self.root):
            with self.assertRaises(TypeError):pickle.dumps(binding._CANONICAL_HASHES.get())

    def test_json_is_decoded_again_and_caller_mutation_cannot_poison_it(self):
        self.path.write_bytes(b'{"value":1}')
        with binding.canonical_color_file_read(self.root):
            a=binding._Files().obj(self.path,self.job);a['value']=999
            self.assertEqual(binding._Files().obj(self.path,self.job),{'value':1})

    def test_failure_revokes_scope_without_masking_original_error(self):
        with self.assertRaisesRegex(RuntimeError,'original failure'):
            with binding.canonical_color_file_read(self.root):
                self.read();self.path.write_bytes(b'other');raise RuntimeError('original failure')
        self.assertIsNone(binding._CANONICAL_HASHES.get())

    def test_listing_entry_uses_scope_and_keeps_parameter_validation(self):
        from scripts.macos_app_bridge import _list_openmontage_jobs,BlueprintError
        with patch('scripts.macos_app_bridge._read_openmontage_jobs') as listing:
            def project(*args):
                self.read();self.read();return {'jobs':[],'native_write_pending':False}
            listing.side_effect=project
            self.assertEqual(_list_openmontage_jobs({'workspace_root':str(self.root)},self.root)['jobs'],[])
            self.assertEqual(listing.call_count,1)
            with self.assertRaises(BlueprintError):_list_openmontage_jobs({'unexpected':True},self.root)
            self.assertEqual(listing.call_count,1)

    def test_nested_scope_cannot_replace_the_active_read(self):
        with binding.canonical_color_file_read(self.root):
            current=binding._CANONICAL_HASHES.get();self.read()
            with self.assertRaisesRegex(ValueError,'nested'):
                with binding.canonical_color_file_read(self.root):pass
            self.assertIs(binding._CANONICAL_HASHES.get(),current)

    def test_exit_sweep_catches_prior_file_changed_while_last_file_hashes(self):
        second=self.job/'second.bin';second.write_bytes(b'second')
        original=hashlib.file_digest;calls=0
        def change(stream,*args,**kwargs):
            nonlocal calls
            result=original(stream,*args,**kwargs);calls+=1
            if calls==4:self.path.write_bytes(b'other')
            return result
        with patch.object(binding.hashlib,'file_digest',side_effect=change):
            with self.assertRaisesRegex(ValueError,'input changed'):
                with binding.canonical_color_file_read(self.root):
                    self.read();binding._Files().read(second,root=self.job)

    def test_checkpoint_device_projection_is_request_local_exact_and_content_pinned(self):
        path=self.job/'checkpoint.drp';path.write_bytes(b'grade')
        current={'input_stamps':{str(path):list(binding._Files.stamp(path.stat()))},'input_sha256':{str(path):hashlib.sha256(b'grade').hexdigest()},'grade':'unchanged'}
        import copy
        saved=copy.deepcopy(current);saved['input_stamps'][str(path)][0]+=100
        self.assertFalse(binding._canonical_checkpoint_equal(current,saved,self.job))
        with binding.canonical_color_file_read(self.root):
            self.assertTrue(binding._canonical_checkpoint_equal(current,saved,self.job))
            for field in ('identity','hash','grade','device'):
                bad=copy.deepcopy(saved)
                if field=='identity':bad['input_stamps'][str(path)][1]+=1
                elif field=='hash':bad['input_sha256'][str(path)]='0'*64
                elif field=='grade':bad['grade']='changed'
                else:
                    newer=copy.deepcopy(current);newer['input_stamps'][str(path)][0]+=1
                    self.assertFalse(binding._canonical_checkpoint_equal(newer,saved,self.job));continue
                self.assertFalse(binding._canonical_checkpoint_equal(current,bad,self.job))
        self.assertFalse(binding._canonical_checkpoint_equal(current,saved,self.job))

    def test_finish_failure_prevents_public_listing_return_and_late_marker_is_rejected(self):
        from scripts.macos_app_bridge import _list_openmontage_jobs
        def project(*args):self.read();return {'jobs':['must not escape']}
        original=hashlib.file_digest;calls=0
        def marker(stream,*args,**kwargs):
            nonlocal calls
            result=original(stream,*args,**kwargs);calls+=1
            if calls==2:(self.job/'operation-9999.unknown.json').write_bytes(b'{}')
            return result
        with patch('scripts.macos_app_bridge._read_openmontage_jobs',side_effect=project),patch.object(binding.hashlib,'file_digest',side_effect=marker):
            with self.assertRaisesRegex(ValueError,'inventory changed'):_list_openmontage_jobs({'workspace_root':str(self.root)},self.root)
        self.assertIsNone(binding._CANONICAL_HASHES.get())
