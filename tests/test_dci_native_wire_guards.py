"""Malformed native wire evidence must fail closed without coercion."""
import unittest

from scripts.openmontage_style import _native_field_buffer, _native_fields_sha, _is_dci_matrix


class DciNativeWireGuardsTests(unittest.TestCase):
    def test_parent_with_non_field_or_boolean_metadata_fails_cleanly(self):
        for fields in ([None], [1], [{'fieldNum': True, 'wireType': 2}],
                       [{'fieldNum': 9, 'wireType': True}]):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                _native_field_buffer({'_fields': fields}, 9)

    def test_field_positions_are_bounded_integers(self):
        field = {'fieldNum': 1, 'wireType': 0, 'rawValue': 0, 'pos': 0}
        _native_fields_sha({'_fields': [field]})
        for position in (True, -1, 16 * 1024 * 1024):
            with self.subTest(position=position), self.assertRaises(ValueError):
                _native_fields_sha({'_fields': [{**field, 'pos': position}]})

    def test_malformed_matrix_outer_field_returns_false(self):
        matrix = {'_fields': [], **{f'F{i}': (1 if i in (1, 9) else .9375 if i == 5 else 0)
                                   for i in range(1, 10)}}
        for outer in ([None], [1], [{'fieldNum': 10, 'wireType': 2, 'pos': False}]):
            with self.subTest(outer=outer):
                self.assertFalse(_is_dci_matrix({'F10': matrix, '_fields': outer}))


if __name__ == '__main__': unittest.main()
