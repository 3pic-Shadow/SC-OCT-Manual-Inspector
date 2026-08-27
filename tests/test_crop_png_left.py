from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from PIL import Image

from crop_png_left import crop_png_in_place, find_png_files, validate_pngs


class CropPngLeftTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def test_finds_pngs_recursively_and_ignores_other_files(self) -> None:
        nested = self.root / "group"
        nested.mkdir()
        Image.new("L", (30, 10)).save(self.root / "one.PNG")
        Image.new("L", (30, 10)).save(nested / "two.png")
        (nested / "ignore.txt").write_text("not an image", encoding="utf-8")

        paths = find_png_files(self.root)

        self.assertEqual({path.name for path in paths}, {"one.PNG", "two.png"})

    def test_crops_exactly_twenty_pixels_from_the_left(self) -> None:
        path = self.root / "frame.png"
        image = Image.new("L", (30, 4))
        for x in range(image.width):
            for y in range(image.height):
                image.putpixel((x, y), x)
        image.save(path)

        validate_pngs([path], 20)
        crop_png_in_place(path, 20)

        with Image.open(path) as cropped:
            self.assertEqual(cropped.size, (10, 4))
            self.assertEqual(cropped.getpixel((0, 0)), 20)

    def test_validation_happens_before_any_crop(self) -> None:
        valid = self.root / "valid.png"
        too_narrow = self.root / "narrow.png"
        Image.new("L", (30, 4), 10).save(valid)
        Image.new("L", (20, 4), 20).save(too_narrow)

        with self.assertRaises(ValueError):
            validate_pngs([valid, too_narrow], 20)

        with Image.open(valid) as unchanged:
            self.assertEqual(unchanged.size, (30, 4))


if __name__ == "__main__":
    unittest.main()
