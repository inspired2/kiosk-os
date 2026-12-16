"""Exercise portal requests and USB navigation without a display or real mounts.

Filesystem authorization is tested separately in test_usb_picker_paths.py.
These tests cover the actual portal adapter's cancellation and selection flow;
they do not claim to emulate Chromium, GTK, D-Bus, or a physical kiosk screen.
"""

import importlib.util
from pathlib import Path
import queue
import sys
import threading
import unittest
from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
SPEC = importlib.util.spec_from_file_location(
    "kiosk_usb_picker_portal_tested", ROOT / "scripts/kiosk-usb-picker-portal.py")
portal = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = portal
SPEC.loader.exec_module(portal)

from kiosk_usb_picker import Device, DeviceUnavailable, Entry, InvalidSelection
from kiosk_usb_previews import DecodedImage, PreviewRequest


def drive(sequence="9", mount_id=83):
    return Device(mount_id, 44, 8, 17, Path("/run/media/kiosk/USB-8-17"),
                  "vfat", "/dev/sdb1", sequence)


PHOTO = Entry("Семья в отпуске.JPG", False, 12000, 1, 21)
OTHER = Entry("документ.txt", False, 400, 2, 22)
FOLDER = Entry("Фотографии", True, 0, 3, 23)
IMAGE_FILTER = ("Фотографии", [(0, "*.[jJ][pP][gG]"), (1, "image/png")])


class OptionsAndFilters(unittest.TestCase):
    def test_multiple_and_current_filter(self):
        value = portal.Options.parse({"multiple": True, "filters": [IMAGE_FILTER],
                                      "current_filter": IMAGE_FILTER})
        self.assertTrue(value.multiple)
        self.assertFalse(value.directory)
        self.assertEqual(value.filters[0].serialized(), IMAGE_FILTER)

    def test_current_filter_without_list_is_supported(self):
        value = portal.Options.parse({"current_filter": IMAGE_FILTER})
        self.assertEqual(value.filters[0].name, "Фотографии")

    def test_unknown_current_filter_fails(self):
        with self.assertRaises(portal.InvalidOptions):
            portal.Options.parse({"filters": [IMAGE_FILTER],
                                  "current_filter": ("Text", [(0, "*.txt")])})

    def test_invalid_options_are_rejected(self):
        cases = [None, [], {"multiple": 1}, {"directory": "false"},
                 {"filters": "*"}, {"filters": [("Images", [])]},
                 {"filters": [("Images", [(2, "*")])]},
                 {"filters": [("Images", [(True, "*")])]},
                 {"filters": [("Images", [(1, "invalid mime")])]},
                 {"filters": [IMAGE_FILTER] * (portal.MAX_FILTERS + 1)},
                 {"choices": [("field", "Field", [], "false")]}]
        for value in cases:
            with self.subTest(value=value), self.assertRaises(portal.InvalidOptions):
                portal.Options.parse(value)

    def test_application_path_suggestions_do_not_create_locations(self):
        options = portal.Options.parse({"current_folder": b"/etc\0",
                                       "current_file": b"/home/kiosk/private\0",
                                       "accept_label": "Open root"})
        state = portal.BrowserState(options)
        self.assertIsNone(state.device)
        self.assertEqual(state.parts, ())
        self.assertEqual(state.devices, [])
        self.assertEqual(state.entries, [])

    def test_unicode_glob_mime_and_folders(self):
        file_filter = portal.FileFilter.parse(IMAGE_FILTER)
        self.assertTrue(file_filter.matches(PHOTO, portal.filename_mime))
        self.assertTrue(file_filter.matches(FOLDER, portal.filename_mime))
        self.assertFalse(file_filter.matches(OTHER, portal.filename_mime))
        png = Entry("русский файл.png", False, 1, 1, 24)
        self.assertTrue(file_filter.matches(png, portal.filename_mime))

    def test_mime_family_filter(self):
        file_filter = portal.FileFilter.parse(("Images", [(1, "image/*")]))
        self.assertTrue(file_filter.matches(PHOTO, portal.filename_mime))
        self.assertFalse(file_filter.matches(OTHER, portal.filename_mime))

    def test_display_preserves_cyrillic_without_interpreting_controls(self):
        self.assertEqual(portal.visible_text(PHOTO.name), PHOTO.name)
        self.assertEqual(portal.visible_text("<b>фото</b>\n\u202e"), "<b>фото</b>\ufffd\ufffd")

    def test_locale_precedence(self):
        self.assertEqual(portal.language({"LANG": "ru_RU.UTF-8"}), "ru")
        self.assertEqual(portal.language({"LC_ALL": "en_US.UTF-8", "LANG": "ru_RU.UTF-8"}), "en")
        self.assertEqual(portal.language({"LC_MESSAGES": "ru_RU.UTF-8", "LANG": "en_US.UTF-8"}), "ru")
        self.assertEqual(portal.language({}), "en")


class Navigation(unittest.TestCase):
    def state(self, multiple=True, filters=()):
        state = portal.BrowserState(portal.Options(multiple=multiple, filters=filters))
        state.show_directory(drive(), ("Фото",), [FOLDER, PHOTO, OTHER])
        return state

    def test_up_returns_virtual_devices_at_drive_root(self):
        state = self.state()
        self.assertEqual(state.up(), (drive(), ()))
        state.show_directory(drive(), (), [PHOTO])
        self.assertEqual(state.up(), (None, ()))
        state.show_devices([drive()])
        self.assertEqual(state.up(), (None, ()))
        self.assertEqual(state.entries, [])

    def test_selected_paths_are_relative_components(self):
        state = self.state()
        self.assertEqual(state.paths_for_selection([PHOTO, OTHER]),
                         [("Фото", PHOTO.name), ("Фото", OTHER.name)])

    def test_single_file_mode_rejects_multiple(self):
        with self.assertRaises(InvalidSelection):
            self.state(multiple=False).paths_for_selection([PHOTO, OTHER])

    def test_folder_stale_hidden_and_duplicate_selections_fail(self):
        state = self.state(filters=(portal.FileFilter.parse(IMAGE_FILTER),))
        stale = Entry("private.txt", False, 0, 0, 9)
        for selected in ([], [FOLDER], [stale], [OTHER], [PHOTO, PHOTO]):
            with self.subTest(selected=selected), self.assertRaises(InvalidSelection):
                state.paths_for_selection(selected)

    def test_root_cannot_produce_a_selection(self):
        state = self.state()
        state.show_devices([drive()])
        with self.assertRaises(InvalidSelection):
            state.paths_for_selection([PHOTO])


class Requests(unittest.TestCase):
    def test_cancel_is_exactly_once_and_has_no_uris(self):
        replies = []
        request = portal.PendingRequest("/request/1", lambda *reply: replies.append(reply))
        self.assertTrue(request.finish(1, {"uris": ["file:///private"]}))
        self.assertFalse(request.finish(0, {"uris": ["file:///private"]}))
        self.assertEqual(replies, [(1, {})])

    def test_success_then_close_cannot_replace_result(self):
        replies = []
        request = portal.PendingRequest("/request/1", lambda *reply: replies.append(reply))
        results = {"uris": ["file:///run/media/kiosk/USB-8-17/photo.jpg"], "writable": False}
        request.finish(0, results)
        request.finish(1)
        self.assertEqual(replies, [(0, results)])

    def test_gate_refuses_concurrent_then_accepts_next_request(self):
        gate = portal.RequestGate()
        replies = []
        first, options = gate.begin("OpenFile", "/request/1", {}, lambda *r: replies.append(r))
        self.assertIsNone(gate.begin("OpenFile", "/request/2", {}, lambda *r: replies.append(r)))
        self.assertIs(gate.active, first)
        first.finish(1)
        self.assertIsNone(gate.active)
        self.assertIsNotNone(gate.begin("OpenFile", "/request/3", {}, lambda *r: replies.append(r)))
        self.assertEqual(replies, [(2, {}), (1, {})])

    def test_save_and_directory_uploads_do_not_open_windows(self):
        gate = portal.RequestGate()
        for method, options, response in (("SaveFile", {}, 1), ("SaveFiles", {}, 1),
                                          ("OpenFile", {"directory": True}, 2)):
            replies = []
            self.assertIsNone(gate.begin(method, "/request/1", options,
                                         lambda *reply: replies.append(reply)))
            self.assertEqual(replies, [(response, {})])
            self.assertIsNone(gate.active)

    def test_bad_options_complete_without_leaving_active_request(self):
        replies = []
        gate = portal.RequestGate()
        self.assertIsNone(gate.begin("OpenFile", "/request/1", {"multiple": "yes"},
                                     lambda *reply: replies.append(reply)))
        self.assertIsNone(gate.active)
        self.assertEqual(replies, [(2, {})])

    def test_backend_wire_signatures(self):
        interface = ET.fromstring(portal.INTROSPECTION_XML).find("interface")
        self.assertEqual(interface.attrib["name"], portal.FILE_CHOOSER)
        for method in interface.findall("method"):
            signature = [(arg.attrib["type"], arg.attrib["direction"])
                         for arg in method.findall("arg")]
            self.assertEqual(signature, [("o", "in"), ("s", "in"), ("s", "in"),
                                          ("s", "in"), ("a{sv}", "in"),
                                          ("u", "out"), ("a{sv}", "out")])


class ImmediateWorker:
    busy = False

    def submit(self, operation, done):
        try:
            result, error = operation(), None
        except Exception as caught:
            result, error = None, caught
        done(result, error)
        return True


class SelectionAndHotplug(unittest.TestCase):
    def window(self):
        window = portal.PickerWindow.__new__(portal.PickerWindow)
        window.closed = window.loading = False
        window.generation = 0
        window.pending_load = None
        window.state = portal.BrowserState(portal.Options(multiple=True))
        window.state.show_directory(drive(), ("Фото",), [PHOTO, OTHER])
        window.worker = ImmediateWorker()
        window.mounts = Mock()
        window.status = Mock()
        window.words = portal.TEXT["ru"]
        window._selected = lambda: [PHOTO, OTHER]
        window._mime = portal.filename_mime
        window._set_loading = Mock()
        window._render = Mock()
        window._error = Mock()
        window.replies = []
        window.request = portal.PendingRequest("/request/1", lambda *r: window.replies.append(r))
        return window

    def test_open_revalidates_with_filesystem_and_returns_readonly_uris(self):
        window = self.window()
        uris = ["file:///run/media/kiosk/USB-8-17/one.jpg",
                "file:///run/media/kiosk/USB-8-17/two.jpg"]
        window.mounts.select.return_value = uris
        window._open()
        window.mounts.select.assert_called_once_with(drive(), [("Фото", PHOTO.name), ("Фото", OTHER.name)])
        self.assertEqual(window.replies, [(0, {"uris": uris, "writable": False})])

    def test_removed_drive_during_accept_returns_no_uris(self):
        window = self.window()
        window.mounts.select.side_effect = DeviceUnavailable("Unplugged")
        window._open()
        self.assertEqual(window.replies, [])
        window._error.assert_called_once()

    def test_replug_at_same_path_invalidates_selection(self):
        window = self.window()
        replacement = drive(sequence="10")
        window.mounts.devices.return_value = [replacement]
        self.assertTrue(window._poll())
        self.assertIsNone(window.state.device)
        self.assertEqual(window.state.entries, [])
        self.assertEqual(window.state.parts, ())
        self.assertEqual(window.state.devices, [replacement])
        self.assertEqual(window.generation, 1)
        self.assertEqual(window.replies, [])

    def test_cancelled_window_ignores_pending_selection_result(self):
        window = self.window()
        pending = []
        window.worker = Mock(busy=False)
        window.worker.submit.side_effect = lambda operation, done: pending.append((operation, done)) or True
        window._open()
        self.assertEqual(len(pending), 1)
        window.closed = True
        window.request.finish(1)
        pending[0][1](["file:///private"], None)
        self.assertEqual(window.replies, [(1, {})])


class WorkerTests(unittest.TestCase):
    def test_one_io_job_and_main_loop_delivery(self):
        deliveries = queue.Queue()
        worker = portal.Worker(lambda *args: deliveries.put(args))
        release = threading.Event()
        self.addCleanup(release.set)
        replies = []

        def operation():
            release.wait(5)
            return "loaded"

        self.assertTrue(worker.submit(operation, lambda *r: replies.append(r)))
        self.assertFalse(worker.submit(lambda: "second", lambda *r: replies.append(r)))
        self.assertTrue(worker.busy)
        release.set()
        callback, *args = deliveries.get(timeout=5)
        self.assertEqual(replies, [])
        callback(*args)
        self.assertEqual(replies, [("loaded", None)])
        self.assertFalse(worker.busy)


class PreviewUI(unittest.TestCase):
    def window(self):
        window = portal.PickerWindow.__new__(portal.PickerWindow)
        window.closed = window.loading = False
        window.preview_idle = 0
        window.preview_token = object()
        window.preview_selected_key = None
        window.preview_signature = None
        window.preview_rows = {}
        window.thumbnail_rows = set()
        window.previews = Mock()
        window.preview_image = Mock()
        window.preview_name = Mock()
        window.preview_status = Mock()
        window.words = portal.TEXT["ru"]
        window.state = portal.BrowserState(portal.Options(multiple=True))
        window.state.show_directory(drive(), ("Фото",), [FOLDER, PHOTO, OTHER])
        window.rows = [["folder", FOLDER.name, "", "", FOLDER, None],
                       ["text-x-generic", PHOTO.name, "", "", PHOTO, None],
                       ["text-x-generic", OTHER.name, "", "", OTHER, None]]
        window.tree = Mock()
        window.tree.get_cursor.return_value = (1, None)
        window.tree.get_visible_range.return_value = (
            Mock(get_indices=lambda: (0,)), Mock(get_indices=lambda: (2,)))
        window._selected = lambda: [PHOTO]
        return window

    def test_multi_selection_previews_focused_selected_file(self):
        self.assertEqual(portal.preview_selection([PHOTO, OTHER], OTHER), OTHER)
        self.assertEqual(portal.preview_selection([PHOTO], OTHER), PHOTO)
        self.assertEqual(portal.preview_selection([FOLDER, PHOTO], FOLDER), PHOTO)
        self.assertIsNone(portal.preview_selection([FOLDER], OTHER))

    def test_viewport_and_selected_file_use_verified_relative_requests(self):
        window = self.window()
        window._update_previews()
        token, selected, visible, callback = window.previews.update.call_args.args
        self.assertIs(token, window.preview_token)
        self.assertEqual(selected, PreviewRequest(drive(), ("Фото", PHOTO.name), PHOTO))
        self.assertEqual([item.entry for item in visible], [PHOTO, OTHER])
        self.assertNotIn(FOLDER, [item.entry for item in visible])
        self.assertEqual(window.preview_rows[selected.key], 1)
        window.preview_name.set_text.assert_called_with(PHOTO.name)
        window.preview_status.set_text.assert_called_with(portal.TEXT["ru"]["preview_loading"])

    def test_large_folders_only_queue_visible_rows_and_release_offscreen_pixels(self):
        window = self.window()
        entries = [Entry(f"photo-{number}.jpg", False, 10, 0, number) for number in range(500)]
        window.rows = [["text-x-generic", entry.name, "", "", entry, None] for entry in entries]
        window.rows[0][5] = "old-thumbnail"
        window.thumbnail_rows = {0}
        window.tree.get_cursor.return_value = (None, None)
        window.tree.get_visible_range.return_value = (
            Mock(get_indices=lambda: (100,)), Mock(get_indices=lambda: (107,)))
        window._selected = lambda: []
        window._update_previews()
        visible = window.previews.update.call_args.args[2]
        self.assertEqual([item.entry for item in visible], entries[98:110])
        self.assertIsNone(window.rows[0][5])
        self.assertEqual(window.thumbnail_rows, set())
        self.assertLessEqual(len(visible), portal.MAX_VISIBLE_PREVIEWS)

    def test_unchanged_allocation_does_not_repeat_cached_preview_delivery(self):
        window = self.window()
        window._update_previews()
        window._update_previews()
        window.previews.update.assert_called_once()
        window._selected = lambda: [OTHER]
        window.tree.get_cursor.return_value = (2, None)
        window._update_previews()
        self.assertEqual(window.previews.update.call_count, 2)

    def test_late_old_selection_can_fill_row_but_not_replace_current_large_preview(self):
        window = self.window()
        photo = PreviewRequest(drive(), ("Фото", PHOTO.name), PHOTO)
        other = PreviewRequest(drive(), ("Фото", OTHER.name), OTHER)
        window.preview_rows = {photo.key: 1, other.key: 2}
        window.preview_selected_key = other.key
        image = DecodedImage(1, 1, b"\x00\x00\x00\xff")
        pixbuf = object()
        with patch.object(portal, "preview_pixbuf", return_value=pixbuf), \
             patch.object(portal, "fit_preview", return_value="thumbnail"):
            window._preview_ready(window.preview_token, photo, image)
        self.assertEqual(window.rows[1][5], "thumbnail")
        self.assertEqual(window.thumbnail_rows, {1})
        window.preview_image.set_from_pixbuf.assert_not_called()

    def test_closed_or_invalidated_dialog_cannot_receive_old_photo(self):
        window = self.window()
        request = PreviewRequest(drive(), ("Фото", PHOTO.name), PHOTO)
        window.preview_selected_key = request.key
        window._preview_ready(object(), request, None)
        window.closed = True
        window._preview_ready(window.preview_token, request, None)
        window.preview_image.clear.assert_not_called()
        window.preview_status.set_text.assert_not_called()

    def test_unsupported_image_leaves_file_selection_available(self):
        window = self.window()
        request = PreviewRequest(drive(), ("Фото", OTHER.name), OTHER)
        window.preview_selected_key = request.key
        window._preview_ready(window.preview_token, request, None)
        window.preview_image.clear.assert_called_once()
        window.preview_status.set_text.assert_called_with(portal.TEXT["ru"]["preview_unavailable"])
        self.assertEqual(window.state.paths_for_selection([OTHER]), [("Фото", OTHER.name)])

    def test_navigation_or_drive_change_invalidates_pixels_before_new_listing(self):
        window = self.window()
        old_token = window.preview_token
        window.rows[1][5] = "old-thumbnail"
        window.thumbnail_rows = {1}
        window._reset_previews()
        window.previews.invalidate.assert_called_once_with(old_token)
        window.previews.begin.assert_called_once()
        self.assertIsNone(window.rows[1][5])
        self.assertEqual(window.thumbnail_rows, set())
        self.assertEqual(window.preview_rows, {})
        window.preview_image.clear.assert_called_once()
        window.preview_name.set_text.assert_called_with("")

    def test_close_clears_previews_without_starting_another_generation(self):
        window = self.window()
        old_token = window.preview_token
        window.closed = True
        window._reset_previews(restart=False)
        window.previews.invalidate.assert_called_once_with(old_token)
        window.previews.begin.assert_not_called()
        self.assertIsNone(window.preview_token)


if __name__ == "__main__":
    unittest.main()
