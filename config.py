"""YukonFeather shared configuration.

Repository: https://github.com/1R0B6/YukonFeather
"""

from pathlib import Path

FILE_VERSION = "0.1.2"
APP_VERSION = "0.1.2"
FEATHER_FW_VERSION_PLACEHOLDER = "FW: --"

# --- GitHub OTA Update Settings ---
GITHUB_OWNER = "1R0B6"
GITHUB_REPO = "YukonFeather"
GITHUB_BRANCH = "main"
GITHUB_RAW_BASE = (
    f"https://raw.githubusercontent.com/{GITHUB_OWNER}/{GITHUB_REPO}/{GITHUB_BRANCH}"
)

# Confirmed Python filenames from the YukonFeather project.
# Verify/add the remaining 4 filenames from your live GitHub repo
# (or list them one per line in update_manifest.txt next to this file).
PYTHON_FILES = [
    "config.py",
    "feather_logger.py",
    "fw_updater.py",
    "hud_gui.py",
    "hud_widgets.py",
    "hud_tab_decoded.py",
]

# Firmware file expected in the repo for bossac flashing (.bin required for bossac).
# If the repo only contains YukonFeather.hex, fw_updater.py will check for objcopy
# to convert it to .bin or abort with a clear error message.
FIRMWARE_BIN_FILE = "YukonFeather.bin"
FIRMWARE_HEX_FILE = "YukonFeather.hex"

# Optional extra manifest file (one filename per line, '#' comments allowed)
EXTRA_MANIFEST_FILE = "update_manifest.txt"

# --- Filesystem Paths ---
APP_DIR = Path(__file__).resolve().parent
DESKTOP_DIR = Path.home() / "Desktop"
UPDATE_STAGE_DIR = DESKTOP_DIR / "YukonFeather_update"
BACKUP_DIR_PREFIX = "YukonFeather_backup_"
LOG_DIR = DESKTOP_DIR

# --- Serial / Feather M4 CAN Settings ---
SERIAL_PORT = None  # None = auto-detect Adafruit Feather M4 CAN (VID 0x239A)
SERIAL_BAUD = 115200
SERIAL_TIMEOUT = 0.2
SERIAL_RECONNECT_SEC = 2.0
ADAFRUIT_USB_VID = 0x239A

# UART protocol commands
CMD_LOG_ON = "LOG_ON"
CMD_LOG_OFF = "LOG_OFF"
CMD_SHUTDOWN = "SHUTDOWN"
CMD_VIEW_PREFIX = "VIEW:"

# --- bossac Flashing Settings (Adafruit Feather M4 CAN / SAME51) ---
BOSSAC_BIN = "bossac"
BOSSAC_OFFSET = "0x4000"  # 16 KB bootloader offset for Feather M4 CAN Express
BOSSAC_BOOTLOADER_WAIT_SEC = 2.5
BOSSAC_REBOOT_WAIT_SEC = 3.0
CURL_TIMEOUT_SEC = 30

# --- Sleepy Pi 2 Shutdown Settings ---
ENABLE_SLEEPY_PI_GPIO = False  # Set True once GPIO pin mapping matches your board revision
SLEEPY_PI_SHUTDOWN_PIN = 24    # BCM pin — verify against your Sleepy Pi 2 revision
SHUTDOWN_CMD = ["sudo", "shutdown", "-h", "now"]

# --- Display & UI Settings (7-inch display defaults) ---
FULLSCREEN_DEFAULT = True
SCREEN_WIDTH = 800
SCREEN_HEIGHT = 480
UI_REFRESH_MS = 100
RAW_LOG_MAX_LINES = 250

# Automotive dark HUD palette
COLORS = {
    "bg": "#0F1419",
    "surface": "#161D24",
    "card": "#1C252E",
    "divider": "#2D3945",
    "text": "#EDF2F7",
    "muted": "#8FA1B3",
    "accent": "#38BDF8",
    "good": "#22C55E",
    "warn": "#F59E0B",
    "bad": "#EF4444",
    "button": "#24303C",
    "button_hover": "#314152",
}


def get_update_python_files() -> list[str]:
    """Return configured Python files plus any entries in update_manifest.txt."""
    files = list(PYTHON_FILES)
    manifest_path = APP_DIR / EXTRA_MANIFEST_FILE
    if manifest_path.is_file():
        for raw in manifest_path.read_text(encoding="utf-8").splitlines():
            entry = raw.strip()
            if not entry or entry.startswith("#"):
                continue
            if entry not in files:
                files.append(entry)
    return files
