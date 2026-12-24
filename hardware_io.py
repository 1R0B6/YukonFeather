#!/usr/bin/env python3
"""
hardware_io.py
Low-level hardware interfaces: Sleepy Pi 2 GPIO handshake/shutdown monitor and
Adafruit Feather USB port discovery helpers.
No I2C bus access is performed on the Raspberry Pi (SCD-30 is read by
YukonFeather.ino and sent over UART).

Version: V0.1.1.2
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Optional

import serial.tools.list_ports

from config import (
    ADAFRUIT_VID,
    HANDSHAKE_PIN,
    KEEP_HANDSHAKE_HIGH_ON_EXIT,
    SHUTDOWN_CMD_PIN,
    SHUTDOWN_CONFIRM_SAMPLES,
    SHUTDOWN_POLL_SEC,
    SHUTDOWN_PULL_DOWN,
    TARGET_SERIAL_NUMBER,
)
from utils import (
    crash_requested,
    shutdown_requested,
    stop_requested,
)

try:
    import RPi.GPIO as GPIO
except (ImportError, RuntimeError):
    GPIO = None

__version__ = "0.1.1.2"
VERSION_TAG = "V0.1.1.2"

log = logging.getLogger("feather_logger")


# ---------------------------------------------------------------------------
# USB Serial Port Discovery (Feather M4 CAN / VID 0x239A)
# ---------------------------------------------------------------------------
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
