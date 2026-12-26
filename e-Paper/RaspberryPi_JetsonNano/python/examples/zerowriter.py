import time
import keymaps
import qrcode
import socket
import shutil
import signal
import os
import re
import subprocess
import threading
import functools

from gmailhandle import GmailCredentials
from PIL import Image, ImageDraw, ImageFont

delay = .100 #standard delay v2.2, 2.1 can use 0
font24 = ImageFont.truetype('Courier Prime.ttf', 18)
code_font = ImageFont.truetype('Courier Prime.ttf', 44)   # pairing codes
hint_font = ImageFont.truetype('Courier Prime.ttf', 14)   # "Ctrl+H for help" while writing

# With no keyboard connected this long after start-up, show the
# "Connect a keyboard" screen. Gives a trusted keyboard that's already awake
# time to reconnect on its own first.
KEYBOARD_GRACE_SECONDS = 8

def wrap_text(draw, text, font, width):
    # Split text into lines that fit in width pixels, breaking at spaces
    if draw.textlength(text, font=font) <= width:
        return [text]
    lines, line = [], ""
    for word in text.split(" "):
        candidate = (line + " " + word) if line else word
        if line and draw.textlength(candidate, font=font) > width:
            lines.append(line)
            line = word
        else:
            line = candidate
    return lines + [line]

# Where documents live. ZEROWRITER_DATA_DIR overrides it (the tests use a
# temporary folder so they never touch real writing).
def fit_text(draw, text, width, font=None):
    # Shorten text with "..." so it fits in width pixels
    font = font or font24
    if draw.textlength(text, font=font) <= width:
        return text
    while text and draw.textlength(text + "...", font=font) > width:
        text = text[:-1]
    return text.rstrip() + "..."

DATA_DIR = (os.environ.get('ZEROWRITER_DATA_DIR')
            or os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data'))
CURRENT_MARKER = os.path.join(DATA_DIR, '.current')   # name of the open document
ARCHIVE_DIR = os.path.join(DATA_DIR, 'archive')
# Per-device settings and sign-ins; git ignores it
CONFIG_DIR = (os.environ.get('ZEROWRITER_CONFIG_DIR')
              or os.path.join(os.path.dirname(os.path.abspath(__file__)), 'config'))

def clean_filename(raw):
    # Turn what was typed into a safe file name (without .txt), or "" if
    # nothing usable is left. Keeps letters, digits, spaces and - _ ( ) , . '
    name = raw.strip()
    if name.lower().endswith('.txt'):
        name = name[:-4]
    name = re.sub(r"[^A-Za-z0-9 _\-().,']", "", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    return name[:40]

# Key handlers run on the keyboard thread and redraw the screen directly,
# while the main loop redraws too. Only one may draw and send to the panel
# at a time, or the image and the SPI transfer get interleaved.
display_lock = threading.RLock()

def with_display_lock(method):
    @functools.wraps(method)
    def wrapper(*args, **kwargs):
        with display_lock:
            return method(*args, **kwargs)
    return wrapper

class Menu:
    def __init__(self, display_draw, epd, display_image, title=None):
        self.display_draw = display_draw
        self.epd = epd
        self.display_image = display_image
        self.title = title
        self.menu_items = []
        self.selected_item = 0
        self.inputMode = False
        self.input_content = ""
        self.cursor_position = 0
        self.screenupdating = False
        self.inputlabel = "input"
        self.drawn_input = None   # input line as last drawn
        self.ending_content=""

    def addItem(self, text, action, callback, selectable=True, detail="", data=None):
        # selectable=False: an information row the selection skips over.
        # detail: short text shown right-aligned (e.g. a date). data: anything
        # the caller wants back for this row (e.g. a file name).
        self.menu_items.append({'text': text, 'action': action, 'callback': callback,
                                'selectable': selectable and text != "",
                                'detail': detail, 'data': data})

    def addInfo(self, text, width=360):
        # Add text as unselectable rows, wrapped to fit
        for line in wrap_text(self.display_draw, text, font24, width):
            self.addItem(line, None, None, selectable=False)

    def _step(self, direction):
        # Move the selection, skipping blank spacer rows and information rows
        count = len(self.menu_items)
        for _ in range(count):
            self.selected_item = (self.selected_item + direction) % count
            if self.menu_items[self.selected_item]['selectable']:
                break

    def up(self):
        self._step(-1)
        self.display()
        time.sleep(delay)

    def down(self):
        self._step(1)
        self.display()
        time.sleep(delay)

    def select(self):
        item = self.menu_items[self.selected_item]
        if item['selectable'] and item['action']:
            item['action']()

    @with_display_lock
    def display(self):

        self.display_draw.rectangle((0, 0, 400, 300), fill=255)
        y_position = 10
        visible_rows = 10

        if self.title:
            self.display_draw.text((10, 8), fit_text(self.display_draw, self.title, 380), font=font24, fill=0)
            self.display_draw.line((10, 34, 390, 34), fill=0)
            y_position = 44
            visible_rows = 8

        # Keep the selection in view, scrolling once it passes the middle row
        start_index = max(0, min(self.selected_item - visible_rows // 2,
                                 len(self.menu_items) - visible_rows))
        end_index = min(len(self.menu_items), start_index + visible_rows)
        
        # Iterate over the range of menu items to display
        for index in range(start_index, end_index):
            prefix = self.selected_item == index and "> " or "  "  # Prefix for selected item
            item = self.menu_items[index]
            room = 380
            if item['detail']:
                detail_width = self.display_draw.textlength(item['detail'], font=font24)
                self.display_draw.text((390 - detail_width, y_position), item['detail'], font=font24, fill=0)
                room -= detail_width + 12
            item_text = fit_text(self.display_draw, prefix + item['text'], room)
            self.display_draw.text((10, y_position), item_text, font=font24, fill=0)
            y_position += 30  # Increment Y position for next menu item

        partial_buffer = self.epd.getbuffer(self.display_image)
        self.epd.display_Partial(partial_buffer)
        time.sleep(delay)

    def save_as(self):
        self.ending_content=""
        self.getInput("File Name", self.input_content)

    def get_gmail_id(self):
        self.ending_content="@gmail.com"
        self.getInput("ID", self.input_content)

    def get_gmail_pass(self):
        self.ending_content=""
        self.getInput("PW", self.input_content)

    def delete_file(self):
        self.ending_content=""
        self.getInput("'delete' to confirm", self.input_content)

    def request_network_pw(self):
        self.ending_content=""
        self.getInput("PW", self.input_content)
        return

    @with_display_lock
    def partial_update(self):
        temp_content = self.inputlabel + ": " + self.input_content + self.ending_content
        if temp_content == self.drawn_input:
            return          # unchanged: the main loop calls this continuously
        self.drawn_input = temp_content
        # Cursor after the typed text; trim the start of long input to keep the end in view
        typed = self.input_content
        temp_content = self.inputlabel + ": " + typed + "|" + self.ending_content
        while typed and self.display_draw.textlength(temp_content, font=font24) > 380:
            typed = typed[1:]
            temp_content = self.inputlabel + ": " + typed + "|" + self.ending_content
        self.display_draw.rectangle((0, 270, 400, 300), fill=255)  # Clear display
        # Draw input line text
        self.display_draw.text((10, 270), str(temp_content), font=font24, fill=0)        
        partial_buffer = self.epd.getbuffer(self.display_image)
        self.epd.display_Partial(partial_buffer)
        time.sleep(delay)

    def getInput(self, prompt, callback):
        self.drawn_input = None
        self.inputMode = True
        self.input_content = ""
        self.cursor_position = 0
        self.inputlabel = prompt

    def cleanupInput(self):
        self.inputMode = False
        self.input_content=""
        time.sleep(delay) 
        self.display()

    @with_display_lock
    def consolemsg(self, text):
        time.sleep(delay)
        self.display_draw.rectangle((0, 0, 400, 300), fill=255)  # Clear display
        temp_content = text
        # Draw input line text
        self.display_draw.text((0, 150), str(temp_content), font=font24, fill=0)        
        partial_buffer = self.epd.getbuffer(self.display_image)
        self.epd.display_Partial(partial_buffer)
        time.sleep(2)
        self.display_draw.rectangle((0, 0, 400, 300), fill=255)  # Clear display
        partial_buffer = self.epd.getbuffer(self.display_image)
        self.epd.display_Partial(partial_buffer)
        time.sleep(delay)

class ZeroWriter:
    def __init__(self):
        self.epd = None
        self.display_image = None
        self.display_draw = None
        self.display_updating = False
        self.cursor_position = 0
        self.text_content = ""
        self.input_content = ""
        self.previous_lines = []
        self.needs_display_update = False
        self.chars_per_line = 32
        self.lines_on_screen = 11     # the top row shows "Ctrl+H for help"
        self.font_size = 18
        self.line_spacing = 22
        self.scrollindex = 1
        self.console_message = ""
        self.typing_last_time = 0
        self.updating_input_area = False
        self.control_active = False
        self.shift_active = False
        self.menu_mode = False
        self.menu = None
        self.manual_network=""
        self.parent_menu = None # used to store the menu that was open before the load menu was opened
        self.server_address = "not active"
        self.cache_file_path = os.path.join(DATA_DIR, 'cache.txt')
        self.doReset = False
        self.home_menu = None         # the top-level menu (set in initialize)
        self.home_status = None       # (wifi, keyboard) shown on it
        self.last_status_check = 0
        self.last_key_time = 0
        self.pairer = None            # btpair.KeyboardPairer, set by main.py if Bluetooth works
        self.pair_screen = False      # "Connect a keyboard" screen is showing
        self.pair_status = {'state': 'idle'}
        self.pair_dirty = False       # pair_status changed; redraw the screen
        self.had_keyboard = False     # a keyboard has connected since start-up
        self.ignore_keyboards_until = 0  # after forgetting the keyboard in use
        self.pair_manual = False      # pairing screen opened from the Keyboards menu
        self.pair_done_at = None      # when a manual pairing finished
        self.started_at = time.time()
        self.current_file = None      # path of the open document; None until it's named
        self.prompt = None            # one-line question at the bottom of the editor
        self.reader = None            # Read view of a document, when open
        self.files_view = None        # which Files screen is showing
        self.files_lock = threading.RLock()   # document files: shared with the Drive sync
        self.drive = None             # gdrive.GoogleDrive, set by main.py if this device has a sign-in ID
        self.drive_screen = False     # "Connect Google Drive" screen is showing
        self.drive_dirty = False      # sign-in progress changed; redraw that screen
        self.drive_done_at = None     # when sign-in finished
        self.drive_menu_dirty = False # sync status changed; redraw the Google Drive menu
        self.drive_view = None        # which Google Drive screen is showing
        self.prompt_dirty = False

    def initialize(self):
        self.epd.init()
        self.epd.Clear()
        self.display_image = Image.new('1', (self.epd.width, self.epd.height), 255)
        self.display_draw = ImageDraw.Draw(self.display_image)
        self.last_display_update = time.time()

        #comment these two lines if you want to keep terminal interupts
        #signal.signal(signal.SIGINT, signal.SIG_IGN)
        #signal.signal(signal.SIGTSTP, signal.SIG_IGN)

        # The file server shares data/ with anyone on the network, so it no
        # longer starts automatically. start_server() is kept for an opt-in later.

        self.keyboard.on_press(self.handle_key_press, suppress=True) #handles modifiers and shortcuts
        self.keyboard.on_release(self.handle_key_up, suppress=True)

        self.menu = Menu(self.display_draw, self.epd, self.display_image, title="ZeroWriter")
        self.home_menu = self.menu
        self.populate_main_menu()

        self.files_menu = Menu(self.display_draw, self.epd, self.display_image, title="Files")

        self.networks_menu = Menu(self.display_draw, self.epd, self.display_image, title="Wi-Fi")
        self.keyboards_menu = Menu(self.display_draw, self.epd, self.display_image, title="Keyboards")
        self.drive_menu = Menu(self.display_draw, self.epd, self.display_image, title="Google Drive")
        self.help_menu = Menu(self.display_draw, self.epd, self.display_image, title="Help")
        self.populate_networks_menu()

        self.gmail_menu = Menu(self.display_draw, self.epd, self.display_image)
        self.populate_gmail_menu()

        #second init should catch if initial init has errors.
        time.sleep(.25)
        self.epd.init()
        self.epd.Clear()
        #self.check_nmcli()


    def get_ssid(self):
        # Name of the connected Wi-Fi network, or "Not connected".
        # Asks the Wi-Fi device for its connection, then that connection for
        # its SSID. (The scan list from `nmcli dev wifi` doesn't reliably mark
        # the active network, and connection names aren't always the SSID.)
        def nmcli(*args):
            return subprocess.run(['nmcli', '-t', *args], capture_output=True,
                                  text=True, timeout=5).stdout
        try:
            for line in nmcli('-f', 'TYPE,STATE,CONNECTION', 'device').splitlines():
                # -t output separates fields with ':' and escapes ':' in values as '\:'
                fields = [f.replace('\\:', ':') for f in re.split(r'(?<!\\):', line)]
                if len(fields) == 3 and fields[0] == 'wifi' and fields[1] == 'connected':
                    ssid = nmcli('-g', '802-11-wireless.ssid', 'connection', 'show',
                                 fields[2]).strip().replace('\\:', ':')
                    return ssid or fields[2]
        except Exception as e:
            print("error getting current SSID:", e)
        return "Not connected"

    def get_keyboard_label(self):
        # Name of the connected keyboard, or "None"
        connected = getattr(self.keyboard, 'connected_keyboards', None)
        if connected is None:
            return "Unknown"
        names = connected()
        return names[0] if names else "None"

    def start_server(self):
        try:
            print("starting data server...")
            current_directory = os.path.join(os.getcwd(),"data")
            subprocess.Popen(["python", "-m", "http.server", str(8000)], cwd=current_directory, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.server_address=str(socket.gethostname() + ".local:8000")
        except Exception as e:
            print("error starting server...")

    def show_networks_menu(self):
        self.parent_menu = self.menu
        self.populate_networks_menu()
        self.menu = self.networks_menu
        self.menu.display()

    def show_gmail_menu(self):
        self.parent_menu = self.menu
        self.populate_gmail_menu()
        self.menu = self.gmail_menu
        self.menu.display()

    def hide_child_menu(self):
        self.menu = self.parent_menu
        self.populate_main_menu()
        self.menu.display()

    def populate_main_menu(self):
        # Home menu: shown at boot and whenever Esc is pressed while writing.
        # Gmail, QR code and the file server are left out until they're
        # reworked (email is planned as "Email this" in the file menu).
        home = self.home_menu
        self.home_status = self.current_home_status()
        home.menu_items.clear()
        if self.current_file:
            write = "Continue editing " + os.path.basename(self.current_file)[:-4]
        elif self.has_content():
            write = "Continue editing (unsaved)"
        else:
            write = "Start writing"
        home.addItem(write, lambda: self.hide_menu(), None)
        home.addItem("New document", lambda: self.new_file(), None)
        home.addItem("Save as...", lambda: self.save_as(), None)
        home.addItem("Files", lambda: self.show_files(), None)
        home.addItem("", lambda: None, None)
        home.addItem("Wi-Fi: " + self.home_status[0], lambda: self.show_networks_menu(), None)
        home.addItem("Keyboard: " + self.home_status[1], lambda: self.show_keyboards_menu(), None)
        if self.drive:
            home.addItem("Google Drive", lambda: self.show_drive(), None, detail=self.home_status[2])
        home.addItem("Help", lambda: self.show_help(), None)
        home.addItem("Power off", self.power_down, None)

    def current_home_status(self):
        return (self.get_ssid(), self.get_keyboard_label(),
                self.drive_label() if self.drive else None)

    def refresh_home_status(self):
        # Wi-Fi and the keyboard often connect after the menu is drawn (at
        # boot, or when a Bluetooth keyboard wakes up). Redraw the home menu
        # when either changes; only while it's idle on screen.
        now = time.time()
        if (self.pair_screen or not self.menu_mode or self.menu is not self.home_menu
                or self.menu.inputMode
                or now - self.last_status_check < 5 or now - self.last_key_time < 2):
            return
        self.last_status_check = now
        if self.current_home_status() != self.home_status:
            selected = self.menu.selected_item
            self.populate_main_menu()
            self.menu.selected_item = selected
            self.menu.display()

    # ---- "Connect a keyboard" screen (automatic Bluetooth pairing) ----

    def on_pair_status(self, status):
        # Called from the Bluetooth thread; the main loop does the drawing
        self.pair_status = status
        self.pair_dirty = True

    def check_keyboard(self):
        # Automatic: show the pairing screen while no keyboard has connected
        # since start-up, and leave it as soon as one does. A keyboard that
        # drops out later (e.g. goes to sleep) doesn't bring the screen back:
        # the writing stays on screen and the keyboard reconnects on a key press.
        # Manual ("Pair a new keyboard"): a keyboard is already connected, so
        # stay until the new one has paired (or Esc).
        connected = getattr(self.keyboard, 'connected_keyboards', None)
        if connected is None or self.pairer is None:
            return
        have_keyboard = bool(connected())
        if have_keyboard and time.time() >= self.ignore_keyboards_until:
            self.had_keyboard = True
        if self.pair_screen:
            if self.pair_manual:
                if self.pair_status.get('state') == 'connected':
                    if self.pair_done_at is None:
                        self.pair_done_at = time.time()   # show "Connected" for a moment
                    elif time.time() - self.pair_done_at > 2:
                        self.end_pairing()
                        return
            elif have_keyboard:
                self.end_pairing()
                return
        elif (not have_keyboard and not self.had_keyboard
                and time.time() - self.started_at > KEYBOARD_GRACE_SECONDS):
            self.begin_pairing(manual=False)
        if self.pair_screen and self.pair_dirty:
            self.draw_pair_screen()

    def begin_pairing(self, manual):
        self.pair_screen = True
        self.pair_manual = manual
        self.pair_done_at = None
        self.pair_status = {'state': 'searching'}
        self.menu_mode = True            # keep the editor from drawing over it
        self.pair_dirty = True
        self.pairer.start_search()

    def end_pairing(self):
        manual = self.pair_manual
        self.pair_screen = False
        self.pair_manual = False
        self.pair_done_at = None
        self.pairer.stop_search()
        if manual:
            self.show_keyboards_list(selected=1)   # back on "Pair a new keyboard"
        else:
            self.show_menu()

    # ---- Keyboards menu (Bluetooth) ----

    def show_keyboards_menu(self):
        self.parent_menu = self.home_menu
        self.show_keyboards_list()

    def show_keyboards_list(self, selected=0):
        m = self.keyboards_menu
        m.title = "Keyboards"
        m.menu_items.clear()
        m.selected_item = selected
        m.addItem("<- Back", self.hide_child_menu, None)
        if self.pairer is None:
            m.addItem("", None, None)
            m.addInfo("Bluetooth isn't available, so keyboards can't be paired here.")
        else:
            m.addItem("Pair a new keyboard", lambda: self.begin_pairing(manual=True), None)
            m.addItem("", None, None)
            keyboards = self.pairer.keyboards()
            for kb in keyboards:
                label = kb['name'] + ("  (connected)" if kb['connected'] else "")
                m.addItem(label, lambda kb=kb: self.show_keyboard_detail(kb), None)
            if not keyboards:
                m.addInfo("No keyboards paired yet.")
        self.menu = m
        self.menu_mode = True
        m.display()

    def show_keyboard_detail(self, kb):
        m = self.keyboards_menu
        m.title = kb['name']
        m.menu_items.clear()
        m.selected_item = 0
        m.addItem("<- Back", self.show_keyboards_list, None)
        m.addItem("Forget this keyboard", lambda: self.confirm_forget(kb), None)
        m.addItem("", None, None)
        if kb['connected']:
            m.addInfo("Connected.")
        else:
            m.addInfo("Not connected. Press a key on it to wake it up.")
        m.display()

    def confirm_forget(self, kb):
        m = self.keyboards_menu
        m.title = "Forget %s?" % kb['name']
        m.menu_items.clear()
        m.selected_item = 0
        m.addItem("No, keep it", lambda: self.show_keyboard_detail(kb), None)
        m.addItem("Yes, forget it", lambda: self.forget_keyboard(kb), None)
        m.addItem("", None, None)
        if kb['connected']:
            m.addInfo("This is the keyboard you're using. To use it again, you'll need to pair it again.")
        else:
            m.addInfo("To use it again, you'll need to pair it again.")
        m.display()

    def forget_keyboard(self, kb):
        self.pairer.forget(kb['path'])
        if kb['connected']:
            # Probably the only keyboard: if none is left once it has gone,
            # bring up the pairing screen a few seconds from now.
            # (It stays listed for a moment while it disconnects; ignore that.)
            self.had_keyboard = False
            self.ignore_keyboards_until = time.time() + 3
            self.started_at = time.time() - KEYBOARD_GRACE_SECONDS + 4
        self.menu.consolemsg("Forgot %s." % kb['name'])
        self.show_keyboards_list()

    @with_display_lock
    def draw_pair_screen(self):
        self.pair_dirty = False
        status = self.pair_status
        state = status.get('state')
        name = status.get('name', 'keyboard')
        draw = self.display_draw
        draw.rectangle((0, 0, 400, 300), fill=255)
        draw.text((10, 8), "Connect a keyboard", font=font24, fill=0)
        draw.line((10, 34, 390, 34), fill=0)

        def paragraph(text, y, gap=6):
            for line in wrap_text(draw, text, font24, 380):
                draw.text((10, y), line, font=font24, fill=0)
                y += 22
            return y + gap

        def centered(text, y, font=font24):
            x = (400 - draw.textlength(text, font=font)) // 2
            draw.text((x, y), text, font=font, fill=0)

        if state == 'code':
            y = paragraph("Pairing with %s." % name, 48)
            y = paragraph("On the keyboard, type this code, then press Enter:", y)
            centered(status['code'], y + 10, code_font)
            entered = status.get('entered', 0)
            if entered:
                centered("%d of %d typed" % (entered, len(status['code'])), y + 70)
        else:
            paired = self.pairer.paired_keyboards()
            if self.pair_manual:
                y = paragraph("Turn on the new keyboard and put it in pairing mode.", 48)
                y = paragraph("Press Esc to cancel.", y)
            elif paired:
                y = paragraph("Press a key on your keyboard (%s) to wake it up." % paired[0], 48)
                y = paragraph("Or, to use a new keyboard, turn it on and put it in pairing mode.", y)
            else:
                y = paragraph("Turn on your Bluetooth keyboard and put it in pairing mode.", 48)
                y = paragraph("This is usually a Bluetooth or connect button you hold until a light blinks.", y)
            messages = {
                'pairing': "Connecting to %s..." % name,
                'connecting': "Connecting to %s..." % name,
                'connected': "Connected to %s." % name,
                'failed': "Couldn't connect to %s. Put it in pairing mode to try again." % name,
            }
            draw.line((10, 226, 390, 226), fill=0)
            paragraph(messages.get(state, "Looking for keyboards..."), 236)

        self.epd.display_Partial(self.epd.getbuffer(self.display_image))

    # ---- Google Drive ----
    #
    # gdrive.GoogleDrive does the syncing on its own thread; these screens
    # show its status and run the sign-in.

    def drive_label(self):
        # Short status for the home menu row
        st = self.drive.status()
        state = st['state']
        if state in ('off', 'unavailable'):
            return "Off"
        if state == 'signed_out':
            return "Sign in"
        if state == 'syncing':
            return "Syncing"
        if state == 'offline':
            return "No Wi-Fi"
        if state == 'error':
            return "Error"
        return self.short_date(st['last_sync']) if st.get('last_sync') else "On"

    def on_drive_status(self):
        # From the sync thread: the main loop redraws
        self.drive_menu_dirty = True

    def refresh_drive_menu(self):
        if (not self.drive_menu_dirty or not self.menu_mode or self.menu is not self.drive_menu
                or self.drive_screen or self.menu.inputMode or self.drive_view != 'main'
                or time.time() - self.last_key_time < 1):
            return
        self.drive_menu_dirty = False
        self.show_drive(selected=self.menu.selected_item)

    def show_drive(self, selected=None):
        self.parent_menu = self.home_menu
        self.drive_view = 'main'
        self.drive_menu_dirty = False
        m = self.drive_menu
        m.title = "Google Drive"
        m.menu_items.clear()
        m.addItem("<- Back", self.hide_child_menu, None)
        st = self.drive.status()
        if not self.drive.connected():
            m.addItem("Connect", lambda: self.begin_drive_signin(), None)
            m.addItem("", None, None)
            if st['state'] == 'signed_out':
                m.addInfo("Google Drive was disconnected. Connect again to keep syncing.")
            else:
                m.addInfo("Keeps your documents in a ZeroWriter folder in your Google Drive, "
                          "where you can read and edit them in Google Docs.")
            default = 1
        else:
            m.addItem("Sync now", lambda: self.drive_sync_now(), None)
            m.addItem("Disconnect", lambda: self.confirm_drive_disconnect(), None)
            m.addItem("", None, None)
            if self.drive.email():
                m.addInfo("Connected as %s." % self.drive.email())
            if st['state'] == 'syncing':
                m.addInfo("Syncing now...")
            elif st['state'] == 'offline':
                m.addInfo("Waiting for Wi-Fi.")
            elif st['state'] == 'error':
                m.addInfo("The last sync didn't finish. It will try again.")
            elif st.get('last_sync'):
                when = time.localtime(st['last_sync'])
                m.addInfo("Last synced %s." % (time.strftime('%b ', when) + str(when.tm_mday)
                          + time.strftime(', %I:%M %p', when).replace(' 0', ' ')))
            default = 1
        m.selected_item = selected if selected is not None and selected < len(m.menu_items) \
            and m.menu_items[selected]['selectable'] else default
        self.menu = m
        self.menu_mode = True
        m.display()

    def drive_sync_now(self):
        self.drive.request_sync(0)
        self.menu.consolemsg("Syncing...")

    def confirm_drive_disconnect(self):
        self.drive_view = 'confirm'
        m = self.drive_menu
        m.title = "Disconnect Google Drive?"
        m.menu_items.clear()
        m.addItem("No, stay connected", lambda: self.show_drive(), None)
        m.addItem("Yes, disconnect", lambda: self.disconnect_drive(), None)
        m.addItem("", None, None)
        m.addInfo("Your documents stay on this device and in your Google Drive. "
                  "This device just stops syncing them.")
        m.selected_item = 0
        m.display()

    def disconnect_drive(self):
        self.drive.disconnect()
        self.menu.consolemsg("Disconnected.")
        self.show_drive()

    def begin_drive_signin(self):
        self.drive_screen = True
        self.drive_done_at = None
        self.menu = self.drive_menu        # Esc comes back here
        self.menu_mode = True              # keep the editor from drawing over it
        self.drive_dirty = True
        self.drive.start_sign_in(self.on_drive_signin)

    def on_drive_signin(self, info):
        # From the sign-in thread
        if info.get('state') == 'connected':
            self.drive_done_at = time.time()
        self.drive_dirty = True

    def end_drive_signin(self):
        self.drive.cancel_sign_in()
        self.drive_screen = False
        self.drive_done_at = None
        self.show_drive()

    @with_display_lock
    def draw_drive_screen(self):
        self.drive_dirty = False
        info = self.drive.signin or {'state': 'requesting'}
        state = info.get('state')
        draw = self.display_draw
        draw.rectangle((0, 0, 400, 300), fill=255)
        draw.text((10, 8), "Connect Google Drive", font=font24, fill=0)
        draw.line((10, 34, 390, 34), fill=0)

        def paragraph(text, y, x=10, width=380, gap=6):
            for line in wrap_text(draw, text, font24, width):
                draw.text((x, y), line, font=font24, fill=0)
                y += 22
            return y + gap

        if state == 'code':
            y = paragraph("On your phone or computer, go to google.com/device and enter:", 46)
            code = info['user_code']
            x = (400 - draw.textlength(code, font=code_font)) // 2
            draw.text((x, y + 2), code, font=code_font, fill=0)
            qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_L, box_size=4, border=1)
            qr.add_data(info.get('verification_url') or 'https://www.google.com/device')
            qr.make(fit=True)
            image = qr.make_image(fill_color="black", back_color="white").get_image().convert('1')
            top = 300 - image.height - 6
            self.display_image.paste(image, (10, top))
            text_x = 10 + image.width + 14
            y = paragraph("Or scan this to open the page.", top + 4, x=text_x, width=390 - text_x)
            paragraph("Press Esc to cancel.", y, x=text_x, width=390 - text_x)
        else:
            messages = {
                'requesting': "Getting a code from Google...",
                'connected': "Connected%s. Your documents will start syncing now." % (
                    " as " + info['email'] if info.get('email') else ""),
                'offline': "Couldn't reach Google. Check that Wi-Fi is connected.",
                'denied': "Access wasn't allowed, so Google Drive isn't connected.",
                'expired': "The code expired before it was entered.",
                'error': "Something went wrong while connecting.",
            }
            y = paragraph(messages.get(state, messages['requesting']), 48)
            if state in ('offline', 'denied', 'expired', 'error'):
                y = paragraph("Press Enter to try again, or Esc to go back.", y + 10)
            elif state == 'requesting':
                paragraph("Press Esc to cancel.", y + 10)

        self.epd.display_Partial(self.epd.getbuffer(self.display_image))

    # ---- Help ----

    WRITING_KEYS = [
        "Ctrl+S     Save",
        "Ctrl+N     New document",
        "Esc        Menu",
        "Up, Down   Look back through",
        "           earlier pages",
        "Enter      Back to the end",
        "Ctrl+Bksp  Delete a word",
        "Ctrl+R     Refresh the screen",
        "Ctrl+H     This help",
        "",
        "Press Esc to go back.",
    ]

    def help_topics(self):
        topics = [
            ("Keys while writing", self.WRITING_KEYS),
            ("Writing and saving", [
                "Each line is kept automatically when you press Enter, so nothing is "
                "lost if the power goes out.",
                "",
                "To keep a document by name, press Ctrl+S. The first time, you'll be "
                "asked to name it. After that, Ctrl+S saves it again.",
                "",
                "New document (Ctrl+N) starts a blank page. If the one you're writing "
                "has no name yet, you'll be asked to name it first.",
                "",
                "Save as... saves the document under a new name.",
            ]),
            ("Files", [
                "Files lists your documents, newest first. Pick one to open it, read "
                "it without editing, rename it, or archive it.",
                "",
                "Archiving doesn't delete anything. Archived documents are under "
                "Archive at the bottom of Files; pick one and choose Restore to bring "
                "it back.",
            ]),
        ]
        if self.drive:
            topics.append(("Google Drive", [
                "Google Drive keeps a copy of your documents in a ZeroWriter folder in "
                "your Google Drive, as Google Docs. Change them there and the changes "
                "come back here.",
                "",
                "To connect, pick Google Drive in the menu, then Connect, and follow "
                "the steps on the screen.",
                "",
                "It syncs a few seconds after you save, and every 10 minutes. If a "
                "document was changed in both places, both versions are kept: the one "
                "from Drive is named \"(from Drive)\".",
                "",
                "Documents started in Google Drive don't come to this device. Start "
                "new documents here.",
            ]))
        topics += [
            ("Keyboards", [
                "The keyboard connects by Bluetooth. If it's asleep, press any key "
                "to wake it up.",
                "",
                "To add a keyboard, pick Keyboard in the menu, then Pair a new "
                "keyboard, and put the keyboard in pairing mode. To remove one, pick "
                "it and choose Forget.",
            ]),
            ("Wi-Fi", [
                "Wi-Fi is only needed for Google Drive. Pick Wi-Fi in the menu to see "
                "the networks nearby and connect to one.",
            ]),
            ("Turning it off", [
                "Pick Power off in the menu before unplugging. It saves your work first.",
                "",
                "When the screen says ZeroWriter is off, it's safe to unplug. To turn "
                "it on, plug it back in.",
            ]),
        ]
        return topics

    def show_help(self, selected=1):
        self.parent_menu = self.home_menu
        m = self.help_menu
        m.menu_items.clear()
        m.addItem("<- Back", self.hide_child_menu, None)
        for i, (title, lines) in enumerate(self.help_topics()):
            m.addItem(title, lambda t=title, l=lines, i=i: self.show_text(
                t, l, back=lambda: self.show_help(selected=i + 1)), None)
        m.selected_item = selected
        self.menu = m
        self.menu_mode = True
        m.display()

    def show_writing_help(self):
        # Ctrl+H while writing: the keys, then back to the page
        self.menu_mode = True              # keep the editor from drawing over it
        self.show_text("Keys while writing", self.WRITING_KEYS, back=self.close_writing_help)

    def close_writing_help(self):
        self.menu_mode = False
        self.needs_display_update = True

    # ---- Files ----
    #
    # Documents are plain .txt files in DATA_DIR; archived ones are in
    # DATA_DIR/archive. The Files screens reuse one Menu, repopulated per view.

    def list_documents(self, folder=None):
        # [(file name, modified time)], newest first, without the autosave
        folder = folder or DATA_DIR
        try:
            names = [f for f in os.listdir(folder) if f.endswith('.txt') and f != 'cache.txt'
                     and os.path.isfile(os.path.join(folder, f))]
        except OSError:
            return []
        docs = [(f, os.path.getmtime(os.path.join(folder, f))) for f in names]
        return sorted(docs, key=lambda d: d[1], reverse=True)

    @staticmethod
    def short_date(mtime):
        t = time.localtime(mtime)
        now = time.localtime()
        if t[:3] == now[:3]:
            return time.strftime('%I:%M %p', t).lstrip('0').lower()   # today: "9:26 pm"
        if t.tm_year == now.tm_year:
            return time.strftime('%b ', t) + str(t.tm_mday)             # "Dec 25"
        return time.strftime('%b %Y', t)                                # "Dec 2025"

    def describe_document(self, path):
        try:
            with open(path) as f:
                words = len(f.read().split())
            when = time.localtime(os.path.getmtime(path))
        except OSError:
            return "Can't read this document."
        saved = time.strftime('%b ', when) + str(when.tm_mday) + time.strftime(', %I:%M %p', when).replace(' 0', ' ')
        text = "Saved %s. %d word%s." % (saved, words, "" if words == 1 else "s")
        if path == self.current_file:
            text += " Open now."
        if self.drive and self.drive.connected() and os.path.basename(path) in self.drive.state['docs']:
            text += " In Google Drive."
        return text

    def show_files(self, select=None):
        self.parent_menu = self.home_menu
        self.files_view = 'list'
        m = self.files_menu
        m.title = "Files"
        m.menu_items.clear()
        m.addItem("<- Back", self.hide_child_menu, None)
        current = os.path.basename(self.current_file) if self.current_file else None
        docs = self.list_documents()
        for name, mtime in docs:
            detail = "open" if name == current else self.short_date(mtime)
            m.addItem(name[:-4], lambda n=name: self.show_document(n), None, detail=detail, data=name)
        if not docs:
            m.addItem("", None, None)
            m.addInfo("No saved documents yet. While writing, press Ctrl+S to save one.")
        archived = self.list_documents(ARCHIVE_DIR)
        if archived:
            m.addItem("", None, None)
            m.addItem("Archive", lambda: self.show_archive(), None, detail=str(len(archived)))
        rows = [i for i, item in enumerate(m.menu_items) if select and item['data'] == select]
        m.selected_item = rows[0] if rows else (1 if docs else 0)
        self.menu = m
        self.menu_mode = True
        m.display()

    def show_document(self, name):
        path = os.path.join(DATA_DIR, name)
        if not os.path.isfile(path):
            self.show_files()
            return
        self.files_view = 'document'
        m = self.files_menu
        m.title = name[:-4]
        m.menu_items.clear()
        m.addItem("<- Back", lambda: self.show_files(select=name), None)
        m.addItem("Open", lambda: self.open_file(name), None)
        m.addItem("Read", lambda: self.show_reader(path, back=lambda: self.show_document(name)), None)
        m.addItem("Rename", lambda: self.start_rename(name),
                  lambda: self.finish_rename(name, self.menu.input_content))
        m.addItem("Archive", lambda: self.confirm_archive(name), None)
        m.addItem("", None, None)
        m.addInfo(self.describe_document(path))
        m.selected_item = 1
        m.display()

    def confirm(self, title, no_label, on_no, yes_label, on_yes, info=None):
        # Two-choice question in the Files screens, with the safe answer selected
        self.files_view = 'confirm'
        m = self.files_menu
        m.title = title
        m.menu_items.clear()
        m.addItem(no_label, on_no, None)
        m.addItem(yes_label, on_yes, None)
        if info:
            m.addItem("", None, None)
            m.addInfo(info)
        m.selected_item = 0
        m.display()

    # Rename: typed with the menu's own input line, not the editor prompt
    def start_rename(self, name):
        self.menu.getInput("New name", None)
        self.menu.input_content = name[:-4]

    def finish_rename(self, name, raw):
        new = clean_filename(raw)
        if not new or new.lower() == "cache":
            self.menu.consolemsg("Please pick another name.")
            self.show_document(name)
            return
        new_name = new + ".txt"
        if new_name == name:
            self.show_document(name)
        elif os.path.exists(os.path.join(DATA_DIR, new_name)):
            self.confirm("Replace %s?" % new, "No, keep both", lambda: self.show_document(name),
                         "Yes, replace it", lambda: self.rename_document(name, new_name),
                         info="There's already a document called %s. It will be moved to the Archive." % new)
        else:
            self.rename_document(name, new_name)

    def rename_document(self, old_name, new_name):
        src = os.path.join(DATA_DIR, old_name)
        dst = os.path.join(DATA_DIR, new_name)
        try:
            if os.path.exists(dst):
                self.archive_document(new_name)        # replaced, but not lost
            os.rename(src, dst)
        except OSError as e:
            print("Rename failed:", e)
            self.menu.consolemsg("Couldn't rename it.")
            self.show_document(old_name)
            return
        if self.drive:
            self.drive.renamed(old_name, new_name)
        if self.current_file == src:
            self.set_current_file(dst)                 # keep writing in it
        self.menu.consolemsg("Renamed to %s." % new_name[:-4])
        self.show_document(new_name)

    # Archive: a move into DATA_DIR/archive, undone with Restore
    def confirm_archive(self, name):
        self.confirm("Archive %s?" % name[:-4], "No, keep it", lambda: self.show_document(name),
                     "Yes, archive it", lambda: self.do_archive(name),
                     info="You can bring it back from Archive at the bottom of Files.")

    def do_archive(self, name):
        try:
            self.archive_document(name)
            self.menu.consolemsg("Archived %s." % name[:-4])
        except OSError as e:
            print("Archive failed:", e)
            self.menu.consolemsg("Couldn't archive it.")
        self.show_files()

    def archive_document(self, name):
        src = os.path.join(DATA_DIR, name)
        os.makedirs(ARCHIVE_DIR, exist_ok=True)
        target = os.path.join(ARCHIVE_DIR, name)
        if os.path.exists(target):                     # don't replace an older archived copy
            target = target[:-4] + time.strftime(" %Y%m%d-%H%M%S") + ".txt"
        with self.files_lock:
            shutil.move(src, target)
        if self.drive:
            self.drive.archived(name)
        if self.current_file == src:
            self.set_current_file(None)                # its text stays open, unnamed

    def show_archive(self, select=None):
        self.files_view = 'archive'
        m = self.files_menu
        m.title = "Archive"
        m.menu_items.clear()
        m.addItem("<- Back", lambda: self.show_files(), None)
        docs = self.list_documents(ARCHIVE_DIR)
        for name, mtime in docs:
            m.addItem(name[:-4], lambda n=name: self.show_archived(n), None,
                      detail=self.short_date(mtime), data=name)
        if not docs:
            m.addItem("", None, None)
            m.addInfo("The archive is empty.")
        rows = [i for i, item in enumerate(m.menu_items) if select and item['data'] == select]
        m.selected_item = rows[0] if rows else (1 if docs else 0)
        m.display()

    def show_archived(self, name):
        path = os.path.join(ARCHIVE_DIR, name)
        self.files_view = 'archived'
        m = self.files_menu
        m.title = name[:-4]
        m.menu_items.clear()
        m.addItem("<- Back", lambda: self.show_archive(select=name), None)
        m.addItem("Restore", lambda: self.restore_document(name), None)
        m.addItem("Read", lambda: self.show_reader(path, back=lambda: self.show_archived(name)), None)
        m.addItem("", None, None)
        m.addInfo(self.describe_document(path))
        m.selected_item = 1
        m.display()

    def restore_document(self, name):
        # Back into Files under its original name (without the timestamp added
        # when a same-named copy was already archived); if that name is taken
        # by then, restore as "name (2)" etc.
        base = re.sub(r" \d{8}-\d{6}$", "", name[:-4])
        target_name, n = base + ".txt", 2
        while os.path.exists(os.path.join(DATA_DIR, target_name)):
            target_name = "%s (%d).txt" % (base, n)
            n += 1
        try:
            shutil.move(os.path.join(ARCHIVE_DIR, name), os.path.join(DATA_DIR, target_name))
            self.menu.consolemsg("Restored %s." % target_name[:-4])
            if self.drive:
                self.drive.request_sync()
        except OSError as e:
            print("Restore failed:", e)
            self.menu.consolemsg("Couldn't restore it.")
        self.show_files(select=target_name)

    # Read: page through a document without editing it
    READER_LINES = 11

    def show_reader(self, path, back):
        try:
            with open(path) as f:
                raw_lines = f.read().splitlines()
        except OSError:
            self.menu.consolemsg("Can't read this document.")
            back()
            return
        self.show_text(os.path.basename(path)[:-4], raw_lines, back)

    def show_text(self, title, raw_lines, back):
        # Read view of any text (a document, or a Help page)
        lines = []
        for raw in raw_lines:
            lines.extend(wrap_text(self.display_draw, raw, font24, 380))
        while lines and not lines[-1].strip():
            lines.pop()
        self.reader = {'title': title, 'lines': lines, 'page': 0, 'back': back}
        self.draw_reader()

    def reader_pages(self):
        return max(1, -(-len(self.reader['lines']) // self.READER_LINES))

    @with_display_lock
    def draw_reader(self):
        r = self.reader
        if r is None:
            return
        draw = self.display_draw
        draw.rectangle((0, 0, 400, 300), fill=255)
        page_label = "%d/%d" % (r['page'] + 1, self.reader_pages())
        label_width = draw.textlength(page_label, font=font24)
        draw.text((390 - label_width, 8), page_label, font=font24, fill=0)
        draw.text((10, 8), fit_text(draw, r['title'], 370 - label_width), font=font24, fill=0)
        draw.line((10, 34, 390, 34), fill=0)
        start = r['page'] * self.READER_LINES
        shown = r['lines'][start:start + self.READER_LINES]
        if not r['lines']:
            shown = ["(This document is empty.)"]
        y = 44
        for line in shown:
            draw.text((10, y), fit_text(draw, line, 380), font=font24, fill=0)
            y += 22
        self.epd.display_Partial(self.epd.getbuffer(self.display_image))

    def handle_reader_key(self, e):
        r = self.reader
        if e.name in ("right", "down", "space", "page down"):
            if r['page'] < self.reader_pages() - 1:
                r['page'] += 1
                self.draw_reader()
        elif e.name in ("left", "up", "page up"):
            if r['page'] > 0:
                r['page'] -= 1
                self.draw_reader()
        elif e.name in ("esc", "enter", "backspace"):
            self.reader = None
            r['back']()

    def populate_networks_menu(self):
        self.networks_menu.menu_items.clear()
        try:
            available_networks = self.get_available_wifi_networks()
            self.networks_menu.addItem("<- Back", self.hide_child_menu, None)
            self.networks_menu.addItem("Manually Enter SSID", lambda: self.menu.getInput("SSID", self.input_content), lambda: self.update_manual_ssid(self.menu.input_content))
            if self.manual_network!="":
                self.networks_menu.addItem(self.manual_network, lambda: self.menu.request_network_pw(), lambda: self.connect_to_network(self.manual_network,(self.menu.input_content)))
            for network in available_networks:
                if network != "--":
                    self.networks_menu.addItem(network, lambda n=network: self.menu.request_network_pw(), lambda n=network: self.connect_to_network(n,(self.menu.input_content)))
        except Exception as e:
            self.networks_menu.addItem(f"Failed: {e}", self.hide_child_menu, None)
            print(f"Failed: {e}")

    def update_manual_ssid(self, networkname):
        self.manual_network=networkname
        self.populate_networks_menu()
        print("new network: "+ networkname)

    def populate_gmail_menu(self):
        gmusername = str(GmailCredentials.load_gmail_username())
        gmpassword = str(GmailCredentials.load_gmail_password())
        self.gmail_menu.menu_items.clear()
        self.gmail_menu.addItem("<- Back", self.hide_child_menu, None)
        self.gmail_menu.addItem("Gmail: " + gmusername, lambda: self.menu.get_gmail_id(), lambda: self.set_gmail_id(self.menu.input_content))
        self.gmail_menu.addItem("App PW: " + ('*' * len(gmpassword)), lambda: self.menu.get_gmail_pass(), lambda: self.set_gmail_pass(self.menu.input_content))
        self.gmail_menu.addItem("Connection: " + GmailCredentials.check_connection(gmusername,gmpassword), lambda: print(GmailCredentials.check_connection(gmusername,gmpassword)), None)
        self.gmail_menu.addItem("=============================", lambda: None, None)
        self.gmail_menu.addItem("This connects a gmail account.", lambda: None, None)
        self.gmail_menu.addItem("Enable App Password in 2FA.", lambda: None, None)
        self.gmail_menu.addItem("Use the App Password. Use a", lambda: None, None)
        self.gmail_menu.addItem("new gmail account for security.", lambda: None, None)
    

    def gmail_send(self):
        try:
            gmusername = str(GmailCredentials.load_gmail_username())
            gmpassword = str(GmailCredentials.load_gmail_password())
            contents = self.previous_lines
            GmailCredentials.send_gmail(gmusername, gmpassword, contents)
            self.hide_menu()
            time.sleep(delay)
            if self.menu_mode:
                self.menu.consolemsg(">>> Gmail Sent.")
            else:
                self.consolemsg(">>> Gmail Sent.")

        except Exception as e:
            self.hide_menu()
            time.sleep(delay)
            if self.menu_mode:
                self.menu.consolemsg(">>> Gmail Failed.")
            else:
                self.consolemsg(">>> Gmail Failed.")

    def connect_to_network(self, network, password):
        self.connect_to_wifi(network, password)
        return

    def check_nmcli(self):
        print("checking for networking")
        try:
            # Run nmcli to check the status of NetworkManager
            process = subprocess.Popen(['nmcli', 'general', 'status'], 
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            stdout, stderr = process.communicate(timeout=5)
            print(stdout)
            print(stderr)
            if b'Error' in stderr:
                print("NetworkManager not running.")
                print("If you want network management, run: sudo systemctl enable NetworkManager")
                print("This will require you to reconfigure network in raspi-config.")
                print("You'll need a HDMI cable, since SSH won't work.")
                # Enable NetworkManager
                # subprocess.run(['sudo', 'systemctl', 'enable', 'NetworkManager'])
                # time.sleep(1)
                # subprocess.run(['sudo', 'systemctl', 'start', 'NetworkManager'])
                # time.sleep(1)
            else:
                print("NetworkManager is enabled.")
        except subprocess.TimeoutExpired:
            print("Networking not detected or configured.")

    def connect_to_wifi(self, ssid, password):
        try:
            process = subprocess.Popen(['nmcli', 'device', 'wifi', 'connect', ssid, 'password', password], 
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            # Wait for the command to finish, with a timeout of 5 seconds
            stdout, stderr = process.communicate(timeout=5)
            # Check if the command was successful
            if process.returncode == 0:
                print(f"Connected to WiFi: {ssid}")
                self.menu.consolemsg(f"Connected to: {ssid}")
                return True
            else:
                print(f"Error connecting to WiFi: {stderr.decode()}")
                self.menu.consolemsg(f"Error: {stderr.decode()}")
                return False
        except subprocess.TimeoutExpired:
            print("Timeout error.")
            self.menu.consolemsg("Error: Connection Timeout.")
            return False

    @with_display_lock
    def consolemsg(self, text):
        self.console_message = text
        self.needs_display_update=True

    def load_file_into_previous_lines(self, filename):
        file_path = os.path.join(DATA_DIR, filename)
        try:
            with open(file_path, 'r') as file:
                lines = file.readlines()
                self.previous_lines = [line.strip() for line in lines]
                self.input_content = ""
                self.cursor_position = 0
                self.consolemsg(filename)
        except Exception as e:
            self.consolemsg(f"[Error loading file]")
        finally:
            self.hide_menu()

    def get_available_wifi_networks(self):
        try:
            result = subprocess.run(['nmcli', '-f', 'SSID', 'dev', 'wifi', 'list'], capture_output=True, text=True)
            output = result.stdout.strip()
            networks = [line.split()[0] for line in output.split('\n')[1:] if line.strip()]
            return networks
        except Exception as e:
            print(f"Error getting available WiFi networks: {e}")
            return []

    # ---- Documents: naming, saving, opening ----
    #
    # The open document is always mirrored in data/cache.txt (written on
    # Enter and whenever a document is saved, opened or started), and
    # data/.current holds its file name once it has one. Together they bring
    # back the same document, still named, after a restart.

    def current_lines(self):
        # The document as lines, including the line being typed
        return self.previous_lines + ([self.input_content] if self.input_content else [])

    def has_content(self):
        return any(line.strip() for line in self.current_lines())

    def set_current_file(self, path):
        self.current_file = path
        try:
            if path:
                with open(CURRENT_MARKER, 'w') as f:
                    f.write(os.path.basename(path))
            elif os.path.exists(CURRENT_MARKER):
                os.remove(CURRENT_MARKER)
        except OSError as e:
            print("Couldn't record the open document:", e)

    def restore_current_file(self):
        # After a restart: reattach the name of the document in cache.txt
        try:
            with open(CURRENT_MARKER) as f:
                path = os.path.join(DATA_DIR, os.path.basename(f.read().strip()))
            if os.path.isfile(path):
                self.current_file = path
        except OSError:
            pass

    def on_drive_change(self, name, text):
        # From the sync thread, with files_lock held: a document changed in
        # Drive. Fine to replace unless it's open here with edits not yet
        # saved (or being typed in right now): then keep both.
        if not self.current_file or os.path.basename(self.current_file) != name:
            return True
        saved = ''.join(line + '\n' for line in self.current_lines())
        try:
            with open(self.current_file) as f:
                on_disk = f.read()
        except OSError:
            return False
        if saved != on_disk or time.time() - self.last_key_time < 30 or self.prompt is not None:
            return False
        lines = text.split('\n')
        if lines and lines[-1] == '':
            lines.pop()
        self.previous_lines = lines
        self.input_content = ""
        self.cursor_position = 0
        self.scrollindex = 1
        self.save_previous_lines(self.cache_file_path, lines)
        if not self.menu_mode:
            self.needs_display_update = True
        return True

    def write_document(self, path):
        lines = self.current_lines()
        self.save_previous_lines(path, lines)
        self.save_previous_lines(self.cache_file_path, lines)
        if self.drive:
            self.drive.request_sync()

    def save_file(self):
        # Ctrl+S: save to the document's file; the first time, ask for a name
        if self.current_file:
            self.write_document(self.current_file)
            self.consolemsg("[Saved]")
        else:
            self.ask_name()

    def save_as(self):
        # Menu "Save as...": save under a new name, which becomes the document's
        self.hide_menu()
        current = os.path.basename(self.current_file)[:-4] if self.current_file else ""
        self.ask_name(label="Save as:", text=current)

    def keep_then(self, action):
        # Make sure the open document is saved before replacing it
        if self.current_file:
            self.write_document(self.current_file)
            action()
        elif self.has_content():
            self.ask_name(then=action, label="Name this one first:")
        else:
            action()

    def new_file(self):
        self.hide_menu()
        self.keep_then(self.start_new_document)

    def start_new_document(self):
        self.previous_lines.clear()
        self.input_content = ""
        self.cursor_position = 0
        self.scrollindex = 1
        self.set_current_file(None)
        self.save_previous_lines(self.cache_file_path, [])
        self.consolemsg("[New]")
        self.needs_display_update = True

    def open_file(self, filename):
        self.hide_menu()
        self.keep_then(lambda: self.open_document(filename))

    def open_document(self, filename):
        path = os.path.join(DATA_DIR, filename)
        self.load_file_into_previous_lines(filename)
        self.scrollindex = 1
        if os.path.isfile(path):
            self.set_current_file(path)
            self.save_previous_lines(self.cache_file_path, self.previous_lines)

    def ask_name(self, then=None, label="Name it:", text=""):
        # Ask for a file name, then save the document under it and run then()
        def submit(raw):
            name = clean_filename(raw)
            if not name:
                return                              # nothing usable typed yet
            if name.lower() == "cache":             # reserved for the autosave
                self.ask_name(then, "Pick another name:", raw)
                return
            path = os.path.join(DATA_DIR, name + ".txt")
            if os.path.exists(path) and path != self.current_file:
                self.open_prompt("Replace %s? y/n" % name[:18],
                                 choices={'y': lambda: self.save_named(path, then),
                                          'n': lambda: self.ask_name(then, label, raw)},
                                 on_esc=lambda: self.ask_name(then, label, raw))
            else:
                self.save_named(path, then)
        self.open_prompt(label, text, on_enter=submit, on_esc=self.close_prompt)

    def save_named(self, path, then=None):
        self.close_prompt()
        if os.path.exists(path) and path != self.current_file:
            # The person agreed to replace it: keep the old one in the Archive
            try:
                self.archive_document(os.path.basename(path))
            except OSError as e:
                print("Couldn't archive the replaced document:", e)
        self.set_current_file(path)
        self.write_document(path)
        self.consolemsg("[Saved]")
        if then:
            then()

    # ---- One-line prompt at the bottom of the editor ----

    def open_prompt(self, label, text="", on_enter=None, on_esc=None, choices=None):
        # choices: {'y': fn, 'n': fn} for a single-key answer instead of text
        self.prompt = {'label': label, 'text': text, 'on_enter': on_enter,
                       'on_esc': on_esc or self.close_prompt, 'choices': choices}
        self.prompt_dirty = True
        self.needs_display_update = True    # redraw with the typing line moved above the prompt

    def close_prompt(self):
        self.prompt = None
        self.prompt_dirty = False
        self.needs_display_update = True            # redraw the line it covered

    def handle_prompt_key(self, e):
        p = self.prompt
        name = e.name
        if name == 'esc':
            p['on_esc']()
            return
        if p['choices'] is not None:
            choice = p['choices'].get(name.lower())
            if choice:
                choice()
            return
        if name == 'enter':
            p['on_enter'](p['text'])
            return
        if name == 'backspace':
            p['text'] = p['text'][:-1]
        elif name == 'space':
            p['text'] += ' '
        elif len(name) == 1 and not self.control_active:
            p['text'] += keymaps.shift_mapping.get(name, name) if self.shift_active else name
        else:
            return
        self.prompt_dirty = True

    @with_display_lock
    def draw_prompt(self):
        self.prompt_dirty = False
        p = self.prompt
        if p is None:
            return
        draw = self.display_draw
        draw.rectangle((0, 266, 400, 300), fill=255)
        draw.line((0, 266, 400, 266), fill=0)
        label = p['label'] + " "
        text = p['text'] + ("" if p['choices'] is not None else "|")
        room = 390 - draw.textlength(label, font=font24)
        while text and draw.textlength(text, font=font24) > room:
            text = text[1:]                         # keep the end of a long name in view
        draw.text((10, 272), label + text, font=font24, fill=0)
        self.epd.display_Partial(self.epd.getbuffer(self.display_image))

    @with_display_lock
    def power_down(self):
        # Save the working text (including the unfinished line) before anything
        # else: to its file if it has a name, and always to the autosave
        if self.current_file:
            self.write_document(self.current_file)
        else:
            self.save_previous_lines(self.cache_file_path, self.current_lines())

        if self.drive and self.drive.connected():
            # Send the last changes to Google Drive (if there's Wi-Fi)
            self.display_draw.rectangle((0, 0, 400, 300), fill=255)
            text = "Saving to Google Drive..."
            x = (400 - self.display_draw.textlength(text, font=font24)) // 2
            self.display_draw.text((x, 135), text, font=font24, fill=0)
            self.epd.display_Partial(self.epd.getbuffer(self.display_image))
            syncer = threading.Thread(target=self.drive.sync, daemon=True)
            syncer.start()
            syncer.join(20)

        # Leave a message on screen: e-paper keeps showing it with the power off
        self.display_draw.rectangle((0, 0, 400, 300), fill=255)
        for y, text in ((115, "ZeroWriter is off"), (155, "To turn it on, unplug it"), (180, "and plug it back in")):
            x = (400 - self.display_draw.textlength(text, font=font24)) // 2
            self.display_draw.text((x, y), text, font=font24, fill=0)
        self.epd.init()
        self.epd.display(self.epd.getbuffer(self.display_image))
        self.epd.sleep()

        # Clean shutdown (poweroff -f skipped flushing files to the SD card)
        subprocess.run(['systemctl', 'poweroff'])

    def save_previous_lines(self, file_path, lines):
      try:
          # Ensure the directory exists
          os.makedirs(os.path.dirname(file_path), exist_ok=True)
          # Check if the file is writable or create it if it doesn't exist
          with open(file_path, 'a') as file:
              pass
          # Clear the file content before writing
          with self.files_lock, open(file_path, 'w') as file:
              print("Saving to file:", file_path)
              for line in lines:
                  file.write(line + '\n')
      except IOError as e:
          self.consolemsg("[Error saving file]")
          print("Failed to save file:", e)

    def hide_menu(self):
        time.sleep(delay*2)
        self.menu_mode = False
        self.needs_display_update = True

    def show_menu(self):
        # Switch back to the home menu first, so populating it can't
        # overwrite a submenu that was left open
        if self.parent_menu != None:
            self.menu = self.parent_menu
        self.populate_main_menu()
        self.menu_mode = True
        self.menu.selected_item = 0   # always open with "Write" selected
        self.menu.display()

    @with_display_lock
    def display_qr_code(self):
        self.menu_mode = True        
        try:
            # Combine all previous lines into a single string
            qr_data = 'mailto:example@example.com?body=' + ' '.join(self.previous_lines)
            # Generate QR code
            # giving it no version will allow it to auto-detect the smallest version that will fit the data
            # currently does not handle extremely large files
            qr = qrcode.QRCode(
                error_correction=qrcode.constants.ERROR_CORRECT_L,
                box_size=2,
                border=4,
            )
            qr.add_data(qr_data)
            qr.make(fit=True)
            qr_img = qr.make_image(fill='black', back_color='white')
            # Convert QR code image to match the display's image mode
            qr_img_converted = qr_img.convert('1')
            # Save QR code to the filesystem
            qr_img_save_path = os.path.join(DATA_DIR, 'qr_code.png')
            qr_img.save(qr_img_save_path)
            print(f"QR code saved to {qr_img_save_path}")

            # Calculate position to center QR code on the display
            qr_x = (self.epd.width - qr_img_converted.width) // 2
            qr_y = (self.epd.height - qr_img_converted.height) // 2
            # Clear the display image
            self.display_draw.rectangle((0, 0, self.epd.width, self.epd.height), fill=255)
            # Paste the QR code onto the display image
            self.display_image.paste(qr_img_converted, (qr_x, qr_y))
            # Update the display with the new image
            partial_buffer = self.epd.getbuffer(self.display_image)
            self.epd.display_Partial(partial_buffer)
            time.sleep(delay)
        except Exception as e:
            self.menu.consolemsg(e)

    @with_display_lock
    def update_display(self):
        self.display_updating = True
        self.display_draw.rectangle((0, 0, 400, 300), fill=255)
        
        # Display the previous lines
        y_position = 270 - self.line_spacing  # leaves room for cursor input

        #Make a temp array from previous_lines. And then reverse it and display as usual.
        # While a prompt covers the typing line, show that line above it instead
        source = self.current_lines() if self.prompt is not None else self.previous_lines
        current_line=max(0,len(source)-self.lines_on_screen*self.scrollindex)
        temp=source[current_line:current_line+self.lines_on_screen]
        # print(temp)# to debug if you change the font parameters (size, chars per line, etc)

        for line in reversed(temp[-self.lines_on_screen:]):
          self.display_draw.text((10, y_position), line[:self.chars_per_line], font=font24, fill=0)
          y_position -= self.line_spacing

        # The only hint on the writing screen
        hint = "Ctrl+H for help"
        self.display_draw.text((390 - self.display_draw.textlength(hint, font=hint_font), 3),
                               hint, font=hint_font, fill=0)

        #Display Console Message
        if self.console_message != "":
            self.display_draw.rectangle((300, 270, 400, 300), fill=255)
            self.display_draw.text((200, 270), self.console_message, font=font24, fill=0)
            self.console_message = ""
        
        #generate display buffer for display
        partial_buffer = self.epd.getbuffer(self.display_image)
        self.epd.display_Partial(partial_buffer)
        self.last_display_update = time.time()
        self.display_updating = False
        self.needs_display_update = False

    @with_display_lock
    def update_input_area(self):
        #if not self.menu_mode:
        if not self.updating_input_area and self.scrollindex==1:
            self.updating_input_area = True
            cursor_index = self.cursor_position
            self.display_draw.rectangle((0, 270, 400, 300), fill=255)  # Clear display
            temp_content = self.input_content[:cursor_index] + "|" + self.input_content[cursor_index:]
            self.display_draw.text((10, 270), str(temp_content), font=font24, fill=0)
            #self.updating_input_area = True
            partial_buffer = self.epd.getbuffer(self.display_image)
            self.epd.display_Partial(partial_buffer)
            self.updating_input_area = False

    def insert_character(self, character):
        cursor_index = self.cursor_position
        
        if cursor_index <= len(self.input_content):
            # Insert character in the text_content string
            self.input_content = self.input_content[:cursor_index] + character + self.input_content[cursor_index:]
            self.cursor_position += 1  # Move the cursor forward
        
        #self.needs_input_update = True

    def delete_character(self):
        if self.cursor_position > 0:
            # Remove the character at the cursor position
            self.input_content = self.input_content[:self.cursor_position - 1] + self.input_content[self.cursor_position:]
            self.cursor_position -= 1  # Move the cursor back
            #self.needs_input_update = True
        #No characters on the line, move up to previous line
        elif len(self.previous_lines) > 0:
            self.input_content = ""
            self.input_content = self.previous_lines[len(self.previous_lines)-1]
            self.previous_lines.pop(len(self.previous_lines)-1)
            self.cursor_position = len(self.input_content)
            self.needs_display_update = True

    def delete_previous_word(self):
        #find the location of the last word in the line
        last_space = self.input_content.rstrip().rfind(' ', 0, self.chars_per_line)
        sentence = ""
        #Remove previous word
        if last_space >= 0:
            sentence = self.input_content[:last_space+1]
        self.input_content = sentence
        self.cursor_position = len(self.input_content) 
        #self.needs_display_update = True
                
    def handle_key_up(self, e): 
        if e.name == 'ctrl': #if control is released
            self.control_active = False 
        if e.name == 'shift': #if shift is released
            self.shift_active = False

    def set_gmail_id(self, userinput):
        try:
            GmailCredentials.write_gmail_username(userinput)
            self.populate_gmail_menu()
            time.sleep(delay)
            self.menu.display()
        except Exception as e:
            print(e)

    def set_gmail_pass(self, userinput):
        try:
            GmailCredentials.write_gmail_password(userinput)
            self.populate_gmail_menu()
            time.sleep(delay)
            self.menu.display()
        except Exception as e:
            print(e)


    def handle_key_press(self, e):
        self.last_key_time = time.time()
        if e.name == 'ctrl': #if control is pressed
            self.control_active = True
        if e.name == 'shift': #if shift is pressed
            self.shift_active = True

        if self.pair_screen:            # only Esc does anything, and only when opened from the menu
            if e.name == "esc" and self.pair_manual:
                self.end_pairing()
            return

        if self.drive_screen:           # "Connect Google Drive": Esc, or Enter to retry
            if e.name == "esc":
                self.end_drive_signin()
            elif e.name == "enter" and (self.drive.signin or {}).get('state') in (
                    'offline', 'denied', 'expired', 'error'):
                self.begin_drive_signin()
            return

        if self.reader is not None:     # Read view: page keys and back
            self.handle_reader_key(e)
            return

        if self.prompt is not None:     # answering "Name it:" etc. at the bottom of the editor
            self.handle_prompt_key(e)
            return

        if self.menu.inputMode:
            if len(e.name)==1 and not self.control_active:
                if self.shift_active:
                    self.menu.input_content += keymaps.shift_mapping.get(e.name, e.name)
                else:
                    self.menu.input_content += e.name
            if e.name=="space":
                self.menu.input_content += " "
            if e.name=="backspace":
                self.menu.input_content = self.menu.input_content[:-1]
            if e.name=="esc":
                self.menu.input_content = ""
                self.menu.display()
                self.menu.cleanupInput()
            if e.name=="enter" and self.menu.input_content!="": #handle callback menu items
                self.menu.menu_items[self.menu.selected_item]['callback']()
                self.menu.cleanupInput()
            return

        if self.menu_mode:                
            if e.name == "w" or e.name == "up" or e.name == "left":
                self.menu.up()
            elif e.name == "s" or e.name == "down" or e.name == "right":
                self.menu.down()
            elif e.name == "enter":
                self.menu.select()
            elif e.name == "q" and self.control_active:
                self.exit()
            elif e.name == "h" and self.control_active:
                self.show_help()
            elif e.name == "esc":
                self.hide_menu()
            elif (e.name == "backspace" and self.control_active
                  and self.menu is self.files_menu and self.files_view == 'list'):
                row = self.menu.menu_items[self.menu.selected_item]
                if row['data']:
                    self.confirm_archive(row['data'])   # asks first
            elif e.name == "r" and self.control_active: #ctrl+r slow refresh
                self.epd.init()
                self.epd.Clear()
                self.menu.display()
            return
        
        if e.name == "esc":
            self.show_menu()

        if e.name== "down" or e.name== "right" and self.display_updating==False:
          self.scrollindex = self.scrollindex - 1
          if self.scrollindex < 1:
                self.scrollindex = 1
          self.consolemsg(f'[{round(len(self.previous_lines)/self.lines_on_screen)-self.scrollindex+1}/{round(len(self.previous_lines)/self.lines_on_screen)}]')
          self.needs_display_update = True
          time.sleep(delay)
          

        if e.name== "up" or e.name== "left" and self.display_updating==False:
          self.scrollindex = self.scrollindex + 1
          if self.scrollindex > round(len(self.previous_lines)/self.lines_on_screen+1):
                self.scrollindex = round(len(self.previous_lines)/self.lines_on_screen+1)
          self.consolemsg(f'[{round(len(self.previous_lines)/self.lines_on_screen)-self.scrollindex+1}/{round(len(self.previous_lines)/self.lines_on_screen)}]')
          self.needs_display_update = True
          time.sleep(delay)


        #shortcuts:
        if e.name == "h" and self.control_active: #ctrl+h help
            self.show_writing_help()
            return
        if e.name== "s" and self.control_active: #ctrl+s quicksave file
            self.save_file()
        if e.name== "n" and self.control_active: #ctrl+n new file
            self.new_file()
        if e.name == "q" and self.control_active: #ctrl+q qrcode
            self.display_qr_code()
        if e.name == "g" and self.control_active: #ctrl+g gmail
            self.gmail_send()
        if e.name == "r" and self.control_active: #ctrl+r slow refresh
            self.doReset = True
        if e.name == "backspace" and self.control_active: #ctrl+backspace delete prev word
            self.delete_previous_word()

        if e.name == "tab": 
            self.insert_character(" ")
            self.insert_character(" ")
            # Check if adding the character exceeds the line length limit
            if self.cursor_position > self.chars_per_line:
                self.previous_lines.append(self.input_content)                
                # Update input_content to contain the remaining characters
                self.input_content = ""
                self.needs_display_update = True #trigger a display refresh
            # Update cursor_position to the length of the remaining input_content
            self.cursor_position = len(self.input_content)
            #self.needs_input_update = True
            
        if e.name == "backspace":
            self.delete_character()
            #self.needs_input_update = True
                
        elif e.name == "space": #space bar
            self.insert_character(" ")
            
            # Check if adding the character exceeds the line length limit
            if self.cursor_position > self.chars_per_line:
                self.previous_lines.append(self.input_content)                
                self.input_content = ""
                self.needs_display_update = True
            # Update cursor_position to the length of the remaining input_content
            self.cursor_position = len(self.input_content)
            #self.needs_input_update = True
        
        elif e.name == "enter":
            if self.scrollindex>1:
                #if you were reviewing text, jump to scrollindex=1
                self.scrollindex = 1
                time.sleep(delay)
                self.update_display()
                time.sleep(delay)
                
            else:
                # Add the input to the previous_lines array
                self.previous_lines.append(self.input_content)
                self.input_content = "" #clears input content
                self.cursor_position=0
                #save the file when enter is pressed
                self.save_previous_lines(self.cache_file_path, self.previous_lines)
                self.needs_display_update = True
            
        if len(e.name) == 1 and self.control_active == False:  # letter and number input
            if self.shift_active:
                char = keymaps.shift_mapping.get(e.name)
                self.input_content += char
            else:
                self.input_content += e.name

            self.cursor_position += 1
            #self.needs_input_update = True

            # Check if adding the character exceeds the line length limit
            if self.cursor_position > self.chars_per_line:
                # Find the last space character before the line length limit
                last_space = self.input_content.rfind(' ', 0, self.chars_per_line)
                if last_space >= 0:
                    sentence = self.input_content[:last_space]
                    # Append the sentence to the previous lines
                    self.previous_lines.append(sentence)

                    # Update input_content to contain the remaining characters
                    self.input_content = self.input_content[last_space + 1:]
                    self.needs_display_update=True
                else:
                    #There are no spaces in this line so input should move to next line
                    self.previous_lines.append(self.input_content[0:self.chars_per_line])
                    temp = self.input_content[-1]
                    self.input_content = temp
                    self.needs_display_update=True

            # Update cursor_position to the length of the remaining input_content
            self.cursor_position = len(self.input_content)                
            
        self.typing_last_time = time.time()
        #self.needs_input_update = True

    def handle_interrupt(self, signal, frame):
      self.keyboard.unhook_all()
      self.epd.init()
      self.epd.Clear()
      exit(0)

    def exit(self):
      self.keyboard.unhook_all()
      self.epd.init()
      self.epd.Clear()
      exit(0)
      
    def loop(self):
        if self.drive_screen:
            if self.drive_dirty:
                self.draw_drive_screen()
            if self.drive_done_at and time.time() - self.drive_done_at > 3:
                self.end_drive_signin()
            return

        if self.prompt is not None:
            # A prompt is open: keep the editor behind it, and the prompt on top
            if self.needs_display_update and not self.display_updating:
                self.update_display()
                self.prompt_dirty = True
            if self.prompt_dirty:
                self.draw_prompt()
            self.check_keyboard()
            return

        if self.doReset:
            self.epd.init()
            self.epd.Clear()
            self.update_display()
            self.doReset = False

        if self.menu.inputMode and not self.menu.screenupdating:
            self.menu.partial_update()
        
        elif self.needs_display_update and not self.display_updating:
            self.update_display()
            self.update_input_area()
            time.sleep(delay) #*2?
            self.typing_last_time = time.time()

        elif (time.time()-self.typing_last_time)<(.6):
            if not self.updating_input_area and not self.menu_mode and self.scrollindex==1:
                self.update_input_area()

        self.check_keyboard()
        self.refresh_home_status()
        self.refresh_drive_menu()

    def run(self):
        self.started_at = time.time()
        self.load_file_into_previous_lines("cache.txt")
        self.restore_current_file()
        if self.drive:
            self.drive.start()
        # Start on the home menu rather than straight in the editor. Loading
        # asks for an editor redraw; drop it so it doesn't paint over the menu.
        self.needs_display_update = False
        self.console_message = ""
        self.show_menu()
        while True:
            self.loop()
            # This small sleep prevents zerowriter from consuming 100% cpu
            # This does not negatively affect input delay
            time.sleep(0.01)
