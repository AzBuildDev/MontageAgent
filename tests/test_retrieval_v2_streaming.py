"""Ranking-phase scalability; fixtures are not accepted producer databases."""
import copy
import hashlib
import random
import sqlite3
import struct
import tracemalloc
import unittest
from unittest.mock import Mock

import numpy as np

from scripts import search_native_video_retrieval_v2 as search


def row(clip, attempt="attempt", segment=0, *, axis=0, sign=1.0, dim=64):
    values = [0.0] * dim
    values[axis] = sign
    blob = struct.pack(f"<{dim}e", *values)
    return {"clip_id": clip, "attempt_id": attempt, "segment_index": segment,
            "vector_blob": blob, "vector_sha256": hashlib.sha256(blob).hexdigest(),
            "start_seconds": 0.0, "end_seconds": 1.0, "source_duration": 2.0,
            "relative_path": "fixture.mp4", "source_sha256": "a" * 64,
            "index_source_sha256": "a" * 64}


def key(value):
    return value["clip_id"], value["attempt_id"], value["segment_index"]


def coverage(rows):
    return {key(value): {"fixture": key(value)} for value in rows}


def query(dim=64):
    vector = np.zeros(dim, dtype=np.float32); vector[0] = 1.0
    return vector


class RetrievalV2StreamingTests(unittest.TestCase):
    def rank(self, rows, *, top_k=5, expected=None):
        return search._top_candidates(iter(rows), query(), coverage(rows) if expected is None else expected,
                                      embedding_dim=64, top_k=top_k)

    def test_exact_cosine_and_all_ties_equal_independent_full_sort(self):
        rows = [row(f"clip-{i:04}", axis=i % 3, sign=-1.0 if i % 7 == 0 else 1.0) for i in range(1500)]
        rows += [row("same", attempt, index) for attempt in ("z", "a") for index in (10, 2, 1)]
        random.Random(43).shuffle(rows)
        before = copy.deepcopy(rows)
        expected = []
        for value in rows:
            raw = np.array(struct.unpack("<64e", value["vector_blob"]), dtype=np.float64)
            score = float(np.dot(query().astype(np.float64), raw) / np.sqrt(np.dot(raw, raw)))
            expected.append(((-score, *key(value)), value))
        expected.sort(key=lambda value: value[0])
        for k in (1, 2, 10, 1000):
            actual = self.rank(rows, top_k=k)
            self.assertEqual([(value[0], value[1]) for value in actual], expected[:k])
        self.assertEqual(rows, before)
        tied = self.rank([row("same", attempt, index) for attempt in ("z", "a") for index in (10, 2, 1)], top_k=6)
        self.assertEqual([value[0][1:] for value in tied],
                         [("same", "a", 1), ("same", "a", 2), ("same", "a", 10),
                          ("same", "z", 1), ("same", "z", 2), ("same", "z", 10)])

    def test_top_k_exceeding_count_or_empty_never_invents_hits(self):
        self.assertEqual(len(self.rank([row("one")], top_k=1000)), 1)
        self.assertEqual(self.rank([], top_k=1000), [])

    def test_single_pass_iterator_and_every_vector_checked(self):
        rows = [row(str(i), axis=i % 3) for i in range(53)]
        expected = coverage(rows)
        class SinglePass:
            def __init__(self): self.calls = 0
            def __iter__(self):
                self.calls += 1
                if self.calls > 1: raise AssertionError("must not iterate twice")
                yield from rows
        source = SinglePass()
        from unittest.mock import patch
        with patch.object(search, "_decode_stored_vector", wraps=search._decode_stored_vector) as decode:
            hits = search._top_candidates(source, query(), expected, embedding_dim=64, top_k=3)
        self.assertEqual(decode.call_count, 53)
        self.assertEqual(source.calls, 1)
        self.assertEqual(len(hits), 3)
        self.assertEqual(expected, {})

    def test_duplicate_missing_and_unexpected_coverage_reject(self):
        rows = [row("one"), row("two", axis=1)]
        for streamed, expected in ((rows + [rows[0]], coverage(rows)), (rows[:1], coverage(rows)),
                                   (rows + [row("foreign")], coverage(rows))):
            with self.subTest(streamed=len(streamed)), self.assertRaisesRegex(search.RetrievalV2SearchError, "coverage"):
                self.rank(streamed, top_k=1, expected=expected)

    def test_invalid_loser_source_or_vector_still_rejects_whole_search(self):
        winner, loser = row("winner"), row("loser", axis=1)
        for changes, message in (({"end_seconds": 3.0}, "beyond source"),
                                 ({"start_seconds": float("nan")}, "not finite"),
                                 ({"relative_path": ""}, "relative_path"),
                                 ({"index_source_sha256": "b" * 64}, "source SHA"),
                                 ({"vector_sha256": "0" * 64}, "BLOB SHA"),
                                 ({"vector_blob": b"short"}, "BLOB length")):
            rows = [winner, {**loser, **changes}]
            with self.subTest(changes=changes), self.assertRaisesRegex(search.RetrievalV2SearchError, message):
                self.rank(rows, top_k=1)

    def test_candidate_query_returns_cursor_not_fetchall_and_does_not_sort_sql(self):
        cursor = Mock()
        cursor.fetchall.side_effect = AssertionError("full vectors must not be materialized")
        connection = Mock(); connection.execute.return_value = cursor
        self.assertIs(search._candidate_rows(connection, model_key="model", build_id="build"), cursor)
        sql, params = connection.execute.call_args.args
        self.assertNotIn("ORDER BY", sql)
        self.assertEqual(params, ("model", "build"))
        cursor.fetchall.assert_not_called()

    def test_invalid_current_nonwinner_conflict_index_rejects_but_history_ignored(self):
        connection = sqlite3.connect(":memory:")
        self.addCleanup(connection.close)
        connection.executescript("""
            CREATE TABLE native_video_conflicts(clip_id,attempt_id,chunk_id,conflict_index,kind);
            CREATE TABLE native_video_chunks(clip_id,attempt_id,chunk_id,chunk_index);
            CREATE TABLE native_video_editing_segments(clip_id,attempt_id,segment_index);
            CREATE TABLE native_video_editing_indexes(clip_id,attempt_id,is_current,editing_status);
            INSERT INTO native_video_chunks VALUES('loser','attempt','chunk',0);
            INSERT INTO native_video_editing_segments VALUES('loser','attempt',0);
            INSERT INTO native_video_editing_indexes VALUES('loser','attempt',0,'index_ready');
            INSERT INTO native_video_conflicts VALUES('loser','attempt','chunk',-1,'soft');
        """)
        search._validate_conflict_indices(connection)
        connection.execute("UPDATE native_video_editing_indexes SET is_current=1")
        for invalid in (-1, "not-a-number", None):
            connection.execute("UPDATE native_video_conflicts SET conflict_index=?", (invalid,))
            with self.subTest(index=invalid), self.assertRaisesRegex(search.RetrievalV2SearchError, "conflict detail is invalid"):
                search._validate_conflict_indices(connection)
        connection.execute("UPDATE native_video_conflicts SET kind='provenance'")
        search._validate_conflict_indices(connection)

    def test_ranking_incremental_memory_does_not_scale_with_all_vector_rows(self):
        # The external coverage map is intentionally built outside measurement.
        # This bounds ranking overhead, not the unchanged full frozen validator.
        peaks = []
        for count in (300, 20000):
            expected = {(f"clip-{i:06}", "attempt", 0): {} for i in range(count)}
            def source():
                for i in range(count): yield row(f"clip-{i:06}", axis=i % 3)
            tracemalloc.start()
            try:
                hits = search._top_candidates(source(), query(), expected, embedding_dim=64, top_k=7)
                peaks.append(tracemalloc.get_traced_memory()[1])
            finally:
                tracemalloc.stop()
            self.assertEqual(len(hits), 7)
        self.assertLess(peaks[1], max(2_000_000, peaks[0] * 3), peaks)


if __name__ == "__main__": unittest.main()
