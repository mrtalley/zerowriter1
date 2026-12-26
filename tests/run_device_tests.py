#!/usr/bin/env python3
"""Regression tests for the ZeroWriter device code.

Run on the Pi (or anywhere the app's Python dependencies are installed):

    cd ~/zerowriter1 && venv/bin/python tests/run_device_tests.py

Nothing real is touched: a fake display, simulated key presses, a fake
Bluetooth pairer and a temporary data folder. Power off is replaced by a
recorder and the Wi-Fi lookup by a fixed name, so a test that lands on the
wrong menu row can't shut the device down. Exits non-zero if any check fails.
"""
import os
import shutil
import sys
import tempfile
import time
import traceback

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(REPO, 'e-Paper', 'RaspberryPi_JetsonNano', 'python', 'examples')
DATA = tempfile.mkdtemp(prefix='zerowriter-test-')
CONFIG = tempfile.mkdtemp(prefix='zerowriter-test-config-')
os.environ['ZEROWRITER_DATA_DIR'] = DATA      # must be set before importing zerowriter
os.environ['ZEROWRITER_CONFIG_DIR'] = CONFIG
os.chdir(APP)                                 # fonts are loaded by relative path
sys.path.insert(0, APP)

import zerowriter                             # noqa: E402
import gdrive                                 # noqa: E402
from zerowriter import ZeroWriter             # noqa: E402

assert zerowriter.DATA_DIR == DATA, "tests must not use the real data folder"
assert zerowriter.CONFIG_DIR == CONFIG, "tests must not use the real config folder"

EVENTS = []
ZeroWriter.power_down = lambda self: EVENTS.append(('power_down',))
ZeroWriter.get_ssid = lambda self: 'TestNet'
zerowriter.Menu.consolemsg = lambda self, text: EVENTS.append(('message', text))
zerowriter.delay = 0                          # skip the e-paper pacing sleeps


class FakeEPD:
    width, height = 400, 300
    def init(self): return 0
    def Clear(self): pass
    def sleep(self): pass
    def getbuffer(self, image): return b''
    def display(self, buf): pass
    def display_Partial(self, buf): pass


class FakeKeyboard:
    def __init__(self, names):
        self.names = list(names)
    def on_press(self, callback, suppress=False): pass
    def on_release(self, callback, suppress=False): pass
    def unhook_all(self): pass
    def connected_keyboards(self): return list(self.names)


class FakePairer:
    def __init__(self, keyboards=()):
        self.kbs = [dict(k) for k in keyboards]
        self.searching = False
        self.forgotten = []
    def keyboards(self): return [dict(k) for k in self.kbs]
    def paired_keyboards(self): return [k['name'] for k in self.kbs]
    def start_search(self): self.searching = True
    def stop_search(self): self.searching = False
    def forget(self, path):
        self.forgotten.append(path)
        self.kbs = [k for k in self.kbs if k['path'] != path]


class Ev:
    def __init__(self, name): self.name = name


class Device:
    """A ZeroWriter started the way run() starts it, with fakes plugged in."""

    def __init__(self, keyboards=('Test Keyboard',), paired=(), google=None):
        self.kb = FakeKeyboard(keyboards)
        self.pairer = FakePairer(paired)
        zw = ZeroWriter()
        zw.epd = FakeEPD()
        zw.keyboard = self.kb
        zw.pairer = self.pairer
        if google is not None:                     # Google Drive, talking to a fake Google
            zw.drive = gdrive.GoogleDrive(CONFIG, DATA, zerowriter.ARCHIVE_DIR, request=google,
                                          file_lock=zw.files_lock,
                                          on_status=zw.on_drive_status,
                                          on_remote_change=zw.on_drive_change)
        zw.initialize()
        zw.started_at = time.time()
        zw.load_file_into_previous_lines('cache.txt')
        zw.restore_current_file()
        zw.needs_display_update = False
        zw.console_message = ''
        zw.show_menu()
        zw.loop()
        self.zw = zw

    # keys
    def key(self, name, loops=2):
        self.zw.handle_key_press(Ev(name))
        self.zw.handle_key_up(Ev(name))
        for _ in range(loops):
            self.zw.loop()

    def ctrl(self, name):
        self.zw.handle_key_press(Ev('ctrl'))
        self.key(name)
        self.zw.handle_key_up(Ev('ctrl'))

    def type(self, text):
        for ch in text:
            if ch == ' ':
                self.key('space')
            elif ch.isupper():
                self.zw.handle_key_press(Ev('shift'))
                self.key(ch.lower())
                self.zw.handle_key_up(Ev('shift'))
            else:
                self.key(ch)

    # what's on screen
    @property
    def menu(self): return self.zw.menu
    def rows(self): return [i['text'] for i in self.zw.menu.menu_items]
    def selected(self): return self.zw.menu.menu_items[self.zw.menu.selected_item]['text']
    def prompt(self):
        p = self.zw.prompt
        return (p['label'], p['text']) if p else None

    def choose(self, starts_with):
        # Move the selection to the row starting with this text and press Enter
        for _ in range(len(self.zw.menu.menu_items) + 1):
            if self.selected().startswith(starts_with):
                self.key('enter')
                return
            self.key('down')
        raise AssertionError("no row starting %r in %s" % (starts_with, self.rows()))

    # data folder
    @staticmethod
    def files():
        return sorted(f for f in os.listdir(DATA) if f.endswith('.txt') and f != 'cache.txt')

    @staticmethod
    def body(name):
        with open(os.path.join(DATA, name)) as f:
            return f.read().strip().replace('\n', ' / ')

    @property
    def current(self):
        return os.path.basename(self.zw.current_file) if self.zw.current_file else None


def fresh():
    for folder in (DATA, CONFIG):
        for entry in os.listdir(folder):
            path = os.path.join(folder, entry)
            shutil.rmtree(path) if os.path.isdir(path) else os.remove(path)
    EVENTS.clear()


# ---------------------------------------------------------------- checks

RESULTS = []

def check(condition, description):
    RESULTS.append((bool(condition), description))
    print(('PASS ' if condition else 'FAIL ') + description)



def test_help_and_continue_row():
    fresh()
    d = Device()
    check(d.rows()[-2:] == ['Help', 'Power off'], "Help is at the bottom of the menu, above Power off")
    d.key('esc')
    d.type('some words')
    d.key('esc')
    check(d.selected() == 'Continue editing (unsaved)', "first row: Continue editing (unsaved) with text but no name")
    d.key('enter')
    d.ctrl('s')
    d.type('My Story')
    d.key('enter')
    d.key('esc')
    check(d.selected() == 'Continue editing My Story', "first row names the document once it's saved")
    write_doc('A very long document name here.txt', 'x')
    d.zw.open_document('A very long document name here.txt')
    d.zw.show_menu()
    check(d.selected().startswith('Continue editing A very long'), "long names are shortened on screen, not in the row")

    d.choose('Help')
    check(d.menu.title == 'Help' and d.selected() == 'Keys while writing'
          and 'Files' in d.rows() and 'Turning it off' in d.rows(), "Help lists topics")
    d.key('down')
    d.key('enter')
    check(d.zw.reader is not None and d.zw.reader['title'] == 'Writing and saving', "a topic opens as pages")
    d.key('esc')
    check(d.zw.reader is None and d.menu.title == 'Help' and d.selected() == 'Writing and saving',
          "Esc goes back to Help, on the same topic")
    d.choose('<- Back')
    check(d.menu is d.zw.home_menu, "Back returns to the home menu")

    d.zw.menu.selected_item = 0
    d.key('enter')                                   # back to writing
    d.type('abc')
    d.ctrl('h')
    check(d.zw.reader is not None and d.zw.reader['title'] == 'Keys while writing' and d.zw.menu_mode,
          "Ctrl+H while writing shows the keys")
    check(any(l.startswith('Ctrl+s') for l in d.zw.reader['lines'])
          and '           earlier pages' in d.zw.reader['lines'], "the key list keeps its columns")
    d.key('esc')
    check(d.zw.reader is None and not d.zw.menu_mode and d.zw.input_content == 'abc',
          "Esc returns to the page, with the typing intact")
    check(d.zw.input_content == 'abc' and 'h' not in d.zw.input_content, "Ctrl+H doesn't type an h")



def test_home_menu():
    fresh()
    d = Device()
    rows = d.rows()
    for expected in ('Start writing', 'New document', 'Save as...', 'Wi-Fi: TestNet',
                     'Keyboard: Test Keyboard', 'Help', 'Power off'):
        check(expected in rows, "home menu has %r" % expected)
    check(d.zw.menu_mode and d.selected() == 'Start writing', "starts on the home menu with Start writing selected")
    for _ in range(4):
        d.key('down')
    check(d.selected() == 'Wi-Fi: TestNet', "arrow keys skip the blank row")
    d.zw.menu.selected_item = 0
    d.key('enter')
    check(not d.zw.menu_mode, "Start writing opens the editor")
    d.key('esc')
    check(d.zw.menu_mode and d.zw.menu is d.zw.home_menu and d.selected() == 'Start writing',
          "Esc returns to the home menu with the first row selected")
    d.kb.names = ['Other Keyboard']
    d.zw.last_status_check = 0
    d.zw.last_key_time = 0
    d.zw.loop()
    check('Keyboard: Other Keyboard' in d.rows(), "keyboard row updates when the keyboard changes")


def test_editor_autosave():
    fresh()
    d = Device()
    d.key('esc')                                  # home -> editor
    d.type('hello there')
    d.key('enter')
    check(Device.body('cache.txt') == 'hello there', "Enter autosaves to cache.txt")
    check(Device.files() == [], "autosave doesn't create a named file")


def test_naming():
    fresh()
    d = Device()
    d.key('esc')
    d.type('hello world')
    d.ctrl('s')
    check(d.prompt() == ('Name it:', ''), "first Ctrl+S asks for a name")
    d.type('My Story')
    d.key('enter')
    check(Device.files() == ['My Story.txt'] and Device.body('My Story.txt') == 'hello world'
          and d.current == 'My Story.txt', "saved under the typed name")
    d.key('enter')
    d.type('more')
    d.ctrl('s')
    check(d.prompt() is None and Device.body('My Story.txt') == 'hello world / more',
          "next Ctrl+S saves silently to the same file")
    d.type(' and')
    d.ctrl('n')
    check(d.prompt() is None and d.current is None and d.zw.previous_lines == []
          and Device.body('My Story.txt') == 'hello world / more and',
          "New saves a named document first, then clears")
    d.type('second')
    d.ctrl('n')
    check(d.prompt() == ('Name this one first:', ''), "New with unnamed text asks for a name")
    d.key('esc')
    check(d.prompt() is None and d.zw.input_content == 'second', "Esc cancels and keeps the text")
    d.ctrl('n')
    d.type('My Story')
    d.key('enter')
    check(d.prompt() == ('Replace My Story? y/n', ''), "an existing name asks before replacing")
    d.key('n')
    check(d.prompt() == ('Name this one first:', 'My Story'), "n goes back to editing the name")
    d.type(' 2')
    d.key('enter')
    check(Device.files() == ['My Story 2.txt', 'My Story.txt'] and Device.body('My Story 2.txt') == 'second'
          and d.zw.previous_lines == [] and d.current is None, "saved as the new name, then started new")
    d.zw.open_file('My Story.txt')
    d.zw.loop()
    check(d.current == 'My Story.txt' and d.zw.previous_lines[0] == 'hello world',
          "opening with an empty unnamed document doesn't ask")
    d.zw.save_as()
    d.zw.loop()
    check(d.prompt() == ('Save as:', 'My Story'), "Save as offers the current name")
    for _ in range(8):
        d.key('backspace')
    d.type('a/b:c')
    d.key('enter')
    check('abc.txt' in Device.files() and d.current == 'abc.txt', "unsafe characters are removed")
    d.zw.save_as()
    d.zw.loop()
    for _ in range(3):
        d.key('backspace')
    d.type('cache')
    d.key('enter')
    check(d.prompt() == ('Pick another name:', 'cache'), "cache is a reserved name")
    d.key('esc')
    d2 = Device()
    check(d2.current == 'abc.txt' and d2.zw.previous_lines[0] == 'hello world',
          "after a restart the same document reopens, still named")


def test_prompt_keeps_typing_line_visible():
    fresh()
    d = Device()
    d.key('esc')
    d.type('unfinished line')
    d.ctrl('s')
    check(d.zw.current_lines()[-1] == 'unfinished line' and d.prompt() is not None,
          "prompt open, typing line kept")


def test_keyboards_menu():
    fresh()
    d = Device(keyboards=['Keyboard K380'],
               paired=[{'path': '/k380', 'name': 'Keyboard K380', 'connected': True},
                       {'path': '/air', 'name': 'AirBoard Pro', 'connected': False}])
    d.choose('Keyboard:')
    check(d.menu.title == 'Keyboards' and d.rows()[3:] == ['Keyboard K380  (connected)', 'AirBoard Pro'],
          "Keyboards lists paired keyboards, connected first")
    d.choose('AirBoard Pro')
    check(d.menu.title == 'AirBoard Pro', "picking one shows its details")
    d.choose('Forget this keyboard')
    check(d.menu.title == 'Forget AirBoard Pro?' and d.selected() == 'No, keep it',
          "Forget asks first, with No selected")
    d.choose('Yes, forget it')
    check(d.pairer.forgotten == ['/air'] and d.menu.title == 'Keyboards' and 'AirBoard Pro' not in d.rows(),
          "Yes forgets it and returns to the list")
    d.choose('Pair a new keyboard')
    check(d.zw.pair_screen and d.zw.pair_manual and d.pairer.searching, "Pair a new keyboard starts searching")
    d.zw.started_at -= 100
    d.zw.loop()
    check(d.zw.pair_screen, "manual pairing stays open while a keyboard is connected")
    d.key('esc')
    check(not d.zw.pair_screen and not d.pairer.searching and d.selected() == 'Pair a new keyboard',
          "Esc cancels pairing, back on Pair a new keyboard")
    d.key('enter')
    d.zw.on_pair_status({'state': 'connected', 'name': 'New KB'})
    d.zw.loop()
    check(d.zw.pair_screen, "after pairing, Connected is shown first")
    d.zw.pair_done_at -= 3
    d.zw.loop()
    check(not d.zw.pair_screen and d.menu.title == 'Keyboards', "then it returns to the list")
    d.zw.show_keyboard_detail(d.pairer.kbs[0])
    d.zw.confirm_forget(d.pairer.kbs[0])
    d.choose('Yes, forget it')
    check(not d.zw.pair_screen, "forgetting the keyboard in use doesn't jump to pairing at once")
    d.kb.names = []
    d.zw.started_at -= 5
    d.zw.ignore_keyboards_until = 0
    d.zw.loop()
    check(d.zw.pair_screen and not d.zw.pair_manual, "pairing screen appears once no keyboard is left")


def test_automatic_pairing_screen():
    fresh()
    d = Device(keyboards=[])
    check(not d.zw.pair_screen, "no pairing screen during the start-up grace period")
    d.zw.started_at -= 100
    d.zw.loop()
    check(d.zw.pair_screen and d.pairer.searching, "no keyboard after the grace period: pairing screen, searching")
    for status in ({'state': 'searching'}, {'state': 'pairing', 'name': 'KB'},
                   {'state': 'code', 'name': 'KB', 'code': '123456', 'entered': 2},
                   {'state': 'failed', 'name': 'KB', 'reason': 'x'}):
        d.zw.on_pair_status(status)
        d.zw.loop()
    check(not d.zw.pair_dirty, "every pairing state draws")
    d.kb.names = ['KB']
    d.zw.loop()
    check(not d.zw.pair_screen and not d.pairer.searching and d.zw.menu is d.zw.home_menu,
          "a keyboard connecting returns to the home menu")
    d.kb.names = []
    d.zw.loop()
    check(not d.zw.pair_screen, "a keyboard dropping out later doesn't bring the screen back")


def write_doc(name, text, age_minutes=0, folder=None):
    folder = folder or DATA
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, name)
    with open(path, 'w') as f:
        f.write(text)
    t = time.time() - age_minutes * 60
    os.utime(path, (t, t))
    return path


def test_files():
    fresh()
    write_doc('Old.txt', 'old words here', age_minutes=600)
    write_doc('Newer.txt', 'one two three four five', age_minutes=60)
    d = Device()
    check('Files' in d.rows() and 'Open a file' not in d.rows(), "home menu has Files instead of Open a file")
    d.choose('Files')
    check(d.menu.title == 'Files' and d.rows()[1:3] == ['Newer', 'Old'], "Files lists documents newest first: %s" % d.rows())
    check(d.selected() == 'Newer', "the newest document is selected")
    check(all(i['detail'] for i in d.menu.menu_items[1:3]), "each document shows when it was saved")

    d.key('enter')
    check(d.menu.title == 'Newer' and d.rows()[:5] == ['<- Back', 'Open', 'Read', 'Rename', 'Archive'],
          "a document offers Open, Read, Rename, Archive")
    check(any('5 words' in r for r in d.rows()), "the document screen shows its word count")

    # Read: page through, then back
    long_text = '\n'.join('line %d' % n for n in range(30))
    write_doc('Newer.txt', long_text, age_minutes=60)
    d.choose('Read')
    check(d.zw.reader is not None and d.zw.reader_pages() == 3, "Read shows the document in pages (%d)" % d.zw.reader_pages())
    d.key('right')
    d.key('right')
    d.key('right')
    check(d.zw.reader['page'] == 2, "Right turns pages and stops at the last")
    d.key('left')
    check(d.zw.reader['page'] == 1, "Left goes back a page")
    d.key('esc')
    check(d.zw.reader is None and d.menu.title == 'Newer', "Esc leaves Read, back on the document")

    # Rename
    d.choose('Rename')
    check(d.menu.inputMode and d.menu.input_content == 'Newer', "Rename offers the current name")
    for _ in range(5):
        d.key('backspace')
    d.type('Fresh Name')
    d.key('enter')
    check(Device.files() == ['Fresh Name.txt', 'Old.txt'] and d.menu.title == 'Fresh Name',
          "Rename renames the file (and can type spaces)")
    d.choose('Rename')
    for _ in range(10):
        d.key('backspace')
    d.type('Old')
    d.key('enter')
    check(d.menu.title == 'Replace Old?' and d.selected() == 'No, keep both', "renaming onto an existing name asks first")
    d.choose('Yes, replace it')
    check(Device.files() == ['Old.txt'] and os.listdir(zerowriter.ARCHIVE_DIR) == ['Old.txt'],
          "replacing moves the other document to the Archive")

    # Archive from the document screen
    d.choose('Archive')
    check(d.menu.title == 'Archive Old?' and d.selected() == 'No, keep it', "Archive asks first, No selected")
    d.choose('Yes, archive it')
    check(Device.files() == [] and d.menu.title == 'Files', "Yes archives it, back to Files")
    archived = os.listdir(zerowriter.ARCHIVE_DIR)
    check('Old.txt' in archived and len(archived) == 2,
          "an archived copy with the same name isn't overwritten: %s" % archived)
    check(d.rows()[-1] == 'Archive', "Files shows Archive when it has documents")

    # Restore
    d.choose('Archive')
    check(d.menu.title == 'Archive' and len(d.rows()) == 3, "Archive lists archived documents")
    d.key('enter')                                 # the newest: the timestamped copy
    d.choose('Restore')
    check(Device.files() == ['Old.txt'] and d.menu.title == 'Files',
          "Restore brings it back under its original name: %s" % Device.files())
    d.choose('Archive')
    d.choose('Old')
    d.choose('Restore')
    check(sorted(Device.files()) == ['Old (2).txt', 'Old.txt'], "restoring onto a taken name adds (2): %s" % Device.files())

    # Ctrl+Backspace in the list asks instead of archiving at once
    d.zw.show_files(select='Old.txt')
    d.ctrl('backspace')
    check(d.menu.title == 'Archive Old?' and 'Old.txt' in Device.files(), "Ctrl+Backspace in Files asks first")
    d.choose('No, keep it')
    check(d.menu.title == 'Old' and 'Old.txt' in Device.files(), "No keeps it")


def test_files_open_and_current():
    fresh()
    write_doc('Letter.txt', 'dear you', age_minutes=5)
    d = Device()
    d.key('esc')
    d.type('unsaved thoughts')
    d.key('esc')                                   # editor -> home
    d.choose('Files')
    d.choose('Letter')
    d.choose('Open')
    check(d.prompt() == ('Name this one first:', ''), "opening over unsaved text asks to name it first")
    d.type('Thoughts')
    d.key('enter')
    check(d.current == 'Letter.txt' and d.zw.previous_lines == ['dear you']
          and Device.body('Thoughts.txt') == 'unsaved thoughts', "then it saves that and opens the document")
    d.key('esc')
    d.choose('Files')
    check([i['detail'] for i in d.menu.menu_items if i['data'] == 'Letter.txt'] == ['open'],
          "the open document is marked open")
    d.choose('Letter')
    d.choose('Rename')
    for _ in range(6):
        d.key('backspace')
    d.type('Note')
    d.key('enter')
    check(d.current == 'Note.txt', "renaming the open document keeps it open under the new name")
    d.key('esc')                                   # Files -> editor
    d.ctrl('s')
    check(d.prompt() is None and Device.body('Note.txt') == 'dear you', "Ctrl+S then saves to the renamed file")
    d.zw.save_as()
    d.zw.loop()
    for _ in range(4):
        d.key('backspace')
    d.type('Thoughts')
    d.key('enter')
    d.key('y')
    check(d.current == 'Thoughts.txt' and Device.body('Thoughts.txt') == 'dear you'
          and 'Thoughts.txt' in os.listdir(zerowriter.ARCHIVE_DIR),
          "Save as onto an existing name keeps the old one in the Archive")



# ---------------------------------------------------------------- Google Drive

import base64 as _b64
import json as _json
import urllib.parse as _up


class FakeGoogle:
    """Just enough of Google's sign-in and Drive API, in memory."""

    EMAIL = 'writer@example.com'

    def __init__(self):
        self.files = {}           # id -> {name, mimeType, parents, text, modifiedTime, trashed}
        self.approved = False     # the person entered the code
        self.denied = False
        self.offline = False
        self.refresh_ok = True
        self.revoked = []
        self.calls = []
        self._n = 0

    def _id(self):
        self._n += 1
        return 'id%d' % self._n

    def _touch(self, f):
        self._n += 1
        f['modifiedTime'] = '2026-12-25T10:%05d' % self._n

    def edit(self, file_id, text):            # as if edited in Google Docs
        self.files[file_id]['text'] = text
        self._touch(self.files[file_id])

    def named(self, name, folder=None):
        found = [i for i, f in self.files.items() if f['name'] == name and not f['trashed']
                 and (folder is None or folder in f['parents'])]
        return found[0] if len(found) == 1 else (found or None)

    def __call__(self, method, url, data=None, headers=None, timeout=30):
        if self.offline:
            raise gdrive.Offline('no network')
        headers = headers or {}
        parsed = _up.urlparse(url)
        query = dict(_up.parse_qsl(parsed.query))
        path = parsed.path
        self.calls.append((method, path))
        reply = lambda status, obj: (status, _json.dumps(obj).encode())
        if url == gdrive.DEVICE_CODE_URL:
            return reply(200, {'device_code': 'dev-code', 'user_code': 'ABC-DEF-GHIJ',
                               'expires_in': 1800, 'interval': 0.01,
                               'verification_url': 'https://www.google.com/device'})
        if url == gdrive.TOKEN_URL:
            form = dict(_up.parse_qsl(data.decode()))
            if form['grant_type'] == 'refresh_token':
                if self.refresh_ok:
                    return reply(200, {'access_token': 'at2', 'expires_in': 3600})
                return reply(400, {'error': 'invalid_grant'})
            if self.denied:
                return reply(403, {'error': 'access_denied'})
            if not self.approved:
                return reply(428, {'error': 'authorization_pending'})
            payload = _b64.urlsafe_b64encode(_json.dumps({'email': self.EMAIL}).encode()).decode().rstrip('=')
            return reply(200, {'access_token': 'at1', 'expires_in': 3600, 'refresh_token': 'rt',
                               'id_token': 'x.%s.y' % payload})
        if url.startswith(gdrive.REVOKE_URL):
            self.revoked.append(dict(_up.parse_qsl(data.decode()))['token'])
            return reply(200, {})
        if not headers.get('Authorization', '').startswith('Bearer '):
            return reply(401, {})
        if path == '/upload/drive/v3/files' and method == 'POST':
            boundary = headers['Content-Type'].split('boundary=')[1]
            parts = data.decode().split('--' + boundary)
            meta = _json.loads(parts[1].split('\r\n\r\n', 1)[1].rsplit('\r\n', 1)[0])
            text = parts[2].split('\r\n\r\n', 1)[1].rsplit('\r\n', 1)[0]
            fid = self._id()
            self.files[fid] = {'name': meta['name'], 'mimeType': meta['mimeType'],
                               'parents': meta.get('parents', []), 'text': text, 'trashed': False}
            self._touch(self.files[fid])
            return reply(200, {'id': fid, 'modifiedTime': self.files[fid]['modifiedTime']})
        if path.startswith('/upload/drive/v3/files/') and method == 'PATCH':
            f = self.files[path.rsplit('/', 1)[1]]
            f['text'] = data.decode()
            self._touch(f)
            return reply(200, {'id': path.rsplit('/', 1)[1], 'modifiedTime': f['modifiedTime']})
        if path == '/drive/v3/files' and method == 'POST':
            meta = _json.loads(data)
            fid = self._id()
            self.files[fid] = {'name': meta['name'], 'mimeType': meta['mimeType'],
                               'parents': meta.get('parents', []), 'text': '', 'trashed': False}
            self._touch(self.files[fid])
            return reply(200, {'id': fid})
        if path.startswith('/drive/v3/files/'):
            rest = path[len('/drive/v3/files/'):]
            fid, _, action = rest.partition('/')
            f = self.files.get(fid)
            if f is None:
                return reply(404, {'error': {'code': 404}})
            if action == 'export':
                return 200, ('\ufeff' + f['text'].replace('\n', '\r\n')).encode()
            if method == 'GET':
                return reply(200, {'id': fid, 'name': f['name'], 'modifiedTime': f['modifiedTime'],
                                   'trashed': f['trashed'], 'parents': f['parents']})
            if method == 'PATCH':
                changes = _json.loads(data or b'{}')
                if 'name' in changes:
                    f['name'] = changes['name']
                    self._touch(f)
                if 'addParents' in query:
                    f['parents'] = [p for p in f['parents'] if p != query.get('removeParents')]
                    f['parents'].append(query['addParents'])
                return reply(200, {'id': fid, 'modifiedTime': f['modifiedTime']})
        return reply(400, {'error': 'unexpected %s %s' % (method, path)})


def write_client():
    with open(os.path.join(CONFIG, 'google_client.json'), 'w') as f:
        _json.dump({'installed': {'client_id': 'test-id', 'client_secret': 'test-secret'}}, f)


def wait_for(condition, seconds=3):
    end = time.time() + seconds
    while time.time() < end:
        if condition():
            return True
        time.sleep(0.01)
    return condition()


def connected_device(google):
    # A device signed in to the fake Google, the way the menu does it
    write_client()
    d = Device(google=google)
    google.approved = True
    d.choose('Google Drive')
    d.choose('Connect')
    wait_for(lambda: d.zw.drive.connected())
    d.zw.drive_done_at = time.time() - 10
    d.zw.loop()
    return d


def test_google_drive_menu_and_sign_in():
    fresh()
    d = Device()
    check(not any(r.startswith('Google Drive') for r in d.rows()),
          "no Google Drive row on a device without a sign-in ID")

    write_client()
    g = FakeGoogle()
    d = Device(google=g)
    rows = d.rows()
    check('Google Drive' in rows and rows.index('Google Drive') == rows.index('Help') - 1,
          "home menu has Google Drive above Help and Power off")
    check([i['detail'] for i in d.menu.menu_items if i['text'] == 'Google Drive'] == ['Off'],
          "the row says Off before connecting")
    d.choose('Google Drive')
    check(d.menu.title == 'Google Drive' and d.selected() == 'Connect', "Google Drive offers Connect")

    d.choose('Connect')
    check(wait_for(lambda: (d.zw.drive.signin or {}).get('state') == 'code'), "Connect gets a code from Google")
    d.zw.loop()
    check(d.zw.drive_screen and d.zw.drive.signin['user_code'] == 'ABC-DEF-GHIJ',
          "the screen shows the code to enter at google.com/device")
    d.key('a')
    check(d.zw.drive_screen, "other keys don't leave the sign-in screen")
    d.key('esc')
    check(not d.zw.drive_screen and d.menu.title == 'Google Drive' and not d.zw.drive.connected(),
          "Esc cancels and returns to the Google Drive menu")
    time.sleep(0.1)
    check(not d.zw.drive.connected(), "a cancelled sign-in doesn't connect later")

    g.denied = True
    d.choose('Connect')
    check(wait_for(lambda: (d.zw.drive.signin or {}).get('state') == 'denied'), "declining on the phone is reported")
    g.denied = False
    g.approved = True
    d.key('enter')
    check(wait_for(lambda: d.zw.drive.connected()), "Enter tries again; approving connects")
    d.zw.loop()
    check(d.zw.drive_screen and d.zw.drive.signin['state'] == 'connected', "the screen says Connected")
    token_file = os.path.join(CONFIG, 'google_token.json')
    check(os.path.exists(token_file) and oct(os.stat(token_file).st_mode & 0o777) == '0o600',
          "the sign-in is saved, readable only by its owner")
    d.zw.drive_done_at = time.time() - 10
    d.zw.loop()
    check(not d.zw.drive_screen and d.rows()[1:3] == ['Sync now', 'Disconnect'],
          "then it returns to the menu: Sync now, Disconnect")
    check(any('writer@example.com' in r for r in d.rows()), "the menu shows which account is connected")

    d.choose('Disconnect')
    check(d.menu.title == 'Disconnect Google Drive?' and d.selected() == 'No, stay connected',
          "Disconnect asks first, No selected")
    d.choose('Yes, disconnect')
    d.zw.drive.revoker.join(3)
    check(not d.zw.drive.connected() and not os.path.exists(token_file) and g.revoked == ['rt'],
          "Disconnect forgets the account here and cancels it with Google")
    check(d.selected() == 'Connect', "back on Connect")


def test_google_drive_sync():
    fresh()
    g = FakeGoogle()
    d = connected_device(g)
    drive = d.zw.drive
    write_doc('Story.txt', 'hello\n')
    write_doc('Shopping.txt', 'eggs\n')
    check(drive.sync(), "sync finishes")
    folder = g.named('ZeroWriter')
    story = g.named('Story', folder)
    check(isinstance(folder, str) and g.files[folder]['mimeType'] == gdrive.FOLDER_MIME,
          "it makes a ZeroWriter folder")
    check(isinstance(story, str) and g.files[story]['mimeType'] == gdrive.DOC_MIME
          and g.files[story]['text'] == 'hello\n', "documents go up as Google Docs in that folder")
    check(isinstance(g.named('Shopping', folder), str), "every document goes up")

    count = len(g.files)
    check(drive.sync() and len(g.files) == count, "syncing again adds nothing")
    write_doc('Story.txt', 'hello again\n')
    drive.sync()
    check(g.files[story]['text'] == 'hello again\n' and len(g.files) == count,
          "a change on the device updates the same Google Doc")

    g.edit(story, 'edited on my phone\nsecond line\n')
    drive.sync()
    check(Device.body('Story.txt') == 'edited on my phone / second line', "a change in Drive comes down")
    with open(os.path.join(DATA, 'Story.txt')) as f:
        check('\r' not in f.read(), "it comes down as plain text with normal line endings")

    write_doc('Story.txt', 'device version\n')
    g.edit(story, 'phone version\n')
    drive.sync()
    check(Device.body('Story.txt') == 'device version' and g.files[story]['text'] == 'device version\n',
          "changed in both places: the device's version is kept")
    check(Device.body('Story (from Drive).txt') == 'phone version'
          and isinstance(g.named('Story (from Drive)', folder), str),
          "and the Drive version is kept as its own document")

    d.zw.rename_document('Story.txt', 'Tale.txt')
    drive.sync()
    check(g.files[story]['name'] == 'Tale' and len(g.files) == count + 1,
          "renaming on the device renames the same Google Doc")

    d.zw.archive_document('Tale.txt')
    drive.sync()
    archive = g.named('Archive', folder)
    check(isinstance(archive, str) and g.files[story]['parents'] == [archive] and not g.files[story]['trashed'],
          "archiving moves the Google Doc to ZeroWriter/Archive")

    shopping = g.named('Shopping', folder)
    g.files[shopping]['trashed'] = True
    drive.sync()
    again = g.named('Shopping', folder)
    check(isinstance(again, str) and again != shopping and Device.body('Shopping.txt') == 'eggs',
          "a document removed from Drive is uploaded again from the device")

    d.key('esc')
    d.zw.menu = d.zw.home_menu
    d.zw.populate_main_menu()
    detail = [i['detail'] for i in d.zw.home_menu.menu_items if i['text'] == 'Google Drive'][0]
    check(detail.endswith(('am', 'pm')), "the home row shows when it last synced (%s)" % detail)
    d.zw.show_files()
    d.choose('Shopping')
    check(any('In Google Drive' in r for r in d.rows()), "Files says a document is in Google Drive")

    g.offline = True
    check(not drive.sync() and d.zw.drive_label() == 'No Wi-Fi', "without internet it waits (No Wi-Fi)")
    g.offline = False

    g.refresh_ok = False
    drive.token['expires_at'] = 0
    check(not drive.sync() and d.zw.drive_label() == 'Sign in' and not drive.connected(),
          "if access is removed in the Google account, it asks to sign in again")
    d.zw.show_drive()
    check(d.selected() == 'Connect' and any('disconnected' in r for r in d.rows()),
          "the Google Drive menu explains and offers Connect")


def test_google_drive_open_document():
    fresh()
    g = FakeGoogle()
    d = connected_device(g)
    drive = d.zw.drive
    write_doc('Letter.txt', 'dear you\n')
    drive.sync()
    letter = g.named('Letter')
    d.zw.open_document('Letter.txt')
    d.zw.hide_menu()
    d.zw.last_key_time = time.time() - 60
    g.edit(letter, 'dear you\nfrom the phone\n')
    drive.sync()
    check(d.zw.previous_lines == ['dear you', 'from the phone'] and Device.body('Letter.txt') == 'dear you / from the phone',
          "the open document, with nothing unsaved, shows the Drive change")

    d.type('not saved yet')
    g.edit(letter, 'phone again\n')
    drive.sync()
    check(d.zw.input_content == 'not saved yet' and Device.body('Letter.txt') == 'dear you / from the phone',
          "with unsaved typing, the open document isn't touched")
    check(Device.body('Letter (from Drive).txt') == 'phone again', "and the Drive change is kept as its own document")
    d.key('enter')
    d.ctrl('s')
    drive.sync()
    check(g.files[letter]['text'] == 'dear you\nfrom the phone\nnot saved yet\n', "Ctrl+S then sends the device's text up")


def test_power_off_is_stubbed():
    fresh()
    d = Device()
    d.choose('Power off')
    check(EVENTS and EVENTS[-1] == ('power_down',), "Power off is reached through the menu (stubbed in tests)")


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith('test_')]
    try:
        for test in tests:
            print('--', test.__name__)
            try:
                test()
            except Exception:
                traceback.print_exc()
                RESULTS.append((False, test.__name__ + ' crashed'))
    finally:
        shutil.rmtree(DATA, ignore_errors=True)
        shutil.rmtree(CONFIG, ignore_errors=True)
    failed = [d for ok, d in RESULTS if not ok]
    print('\n%d checks, %d failed' % (len(RESULTS), len(failed)))
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
