import unittest

import numpy as np

from scripts.native_video_canvas_layout import (
    CANVAS_LAYOUT_VERSION,
    classify_canvas_layout,
    classify_frame_canvas_layout,
)


def chw(image: np.ndarray) -> np.ndarray:
    return np.transpose(image, (2, 0, 1))


class NativeVideoCanvasLayoutTests(unittest.TestCase):
    def test_full_frame_when_corners_are_not_a_uniform_matte(self):
        image = np.indices((96, 96)).sum(axis=0).astype(np.uint8)
        rgb = np.stack((image, 255 - image, image // 2), axis=2)
        self.assertEqual(classify_frame_canvas_layout(chw(rgb)), "full_frame")

    def test_portrait_insert_uses_broad_side_matte(self):
        image = np.zeros((100, 100, 3), dtype=np.uint8)
        image[:, 35:65] = 255
        self.assertEqual(classify_frame_canvas_layout(chw(image)), "portrait_insert")

    def test_row_only_matte_is_other_matted(self):
        image = np.zeros((100, 100, 3), dtype=np.uint8)
        image[20:80, :] = 255
        self.assertEqual(classify_frame_canvas_layout(chw(image)), "other_matted")

    def test_mixed_requires_all_frames_to_be_classifiable(self):
        portrait = np.zeros((100, 100, 3), dtype=np.uint8)
        portrait[:, 35:65] = 255
        letterbox = np.zeros((100, 100, 3), dtype=np.uint8)
        letterbox[20:80, :] = 255
        result = classify_canvas_layout(np.stack((chw(portrait), chw(letterbox))))
        self.assertEqual(result.version, CANVAS_LAYOUT_VERSION)
        self.assertEqual(result.per_frame, ("portrait_insert", "other_matted"))
        self.assertEqual(result.aggregate, "mixed")

    def test_any_unclassifiable_frame_makes_aggregate_unknown(self):
        valid = np.zeros((64, 64, 3), dtype=np.uint8)
        invalid = np.zeros((64, 64, 3), dtype=np.uint8)
        cache = np.stack((chw(valid), chw(invalid))).astype(np.float32)
        result = classify_canvas_layout(cache)
        self.assertEqual(result.per_frame, ("unknown", "unknown"))
        self.assertEqual(result.aggregate, "unknown")
        self.assertEqual(
            classify_frame_canvas_layout(np.zeros((3, 63, 64), dtype=np.uint8)),
            "unknown",
        )


if __name__ == "__main__":
    unittest.main()
