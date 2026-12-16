"""Exercise the actual bounded decoder with generated raster files.

The ordinary Python suite skips these tests when Pillow is unavailable. The
Nix check runs them with the packaged helper and the pinned Pillow dependency.
No display, USB mount or customer image is required.
"""

import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib

try:
    from PIL import Image, features
except ImportError:
    Image = None
    features = None


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/kiosk-image-preview.py"
HEADER = struct.Struct(">4sHH")
MAX_FILE_BYTES = 128 * 1024 * 1024


@unittest.skipUnless(Image is not None, "Pillow is exercised by the native Nix preview check")
class ImagePreview(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="kiosk-image-preview-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        packaged = os.environ.get("KIOSK_IMAGE_PREVIEW")
        self.command = [packaged] if packaged else [sys.executable, "-s", str(SCRIPT)]

    def invoke(self, path, *arguments):
        with open(path, "rb") as source:
            return subprocess.run(self.command + list(arguments), stdin=source,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  timeout=8, check=False)

    def unpack(self, completed, maximum_side=512):
        self.assertEqual(completed.returncode, 0, completed.stderr.decode(errors="replace"))
        self.assertGreaterEqual(len(completed.stdout), HEADER.size)
        magic, width, height = HEADER.unpack_from(completed.stdout)
        self.assertEqual(magic, b"KIP1")
        self.assertTrue(1 <= width <= maximum_side)
        self.assertTrue(1 <= height <= maximum_side)
        self.assertEqual(len(completed.stdout), HEADER.size + width * height * 4)
        self.assertLessEqual(len(completed.stdout), HEADER.size + 512 * 512 * 4)
        return width, height, completed.stdout[HEADER.size:]

    def assert_unavailable(self, completed):
        self.assertNotEqual(completed.returncode, 0)
        self.assertEqual(completed.stdout, b"")
        self.assertNotIn(b"Traceback", completed.stderr)

    def test_supported_raster_formats(self):
        for kind in ("JPEG", "PNG", "WEBP", "GIF", "BMP", "TIFF"):
            with self.subTest(kind=kind):
                if kind == "WEBP" and not features.check("webp"):
                    continue
                if kind == "JPEG" and not features.check("jpg"):
                    continue
                path = self.root / ("photo." + kind.lower())
                with Image.new("RGB", (80, 40), (200, 60, 20)) as source:
                    source.save(path, format=kind)
                width, height, pixels = self.unpack(self.invoke(path, "--size", "32"), 32)
                self.assertEqual((width, height), (32, 16))
                self.assertEqual(pixels[3], 255)
                self.assertLess(abs(pixels[0] - 200), 8)
                self.assertLess(abs(pixels[1] - 60), 8)

    def test_small_rgba_image_is_not_enlarged_and_alpha_is_preserved(self):
        path = self.root / "Прозрачное фото.png"
        values = [(255, 0, 0, 255), (0, 255, 0, 128), (0, 0, 255, 0),
                  (11, 22, 33, 255), (44, 55, 66, 64), (77, 88, 99, 200)]
        with Image.new("RGBA", (3, 2)) as source:
            source.putdata(values)
            source.save(path)
        width, height, pixels = self.unpack(self.invoke(path))
        self.assertEqual((width, height), (3, 2))
        self.assertEqual(pixels, bytes(value for pixel in values for value in pixel))

    def test_large_png_is_bounded_and_keeps_aspect_ratio(self):
        path = self.root / "wide.png"
        with Image.new("RGB", (1800, 900), (42, 84, 126)) as source:
            source.save(path)
        width, height, unused = self.unpack(self.invoke(path))
        self.assertEqual((width, height), (512, 256))

    def test_exif_orientation_is_applied_to_raw_pixels(self):
        path = self.root / "rotated.png"
        colors = [(255, 0, 0), (0, 255, 0), (0, 0, 255),
                  (255, 255, 0), (255, 0, 255), (0, 255, 255)]
        with Image.new("RGB", (3, 2)) as source:
            source.putdata(colors)
            exif = Image.Exif()
            exif[274] = 6  # Ninety degrees clockwise.
            source.save(path, exif=exif)
        width, height, pixels = self.unpack(self.invoke(path))
        self.assertEqual((width, height), (2, 3))
        expected = [colors[index] + (255,) for index in (3, 0, 4, 1, 5, 2)]
        self.assertEqual(pixels, bytes(value for pixel in expected for value in pixel))

    def test_jpeg_orientation_after_resizing_keeps_portrait_shape(self):
        path = self.root / "phone.jpg"
        with Image.new("RGB", (800, 400), (40, 80, 120)) as source:
            exif = Image.Exif()
            exif[274] = 6
            source.save(path, exif=exif, quality=95)
        width, height, unused = self.unpack(self.invoke(path, "--size", "128"), 128)
        self.assertEqual((width, height), (64, 128))

    def test_animated_gif_uses_only_the_first_frame(self):
        path = self.root / "animation.gif"
        with Image.new("RGB", (8, 8), "red") as first, Image.new("RGB", (8, 8), "blue") as second:
            first.save(path, save_all=True, append_images=[second], duration=100, loop=0)
        width, height, pixels = self.unpack(self.invoke(path))
        self.assertEqual((width, height), (8, 8))
        self.assertEqual(pixels, bytes((255, 0, 0, 255)) * 64)

    def test_gray_and_cmyk_images_have_rgba_output(self):
        for mode, color, kind in (("L", 90, "PNG"), ("CMYK", (0, 200, 200, 0), "JPEG")):
            with self.subTest(mode=mode):
                path = self.root / mode
                with Image.new(mode, (16, 8), color) as source:
                    source.save(path, format=kind)
                width, height, pixels = self.unpack(self.invoke(path))
                self.assertEqual((width, height), (16, 8))
                self.assertEqual(pixels[3::4], b"\xff" * 128)

    def test_16_bit_grayscale_png_and_tiff_preserve_midtones(self):
        for kind in ("PNG", "TIFF"):
            with self.subTest(kind=kind):
                path = self.root / ("gray16." + kind.lower())
                with Image.new("I;16", (200, 100), 32768) as source:
                    source.save(path, format=kind)
                width, height, pixels = self.unpack(self.invoke(path, "--size", "128"), 128)
                self.assertEqual((width, height), (128, 64))
                self.assertEqual(pixels, bytes((128, 128, 128, 255)) * (width * height))

    def test_corrupt_unsupported_and_empty_inputs_have_no_pixels(self):
        inputs = [b"", b"not an image", b"\xff\xd8truncated JPEG",
                  b'%PDF-1.7\nnot a supported preview\n',
                  b'<svg xmlns="http://www.w3.org/2000/svg"><image href="file:///etc/passwd"/></svg>']
        for index, content in enumerate(inputs):
            with self.subTest(index=index):
                path = self.root / str(index)
                path.write_bytes(content)
                self.assert_unavailable(self.invoke(path))

    def test_sparse_oversize_file_is_rejected_before_decode(self):
        path = self.root / "oversize.png"
        with open(path, "wb") as stream:
            stream.write(b"\x89PNG\r\n\x1a\n")
            stream.truncate(MAX_FILE_BYTES + 1)
        self.assert_unavailable(self.invoke(path))

    def test_excessive_pixel_dimensions_are_rejected(self):
        def chunk(kind, data):
            return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        # The header advertises 200 million source pixels. No giant image is
        # generated or allocated by the test process.
        data = (b"\x89PNG\r\n\x1a\n"
                + chunk(b"IHDR", struct.pack(">IIBBBBB", 20000, 10000, 8, 2, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(b"")) + chunk(b"IEND", b""))
        path = self.root / "oversize-dimensions.png"
        path.write_bytes(data)
        self.assert_unavailable(self.invoke(path))

    def test_piped_input_is_not_accepted_as_an_authorized_file(self):
        completed = subprocess.run(self.command, input=b"not a regular file",
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   timeout=8, check=False)
        self.assert_unavailable(completed)

    def test_output_size_and_filename_arguments_are_restricted(self):
        path = self.root / "photo.png"
        with Image.new("RGB", (2, 2), "red") as source:
            source.save(path)
        for arguments in (("--size", "0"), ("--size", "513"),
                          ("--size", "-1"), ("--size", "x"), (str(path),)):
            with self.subTest(arguments=arguments):
                self.assert_unavailable(self.invoke(path, *arguments))


if __name__ == "__main__":
    unittest.main(verbosity=2)
