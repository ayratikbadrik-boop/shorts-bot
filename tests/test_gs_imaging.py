# -*- coding: utf-8 -*-
"""Тесты gs_imaging.cover_crop (Pillow)."""

import unittest

from PIL import Image

from shorts_bot.media.gs_imaging import cover_crop


class TestCoverCrop(unittest.TestCase):
    def test_landscape_to_portrait_fills_and_centers(self):
        src = Image.new("RGB", (200, 100), (10, 20, 30))
        out = cover_crop(src, 100, 200)
        self.assertEqual(out.size, (100, 200))
        self.assertEqual(out.mode, "RGB")

    def test_portrait_unchanged_size(self):
        src = Image.new("RGB", (100, 200), (1, 2, 3))
        out = cover_crop(src, 100, 200)
        self.assertEqual(out.size, (100, 200))
        self.assertEqual(out.getpixel((50, 100)), (1, 2, 3))

    def test_exact_rect_crop(self):
        src = Image.new("RGB", (100, 100), (0, 0, 0))
        # верхняя половина белая, нижняя чёрная
        for y in range(50):
            for x in range(100):
                src.putpixel((x, y), (255, 255, 255))
        out = cover_crop(src, 100, 50)
        self.assertEqual(out.size, (100, 50))
        # при равном масштабе center-crop по вертикали: (100-50)//2 = 25
        self.assertEqual(out.getpixel((10, 0)), (255, 255, 255))
        self.assertEqual(out.getpixel((10, 49)), (0, 0, 0))

    def test_odd_sizes_floor_offsets(self):
        src = Image.new("RGB", (101, 99), (7, 7, 7))
        out = cover_crop(src, 50, 50)
        self.assertEqual(out.size, (50, 50))

    def test_upscales_when_smaller_than_target(self):
        src = Image.new("RGB", (20, 10), (5, 6, 7))
        out = cover_crop(src, 100, 100)
        self.assertEqual(out.size, (100, 100))
        self.assertEqual(out.getpixel((50, 50)), (5, 6, 7))

    def test_no_mutation_of_size(self):
        src = Image.new("RGB", (120, 80), (9, 9, 9))
        before = src.size
        cover_crop(src, 90, 90)
        self.assertEqual(src.size, before)


if __name__ == "__main__":
    unittest.main()
