"""Keyboard input for ZeroWriter, read straight from the kernel with evdev.

Replaces the parts of the `keyboard` library that ZeroWriter uses
(on_press, on_release, unhook_all, and events with a .name), and fixes
what that library can't do on Linux:

- Keyboards that connect after startup are picked up. Bluetooth keyboards
  connect late, sleep, and reconnect; `keyboard` only looks once at start.
- Keyboards are grabbed, so keystrokes don't also reach the Pi's console
  or desktop (`keyboard` can only suppress keys on Windows).
- No root needed: membership of the `input` group is enough.

Event names follow the `keyboard` library: unshifted characters ('a', '1',
';'), plus 'space', 'enter', 'backspace', 'tab', 'esc', 'up', 'down',
'left', 'right', 'shift', 'ctrl', 'alt' and a few others. ZeroWriter applies
Shift itself via keymaps.shift_mapping. Caps Lock is handled here: with it on,
letters arrive as uppercase names unless Shift is also held.
"""
import _thread
import select
import threading
import time
import traceback

import evdev
from evdev import ecodes as e

RESCAN_SECONDS = 2.0

_NAMES = {getattr(e, 'KEY_' + c.upper()): c for c in 'abcdefghijklmnopqrstuvwxyz0123456789'}
_NAMES.update({
    e.KEY_MINUS: '-', e.KEY_EQUAL: '=', e.KEY_LEFTBRACE: '[', e.KEY_RIGHTBRACE: ']',
    e.KEY_BACKSLASH: '\\', e.KEY_SEMICOLON: ';', e.KEY_APOSTROPHE: "'", e.KEY_GRAVE: '`',
    e.KEY_COMMA: ',', e.KEY_DOT: '.', e.KEY_SLASH: '/',
    e.KEY_SPACE: 'space', e.KEY_ENTER: 'enter', e.KEY_KPENTER: 'enter',
    e.KEY_BACKSPACE: 'backspace', e.KEY_TAB: 'tab', e.KEY_ESC: 'esc',
    e.KEY_UP: 'up', e.KEY_DOWN: 'down', e.KEY_LEFT: 'left', e.KEY_RIGHT: 'right',
    e.KEY_LEFTSHIFT: 'shift', e.KEY_RIGHTSHIFT: 'shift',
    e.KEY_LEFTCTRL: 'ctrl', e.KEY_RIGHTCTRL: 'ctrl',
    e.KEY_LEFTALT: 'alt', e.KEY_RIGHTALT: 'alt',
    e.KEY_LEFTMETA: 'windows', e.KEY_RIGHTMETA: 'windows',
    e.KEY_CAPSLOCK: 'caps lock', e.KEY_DELETE: 'delete',
    e.KEY_HOME: 'home', e.KEY_END: 'end',
    e.KEY_PAGEUP: 'page up', e.KEY_PAGEDOWN: 'page down',
})
_NAMES.update({getattr(e, 'KEY_F%d' % n): 'f%d' % n for n in range(1, 13)})

KEY_DOWN, KEY_UP = 'down', 'up'


class KeyEvent:
    def __init__(self, name, scan_code, event_type):
        self.name = name
        self.scan_code = scan_code
        self.event_type = event_type
        self.time = time.time()

    def __repr__(self):
        return 'KeyEvent(%s %s)' % (self.name, self.event_type)


def _is_keyboard(dev):
    keys = dev.capabilities().get(e.EV_KEY, [])
    return e.KEY_A in keys and e.KEY_SPACE in keys and e.KEY_ENTER in keys


class _Reader:
    def __init__(self):
        self.press_handlers = []
        self.release_handlers = []
        self.devices = {}          # fd -> InputDevice
        self.lock = threading.RLock()  # re-entrant: handlers run while it's held
        self.thread = None
        self.running = False
        self.caps = False
        self.shift_held = 0
        self.held = set()          # names currently held, to release on disconnect

    def start(self):
        if self.thread is None:
            self.running = True
            self.thread = threading.Thread(target=self._run, name='keyinput', daemon=True)
            self.thread.start()

    def stop(self):
        self.running = False
        with self.lock:
            for fd in list(self.devices):
                self._drop(fd, release_held=False)

    def connected(self):
        with self.lock:
            return [d.name for d in self.devices.values()]

    def _scan(self):
        known = {d.path for d in self.devices.values()}
        for path in evdev.list_devices():
            if path in known:
                continue
            try:
                dev = evdev.InputDevice(path)
            except OSError:
                continue
            try:
                if not _is_keyboard(dev):
                    dev.close()
                    continue
                dev.grab()
            except OSError as err:     # e.g. another program already grabbed it
                print('keyinput: cannot use %s (%s): %s' % (path, dev.name, err))
                dev.close()
                continue
            with self.lock:
                self.devices[dev.fd] = dev
            print('keyinput: keyboard connected: %s' % dev.name)

    def _drop(self, fd, release_held=True):
        dev = self.devices.pop(fd, None)
        if dev is None:
            return
        print('keyinput: keyboard disconnected: %s' % dev.name)
        try:
            dev.ungrab()
        except OSError:
            pass
        try:
            dev.close()
        except OSError:
            pass
        if release_held and not self.devices:
            # Don't leave Ctrl/Shift stuck down if the keyboard vanished mid-press.
            for name in list(self.held):
                self._emit(self.release_handlers, KeyEvent(name, None, KEY_UP))
            self.held.clear()
            self.shift_held = 0

    def _run(self):
        last_scan = 0.0
        while self.running:
            now = time.monotonic()
            if now - last_scan >= RESCAN_SECONDS:
                self._scan()
                last_scan = now
            with self.lock:
                fds = list(self.devices)
            if not fds:
                time.sleep(0.2)
                continue
            try:
                ready, _, _ = select.select(fds, [], [], 0.2)
            except (OSError, ValueError):
                ready = fds            # a device went away; find out which below
            for fd in ready:
                dev = self.devices.get(fd)
                if dev is None:
                    continue
                try:
                    for ev in dev.read():
                        if ev.type == e.EV_KEY:
                            self._handle(ev.code, ev.value)
                except BlockingIOError:
                    pass
                except OSError:
                    with self.lock:
                        self._drop(fd)

    def _handle(self, code, value):
        name = _NAMES.get(code)
        if name is None:
            return
        if name == 'shift':
            self.shift_held = max(0, self.shift_held + (1 if value == 1 else -1 if value == 0 else 0))
        if name == 'caps lock' and value == 1:
            self.caps = not self.caps
        if self.caps and len(name) == 1 and name.isalpha() and not self.shift_held:
            name = name.upper()
        if value == 0:
            self.held.discard(name)
            self._emit(self.release_handlers, KeyEvent(name, code, KEY_UP))
        else:                          # 1 = press, 2 = auto-repeat
            self.held.add(name)
            self._emit(self.press_handlers, KeyEvent(name, code, KEY_DOWN))

    @staticmethod
    def _emit(handlers, event):
        for handler in list(handlers):
            try:
                handler(event)
            except SystemExit:
                # A handler called exit() (ZeroWriter's Ctrl+Q). In this thread
                # that would only end the reader, so stop the main program instead.
                _thread.interrupt_main()
            except Exception:
                traceback.print_exc()


_reader = _Reader()


def on_press(callback, suppress=False):
    """Call callback(event) on every key press and auto-repeat."""
    _reader.press_handlers.append(callback)
    _reader.start()
    return callback


def on_release(callback, suppress=False):
    """Call callback(event) on every key release."""
    _reader.release_handlers.append(callback)
    _reader.start()
    return callback


def unhook_all():
    """Remove all handlers and give the keyboards back to the system."""
    _reader.press_handlers.clear()
    _reader.release_handlers.clear()
    _reader.stop()


def connected_keyboards():
    """Names of the keyboards currently in use, e.g. ['Keyboard K380']."""
    return _reader.connected()
