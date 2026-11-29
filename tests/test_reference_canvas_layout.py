from __future__ import annotations

import importlib.util
import tempfile
import unittest
from pathlib import Path

from scripts.reference_canvas_layout import (
    detect_frame_canvas_layout,
    detect_reference_canvas_layout,
    measure_frame_canvas_layout,
    measure_reference_canvas_layout,
)


IMAGE_RUNTIME_READY = importlib.util.find_spec("PIL") is not None and importlib.util.find_spec("numpy") is not None


@unittest.skipUnless(IMAGE_RUNTIME_READY, "fixed native-video image runtime is required")
class ReferenceCanvasLayoutTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def _write_frame(self, name: str, *, bounds: tuple[int, int, int, int] | None) -> Path:
        import numpy as np
        from PIL import Image

        height, width = 100, 200
        if bounds is None:
            x = np.arange(width, dtype=np.uint8)[None, :]
            y = np.arange(height, dtype=np.uint8)[:, None]
            pixels = np.empty((height, width, 3), dtype=np.uint8)
            pixels[:, :, 0] = (x + y) % 255
            pixels[:, :, 1] = (2 * x + y) % 255
            pixels[:, :, 2] = (x + 2 * y) % 255
        else:
            pixels = np.full((height, width, 3), (185, 187, 189), dtype=np.uint8)
            left, top, right, bottom = bounds
            content_height = bottom - top
            content_width = right - left
            x = np.arange(content_width, dtype=np.uint8)[None, :]
            y = np.arange(content_height, dtype=np.uint8)[:, None]
            pixels[top:bottom, left:right, 0] = (30 + x + y) % 220
            pixels[top:bottom, left:right, 1] = (60 + 2 * x + y) % 220
            pixels[top:bottom, left:right, 2] = (90 + x + 2 * y) % 220
        path = self.root / name
        Image.fromarray(pixels, mode="RGB").save(path)
        return path

    def test_outer_scene_pixels_are_full_frame(self):
        frame = self._write_frame("full.png", bounds=None)
        self.assertEqual(detect_frame_canvas_layout(frame), "full_frame")

    def test_inset_aspect_selects_portrait_or_other_matted(self):
        portrait = self._write_frame("portrait.png", bounds=(75, 5, 125, 95))
        landscape = self._write_frame("landscape.png", bounds=(30, 5, 170, 95))
        square = self._write_frame("square.png", bounds=(55, 5, 145, 95))
        compressed_square = self._write_frame("compressed-square.png", bounds=(55, 4, 145, 96))
        self.assertEqual(detect_frame_canvas_layout(portrait), "portrait_insert")
        self.assertEqual(detect_frame_canvas_layout(landscape), "other_matted")
        self.assertEqual(detect_frame_canvas_layout(square), "other_matted")
        self.assertEqual(detect_frame_canvas_layout(compressed_square), "other_matted")

    def test_shot_requires_consistent_frame_layout(self):
        first = self._write_frame("first.png", bounds=(75, 5, 125, 95))
        second = self._write_frame("second.png", bounds=(30, 5, 170, 95))
        self.assertIsNone(detect_reference_canvas_layout((first, second)))

    def test_measurement_preserves_exclusive_pixel_bounds_and_matte_color(self):
        frame = self._write_frame("measured.png", bounds=(75, 5, 125, 95))
        self.assertEqual(measure_frame_canvas_layout(frame), {
            "layout": "portrait_insert", "canvas": [200, 100], "bounds": [75, 5, 125, 95],
            "matte_rgb": [185., 187., 189.]})
        full = self._write_frame("full-measured.png", bounds=None)
        self.assertEqual(measure_frame_canvas_layout(full)["bounds"], [0, 0, 200, 100])
        self.assertIsNone(measure_frame_canvas_layout(full)["matte_rgb"])

    def test_same_layout_label_is_insufficient_when_rectangle_moves(self):
        first = self._write_frame("first.png", bounds=(75, 5, 125, 95))
        stable = self._write_frame("stable.png", bounds=(75, 5, 125, 95))
        moved = self._write_frame("moved.png", bounds=(70, 5, 120, 95))
        self.assertEqual(detect_reference_canvas_layout((first, stable, moved)), "portrait_insert")
        self.assertIsNone(measure_reference_canvas_layout((first, stable, moved)))
        self.assertEqual(measure_reference_canvas_layout((first, stable, first))["bounds"], [75, 5, 125, 95])

    def test_missing_blank_or_empty_frames_do_not_invent_an_inset(self):
        from PIL import Image
        blank = self.root / "blank.png"
        Image.new("RGB", (200, 100), "gray").save(blank)
        self.assertIsNone(measure_frame_canvas_layout(blank))
        self.assertIsNone(measure_frame_canvas_layout(self.root / "missing.png"))
        self.assertIsNone(measure_reference_canvas_layout([]))

    def test_changing_compression_halos_do_not_move_the_measured_rectangle(self):
        import numpy as np
        from PIL import Image

        paths = []
        bounds = (55, 5, 145, 95)
        for halo in (2, 4, 8):
            path = self._write_frame(f"halo-{halo}.png", bounds=bounds)
            pixels = np.asarray(Image.open(path)).copy()
            # Ringing outside the true content varies by frame and crosses the
            # classification's 3/255 threshold without being a visible inset.
            pixels[5:95, 145:145 + halo] = (194, 196, 198)
            Image.fromarray(pixels).save(path)
            paths.append(path)
        self.assertEqual([measure_frame_canvas_layout(path)["bounds"] for path in paths], [list(bounds)] * 3)
        self.assertEqual(measure_reference_canvas_layout(paths)["bounds"], list(bounds))

    def test_nearly_matte_colored_content_does_not_claim_precise_geometry(self):
        from PIL import Image

        path = self.root / "low-contrast.png"
        image = Image.new("RGB", (200, 100), (185, 187, 189))
        image.paste((193, 195, 197), (75, 5, 125, 95))
        image.save(path)
        self.assertEqual(detect_frame_canvas_layout(path), "portrait_insert")
        self.assertIsNone(measure_frame_canvas_layout(path))


if __name__ == "__main__":
    unittest.main()
