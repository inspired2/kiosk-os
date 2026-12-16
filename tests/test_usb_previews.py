"""Preview queue, memory lifetime and real helper-process boundary checks."""

from contextlib import contextmanager
import os
from pathlib import Path
import queue
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
import kiosk_usb_picker as picker
import kiosk_usb_previews as previews


def request(name="Фото.jpg", inode=1, sequence="1"):
    device = picker.Device(83, 1, 8, 17, Path("/run/media/kiosk/USB-8-17"),
                           "vfat", "/dev/sdb1", sequence)
    entry = picker.Entry(name, False, 120, 123456, inode)
    return previews.PreviewRequest(device, ("Отпуск", name), entry)


class Protocol(unittest.TestCase):
    def test_exact_rgba_payload(self):
        rgba = bytes((255, 0, 0, 255, 0, 0, 255, 255))
        result = previews.decode_payload(struct.pack(">4sHH", b"KIP1", 2, 1) + rgba)
        self.assertEqual(result, previews.DecodedImage(2, 1, rgba))

    def test_bad_dimensions_magic_lengths_and_extra_data(self):
        cases = [b"", b"KIP1", struct.pack(">4sHH", b"BAD1", 1, 1) + b"\0" * 4,
                 struct.pack(">4sHH", b"KIP1", 0, 1),
                 struct.pack(">4sHH", b"KIP1", 513, 1) + b"\0" * 2052,
                 struct.pack(">4sHH", b"KIP1", 1, 1) + b"\0" * 3,
                 struct.pack(">4sHH", b"KIP1", 1, 1) + b"\0" * 5,
                 b"\0" * (previews.MAX_OUTPUT_BYTES + 1)]
        for value in cases:
            with self.subTest(length=len(value)):
                with self.assertRaises(previews.PreviewUnavailable):
                    previews.decode_payload(value)

    def test_key_changes_with_device_generation_and_file_metadata(self):
        original = request()
        self.assertNotEqual(original.key, request(sequence="2").key)
        self.assertNotEqual(original.key, request(inode=2).key)
        modified = previews.PreviewRequest(
            original.device, original.parts,
            picker.Entry(original.entry.name, False, 121, 123456, 1))
        self.assertNotEqual(original.key, modified.key)


class DecoderProcesses(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="kiosk-preview-process-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "customer-photo"
        self.source.write_bytes(b"verified USB fixture")
        self.fd = os.open(self.source, os.O_RDONLY)
        self.addCleanup(os.close, self.fd)

    def decoder(self, code, timeout=1.0):
        script = self.root / "decoder.py"
        script.write_text(code)
        result = previews.SubprocessDecoder([sys.executable, str(script)],
                                             timeout=timeout, stop_timeout=0.1)
        self.addCleanup(result.cancel)
        return result

    def test_reads_borrowed_fd_and_does_not_close_it(self):
        decoder = self.decoder("""
import os, struct, sys
assert os.read(0, 100) == b'verified USB fixture'
assert sys.argv[1:] == ['--size', '512']
sys.stdout.buffer.write(struct.pack('>4sHH', b'KIP1', 1, 1) + b'\\x01\\x02\\x03\\xff')
""")
        result = decoder.decode(self.fd, threading.Event())
        self.assertEqual(result.rgba, b"\x01\x02\x03\xff")
        self.assertIsNone(decoder._process)
        self.assertEqual(os.fstat(self.fd).st_size, len(b"verified USB fixture"))

    def test_helper_failure_and_truncated_output_are_optional_errors(self):
        cases = ["raise SystemExit(1)",
                 "import sys; sys.stdout.buffer.write(b'KIP1')",
                 "import struct,sys; sys.stdout.buffer.write(struct.pack('>4sHH', b'KIP1', 1, 1)+b'x'*4); raise SystemExit(1)"]
        for code in cases:
            with self.subTest(code=code):
                decoder = self.decoder(code)
                with self.assertRaises(previews.PreviewUnavailable):
                    decoder.decode(self.fd, threading.Event())
                self.assertIsNone(decoder._process)

    def test_excess_output_is_killed_without_buffering_the_stream(self):
        decoder = self.decoder("""
import os,struct
os.write(1, struct.pack('>4sHH', b'KIP1', 1, 1))
while True:
    os.write(1, b'x' * 65536)
""")
        start = time.monotonic()
        with self.assertRaises(previews.PreviewUnavailable):
            decoder.decode(self.fd, threading.Event())
        self.assertLess(time.monotonic() - start, 1.0)
        self.assertIsNone(decoder._process)

    def test_timeout_kills_and_reaps_helper(self):
        decoder = self.decoder("import time; time.sleep(20)", timeout=0.1)
        start = time.monotonic()
        with self.assertRaisesRegex(previews.PreviewUnavailable, "timed out"):
            decoder.decode(self.fd, threading.Event())
        self.assertLess(time.monotonic() - start, 1.0)
        self.assertIsNone(decoder._process)

    def test_cancellation_stops_inflight_helper(self):
        decoder = self.decoder("import time; time.sleep(20)")
        cancel = threading.Event()
        timer = threading.Timer(0.08, cancel.set)
        timer.start()
        try:
            start = time.monotonic()
            with self.assertRaisesRegex(previews.PreviewUnavailable, "cancelled"):
                decoder.decode(self.fd, cancel)
            self.assertLess(time.monotonic() - start, 0.6)
            self.assertIsNone(decoder._process)
        finally:
            timer.join(timeout=1)

    def test_an_unreaped_helper_blocks_another_spawn(self):
        decoder = self.decoder("raise SystemExit(0)")
        stuck = mock.Mock()
        stuck.poll.return_value = None
        decoder._process = stuck
        with mock.patch.object(previews.subprocess, "Popen") as launch:
            with self.assertRaisesRegex(previews.PreviewUnavailable, "still stopping"):
                decoder.decode(self.fd, threading.Event())
            launch.assert_not_called()
        decoder._process = None


class FakeMounts:
    def __init__(self):
        self.calls = []
        self.removed_after_read = False

    @contextmanager
    def open_preview(self, device, parts, entry):
        self.calls.append((device, parts, entry))
        yield entry.inode
        if self.removed_after_read:
            raise picker.DeviceUnavailable("drive removed during image decode")


class FakeDecoder:
    def __init__(self):
        self.calls = []
        self.started = queue.Queue()
        self.gates = {}
        self.fail = set()
        self.cancelled = []

    def decode(self, fd, cancel):
        self.calls.append(fd)
        self.started.put((fd, cancel))
        gate = self.gates.get(fd)
        if gate is not None and not gate.wait(timeout=3):
            raise RuntimeError("test decoder gate timed out")
        if fd in self.fail:
            raise previews.PreviewUnavailable("unsupported fixture")
        return previews.DecodedImage(1, 1, bytes((fd % 256, 0, 0, 255)))

    def cancel(self, event=None):
        self.cancelled.append(event)


class Service(unittest.TestCase):
    def setUp(self):
        self.mounts = FakeMounts()
        self.decoder = FakeDecoder()
        self.idle = queue.Queue()
        self.results = []
        self.callback_threads = []
        self.service = None
        self.addCleanup(self.cleanup)

    def cleanup(self):
        if self.service is not None:
            self.service.close()
        for gate in self.decoder.gates.values():
            gate.set()
        if self.service is not None:
            self.service._thread.join(timeout=1)
            self.assertFalse(self.service._thread.is_alive())

    def start(self, **options):
        self.service = previews.PreviewService(
            self.mounts, ["unused"], lambda *args: self.idle.put(args),
            decoder=self.decoder, **options)
        return self.service.begin()

    def receive(self, request, image):
        self.callback_threads.append(threading.get_ident())
        self.results.append((request, image))

    def pump(self, count=1):
        for _ in range(count):
            callback, *args = self.idle.get(timeout=2)
            self.assertFalse(callback(*args))

    def wait_started(self, expected):
        fd, cancel = self.decoder.started.get(timeout=2)
        self.assertEqual(fd, expected)
        return cancel

    def test_selected_image_is_first_and_callbacks_use_main_loop(self):
        token = self.start()
        one, two, three = (request(str(number) + ".jpg", number) for number in (1, 2, 3))
        self.service.update(token, three, [one, two, three], self.receive)
        self.pump(3)
        self.assertEqual(self.decoder.calls, [3, 1, 2])
        self.assertEqual([item[0].entry.inode for item in self.results], [3, 1, 2])
        self.assertEqual(self.callback_threads, [threading.get_ident()] * 3)

    def test_new_selection_cancels_prefetch_and_replaces_old_viewport(self):
        self.decoder.gates[1] = threading.Event()
        token = self.start()
        one, two, three = (request(str(number) + ".jpg", number) for number in (1, 2, 3))
        self.service.update(token, None, [one, two], self.receive)
        cancel = self.wait_started(1)
        self.service.update(token, three, [three], self.receive)
        self.assertTrue(cancel.is_set())
        self.decoder.gates[1].set()
        self.pump()
        self.assertEqual(self.decoder.calls, [1, 3])
        self.assertEqual([item[0] for item in self.results], [three])

    def test_cache_hit_reuses_pixels_and_is_delivered_asynchronously(self):
        token = self.start()
        photo = request()
        self.service.update(token, photo, [photo], self.receive)
        self.pump()
        self.service.update(token, photo, [photo], self.receive)
        self.assertEqual(len(self.results), 1)
        self.pump()
        self.assertEqual(self.decoder.calls, [1])
        self.assertEqual(self.results[0][1], self.results[1][1])

    def test_cancelled_token_cannot_deliver_or_repopulate_cache(self):
        self.decoder.gates[1] = threading.Event()
        token = self.start()
        photo = request()
        self.service.update(token, photo, [photo], self.receive)
        cancel = self.wait_started(1)
        self.service.invalidate(token)
        self.assertTrue(cancel.is_set())
        self.decoder.gates[1].set()
        self.service.close()
        self.service._thread.join(timeout=1)
        self.assertEqual(self.service._cache_size, 0)
        self.assertFalse(self.service._cache)
        self.assertTrue(self.idle.empty())
        self.assertFalse(self.results)

    def test_pending_idle_result_is_discarded_after_dialog_close(self):
        token = self.start()
        photo = request()
        self.service.update(token, photo, [photo], self.receive)
        delivery = self.idle.get(timeout=2)
        self.service.invalidate(token)
        callback, *args = delivery
        self.assertFalse(callback(*args))
        self.assertFalse(self.results)
        self.assertFalse(self.service._cache)
        self.assertEqual(self.service._cache_size, 0)

    def test_old_viewport_callback_does_not_update_new_rows(self):
        token = self.start()
        one, two = request(inode=1), request("Other.jpg", 2)
        self.service.update(token, one, [one], self.receive)
        first = self.idle.get(timeout=2)
        self.service.update(token, two, [two], self.receive)
        callback, *args = first
        callback(*args)
        self.pump()
        self.assertEqual([item[0] for item in self.results], [two])

    def test_drive_replacement_and_new_dialog_do_not_reuse_prior_pixels(self):
        token = self.start()
        old = request(sequence="1")
        self.service.update(token, old, [old], self.receive)
        self.pump()
        self.service.invalidate(token)
        new_token = self.service.begin()
        replacement = request(sequence="2")
        self.service.update(new_token, replacement, [replacement], self.receive)
        self.pump()
        self.assertEqual(self.decoder.calls, [1, 1])
        self.assertNotIn(old.key, self.service._cache)
        self.assertIn(replacement.key, self.service._cache)
        self.service.invalidate(token)  # stale closing callback cannot cancel the new dialog
        self.assertIs(self.service._token, new_token)

    def test_mount_is_rechecked_after_decode_before_pixels_are_returned(self):
        self.mounts.removed_after_read = True
        token = self.start()
        photo = request()
        self.service.update(token, photo, [photo], self.receive)
        self.pump()
        self.assertEqual(self.results, [(photo, None)])
        self.assertFalse(self.service._cache)

    def test_unsupported_image_is_negative_cached_and_other_files_continue(self):
        self.decoder.fail.add(1)
        token = self.start()
        bad, good = request(inode=1), request("Good.jpg", 2)
        self.service.update(token, bad, [bad, good], self.receive)
        self.pump(2)
        self.assertIsNone(self.results[0][1])
        self.assertIsNotNone(self.results[1][1])
        self.service.update(token, bad, [bad], self.receive)
        self.pump()
        self.assertEqual(self.decoder.calls, [1, 2])

    def test_cache_respects_byte_and_item_bounds(self):
        token = self.start(cache_bytes=8, cache_items=2)
        photos = [request(str(number) + ".jpg", number) for number in range(1, 5)]
        self.service.update(token, None, photos, self.receive)
        self.pump(4)
        self.assertEqual(len(self.service._cache), 2)
        self.assertEqual(self.service._cache_size, 8)
        self.assertNotIn(photos[0].key, self.service._cache)
        self.service.update(token, photos[0], [photos[0]], self.receive)
        self.pump()
        self.assertEqual(self.decoder.calls, [1, 2, 3, 4, 1])

    def test_selected_image_is_retained_when_other_rows_evict(self):
        token = self.start(cache_bytes=8, cache_items=2)
        photos = [request(str(number) + ".jpg", number) for number in range(1, 5)]
        self.service.update(token, photos[0], photos, self.receive)
        self.pump(4)
        self.assertIn(photos[0].key, self.service._cache)
        self.assertIn(photos[-1].key, self.service._cache)
        self.assertEqual(self.service._cache_size, 8)

    def test_queued_idle_callbacks_do_not_retain_evicted_pixel_buffers(self):
        token = self.start(cache_bytes=4, cache_items=1)
        photos = [request(str(number) + ".jpg", number) for number in range(1, 5)]
        self.service.update(token, None, photos, self.receive)
        deliveries = [self.idle.get(timeout=2) for _ in range(4)]
        self.assertEqual(len(self.service._cache), 1)
        self.assertEqual(self.service._cache_size, 4)
        for callback, *arguments in deliveries:
            self.assertFalse(any(isinstance(argument, (bytes, bytearray, previews.DecodedImage))
                                 for argument in arguments))
            callback(*arguments)
        self.assertEqual([result[0] for result in self.results], [photos[-1]])

    def test_pending_queue_is_bounded_even_for_large_input(self):
        self.decoder.gates[1] = threading.Event()
        token = self.start()
        photos = [request(str(number) + ".jpg", number) for number in range(1, 1001)]
        self.service.update(token, photos[0], photos, self.receive)
        self.wait_started(1)
        self.assertLessEqual(len(self.service._wanted), previews.MAX_PENDING)
        self.assertLessEqual(len(self.service._pending), previews.MAX_PENDING - 1)
        self.service.invalidate(token)


if __name__ == "__main__":
    unittest.main()
