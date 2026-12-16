"""Bounded, asynchronous image previews for verified customer USB files.

No image files or thumbnails are written. A single worker owns a single decoder
child; GTK receives only checked, small raw RGBA buffers on its main loop.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import os
import selectors
import struct
import subprocess
import threading
import time
from typing import Callable, Sequence

from kiosk_usb_picker import Device, DeviceUnavailable, Entry


MAX_SIDE = 512
MAX_OUTPUT_BYTES = 8 + MAX_SIDE * MAX_SIDE * 4
MAX_PENDING = 128
MAX_CACHE_ITEMS = 64
MAX_CACHE_BYTES = 32 * 1024 * 1024
HEADER = struct.Struct(">4sHH")


class PreviewUnavailable(Exception):
    """An optional preview could not be decoded within the allowed limits."""


@dataclass(frozen=True)
class DecodedImage:
    width: int
    height: int
    rgba: bytes


@dataclass(frozen=True)
class PreviewRequest:
    device: Device
    parts: tuple[str, ...]
    entry: Entry

    def __post_init__(self):
        object.__setattr__(self, "parts", tuple(self.parts))

    @property
    def key(self):
        return (self.device.id, self.parts, self.entry.inode,
                self.entry.size, self.entry.mtime_ns)


def decode_payload(payload: bytes) -> DecodedImage:
    """Validate the entire helper response before giving bytes to GdkPixbuf."""
    if not HEADER.size <= len(payload) <= MAX_OUTPUT_BYTES:
        raise PreviewUnavailable("Invalid preview length")
    magic, width, height = HEADER.unpack_from(payload)
    if magic != b"KIP1" or not 1 <= width <= MAX_SIDE or not 1 <= height <= MAX_SIDE:
        raise PreviewUnavailable("Invalid preview dimensions")
    if len(payload) != HEADER.size + width * height * 4:
        raise PreviewUnavailable("Incomplete or oversized preview pixels")
    return DecodedImage(width, height, bytes(payload[HEADER.size:]))


class SubprocessDecoder:
    """Read bounded output with a wall timeout, cancellation and no shell.

    A child blocked in kernel I/O can defer SIGKILL. Keep its process object and
    refuse to start another child until it exits; repeated requests cannot
    accumulate helpers. The child shares the backend's process group so the
    existing session supervisor also owns its lifecycle.
    """

    def __init__(self, command: str | Sequence[str], *, timeout: float = 5.0,
                 stop_timeout: float = 0.2):
        self.command = ([command] if isinstance(command, str) else list(command))
        if not self.command or timeout <= 0 or stop_timeout <= 0:
            raise ValueError("A decoder command and positive timeouts are required")
        self.command += ["--size", str(MAX_SIDE)]
        self.timeout = timeout
        self.stop_timeout = stop_timeout
        self._lock = threading.Lock()
        self._process = None
        self._event = None

    def cancel(self, event=None):
        # Signalling is non-blocking. In particular, never wait on a child from
        # GTK's thread. Event identity prevents an old cancellation killing a
        # newer job that happened to start before this call reached the lock.
        with self._lock:
            process = self._process
            if process is not None and (event is None or event is self._event):
                try:
                    process.kill()
                except ProcessLookupError:
                    pass

    def _start(self, fd, event):
        with self._lock:
            if self._process is not None:
                if self._process.poll() is None:
                    raise PreviewUnavailable("Previous preview is still stopping")
                if self._process.stdout is not None:
                    self._process.stdout.close()
                self._process = None
            if event.is_set():
                raise PreviewUnavailable("Preview cancelled")
            self._process = subprocess.Popen(
                self.command, stdin=fd, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, close_fds=True,
            )
            self._event = event
            return self._process

    def _finish(self, process):
        if process.poll() is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        try:
            process.wait(timeout=self.stop_timeout)
        except subprocess.TimeoutExpired:
            pass
        if process.stdout is not None:
            process.stdout.close()
        with self._lock:
            if self._process is process and process.poll() is not None:
                self._process = None
                self._event = None

    def decode(self, fd: int, cancel: threading.Event) -> DecodedImage:
        process = self._start(fd, cancel)
        data = bytearray()
        expected = None
        deadline = time.monotonic() + self.timeout
        try:
            pipe_fd = process.stdout.fileno()
            os.set_blocking(pipe_fd, False)
            eof = False
            with selectors.DefaultSelector() as selector:
                selector.register(pipe_fd, selectors.EVENT_READ)
                while True:
                    if cancel.is_set():
                        raise PreviewUnavailable("Preview cancelled")
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise PreviewUnavailable("Preview timed out")
                    if eof:
                        if process.poll() is not None:
                            break
                        cancel.wait(min(remaining, 0.05))
                        continue
                    for _, _ in selector.select(min(remaining, 0.05)):
                        try:
                            block = os.read(pipe_fd, min(65536, MAX_OUTPUT_BYTES + 1 - len(data)))
                        except BlockingIOError:
                            continue
                        if not block:
                            eof = True
                            selector.unregister(pipe_fd)
                            break
                        data.extend(block)
                        if len(data) > MAX_OUTPUT_BYTES:
                            raise PreviewUnavailable("Preview output limit exceeded")
                        if expected is None and len(data) >= HEADER.size:
                            magic, width, height = HEADER.unpack_from(data)
                            if (magic != b"KIP1" or not 1 <= width <= MAX_SIDE
                                    or not 1 <= height <= MAX_SIDE):
                                raise PreviewUnavailable("Invalid preview header")
                            expected = HEADER.size + width * height * 4
                        if expected is not None and len(data) > expected:
                            raise PreviewUnavailable("Unexpected preview output")
            if process.returncode != 0:
                raise PreviewUnavailable("Preview decoder failed")
            return decode_payload(data)
        finally:
            self._finish(process)


@dataclass
class _Job:
    token: object
    request: PreviewRequest
    cancel: threading.Event


class PreviewService:
    """The latest viewport replaces pending work; selection has priority.

    ``begin`` starts a private picker request. ``update`` accepts one selected
    image plus visible rows and calls callback(request, image_or_None) through
    idle_add. ``invalidate`` permanently revokes its token and clears all
    pixels; a continuing window must call begin again. ``close`` is non-blocking.
    """

    def __init__(self, mounts, decoder_command, idle_add: Callable, *,
                 cache_items=MAX_CACHE_ITEMS, cache_bytes=MAX_CACHE_BYTES,
                 decoder=None):
        if cache_items < 1 or cache_bytes < 1:
            raise ValueError("Cache limits must be positive")
        self.mounts = mounts
        self.decoder = decoder if decoder is not None else SubprocessDecoder(decoder_command)
        self.idle_add = idle_add
        self.cache_items = cache_items
        self.cache_bytes = cache_bytes
        self._condition = threading.Condition()
        self._token = None
        self._revision = 0
        self._closed = False
        self._wanted = OrderedDict()
        self._pending = OrderedDict()
        self._callback = None
        self._selected_key = None
        self._active = None
        self._cache = OrderedDict()
        self._cache_size = 0
        self._thread = threading.Thread(target=self._run, name="usb-image-previews", daemon=True)
        self._thread.start()

    def _clear_locked(self):
        self._revision += 1
        self._wanted.clear()
        self._pending.clear()
        self._cache.clear()
        self._cache_size = 0
        self._callback = None
        self._selected_key = None
        if self._active is not None:
            self._active.cancel.set()
            return self._active.cancel
        return None

    def begin(self):
        with self._condition:
            if self._closed:
                raise RuntimeError("Preview service is closed")
            cancel = self._clear_locked()
            token = self._token = object()
            self._condition.notify_all()
        if cancel is not None:
            self.decoder.cancel(cancel)
        return token

    def invalidate(self, token):
        with self._condition:
            if token is not self._token:
                return
            cancel = self._clear_locked()
            self._token = None
            self._condition.notify_all()
        if cancel is not None:
            self.decoder.cancel(cancel)

    def update(self, token, selected, visible, callback):
        requests = []
        if selected is not None:
            requests.append(selected)
        for request in visible:
            if len(requests) >= MAX_PENDING:
                break
            requests.append(request)
        wanted = OrderedDict((request.key, request) for request in requests
                             if not request.entry.is_directory)
        cached = []
        cancel = None
        with self._condition:
            if self._closed or self._token is None or token is not self._token:
                return
            self._revision += 1
            revision = self._revision
            self._wanted = wanted
            self._callback = callback
            self._selected_key = selected.key if selected is not None else None
            self._pending = OrderedDict()
            if self._active is not None and self._active.token is token:
                active_key = self._active.request.key
                selected_missing = selected is not None and selected.key not in self._cache
                if (active_key not in wanted
                        or (selected_missing and active_key != selected.key)):
                    cancel = self._active.cancel
                    cancel.set()
            for key, request in wanted.items():
                if key in self._cache:
                    image = self._cache.pop(key)
                    self._cache[key] = image
                    cached.append(request)
                elif not (self._active is not None and self._active.token is token
                          and self._active.request.key == key
                          and not self._active.cancel.is_set()):
                    self._pending[key] = request
            self._condition.notify_all()
        if cancel is not None:
            self.decoder.cancel(cancel)
        for request in cached:
            self.idle_add(self._deliver, token, revision, request, False)

    def _remember_locked(self, key, image):
        cost = len(image.rgba) if image is not None else 0
        if cost > self.cache_bytes:
            return False
        if key in self._cache:
            previous = self._cache.pop(key)
            self._cache_size -= len(previous.rgba) if previous is not None else 0
        self._cache[key] = image
        self._cache_size += cost
        while len(self._cache) > self.cache_items or self._cache_size > self.cache_bytes:
            first = next(iter(self._cache))
            if first == self._selected_key and len(self._cache) > 1:
                self._cache.move_to_end(first)
                continue
            _, previous = self._cache.popitem(last=False)
            self._cache_size -= len(previous.rgba) if previous is not None else 0
        return key in self._cache

    def _run(self):
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._closed or self._pending)
                if self._closed:
                    return
                _, request = self._pending.popitem(last=False)
                job = self._active = _Job(self._token, request, threading.Event())
            error = None
            image = None
            try:
                with self.mounts.open_preview(request.device, request.parts, request.entry) as fd:
                    image = self.decoder.decode(fd, job.cancel)
                # The filesystem context revalidates the file/mount on exit.
            except Exception as caught:
                image, error = None, caught
            with self._condition:
                self._active = None
                if self._closed or self._token is not job.token or job.cancel.is_set():
                    continue
                if isinstance(error, DeviceUnavailable):
                    self._cache.clear()
                    self._cache_size = 0
                    unavailable = True
                else:
                    unavailable = not self._remember_locked(request.key, image)
                revision = self._revision
                deliver = request.key in self._wanted
            if deliver:
                try:
                    # Do not keep pixel buffers in queued GLib callbacks. If
                    # GTK is busy, evicted/cache-cleared images must still be
                    # released rather than accumulating outside the byte cap.
                    self.idle_add(self._deliver, job.token, revision, request, unavailable)
                except Exception:
                    # The GTK loop may have stopped while decoder work finished.
                    pass

    def _deliver(self, token, revision, request, unavailable):
        with self._condition:
            if (self._closed or self._token is None or token is not self._token or revision != self._revision
                    or request.key not in self._wanted):
                return False
            if not unavailable and request.key not in self._cache:
                return False
            image = None if unavailable else self._cache[request.key]
            callback = self._callback
        callback(request, image)
        return False

    def close(self):
        with self._condition:
            if self._closed:
                return
            self._closed = True
            self._clear_locked()
            self._token = None
            self._condition.notify_all()
        self.decoder.cancel()
