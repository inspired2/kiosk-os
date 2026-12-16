#!/usr/bin/env python3
"""Decode one verified USB image into a small, metadata-free RGBA preview.

stdin is an already-open, seekable regular-file descriptor supplied by the USB
path validator. There are no filename arguments and no output files. On success
stdout contains `>4sHH` (b"KIP1", width, height), then width*height*4 RGBA bytes.
Only this disposable helper imports the image codecs; the picker receives raw
bounded pixels and imposes its own wall-clock timeout and cancellation.
"""

from __future__ import annotations

import argparse
import os
import resource
import stat
import struct
import sys
import warnings


MAGIC = b"KIP1"
HEADER = struct.Struct(">4sHH")
MAX_SIDE = 512
MAX_INPUT_BYTES = 128 * 1024 * 1024
MAX_SOURCE_PIXELS = 120_000_000
MAX_ADDRESS_BYTES = 512 * 1024 * 1024
CPU_SECONDS = 4
ALLOWED_FORMATS = ("JPEG", "PNG", "WEBP", "GIF", "BMP", "TIFF")


class PreviewUnavailable(Exception):
    pass


def _limit(kind: int, maximum: int) -> None:
    soft, hard = resource.getrlimit(kind)
    hard = maximum if hard == resource.RLIM_INFINITY else min(maximum, hard)
    soft = hard if soft == resource.RLIM_INFINITY else min(hard, soft)
    resource.setrlimit(kind, (soft, hard))


def constrain_process() -> None:
    # Apply before importing Pillow or opening its plugins. These are resource
    # bounds, not a claim that the process is a complete OS security sandbox.
    _limit(resource.RLIMIT_AS, MAX_ADDRESS_BYTES)
    _limit(resource.RLIMIT_CPU, CPU_SECONDS)
    _limit(resource.RLIMIT_NOFILE, 32)
    _limit(resource.RLIMIT_FSIZE, 0)
    _limit(resource.RLIMIT_CORE, 0)
    sys.dont_write_bytecode = True


def thumbnail_size(value: str) -> int:
    try:
        size = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("size must be an integer") from None
    if not 1 <= size <= MAX_SIDE:
        raise argparse.ArgumentTypeError(f"size must be between 1 and {MAX_SIDE}")
    return size


def file_identity(info: os.stat_result) -> tuple[int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def decode(fd: int, maximum_side: int) -> bytes:
    original = os.fstat(fd)
    if (not stat.S_ISREG(original.st_mode)
            or not 0 < original.st_size <= MAX_INPUT_BYTES):
        raise PreviewUnavailable("Input must be a bounded regular file")
    os.lseek(fd, 0, os.SEEK_SET)

    from PIL import Image, ImageOps

    Image.MAX_IMAGE_PIXELS = MAX_SOURCE_PIXELS
    warnings.simplefilter("error", Image.DecompressionBombWarning)
    # Malformed metadata may contain arbitrary text. It is not useful in the
    # customer's UI or journal, so suppress other decoder warning messages.
    warnings.filterwarnings("ignore", category=UserWarning, module=r"PIL\..*")

    with os.fdopen(os.dup(fd), "rb") as source:
        with Image.open(source, formats=list(ALLOWED_FORMATS)) as image:
            if image.format not in ALLOWED_FORMATS:
                raise PreviewUnavailable("Unsupported image format")
            image.seek(0)
            width, height = image.size
            if width < 1 or height < 1 or width * height > MAX_SOURCE_PIXELS:
                raise PreviewUnavailable("Image dimensions exceed the preview limit")

            # JPEG draft decoding reduces memory before pixels are expanded.
            # Thumbnailing preserves aspect ratio and never enlarges a photo.
            # Pillow's direct conversion of 16-bit gray clamps values >255;
            # use its 32-bit working mode and map the small result to 8 bits.
            gray16 = image.mode.startswith("I;16")
            working = image.convert("I") if gray16 else image
            try:
                working.draft("RGB", (maximum_side, maximum_side))
                working.thumbnail((maximum_side, maximum_side), Image.Resampling.LANCZOS)
                if gray16:
                    toned = working.point(lambda value: value / 256).convert("L")
                    working.close()
                    working = toned
                oriented = ImageOps.exif_transpose(working)
                try:
                    rgba = oriented.convert("RGBA")
                    try:
                        width, height = rgba.size
                        if not (1 <= width <= maximum_side and 1 <= height <= maximum_side):
                            raise PreviewUnavailable("Invalid preview dimensions")
                        pixels = rgba.tobytes()
                    finally:
                        rgba.close()
                finally:
                    if oriented is not working:
                        oriented.close()
            finally:
                if working is not image:
                    working.close()

    if file_identity(os.fstat(fd)) != file_identity(original):
        raise PreviewUnavailable("Input changed while decoding")
    if len(pixels) != width * height * 4:
        raise PreviewUnavailable("Invalid preview pixels")
    return HEADER.pack(MAGIC, width, height) + pixels


def main(argv: list[str] | None = None) -> int:
    try:
        constrain_process()
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--size", type=thumbnail_size, default=MAX_SIDE)
        arguments = parser.parse_args(argv)
        packet = decode(sys.stdin.fileno(), arguments.size)
        sys.stdout.buffer.write(packet)
        sys.stdout.buffer.flush()
        return 0
    except BrokenPipeError:
        # The picker may cancel after we finish decoding. Avoid another flush
        # during interpreter shutdown and do not emit a traceback.
        os._exit(1)
    except Exception:
        # Failed/corrupt/unsupported images stay selectable for upload. A
        # preview failure has no raw image bytes or metadata in its response.
        print("Image preview unavailable", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
