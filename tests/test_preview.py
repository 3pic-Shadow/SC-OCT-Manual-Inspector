from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from PIL import Image

from manual_inspector.app import (
    calculate_grid_layout,
    create_display_preview,
    crop_image_left_in_place,
    scale_preview_to_target,
)


class PreviewTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def assert_preview(self, name: str, image: Image.Image, expected_pixel: int) -> None:
        path = self.root / name
        image.save(path)
        preview = create_display_preview(path, (240, 160))
        self.assertEqual(preview.mode, "L")
        self.assertLessEqual(preview.width, 240)
        self.assertLessEqual(preview.height, 160)
        low, high = preview.getextrema()
        self.assertLessEqual(abs(low - expected_pixel), 1)
        self.assertLessEqual(abs(high - expected_pixel), 1)

    def test_creates_small_preview_from_8_bit_png(self) -> None:
        self.assert_preview("eight.png", Image.new("L", (1200, 700), 128), 128)

    def test_creates_small_preview_from_16_bit_tiff(self) -> None:
        self.assert_preview("sixteen.tif", Image.new("I;16", (1200, 700), 32768), 127)

    def test_creates_small_preview_from_float_tiff(self) -> None:
        self.assert_preview("float.tif", Image.new("F", (1200, 700), 2048.0), 7)

    def test_larger_images_reduce_dynamic_grid_columns(self) -> None:
        small_columns, _small_width, _small_height = calculate_grid_layout(1320, 24, 180)
        large_columns, _large_width, _large_height = calculate_grid_layout(1320, 24, 220)

        self.assertEqual(small_columns, 6)
        self.assertEqual(large_columns, 5)

    def test_fit_width_layout_uses_the_full_workspace(self) -> None:
        columns, tile_width, _image_height = calculate_grid_layout(1320, 24, 1320)

        self.assertEqual(columns, 1)
        self.assertGreater(tile_width, 1250)

    def test_small_preview_is_scaled_up_to_fill_its_display_area(self) -> None:
        preview = Image.new("L", (240, 140), 128)

        scaled = scale_preview_to_target(preview, (1200, 700))

        self.assertEqual(scaled.size, (1200, 700))

    def test_crops_left_pixels_in_place(self) -> None:
        path = self.root / "crop.png"
        image = Image.new("L", (8, 3))
        for x in range(image.width):
            for y in range(image.height):
                image.putpixel((x, y), x * 10)
        image.save(path)

        crop_image_left_in_place(path, 2)

        with Image.open(path) as cropped:
            self.assertEqual(cropped.size, (6, 3))
            self.assertEqual(cropped.getpixel((0, 0)), 20)

    def test_rejects_crop_that_would_remove_the_whole_image(self) -> None:
        path = self.root / "too-small.png"
        Image.new("L", (8, 3), 128).save(path)

        with self.assertRaises(ValueError):
            crop_image_left_in_place(path, 8)

        with Image.open(path) as unchanged:
            self.assertEqual(unchanged.size, (8, 3))


if __name__ == "__main__":
    unittest.main()
