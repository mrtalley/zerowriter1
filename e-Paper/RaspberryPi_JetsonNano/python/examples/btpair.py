"""Automatic Bluetooth keyboard pairing for ZeroWriter, using BlueZ over D-Bus.

While a search is running, any keyboard that shows up in pairing mode is
paired, trusted (so it reconnects by itself later) and connected. If the
keyboard needs a code typed on it, the code is reported through on_status so
the screen can show it.

Runs its own GLib main loop on a background thread; the public methods are
safe to call from any thread. on_status(status) is called on that thread
with a dict:

    {'state': 'idle'}
    {'state': 'searching'}
    {'state': 'pairing',    'name': ...}
    {'state': 'code',       'name': ..., 'code': '123456', 'entered': 0}
    {'state': 'connecting', 'name': ...}
    {'state': 'connected',  'name': ...}
    {'state': 'failed',     'name': ..., 'reason': ...}
"""
import random
import threading
import time

import dbus
import dbus.mainloop.glib
import dbus.service
from gi.repository import GLib

BLUEZ = 'org.bluez'
ADAPTER_IFACE = 'org.bluez.Adapter1'
DEVICE_IFACE = 'org.bluez.Device1'
AGENT_IFACE = 'org.bluez.Agent1'
PROPS_IFACE = 'org.freedesktop.DBus.Properties'
OM_IFACE = 'org.freedesktop.DBus.ObjectManager'
AGENT_PATH = '/org/zerowriter/agent'

RETRY_AFTER = 15      # seconds before trying a device again after a failure
KEYBOARD_ICON = 'input-keyboard'
HID_SERVICE = '00001812'   # Bluetooth LE "Human Interface Device" service


def looks_like_keyboard(d):
    """Whether a device's BlueZ properties say it's a keyboard.

    Many keyboards, especially Bluetooth LE ones and phone keyboard apps,
    don't send an icon or appearance, only the HID service, so the icon
    alone isn't enough. A device that does give an icon is trusted on it,
    so a mouse or game controller that says what it is is left alone."""
    icon = d.get('Icon')
    if icon:
        return icon == KEYBOARD_ICON
    cls = d.get('Class')
    if cls is not None:
        # Classic Bluetooth class of device: major class 5 = peripheral,
        # bit 6 of the minor class = keyboard
        return (int(cls) >> 8) & 0x1F == 5 and bool(int(cls) & 0x40)
    return any(str(u).lower().startswith(HID_SERVICE) for u in d.get('UUIDs', []))


def offers_hid(d):
    # HID over classic Bluetooth (0x1124) or Bluetooth LE (0x1812)
    return any(str(u).lower()[:8] in ('00001124', HID_SERVICE) for u in d.get('UUIDs', []))


def is_paired_keyboard(d):
    """For listing what's already paired. Looser than looks_like_keyboard:
    phone keyboard apps pair as the phone itself (icon "phone") and only
    the HID service shows they're a keyboard."""
    return bool(d.get('Paired')) and (looks_like_keyboard(d) or offers_hid(d))


class _Agent(dbus.service.Object):
    """Answers BlueZ's pairing questions. Registered as "DisplayOnly": the
    device can show a code but can't take input, so a keyboard is always
    asked to type the code rather than the other way round."""

    def __init__(self, bus, pairer):
        super().__init__(bus, AGENT_PATH)
        self.pairer = pairer

    @dbus.service.method(AGENT_IFACE, in_signature='', out_signature='')
    def Release(self):
        pass

    @dbus.service.method(AGENT_IFACE, in_signature='os', out_signature='')
    def AuthorizeService(self, device, uuid):
        pass

    @dbus.service.method(AGENT_IFACE, in_signature='o', out_signature='s')
    def RequestPinCode(self, device):
        # Older keyboards: we pick the PIN, the person types it on the keyboard
        pin = '%06d' % random.randint(0, 999999)
        self.pairer._show_code(device, pin)
        return pin

    @dbus.service.method(AGENT_IFACE, in_signature='os', out_signature='')
    def DisplayPinCode(self, device, pincode):
        self.pairer._show_code(device, str(pincode))

    @dbus.service.method(AGENT_IFACE, in_signature='o', out_signature='u')
    def RequestPasskey(self, device):
        passkey = random.randint(0, 999999)
        self.pairer._show_code(device, '%06d' % passkey)
        return dbus.UInt32(passkey)

    @dbus.service.method(AGENT_IFACE, in_signature='ouq', out_signature='')
    def DisplayPasskey(self, device, passkey, entered):
        # Called again as each digit is typed on the keyboard
        self.pairer._show_code(device, '%06d' % passkey, int(entered))

    @dbus.service.method(AGENT_IFACE, in_signature='ou', out_signature='')
    def RequestConfirmation(self, device, passkey):
        pass                    # accept

    @dbus.service.method(AGENT_IFACE, in_signature='o', out_signature='')
    def RequestAuthorization(self, device):
        pass                    # accept "just works" pairing

    @dbus.service.method(AGENT_IFACE, in_signature='', out_signature='')
    def Cancel(self):
        self.pairer._code_cancelled()


class KeyboardPairer:
    def __init__(self, on_status=None):
        self.on_status = on_status or (lambda status: None)
        self.status = {'state': 'idle'}
        self.error = None
        self.searching = False
        self.busy = None              # D-Bus path of the device being paired
        self.pairing_name = None      # its name as shown on screen
        self.failed_at = {}           # path -> time of last failure
        self.devices = {}             # path -> Device1 properties we track
        self.lock = threading.Lock()
        self.ready = threading.Event()
        self.thread = threading.Thread(target=self._run, name='btpair', daemon=True)

    # ---- public API (any thread) ----

    def start(self):
        """Start the background thread. Returns False if Bluetooth isn't usable
        (the reason is in self.error)."""
        self.thread.start()
        self.ready.wait(10)
        return self.error is None and self.ready.is_set()

    def start_search(self):
        GLib.idle_add(self._start_search)

    def stop_search(self):
        GLib.idle_add(self._stop_search)

    def paired_keyboards(self):
        """Names of keyboards paired before, connected or not."""
        return [k['name'] for k in self.keyboards()]

    def keyboards(self):
        """Paired keyboards: [{'path', 'name', 'connected'}], connected first."""
        with self.lock:
            found = [{'path': p, 'name': self._name(p), 'connected': bool(d.get('Connected'))}
                     for p, d in self.devices.items()
                     if is_paired_keyboard(d)]
        return sorted(found, key=lambda k: (not k['connected'], k['name'].lower()))

    def forget(self, path):
        """Unpair a keyboard. It disconnects, and would have to be paired again."""
        with self.lock:
            self.devices.pop(path, None)       # drop from lists straight away
        GLib.idle_add(self._forget, path)

    # ---- GLib thread ----

    def _run(self):
        try:
            dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
            self.bus = dbus.SystemBus()
            om = dbus.Interface(self.bus.get_object(BLUEZ, '/'), OM_IFACE)
            objects = om.GetManagedObjects()
            self.adapter_path = next(p for p, i in objects.items() if ADAPTER_IFACE in i)
            adapter_obj = self.bus.get_object(BLUEZ, self.adapter_path)
            self.adapter = dbus.Interface(adapter_obj, ADAPTER_IFACE)
            self.adapter_props = dbus.Interface(adapter_obj, PROPS_IFACE)
            try:
                self.adapter_props.Set(ADAPTER_IFACE, 'Powered', dbus.Boolean(True))
            except dbus.DBusException as err:
                print('btpair: could not power on Bluetooth:', err)

            self.agent = _Agent(self.bus, self)
            manager = dbus.Interface(self.bus.get_object(BLUEZ, '/org/bluez'), 'org.bluez.AgentManager1')
            manager.RegisterAgent(AGENT_PATH, 'DisplayOnly')
            manager.RequestDefaultAgent(AGENT_PATH)

            self.bus.add_signal_receiver(self._on_added, dbus_interface=OM_IFACE,
                                         signal_name='InterfacesAdded')
            self.bus.add_signal_receiver(self._on_removed, dbus_interface=OM_IFACE,
                                         signal_name='InterfacesRemoved')
            self.bus.add_signal_receiver(self._on_props, dbus_interface=PROPS_IFACE,
                                         signal_name='PropertiesChanged', arg0=DEVICE_IFACE,
                                         path_keyword='path')
            for path, ifaces in objects.items():
                if DEVICE_IFACE in ifaces:
                    self._remember(path, ifaces[DEVICE_IFACE])
        except Exception as err:
            self.error = err
            print('btpair: Bluetooth pairing unavailable:', err)
            self.ready.set()
            return
        self.ready.set()
        GLib.MainLoop().run()

    def _name(self, path):
        d = self.devices.get(path, {})
        return str(d.get('Alias') or d.get('Name') or
                   path.rsplit('/', 1)[-1].replace('dev_', '').replace('_', ':'))

    def _remember(self, path, props):
        with self.lock:
            d = self.devices.setdefault(path, {})
            for key in ('Name', 'Alias', 'Icon', 'Class', 'UUIDs', 'Paired', 'Connected', 'Trusted'):
                if key in props:
                    d[key] = props[key]

    def _set_status(self, state, **info):
        self.status = dict(state=state, **info)
        try:
            self.on_status(dict(self.status))
        except Exception as err:
            print('btpair: status callback failed:', err)

    def _on_added(self, path, ifaces):
        if DEVICE_IFACE in ifaces:
            props = ifaces[DEVICE_IFACE]
            self._remember(path, props)
            if 'RSSI' in props:            # heard just now, i.e. advertising
                self._consider(path)

    def _on_removed(self, path, ifaces):
        if DEVICE_IFACE in ifaces:
            with self.lock:
                self.devices.pop(path, None)

    def _on_props(self, iface, changed, invalidated, path=None):
        self._remember(path, changed)
        if 'RSSI' in changed or 'UUIDs' in changed:   # UUIDs can arrive after the first sighting
            self._consider(path)

    def _consider(self, path):
        # Only devices heard during our own search: cached ones that aren't in
        # pairing mode would just fail.
        if not self.searching or self.busy:
            return
        d = self.devices.get(path, {})
        if d.get('Paired') or not looks_like_keyboard(d):
            return
        if time.time() - self.failed_at.get(path, 0) < RETRY_AFTER:
            return
        self._pair(path)

    def _device(self, path, iface=DEVICE_IFACE):
        return dbus.Interface(self.bus.get_object(BLUEZ, path), iface)

    def _pair(self, path):
        self.busy = path
        name = self._name(path)
        self.pairing_name = name       # what the screen calls it
        print('btpair: pairing with', name)
        self._set_status('pairing', name=name)
        self._stop_discovery()              # pairing is slower while scanning
        self._device(path).Pair(reply_handler=lambda: self._paired(path),
                                error_handler=lambda err: self._failed(path, err),
                                timeout=90)

    def _paired(self, path):
        name = self.pairing_name
        print('btpair: paired with', name)
        props = self._device(path, PROPS_IFACE)
        try:
            props.Set(DEVICE_IFACE, 'Trusted', dbus.Boolean(True))
        except dbus.DBusException as err:
            print('btpair: could not trust', name, err)
        # Some devices rename themselves once paired (a phone keyboard app
        # becomes the phone's own name). Keep the name shown while pairing,
        # so the Keyboards list shows something recognisable.
        try:
            props.Set(DEVICE_IFACE, 'Alias', dbus.String(name))
            self._remember(path, {'Alias': name})
        except dbus.DBusException as err:
            print('btpair: could not keep the name', name, err)
        self._set_status('connecting', name=name)

        def connect_failed(err):
            if 'AlreadyConnected' in str(err.get_dbus_name()):
                self._connected(path)
            else:
                self._failed(path, err, forget=False)

        self._device(path).Connect(reply_handler=lambda: self._connected(path),
                                   error_handler=connect_failed, timeout=30)

    def _connected(self, path):
        name = self._name(path)
        print('btpair: connected to', name)
        self.busy = None
        self._set_status('connected', name=name)

    def _failed(self, path, err, forget=True):
        name = self._name(path)
        reason = str(err.get_dbus_name() if hasattr(err, 'get_dbus_name') else err).rsplit('.', 1)[-1]
        print('btpair: could not pair with %s: %s' % (name, err))
        self.busy = None
        self.failed_at[path] = time.time()
        if forget:
            # Clear half-finished pairing state so the next try starts clean
            try:
                self.adapter.RemoveDevice(path)
            except dbus.DBusException:
                pass
        self._set_status('failed', name=name, reason=reason)
        if self.searching:
            self._start_discovery()

    def _show_code(self, path, code, entered=0):
        self._set_status('code', name=self._name(path), code=code, entered=entered)

    def _code_cancelled(self):
        if self.busy:
            self._set_status('pairing', name=self._name(self.busy))

    def _start_discovery(self):
        try:
            self.adapter.SetDiscoveryFilter({'Transport': 'auto'})
        except dbus.DBusException:
            pass
        try:
            self.adapter.StartDiscovery()
        except dbus.DBusException as err:
            if 'InProgress' not in str(err):
                print('btpair: could not start search:', err)

    def _stop_discovery(self):
        try:
            self.adapter.StopDiscovery()
        except dbus.DBusException:
            pass

    def _forget(self, path):
        try:
            self.adapter.RemoveDevice(path)
            print('btpair: forgot', path)
        except dbus.DBusException as err:
            print('btpair: could not forget %s: %s' % (path, err))
        return False

    def _start_search(self):
        if not self.searching:
            self.searching = True
            try:
                self.adapter_props.Set(ADAPTER_IFACE, 'Pairable', dbus.Boolean(True))
            except dbus.DBusException as err:
                print('btpair: could not make pairable:', err)
            self._start_discovery()
            if not self.busy:
                self._set_status('searching')
        return False                        # run once

    def _stop_search(self):
        if self.searching:
            self.searching = False
            self._stop_discovery()
            try:
                self.adapter_props.Set(ADAPTER_IFACE, 'Pairable', dbus.Boolean(False))
            except dbus.DBusException:
                pass
            if not self.busy:
                self._set_status('idle')
        return False
