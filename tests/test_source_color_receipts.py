import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import source_color_receipts as receipts


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.pointer = self.root / 'pointer.json'
        self.original = b'{"state":"A"}\n'
        self.pointer.write_bytes(self.original)

    def test_replace_during_parse_keeps_original_bytes_and_SHA_bound(self):
        loads = json.loads
        def replace_then_parse(raw, **kwargs):
            replacement = self.root / 'replacement.json'
            replacement.write_bytes(b'{"state":"B"}\n')
            os.replace(replacement, self.pointer)
            return loads(raw, **kwargs)
        with patch.object(receipts.json, 'loads', side_effect=replace_then_parse):
            value, digest = receipts.read_object_with_sha(self.pointer)
        self.assertEqual(value, {'state': 'A'})
        self.assertEqual(digest, hashlib.sha256(self.original).hexdigest())
        self.assertEqual(json.loads(self.pointer.read_bytes()), {'state': 'B'})

    def test_symlink_inserted_immediately_before_replace_never_touches_external(self):
        sentinel = self.root / 'external-sentinel'
        sentinel.write_bytes(b'protected')
        replace = os.replace
        def race(source, target, **kwargs):
            self.pointer.unlink()
            self.pointer.symlink_to(sentinel)
            return replace(source, target, **kwargs)
        with patch.object(receipts.os, 'replace', side_effect=race):
            receipts.publish_json(self.pointer, {'state': 'safe'})
        self.assertEqual(sentinel.read_bytes(), b'protected')
        self.assertFalse(self.pointer.is_symlink())
        self.assertEqual(json.loads(self.pointer.read_bytes()), {'state': 'safe'})
        self.assertEqual(list(self.root.glob('.source-color-*.tmp')), [])

    def test_unsafe_read_paths_and_payloads_rejected(self):
        link = self.root / 'linked.json'; link.symlink_to(self.pointer)
        fifo = self.root / 'fifo'; os.mkfifo(fifo)
        for path in (link, fifo):
            with self.subTest(path=path), self.assertRaises(ValueError):
                receipts.read_object_with_sha(path)
        self.pointer.write_bytes(b'{"large":"' + b'x'*100 + b'"}')
        with self.assertRaises(ValueError): receipts.read_object_with_sha(self.pointer, limit=32)
        for raw in (b'{"a":1,"a":2}', b'{"nested":{"a":1,"a":2}}', b'{"x":NaN}',
                    b'{"x":Infinity}', b'{"x":-Infinity}', b'[]'):
            self.pointer.write_bytes(raw)
            with self.subTest(raw=raw), self.assertRaises(ValueError): receipts.read_object_with_sha(self.pointer)

    def test_replace_or_fsync_failure_preserves_old_pointer_and_cleans_temporary(self):
        for operation in ('replace', 'fsync'):
            with self.subTest(operation=operation):
                self.pointer.write_bytes(self.original)
                with patch.object(receipts.os, operation, side_effect=OSError('injected write failure')):
                    with self.assertRaises(OSError): receipts.publish_json(self.pointer, {'state': 'new'})
                self.assertEqual(self.pointer.read_bytes(), self.original)
                self.assertEqual(list(self.root.glob('.source-color-*.tmp')), [])


if __name__ == '__main__': unittest.main()
