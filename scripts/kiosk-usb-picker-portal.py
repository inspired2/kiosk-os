#!/usr/bin/env python3
"""A FileChooser portal backend with a deliberately small, USB-only UI.

This process runs on the browser session's private D-Bus bus. It never creates a
GtkFileChooserDialog, accepts typed locations, or uses application-supplied path
suggestions. The filesystem module checks each drive and each selected file.
GTK/GIO imports are deferred so request and navigation tests need no display.
"""

from __future__ import annotations

from dataclasses import dataclass
import fnmatch
import locale
import mimetypes
import os
import queue
import signal
import sys
import threading
import unicodedata
from typing import Callable

from kiosk_usb_picker import (
    Device, DeviceUnavailable, DirectoryTooLarge, Entry, InvalidSelection,
    USBMounts,
)
from kiosk_usb_previews import DecodedImage, PreviewRequest, PreviewService


BUS_NAME = "org.freedesktop.impl.portal.desktop.kiosk"
OBJECT_PATH = "/org/freedesktop/portal/desktop"
FILE_CHOOSER = "org.freedesktop.impl.portal.FileChooser"
REQUEST = "org.freedesktop.impl.portal.Request"
MAX_FILTERS = 64
MAX_TERMS = 256
MAX_TEXT = 1024
MAX_SELECTED = 10000
THUMBNAIL_EDGE = 96
PREVIEW_EDGE = 360
MAX_VISIBLE_PREVIEWS = 48

# The backend interface in xdg-desktop-portal 1.18.4 has no version property.
# Its frontend exposes the version checked by Chromium.
INTROSPECTION_XML = """<node>
  <interface name="org.freedesktop.impl.portal.FileChooser">
    <method name="OpenFile">
      <arg type="o" direction="in"/><arg type="s" direction="in"/>
      <arg type="s" direction="in"/><arg type="s" direction="in"/>
      <arg type="a{sv}" direction="in"/>
      <arg type="u" direction="out"/><arg type="a{sv}" direction="out"/>
    </method>
    <method name="SaveFile">
      <arg type="o" direction="in"/><arg type="s" direction="in"/>
      <arg type="s" direction="in"/><arg type="s" direction="in"/>
      <arg type="a{sv}" direction="in"/>
      <arg type="u" direction="out"/><arg type="a{sv}" direction="out"/>
    </method>
    <method name="SaveFiles">
      <arg type="o" direction="in"/><arg type="s" direction="in"/>
      <arg type="s" direction="in"/><arg type="s" direction="in"/>
      <arg type="a{sv}" direction="in"/>
      <arg type="u" direction="out"/><arg type="a{sv}" direction="out"/>
    </method>
  </interface>
</node>"""
REQUEST_XML = """<node>
  <interface name="org.freedesktop.impl.portal.Request">
    <method name="Close"/>
  </interface>
</node>"""


class InvalidOptions(ValueError):
    """An unsupported or malformed request must not open another chooser."""


def visible_text(text: str) -> str:
    """Keep Unicode names, but do not interpret controls as UI instructions."""
    return "".join("\ufffd" if unicodedata.category(char) in ("Cc", "Cf", "Cs")
                   else char for char in text)


def _text(value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > MAX_TEXT:
        raise InvalidOptions("Invalid filter text")
    return value


@dataclass(frozen=True)
class FileFilter:
    name: str
    terms: tuple[tuple[int, str], ...]

    @classmethod
    def parse(cls, raw: object) -> "FileFilter":
        if not isinstance(raw, (tuple, list)) or len(raw) != 2:
            raise InvalidOptions("Invalid file filter")
        name, terms = raw
        name = _text(name)
        if (not isinstance(terms, (tuple, list))
                or not 1 <= len(terms) <= MAX_TERMS):
            raise InvalidOptions("Invalid filter terms")
        parsed = []
        for term in terms:
            if not isinstance(term, (tuple, list)) or len(term) != 2:
                raise InvalidOptions("Invalid filter term")
            kind, pattern = term
            if type(kind) is not int or kind not in (0, 1):
                raise InvalidOptions("Unknown filter kind")
            pattern = _text(pattern)
            if kind == 1 and ("/" not in pattern or any(c.isspace() for c in pattern)):
                raise InvalidOptions("Invalid MIME type")
            parsed.append((kind, pattern))
        return cls(name, tuple(parsed))

    def serialized(self) -> tuple[str, list[tuple[int, str]]]:
        return self.name, list(self.terms)

    def matches(self, entry: Entry, mime_for_name: Callable[[str], str]) -> bool:
        if entry.is_directory:
            return True
        mime = None
        for kind, pattern in self.terms:
            if kind == 0 and fnmatch.fnmatchcase(entry.name, pattern):
                return True
            if kind == 1:
                if mime is None:
                    mime = mime_for_name(entry.name)
                if (mime == pattern or pattern == "*/*"
                        or (pattern.endswith("/*")
                            and mime.startswith(pattern[:-1]))):
                    return True
        return False


@dataclass(frozen=True)
class Options:
    multiple: bool = False
    directory: bool = False
    filters: tuple[FileFilter, ...] = ()
    filter_index: int = 0

    @classmethod
    def parse(cls, values: object) -> "Options":
        if not isinstance(values, dict):
            raise InvalidOptions("Invalid options")
        multiple = values.get("multiple", False)
        directory = values.get("directory", False)
        if type(multiple) is not bool or type(directory) is not bool:
            raise InvalidOptions("Invalid selection mode")
        raw_filters = values.get("filters", ())
        if not isinstance(raw_filters, (tuple, list)) or len(raw_filters) > MAX_FILTERS:
            raise InvalidOptions("Too many filters")
        filters = tuple(FileFilter.parse(item) for item in raw_filters)
        index = 0
        if "current_filter" in values:
            selected = FileFilter.parse(values["current_filter"])
            if not filters:
                filters = (selected,)
            elif selected not in filters:
                raise InvalidOptions("Current filter is not in the filter list")
            index = filters.index(selected)
        # Chromium does not send extra application-specific choice widgets.
        # Refuse unsupported choices instead of silently choosing for a user.
        if values.get("choices"):
            raise InvalidOptions("Extra choice widgets are unsupported")
        # current_folder/current_file and accept_label/title are intentionally
        # not used: a request cannot add another location or rename our controls.
        return cls(multiple, directory, filters, index)


def filename_mime(name: str) -> str:
    return mimetypes.guess_type(name, strict=False)[0] or "application/octet-stream"


class BrowserState:
    """Navigation consists only of a verified drive plus relative components."""

    def __init__(self, options: Options):
        self.options = options
        self.device: Device | None = None
        self.parts: tuple[str, ...] = ()
        self.devices: list[Device] = []
        self.entries: list[Entry] = []
        self.filter_index = options.filter_index

    def show_devices(self, devices: list[Device]) -> None:
        self.device = None
        self.parts = ()
        self.entries = []
        self.devices = list(devices)

    def show_directory(self, device: Device, parts: tuple[str, ...],
                       entries: list[Entry]) -> None:
        self.device = device
        self.parts = parts
        self.entries = list(entries)

    def up(self) -> tuple[Device | None, tuple[str, ...]]:
        if self.device is None or not self.parts:
            return None, ()
        return self.device, self.parts[:-1]

    @property
    def file_filter(self) -> FileFilter | None:
        if self.options.filters:
            return self.options.filters[self.filter_index]
        return None

    def visible_entries(self, mime_for_name=filename_mime) -> list[Entry]:
        selected = self.file_filter
        return [entry for entry in self.entries
                if selected is None or selected.matches(entry, mime_for_name)]

    def paths_for_selection(self, selected: list[Entry], mime_for_name=filename_mime
                            ) -> list[tuple[str, ...]]:
        if self.device is None or not selected:
            raise InvalidSelection("Choose files from a USB drive")
        if len(selected) > MAX_SELECTED or (not self.options.multiple and len(selected) != 1):
            raise InvalidSelection("Invalid number of files")
        visible = {entry.name: entry for entry in self.visible_entries(mime_for_name)}
        names = set()
        for entry in selected:
            if visible.get(entry.name) != entry or entry.is_directory or entry.name in names:
                raise InvalidSelection("Choose visible regular files")
            names.add(entry.name)
        return [self.parts + (entry.name,) for entry in selected]


class PendingRequest:
    """Complete a portal interaction at most once, including Close races."""

    def __init__(self, handle: str, complete: Callable[[int, dict], None]):
        self.handle = handle
        self.complete = complete
        self.finished = False

    def finish(self, response: int, results: dict | None = None) -> bool:
        if self.finished:
            return False
        self.finished = True
        self.complete(response, results if response == 0 and results is not None else {})
        return True


class RequestGate:
    """Only one chooser can cover the browser at a time."""

    def __init__(self):
        self.active: PendingRequest | None = None

    def begin(self, method: str, handle: str, values: object,
              complete: Callable[[int, dict], None]) -> tuple[PendingRequest, Options] | None:
        if method != "OpenFile":
            complete(1, {})
            return None
        try:
            options = Options.parse(values)
            # A directory URI allows the browser to recurse independently,
            # including into links that this picker would never expose.
            if options.directory:
                raise InvalidOptions("Folder uploads are unsupported")
        except InvalidOptions:
            complete(2, {})
            return None
        if self.active is not None:
            complete(2, {})
            return None

        def finish(response: int, results: dict) -> None:
            self.active = None
            complete(response, results)

        request = PendingRequest(handle, finish)
        self.active = request
        return request, options


TEXT = {
    "en": {
        "title": "Choose files from a USB drive", "devices": "USB drives",
        "up": "Up", "refresh": "Refresh", "cancel": "Cancel", "open": "Open",
        "name": "Name", "size": "Size", "type": "Type", "folder": "Folder",
        "drive": "USB drive", "file": "File", "loading": "Loading…",
        "empty_devices": "Connect a USB drive to choose files.",
        "empty_folder": "There are no matching files in this folder.",
        "choose": "Select files to upload. Double-click a folder to open it.",
        "selected": "Selected: {count}", "filter": "File type:",
        "removed": "The USB drive was removed. Reconnect it to continue.",
        "failed": "Unable to read this folder. Try refreshing or reconnecting the USB drive.",
        "too_large": "This folder contains too many files. Use a smaller folder.",
        "invalid": "The selected files are no longer available. Select them again.",
        "preview": "Preview", "preview_choose": "Select a photo to preview it.",
        "preview_loading": "Loading preview…",
        "preview_unavailable": "Preview unavailable. You can still select this file.",
    },
    "ru": {
        "title": "Выберите файлы с USB-накопителя", "devices": "USB-накопители",
        "up": "Назад", "refresh": "Обновить", "cancel": "Отмена", "open": "Открыть",
        "name": "Имя", "size": "Размер", "type": "Тип", "folder": "Папка",
        "drive": "USB-накопитель", "file": "Файл", "loading": "Загрузка…",
        "empty_devices": "Подключите USB-накопитель, чтобы выбрать файлы.",
        "empty_folder": "В этой папке нет файлов подходящего типа.",
        "choose": "Выберите файлы для загрузки. Чтобы открыть папку, нажмите на неё дважды.",
        "selected": "Выбрано: {count}", "filter": "Тип файлов:",
        "removed": "USB-накопитель отключён. Подключите его снова.",
        "failed": "Не удалось прочитать папку. Нажмите «Обновить» или подключите накопитель снова.",
        "too_large": "В папке слишком много файлов. Выберите папку меньшего размера.",
        "invalid": "Выбранные файлы больше недоступны. Выберите их снова.",
        "preview": "Предпросмотр", "preview_choose": "Выберите фотографию для просмотра.",
        "preview_loading": "Загрузка предпросмотра…",
        "preview_unavailable": "Предпросмотр недоступен. Файл всё равно можно выбрать.",
    },
}


def language(environment: dict[str, str]) -> str:
    value = (environment.get("LC_ALL") or environment.get("LC_MESSAGES")
             or environment.get("LANG") or "en")
    return "ru" if value.lower().split(".", 1)[0].split("_", 1)[0] == "ru" else "en"


def human_size(value: int) -> str:
    amount = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if amount < 1024 or unit == "TiB":
            return f"{amount:.0f} {unit}" if unit == "B" else f"{amount:.1f} {unit}"
        amount /= 1024
    return ""


def preview_selection(selected, cursor=None):
    """Use the focused selected photo when selecting a range of files."""
    if isinstance(cursor, Entry) and not cursor.is_directory and cursor in selected:
        return cursor
    return next((entry for entry in selected
                 if isinstance(entry, Entry) and not entry.is_directory), None)


def preview_pixbuf(image: DecodedImage):
    """The GUI consumes bounded RGBA pixels, never the USB's image codec data."""
    return GdkPixbuf.Pixbuf.new_from_bytes(
        GLib.Bytes.new(image.rgba), GdkPixbuf.Colorspace.RGB, True, 8,
        image.width, image.height, image.width * 4)


def fit_preview(pixbuf, edge):
    width, height = pixbuf.get_width(), pixbuf.get_height()
    scale = min(1.0, edge / max(width, height))
    if scale == 1:
        return pixbuf
    return pixbuf.scale_simple(max(1, round(width * scale)), max(1, round(height * scale)),
                              GdkPixbuf.InterpType.BILINEAR)


class Worker:
    """One bounded daemon worker keeps USB I/O off the GUI/D-Bus loop.

    It is shared across requests: repeatedly cancelling a stalled drive cannot
    accumulate worker threads. Interpreter shutdown does not join this worker.
    """

    def __init__(self, idle_add):
        self.idle_add = idle_add
        self.jobs = queue.Queue(maxsize=1)
        self.busy = False
        threading.Thread(target=self._run, name="usb-picker-io", daemon=True).start()

    def submit(self, operation, done) -> bool:
        if self.busy:
            return False
        self.busy = True
        self.jobs.put_nowait((operation, done))
        return True

    def _run(self):
        while True:
            operation, done = self.jobs.get()
            try:
                result, error = operation(), None
            except Exception as caught:
                result, error = None, caught
            self.idle_add(self._deliver, done, result, error)

    def _deliver(self, done, result, error):
        self.busy = False
        done(result, error)
        return False


class PickerWindow:
    def __init__(self, request: PendingRequest, options: Options, mounts: USBMounts,
                 worker: Worker, previews: PreviewService):
        self.request = request
        self.mounts = mounts
        self.worker = worker
        self.previews = previews
        self.preview_token = self.previews.begin()
        self.preview_idle = 0
        self.preview_selected_key = None
        self.preview_signature = None
        self.preview_rows = {}
        self.thumbnail_rows = set()
        self.state = BrowserState(options)
        self.words = TEXT[language(dict(os.environ))]
        self.closed = False
        self.loading = False
        self.generation = 0
        self.pending_load = None
        self.timer = 0

        self.window = Gtk.Window(title=self.words["title"])
        self.window.set_default_size(1000, 700)
        self.window.set_modal(True)
        self.window.set_skip_taskbar_hint(True)
        self.window.connect("delete-event", self._cancel)
        self.window.connect("key-press-event", self._key)
        self.window.connect("destroy", self._destroyed)

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        outer.set_border_width(18)
        self.window.add(outer)
        navigation = Gtk.Box(spacing=10)
        outer.pack_start(navigation, False, False, 0)
        self.up_button = Gtk.Button(label=self.words["up"])
        self.up_button.connect("clicked", self._up)
        navigation.pack_start(self.up_button, False, False, 0)
        self.refresh_button = Gtk.Button(label=self.words["refresh"])
        self.refresh_button.connect("clicked", self._refresh)
        navigation.pack_start(self.refresh_button, False, False, 0)
        self.location = Gtk.Label(xalign=0)
        self.location.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        navigation.pack_start(self.location, True, True, 8)

        self.rows = Gtk.ListStore(str, str, str, str, object, GdkPixbuf.Pixbuf)
        self.tree = Gtk.TreeView(model=self.rows)
        self.tree.set_headers_visible(True)
        self.tree.set_search_column(1)
        self.tree.set_enable_search(True)
        icon = Gtk.CellRendererPixbuf()
        icon.set_fixed_size(THUMBNAIL_EDGE + 12, THUMBNAIL_EDGE + 12)
        icon.set_property("stock-size", Gtk.IconSize.DIALOG)
        name = Gtk.CellRendererText()
        name.set_property("ellipsize", Pango.EllipsizeMode.END)
        column = Gtk.TreeViewColumn(self.words["name"])
        column.pack_start(icon, False)
        column.set_cell_data_func(icon, self._thumbnail_cell)
        column.pack_start(name, True)
        column.add_attribute(name, "text", 1)
        column.set_expand(True)
        column.set_resizable(True)
        self.tree.append_column(column)
        self.tree.append_column(Gtk.TreeViewColumn(self.words["type"], Gtk.CellRendererText(), text=2))
        self.tree.append_column(Gtk.TreeViewColumn(self.words["size"], Gtk.CellRendererText(), text=3))
        selection = self.tree.get_selection()
        selection.set_mode(Gtk.SelectionMode.MULTIPLE if options.multiple else Gtk.SelectionMode.SINGLE)
        self.selection_changed_handler = selection.connect("changed", self._selection_changed)
        self.tree.connect("row-activated", self._activate)
        self.tree.connect("key-press-event", self._key)
        self.tree.connect("cursor-changed", self._queue_previews)
        self.tree.connect("size-allocate", self._queue_previews)
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroll.add(self.tree)
        scroll.get_vadjustment().connect("value-changed", self._queue_previews)
        content = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=18)
        content.pack_start(scroll, True, True, 0)
        preview_panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        preview_panel.set_size_request(PREVIEW_EDGE, -1)
        preview_title = Gtk.Label(label=self.words["preview"], xalign=0)
        preview_panel.pack_start(preview_title, False, False, 0)
        preview_frame = Gtk.Frame()
        preview_frame.set_size_request(PREVIEW_EDGE, PREVIEW_EDGE)
        self.preview_image = Gtk.Image()
        preview_frame.add(self.preview_image)
        preview_panel.pack_start(preview_frame, False, False, 0)
        self.preview_name = Gtk.Label(xalign=0)
        self.preview_name.set_line_wrap(True)
        self.preview_name.set_line_wrap_mode(Pango.WrapMode.CHAR)
        self.preview_name.set_max_width_chars(36)
        preview_panel.pack_start(self.preview_name, False, False, 0)
        self.preview_status = Gtk.Label(label=self.words["preview_choose"], xalign=0)
        self.preview_status.set_line_wrap(True)
        self.preview_status.set_max_width_chars(36)
        preview_panel.pack_start(self.preview_status, False, False, 0)
        content.pack_start(preview_panel, False, False, 0)
        outer.pack_start(content, True, True, 0)

        if options.filters:
            filter_row = Gtk.Box(spacing=10)
            filter_row.pack_start(Gtk.Label(label=self.words["filter"]), False, False, 0)
            self.filter_combo = Gtk.ComboBoxText()
            for item in options.filters:
                self.filter_combo.append_text(visible_text(item.name))
            for renderer in self.filter_combo.get_cells():
                renderer.set_property("ellipsize", Pango.EllipsizeMode.END)
                renderer.set_property("max-width-chars", 60)
            self.filter_combo.set_active(options.filter_index)
            self.filter_combo.connect("changed", self._filter_changed)
            filter_row.pack_start(self.filter_combo, True, True, 0)
            outer.pack_start(filter_row, False, False, 0)
        else:
            self.filter_combo = None

        self.status = Gtk.Label(xalign=0)
        self.status.set_line_wrap(True)
        outer.pack_start(self.status, False, False, 0)
        buttons = Gtk.ButtonBox(orientation=Gtk.Orientation.HORIZONTAL)
        buttons.set_layout(Gtk.ButtonBoxStyle.END)
        buttons.set_spacing(12)
        cancel = Gtk.Button(label=self.words["cancel"])
        cancel.connect("clicked", self._cancel)
        buttons.add(cancel)
        self.open_button = Gtk.Button(label=self.words["open"])
        self.open_button.connect("clicked", self._open)
        self.open_button.get_style_context().add_class("suggested-action")
        buttons.add(self.open_button)
        outer.pack_start(buttons, False, False, 0)

    def show(self, parent_window: str):
        # Cage presents this as the foreground fullscreen surface. Its own
        # header/buttons are the only navigation controls provided. GTK3's
        # pinned GIR does not export the Wayland cross-client parent API;
        # destroying this surface returns focus to Cage's previous view.
        self.window.fullscreen()
        self.window.show_all()
        self._parent_to(parent_window)
        self.window.present()
        self.tree.grab_focus()
        self.timer = GLib.timeout_add(1000, self._poll)
        self._load(None, ())

    def _parent_to(self, parent_window: str):
        if not parent_window.startswith("wayland:"):
            return
        try:
            import gi
            gi.require_version("GdkWayland", "3.0")
            from gi.repository import GdkWayland
            surface = self.window.get_window()
            if isinstance(surface, GdkWayland.WaylandWindow):
                surface.set_transient_for_exported(parent_window.partition(":")[2])
        except (ImportError, ValueError, AttributeError, TypeError, GLib.Error):
            # Optional: the pinned GTK3 build has no GdkWayland typelib. Cage
            # still presents the most recently mapped surface in front.
            pass

    def _cancel(self, *unused):
        self.request.finish(1)
        return True

    def _destroyed(self, *unused):
        if not self.closed:
            self.request.finish(1)

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.generation += 1
        self._reset_previews(restart=False)
        if self.timer:
            GLib.source_remove(self.timer)
            self.timer = 0
        self.window.destroy()

    @staticmethod
    def _thumbnail_cell(column, cell, model, iterator, unused=None):
        pixbuf = model.get_value(iterator, 5)
        cell.set_property("pixbuf", None)
        cell.set_property("icon-name", model.get_value(iterator, 0) if pixbuf is None else None)
        if pixbuf is not None:
            cell.set_property("pixbuf", pixbuf)

    def _reset_previews(self, *, restart=True):
        if self.preview_idle:
            GLib.source_remove(self.preview_idle)
            self.preview_idle = 0
        self.previews.invalidate(self.preview_token)
        self.preview_token = self.previews.begin() if restart and not self.closed else None
        self.preview_selected_key = None
        self.preview_signature = None
        self.preview_rows.clear()
        for index in self.thumbnail_rows:
            if index < len(self.rows):
                self.rows[index][5] = None
        self.thumbnail_rows.clear()
        self.preview_image.clear()
        self.preview_name.set_text("")
        self.preview_status.set_text(self.words["preview_choose"])

    def _queue_previews(self, *unused):
        if not self.closed and not self.loading and not self.preview_idle:
            # Coalesce selection, scrolling and size signals into one viewport
            # update. Never decode every image in a large folder eagerly.
            self.preview_idle = GLib.idle_add(self._update_previews)
        return False

    def _update_previews(self):
        self.preview_idle = 0
        if self.closed or self.loading or self.state.device is None:
            return False
        token = self.preview_token
        selected = self._selected()
        cursor_path, unused_column = self.tree.get_cursor()
        cursor = self.rows[cursor_path][4] if cursor_path is not None else None
        entry = preview_selection(selected, cursor)
        selected_request = (PreviewRequest(self.state.device, self.state.parts + (entry.name,), entry)
                            if entry is not None else None)
        selected_key = selected_request.key if selected_request is not None else None
        if selected_key != self.preview_selected_key:
            self.preview_selected_key = selected_key
            self.preview_image.clear()
            self.preview_name.set_text(visible_text(entry.name) if entry is not None else "")
            self.preview_status.set_text(self.words["preview_loading" if entry is not None
                                                  else "preview_choose"])

        requests = []
        row_indexes = set()
        visible = self.tree.get_visible_range()
        if visible:
            start, end = visible
            first = max(0, start.get_indices()[0] - 2)
            last = min(len(self.rows), end.get_indices()[0] + 3,
                       first + MAX_VISIBLE_PREVIEWS)
            for index in range(first, last):
                item = self.rows[index][4]
                if isinstance(item, Entry) and not item.is_directory:
                    request = PreviewRequest(self.state.device, self.state.parts + (item.name,), item)
                    requests.append(request)
                    row_indexes.add(index)
        # GTK model thumbnails are also bounded: evict off-screen pixbufs,
        # rather than retaining one decoded thumbnail for every visited row.
        for index in self.thumbnail_rows - row_indexes:
            if index < len(self.rows):
                self.rows[index][5] = None
        self.thumbnail_rows.intersection_update(row_indexes)
        self.preview_rows = {request.key: index for request, index in
                             zip(requests, sorted(row_indexes))}
        signature = (selected_key, tuple(self.preview_rows.items()))
        if signature == self.preview_signature:
            # Applying a pixbuf can trigger GTK size allocation even when the
            # viewport is unchanged. Do not feed cached pixels back through an
            # endless allocation -> update -> allocation cycle.
            return False
        self.preview_signature = signature
        self.previews.update(token, selected_request, requests,
                             lambda request, image: self._preview_ready(token, request, image))
        return False

    def _preview_ready(self, token, request, image):
        if self.closed or token != self.preview_token:
            return
        index = self.preview_rows.get(request.key)
        pixbuf = preview_pixbuf(image) if image is not None else None
        if index is not None and index < len(self.rows) and self.rows[index][4] == request.entry:
            self.rows[index][5] = fit_preview(pixbuf, THUMBNAIL_EDGE) if pixbuf is not None else None
            if pixbuf is not None:
                self.thumbnail_rows.add(index)
        if request.key == self.preview_selected_key:
            if pixbuf is None:
                self.preview_image.clear()
                self.preview_status.set_text(self.words["preview_unavailable"])
            else:
                self.preview_image.set_from_pixbuf(fit_preview(pixbuf, PREVIEW_EDGE))
                self.preview_status.set_text("")

    def _key(self, unused, event):
        if event.keyval == Gdk.KEY_Escape:
            return self._cancel()
        if event.keyval == Gdk.KEY_BackSpace:
            self._up()
            return True
        if event.keyval == Gdk.KEY_F5:
            self._refresh()
            return True
        if (event.keyval in (Gdk.KEY_a, Gdk.KEY_A)
                and event.state & Gdk.ModifierType.CONTROL_MASK
                and self.state.options.multiple and self.tree.has_focus()):
            selection = self.tree.get_selection()
            selection.handler_block(self.selection_changed_handler)
            try:
                selection.unselect_all()
                if self.state.device is not None and not self.loading:
                    selection.select_all()
                    for row in self.rows:
                        if not isinstance(row[4], Entry) or row[4].is_directory:
                            selection.unselect_path(row.path)
            finally:
                selection.handler_unblock(self.selection_changed_handler)
            self._selection_changed(selection)
            return True
        if event.keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter) and self.tree.has_focus():
            self._open()
            return True
        return False

    def _set_loading(self, loading: bool):
        self.loading = loading
        self.tree.set_sensitive(not loading)
        self.up_button.set_sensitive(not loading and self.state.device is not None)
        self.refresh_button.set_sensitive(not loading)
        if self.filter_combo is not None:
            self.filter_combo.set_sensitive(not loading)
        self.open_button.set_sensitive(False)
        if loading:
            self.status.set_text(self.words["loading"])

    def _load(self, device: Device | None, parts: tuple[str, ...]):
        if self.closed:
            return
        self.generation += 1
        self._reset_previews()
        self.rows.clear()
        self._set_loading(True)
        self.pending_load = (device, parts, self.generation)
        self._start_load()

    def _start_load(self):
        if self.pending_load is None or self.worker.busy or self.closed:
            return
        device, parts, generation = self.pending_load

        def operation():
            if device is None:
                return self.mounts.devices()
            return self.mounts.list_directory(device, parts)

        def done(result, error):
            if self.closed or generation != self.generation:
                return
            self._set_loading(False)
            if error is not None:
                self._error(error)
                return
            if device is None:
                self.state.show_devices(result)
            else:
                self.state.show_directory(device, parts, result)
            self._render()

        if self.worker.submit(operation, done):
            self.pending_load = None

    def _render(self):
        self._reset_previews()
        self.rows.clear()
        if self.state.device is None:
            self.location.set_text(self.words["devices"])
            for device in self.state.devices:
                self.rows.append(("drive-removable-media", device.display_name,
                                  self.words["drive"], "", device, None))
            status = "choose" if self.state.devices else "empty_devices"
        else:
            label = " / ".join((self.state.device.display_name,) + self.state.parts)
            self.location.set_text(visible_text(label))
            entries = self.state.visible_entries(self._mime)
            for entry in entries:
                self.rows.append(("folder" if entry.is_directory else "text-x-generic",
                                  visible_text(entry.display_name),
                                  self.words["folder" if entry.is_directory else "file"],
                                  "" if entry.is_directory else human_size(entry.size), entry, None))
            status = "choose" if entries else "empty_folder"
        self._set_loading(False)
        self.status.set_text(self.words[status])
        self._queue_previews()

    @staticmethod
    def _mime(name):
        content_type, unused_uncertain = Gio.content_type_guess(name, None)
        return Gio.content_type_get_mime_type(content_type) or "application/octet-stream"

    def _selected(self):
        model, paths = self.tree.get_selection().get_selected_rows()
        return [model[path][4] for path in paths]

    def _selection_changed(self, unused):
        if self.loading or self.closed:
            return
        selected = self._selected()
        navigable = len(selected) == 1 and (
            isinstance(selected[0], Device) or selected[0].is_directory)
        files = bool(selected) and all(isinstance(item, Entry) and not item.is_directory
                                       for item in selected)
        self.open_button.set_sensitive(navigable or files)
        if selected:
            self.status.set_text(self.words["selected"].format(count=len(selected)))
        elif len(self.rows):
            self.status.set_text(self.words["choose"])
        self._queue_previews()

    def _activate(self, tree, path, column):
        if self.loading:
            return
        item = self.rows[path][4]
        if isinstance(item, Device):
            self._load(item, ())
        elif item.is_directory:
            self._load(self.state.device, self.state.parts + (item.name,))
        else:
            self._open()

    def _up(self, *unused):
        if not self.loading and self.state.device is not None:
            self._load(*self.state.up())

    def _refresh(self, *unused):
        if not self.loading:
            self._load(self.state.device, self.state.parts)

    def _filter_changed(self, combo):
        self.state.filter_index = combo.get_active()
        self._render()

    def _open(self, *unused):
        if self.loading or self.closed:
            return
        selected = self._selected()
        if len(selected) == 1:
            item = selected[0]
            if isinstance(item, Device):
                self._load(item, ())
                return
            if item.is_directory:
                self._load(self.state.device, self.state.parts + (item.name,))
                return
        try:
            paths = self.state.paths_for_selection(selected, self._mime)
        except InvalidSelection:
            self.status.set_text(self.words["invalid"])
            return
        if self.worker.busy:
            return
        device = self.state.device
        generation = self.generation
        selected_filter = self.state.file_filter
        self._set_loading(True)

        def done(uris, error):
            if self.closed or generation != self.generation:
                return
            self._set_loading(False)
            if error is not None:
                self._error(error)
                return
            results = {"uris": uris, "writable": False}
            if selected_filter is not None:
                results["current_filter"] = selected_filter.serialized()
            self.request.finish(0, results)

        self.worker.submit(lambda: self.mounts.select(device, paths), done)

    def _error(self, error):
        self.rows.clear()
        self.state.show_devices([])
        self._render()
        if isinstance(error, DeviceUnavailable):
            key = "removed"
        elif isinstance(error, DirectoryTooLarge):
            key = "too_large"
        elif isinstance(error, InvalidSelection):
            key = "invalid"
        else:
            key = "failed"
        self.status.set_text(self.words[key])

    def _poll(self):
        if self.closed:
            return False
        if self.pending_load is not None:
            self._start_load()
        elif not self.loading and not self.worker.busy:
            generation = self.generation

            def done(devices, error):
                if self.closed or self.loading or generation != self.generation:
                    return
                if error is not None:
                    self._error(error)
                    return
                if self.state.device is not None:
                    if self.state.device.id not in {device.id for device in devices}:
                        self.generation += 1
                        self.state.show_devices(devices)
                        self._render()
                        self.status.set_text(self.words["removed"])
                elif devices != self.state.devices:
                    self.state.show_devices(devices)
                    self._render()

            self.worker.submit(self.mounts.devices, done)
        return True


class PortalBackend:
    def __init__(self):
        self.gate = RequestGate()
        self.mounts = USBMounts()
        self.worker = Worker(GLib.idle_add)
        self.previews = PreviewService(self.mounts, [os.environ["KIOSK_IMAGE_PREVIEW"]],
                                       GLib.idle_add)
        self.window = None
        self.connection = None
        self.registration = 0
        self.owner = 0
        self.closed = False
        self.chooser_info = Gio.DBusNodeInfo.new_for_xml(INTROSPECTION_XML).interfaces[0]
        self.request_info = Gio.DBusNodeInfo.new_for_xml(REQUEST_XML).interfaces[0]

    def start(self):
        self.owner = Gio.bus_own_name(
            Gio.BusType.SESSION, BUS_NAME, Gio.BusNameOwnerFlags.DO_NOT_QUEUE,
            self._bus_acquired, None, self._name_lost)

    def _bus_acquired(self, connection, name):
        self.connection = connection
        self.registration = connection.register_object(
            OBJECT_PATH, self.chooser_info, self._method_call, None, None)
        connection.connect("closed", lambda *unused: self.shutdown())

    def _name_lost(self, *unused):
        self.shutdown()

    @staticmethod
    def _reply(invocation, response: int, results: dict):
        variants = {}
        if response == 0:
            variants["uris"] = GLib.Variant("as", results["uris"])
            variants["writable"] = GLib.Variant("b", False)
            if "current_filter" in results:
                variants["current_filter"] = GLib.Variant("(sa(us))", results["current_filter"])
        invocation.return_value(GLib.Variant("(ua{sv})", (response, variants)))

    def _method_call(self, connection, sender, path, interface, method, parameters, invocation):
        if method not in ("OpenFile", "SaveFile", "SaveFiles"):
            invocation.return_dbus_error("org.freedesktop.DBus.Error.UnknownMethod", "Unknown method")
            return
        handle, app_id, parent_window, title, values = parameters.unpack()
        request_registration = 0
        caller_watch = 0
        window = None

        def complete(response, results):
            nonlocal request_registration, caller_watch, window
            if window is not None:
                window.close()
                if self.window is window:
                    self.window = None
                window = None
            if request_registration:
                connection.unregister_object(request_registration)
                request_registration = 0
            if caller_watch:
                connection.signal_unsubscribe(caller_watch)
                caller_watch = 0
            try:
                self._reply(invocation, response, results)
            except GLib.Error:
                # The caller/bus may disappear while an operation is pending.
                pass

        opened = self.gate.begin(method, handle, values, complete)
        if opened is None:
            return
        request, options = opened

        def close_request(bus, close_sender, object_path, iface, name, args, close_invocation):
            if close_sender != sender:
                close_invocation.return_dbus_error("org.freedesktop.DBus.Error.AccessDenied",
                                                  "Request belongs to another caller")
                return
            close_invocation.return_value(GLib.Variant("()", ()))
            request.finish(1)

        def caller_changed(bus, source, object_path, iface, signal_name, args):
            name, old, new = args.unpack()
            if not new:
                request.finish(1)

        try:
            request_registration = connection.register_object(
                handle, self.request_info, close_request, None, None)
            caller_watch = connection.signal_subscribe(
                "org.freedesktop.DBus", "org.freedesktop.DBus", "NameOwnerChanged",
                "/org/freedesktop/DBus", sender, Gio.DBusSignalFlags.NONE,
                caller_changed)
            window = PickerWindow(request, options, self.mounts, self.worker, self.previews)
            self.window = window
            window.show(parent_window)
        except Exception as error:
            # No native chooser is ever opened as an error recovery path.
            print(f"USB picker request cancelled ({type(error).__name__})", file=sys.stderr)
            request.finish(2)

    def shutdown(self):
        if self.closed:
            return False
        self.closed = True
        if self.gate.active is not None:
            self.gate.active.finish(1)
        self.previews.close()
        if self.connection is not None and self.registration:
            self.connection.unregister_object(self.registration)
            self.registration = 0
        if self.owner:
            Gio.bus_unown_name(self.owner)
            self.owner = 0
        if Gtk.main_level():
            Gtk.main_quit()
        return False


def main(argv: list[str] | None = None) -> int:
    global Gtk, Gdk, Gio, GLib, Pango, GdkPixbuf
    argv = sys.argv[1:] if argv is None else argv
    if argv not in ([], ["--check"]):
        print("Usage: kiosk-usb-picker-portal [--check]", file=sys.stderr)
        return 2
    try:
        locale.setlocale(locale.LC_ALL, "")
        import gi
        gi.require_version("Gtk", "3.0")
        gi.require_version("Gdk", "3.0")
        gi.require_version("GdkPixbuf", "2.0")
        from gi.repository import Gtk, Gdk, Gio, GLib, Pango, GdkPixbuf
        if not os.access(os.environ.get("KIOSK_IMAGE_PREVIEW", ""), os.X_OK):
            raise ValueError("Packaged image preview decoder is unavailable")
        Gio.DBusNodeInfo.new_for_xml(INTROSPECTION_XML)
        Gio.DBusNodeInfo.new_for_xml(REQUEST_XML)
        if argv == ["--check"]:
            # Validate native signatures and Unicode round-trips without a
            # display, private bus, USB mount, or mocked GI implementation.
            options = {"multiple": GLib.Variant("b", True),
                       "filters": GLib.Variant("a(sa(us))", [("Фото", [(0, "*.jpg")])])}
            request = GLib.Variant("(osssa{sv})", ("/request/check", "", "", "Фото", options))
            if not Options.parse(request.unpack()[-1]).multiple:
                raise ValueError("Invalid portal request round-trip")
            results = {"uris": GLib.Variant("as", ["file:///run/media/kiosk/USB-8-17/photo.jpg"]),
                       "writable": GLib.Variant("b", False),
                       "current_filter": GLib.Variant("(sa(us))", ("Фото", [(0, "*.jpg")]))}
            GLib.Variant("(ua{sv})", (0, results))
            rows = Gtk.ListStore(str, str, str, str, object, GdkPixbuf.Pixbuf)
            entry = Entry("Фотография.jpg", False, 1, 0, 1)
            pixbuf = preview_pixbuf(DecodedImage(2, 1, b"\xff\x00\x00\xff" * 2))
            rows.append(("text-x-generic", entry.name, "Файл", "1 B", entry, pixbuf))
            if rows[Gtk.TreePath.new_from_string("0")][4] != entry:
                raise ValueError("Invalid native file-list round-trip")
            if rows[0][5].get_pixels() != b"\xff\x00\x00\xff" * 2:
                raise ValueError("Invalid native RGBA preview round-trip")
            small = fit_preview(pixbuf, 1)
            if small.get_width() != 1 or small.get_height() != 1:
                raise ValueError("Invalid native preview scaling")
            cell = Gtk.CellRendererPixbuf()
            cell.set_property("stock-size", Gtk.IconSize.DIALOG)
            iterator = rows.get_iter_first()
            PickerWindow._thumbnail_cell(None, cell, rows, iterator)
            if cell.get_property("pixbuf") is None or cell.get_property("icon-name") is not None:
                raise ValueError("Invalid native thumbnail cell")
            rows[0][5] = None
            PickerWindow._thumbnail_cell(None, cell, rows, iterator)
            if cell.get_property("pixbuf") is not None or cell.get_property("icon-name") != "text-x-generic":
                raise ValueError("Invalid native thumbnail placeholder")
            for owner, method in ((Gtk.TreeView, "has_focus"), (Gtk.Window, "fullscreen"),
                                  (Gio.DBusConnection, "register_object")):
                if not callable(getattr(owner, method, None)):
                    raise ValueError("Missing native API")
            return 0
        ready, unused = Gtk.init_check([])
        if not ready:
            print("USB picker could not connect to the kiosk display", file=sys.stderr)
            return 1
        backend = PortalBackend()
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, backend.shutdown)
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, backend.shutdown)
        backend.start()
        Gtk.main()
        backend.shutdown()
        return 0
    except (ImportError, ValueError, locale.Error) as error:
        print(f"USB picker failed to initialize: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
