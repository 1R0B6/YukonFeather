#!/usr/bin/env python3
"""
feather_logger.py
Raspberry Pi 3 + Sleepy Pi 2 UART/I2C Telemetry Logger & 7" (800x480) HUD
for YukonFeather.ino + Raspberry Pi I2C SCD-30 CO2/Temp/RH Sensor.

Key Behaviors:
  - Launches fullscreen by default (use --windowed to opt out; F11/Esc toggle).
  - Sleepy Pi 2 GPIO (RPi.GPIO BCM mode, matching shutdowncheck.py):
      * BCM 25 (OUT) driven HIGH immediately to signal Pi running.
      * BCM 24 (IN)  active HIGH triggers LOG_OFF, CSV sync, and `sudo shutdown -h now`.
      * Keeps BCM 25 HIGH on normal desktop exit unless configured otherwise.
  - Reads Sensirion SCD-30 on Raspberry Pi I2C bus 1 (0x61) using smbus2 with CRC-8
    verification (logs as CSV rows with type=SCD, id=0x061).
  - Sends "LOG_ON\\n" on serial connect/reconnect and "LOG_OFF\\n" on stop/crash.
  - Sends "VIEW:<TAB>\\n" over UART whenever the active tab changes (and after LOG_ON).
  - Logs valid 8-column CSV rows to ~/Desktop/yukon_PENDING_*.csv until the first
    valid GPS UTC timestamp arrives, then renames to ~/Desktop/yukon_YYYYMMDD_HHMMSSZ.csv.
  - Provides a thread-safe "SW Update" button that (when connected to Wi-Fi/network)
    uses `curl` to download feather_logger.py and YukonFeather.bin from GitHub raw
    URLs to ~/Desktop, validates them, flashes the Feather M4 with `bossac`, resets
    the UART connection, and sends LOG_ON + active VIEW.
  - 6-tab Tkinter dashboard sized for a 7" (800x480) display.
"""

import argparse
import atexit
import collections
import logging
import math
import os
import pwd
import py_compile
import queue
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

import serial
import serial.tools.list_ports

try:
    import RPi.GPIO as GPIO
except (ImportError, RuntimeError):
    GPIO = None

try:
    from smbus2 import SMBus, i2c_msg
except ImportError:
    SMBus = None
    i2c_msg = None

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
# Sleepy Pi 2 GPIO (BCM numbering, aligned with shutdowncheck.py)
SHUTDOWN_CMD_PIN = 24            # BCM 24 (Pin 18): Sleepy Pi drives HIGH to request shutdown
HANDSHAKE_PIN = 25               # BCM 25 (Pin 22): Pi holds HIGH while running
SHUTDOWN_PULL_DOWN = True        # Prevents floating false triggers if disconnected
SHUTDOWN_POLL_SEC = 0.25         # Poll interval
SHUTDOWN_CONFIRM_SAMPLES = 2     # Consecutive HIGH reads (~0.25-0.5 s) before halting
KEEP_HANDSHAKE_HIGH_ON_EXIT = True  # Avoid dropping BCM 25 on non-shutdown desktop exits

# Feather M4 USB UART
ADAFRUIT_VID = 0x239A
TARGET_SERIAL_NUMBER = None      # Recommended: set to YukonFeather's USB SER before flashing on a bench
BAUD_RATE = 115200
SERIAL_TIMEOUT_SEC = 0.25
RECONNECT_DELAY_SEC = 2.0
UART_KEEPALIVE_SEC = 0.0         # 0 = sticky; set e.g. 3.0 if Feather watchdog is enabled
MAX_SERIAL_LINE_BYTES = 4096

# GitHub OTA Download & Firmware Update (.bin only — raw URLs, NOT /blob/)
GITHUB_RAW_BASE = "https://raw.githubusercontent.com/1R0B6/YukonFeather/main"
LOGGER_SCRIPT_NAME = "feather_logger.py"
FW_BIN_NAME = "YukonFeather.bin"
LOGGER_UPDATE_URL = f"{GITHUB_RAW_BASE}/{LOGGER_SCRIPT_NAME}"
FW_BIN_URL = f"{GITHUB_RAW_BASE}/{FW_BIN_NAME}"

CURL_BIN = shutil.which("curl") or "curl"
CURL_CONNECT_TIMEOUT_SEC = 5
CURL_MAX_TIME_SEC = 60

BOSSAC_BIN = shutil.which("bossac") or "bossac"
BOSSAC_OFFSET = "0x4000"                  # Feather M4 CAN UF2 bootloader size (16 KB)
BOSSAC_PORT_BASENAME_ONLY = True          # True -> "ttyACM0" (Arduino platform.txt style)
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

# SCD-30 on Raspberry Pi I2C Bus
SCD30_ENABLED = True
SCD30_I2C_BUS = 1                # /dev/i2c-1
SCD30_I2C_ADDR = 0x61
SCD30_HW_INTERVAL_SEC = 2        # Set once at init (avoids frequent NVM writes)
SCD30_ACTIVE_LOG_SEC = 2.0       # Log/read cadence when Cabin tab is active
SCD30_BG_LOG_SEC = 5.0           # Log/read cadence when another tab is active
SCD30_RETRY_SEC = 5.0            # Retry interval when offline / missing

# CSV Logging
FLUSH_INTERVAL_SEC = 1.0
FILENAME_USE_LOCAL_TIME = False
CSV_HEADER = "timestamp_ms,type,id,ext,rtr,dlc,data_hex,note"

# 7" (800x480) Display & Dashboard
WINDOW_WIDTH = 800
WINDOW_HEIGHT = 480
UI_REFRESH_MS = 100              # 10 Hz
RAW_CAN_BUFFER_SIZE = 300
SPARKLINE_POINTS = 60
STALE_SIGNAL_SEC = 4.0           # Dim decoded CAN signals older than this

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

# ---------------------------------------------------------------------------
# Logging & Global Events
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("feather_logger")

shutdown_requested = threading.Event()  # From Sleepy Pi 2 BCM 24 HIGH
stop_requested = threading.Event()      # Clean exit without OS halt
crash_requested = threading.Event()     # Fatal exception cleanup


def resolve_desktop_dir() -> Path:
    sudo_user = os.environ.get("SUDO_USER")
    if sudo_user:
        try:
            return Path(pwd.getpwnam(sudo_user).pw_dir) / "Desktop"
        except KeyError:
            pass
    return Path.home() / "Desktop"


DESKTOP_DIR = resolve_desktop_dir()


def chown_for_sudo_user(path: Path) -> None:
    if os.geteuid() != 0:
        return
    sudo_user = os.environ.get("SUDO_USER")
    if not sudo_user:
        return
    try:
        pw = pwd.getpwnam(sudo_user)
        os.chown(path, pw.pw_uid, pw.pw_gid)
    except (KeyError, OSError):
        pass


def parse_kv_note(note: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in note.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def parse_hex_bytes(data_hex: str) -> bytes:
    cleaned = data_hex.strip()
    if not cleaned:
        return b""
    try:
        return bytes.fromhex(cleaned)
    except ValueError:
        return b""


def ascii_printable(raw: bytes) -> str:
    return "".join(chr(b) for b in raw if 32 <= b <= 126).strip()


def try_parse_float(d: dict[str, str], key: str) -> Optional[float]:
    val = d.get(key)
    if val is None:
        return None
    try:
        return float(val)
    except ValueError:
        return None


def try_parse_int(d: dict[str, str], key: str, base: int = 10) -> Optional[int]:
    val = d.get(key)
    if val is None:
        return None
    try:
        return int(val, base)
    except ValueError:
        return None


def parse_valid_gps_utc(note: str) -> Optional[datetime]:
    m = UTC_RE.search(note)
    if not m:
        return None
    year, month, day, hour, minute, second = (int(g) for g in m.groups())
    if not (2024 <= year <= 2079):
        return None
    try:
        return datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)
    except ValueError:
        return None


def format_log_stamp(dt_utc: datetime) -> str:
    if FILENAME_USE_LOCAL_TIME:
        return dt_utc.astimezone().strftime("%Y%m%d_%H%M%S")
    return dt_utc.strftime("%Y%m%d_%H%M%SZ")


def unique_path(directory: Path, stem: str, ext: str = ".csv") -> Path:
    candidate = directory / f"{stem}{ext}"
    idx = 1
    while candidate.exists():
        candidate = directory / f"{stem}_{idx:02d}{ext}"
        idx += 1
    return candidate


def calc_dew_point_c(temp_c: float, rh_pct: float) -> float:
    a, b = 17.625, 243.04
    rh_safe = max(0.1, min(100.0, rh_pct))
    alpha = math.log(rh_safe / 100.0) + (a * temp_c) / (b + temp_c)
    return (b * alpha) / (a - alpha)


def sensirion_crc8(data: bytes) -> int:
    crc = 0xFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            if crc & 0x80:
                crc = ((crc << 1) ^ 0x31) & 0xFF
            else:
                crc = (crc << 1) & 0xFF
    return crc


# ---------------------------------------------------------------------------
# Sleepy Pi 2 GPIO Handler (RPi.GPIO BCM mode matching shutdowncheck.py)
# ---------------------------------------------------------------------------
class SleepyPiGPIO:
    def __init__(self) -> None:
        self.available = False
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if GPIO is None:
            log.warning("RPi.GPIO unavailable — Sleepy Pi 2 GPIO handshake disabled.")
            return
        try:
            GPIO.setwarnings(False)
            GPIO.setmode(GPIO.BCM)
            pud = GPIO.PUD_DOWN if SHUTDOWN_PULL_DOWN else GPIO.PUD_OFF
            GPIO.setup(SHUTDOWN_CMD_PIN, GPIO.IN, pull_up_down=pud)
            GPIO.setup(HANDSHAKE_PIN, GPIO.OUT, initial=GPIO.HIGH)
            GPIO.output(HANDSHAKE_PIN, GPIO.HIGH)
            self.available = True
            log.info(
                "Sleepy Pi 2 GPIO ready: Handshake=BCM%d (HIGH), ShutdownCmd=BCM%d (active HIGH, pull_down=%s).",
                HANDSHAKE_PIN,
                SHUTDOWN_CMD_PIN,
                SHUTDOWN_PULL_DOWN,
            )
            self._thread = threading.Thread(
                target=self._poll_loop, name="sleepy_pi_gpio", daemon=True
            )
            self._thread.start()
        except Exception as exc:
            log.warning("Could not initialize Sleepy Pi 2 GPIO: %s", exc)
            self.available = False

    def _poll_loop(self) -> None:
        high_count = 0
        while not stop_requested.is_set() and not crash_requested.is_set():
            try:
                if GPIO.input(SHUTDOWN_CMD_PIN):
                    high_count += 1
                    if high_count >= SHUTDOWN_CONFIRM_SAMPLES:
                        if not shutdown_requested.is_set():
                            log.warning(
                                "Sleepy Pi 2 requesting shutdown on BCM %d (HIGH x%d).",
                                SHUTDOWN_CMD_PIN,
                                high_count,
                            )
                            shutdown_requested.set()
                        break
                else:
                    high_count = 0
            except Exception as exc:
                log.warning("Error reading BCM %d: %s", SHUTDOWN_CMD_PIN, exc)
                break
            time.sleep(SHUTDOWN_POLL_SEC)

    def stop(self, shutting_down: bool) -> None:
        if not self.available or GPIO is None:
            return
        # Keep BCM 25 HIGH during shutdown (and by default on normal exit so
        # Sleepy Pi 2 does not assume the Pi crashed and cut 5V power).
        if not shutting_down and not KEEP_HANDSHAKE_HIGH_ON_EXIT:
            try:
                GPIO.cleanup((SHUTDOWN_CMD_PIN, HANDSHAKE_PIN))
            except Exception:
                pass


# ---------------------------------------------------------------------------
# SCD-30 I2C Driver (Sensirion protocol over smbus2 with STOP/START & CRC-8)
# ---------------------------------------------------------------------------
class Scd30Reader:
    def __init__(self, bus_num: int = SCD30_I2C_BUS, address: int = SCD30_I2C_ADDR) -> None:
        self.bus_num = bus_num
        self.address = address
        self.bus = None

    def open_and_start(self, interval_sec: int = SCD30_HW_INTERVAL_SEC) -> None:
        if SMBus is None or i2c_msg is None:
            raise RuntimeError("python3-smbus2 not installed")
        self.close()
        self.bus = SMBus(self.bus_num)
        interval_sec = max(2, min(1800, int(interval_sec)))
        self._write_cmd_arg(0x4600, interval_sec)
        time.sleep(0.02)
        self._write_cmd_arg(0x0010, 0x0000)
        time.sleep(0.02)

    def close(self) -> None:
        if self.bus is not None:
            try:
                self.bus.close()
            except OSError:
                pass
            self.bus = None

    def _write_raw(self, payload: bytes) -> None:
        msg = i2c_msg.write(self.address, list(payload))
        self.bus.i2c_rdwr(msg)

    def _read_raw(self, length: int) -> bytes:
        msg = i2c_msg.read(self.address, length)
        self.bus.i2c_rdwr(msg)
        return bytes(msg)

    def _write_cmd_arg(self, cmd: int, arg: int) -> None:
        arg_bytes = struct.pack(">H", arg)
        payload = struct.pack(">H", cmd) + arg_bytes + bytes([sensirion_crc8(arg_bytes)])
        self._write_raw(payload)

    def data_ready(self) -> bool:
        self._write_raw(b"\x02\x02")
        time.sleep(0.005)
        raw = self._read_raw(3)
        if sensirion_crc8(raw[:2]) != raw[2]:
            raise IOError("SCD-30 data-ready CRC mismatch")
        return struct.unpack(">H", raw[:2])[0] == 1

    def read_measurement(self) -> tuple[float, float, float]:
        self._write_raw(b"\x03\x00")
        time.sleep(0.005)
        raw = self._read_raw(18)
        for i in range(0, 18, 3):
            if sensirion_crc8(raw[i : i + 2]) != raw[i + 2]:
                raise IOError(f"SCD-30 measurement CRC mismatch at word {i // 3}")

        def unpack_f32(offset: int) -> float:
            b = bytes([raw[offset], raw[offset + 1], raw[offset + 3], raw[offset + 4]])
            return struct.unpack(">f", b)[0]

        co2_ppm = unpack_f32(0)
        temp_c = unpack_f32(6)
        rh_pct = unpack_f32(12)
        if not (0.0 <= co2_ppm <= 40000.0 and -40.0 <= temp_c <= 85.0 and 0.0 <= rh_pct <= 100.0):
            raise IOError(f"SCD-30 out-of-range sample: co2={co2_ppm}, t={temp_c}, rh={rh_pct}")
        return co2_ppm, temp_c, rh_pct


# ---------------------------------------------------------------------------
# Thread-Safe Telemetry State
# ---------------------------------------------------------------------------
@dataclass
class FrameRecord:
    ts_ms: str
    row_type: str
    can_id: int
    id_str: str
    ext: str
    rtr: str
    dlc: str
    data_hex: str
    note: str


@dataclass
class TelemetryState:
    lock: threading.Lock = field(default_factory=threading.Lock)
    start_mono: float = field(default_factory=time.monotonic)

    # Link & file metadata
    conn_status: str = "SEARCHING"
    port_name: str = "—"
    csv_filename: str = "—"
    gps_filename_locked: bool = False
    uart_linked: bool = False
    neo_led: str = "RED"
    can_rx_total: int = 0
    can_rx_window: collections.deque = field(default_factory=lambda: collections.deque(maxlen=250))
    int_total: int = 0
    last_stat_sweep: str = "—"
    last_feather_ts_ms: Optional[int] = None
    last_feather_mono: float = 0.0
    last_seen_ids: dict = field(default_factory=dict)  # can_id -> monotonic time

    # Decoded Yukon HS-CAN signals
    vin_514: str = ""
    vin_4e1: str = ""
    power_mode_raw: Optional[int] = None
    power_mode_text: str = "—"
    power_mode_color: str = FG_MUTED
    remote_start_active: Optional[bool] = None
    pwr_b7_raw: Optional[int] = None
    rpm_0c9: Optional[float] = None
    coolant_c_4c1: Optional[int] = None
    can_volt_12a: Optional[float] = None
    counter_3f9: Optional[int] = None
    counter_3f9_hex: str = "—"
    b2_134_hex: str = "—"
    full_134_hex: str = "—"
    frame_191_hex: str = "—"
    frame_1ed_hex: str = "—"
    b6_1ed_raw: Optional[int] = None
    frame_1ef_hex: str = "—"
    frame_3c1_hex: str = "—"
    frame_3c9_hex: str = "—"
    bench_frames: dict = field(default_factory=dict)
    fuel_candidates_3fx: dict = field(default_factory=dict)

    # Feather I2C/GPS Sensors
    ina_online: bool = False
    ina_bus_v: Optional[float] = None
    ina_shunt_mv: Optional[float] = None
    ina_curr_a: Optional[float] = None
    ina_pow_w: Optional[float] = None
    ina_energy_j: Optional[float] = None
    ina_die_c: Optional[float] = None
    ina_alert: int = 0
    ina_history_v: collections.deque = field(default_factory=lambda: collections.deque(maxlen=SPARKLINE_POINTS))
    can_history_v: collections.deque = field(default_factory=lambda: collections.deque(maxlen=SPARKLINE_POINTS))
    ina_seq: int = 0

    imu_online: bool = False
    ax: float = 0.0
    ay: float = 0.0
    az: float = 0.0
    gx: float = 0.0
    gy: float = 0.0
    gz: float = 0.0
    imu_temp_c: Optional[float] = None
    imu_wakes: int = 0
    imu_drdy: int = 0
    imu_seq: int = 0

    mag_online: bool = False
    mx: float = 0.0
    my: float = 0.0
    mz: float = 0.0
    hdg_deg: float = 0.0
    mag_st: str = "—"

    gps_en: bool = False
    gps_fix: bool = False
    gps_q: int = 0
    gps_sats: int = 0
    gps_hdop: Optional[float] = None
    gps_utc: str = "—"
    gps_lat: Optional[float] = None
    gps_lon: Optional[float] = None
    gps_mph: Optional[float] = None
    gps_course: Optional[float] = None
    gps_alt_m: Optional[float] = None
    gps_alt_ft: Optional[float] = None

    # Raspberry Pi I2C SCD-30
    scd_status: str = "INIT"   # INIT | ONLINE | OFFLINE | NO LIB | DISABLED
    scd_co2_ppm: Optional[float] = None
    scd_temp_c: Optional[float] = None
    scd_rh_pct: Optional[float] = None
    scd_dew_c: Optional[float] = None
    scd_err_count: int = 0
    scd_last_ok_mono: float = 0.0
    scd_history_co2: collections.deque = field(default_factory=lambda: collections.deque(maxlen=SPARKLINE_POINTS))
    scd_history_rh: collections.deque = field(default_factory=lambda: collections.deque(maxlen=SPARKLINE_POINTS))
    scd_seq: int = 0

    # Live scrolling feeds
    raw_frames: collections.deque = field(default_factory=lambda: collections.deque(maxlen=RAW_CAN_BUFFER_SIZE))
    raw_seq: int = 0
    int_events: collections.deque = field(default_factory=lambda: collections.deque(maxlen=80))
    int_seq: int = 0

    def reset_after_fw_update(self) -> None:
        with self.lock:
            self.uart_linked = False
            self.ina_online = False
            self.last_feather_ts_ms = None
            self.last_feather_mono = 0.0
            self.last_seen_ids.clear()
            self.conn_status = "RECONNECT"
            self.port_name = "—"

    def is_uart_linked(self) -> bool:
        with self.lock:
            return self.uart_linked

    def estimate_timestamp_ms(self) -> int:
        now = time.monotonic()
        with self.lock:
            if self.last_feather_ts_ms is not None:
                return self.last_feather_ts_ms + int((now - self.last_feather_mono) * 1000)
            return int((now - self.start_mono) * 1000)

    def record_scd_sample(self, ts_ms: int, co2: float, temp_c: float, rh: float, dew_c: float, note: str) -> None:
        now = time.monotonic()
        with self.lock:
            self.scd_status = "ONLINE"
            self.scd_co2_ppm = co2
            self.scd_temp_c = temp_c
            self.scd_rh_pct = rh
            self.scd_dew_c = dew_c
            self.scd_last_ok_mono = now
            self.scd_history_co2.append(co2)
            self.scd_history_rh.append(rh)
            self.scd_seq += 1
            self.raw_seq += 1
            self.raw_frames.append(
                FrameRecord(str(ts_ms), "SCD", SCD30_I2C_ADDR, f"0x{SCD30_I2C_ADDR:03X}", "0", "0", "0", "", note)
            )

    def record_scd_state(self, ts_ms: int, status: str, note: str, count_err: bool = False) -> None:
        with self.lock:
            self.scd_status = status
            if count_err:
                self.scd_err_count += 1
            self.scd_seq += 1
            self.raw_seq += 1
            self.raw_frames.append(
                FrameRecord(str(ts_ms), "SCD", SCD30_I2C_ADDR, f"0x{SCD30_I2C_ADDR:03X}", "0", "0", "0", "", note)
            )

    def update_from_csv_line(self, line: str) -> Optional[datetime]:
        stripped = line.strip()
        if not stripped or stripped == CSV_HEADER:
            return None

        parts = stripped.split(",", 7)
        if len(parts) < 8:
            return None

        ts_ms, row_type, id_str, ext, rtr, dlc, data_hex, note = parts
        try:
            can_id = int(id_str, 16)
        except ValueError:
            can_id = 0

        now_mono = time.monotonic()
        detected_gps_dt: Optional[datetime] = None

        with self.lock:
            try:
                self.last_feather_ts_ms = int(ts_ms)
                self.last_feather_mono = now_mono
            except ValueError:
                pass

            if row_type == "RX":
                self.can_rx_total += 1
                self.can_rx_window.append(now_mono)
                self.last_seen_ids[can_id] = now_mono
                raw = parse_hex_bytes(data_hex)
                self._decode_can_frame(can_id, data_hex, raw, ts_ms)
                self.raw_seq += 1
                self.raw_frames.append(
                    FrameRecord(ts_ms, row_type, can_id, id_str, ext, rtr, dlc, data_hex, note)
                )

            elif row_type == "INA":
                kv = parse_kv_note(note)
                if kv.get("status") == "OFFLINE":
                    self.ina_online = False
                else:
                    self.ina_online = True
                    self.ina_bus_v = try_parse_float(kv, "bus_v")
                    self.ina_shunt_mv = try_parse_float(kv, "shunt_mv")
                    self.ina_curr_a = try_parse_float(kv, "curr_a")
                    self.ina_pow_w = try_parse_float(kv, "pow_w")
                    self.ina_energy_j = try_parse_float(kv, "energy_j")
                    self.ina_die_c = try_parse_float(kv, "die_c")
                    self.ina_alert = try_parse_int(kv, "alert") or 0
                    if self.ina_bus_v is not None:
                        self.ina_history_v.append(self.ina_bus_v)
                        self.can_history_v.append(self.can_volt_12a)
                self.ina_seq += 1

            elif row_type == "IMU":
                kv = parse_kv_note(note)
                if kv.get("status") == "OFFLINE":
                    self.imu_online = False
                else:
                    self.imu_online = True
                    self.ax = try_parse_float(kv, "ax") or 0.0
                    self.ay = try_parse_float(kv, "ay") or 0.0
                    self.az = try_parse_float(kv, "az") or 0.0
                    self.gx = try_parse_float(kv, "gx") or 0.0
                    self.gy = try_parse_float(kv, "gy") or 0.0
                    self.gz = try_parse_float(kv, "gz") or 0.0
                    self.imu_temp_c = try_parse_float(kv, "temp_c")
                    self.imu_wakes = try_parse_int(kv, "int1_wakes") or 0
                    self.imu_drdy = try_parse_int(kv, "int2_drdy") or 0
                self.imu_seq += 1

            elif row_type == "MAG":
                kv = parse_kv_note(note)
                if kv.get("status") in ("OFFLINE", "READ_FAIL"):
                    self.mag_online = False
                    if "st" in kv:
                        self.mag_st = kv["st"]
                else:
                    self.mag_online = True
                    self.mx = try_parse_float(kv, "mx") or 0.0
                    self.my = try_parse_float(kv, "my") or 0.0
                    self.mz = try_parse_float(kv, "mz") or 0.0
                    self.hdg_deg = try_parse_float(kv, "hdg_deg") or 0.0
                    self.mag_st = kv.get("st", "—")
                self.imu_seq += 1

            elif row_type == "GPS":
                kv = parse_kv_note(note)
                self.gps_en = kv.get("en") == "1"
                self.gps_fix = kv.get("fix") == "1"
                self.gps_q = try_parse_int(kv, "q") or 0
                self.gps_sats = try_parse_int(kv, "sats") or 0
                self.gps_hdop = try_parse_float(kv, "hdop")
                if "utc" in kv:
                    self.gps_utc = kv["utc"]
                self.gps_lat = try_parse_float(kv, "lat") if self.gps_fix else None
                self.gps_lon = try_parse_float(kv, "lon") if self.gps_fix else None
                self.gps_mph = try_parse_float(kv, "mph") if self.gps_fix else None
                self.gps_course = try_parse_float(kv, "course") if self.gps_fix else None
                self.gps_alt_m = try_parse_float(kv, "alt_m") if self.gps_fix else None
                self.gps_alt_ft = try_parse_float(kv, "alt_ft") if self.gps_fix else None
                if self.gps_en:
                    detected_gps_dt = parse_valid_gps_utc(note)

            elif row_type == "INT":
                self.int_total += 1
                self.int_seq += 1
                self.int_events.appendleft(f"[{ts_ms} ms] {note}")
                self.raw_seq += 1
                self.raw_frames.append(
                    FrameRecord(ts_ms, row_type, can_id, id_str, ext, rtr, dlc, data_hex, note)
                )

            elif row_type == "STAT":
                kv = parse_kv_note(note)
                self.last_stat_sweep = kv.get("sweep", "—")
                self.uart_linked = kv.get("uart") == "1"
                self.neo_led = kv.get("led", self.neo_led)
                self.raw_seq += 1
                self.raw_frames.append(
                    FrameRecord(ts_ms, row_type, can_id, id_str, ext, rtr, dlc, data_hex, note)
                )

            elif row_type == "SYS":
                kv = parse_kv_note(note)
                if kv.get("cmd") == "UART_LINK":
                    self.uart_linked = kv.get("state") == "1"
                self.raw_seq += 1
                self.raw_frames.append(
                    FrameRecord(ts_ms, row_type, can_id, id_str, ext, rtr, dlc, data_hex, note)
                )

        return detected_gps_dt

    def _decode_can_frame(self, can_id: int, data_hex: str, raw: bytes, ts_ms: str) -> None:
        if can_id == 0x514 and raw:
            txt = ascii_printable(raw)
            if txt:
                self.vin_514 = txt
        elif can_id == 0x4E1 and raw:
            txt = ascii_printable(raw)
            if txt:
                self.vin_4e1 = txt
        elif can_id == 0x1F1:
            if len(raw) >= 1:
                b0 = raw[0]
                self.power_mode_raw = b0
                label, color = POWER_MODE_MAP.get(b0, (f"UNK (0x{b0:02X})", ACCENT_AMBER))
                self.power_mode_text = label
                self.power_mode_color = color
            if len(raw) >= 2:
                self.remote_start_active = bool(raw[1] & 0x80)
            if len(raw) >= 8:
                self.pwr_b7_raw = raw[7]
        elif can_id == 0x0C9 and len(raw) >= 3:
            self.rpm_0c9 = ((raw[1] << 8) | raw[2]) / 4.0
        elif can_id == 0x4C1 and len(raw) >= 3:
            self.coolant_c_4c1 = raw[2] - 40
        elif can_id == 0x12A and len(raw) >= 6:
            self.can_volt_12a = raw[5] / 8.0
        elif can_id == 0x3F9 and len(raw) >= 3:
            self.counter_3f9 = (raw[1] << 8) | raw[2]
            self.counter_3f9_hex = f"{raw[1]:02X} {raw[2]:02X}"
        elif can_id == 0x134:
            self.full_134_hex = data_hex
            if len(raw) >= 3:
                self.b2_134_hex = f"0x{raw[2]:02X}"
        elif can_id == 0x191:
            self.frame_191_hex = data_hex
        elif can_id == 0x1ED:
            self.frame_1ed_hex = data_hex
            if len(raw) >= 7:
                self.b6_1ed_raw = raw[6]
        elif can_id == 0x1EF:
            self.frame_1ef_hex = data_hex
        elif can_id == 0x3C1:
            self.frame_3c1_hex = data_hex
        elif can_id == 0x3C9:
            self.frame_3c9_hex = data_hex

        if 0x3F0 <= can_id <= 0x3FF:
            entry = self.fuel_candidates_3fx.get(can_id)
            if entry is None:
                self.fuel_candidates_3fx[can_id] = [data_hex, 1, ts_ms]
            else:
                if entry[0] != data_hex:
                    entry[0] = data_hex
                    entry[1] += 1
                entry[2] = ts_ms

        if can_id in BENCH_IDS:
            as_txt = ascii_printable(raw) if can_id in (0x012, 0xABCDEF) else ""
            self.bench_frames[can_id] = (data_hex, as_txt)


# ---------------------------------------------------------------------------
# Serial, SCD-30 & CSV Session Controller
# ---------------------------------------------------------------------------
class LoggerController:
    def __init__(self, state: TelemetryState) -> None:
        self.state = state
        self.cmd_queue: queue.Queue[str] = queue.Queue()
        self.view_lock = threading.Lock()
        self.active_view: str = "DECODED"
        self.pending_view: Optional[str] = None

        self.ser_lock = threading.Lock()
        self.file_lock = threading.Lock()
        self.ser: Optional[serial.Serial] = None
        self.log_file = None
        self.log_path: Optional[Path] = None
        self.pending_stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.gps_renamed = False
        self.log_off_sent = False

        self.fw_pause_requested = threading.Event()
        self.fw_serial_busy = threading.Event()
        self.fw_update_active = threading.Event()
        self.last_connected_port: Optional[str] = None

        self.connect_gen = 0
        self.connect_cond = threading.Condition(threading.Lock())

        self.serial_thread: Optional[threading.Thread] = None
        self.scd_thread: Optional[threading.Thread] = None

    def get_active_view(self) -> str:
        with self.view_lock:
            return self.active_view

    def set_active_view(self, view_name: str, queue_send: bool = True) -> None:
        v = view_name.strip().upper()
        with self.view_lock:
            changed = (v != self.active_view)
            self.active_view = v
            if queue_send and changed:
                self.pending_view = v

    def _pop_pending_view(self) -> Optional[str]:
        with self.view_lock:
            v = self.pending_view
            self.pending_view = None
            return v

    def get_connect_gen(self) -> int:
        with self.connect_cond:
            return self.connect_gen

    def wait_for_uart_reconnect(self, prev_gen: int, timeout_sec: float = UART_RECONNECT_WAIT_SEC) -> Optional[str]:
        deadline = time.monotonic() + timeout_sec
        with self.connect_cond:
            while self.connect_gen <= prev_gen and not is_stopping():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self.connect_cond.wait(timeout=min(0.25, remaining))
            if self.connect_gen > prev_gen:
                return self.last_connected_port
            return None

    def wait_for_uart_ack(self, timeout_sec: float = UART_ACK_WAIT_SEC) -> bool:
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline and not is_stopping():
            if self.state.is_uart_linked():
                return True
            time.sleep(0.1)
        return self.state.is_uart_linked()

    def pause_for_fw_update(self, timeout: float = 4.0) -> bool:
        self.fw_pause_requested.set()
        deadline = time.monotonic() + timeout
        while self.fw_serial_busy.is_set() and time.monotonic() < deadline:
            if self.serial_thread is None or not self.serial_thread.is_alive():
                break
            time.sleep(0.05)
        if self.fw_serial_busy.is_set() and self.serial_thread is not None and self.serial_thread.is_alive():
            return False
        self.close_serial_safe()
        return True

    def resume_after_fw_update(self) -> None:
        self.fw_pause_requested.clear()

    def log_sys_event(self, note: str, force_fsync: bool = True) -> None:
        ts_ms = self.state.estimate_timestamp_ms()
        line = f"{ts_ms},SYS,0x000,0,0,0,,{note}"
        self.write_csv_line(line + "\n", force_fsync=force_fsync)
        self.state.update_from_csv_line(line)

    def open_initial_csv(self) -> None:
        with self.file_lock:
            if self.log_file is not None and not self.log_file.closed:
                return
            DESKTOP_DIR.mkdir(parents=True, exist_ok=True)
            self.log_path = unique_path(DESKTOP_DIR, f"yukon_PENDING_{self.pending_stamp}")
            self.log_file = open(self.log_path, "a", encoding="utf-8", buffering=1)
            self.log_file.write(CSV_HEADER + "\n")
            self.log_file.flush()
            os.fsync(self.log_file.fileno())
            log.info("Opened pending CSV on Desktop: %s", self.log_path)
            with self.state.lock:
                self.state.csv_filename = self.log_path.name
                self.state.gps_filename_locked = False

    def rename_csv_with_gps(self, dt_utc: datetime) -> None:
        if self.gps_renamed:
            return
        with self.file_lock:
            if self.gps_renamed or self.log_path is None:
                return
            self._flush_and_close_unlocked()
            target = unique_path(DESKTOP_DIR, f"yukon_{format_log_stamp(dt_utc)}")
            try:
                self.log_path.rename(target)
                self.log_path = target
                self.gps_renamed = True
                log.info("Renamed CSV from first GPS UTC timestamp: %s", target)
            except OSError as exc:
                log.error("Failed to rename CSV to %s: %s", target, exc)
            self.log_file = open(self.log_path, "a", encoding="utf-8", buffering=1)
            with self.state.lock:
                self.state.csv_filename = self.log_path.name
                self.state.gps_filename_locked = self.gps_renamed

    def finalize_csv(self) -> None:
        with self.file_lock:
            self._flush_and_close_unlocked()
            if not self.gps_renamed and self.log_path is not None and self.log_path.exists():
                target = unique_path(DESKTOP_DIR, f"yukon_NO_GPS_{self.pending_stamp}")
                try:
                    self.log_path.rename(target)
                    self.log_path = target
                    log.info("No valid GPS timestamp received; saved as %s", target)
                    with self.state.lock:
                        self.state.csv_filename = target.name
                except OSError as exc:
                    log.error("Could not finalize NO_GPS filename: %s", exc)
        subprocess.run(["sync"], check=False)

    def _flush_and_close_unlocked(self) -> None:
        if self.log_file is None or self.log_file.closed:
            return
        try:
            self.log_file.flush()
            os.fsync(self.log_file.fileno())
        except OSError as exc:
            log.error("Error flushing CSV: %s", exc)
        finally:
            try:
                self.log_file.close()
            except OSError:
                pass

    def write_csv_line(self, text: str, force_fsync: bool = False) -> None:
        with self.file_lock:
            if self.log_file is None or self.log_file.closed:
                return
            if text:
                self.log_file.write(text)
            if force_fsync:
                self.log_file.flush()
                os.fsync(self.log_file.fileno())

    def send_command(self, cmd: str) -> bool:
        payload = (cmd.strip() + "\n").encode("ascii", errors="ignore")
        with self.ser_lock:
            if self.ser is None or not self.ser.is_open:
                return False
            try:
                self.ser.write(payload)
                self.ser.flush()
                return True
            except (serial.SerialException, OSError) as exc:
                log.warning("Failed sending %r: %s", cmd, exc)
                return False

    def send_log_off_safe(self, reason: str) -> None:
        with self.ser_lock:
            if self.log_off_sent or self.ser is None or not self.ser.is_open:
                return
            try:
                self.ser.write(b"LOG_OFF\n")
                self.ser.flush()
                time.sleep(0.08)
                self.log_off_sent = True
                log.info("Sent LOG_OFF to Feather (%s).", reason)
            except (serial.SerialException, OSError) as exc:
                log.warning("Could not send LOG_OFF (%s): %s", reason, exc)

    def close_serial_safe(self) -> None:
        with self.ser_lock:
            if self.ser is not None:
                try:
                    self.ser.close()
                except OSError:
                    pass
                self.ser = None

    def queue_command(self, cmd: str) -> None:
        self.cmd_queue.put(cmd)

    def start(self, initial_view: str) -> None:
        self.set_active_view(initial_view, queue_send=False)
        self.open_initial_csv()
        self.fw_serial_busy.set()
        self.serial_thread = threading.Thread(
            target=self._run_serial_loop, name="feather_serial", daemon=True
        )
        self.serial_thread.start()

        self.scd_thread = threading.Thread(
            target=self._run_scd30_loop, name="rpi_scd30", daemon=True
        )
        self.scd_thread.start()

    def stop(self, reason: str = "shutdown", join_timeout: float = 2.0) -> None:
        with self.state.lock:
            self.state.conn_status = "STOPPING"
        if self.fw_update_active.is_set():
            log.warning("Stop requested while firmware update is active!")
        self.send_log_off_safe(reason)
        cur = threading.current_thread()
        for t in (self.serial_thread, self.scd_thread):
            if t is not None and t.is_alive() and cur is not t:
                t.join(timeout=join_timeout)
        self.send_log_off_safe(reason)
        self.close_serial_safe()
        self.finalize_csv()

    def _run_scd30_loop(self) -> None:
        if not SCD30_ENABLED:
            ts_ms = self.state.estimate_timestamp_ms()
            self.state.record_scd_state(ts_ms, "DISABLED", "status=DISABLED;src=RPI_I2C")
            return
        if SMBus is None or i2c_msg is None:
            log.warning("python3-smbus2 not installed — SCD-30 polling disabled.")
            ts_ms = self.state.estimate_timestamp_ms()
            self.state.record_scd_state(ts_ms, "NO LIB", "status=NO_SMBUS2;src=RPI_I2C")
            return

        reader = Scd30Reader(SCD30_I2C_BUS, SCD30_I2C_ADDR)
        online = False
        offline_logged = False
        last_log_mono = 0.0

        try:
            while not is_stopping():
                if not online:
                    try:
                        reader.open_and_start(SCD30_HW_INTERVAL_SEC)
                        online = True
                        offline_logged = False
                        log.info("SCD-30 online on I2C bus %d @ 0x%02X.", SCD30_I2C_BUS, SCD30_I2C_ADDR)
                        ts_ms = self.state.estimate_timestamp_ms()
                        self.state.record_scd_state(ts_ms, "ONLINE", "status=ONLINE;src=RPI_I2C")
                    except (OSError, IOError, RuntimeError) as exc:
                        if not offline_logged:
                            log.warning("SCD-30 offline on I2C bus %d @ 0x%02X: %s", SCD30_I2C_BUS, SCD30_I2C_ADDR, exc)
                            ts_ms = self.state.estimate_timestamp_ms()
                            note = "status=OFFLINE;src=RPI_I2C"
                            self.state.record_scd_state(ts_ms, "OFFLINE", note, count_err=True)
                            self.write_csv_line(f"{ts_ms},SCD,0x{SCD30_I2C_ADDR:03X},0,0,0,,{note}\n")
                            offline_logged = True
                        sleep_interruptible(SCD30_RETRY_SEC)
                        continue

                interval = SCD30_ACTIVE_LOG_SEC if self.get_active_view() == "CABIN" else SCD30_BG_LOG_SEC
                now = time.monotonic()
                if now - last_log_mono < interval:
                    sleep_interruptible(min(0.25, interval - (now - last_log_mono)))
                    continue

                try:
                    if reader.data_ready():
                        co2, temp_c, rh = reader.read_measurement()
                        dp_c = calc_dew_point_c(temp_c, rh)
                        ts_ms = self.state.estimate_timestamp_ms()
                        note = (
                            f"co2_ppm={co2:.1f};temp_c={temp_c:.2f};"
                            f"rh_pct={rh:.1f};dp_c={dp_c:.1f};src=RPI_I2C"
                        )
                        self.state.record_scd_sample(ts_ms, co2, temp_c, rh, dp_c, note)
                        self.write_csv_line(f"{ts_ms},SCD,0x{SCD30_I2C_ADDR:03X},0,0,0,,{note}\n")
                        last_log_mono = time.monotonic()
                    else:
                        sleep_interruptible(0.2)
                except (OSError, IOError) as exc:
                    log.warning("SCD-30 read error (%s); reinitializing.", exc)
                    online = False
                    reader.close()
                    ts_ms = self.state.estimate_timestamp_ms()
                    note = "status=READ_ERR;src=RPI_I2C"
                    self.state.record_scd_state(ts_ms, "OFFLINE", note, count_err=True)
                    self.write_csv_line(f"{ts_ms},SCD,0x{SCD30_I2C_ADDR:03X},0,0,0,,{note}\n")
                    offline_logged = True
                    sleep_interruptible(SCD30_RETRY_SEC)
        finally:
            reader.close()

    def _run_serial_loop(self) -> None:
        self.fw_serial_busy.set()
        try:
            while not is_stopping():
                if self.fw_pause_requested.is_set():
                    self.send_log_off_safe("fw_update")
                    self.close_serial_safe()
                    with self.state.lock:
                        self.state.conn_status = "UPDATING FW"
                        self.state.uart_linked = False
                        self.state.port_name = "—"
                    self.fw_serial_busy.clear()
                    while self.fw_pause_requested.is_set() and not is_stopping():
                        time.sleep(0.1)
                    if is_stopping():
                        break
                    self.fw_serial_busy.set()
                    continue

                port_name = find_feather_port()
                if not port_name:
                    with self.state.lock:
                        self.state.conn_status = "SEARCHING"
                        self.state.port_name = "—"
                    sleep_interruptible(RECONNECT_DELAY_SEC, self.fw_pause_requested)
                    continue

                if self.fw_pause_requested.is_set():
                    continue

                try:
                    ser = serial.Serial(
                        port=port_name,
                        baudrate=BAUD_RATE,
                        timeout=SERIAL_TIMEOUT_SEC,
                    )
                    # Clean USB CDC session reset at 115200 baud (won't trigger 1200-baud bootloader)
                    ser.dtr = False
                    time.sleep(0.05)
                    ser.dtr = True
                    ser.reset_input_buffer()
                    ser.reset_output_buffer()
                    time.sleep(0.1)

                    with self.ser_lock:
                        self.ser = ser
                        self.log_off_sent = False
                        self.last_connected_port = port_name

                    with self.state.lock:
                        self.state.conn_status = "CONNECTED"
                        self.state.port_name = port_name

                    log.info("Connected to Feather M4 on %s — sending LOG_ON.", port_name)
                    if not self.send_command("LOG_ON"):
                        raise serial.SerialException("Failed to send initial LOG_ON")

                    time.sleep(0.05)  # Brief settle before syncing active dashboard view
                    init_view = self.get_active_view()
                    self._pop_pending_view()
                    log.info("Syncing active view to Feather: VIEW:%s", init_view)
                    self.send_command(f"VIEW:{init_view}")

                    with self.connect_cond:
                        self.connect_gen += 1
                        self.connect_cond.notify_all()

                    while not self.cmd_queue.empty():
                        try:
                            self.cmd_queue.get_nowait()
                        except queue.Empty:
                            break

                    line_buf = bytearray()
                    last_fsync = time.monotonic()
                    last_keepalive = time.monotonic()

                    while not is_stopping() and not self.fw_pause_requested.is_set():
                        pview = self._pop_pending_view()
                        if pview is not None:
                            log.info("Sending view change to Feather: VIEW:%s", pview)
                            self.send_command(f"VIEW:{pview}")

                        while not self.cmd_queue.empty():
                            try:
                                cmd = self.cmd_queue.get_nowait()
                            except queue.Empty:
                                break
                            log.info("Sending command: %s", cmd)
                            self.send_command(cmd)

                        now = time.monotonic()
                        if UART_KEEPALIVE_SEC > 0 and (now - last_keepalive) >= UART_KEEPALIVE_SEC:
                            self.send_command("LOG_ON")
                            last_keepalive = now

                        try:
                            raw_chunk = ser.readline()
                        except (serial.SerialException, OSError, TypeError, AttributeError):
                            if is_stopping() or self.fw_pause_requested.is_set():
                                break
                            raise

                        if is_stopping() or self.fw_pause_requested.is_set():
                            break

                        if not raw_chunk:
                            if now - last_fsync >= FLUSH_INTERVAL_SEC:
                                self.write_csv_line("", force_fsync=True)
                                last_fsync = now
                            continue

                        line_buf.extend(raw_chunk)
                        if len(line_buf) > MAX_SERIAL_LINE_BYTES and not line_buf.endswith(b"\n"):
                            log.warning(
                                "Discarding oversized unterminated serial buffer (%d bytes).",
                                len(line_buf),
                            )
                            line_buf.clear()
                            continue
                        if not line_buf.endswith(b"\n"):
                            continue

                        text = bytes(line_buf).decode("utf-8", errors="replace").replace("\r\n", "\n")
                        line_buf.clear()
                        stripped = text.strip()

                        if stripped and stripped != CSV_HEADER:
                            if len(stripped.split(",", 7)) == 8:
                                self.write_csv_line(stripped + "\n")
                                gps_dt = self.state.update_from_csv_line(stripped)
                                if gps_dt is not None and not self.gps_renamed:
                                    self.rename_csv_with_gps(gps_dt)
                            else:
                                log.debug("Ignoring non-CSV serial line: %r", stripped[:120])

                        now = time.monotonic()
                        if now - last_fsync >= FLUSH_INTERVAL_SEC:
                            self.write_csv_line("", force_fsync=True)
                            last_fsync = now

                except (serial.SerialException, OSError) as exc:
                    if not is_stopping() and not self.fw_pause_requested.is_set():
                        log.warning("Serial error (%s); reconnecting in %.1fs...", exc, RECONNECT_DELAY_SEC)
                        with self.state.lock:
                            self.state.conn_status = "RECONNECT"
                            self.state.uart_linked = False
                        self.close_serial_safe()
                        sleep_interruptible(RECONNECT_DELAY_SEC, self.fw_pause_requested)
                finally:
                    if is_stopping() or self.fw_pause_requested.is_set():
                        self.send_log_off_safe("fw_update" if self.fw_pause_requested.is_set() else "worker_exit")
                    self.close_serial_safe()

        except BaseException:
            log.error("Unhandled crash in serial worker thread:\n%s", traceback.format_exc())
            crash_requested.set()
            stop_requested.set()
            self.send_log_off_safe("worker_crash")
            self.close_serial_safe()
        finally:
            self.fw_serial_busy.clear()


# ---------------------------------------------------------------------------
# Helpers, GitHub curl Download & Firmware Update Routines
# ---------------------------------------------------------------------------
def is_stopping() -> bool:
    return shutdown_requested.is_set() or stop_requested.is_set() or crash_requested.is_set()


def handle_os_signal(signum, _frame) -> None:
    log.info("Received signal %d — stopping logger cleanly.", signum)
    stop_requested.set()


def sleep_interruptible(seconds: float, abort_event: Optional[threading.Event] = None) -> bool:
    deadline = time.monotonic() + max(0.0, seconds)
    while time.monotonic() < deadline:
        if is_stopping() or (abort_event is not None and abort_event.is_set()):
            return True
        time.sleep(min(0.1, deadline - time.monotonic()))
    return is_stopping() or (abort_event is not None and abort_event.is_set())


def find_adafruit_port_info():
    for port in serial.tools.list_ports.comports():
        if TARGET_SERIAL_NUMBER and port.serial_number != TARGET_SERIAL_NUMBER:
            continue
        if port.vid == ADAFRUIT_VID:
            return port
        meta = " ".join(filter(None, [port.description, port.manufacturer, port.product])).lower()
        if "adafruit" in meta or "feather" in meta:
            return port
    return None


def find_feather_port() -> Optional[str]:
    port = find_adafruit_port_info()
    if port is None:
        return None
    if port.vid == ADAFRUIT_VID:
        log.info(
            "Found Adafruit device: %s (%s, VID:PID=%04X:%04X, SN=%s)",
            port.device,
            port.description,
            port.vid,
            port.pid or 0,
            port.serial_number,
        )
    else:
        log.info("Found Feather device via descriptor: %s (%s)", port.device, port.description)
    return port.device


def touch_1200_baud_reset(port_name: str) -> None:
    """Triggers Arduino/Adafruit SAMD51/SAME51 USB CDC bootloader reset."""
    ser = None
    try:
        ser = serial.Serial(port=port_name, baudrate=1200, timeout=0.5)
        ser.dtr = False
        time.sleep(0.05)
    except (serial.SerialException, OSError):
        pass  # Disconnect during reset is expected
    finally:
        if ser is not None:
            try:
                ser.close()
            except OSError:
                pass


def find_bootloader_port(
    old_port: Optional[str],
    old_pid: Optional[int],
    existing_other_ports: set[tuple[str, Optional[int]]],
    timeout_sec: float = BOOTLOADER_WAIT_SEC,
) -> Optional[str]:
    deadline = time.monotonic() + timeout_sec
    saw_disconnect = (old_port is None)
    while time.monotonic() < deadline and not is_stopping():
        matches = [
            p for p in serial.tools.list_ports.comports()
            if p.vid == ADAFRUIT_VID and (p.device, p.pid) not in existing_other_ports
        ]
        if old_port is not None:
            still_old = any(p.device == old_port and p.pid == old_pid for p in matches)
            if not still_old:
                saw_disconnect = True
        for p in matches:
            if p.device != old_port or p.pid != old_pid or saw_disconnect:
                time.sleep(0.5)  # Allow kernel to bind ttyACM node cleanly
                return p.device
        time.sleep(0.15)
    return None


def detect_network_state() -> tuple[bool, str]:
    """Returns (has_link, description). Checks Wi-Fi (wl*) first, then wired/USB."""
    net_dir = Path("/sys/class/net")
    if not net_dir.is_dir():
        return True, "network state unknown"
    wifi_up: list[str] = []
    other_up: list[str] = []
    for iface in sorted(net_dir.iterdir()):
        name = iface.name
        if name == "lo":
            continue
        state_file = iface / "operstate"
        try:
            oper = state_file.read_text(encoding="utf-8").strip().lower()
        except OSError:
            continue
        if oper == "up":
            if name.startswith(("wlan", "wl")):
                wifi_up.append(name)
            elif name.startswith(("eth", "en", "usb")):
                other_up.append(name)
    if wifi_up:
        return True, f"Wi-Fi link up ({', '.join(wifi_up)})"
    if other_up:
        return True, f"Network link up ({', '.join(other_up)})"
    return False, "No active Wi-Fi/network interface"


def validate_feather_bin(path: Path) -> tuple[bool, str]:
    """Sanity-checks size, HTML guard, and SAME51J19A Cortex-M4 vector table."""
    try:
        size = path.stat().st_size
        if size < FEATHER_MIN_BIN_BYTES:
            return False, f"File too small ({size} bytes)."
        if size > FEATHER_MAX_BIN_BYTES:
            return False, f"File too large for Feather M4 CAN ({size:,} bytes > {FEATHER_MAX_BIN_BYTES:,})."
        with open(path, "rb") as f:
            head = f.read(64)
    except OSError as exc:
        return False, f"Could not read binary: {exc}"

    lead = head.lstrip().lower()
    if lead.startswith((b"<!doctype", b"<html", b"<head", b"{")):
        return False, "Downloaded file looks like HTML/JSON, not raw firmware .bin (check raw GitHub URL)."

    if len(head) < 8:
        return False, "Binary header truncated."
    sp, reset_vec = struct.unpack("<II", head[:8])
    if not (FEATHER_RAM_START_ADDR <= sp <= FEATHER_RAM_END_ADDR and (sp & 0x3) == 0):
        return False, f"Unexpected stack pointer 0x{sp:08X} (not a valid Feather M4 .bin)."
    if not (FEATHER_APP_START_ADDR <= reset_vec < FEATHER_FLASH_END_ADDR and (reset_vec & 1) == 1):
        return False, (
            f"Unexpected reset vector 0x{reset_vec:08X} "
            f"(expected odd Thumb address in 0x{FEATHER_APP_START_ADDR:08X}–0x{FEATHER_FLASH_END_ADDR - 1:08X})."
        )
    return True, f"Valid Feather M4 binary ({size:,} bytes, SP=0x{sp:08X}, RST=0x{reset_vec:08X})."


def validate_python_script(path: Path) -> tuple[bool, str]:
    """Checks non-empty, not HTML, and valid Python syntax without littering __pycache__."""
    try:
        size = path.stat().st_size
        if size < 500:
            return False, f"Python file too small ({size} bytes)."
        with open(path, "rb") as f:
            head = f.read(64)
    except OSError as exc:
        return False, f"Could not read script: {exc}"

    lead = head.lstrip().lower()
    if lead.startswith((b"<!doctype", b"<html", b"<head")):
        return False, "Downloaded file looks like HTML, not Python (check raw GitHub URL)."

    tmp_pyc = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".pyc", delete=False) as tf:
            tmp_pyc = tf.name
        py_compile.compile(str(path), cfile=tmp_pyc, doraise=True)
    except py_compile.PyCompileError as exc:
        return False, f"Python syntax check failed: {exc}"
    finally:
        if tmp_pyc:
            try:
                os.unlink(tmp_pyc)
            except OSError:
                pass
    return True, f"Valid Python script ({size:,} bytes)."


def curl_download_file(
    url: str,
    dest_path: Path,
    validator: Callable[[Path], tuple[bool, str]],
    mode: int,
    emit: Callable[[str], None],
) -> tuple[str, str]:
    """
    Downloads `url` via `curl` to a temp file in `dest_path.parent`, validates it,
    then atomically replaces `dest_path`.
    Returns (status, message) where status is "OK", "OFFLINE", or "ERROR".
    """
    curl_bin = shutil.which(CURL_BIN) or (CURL_BIN if os.path.isfile(CURL_BIN) else None)
    if not curl_bin:
        return "ERROR", "`curl` not found on PATH."

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=dest_path.parent,
            prefix=f".{dest_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tf:
            tmp_path = Path(tf.name)

        cmd = [
            curl_bin,
            "-fsSL",
            "--retry", "2",
            "--retry-delay", "1",
            "--connect-timeout", str(CURL_CONNECT_TIMEOUT_SEC),
            "--max-time", str(CURL_MAX_TIME_SEC),
            "-o", str(tmp_path),
            url,
        ]
        emit(f"curl -> {dest_path.name}")
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=CURL_MAX_TIME_SEC + 15,
            check=False,
        )
        if res.returncode != 0:
            err_txt = (res.stderr or res.stdout or f"exit code {res.returncode}").strip()
            if res.returncode in (6, 7, 28):
                return "OFFLINE", f"Unreachable ({err_txt})"
            return "ERROR", f"curl failed (code {res.returncode}): {err_txt}"

        valid, vmsg = validator(tmp_path)
        if not valid:
            return "ERROR", vmsg

        os.chmod(tmp_path, mode)
        chown_for_sudo_user(tmp_path)
        os.replace(tmp_path, dest_path)
        tmp_path = None
        return "OK", f"Saved {dest_path} — {vmsg}"
    except subprocess.TimeoutExpired:
        return "OFFLINE", f"curl timed out downloading {url}"
    except Exception as exc:
        return "ERROR", f"Download error: {exc}"
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def run_feather_fw_update(controller: LoggerController, emit: Callable[[str], None]) -> bool:
    """
    Runs in a worker thread:
      1. If connected to Wi-Fi/network, uses curl to download feather_logger.py and
         YukonFeather.bin from raw GitHub URLs to ~/Desktop (with validation).
      2. Pauses UART logger (sends LOG_OFF & closes port).
      3. Triggers 1200-baud bootloader reset and flashes YukonFeather.bin via bossac.
      4. Resets UART connection, sends LOG_ON + active VIEW, and waits for ack.
    """
    if shutdown_requested.is_set():
        emit("ABORTED: Sleepy Pi 2 shutdown is active.")
        return False

    bin_path = DESKTOP_DIR / FW_BIN_NAME
    logger_path = DESKTOP_DIR / LOGGER_SCRIPT_NAME

    # --- Step 1: Download updates from GitHub via curl if online ---
    has_net, net_desc = detect_network_state()
    emit(f"Network check: {net_desc}")

    offline = not has_net
    if has_net:
        py_status, py_msg = curl_download_file(
            LOGGER_UPDATE_URL, logger_path, validate_python_script, 0o755, emit
        )
        if py_status == "OK":
            emit(f"OK: {py_msg}")
            emit("Note: Updated feather_logger.py will take effect on next restart.")
        elif py_status == "OFFLINE":
            offline = True
            emit(f"OFFLINE: {py_msg} — skipping GitHub downloads.")
        else:
            emit(f"WARN (feather_logger.py): {py_msg}")

        if not offline:
            bin_status, bin_msg = curl_download_file(
                FW_BIN_URL, bin_path, validate_feather_bin, 0o644, emit
            )
            if bin_status == "OK":
                emit(f"OK: {bin_msg}")
            elif bin_status == "OFFLINE":
                offline = True
                emit(f"OFFLINE: {bin_msg} — falling back to local Desktop .bin if present.")
            else:
                emit(f"ERROR ({FW_BIN_NAME}): {bin_msg}")
                emit("ABORTED: Fix GitHub firmware error before flashing (avoiding stale local .bin).")
                return False
    else:
        emit("Offline — skipping GitHub download; checking local Desktop firmware...")

    # --- Step 2: Validate local .bin and bossac before touching UART ---
    if not bin_path.is_file():
        emit(
            f"ERROR: {bin_path} not found.\n"
            f"Connect to Wi-Fi or copy {FW_BIN_NAME} to {DESKTOP_DIR} and retry."
        )
        return False

    valid_bin, vbin_msg = validate_feather_bin(bin_path)
    if not valid_bin:
        emit(f"ERROR: Local {bin_path.name} failed validation: {vbin_msg}")
        return False
    emit(f"Firmware ready: {vbin_msg}")

    bossac_bin = shutil.which(BOSSAC_BIN) or (BOSSAC_BIN if os.path.isfile(BOSSAC_BIN) else None)
    if not bossac_bin:
        emit(
            "ERROR: `bossac` not found on PATH.\n"
            "Install a SAMD51/SAME51-capable bossac (1.8+/1.9.x) and retry."
        )
        return False

    # --- Step 3: Pause UART, reset into bootloader, flash with bossac ---
    controller.log_sys_event(f"cmd=SW_UPDATE;state=START;file={bin_path.name}")
    gen_before = controller.get_connect_gen()
    paused = False
    ok = False
    try:
        emit("Sending LOG_OFF and releasing serial port...")
        paused = controller.pause_for_fw_update(timeout=4.0)
        if not paused:
            emit("ERROR: Serial thread did not release port in time.")
            return False

        port_info = find_adafruit_port_info()
        if port_info is None:
            emit("ERROR: No Feather M4 (VID 0x239A) detected on USB.")
            return False

        old_port, old_pid = port_info.device, port_info.pid
        existing_other_ports = {
            (p.device, p.pid)
            for p in serial.tools.list_ports.comports()
            if p.vid == ADAFRUIT_VID and p.device != old_port
        }

        emit(f"Found {old_port} (PID=0x{(old_pid or 0):04X}). Triggering 1200-baud reset...")
        touch_1200_baud_reset(old_port)

        emit("Waiting for bootloader port to enumerate (double-tap Reset if needed)...")
        boot_port = find_bootloader_port(
            old_port, old_pid, existing_other_ports, timeout_sec=BOOTLOADER_WAIT_SEC
        )
        if not boot_port:
            emit("ERROR: Bootloader port did not appear. Try double-tapping Reset on Feather.")
            return False

        port_arg = os.path.basename(boot_port) if BOSSAC_PORT_BASENAME_ONLY else boot_port
        cmd = [
            bossac_bin,
            "-i",
            "-d",
            f"--port={port_arg}",
            "-U",
            "-i",
            f"--offset={BOSSAC_OFFSET}",
            "-w",
            "-v",
            str(bin_path),
            "-R",
        ]
        emit("Flashing: " + " ".join(cmd))
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=BOSSAC_TIMEOUT_SEC,
            check=False,
        )
        if res.stdout:
            emit(res.stdout.strip())
        if res.stderr:
            emit(res.stderr.strip())

        if res.returncode == 0:
            emit("SUCCESS: Feather M4 flashed and rebooted.")
            ok = True
            time.sleep(1.5)  # Allow USB CDC to re-enumerate cleanly
        else:
            emit(f"FAILED: bossac exited with code {res.returncode}.")
    except subprocess.TimeoutExpired:
        emit(f"FAILED: bossac timed out after {BOSSAC_TIMEOUT_SEC} s.")
    except Exception as exc:
        emit(f"FAILED: {exc}")
    finally:
        # --- Step 4: Always reset UART connection and send LOG_ON ---
        controller.log_sys_event(f"cmd=SW_UPDATE;state={'OK' if ok else 'FAIL'};file={bin_path.name}")
        controller.state.reset_after_fw_update()
        controller.resume_after_fw_update()

        if paused and not is_stopping():
            emit("Resetting UART connection and sending LOG_ON...")
            new_port = controller.wait_for_uart_reconnect(gen_before, timeout_sec=UART_RECONNECT_WAIT_SEC)
            if new_port:
                emit(f"UART reconnected on {new_port} — sent LOG_ON and VIEW:{controller.get_active_view()}.")
                if controller.wait_for_uart_ack(timeout_sec=UART_ACK_WAIT_SEC):
                    emit("CONFIRMED: Feather acknowledged LOG_ON (uart=1).")
                else:
                    emit("Note: LOG_ON sent (awaiting STAT/SYS uart=1 acknowledgement).")
            else:
                emit("WARN: Timed out waiting for Feather UART to reconnect; background loop will keep retrying.")

    return ok


# ---------------------------------------------------------------------------
# 7" (800x480) Refined Multi-Tab Tkinter HUD
# ---------------------------------------------------------------------------
def build_and_run_gui(controller: LoggerController, state: TelemetryState, fullscreen: bool) -> None:
    import tkinter as tk
    from tkinter import ttk

    root = tk.Tk()
    root.title("Yukon Data Logger — 7\" HUD")
    root.geometry(f"{WINDOW_WIDTH}x{WINDOW_HEIGHT}")
    root.minsize(WINDOW_WIDTH, WINDOW_HEIGHT)
    root.configure(bg=BG_MAIN)
    if fullscreen:
        root.update_idletasks()
        root.attributes("-fullscreen", True)

    def on_crash_callback(exc_type, exc_value, exc_tb) -> None:
        log.error("Unhandled GUI exception:\n%s", "".join(traceback.format_exception(exc_type, exc_value, exc_tb)))
        crash_requested.set()
        stop_requested.set()
        controller.send_log_off_safe("gui_crash")
        try:
            root.destroy()
        except tk.TclError:
            pass

    root.report_callback_exception = on_crash_callback

    def on_close() -> None:
        if controller.fw_update_active.is_set() and not shutdown_requested.is_set():
            log.warning("Ignoring close request while firmware update is in progress.")
            return
        log.info("GUI close requested — sending LOG_OFF.")
        stop_requested.set()
        try:
            root.destroy()
        except tk.TclError:
            pass

    root.protocol("WM_DELETE_WINDOW", on_close)
    root.bind("<F11>", lambda _e: root.attributes("-fullscreen", not root.attributes("-fullscreen")))
    root.bind("<Escape>", lambda _e: root.attributes("-fullscreen", False))

    # --- ttk Styling (6 spacious touch tabs across 800 px) ---
    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure("TFrame", background=BG_MAIN)
    style.configure("TNotebook", background=BG_MAIN, borderwidth=0, tabmargins=(4, 2, 4, 0))
    style.configure(
        "TNotebook.Tab",
        background=BG_CARD_ALT,
        foreground=FG_MUTED,
        padding=(12, 8),
        font=("DejaVu Sans", 10, "bold"),
        borderwidth=0,
    )
    style.map(
        "TNotebook.Tab",
        background=[("selected", BG_CARD)],
        foreground=[("selected", ACCENT_CYAN)],
    )

    def make_card(parent, title: str, accent: str = BORDER_SUBTLE):
        outer = tk.Frame(parent, bg=BG_CARD, highlightbackground=BORDER_SUBTLE, highlightthickness=1)
        tk.Frame(outer, bg=accent, height=2).pack(fill="x", side="top")
        if title:
            tk.Label(
                outer, text=title, bg=BG_CARD, fg=FG_MUTED,
                font=("DejaVu Sans", 8, "bold"), anchor="w",
            ).pack(fill="x", padx=8, pady=(4, 0))
        body = tk.Frame(outer, bg=BG_CARD)
        body.pack(fill="both", expand=True)
        return outer, body

    def make_pill(parent, text: str, bg: str, fg: str):
        return tk.Label(
            parent, text=text, bg=bg, fg=fg,
            font=("DejaVu Sans Mono", 8, "bold"), padx=6, pady=3,
        )

    # --- Compact Persistent Top Status Bar (40 px) ---
    topbar = tk.Frame(root, bg=BG_TOP, height=40)
    topbar.pack(fill="x", side="top")
    topbar.pack_propagate(False)

    neo_canvas = tk.Canvas(topbar, width=16, height=16, bg=BG_TOP, highlightthickness=0)
    neo_canvas.pack(side="left", padx=(8, 4), pady=12)
    neo_dot = neo_canvas.create_oval(2, 2, 14, 14, fill=ACCENT_RED, outline="#3B4656")

    lbl_conn = tk.Label(topbar, text="SEARCHING", bg=BG_TOP, fg=ACCENT_AMBER, font=("DejaVu Sans", 9, "bold"))
    lbl_conn.pack(side="left", padx=(0, 6))

    lbl_file = tk.Label(topbar, text="CSV: —", bg=BG_TOP, fg=FG_TEXT, font=("DejaVu Sans Mono", 8))
    lbl_file.pack(side="left", padx=(0, 4))

    btn_stop = tk.Button(
        topbar, text="STOP", bg="#A82428", fg="white", activebackground="#D13438",
        font=("DejaVu Sans", 9, "bold"), relief="flat", padx=10, pady=4, command=on_close,
    )
    btn_stop.pack(side="right", padx=(3, 6), pady=5)

    def open_sw_update_dialog() -> None:
        if shutdown_requested.is_set() or controller.fw_update_active.is_set():
            return

        modal_w, modal_h = 600, 350
        modal = tk.Toplevel(root)
        modal.title("Yukon SW Update")
        root.update_idletasks()
        pos_x = root.winfo_rootx() + max(0, (root.winfo_width() - modal_w) // 2)
        pos_y = root.winfo_rooty() + max(0, (root.winfo_height() - modal_h) // 2)
        modal.geometry(f"{modal_w}x{modal_h}+{pos_x}+{pos_y}")
        modal.configure(bg=BG_CARD)
        modal.transient(root)
        modal.lift()
        modal.grab_set()
        modal.focus_force()

        tk.Label(
            modal,
            text=f"GitHub curl -> {DESKTOP_DIR} ({LOGGER_SCRIPT_NAME} + {FW_BIN_NAME}) -> Flash Feather",
            bg=BG_CARD, fg=FG_TEXT, font=("DejaVu Sans", 9, "bold"),
            anchor="w", wraplength=570,
        ).pack(fill="x", padx=12, pady=(10, 4))

        out_box = tk.Text(
            modal, bg=BG_WELL, fg=FG_TEXT, font=("DejaVu Sans Mono", 8),
            relief="flat", height=14, state="disabled",
        )
        out_box.pack(fill="both", expand=True, padx=12, pady=6)

        btn_row = tk.Frame(modal, bg=BG_CARD)
        btn_row.pack(fill="x", padx=12, pady=(0, 10))

        ui_q: queue.Queue[Optional[str]] = queue.Queue()

        def append_line(text: str) -> None:
            out_box.config(state="normal")
            out_box.insert("end", text + "\n")
            out_box.see("end")
            out_box.config(state="disabled")

        append_line("Ready. If Wi-Fi/network is connected, curl will download latest:")
        append_line(f"  - {LOGGER_UPDATE_URL}")
        append_line(f"  - {FW_BIN_URL}")
        append_line("Then flash Feather M4 (.bin), reset UART, and send LOG_ON.")
        append_line("Ensure only YukonFeather is plugged in (or TARGET_SERIAL_NUMBER is set).")

        def poll_queue() -> None:
            try:
                while True:
                    item = ui_q.get_nowait()
                    if item is None:
                        if btn_fw_update.winfo_exists():
                            btn_fw_update.config(state="normal")
                        if modal.winfo_exists():
                            btn_flash.config(state="normal")
                            btn_close.config(state="normal")
                        return
                    if modal.winfo_exists():
                        append_line(item)
            except queue.Empty:
                pass
            if modal.winfo_exists():
                modal.after(100, poll_queue)

        def start_update() -> None:
            if shutdown_requested.is_set():
                append_line("Shutdown requested — update blocked.")
                return
            controller.fw_update_active.set()
            btn_fw_update.config(state="disabled")
            btn_flash.config(state="disabled")
            btn_close.config(state="disabled")
            append_line("\n--- Starting Update ---")

            def worker() -> None:
                try:
                    run_feather_fw_update(controller, ui_q.put)
                finally:
                    controller.fw_update_active.clear()
                    ui_q.put(None)

            threading.Thread(target=worker, name="fw_update", daemon=True).start()
            modal.after(100, poll_queue)

        def close_modal() -> None:
            if not controller.fw_update_active.is_set():
                modal.destroy()

        modal.protocol("WM_DELETE_WINDOW", close_modal)

        btn_flash = tk.Button(
            btn_row, text="Update & Flash", bg=ACCENT_BLUE, fg="#081018",
            font=("DejaVu Sans", 9, "bold"), relief="flat", padx=16, pady=6, command=start_update,
        )
        btn_flash.pack(side="left")

        btn_close = tk.Button(
            btn_row, text="Close", bg="#263547", fg=FG_TEXT,
            font=("DejaVu Sans", 9, "bold"), relief="flat", padx=16, pady=6, command=close_modal,
        )
        btn_close.pack(side="right")

    btn_fw_update = tk.Button(
        topbar, text="SW Update", bg="#263547", fg=ACCENT_CYAN,
        activebackground="#364B63", font=("DejaVu Sans", 9, "bold"),
        relief="flat", padx=8, pady=4, command=open_sw_update_dialog,
    )
    btn_fw_update.pack(side="right", padx=(3, 3), pady=5)

    lbl_gps_pill = make_pill(topbar, "NO FIX", "#331A1D", ACCENT_RED)
    lbl_gps_pill.pack(side="right", padx=3)

    lbl_co2_pill = make_pill(topbar, "CO2 —", "#1E2530", FG_MUTED)
    lbl_co2_pill.pack(side="right", padx=3)

    lbl_top_counts = tk.Label(topbar, text="RX:0 INT:0", bg=BG_TOP, fg=FG_MUTED, font=("DejaVu Sans Mono", 8))
    lbl_top_counts.pack(side="right", padx=5)

    # --- Notebook (6 tabs) ---
    nb = ttk.Notebook(root)
    nb.pack(fill="both", expand=True, padx=4, pady=(2, 4))

    tab_dec = ttk.Frame(nb)
    tab_ina = ttk.Frame(nb)
    tab_imu = ttk.Frame(nb)
    tab_cab = ttk.Frame(nb)
    tab_gps = ttk.Frame(nb)
    tab_raw = ttk.Frame(nb)

    nb.add(tab_dec, text="Decoded")
    nb.add(tab_ina, text="Power")
    nb.add(tab_imu, text="IMU / Mag")
    nb.add(tab_cab, text="Cabin")
    nb.add(tab_gps, text="GPS / INT")
    nb.add(tab_raw, text="Raw CAN")

    def on_tab_changed(_event=None) -> None:
        idx = nb.index(nb.select())
        if 0 <= idx < len(VIEW_KEYS):
            controller.set_active_view(VIEW_KEYS[idx], queue_send=True)

    nb.bind("<<NotebookTabChanged>>", on_tab_changed)

    # =======================================================================
    # TAB 1: DECODED YUKON HS-CAN
    # =======================================================================
    for c in range(4):
        tab_dec.columnconfigure(c, weight=1, uniform="dec")
    tab_dec.rowconfigure(0, weight=0, minsize=126)
    tab_dec.rowconfigure(1, weight=0, minsize=84)
    tab_dec.rowconfigure(2, weight=1)

    c_pwr, b_pwr = make_card(tab_dec, "POWER MODE (0x1F1)", ACCENT_YELLOW)
    c_pwr.grid(row=0, column=0, sticky="nsew", padx=3, pady=3)
    lbl_pwr_val = tk.Label(b_pwr, text="—", bg=BG_CARD, fg=FG_MUTED, font=("DejaVu Sans", 14, "bold"), wraplength=172)
    lbl_pwr_val.pack(expand=True, pady=(4, 0))
    lbl_pwr_sub = tk.Label(b_pwr, text="RStart: —  |  B7: —", bg=BG_CARD, fg=FG_MUTED, font=("DejaVu Sans Mono", 8))
    lbl_pwr_sub.pack(pady=(0, 6))

    c_rpm, b_rpm = make_card(tab_dec, "ENGINE RPM (0x0C9 B1:B2/4)", ACCENT_CYAN)
    c_rpm.grid(row=0, column=1, sticky="nsew", padx=3, pady=3)
    lbl_rpm_val = tk.Label(b_rpm, text="—", bg=BG_CARD, fg=ACCENT_CYAN, font=("DejaVu Sans", 23, "bold"))
    lbl_rpm_val.pack(pady=(2, 0))
    rpm_bar = tk.Canvas(b_rpm, height=20, bg=BG_BAR, highlightthickness=0)
    rpm_bar.pack(fill="x", padx=10, pady=(4, 2))
    rpm_rect = rpm_bar.create_rectangle(0, 0, 0, 20, fill=ACCENT_CYAN, width=0)
    tk.Label(b_rpm, text="0         3k         6.5k", bg=BG_CARD, fg=FG_DIM, font=("DejaVu Sans Mono", 7)).pack(pady=(0, 4))

    c_clt, b_clt = make_card(tab_dec, "COOLANT (0x4C1 B2 - 40)", ACCENT_GREEN)
    c_clt.grid(row=0, column=2, sticky="nsew", padx=3, pady=3)
    lbl_clt_val = tk.Label(b_clt, text="— °C", bg=BG_CARD, fg=ACCENT_GREEN, font=("DejaVu Sans", 21, "bold"))
    lbl_clt_val.pack(pady=(2, 0))
    lbl_clt_f = tk.Label(b_clt, text="— °F", bg=BG_CARD, fg=FG_MUTED, font=("DejaVu Sans", 9))
    lbl_clt_f.pack()
    clt_bar = tk.Canvas(b_clt, height=16, bg=BG_BAR, highlightthickness=0)
    clt_bar.pack(fill="x", padx=10, pady=(4, 6))
    clt_rect = clt_bar.create_rectangle(0, 0, 0, 16, fill=ACCENT_GREEN, width=0)

    c_vlt, b_vlt = make_card(tab_dec, "VOLTAGE (INA vs 0x12A*)", ACCENT_GREEN)
    c_vlt.grid(row=0, column=3, sticky="nsew", padx=3, pady=3)
    lbl_vlt_ina = tk.Label(b_vlt, text="INA  — V", bg=BG_CARD, fg=ACCENT_GREEN, font=("DejaVu Sans", 16, "bold"))
    lbl_vlt_ina.pack(pady=(8, 2))
    lbl_vlt_can = tk.Label(b_vlt, text="0x12A*  — V", bg=BG_CARD, fg=ACCENT_YELLOW, font=("DejaVu Sans", 12, "bold"))
    lbl_vlt_can.pack(pady=(0, 2))
    tk.Label(b_vlt, text="*B5 / 8 candidate scale", bg=BG_CARD, fg=FG_DIM, font=("DejaVu Sans", 7)).pack()

    c_vin, b_vin = make_card(tab_dec, "VIN — ASCII (0x514 + 0x4E1)", ACCENT_BLUE)
    c_vin.grid(row=1, column=0, columnspan=2, sticky="nsew", padx=3, pady=3)
    lbl_vin_full = tk.Label(b_vin, text="—", bg=BG_CARD, fg=FG_TEXT, font=("DejaVu Sans Mono", 15, "bold"))
    lbl_vin_full.pack(pady=(4, 0))
    lbl_vin_parts = tk.Label(b_vin, text="0x514: —   |   0x4E1: —", bg=BG_CARD, fg=FG_MUTED, font=("DejaVu Sans Mono", 8))
    lbl_vin_parts.pack(pady=(1, 4))

    c_fuel, b_fuel = make_card(tab_dec, "FUEL LEVEL (UNMAPPED)", ACCENT_AMBER)
    c_fuel.grid(row=1, column=2, sticky="nsew", padx=3, pady=3)
    tk.Label(b_fuel, text="Scan 0x3Fx", bg=BG_CARD, fg=ACCENT_AMBER, font=("DejaVu Sans", 12, "bold")).pack(pady=(5, 0))
    lbl_fuel_sub = tk.Label(b_fuel, text="0x3F9*: —", bg=BG_CARD, fg=FG_MUTED, font=("DejaVu Sans Mono", 8))
    lbl_fuel_sub.pack(pady=(2, 4))

    c_lock, b_lock = make_card(tab_dec, "LOCK / UNLOCK", FG_DIM)
    c_lock.grid(row=1, column=3, sticky="nsew", padx=3, pady=3)
    tk.Label(b_lock, text="SW-CAN Only", bg=BG_CARD, fg=FG_MUTED, font=("DejaVu Sans", 12, "bold")).pack(pady=(6, 0))
    tk.Label(b_lock, text="Not on HS-CAN bus", bg=BG_CARD, fg=FG_DIM, font=("DejaVu Sans", 8)).pack(pady=(2, 4))

    c_other, b_other = make_card(tab_dec, "CORRELATED, HANDSHAKE & BENCH CAN FRAMES (● LIVE / ○ STALE)", BORDER_SUBTLE)
    c_other.grid(row=2, column=0, columnspan=4, sticky="nsew", padx=3, pady=3)
    b_other.columnconfigure(0, weight=1, uniform="og")
    b_other.columnconfigure(1, weight=1, uniform="og")

    corr_rows: dict[int, tuple] = {}
    left_specs = [
        (0x134, "0x134  Pwr Trn"),
        (0x191, "0x191  RPM-corr"),
        (0x1ED, "0x1ED  RPM/Thrm"),
        (0x1EF, "0x1EF  RPM-corr"),
        (0x3C1, "0x3C1  Handshake"),
        (0x3C9, "0x3C9  Handshake"),
    ]
    left_panel = tk.Frame(b_other, bg=BG_CARD)
    left_panel.grid(row=0, column=0, sticky="nsew", padx=(8, 6), pady=4)
    for r, (cid, label) in enumerate(left_specs):
        dot = tk.Label(left_panel, text="○", bg=BG_CARD, fg=FG_DIM, font=("DejaVu Sans", 8))
        dot.grid(row=r, column=0, sticky="w", padx=(0, 4))
        tk.Label(left_panel, text=label, bg=BG_CARD, fg=FG_MUTED, font=("DejaVu Sans Mono", 8), width=17, anchor="w").grid(row=r, column=1, sticky="w")
        val = tk.Label(left_panel, text="—", bg=BG_CARD, fg=FG_DIM, font=("DejaVu Sans Mono", 8), anchor="w")
        val.grid(row=r, column=2, sticky="w")
        corr_rows[cid] = (dot, val)

    right_panel = tk.Frame(b_other, bg=BG_CARD)
    right_panel.grid(row=0, column=1, sticky="nsew", padx=(6, 8), pady=4)
    bench_rows: dict[int, tuple] = {}
    for r, bid in enumerate(BENCH_IDS):
        dot = tk.Label(right_panel, text="○", bg=BG_CARD, fg=FG_DIM, font=("DejaVu Sans", 8))
        dot.grid(row=r, column=0, sticky="w", padx=(0, 4))
        tk.Label(right_panel, text=f"0x{bid:03X}  Bench", bg=BG_CARD, fg=FG_MUTED, font=("DejaVu Sans Mono", 8), width=14, anchor="w").grid(row=r, column=1, sticky="w")
        val = tk.Label(right_panel, text="—", bg=BG_CARD, fg=FG_DIM, font=("DejaVu Sans Mono", 8), anchor="w")
        val.grid(row=r, column=2, sticky="w")
        bench_rows[bid] = (dot, val)

    # =======================================================================
    # TAB 2: POWER / INA228
    # =======================================================================
    tab_ina.columnconfigure(0, weight=0, minsize=308)
    tab_ina.columnconfigure(1, weight=1)
    tab_ina.rowconfigure(0, weight=1)

    ina_left = tk.Frame(tab_ina, bg=BG_MAIN)
    ina_left.grid(row=0, column=0, sticky="nsew", padx=3, pady=3)
    ina_right = tk.Frame(tab_ina, bg=BG_MAIN)
    ina_right.grid(row=0, column=1, sticky="nsew", padx=3, pady=3)

    c_gauge, b_gauge = make_card(ina_left, "INA228 BUS VOLTAGE (6–18 V)", ACCENT_GREEN)
    c_gauge.pack(fill="x", pady=(0, 4))
    gauge_cv = tk.Canvas(b_gauge, width=292, height=192, bg=BG_CARD, highlightthickness=0)
    gauge_cv.pack(padx=4, pady=(0, 2))
    arc_box = (34, 14, 258, 238)
    gauge_cv.create_arc(arc_box, start=210, extent=-90, style="arc", width=15, outline=ACCENT_RED)
    gauge_cv.create_arc(arc_box, start=120, extent=-34, style="arc", width=15, outline=ACCENT_AMBER)
    gauge_cv.create_arc(arc_box, start=86, extent=-52, style="arc", width=15, outline=ACCENT_GREEN)
    gauge_cv.create_arc(arc_box, start=34, extent=-64, style="arc", width=15, outline=ACCENT_RED)
    for v_tick in (6, 9, 12, 15, 18):
        ang = math.radians(210.0 - ((v_tick - 6.0) / 12.0) * 240.0)
        tx = 146 + 88 * math.cos(ang)
        ty = 126 - 88 * math.sin(ang)
        gauge_cv.create_text(tx, ty, text=f"{v_tick}", fill=FG_MUTED, font=("DejaVu Sans Mono", 7))
    gauge_needle = gauge_cv.create_line(146, 126, 146, 48, fill=FG_TEXT, width=4, capstyle="round")
    gauge_cv.create_oval(138, 118, 154, 134, fill=FG_TEXT, outline=BG_CARD)
    gauge_txt_v = gauge_cv.create_text(146, 166, text="— V", fill=FG_MUTED, font=("DejaVu Sans", 19, "bold"))

    c_ina_stats, b_ina_stats = make_card(ina_left, "POWER METRICS", ACCENT_CYAN)
    c_ina_stats.pack(fill="both", expand=True)
    lbl_ina_stats = tk.Label(
        b_ina_stats, text="Waiting for INA228…", bg=BG_CARD, fg=FG_TEXT,
        font=("DejaVu Sans Mono", 9), justify="left", anchor="nw",
    )
    lbl_ina_stats.pack(fill="x", padx=10, pady=4)
    tk.Button(
        b_ina_stats, text="Reset Accumulators (r)", bg="#263547", fg=FG_TEXT,
        activebackground="#364B63", relief="flat", font=("DejaVu Sans", 9, "bold"),
        pady=8, command=lambda: controller.queue_command("r"),
    ).pack(fill="x", padx=8, pady=(2, 8))

    c_chart, b_chart = make_card(ina_right, "VOLTAGE HISTORY", ACCENT_GREEN)
    c_chart.pack(fill="both", expand=True, pady=(0, 4))
    chart_cv = tk.Canvas(b_chart, bg=BG_WELL, highlightthickness=0)
    chart_cv.pack(fill="both", expand=True, padx=6, pady=6)

    c_curr, b_curr = make_card(ina_right, "SHUNT CURRENT DRAW", ACCENT_CYAN)
    c_curr.pack(fill="x")
    curr_cv = tk.Canvas(b_curr, height=62, bg=BG_CARD, highlightthickness=0)
    curr_cv.pack(fill="x", padx=6, pady=(2, 6))

    # =======================================================================
    # TAB 3: IMU / GYRO / MAG
    # =======================================================================
    for c in range(3):
        tab_imu.columnconfigure(c, weight=1, uniform="imu")
    tab_imu.rowconfigure(0, weight=1)

    c_acc, b_acc = make_card(tab_imu, "ACCEL G-FORCE (X / Y / Z)", ACCENT_CYAN)
    c_acc.grid(row=0, column=0, sticky="nsew", padx=3, pady=3)
    acc_cv = tk.Canvas(b_acc, width=228, height=212, bg=BG_WELL, highlightthickness=0)
    acc_cv.pack(padx=6, pady=4)
    acc_cx, acc_cy, acc_r = 104, 106, 84
    acc_cv.create_oval(acc_cx - acc_r, acc_cy - acc_r, acc_cx + acc_r, acc_cy + acc_r, outline="#304054", width=2)
    acc_cv.create_oval(acc_cx - acc_r // 2, acc_cy - acc_r // 2, acc_cx + acc_r // 2, acc_cy + acc_r // 2, outline="#212C3B")
    acc_cv.create_line(acc_cx - acc_r, acc_cy, acc_cx + acc_r, acc_cy, fill="#212C3B")
    acc_cv.create_line(acc_cx, acc_cy - acc_r, acc_cx, acc_cy + acc_r, fill="#212C3B")
    acc_cv.create_text(acc_cx + acc_r - 11, acc_cy - 10, text="+X", fill=FG_MUTED, font=("DejaVu Sans Mono", 7))
    acc_cv.create_text(acc_cx + 12, acc_cy - acc_r + 10, text="+Y", fill=FG_MUTED, font=("DejaVu Sans Mono", 7))
    acc_cv.create_text(acc_cx, acc_cy + acc_r - 10, text="±2g", fill=FG_DIM, font=("DejaVu Sans Mono", 7))
    acc_dot = acc_cv.create_oval(acc_cx - 8, acc_cy - 8, acc_cx + 8, acc_cy + 8, fill=ACCENT_CYAN, outline="white")
    acc_cv.create_rectangle(204, 24, 218, 188, fill=BG_BAR, outline="")
    acc_cv.create_line(201, 106, 221, 106, fill=FG_MUTED)
    acc_cv.create_text(211, 14, text="Z", fill=FG_MUTED, font=("DejaVu Sans Mono", 7, "bold"))
    az_rect = acc_cv.create_rectangle(205, 106, 217, 106, fill=ACCENT_AMBER, width=0)
    lbl_acc_txt = tk.Label(b_acc, text="ax: —\nay: —\naz: —", bg=BG_CARD, fg=FG_TEXT, font=("DejaVu Sans Mono", 9), justify="left")
    lbl_acc_txt.pack(anchor="w", padx=12, pady=4)

    c_gyr, b_gyr = make_card(tab_imu, "GYROSCOPE (°/s) & INT", ACCENT_GREEN)
    c_gyr.grid(row=0, column=1, sticky="nsew", padx=3, pady=3)
    gyr_cv = tk.Canvas(b_gyr, width=228, height=212, bg=BG_WELL, highlightthickness=0)
    gyr_cv.pack(padx=6, pady=4)
    lbl_gyr_txt = tk.Label(b_gyr, text="IMU Temp   : —\nINT1 Wakes : —\nINT2 DRDY  : —", bg=BG_CARD, fg=FG_TEXT, font=("DejaVu Sans Mono", 9), justify="left")
    lbl_gyr_txt.pack(anchor="w", padx=12, pady=4)

    c_mag, b_mag = make_card(tab_imu, "COMPASS / LIS3MDL", ACCENT_YELLOW)
    c_mag.grid(row=0, column=2, sticky="nsew", padx=3, pady=3)
    mag_cv = tk.Canvas(b_mag, width=228, height=212, bg=BG_WELL, highlightthickness=0)
    mag_cv.pack(padx=6, pady=4)
    mcx, mcy, mr = 114, 106, 84
    mag_cv.create_oval(mcx - mr, mcy - mr, mcx + mr, mcy + mr, outline="#304054", width=2)
    for deg in range(0, 360, 30):
        rad = math.radians(deg)
        r_in = mr - (8 if deg % 90 == 0 else 4)
        mag_cv.create_line(
            mcx + r_in * math.sin(rad), mcy - r_in * math.cos(rad),
            mcx + mr * math.sin(rad), mcy - mr * math.cos(rad),
            fill="#4A5B73" if deg % 90 == 0 else "#2B3749", width=2 if deg % 90 == 0 else 1,
        )
    for deg, lab, col in [(0, "N", ACCENT_RED), (90, "E", FG_MUTED), (180, "S", FG_MUTED), (270, "W", FG_MUTED)]:
        rad = math.radians(deg)
        mag_cv.create_text(mcx + (mr - 18) * math.sin(rad), mcy - (mr - 18) * math.cos(rad), text=lab, fill=col, font=("DejaVu Sans", 10, "bold"))
    mag_needle = mag_cv.create_line(mcx, mcy, mcx, mcy - mr + 28, fill=ACCENT_YELLOW, width=4, arrow="last")
    mag_cv.create_oval(mcx - 5, mcy - 5, mcx + 5, mcy + 5, fill=FG_TEXT, outline="")
    mag_hdg_txt = mag_cv.create_text(mcx, mcy + 34, text="—°", fill=ACCENT_YELLOW, font=("DejaVu Sans", 13, "bold"))
    lbl_mag_txt = tk.Label(b_mag, text="mx/my/mz (µT):\n—\nSTATUS: —", bg=BG_CARD, fg=FG_TEXT, font=("DejaVu Sans Mono", 9), justify="left")
    lbl_mag_txt.pack(anchor="w", padx=12, pady=4)

    # =======================================================================
    # TAB 4: CABIN / SCD-30 (Raspberry Pi I2C 0x61)
    # =======================================================================
    tab_cab.columnconfigure(0, weight=0, minsize=316)
    tab_cab.columnconfigure(1, weight=1)
    tab_cab.rowconfigure(0, weight=0, minsize=216)
    tab_cab.rowconfigure(1, weight=1)

    c_co2, b_co2 = make_card(tab_cab, "CABIN CO₂ — SCD-30 (I2C 0x61)", ACCENT_MINT)
    c_co2.grid(row=0, column=0, sticky="nsew", padx=3, pady=3)
    co2_cv = tk.Canvas(b_co2, width=296, height=184, bg=BG_CARD, highlightthickness=0)
    co2_cv.pack(padx=4, pady=0)
    co2_box = (36, 12, 260, 236)
    co2_cv.create_arc(co2_box, start=210, extent=-69, style="arc", width=15, outline=ACCENT_GREEN)
    co2_cv.create_arc(co2_box, start=141, extent=-57, style="arc", width=15, outline=ACCENT_AMBER)
    co2_cv.create_arc(co2_box, start=84, extent=-114, style="arc", width=15, outline=ACCENT_RED)
    for ppm_tick in (400, 1000, 1500, 2000, 2500):
        ang = math.radians(210.0 - ((ppm_tick - 400.0) / 2100.0) * 240.0)
        tx = 148 + 86 * math.cos(ang)
        ty = 124 - 86 * math.sin(ang)
        lbl = f"{ppm_tick // 1000}k" if ppm_tick in (1000, 2000) else ("1.5k" if ppm_tick == 1500 else ("2.5k" if ppm_tick == 2500 else "400"))
        co2_cv.create_text(tx, ty, text=lbl, fill=FG_MUTED, font=("DejaVu Sans Mono", 7))
    co2_needle = co2_cv.create_line(148, 124, 148, 48, fill=FG_TEXT, width=4, capstyle="round")
    co2_cv.create_oval(140, 116, 156, 132, fill=FG_TEXT, outline=BG_CARD)
    co2_txt_val = co2_cv.create_text(148, 156, text="— ppm", fill=FG_MUTED, font=("DejaVu Sans", 18, "bold"))
    co2_txt_sub = co2_cv.create_text(148, 176, text="INIT", fill=FG_DIM, font=("DejaVu Sans Mono", 8, "bold"))

    c_env, b_env = make_card(tab_cab, "TEMP, HUMIDITY & DEW POINT", ACCENT_BLUE)
    c_env.grid(row=0, column=1, sticky="nsew", padx=3, pady=3)
    env_top = tk.Frame(b_env, bg=BG_CARD)
    env_top.pack(fill="x", padx=10, pady=(6, 4))
    env_top.columnconfigure(0, weight=1)
    env_top.columnconfigure(1, weight=1)

    t_box = tk.Frame(env_top, bg=BG_WELL, highlightbackground=BORDER_SUBTLE, highlightthickness=1)
    t_box.grid(row=0, column=0, sticky="nsew", padx=(0, 4))
    tk.Label(t_box, text="TEMPERATURE", bg=BG_WELL, fg=FG_MUTED, font=("DejaVu Sans", 7, "bold")).pack(pady=(6, 0))
    lbl_scd_temp = tk.Label(t_box, text="— °C", bg=BG_WELL, fg=ACCENT_CYAN, font=("DejaVu Sans", 20, "bold"))
    lbl_scd_temp.pack()
    lbl_scd_tempf = tk.Label(t_box, text="— °F", bg=BG_WELL, fg=FG_MUTED, font=("DejaVu Sans", 9))
    lbl_scd_tempf.pack(pady=(0, 6))

    dp_box = tk.Frame(env_top, bg=BG_WELL, highlightbackground=BORDER_SUBTLE, highlightthickness=1)
    dp_box.grid(row=0, column=1, sticky="nsew", padx=(4, 0))
    tk.Label(dp_box, text="DEW POINT", bg=BG_WELL, fg=FG_MUTED, font=("DejaVu Sans", 7, "bold")).pack(pady=(6, 0))
    lbl_scd_dp = tk.Label(dp_box, text="— °C", bg=BG_WELL, fg=ACCENT_BLUE, font=("DejaVu Sans", 20, "bold"))
    lbl_scd_dp.pack()
    lbl_scd_dpf = tk.Label(dp_box, text="— °F", bg=BG_WELL, fg=FG_MUTED, font=("DejaVu Sans", 9))
    lbl_scd_dpf.pack(pady=(0, 6))

    tk.Label(b_env, text="RELATIVE HUMIDITY", bg=BG_CARD, fg=FG_MUTED, font=("DejaVu Sans", 7, "bold"), anchor="w").pack(fill="x", padx=12, pady=(4, 2))
    rh_bar_cv = tk.Canvas(b_env, height=24, bg=BG_BAR, highlightthickness=0)
    rh_bar_cv.pack(fill="x", padx=12)
    rh_rect = rh_bar_cv.create_rectangle(0, 0, 0, 24, fill=ACCENT_BLUE, width=0)
    rh_txt = rh_bar_cv.create_text(10, 12, text="— %RH", anchor="w", fill=FG_TEXT, font=("DejaVu Sans Mono", 9, "bold"))

    lbl_scd_meta = tk.Label(
        b_env, text="Status: INIT  |  Errors: 0  |  Rate: 2s active / 5s bg",
        bg=BG_CARD, fg=FG_MUTED, font=("DejaVu Sans Mono", 8), anchor="w",
    )
    lbl_scd_meta.pack(fill="x", padx=12, pady=(8, 4))

    c_cab_chart, b_cab_chart = make_card(tab_cab, "CO₂ (ppm) & HUMIDITY (%RH) TREND", ACCENT_MINT)
    c_cab_chart.grid(row=1, column=0, columnspan=2, sticky="nsew", padx=3, pady=3)
    cab_chart_cv = tk.Canvas(b_cab_chart, bg=BG_WELL, highlightthickness=0)
    cab_chart_cv.pack(fill="both", expand=True, padx=6, pady=6)

    # =======================================================================
    # TAB 5: GPS, 0x3Fx CANDIDATES & INTERRUPTS
    # =======================================================================
    tab_gps.columnconfigure(0, weight=1, uniform="gps")
    tab_gps.columnconfigure(1, weight=1, uniform="gps")
    tab_gps.rowconfigure(0, weight=0, minsize=216)
    tab_gps.rowconfigure(1, weight=1)

    c_gps, b_gps = make_card(tab_gps, "ULTIMATE GPS BREAKOUT V3", ACCENT_BLUE)
    c_gps.grid(row=0, column=0, sticky="nsew", padx=3, pady=3)
    lbl_gps_body = tk.Label(
        b_gps, text="Waiting for GPS row…", bg=BG_CARD, fg=FG_TEXT,
        font=("DejaVu Sans Mono", 9), justify="left", anchor="nw",
    )
    lbl_gps_body.pack(fill="both", expand=True, padx=10, pady=4)
    gps_btns = tk.Frame(b_gps, bg=BG_CARD)
    gps_btns.pack(fill="x", padx=8, pady=(0, 8))
    tk.Button(
        gps_btns, text="Toggle GPS (g)", bg="#263547", fg=FG_TEXT, activebackground="#364B63",
        relief="flat", font=("DejaVu Sans", 9, "bold"), pady=8,
        command=lambda: controller.queue_command("g"),
    ).pack(side="left", fill="x", expand=True, padx=(0, 4))
    tk.Button(
        gps_btns, text="Sweep Now (s)", bg="#263547", fg=FG_TEXT, activebackground="#364B63",
        relief="flat", font=("DejaVu Sans", 9, "bold"), pady=8,
        command=lambda: controller.queue_command("s"),
    ).pack(side="left", fill="x", expand=True, padx=(4, 0))

    c_3fx, b_3fx = make_card(tab_gps, "0x3F0–0x3FF LIVE (FUEL CANDIDATES)", ACCENT_AMBER)
    c_3fx.grid(row=0, column=1, sticky="nsew", padx=3, pady=3)
    txt_3fx = tk.Text(
        b_3fx, bg=BG_WELL, fg=ACCENT_CYAN, font=("DejaVu Sans Mono", 8),
        relief="flat", state="disabled", height=10,
    )
    txt_3fx.pack(fill="both", expand=True, padx=6, pady=6)

    c_int, b_int = make_card(tab_gps, "HARDWARE INTERRUPTS (D6 MARKER | D9 INA | D12 WAKE)", ACCENT_YELLOW)
    c_int.grid(row=1, column=0, columnspan=2, sticky="nsew", padx=3, pady=3)
    txt_int = tk.Text(
        b_int, bg=BG_WELL, fg=ACCENT_YELLOW, font=("DejaVu Sans Mono", 9),
        relief="flat", state="disabled",
    )
    txt_int.pack(fill="both", expand=True, padx=6, pady=6)

    # =======================================================================
    # TAB 6: RAW CAN TRAFFIC (Incremental color-coded log)
    # =======================================================================
    raw_paused = tk.BooleanVar(value=False)
    raw_show_non_can = tk.BooleanVar(value=True)
    raw_filter_var = tk.StringVar(value="")

    raw_toolbar = tk.Frame(tab_raw, bg=BG_CARD, height=44, highlightbackground=BORDER_SUBTLE, highlightthickness=1)
    raw_toolbar.pack(fill="x", padx=3, pady=3)

    def toggle_pause() -> None:
        raw_paused.set(not raw_paused.get())
        btn_pause.config(
            text="Resume" if raw_paused.get() else "Pause",
            bg=ACCENT_AMBER if raw_paused.get() else "#263547",
            fg="#111" if raw_paused.get() else FG_TEXT,
        )

    btn_pause = tk.Button(
        raw_toolbar, text="Pause", bg="#263547", fg=FG_TEXT, relief="flat",
        font=("DejaVu Sans", 9, "bold"), padx=14, pady=6, command=toggle_pause,
    )
    btn_pause.pack(side="left", padx=5, pady=4)

    def clear_raw() -> None:
        txt_raw.config(state="normal")
        txt_raw.delete("1.0", "end")
        txt_raw.config(state="disabled")

    tk.Button(
        raw_toolbar, text="Clear", bg="#263547", fg=FG_TEXT, relief="flat",
        font=("DejaVu Sans", 9, "bold"), padx=14, pady=6, command=clear_raw,
    ).pack(side="left", padx=4, pady=4)

    tk.Label(raw_toolbar, text="Filter:", bg=BG_CARD, fg=FG_MUTED, font=("DejaVu Sans", 8)).pack(side="left", padx=(8, 2))
    tk.Entry(
        raw_toolbar, textvariable=raw_filter_var, width=10, bg=BG_WELL, fg=FG_TEXT,
        insertbackground=FG_TEXT, relief="flat", font=("DejaVu Sans Mono", 9),
    ).pack(side="left", padx=2, ipady=3)

    tk.Checkbutton(
        raw_toolbar, text="SYS/STAT/SCD", variable=raw_show_non_can, bg=BG_CARD, fg=FG_TEXT,
        selectcolor=BG_WELL, activebackground=BG_CARD, activeforeground=FG_TEXT,
        font=("DejaVu Sans", 8),
    ).pack(side="left", padx=8)

    lbl_raw_rate = tk.Label(raw_toolbar, text="0 fps", bg=BG_CARD, fg=ACCENT_CYAN, font=("DejaVu Sans Mono", 9, "bold"))
    lbl_raw_rate.pack(side="right", padx=10)

    raw_frame = tk.Frame(tab_raw, bg=BG_WELL)
    raw_frame.pack(fill="both", expand=True, padx=3, pady=(0, 3))
    raw_scroll = tk.Scrollbar(raw_frame)
    raw_scroll.pack(side="right", fill="y")
    txt_raw = tk.Text(
        raw_frame, bg=BG_WELL, fg="#D3E2F2", font=("DejaVu Sans Mono", 8),
        relief="flat", wrap="none", yscrollcommand=raw_scroll.set, state="disabled",
    )
    txt_raw.pack(side="left", fill="both", expand=True)
    raw_scroll.config(command=txt_raw.yview)

    txt_raw.tag_configure("RX", foreground="#D6E6F7")
    txt_raw.tag_configure("INT", foreground=ACCENT_YELLOW)
    txt_raw.tag_configure("SCD", foreground=ACCENT_MINT)
    txt_raw.tag_configure("SYS", foreground=FG_MUTED)
    txt_raw.tag_configure("STAT", foreground="#7B8FA8")

    # Change signatures to avoid needless redraws
    last_raw_seq = 0
    last_raw_built = False
    last_int_seq = -1
    last_3fx_sig = None
    last_filter_sig = ("", True)
    last_ina_draw_sig = None
    last_cab_draw_sig = None

    def format_raw_line(fr: FrameRecord) -> str:
        if fr.row_type == "RX":
            flags = ("E" if fr.ext == "1" else "S") + ("R" if fr.rtr == "1" else "D")
            return f"{fr.ts_ms:>8} | {fr.id_str:<10} | {flags} {fr.dlc} | {fr.data_hex}\n"
        return f"{fr.ts_ms:>8} | {fr.row_type:<10} |     | {fr.note}\n"

    def record_matches(fr: FrameRecord, flt: str, show_non_can: bool) -> bool:
        if not show_non_can and fr.row_type in ("SYS", "STAT", "SCD"):
            return False
        if flt and flt not in fr.id_str.upper() and flt not in fr.note.upper() and flt not in fr.row_type:
            return False
        return True

    def draw_voltage_chart(ina_v, can_v, w: int, h: int) -> None:
        chart_cv.delete("all")
        pad_l, pad_r, pad_t, pad_b = 34, 10, 20, 16
        pw, ph = max(20, w - pad_l - pad_r), max(20, h - pad_t - pad_b)
        v_min, v_max = 8.0, 16.0
        chart_cv.create_line(pad_l, 8, pad_l + 14, 8, fill=ACCENT_GREEN, width=2)
        chart_cv.create_text(pad_l + 18, 8, text="INA228", anchor="w", fill=FG_MUTED, font=("DejaVu Sans Mono", 7))
        chart_cv.create_line(pad_l + 78, 8, pad_l + 92, 8, fill=ACCENT_YELLOW, width=2)
        chart_cv.create_text(pad_l + 96, 8, text="0x12A* B5/8", anchor="w", fill=FG_MUTED, font=("DejaVu Sans Mono", 7))

        for v in (8, 10, 12, 14, 16):
            y = pad_t + ph - ((v - v_min) / (v_max - v_min)) * ph
            chart_cv.create_line(pad_l, y, pad_l + pw, y, fill="#1E2733")
            chart_cv.create_text(pad_l - 6, y, text=f"{v}V", anchor="e", fill=FG_DIM, font=("DejaVu Sans Mono", 7))

        def plot(vals, color):
            pts = []
            for i, val in enumerate(vals):
                if val is None:
                    if len(pts) >= 4:
                        chart_cv.create_line(*pts, fill=color, width=2)
                    pts = []
                    continue
                x = pad_l + (i / max(1, SPARKLINE_POINTS - 1)) * pw
                vc = max(v_min, min(v_max, val))
                y = pad_t + ph - ((vc - v_min) / (v_max - v_min)) * ph
                pts.extend([x, y])
            if len(pts) >= 4:
                chart_cv.create_line(*pts, fill=color, width=2)

        plot(can_v, ACCENT_YELLOW)
        plot(ina_v, ACCENT_GREEN)

    def draw_current_bar(curr_a: Optional[float], w: int) -> None:
        curr_cv.delete("all")
        w = max(200, w)
        mid = w // 2
        curr_cv.create_rectangle(10, 20, w - 10, 42, fill=BG_BAR, outline="")
        curr_cv.create_line(mid, 16, mid, 46, fill=FG_MUTED, width=2)
        curr_cv.create_text(14, 52, text="-10A", anchor="w", fill=FG_DIM, font=("DejaVu Sans Mono", 7))
        curr_cv.create_text(mid, 52, text="0A", fill=FG_DIM, font=("DejaVu Sans Mono", 7))
        curr_cv.create_text(w - 14, 52, text="+10A", anchor="e", fill=FG_DIM, font=("DejaVu Sans Mono", 7))
        if curr_a is None:
            curr_cv.create_text(mid, 9, text="— A", fill=FG_MUTED, font=("DejaVu Sans Mono", 9, "bold"))
            return
        span = (w - 20) / 2.0
        frac = max(-1.0, min(1.0, curr_a / 10.0))
        x2 = mid + frac * span
        col = ACCENT_CYAN if curr_a >= 0 else ACCENT_AMBER
        curr_cv.create_rectangle(min(mid, x2), 22, max(mid, x2), 40, fill=col, outline="")
        curr_cv.create_text(mid, 9, text=f"{curr_a:+.3f} A", fill=col, font=("DejaVu Sans Mono", 9, "bold"))

    def draw_gyro_bars(gx: float, gy: float, gz: float) -> None:
        gyr_cv.delete("all")
        w, mid, max_dps = 228, 114, 250.0
        for idx, (label, val, col) in enumerate([("GX", gx, ACCENT_CYAN), ("GY", gy, ACCENT_GREEN), ("GZ", gz, ACCENT_AMBER)]):
            y = 34 + idx * 60
            gyr_cv.create_text(12, y - 11, text=f"{label}: {val:+.1f} °/s", anchor="w", fill=FG_TEXT, font=("DejaVu Sans Mono", 9, "bold"))
            gyr_cv.create_rectangle(12, y, w - 12, y + 24, fill=BG_BAR, outline="")
            gyr_cv.create_line(mid, y - 2, mid, y + 26, fill=FG_MUTED)
            frac = max(-1.0, min(1.0, val / max_dps))
            x2 = mid + frac * (mid - 14)
            gyr_cv.create_rectangle(min(mid, x2), y + 2, max(mid, x2), y + 22, fill=col, outline="")

    def draw_cabin_chart(co2_vals, rh_vals, w: int, h: int) -> None:
        cab_chart_cv.delete("all")
        pad_l, pad_r, pad_t, pad_b = 42, 36, 20, 12
        pw, ph = max(20, w - pad_l - pad_r), max(20, h - pad_t - pad_b)
        cab_chart_cv.create_line(pad_l, 8, pad_l + 14, 8, fill=ACCENT_MINT, width=2)
        cab_chart_cv.create_text(pad_l + 18, 8, text="CO₂ ppm", anchor="w", fill=FG_MUTED, font=("DejaVu Sans Mono", 7))
        cab_chart_cv.create_line(pad_l + 82, 8, pad_l + 96, 8, fill=ACCENT_BLUE, width=2)
        cab_chart_cv.create_text(pad_l + 100, 8, text="%RH", anchor="w", fill=FG_MUTED, font=("DejaVu Sans Mono", 7))

        for ppm in (400, 1000, 1500, 2000, 2500):
            y = pad_t + ph - ((ppm - 400.0) / 2100.0) * ph
            cab_chart_cv.create_line(pad_l, y, pad_l + pw, y, fill="#1E2733")
            cab_chart_cv.create_text(pad_l - 6, y, text=str(ppm), anchor="e", fill=FG_DIM, font=("DejaVu Sans Mono", 7))
        for rh in (0, 50, 100):
            y = pad_t + ph - (rh / 100.0) * ph
            cab_chart_cv.create_text(pad_l + pw + 6, y, text=f"{rh}%", anchor="w", fill=ACCENT_BLUE, font=("DejaVu Sans Mono", 7))

        def plot(vals, vmin, vmax, color):
            if len(vals) < 2:
                return
            pts = []
            for i, val in enumerate(vals):
                x = pad_l + (i / max(1, SPARKLINE_POINTS - 1)) * pw
                vc = max(vmin, min(vmax, val))
                y = pad_t + ph - ((vc - vmin) / (vmax - vmin)) * ph
                pts.extend([x, y])
            cab_chart_cv.create_line(*pts, fill=color, width=2)

        plot(rh_vals, 0.0, 100.0, ACCENT_BLUE)
        plot(co2_vals, 400.0, 2500.0, ACCENT_MINT)

    def refresh_ui() -> None:
        nonlocal last_raw_seq, last_raw_built, last_int_seq, last_3fx_sig, last_filter_sig
        nonlocal last_ina_draw_sig, last_cab_draw_sig

        if is_stopping():
            try:
                root.destroy()
            except tk.TclError:
                pass
            return

        now_mono = time.monotonic()
        with state.lock:
            conn_status = state.conn_status
            uart_linked = state.uart_linked
            csv_name = state.csv_filename
            gps_locked = state.gps_filename_locked
            neo_led = state.neo_led
            can_total = state.can_rx_total
            int_total = state.int_total
            last_stat_sweep = state.last_stat_sweep
            fps = sum(1 for t in state.can_rx_window if now_mono - t <= 1.0)
            seen_ids = dict(state.last_seen_ids)

            vin_514, vin_4e1 = state.vin_514, state.vin_4e1
            pwr_txt, pwr_col = state.power_mode_text, state.power_mode_color
            rs_act, pwr_b7 = state.remote_start_active, state.pwr_b7_raw
            rpm, clt_c = state.rpm_0c9, state.coolant_c_4c1
            can_v, ina_v = state.can_volt_12a, state.ina_bus_v
            cnt_3f9, cnt_3f9_hex = state.counter_3f9, state.counter_3f9_hex
            b2_134, f_134 = state.b2_134_hex, state.full_134_hex
            f_191, f_1ed, b6_1ed, f_1ef = state.frame_191_hex, state.frame_1ed_hex, state.b6_1ed_raw, state.frame_1ef_hex
            f_3c1, f_3c9 = state.frame_3c1_hex, state.frame_3c9_hex
            bench = dict(state.bench_frames)
            cands_3fx = {k: list(v) for k, v in state.fuel_candidates_3fx.items()}

            ina_seq = state.ina_seq
            ina_online = state.ina_online
            ina_shunt, ina_curr, ina_pow = state.ina_shunt_mv, state.ina_curr_a, state.ina_pow_w
            ina_en, ina_die, ina_alrt = state.ina_energy_j, state.ina_die_c, state.ina_alert
            hist_ina_v, hist_can_v = list(state.ina_history_v), list(state.can_history_v)

            ax, ay, az = state.ax, state.ay, state.az
            gx, gy, gz = state.gx, state.gy, state.gz
            imu_t, imu_wakes, imu_drdy = state.imu_temp_c, state.imu_wakes, state.imu_drdy
            mx, my, mz, hdg, mag_st = state.mx, state.my, state.mz, state.hdg_deg, state.mag_st

            scd_seq, scd_status, scd_err = state.scd_seq, state.scd_status, state.scd_err_count
            scd_co2, scd_temp, scd_rh, scd_dp = state.scd_co2_ppm, state.scd_temp_c, state.scd_rh_pct, state.scd_dew_c
            hist_co2, hist_rh = list(state.scd_history_co2), list(state.scd_history_rh)

            gps_en, gps_fix = state.gps_en, state.gps_fix
            gps_q, gps_sats, gps_hdop = state.gps_q, state.gps_sats, state.gps_hdop
            gps_utc = state.gps_utc
            gps_lat, gps_lon = state.gps_lat, state.gps_lon
            gps_mph, gps_crs = state.gps_mph, state.gps_course
            gps_alt_m, gps_alt_ft = state.gps_alt_m, state.gps_alt_ft

            raw_seq = state.raw_seq
            raw_list = list(state.raw_frames) if raw_seq != last_raw_seq else None
            int_seq = state.int_seq
            int_snap = list(state.int_events) if int_seq != last_int_seq else None

        # --- Top Bar ---
        if conn_status == "CONNECTED":
            lbl_conn.config(
                text="LINKED" if uart_linked else "WAIT LINK",
                fg=ACCENT_GREEN if uart_linked else ACCENT_CYAN,
            )
        else:
            lbl_conn.config(text=conn_status, fg=ACCENT_AMBER)

        neo_canvas.itemconfig(neo_dot, fill=NEO_COLOR_MAP.get(neo_led, FG_MUTED))
        short_name = csv_name if len(csv_name) <= 18 else csv_name[:8] + "…" + csv_name[-8:]
        lbl_file.config(text=short_name, fg=ACCENT_CYAN if gps_locked else FG_TEXT)
        lbl_top_counts.config(text=f"RX:{can_total} INT:{int_total}")

        if scd_co2 is not None and scd_status == "ONLINE":
            c_fg = ACCENT_GREEN if scd_co2 < 1000 else (ACCENT_AMBER if scd_co2 < 1500 else ACCENT_RED)
            c_bg = "#143022" if scd_co2 < 1000 else ("#3A2914" if scd_co2 < 1500 else "#3A181A")
            lbl_co2_pill.config(text=f"CO2 {scd_co2:.0f}", bg=c_bg, fg=c_fg)
        else:
            lbl_co2_pill.config(text=f"CO2 {scd_status[:3]}", bg="#1E2530", fg=FG_MUTED)

        if gps_fix:
            lbl_gps_pill.config(text=f"FIX {gps_sats}", bg="#143022", fg=ACCENT_GREEN)
        else:
            lbl_gps_pill.config(text=f"NO FIX ({gps_sats})" if gps_en else "GPS OFF", bg="#331A1D", fg=ACCENT_RED)

        active_idx = nb.index(nb.select())

        # --- Tab 1: Decoded ---
        if active_idx == 0:
            lbl_pwr_val.config(text=pwr_txt, fg=pwr_col if (0x1F1 in seen_ids and now_mono - seen_ids[0x1F1] < STALE_SIGNAL_SEC) else FG_DIM)
            rs_str = "ACTIVE" if rs_act else ("OFF" if rs_act is False else "—")
            lbl_pwr_sub.config(text=f"RStart: {rs_str}  |  B7: {f'0x{pwr_b7:02X}' if pwr_b7 is not None else '—'}")

            if rpm is not None:
                live = (0x0C9 in seen_ids and now_mono - seen_ids[0x0C9] < STALE_SIGNAL_SEC)
                lbl_rpm_val.config(text=f"{rpm:,.0f}", fg=ACCENT_CYAN if live else FG_DIM)
                w = max(140, rpm_bar.winfo_width())
                frac = max(0.0, min(1.0, rpm / 6500.0))
                col = ACCENT_RED if rpm >= 5000 else (ACCENT_AMBER if rpm >= 4000 else ACCENT_CYAN)
                rpm_bar.coords(rpm_rect, 0, 0, frac * w, 20)
                rpm_bar.itemconfig(rpm_rect, fill=col if live else FG_DIM)
            else:
                lbl_rpm_val.config(text="—", fg=FG_MUTED)
                rpm_bar.coords(rpm_rect, 0, 0, 0, 20)

            if clt_c is not None:
                clt_f = clt_c * 9.0 / 5.0 + 32.0
                col = ACCENT_RED if clt_c >= 105 else (ACCENT_GREEN if clt_c >= 70 else ACCENT_BLUE)
                lbl_clt_val.config(text=f"{clt_c} °C", fg=col)
                lbl_clt_f.config(text=f"{clt_f:.0f} °F")
                w = max(140, clt_bar.winfo_width())
                frac = max(0.0, min(1.0, (clt_c - 40.0) / 85.0))
                clt_bar.coords(clt_rect, 0, 0, frac * w, 16)
                clt_bar.itemconfig(clt_rect, fill=col)

            v_can_live = (0x12A in seen_ids and now_mono - seen_ids[0x12A] < STALE_SIGNAL_SEC)
            lbl_vlt_ina.config(
                text=f"INA  {ina_v:.2f} V" if ina_v is not None else "INA  — V",
                fg=ACCENT_GREEN if ina_online else FG_DIM,
            )
            lbl_vlt_can.config(
                text=f"0x12A*  {can_v:.2f} V" if can_v is not None else "0x12A*  — V",
                fg=ACCENT_YELLOW if v_can_live else FG_DIM,
            )

            lbl_vin_full.config(text=f"{vin_514}{vin_4e1}" if (vin_514 or vin_4e1) else "—")
            lbl_vin_parts.config(text=f"0x514: {vin_514 or '—'}   |   0x4E1: {vin_4e1 or '—'}")
            lbl_fuel_sub.config(text=f"0x3F9* {cnt_3f9} ({cnt_3f9_hex})" if cnt_3f9 is not None else "0x3F9*: —")

            corr_texts = {
                0x134: f"B2={b2_134}  [{f_134}]",
                0x191: f_191,
                0x1ED: f"{f_1ed} (B6:{f'0x{b6_1ed:02X}' if b6_1ed is not None else '—'})",
                0x1EF: f_1ef,
                0x3C1: f_3c1,
                0x3C9: f_3c9,
            }
            for cid, (dot, val) in corr_rows.items():
                live = (cid in seen_ids and now_mono - seen_ids[cid] < STALE_SIGNAL_SEC)
                dot.config(text="●" if live else "○", fg=ACCENT_GREEN if live else FG_DIM)
                val.config(text=corr_texts[cid], fg=FG_TEXT if live else FG_DIM)

            for bid, (dot, val) in bench_rows.items():
                live = (bid in seen_ids and now_mono - seen_ids[bid] < STALE_SIGNAL_SEC)
                item = bench.get(bid)
                txt = f'{item[0]} "{item[1]}"' if (item and item[1]) else (item[0] if item else "—")
                dot.config(text="●" if live else "○", fg=ACCENT_CYAN if live else FG_DIM)
                val.config(text=txt, fg=FG_TEXT if live else FG_DIM)

        # --- Tab 2: Power / INA ---
        elif active_idx == 1:
            cw, ch = max(320, chart_cv.winfo_width()), max(180, chart_cv.winfo_height())
            curr_w = max(200, curr_cv.winfo_width())
            sig = (ina_seq, cw, ch, curr_w)
            if sig != last_ina_draw_sig:
                last_ina_draw_sig = sig
                if ina_v is not None:
                    v_clamp = max(6.0, min(18.0, ina_v))
                    rad = math.radians(210.0 - ((v_clamp - 6.0) / 12.0) * 240.0)
                    gauge_cv.coords(gauge_needle, 146, 126, 146 + 80 * math.cos(rad), 126 - 80 * math.sin(rad))
                    col = ACCENT_GREEN if 12.2 <= ina_v <= 14.8 else (ACCENT_AMBER if 10.5 <= ina_v < 12.2 else ACCENT_RED)
                    gauge_cv.itemconfig(gauge_txt_v, text=f"{ina_v:.2f} V", fill=col)
                else:
                    gauge_cv.itemconfig(gauge_txt_v, text="— V", fill=FG_MUTED)

                if ina_online:
                    lbl_ina_stats.config(
                        text=(
                            (f"Shunt mV : {ina_shunt:.3f}\n" if ina_shunt is not None else "Shunt mV : —\n")
                            + (f"Current  : {ina_curr:+.3f} A\n" if ina_curr is not None else "Current  : —\n")
                            + (f"Power    : {ina_pow:.3f} W\n" if ina_pow is not None else "Power    : —\n")
                            + (f"Energy   : {ina_en:.2f} J\n" if ina_en is not None else "Energy   : —\n")
                            + (f"Die Temp : {ina_die:.1f} °C\n" if ina_die is not None else "Die Temp : —\n")
                            + f"ALERT D9 : {'ACTIVE!' if ina_alrt else 'Clear'}"
                        )
                    )
                else:
                    lbl_ina_stats.config(text="INA228 OFFLINE / waiting…")

                draw_voltage_chart(hist_ina_v, hist_can_v, cw, ch)
                draw_current_bar(ina_curr, curr_w)

        # --- Tab 3: IMU / Mag ---
        elif active_idx == 2:
            gx_g = max(-2.0, min(2.0, ax / 9.80665))
            gy_g = max(-2.0, min(2.0, ay / 9.80665))
            dx = acc_cx + (gx_g / 2.0) * (acc_r - 10)
            dy = acc_cy - (gy_g / 2.0) * (acc_r - 10)
            acc_cv.coords(acc_dot, dx - 8, dy - 8, dx + 8, dy + 8)
            gz_g = max(-2.0, min(2.0, az / 9.80665))
            z_end = 106 - (gz_g / 2.0) * 80
            acc_cv.coords(az_rect, 205, min(106, z_end), 217, max(106, z_end))
            lbl_acc_txt.config(text=f"ax: {ax:+.2f} m/s²\nay: {ay:+.2f} m/s²\naz: {az:+.2f} m/s²")

            draw_gyro_bars(gx, gy, gz)
            t_str = f"{imu_t:.1f} °C" if imu_t is not None else "—"
            lbl_gyr_txt.config(text=f"IMU Temp   : {t_str}\nINT1 Wakes : {imu_wakes}\nINT2 DRDY  : {imu_drdy}")

            hrad = math.radians(hdg)
            mag_cv.coords(mag_needle, mcx, mcy, mcx + (mr - 28) * math.sin(hrad), mcy - (mr - 28) * math.cos(hrad))
            mag_cv.itemconfig(mag_hdg_txt, text=f"{hdg:.1f}°")
            lbl_mag_txt.config(text=f"mx/my/mz (µT):\n{mx:+.1f} / {my:+.1f} / {mz:+.1f}\nSTATUS: {mag_st}")

        # --- Tab 4: Cabin / SCD-30 ---
        elif active_idx == 3:
            cw, ch = max(400, cab_chart_cv.winfo_width()), max(110, cab_chart_cv.winfo_height())
            rh_w = max(140, rh_bar_cv.winfo_width())
            sig = (scd_seq, cw, ch, rh_w)
            if sig != last_cab_draw_sig:
                last_cab_draw_sig = sig
                if scd_co2 is not None and scd_status == "ONLINE":
                    p_clamp = max(400.0, min(2500.0, scd_co2))
                    rad = math.radians(210.0 - ((p_clamp - 400.0) / 2100.0) * 240.0)
                    co2_cv.coords(co2_needle, 148, 124, 148 + 78 * math.cos(rad), 124 - 78 * math.sin(rad))
                    if scd_co2 < 1000:
                        col, qual = ACCENT_GREEN, "FRESH"
                    elif scd_co2 < 1500:
                        col, qual = ACCENT_AMBER, "ELEVATED — VENT"
                    else:
                        col, qual = ACCENT_RED, "HIGH — OPEN VENT"
                    co2_cv.itemconfig(co2_txt_val, text=f"{scd_co2:.0f} ppm", fill=col)
                    co2_cv.itemconfig(co2_txt_sub, text=qual, fill=col)
                else:
                    co2_cv.itemconfig(co2_txt_val, text="— ppm", fill=FG_MUTED)
                    co2_cv.itemconfig(co2_txt_sub, text=scd_status, fill=ACCENT_AMBER if scd_status == "OFFLINE" else FG_DIM)

                if scd_temp is not None:
                    lbl_scd_temp.config(text=f"{scd_temp:.1f} °C")
                    lbl_scd_tempf.config(text=f"{scd_temp * 9.0 / 5.0 + 32.0:.1f} °F")
                else:
                    lbl_scd_temp.config(text="— °C")
                    lbl_scd_tempf.config(text="— °F")

                if scd_dp is not None:
                    lbl_scd_dp.config(text=f"{scd_dp:.1f} °C")
                    lbl_scd_dpf.config(text=f"{scd_dp * 9.0 / 5.0 + 32.0:.1f} °F")
                else:
                    lbl_scd_dp.config(text="— °C")
                    lbl_scd_dpf.config(text="— °F")

                if scd_rh is not None:
                    rh_frac = max(0.0, min(1.0, scd_rh / 100.0))
                    rh_bar_cv.coords(rh_rect, 0, 0, rh_frac * rh_w, 24)
                    rh_bar_cv.itemconfig(rh_rect, fill=ACCENT_BLUE if scd_rh < 70 else ACCENT_AMBER)
                    rh_bar_cv.itemconfig(rh_txt, text=f"{scd_rh:.1f} %RH")
                else:
                    rh_bar_cv.coords(rh_rect, 0, 0, 0, 24)
                    rh_bar_cv.itemconfig(rh_txt, text="— %RH")

                lbl_scd_meta.config(
                    text=f"Status: {scd_status}  |  Errors: {scd_err}  |  Log: {SCD30_ACTIVE_LOG_SEC:.0f}s active / {SCD30_BG_LOG_SEC:.0f}s bg"
                )
                draw_cabin_chart(hist_co2, hist_rh, cw, ch)

        # --- Tab 5: GPS / INT ---
        elif active_idx == 4:
            lat_s = f"{gps_lat:.6f}" if gps_lat is not None else "—"
            lon_s = f"{gps_lon:.6f}" if gps_lon is not None else "—"
            spd_s = f"{gps_mph:.1f} mph" if gps_mph is not None else "—"
            crs_s = f"{gps_crs:.1f}°" if gps_crs is not None else "—"
            alt_s = f"{gps_alt_ft:.0f} ft ({gps_alt_m:.1f} m)" if gps_alt_ft is not None else "—"
            hdop_s = f"{gps_hdop:.2f}" if gps_hdop is not None else "—"
            lbl_gps_body.config(
                text=(
                    f"Enabled : {'YES' if gps_en else 'NO'}   Fix: {'YES' if gps_fix else 'NO'} (q={gps_q})\n"
                    f"Sats    : {gps_sats}     HDOP: {hdop_s}\n"
                    f"UTC     : {gps_utc}\n"
                    f"Lat/Lon : {lat_s}, {lon_s}\n"
                    f"Speed   : {spd_s}  Course: {crs_s}\n"
                    f"Alt     : {alt_s}\n"
                    f"Sweep   : {last_stat_sweep}"
                )
            )

            sig_3fx = tuple(sorted((cid, v[0], v[1]) for cid, v in cands_3fx.items()))
            if sig_3fx != last_3fx_sig:
                last_3fx_sig = sig_3fx
                txt_3fx.config(state="normal")
                txt_3fx.delete("1.0", "end")
                if cands_3fx:
                    txt_3fx.insert("end", "ID     CHG  HEX DATA\n")
                    for cid in sorted(cands_3fx):
                        hx, chg, _ts = cands_3fx[cid]
                        txt_3fx.insert("end", f"0x{cid:03X} {chg:4d}  {hx}\n")
                else:
                    txt_3fx.insert("end", "No 0x3F0–0x3FF frames seen yet.")
                txt_3fx.config(state="disabled")

            if int_snap is not None:
                last_int_seq = int_seq
                txt_int.config(state="normal")
                txt_int.delete("1.0", "end")
                for line in int_snap:
                    txt_int.insert("end", line + "\n")
                txt_int.config(state="disabled")

        # --- Tab 6: Raw CAN (incremental color-coded append) ---
        elif active_idx == 5:
            lbl_raw_rate.config(text=f"{fps} fps | {can_total} rx")
            flt = raw_filter_var.get().strip().upper()
            show_non_can = raw_show_non_can.get()
            fsig = (flt, show_non_can)

            if not raw_paused.get():
                need_full_rebuild = (not last_raw_built) or (fsig != last_filter_sig)
                delta = raw_seq - last_raw_seq

                if need_full_rebuild or (delta > 0 and (raw_list is None or delta > len(raw_list))):
                    if raw_list is None:
                        with state.lock:
                            raw_list = list(state.raw_frames)
                    last_filter_sig = fsig
                    last_raw_built = True
                    last_raw_seq = raw_seq

                    txt_raw.config(state="normal")
                    txt_raw.delete("1.0", "end")
                    for fr in raw_list:
                        if record_matches(fr, flt, show_non_can):
                            txt_raw.insert("end", format_raw_line(fr), fr.row_type)
                    txt_raw.see("end")
                    txt_raw.config(state="disabled")

                elif delta > 0 and raw_list is not None:
                    last_raw_seq = raw_seq
                    new_items = raw_list[-delta:]
                    appended = False
                    txt_raw.config(state="normal")
                    for fr in new_items:
                        if record_matches(fr, flt, show_non_can):
                            txt_raw.insert("end", format_raw_line(fr), fr.row_type)
                            appended = True
                    if appended:
                        line_count = int(txt_raw.index("end-1c").split(".")[0])
                        if line_count > RAW_CAN_BUFFER_SIZE:
                            txt_raw.delete("1.0", f"{line_count - RAW_CAN_BUFFER_SIZE + 1}.0")
                        txt_raw.see("end")
                    txt_raw.config(state="disabled")

        root.after(UI_REFRESH_MS, refresh_ui)

    root.after(UI_REFRESH_MS, refresh_ui)
    root.mainloop()


# ---------------------------------------------------------------------------
# Entry Point
# ---------------------------------------------------------------------------
def main() -> int:
    parser = argparse.ArgumentParser(description="YukonFeather UART/SCD-30 logger & 7\" HUD")
    parser.add_argument("--no-gui", action="store_true", help="Run headless without Tkinter dashboard")
    parser.add_argument("--windowed", action="store_true", help="Start dashboard in a window instead of fullscreen")
    parser.add_argument("--fullscreen", action="store_true", help=argparse.SUPPRESS)  # Backwards compatibility
    args = parser.parse_args()

    signal.signal(signal.SIGTERM, handle_os_signal)
    signal.signal(signal.SIGINT, handle_os_signal)
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, handle_os_signal)

    # Assert BCM 25 HIGH & monitor BCM 24 before heavy initialization
    sleepy_pi = SleepyPiGPIO()
    sleepy_pi.start()

    state = TelemetryState()
    controller = LoggerController(state)

    atexit.register(lambda: controller.send_log_off_safe("atexit"))

    prev_excepthook = sys.excepthook

    def handle_uncaught(exc_type, exc_value, exc_tb) -> None:
        crash_requested.set()
        stop_requested.set()
        controller.send_log_off_safe("uncaught_exception")
        prev_excepthook(exc_type, exc_value, exc_tb)

    sys.excepthook = handle_uncaught

    def handle_thread_exc(exc_args) -> None:
        log.error(
            "Uncaught thread exception in %s:\n%s",
            getattr(exc_args.thread, "name", "unknown"),
            "".join(traceback.format_exception(exc_args.exc_type, exc_args.exc_value, exc_args.exc_traceback)),
        )
        crash_requested.set()
        stop_requested.set()
        controller.send_log_off_safe("thread_crash")

    threading.excepthook = handle_thread_exc

    use_gui = not args.no_gui
    if use_gui and not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        log.warning("No DISPLAY/WAYLAND_DISPLAY detected; running headless (--no-gui).")
        use_gui = False

    start_fullscreen = not args.windowed
    initial_view = "DECODED" if use_gui else "HEADLESS"
    log.info(
        "Logger ready. Desktop=%s, InitialView=%s, Fullscreen=%s.",
        DESKTOP_DIR,
        initial_view,
        start_fullscreen if use_gui else False,
    )

    exit_code = 0
    try:
        controller.start(initial_view=initial_view)
        if use_gui:
            build_and_run_gui(controller, state, fullscreen=start_fullscreen)
        else:
            while not is_stopping():
                time.sleep(0.2)
    except BaseException:
        log.error("Fatal error in main():\n%s", traceback.format_exc())
        crash_requested.set()
        exit_code = 1
    finally:
        controller.stop(reason="crash" if crash_requested.is_set() else "exit")

        if shutdown_requested.is_set():
            shutdown_bin = shutil.which("shutdown") or "/sbin/shutdown"
            cmd = [shutdown_bin, "-h", "now"] if os.geteuid() == 0 else ["sudo", shutdown_bin, "-h", "now"]
            log.warning("Executing safe shutdown: %s", " ".join(cmd))
            try:
                subprocess.run(cmd, check=True)
                while not stop_requested.is_set():
                    time.sleep(0.5)
            except Exception as exc:
                log.error("Shutdown command failed: %s", exc)
        else:
            log.info("Logger exited cleanly without shutting down the Pi.")

        sleepy_pi.stop(shutting_down=shutdown_requested.is_set())

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())