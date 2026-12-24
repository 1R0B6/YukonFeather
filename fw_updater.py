#!/usr/bin/env python3
"""
fw_updater.py
OTA software download (curl from raw GitHub URLs), Python/.bin validation,
1200-baud bootloader reset, bossac flashing for Feather M4 CAN (ATSAME51J19A),
and post-flash UART reconnection/acknowledgement workflow.

Version: V0.1.1.3
"""

from __future__ import annotations

import os
import py_compile
import shutil
import struct
import subprocess
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Optional

import serial
import serial.tools.list_ports

from config import (
    ADAFRUIT_VID,
    BOOTLOADER_WAIT_SEC,
    BOSSAC_BIN,
    BOSSAC_OFFSET,
    BOSSAC_PORT_BASENAME_ONLY,
    BOSSAC_TIMEOUT_SEC,
    CURL_BIN,
    CURL_CONNECT_TIMEOUT_SEC,
    CURL_MAX_TIME_SEC,
    DESKTOP_DIR,
    FEATHER_APP_START_ADDR,
    FEATHER_FLASH_END_ADDR,
    FEATHER_MAX_BIN_BYTES,
    FEATHER_MIN_BIN_BYTES,
    FEATHER_RAM_END_ADDR,
    FEATHER_RAM_START_ADDR,
    FW_BIN_NAME,
    FW_BIN_URL,
    LOGGER_SCRIPT_NAME,
    LOGGER_UPDATE_URL,
    UART_ACK_WAIT_SEC,
    UART_RECONNECT_WAIT_SEC,
)
from hardware_io import find_adafruit_port_info
from utils import chown_for_sudo_user, is_os_shutdown_requested, is_stopping

if TYPE_CHECKING:
    from logger_controller import LoggerController

__version__ = "0.1.1.3"
VERSION_TAG = "V0.1.1.3"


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


def run_feather_fw_update(
    controller: LoggerController,
    emit: Callable[[str], None],
    result_info: Optional[dict] = None,
) -> bool:
    """
    Runs in a worker thread:
      1. If connected to Wi-Fi/network, uses curl to download feather_logger.py and
         YukonFeather.bin from raw GitHub URLs to ~/Desktop (with validation).
      2. Pauses UART logger (sends LOG_OFF & closes port).
      3. Triggers 1200-baud bootloader reset and flashes YukonFeather.bin via bossac.
      4. Resets UART connection, sends LOG_ON + active VIEW, and waits for ack.
    """
    if result_info is not None:
        result_info.setdefault("py_updated", False)
        result_info.setdefault("fw_flashed", False)

    if is_os_shutdown_requested():
        emit("ABORTED: System shutdown is active.")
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
            if result_info is not None:
                result_info["py_updated"] = True
            emit(f"OK: {py_msg}")
            emit("Note: Updated feather_logger.py saved. Tap 'Restart Logger' to reload via systemd.")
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
            if result_info is not None:
                result_info["fw_flashed"] = True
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
