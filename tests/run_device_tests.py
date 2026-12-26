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
os.environ['ZEROWRITER_DATA_DIR'] = DATA      # must be set before importing zerowriter
os.chdir(APP)                                 # fonts are loaded by relative path
sys.path.insert(0, APP)

import zerowriter                             # noqa: E402
from zerowriter import ZeroWriter             # noqa: E402

assert zerowriter.DATA_DIR == DATA, "tests must not use the real data folder"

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

    def __init__(self, keyboards=('Test Keyboard',), paired=()):
        self.kb = FakeKeyboard(keyboards)
        self.pairer = FakePairer(paired)
        zw = ZeroWriter()
        zw.epd = FakeEPD()
        zw.keyboard = self.kb
        zw.pairer = self.pairer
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
    for entry in os.listdir(DATA):
        path = os.path.join(DATA, entry)
        shutil.rmtree(path) if os.path.isdir(path) else os.remove(path)
    EVENTS.clear()


# ---------------------------------------------------------------- checks

RESULTS = []

def check(condition, description):
    RESULTS.append((bool(condition), description))
    print(('PASS ' if condition else 'FAIL ') + description)


def test_home_menu():
    fresh()
    d = Device()
    rows = d.rows()
    for expected in ('Write', 'New document', 'Save as...', 'Wi-Fi: TestNet',
                     'Keyboard: Test Keyboard', 'Power off'):
        check(expected in rows, "home menu has %r" % expected)
    check(d.zw.menu_mode and d.selected() == 'Write', "starts on the home menu with Write selected")
    for _ in range(4):
        d.key('down')
    check(d.selected() == 'Wi-Fi: TestNet', "arrow keys skip the blank row")
    d.zw.menu.selected_item = 0
    d.key('enter')
    check(not d.zw.menu_mode, "Write opens the editor")
    d.key('esc')
    check(d.zw.menu_mode and d.zw.menu is d.zw.home_menu and d.selected() == 'Write',
          "Esc returns to the home menu with Write selected")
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
    failed = [d for ok, d in RESULTS if not ok]
    print('\n%d checks, %d failed' % (len(RESULTS), len(failed)))
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
