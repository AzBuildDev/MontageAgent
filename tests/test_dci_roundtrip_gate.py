"""Real DRX fixtures exercise the narrow official DCI comparison boundary."""
import asyncio
import copy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock

from scripts.openmontage_source_color_execution import verify_roundtrip_grade_content, execute_source_color
from scripts.resolve_task_backend import OFFICIAL
from tests import test_dci_native_grade_content as fixture


class DciRoundtripGateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture.DCINativeGradeContentTests.setUpClass()
        cls.addClassCleanup(fixture.DCINativeGradeContentTests.temporary.cleanup)
        cls.actual = fixture.DCINativeGradeContentTests.control
        cls.template = fixture.DCINativeGradeContentTests.approved
        cls.native_path = (Path(fixture.DCINativeGradeContentTests.temporary.name) / 'control_native.drx').resolve()

    def compare(self, actual, template, guard, natural=True, native_path=None):
        return asyncio.run(verify_roundtrip_grade_content(actual, template, natural=natural,
                           basis_guard=guard, cut_index=1, candidate={'timeline_item_id':'child'},
                           native_path=self.native_path if native_path is None else native_path))

    def test_registered_export_needs_guard_and_never_normalizes_template(self):
        with self.assertRaises(ValueError): self.compare(self.actual, self.template, None)
        guard = AsyncMock(return_value=fixture.BASIS)
        self.assertEqual(self.compare(self.actual, self.template, guard), 'registered_dci')
        guard.assert_awaited_once()
        changed = copy.deepcopy(self.template); changed['nodes'][1]['params']['gain']['r'] += 0.1
        with self.assertRaises(ValueError): self.compare(self.actual, changed, AsyncMock(return_value=fixture.BASIS))

    def test_unregistered_export_or_non_natural_mode_stays_rejected(self):
        changed = copy.deepcopy(self.actual); changed['recordTC'] = '01:00:03:00'
        with self.assertRaises(ValueError): self.compare(changed, self.template, AsyncMock(return_value=fixture.BASIS))
        guard = AsyncMock(return_value=fixture.BASIS)
        with self.assertRaises(ValueError): self.compare(self.actual, self.template, guard, natural=False)
        guard.assert_not_awaited()

    def test_forged_dci_guard_cannot_authorize_an_official_execution(self):
        with self.assertRaisesRegex(ValueError, 'exact official execution backend'):
            asyncio.run(execute_source_color(AsyncMock(), AsyncMock(), None, None,
                {'resolve_backend':OFFICIAL}, None, 'sha', 'path',
                before_publish=AsyncMock(), dci_basis_guard=AsyncMock()))

    def test_parser_result_cannot_mask_modified_original_drx_bytes(self):
        with tempfile.TemporaryDirectory() as temp:
            altered = Path(temp).resolve() / 'altered.drx'
            altered.write_bytes(self.native_path.read_bytes() + b' ')
            guard = AsyncMock(return_value=fixture.BASIS)
            with self.assertRaisesRegex(ValueError, 'DRX bytes'):
                self.compare(self.actual, self.template, guard, native_path=altered)
            guard.assert_not_awaited()
        other_registered = self.native_path.with_name('original_native.drx')
        with self.assertRaisesRegex(ValueError, 'DRX bytes'):
            self.compare(self.actual, self.template, AsyncMock(return_value=fixture.BASIS), native_path=other_registered)


if __name__ == '__main__': unittest.main()
