#!/usr/bin/env python3
"""
fw_updater.py
OTA software download (curl from raw GitHub URLs), staged all-or-nothing
validation and atomic commit with rollback for all 12 Python modules plus
YukonFeather.bin, 1200-baud bootloader reset, bossac flashing for
Feather M4 CAN (ATSAME51J19A), and post-flash UART reconnection workflow.

Version: V0.1.1.4
"""

from __future__ import annotations

import os
import py_compile
import re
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
    FEATHER_APP_START_ADDR,
    FEATHER_FLASH_END_ADDR,
    FEATHER_MAX_BIN_BYTES,
    FEATHER_MIN_BIN_BYTES,
    FEATHER_RAM_END_ADDR,
    FEATHER_RAM_START_ADDR,
    FW_BIN_NAME,
    FW_BIN_URL,
    PYTHON_EXECUTABLE_FILES,
    PYTHON_MIN_FILE_BYTES,
    PYTHON_UPDATE_URLS,
    UART_ACK_WAIT_SEC,
    UART_RECONNECT_WAIT_SEC,
    UPDATE_TARGET_DIR,
)
from hardware_io import find_adafruit_port_info
from utils import chown_for_sudo_user, is_os_shutdown_requested, is_stopping

if TYPE_CHECKING:
    from logger_controller import LoggerController

__version__ = "0.1.1.4"
VERSION_TAG = "V0.1.1.4"

_GITHUB_BLOB_RE = re.compile(
    r"^https://github\.com/([^/]+)/([^/]+)/blob/([^/]+)/(.+)$"
)


def normalize_github_raw_url(url: str) -> str:
    """Converts github.com/.../blob/... links to raw.githubusercontent.com URLs."""
    cleaned = url.strip()
    match = _GITHUB_BLOB_RE.match(cleaned)
    if match:
        owner, repo, branch, rel_path = match.groups()
        return f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/{rel_path}"
    return cleaned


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
    """Sanity-checks size, HTML/JSON guard, and SAME51J19A Cortex-M4 vector table."""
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
    """Checks non-empty, not HTML/JSON, and valid Python syntax without littering __pycache__."""
    try:
        size = path.stat().st_size
        if size < PYTHON_MIN_FILE_BYTES:
            return False, f"Python file too small ({size} bytes)."
        with open(path, "rb") as f:
            head = f.read(64)
    except OSError as exc:
        return False, f"Could not read script: {exc}"

    lead = head.lstrip().lower()
    if lead.startswith((b"<!doctype", b"<html", b"<head", b"{")):
        return False, "Downloaded file looks like HTML/JSON, not Python (check raw GitHub URL)."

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


def _curl_download_to_path(
    url: str,
    staged_path: Path,
    validator: Callable[[Path], tuple[bool, str]],
    emit: Callable[[str], None],
    label: str,
) -> tuple[str, str]:
    """
    Downloads `url` (normalizing GitHub /blob/ links to raw URLs) to `staged_path`
    via `curl` and validates the downloaded file in place.
    Returns (status, message) where status is "OK", "OFFLINE", or "ERROR".
    """
    curl_bin = shutil.which(CURL_BIN) or (CURL_BIN if os.path.isfile(CURL_BIN) else None)
    if not curl_bin:
        return "ERROR", "`curl` not found on PATH."

    raw_url = normalize_github_raw_url(url)
    try:
        cmd = [
            curl_bin,
            "-fsSL",
            "-H", "Cache-Control: no-cache",
            "--retry", "2",
            "--retry-delay", "1",
            "--connect-timeout", str(CURL_CONNECT_TIMEOUT_SEC),
            "--max-time", str(CURL_MAX_TIME_SEC),
            "-o", str(staged_path),
            raw_url,
        ]
        emit(f"curl -> {label}")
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

        valid, vmsg = validator(staged_path)
        if not valid:
            return "ERROR", vmsg

        return "OK", vmsg
    except subprocess.TimeoutExpired:
        return "OFFLINE", f"curl timed out downloading {raw_url}"
    except Exception as exc:
        return "ERROR", f"Download error: {exc}"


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

        status, msg = _curl_download_to_path(url, tmp_path, validator, emit, dest_path.name)
        if status != "OK":
            return status, msg

        os.chmod(tmp_path, mode)
        chown_for_sudo_user(tmp_path)
        os.replace(tmp_path, dest_path)
        tmp_path = None
        return "OK", f"Saved {dest_path} — {msg}"
    except Exception as exc:
        return "ERROR", f"Download error: {exc}"
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _commit_staged_bundle(
    staged_items: list[tuple[str, Path, int]],
    target_dir: Path,
    backup_dir: Path,
) -> tuple[bool, str]:
    """
    Atomically installs all staged files into `target_dir` with full rollback
    if any replace step fails.
    """
    backup_dir.mkdir(parents=True, exist_ok=True)
    replaced: list[tuple[Path, Optional[Path]]] = []
    try:
        for name, staged_path, mode in staged_items:
            dest_path = target_dir / name
            backup_path: Optional[Path] = None
            if dest_path.exists():
                backup_path = backup_dir / name
                shutil.copy2(dest_path, backup_path)

            os.chmod(staged_path, mode)
            chown_for_sudo_user(staged_path)
            os.replace(staged_path, dest_path)
            replaced.append((dest_path, backup_path))
        return True, f"Committed {len(replaced)} file(s) to {target_dir}."
    except Exception as exc:
        rollback_errors: list[str] = []
        for dest_path, backup_path in reversed(replaced):
            try:
                if backup_path is not None and backup_path.exists():
                    os.replace(backup_path, dest_path)
                    chown_for_sudo_user(dest_path)
                elif dest_path.exists():
                    dest_path.unlink()
            except OSError as rb_exc:
                rollback_errors.append(f"{dest_path.name}: {rb_exc}")
        if rollback_errors:
            return False, f"Commit failed ({exc}); rollback issues: {'; '.join(rollback_errors)}"
        return False, f"Commit failed ({exc}); all previous files restored."


def run_feather_fw_update(
    controller: LoggerController,
    emit: Callable[[str], None],
    result_info: Optional[dict] = None,
) -> bool:
    """
    Runs in a worker thread:
      1. If connected to Wi-Fi/network, stages all 12 Python modules and
         YukonFeather.bin from raw GitHub URLs via curl into a temporary folder
         on UPDATE_TARGET_DIR (~/Desktop), validates every file, and atomically
         commits the complete bundle with rollback on error (all-or-nothing).
         Clears __pycache__ after Python replacement so Restart Logger loads fresh code.
      2. Validates local YukonFeather.bin and bossac.
      3. Pauses UART logger (sends LOG_OFF & closes port).
      4. Triggers 1200-baud bootloader reset and flashes YukonFeather.bin via bossac.
      5. Resets UART connection, sends LOG_ON + active VIEW, and waits for ack.
    """
    if result_info is not None:
        result_info.setdefault("py_updated", False)
        result_info.setdefault("py_updated_count", 0)
        result_info.setdefault("fw_flashed", False)
        result_info.setdefault("py_failed", [])

    if is_os_shutdown_requested():
        emit("ABORTED: System shutdown is active.")
        return False

    target_dir = Path(UPDATE_TARGET_DIR)
    target_dir.mkdir(parents=True, exist_ok=True)
    bin_path = target_dir / FW_BIN_NAME

    running_dir = Path(__file__).resolve().parent
    if running_dir != target_dir.resolve():
        emit(f"Note: Running from {running_dir}; OTA downloads target {target_dir}.")

    # --- Step 1: Stage & validate all 12 Python modules + YukonFeather.bin ---
    has_net, net_desc = detect_network_state()
    emit(f"Network check: {net_desc}")

    offline = not has_net
    py_updated = False
    if has_net:
        stage_dir = Path(tempfile.mkdtemp(dir=target_dir, prefix=".yukon_ota_"))
        try:
            staged_py: list[tuple[str, Path, int]] = []
            failed_py: list[str] = []
            total_py = len(PYTHON_UPDATE_URLS)
            emit(f"Downloading {total_py} Python modules + {FW_BIN_NAME} into staging folder...")

            for name, url in PYTHON_UPDATE_URLS.items():
                if is_os_shutdown_requested() or is_stopping():
                    emit("ABORTED: Stop/shutdown requested during download; no files replaced.")
                    return False

                staged_path = stage_dir / name
                mode = 0o755 if name in PYTHON_EXECUTABLE_FILES else 0o644
                status, msg = _curl_download_to_path(
                    url, staged_path, validate_python_script, emit, name
                )
                if status == "OK":
                    staged_py.append((name, staged_path, mode))
                    emit(f"  OK ({len(staged_py)}/{total_py}): {name} — {msg}")
                elif status == "OFFLINE":
                    if not staged_py and not failed_py:
                        offline = True
                        emit(f"OFFLINE: {msg} — skipping GitHub downloads; checking local Desktop .bin.")
                        break
                    emit(f"ABORTED ({name}): Connection dropped mid-update ({msg}).")
                    emit("No Python files were replaced (all-or-nothing safeguard).")
                    return False
                else:
                    failed_py.append(f"{name}: {msg}")
                    emit(f"  ERROR ({name}): {msg}")

            if failed_py:
                if result_info is not None:
                    result_info["py_failed"] = list(failed_py)
                emit(
                    f"ABORTED: {len(failed_py)} Python file(s) failed validation/download; "
                    "NO files were replaced and firmware flash was skipped."
                )
                return False

            if not offline:
                if is_os_shutdown_requested() or is_stopping():
                    emit("ABORTED: Stop/shutdown requested before firmware download; no files replaced.")
                    return False

                staged_bin = stage_dir / FW_BIN_NAME
                bin_status, bin_msg = _curl_download_to_path(
                    FW_BIN_URL, staged_bin, validate_feather_bin, emit, FW_BIN_NAME
                )
                if bin_status == "OK":
                    emit(f"  OK: {FW_BIN_NAME} — {bin_msg}")
                elif bin_status == "OFFLINE":
                    emit(f"ABORTED ({FW_BIN_NAME}): {bin_msg}")
                    emit("No Python files were replaced so Pi code and firmware stay in sync.")
                    return False
                else:
                    emit(f"ERROR ({FW_BIN_NAME}): {bin_msg}")
                    emit("ABORTED: No Python files were replaced and firmware flash was skipped.")
                    return False

                if is_os_shutdown_requested() or is_stopping():
                    emit("ABORTED: Stop/shutdown requested before commit; no files replaced.")
                    return False

                commit_items = [*staged_py, (FW_BIN_NAME, staged_bin, 0o644)]
                backup_dir = stage_dir / "_backup"
                committed, commit_msg = _commit_staged_bundle(commit_items, target_dir, backup_dir)
                if not committed:
                    emit(f"ABORTED: {commit_msg}")
                    return False

                # Clear stale bytecode so Restart Logger always imports freshly committed modules
                pycache_dir = target_dir / "__pycache__"
                if pycache_dir.is_dir():
                    shutil.rmtree(pycache_dir, ignore_errors=True)

                py_updated = True
                if result_info is not None:
                    result_info["py_updated"] = True
                    result_info["py_updated_count"] = len(staged_py)
                emit(f"OK: Updated all {len(staged_py)} Python modules + {FW_BIN_NAME} in {target_dir}.")
                emit("Note: Tap 'Restart Logger' after flashing completes to reload updated modules.")
        finally:
            shutil.rmtree(stage_dir, ignore_errors=True)
    else:
        emit("Offline — skipping GitHub download; checking local Desktop firmware...")

    # --- Step 2: Validate local .bin and bossac before touching UART ---
    if not bin_path.is_file():
        emit(
            f"ERROR: {bin_path} not found.\n"
            f"Connect to Wi-Fi or copy {FW_BIN_NAME} to {target_dir} and retry."
        )
        if py_updated:
            emit(f"Note: Python modules remain updated in {target_dir}; tap 'Restart Logger' to reload.")
        return False

    valid_bin, vbin_msg = validate_feather_bin(bin_path)
    if not valid_bin:
        emit(f"ERROR: Local {bin_path.name} failed validation: {vbin_msg}")
        if py_updated:
            emit(f"Note: Python modules remain updated in {target_dir}; tap 'Restart Logger' to reload.")
        return False
    emit(f"Firmware ready: {vbin_msg}")

    bossac_bin = shutil.which(BOSSAC_BIN) or (BOSSAC_BIN if os.path.isfile(BOSSAC_BIN) else None)
    if not bossac_bin:
        emit(
            "ERROR: `bossac` not found on PATH.\n"
            "Install a SAMD51/SAME51-capable bossac (1.8+/1.9.x) and retry."
        )
        if py_updated:
            emit(f"Note: Python modules remain updated in {target_dir}; tap 'Restart Logger' to reload.")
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

        if py_updated and not ok:
            emit(f"Note: Python modules remain updated in {target_dir}; tap 'Restart Logger' to reload.")

    return ok
