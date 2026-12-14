import unittest
import zlib

from comfy_workflow_api.client import png_file_size, png_size
from support.fixtures import PALETTE, ROBOT, grayscale_png


class PngIntegrityTests(unittest.TestCase):
    def test_decodes_split_idat_multi_buffer_and_interlaced_rows(self):
        # On an 8x8 canvas Adam7 visits 64 samples in 15 scanlines.
        for png in (ROBOT, PALETTE, grayscale_png(513, 333),
                    grayscale_png(513, 333, compressed=zlib.compress(bytes(514 * 333), level=0)),
                    grayscale_png(8, 8, pixels=bytes(64 + 15), interlace=1)):
            self.assertEqual(png_file_size(png), png_size(png))

    def test_bad_pixel_streams_with_valid_chunk_checksums(self):
        for png in (grayscale_png(64, 64)[:24], grayscale_png(64, 64, pixels=b'\0'),
                    grayscale_png(1, 1, pixels=b'\5\0'), grayscale_png(1, 1, pixels=bytes(3)),
                    grayscale_png(1, 1, compressed=b'bad'), grayscale_png(1, 1, compressed=zlib.compress(bytes(2))[:-1]),
                    grayscale_png(1, 1, compressed=zlib.compress(bytes(2)) + b'tail'), grayscale_png(1, 1) + b'tail'):
            with self.subTest(png=png[-20:]), self.assertRaises(ValueError):
                png_file_size(png)
