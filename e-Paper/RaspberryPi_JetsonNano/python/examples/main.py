#
# ZeroWriter
#
# This code is open-source. Feel free to modify and redistribute as you want.
# Participate on reddit in r/zerowriter if you want.
#
# Using the new4in2part library
#
# a python e-typewriter using eink and a USB keyboard
# this program outputs directly to the SPI eink screen, and is driven by a
# raspberry pi zero (or any pi). technically, it operates headless as the OS has no
# access to the SPI screen. it handles keyboard input directly via keyboard library.
#
# currently ONLY supports waveshare 4in2
#

import sys
import time

# Under systemd, stdout is a pipe and Python buffers it, so print() never
# reached the journal. Flush each line so `journalctl -u zerowriter` shows it.
sys.stdout.reconfigure(line_buffering=True)
sys.stderr.reconfigure(line_buffering=True)

import keyinput as keyboard   # evdev-based: picks up Bluetooth keyboards that connect later
import keymaps
from PIL import Image, ImageDraw, ImageFont
from waveshare_epd import epd4in2_V2

from zerowriter import ZeroWriter


# Instantiate ZeroWriter with the default configuration
zero_writer = ZeroWriter()

try:
  zero_writer.epd = epd4in2_V2.EPD()
  zero_writer.keyboard = keyboard

  # Automatic Bluetooth keyboard pairing. Optional: without it ZeroWriter
  # still works with keyboards that are already paired, or USB ones.
  try:
    import btpair
    pairer = btpair.KeyboardPairer(on_status=zero_writer.on_pair_status)
    if pairer.start():
      zero_writer.pairer = pairer
  except ImportError as err:
    print("Bluetooth pairing unavailable:", err)

  # Google Drive sync. Only on a device with a sign-in ID from Google Cloud
  # in config/google_client.json; otherwise the menu doesn't offer it.
  try:
    import gdrive
    import zerowriter
    drive = gdrive.GoogleDrive(zerowriter.CONFIG_DIR, zerowriter.DATA_DIR, zerowriter.ARCHIVE_DIR,
                               file_lock=zero_writer.files_lock,
                               on_status=zero_writer.on_drive_status,
                               on_remote_change=zero_writer.on_drive_change)
    if drive.available():
      zero_writer.drive = drive
  except Exception as err:
    print("Google Drive sync unavailable:", err)

  zero_writer.initialize()
  zero_writer.run()

except KeyboardInterrupt:
    pass

finally:
    keyboard.unhook_all()
    zero_writer.epd.init()
    time.sleep(1)
    zero_writer.epd.Clear()
    zero_writer.epd.sleep()
