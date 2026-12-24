#!/usr/bin/env python3
"""
config.py
Shared configuration constants, GPIO pin assignments, OTA URLs (all 12 Python
modules + YukonFeather.bin), sensor bounds, USB-first CSV logging settings,
CSV schema, module manifest, and 7" (800x480) HUD theme settings for
Yukon Data Logger.

Version: V0.1.1.4
"""

from __future__ import annotations

import os
import pwd
import re
import shutil
from pathlib import Path

# ---------------------------------------------------------------------------
# Version Information
# ---------------------------------------------------------------------------
__version__ = "0.1.1.4"
VERSION_TAG = "V0.1.1.4"
BASE_VERSION = "0.1.1"
APP_NAME = "Yukon Data Logger"

# All core sibling modules verified on boot against feather_logger.py's base version
EXPECTED_MODULES = (
    "feather_logger.py",
    "config.py",
    "utils.py",
    "hardware_io.py",
    "telemetry_state.py",
    "logger_controller.py",
    "fw_updater.py",
    "hud_widgets.py",
    "hud_gui.py",
    "hud_tab_decoded.py",
    "hud_tab_sensors.py",
    "hud_tab_logs.py",
)

# Keys recognized in SYS/STAT CSV note fields for YukonFeather firmware version
FEATHER_FW_VERSION_KEYS = (
    "fw_ver",
    "fw_version",
    "yukon_ver",
    "yukon_feather_ver",
    "fw",
    "ver",
    "version",
)

# ---------------------------------------------------------------------------
# Sleepy Pi 2 GPIO (BCM numbering, aligned with shutdowncheck.py)
# ---------------------------------------------------------------------------
SHUTDOWN_CMD_PIN = 24               # BCM 24 (Pin 18): Sleepy Pi drives HIGH to request shutdown
HANDSHAKE_PIN = 25                  # BCM 25 (Pin 22): Pi holds HIGH while running
SHUTDOWN_PULL_DOWN = True           # Prevents floating false triggers if disconnected
SHUTDOWN_POLL_SEC = 0.25            # Poll interval
SHUTDOWN_CONFIRM_SAMPLES = 2        # Consecutive HIGH reads (~0.25-0.5 s) before halting
KEEP_HANDSHAKE_HIGH_ON_EXIT = True  # Avoid dropping BCM 25 on non-shutdown desktop exits

# Systemd auto-restart & Feather shutdown command settings
# Pair EXIT_CODE_NO_RESTART with `RestartPreventExitStatus=42` in feather-logger.service
# if you want the HUD STOP button to stay stopped while crashes/restarts auto-relaunch.
EXIT_CODE_NO_RESTART = 42
STOP_PREVENT_SYSTEMD_RESTART = True
FEATHER_SHUTDOWN_CMD = "SHUTDOWN"   # Sent immediately after LOG_OFF on OS shutdown
FEATHER_SHUTDOWN_WAIT_SEC = 0.15    # Settle delay after flushing SHUTDOWN before close

# ---------------------------------------------------------------------------
# Feather M4 USB UART
# ---------------------------------------------------------------------------
ADAFRUIT_VID = 0x239A
TARGET_SERIAL_NUMBER = None         # Recommended: set to YukonFeather's USB SER before flashing on a bench
BAUD_RATE = 115200
SERIAL_TIMEOUT_SEC = 0.20
SERIAL_READ_CHUNK_MAX = 4096        # Max bytes drained per USB CDC read call
RECONNECT_DELAY_SEC = 2.0
UART_KEEPALIVE_SEC = 0.0            # 0 = sticky; set e.g. 3.0 if Feather watchdog is enabled
MAX_SERIAL_LINE_BYTES = 4096

# ---------------------------------------------------------------------------
# GitHub OTA Download & Firmware Update (.bin + all 12 Python modules)
# Raw URLs MUST use raw.githubusercontent.com, NOT github.com/.../blob/...
# ---------------------------------------------------------------------------
GITHUB_RAW_BASE = "https://raw.githubusercontent.com/1R0B6/YukonFeather/main"
LOGGER_SCRIPT_NAME = "feather_logger.py"
FW_BIN_NAME = "YukonFeather.bin"
LOGGER_UPDATE_URL = f"{GITHUB_RAW_BASE}/{LOGGER_SCRIPT_NAME}"
FW_BIN_URL = f"{GITHUB_RAW_BASE}/{FW_BIN_NAME}"

# All 12 Python modules downloaded atomically to UPDATE_TARGET_DIR (~/Desktop)
PYTHON_UPDATE_FILES = (
    "config.py",
    "feather_logger.py",
    "fw_updater.py",
    "hardware_io.py",
    "hud_gui.py",
    "hud_tab_decoded.py",
    "hud_tab_logs.py",
    "hud_tab_sensors.py",
    "hud_widgets.py",
    "logger_controller.py",
    "telemetry_state.py",
    "utils.py",
)

# Explicit raw download URL mapping converted from the GitHub /blob/main/ links
PYTHON_UPDATE_URLS = {
    name: f"{GITHUB_RAW_BASE}/{name}" for name in PYTHON_UPDATE_FILES
}

# Only the entry point receives the executable bit (0o755); siblings get 0o644
PYTHON_EXECUTABLE_FILES = (LOGGER_SCRIPT_NAME,)
PYTHON_MIN_FILE_BYTES = 128         # Reject empty/truncated stubs while allowing small helpers

CURL_BIN = shutil.which("curl") or "curl"
CURL_CONNECT_TIMEOUT_SEC = 5
CURL_MAX_TIME_SEC = 60

BOSSAC_BIN = shutil.which("bossac") or "bossac"
BOSSAC_OFFSET = "0x4000"            # Feather M4 CAN UF2 bootloader size (16 KB)
BOSSAC_PORT_BASENAME_ONLY = True    # True -> "ttyACM0" (Arduino platform.txt style)
BOSSAC_TIMEOUT_SEC = 60
BOOTLOADER_WAIT_SEC = 10.0
UART_RECONNECT_WAIT_SEC = 12.0
UART_ACK_WAIT_SEC = 2.5

# Feather M4 CAN (ATSAME51J19A) sanity bounds for .bin validation
FEATHER_MIN_BIN_BYTES = 4096
FEATHER_MAX_BIN_BYTES = (512 - 16) * 1024  # 512 KB flash minus 16 KB bootloader
FEATHER_APP_START_ADDR = 0x00004000
FEATHER_FLASH_END_ADDR = 0x00080000
FEATHER_RAM_START_ADDR = 0x20000000
FEATHER_RAM_END_ADDR = 0x20040000

# ---------------------------------------------------------------------------
# SCD-30 Telemetry (received over UART from YukonFeather.ino — NO Pi I2C)
# ---------------------------------------------------------------------------
SCD30_I2C_ADDR = 0x61               # Logical sensor ID only (Pi does NOT touch the I2C bus)

# ---------------------------------------------------------------------------
# CSV Logging & Storage (USB stick preferred, ~/Desktop fallback)
# ---------------------------------------------------------------------------
USB_LOG_ENABLED = True
USB_LOG_SUBDIR = "yukon_logs"       # Subfolder on USB stick; set "" to save at USB root
USB_AUTO_MOUNT = True               # Attempt udisksctl (or root mount) on attached unmounted USB sticks
USB_ROOT_MOUNT_POINT = "/mnt/yukon_usb"  # Fallback mountpoint only when running as root without udisksctl
USB_SYSTEM_MOUNTS = ("/", "/boot", "/boot/firmware", "[SWAP]")
USB_DISK_SYSTEM_MOUNTS = ("/", "/boot", "/boot/firmware")
USB_SKIP_FSTYPES = ("swap", "iso9660", "squashfs")
USB_EFI_PARTTYPES = ("c12a7328-f81f-11d2-ba4b-00a0c93ec93b", "0xef")
USB_PROBE_FILENAME = ".yukon_write_test"
USB_MIN_FREE_BYTES = 1 * 1024 * 1024  # Require at least 1 MB free on USB stick

FLUSH_INTERVAL_SEC = 1.0            # Userspace -> kernel flush interval
FSYNC_INTERVAL_SEC = 5.0            # Physical sync interval (reduces RPi 3 I/O stalls)
CSV_FILE_BUFFER_BYTES = 8192        # Buffered writes instead of 1-syscall-per-line
FILENAME_USE_LOCAL_TIME = False
CSV_HEADER = "timestamp_ms,type,id,ext,rtr,dlc,data_hex,note"

# ---------------------------------------------------------------------------
# 7" (800x480) Display & Dashboard (tuned for Raspberry Pi 3 responsiveness)
# ---------------------------------------------------------------------------
WINDOW_WIDTH = 800
WINDOW_HEIGHT = 480
UI_REFRESH_MS = 150                 # ~6.7 Hz (smooth gauges with much lower RPi 3 CPU load)
RAW_CAN_REFRESH_MS = 250            # 4 Hz cap for scrolling Tk Text log
RAW_CAN_BUFFER_SIZE = 300
SPARKLINE_POINTS = 60
STALE_SIGNAL_SEC = 4.0              # Dim decoded CAN signals older than this

# Feather-side VIEW:<NAME> tabs (Version tab is local-only and won't disturb Feather VIEW)
VIEW_KEYS = ("DECODED", "POWER", "IMU", "CABIN", "GPS", "RAW")

# Theme Colors (dark automotive HUD)
BG_TOP = "#0A0D12"
BG_MAIN = "#0F1319"
BG_CARD = "#171D26"
BG_CARD_ALT = "#131820"
BG_WELL = "#0C1016"
BG_BAR = "#232D3B"
BORDER_SUBTLE = "#263142"
FG_TEXT = "#EBF1F8"
FG_MUTED = "#8799B0"
FG_DIM = "#526278"
ACCENT_BLUE = "#3DA5FF"
ACCENT_GREEN = "#2ED573"
ACCENT_MINT = "#38E2B0"
ACCENT_YELLOW = "#F5C542"
ACCENT_AMBER = "#FF9F43"
ACCENT_RED = "#FF4D4F"
ACCENT_CYAN = "#26DECA"

POWER_MODE_MAP = {
    0x80: ("OFF", FG_MUTED),
    0xA0: ("REMOTE START / OFF", ACCENT_YELLOW),
    0xA5: ("ACC", ACCENT_CYAN),
    0xAE: ("RUN", ACCENT_GREEN),
}

NEO_COLOR_MAP = {
    "RED": ACCENT_RED,
    "GREEN": ACCENT_GREEN,
    "BLUE": ACCENT_BLUE,
    "YELLOW": ACCENT_YELLOW,
}

BENCH_IDS = (0x135, 0x136, 0x137, 0x138, 0x139, 0x012, 0xABCDEF)
UTC_RE = re.compile(
    r"(?:^|;)utc=(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.\d+)?Z"
)


def resolve_desktop_dir() -> Path:
    sudo_user = os.environ.get("SUDO_USER")
    if sudo_user:
        try:
            return Path(pwd.getpwnam(sudo_user).pw_dir) / "Desktop"
        except KeyError:
            pass
    return Path.home() / "Desktop"


DESKTOP_DIR = resolve_desktop_dir()
UPDATE_TARGET_DIR = DESKTOP_DIR
