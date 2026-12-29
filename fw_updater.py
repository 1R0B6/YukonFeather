"""YukonFeather firmware and Python OTA updater.

Simple curl + bossac flow matching manual terminal execution:
  1. Download Python modules and firmware file from GitHub to Desktop via curl
  2. Validate downloaded Python syntax and firmware binary
  3. Invoke disconnect callback (sends LOG_OFF and releases serial port)
  4. Flash Adafruit Feather M4 CAN via 1200-baud bootloader reset + bossac
  5. Back up & replace Python files, then invoke reconnect callback (LOG_ON)

Can be imported by feather_logger.py or run directly from a terminal:
  python3 fw_updater.py --dry-run
  python3 fw_updater.py --download-only
  python3 fw_updater.py --flash-only --fw-file ~/Desktop/YukonFeather_update/YukonFeather.bin
"""

from __future__ import annotations

import argparse
import ast
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

import config

FILE_VERSION = "0.1.2"

try:
    import serial
    from serial.tools import list_ports
except ImportError:
    serial = None
    list_ports = None

LogCallback = Callable[[str], None]
StatusCallback = Callable[[str], None]
HookCallback = Callable[[], None]


def _emit(msg: str, log_cb: Optional[LogCallback]) -> None:
    if log_cb:
        log_cb(msg)
    else:
        print(msg, flush=True)


def _status(msg: str, status_cb: Optional[StatusCallback]) -> None:
    if status_cb:
        status_cb(msg)


def _run_cmd(
    cmd: list[str],
    log_cb: Optional[LogCallback],
    timeout: int = 120,
    dry_run: bool = False,
) -> subprocess.CompletedProcess:
    _emit("$ " + " ".join(cmd), log_cb)
    if dry_run:
        return subprocess.CompletedProcess(cmd, 0, stdout="(dry-run)", stderr="")
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if proc.stdout:
        for line in proc.stdout.strip().splitlines():
            _emit(f"  {line}", log_cb)
    if proc.stderr:
        for line in proc.stderr.strip().splitlines():
            _emit(f"  {line}", log_cb)
    return proc


def detect_feather_port(preferred_port: Optional[str] = None) -> Optional[str]:
    """Return the Feather M4 CAN serial device path, or None if not found."""
    if preferred_port:
        return preferred_port
    if list_ports is None:
        for candidate in ("/dev/ttyACM0", "/dev/ttyACM1"):
            if Path(candidate).exists():
                return candidate
        return None
    ports = list(list_ports.comports())
    for p in ports:
        if p.vid == config.ADAFRUIT_USB_VID:
            return p.device
    for p in ports:
        desc = f"{p.description or ''} {p.manufacturer or ''}".lower()
        if "feather" in desc or "adafruit" in desc or "same51" in desc:
            return p.device
    for p in ports:
        if p.device.startswith("/dev/ttyACM"):
            return p.device
    return None


def download_file_curl(
    url: str,
    dest: Path,
    log_cb: Optional[LogCallback] = None,
    dry_run: bool = False,
) -> bool:
    """Download a single URL to dest using curl."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "curl",
        "-fsSL",
        "--max-time",
        str(config.CURL_TIMEOUT_SEC),
        "-o",
        str(dest),
        url,
    ]
    res = _run_cmd(cmd, log_cb, timeout=config.CURL_TIMEOUT_SEC + 10, dry_run=dry_run)
    if res.returncode != 0:
        _emit(f"[ERROR] curl failed ({res.returncode}) for {url}", log_cb)
        return False
    return True


def validate_python_file(path: Path, log_cb: Optional[LogCallback] = None) -> bool:
    """Verify downloaded Python file is non-empty and parses cleanly."""
    if not path.is_file() or path.stat().st_size == 0:
        _emit(f"[ERROR] Missing or empty file: {path}", log_cb)
        return False
    try:
        src = path.read_text(encoding="utf-8")
        if src.lstrip().startswith(("<!DOCTYPE", "<html", "404: Not Found")):
            _emit(f"[ERROR] Downloaded HTML/404 instead of Python: {path.name}", log_cb)
            return False
        ast.parse(src, filename=str(path))
    except (UnicodeDecodeError, SyntaxError) as exc:
        _emit(f"[ERROR] Syntax check failed for {path.name}: {exc}", log_cb)
        return False
    return True


def validate_firmware_bin(path: Path, log_cb: Optional[LogCallback] = None) -> bool:
    """Basic sanity check that a .bin firmware file is binary and non-trivial."""
    if not path.is_file():
        _emit(f"[ERROR] Firmware binary missing: {path}", log_cb)
        return False
    size = path.stat().st_size
    if size < 1024:
        _emit(f"[ERROR] Firmware binary suspiciously small ({size} bytes): {path}", log_cb)
        return False
    head = path.read_bytes()[:64].lstrip()
    if head.startswith((b"<!DOC", b"<html", b"404:")):
        _emit(f"[ERROR] Firmware download appears to be HTML/404 text: {path}", log_cb)
        return False
    if head.startswith(b":") and path.suffix.lower() == ".bin":
        _emit(
            f"[ERROR] {path.name} looks like Intel HEX text, not raw binary. "
            "bossac requires a raw .bin file.",
            log_cb,
        )
        return False
    _emit(f"[OK] Firmware binary validated: {path.name} ({size} bytes)", log_cb)
    return True


def convert_hex_to_bin(
    hex_path: Path,
    bin_path: Path,
    log_cb: Optional[LogCallback] = None,
    dry_run: bool = False,
) -> bool:
    """Convert Intel HEX (.hex) to raw binary (.bin) if objcopy is installed."""
    objcopy = shutil.which("arm-none-eabi-objcopy") or shutil.which("objcopy")
    if not objcopy:
        _emit(
            "[ERROR] Repo provided .hex only, and arm-none-eabi-objcopy / objcopy "
            "is not installed. Upload YukonFeather.bin to GitHub or install binutils-arm-none-eabi.",
            log_cb,
        )
        return False
    cmd = [objcopy, "-I", "ihex", "-O", "binary", str(hex_path), str(bin_path)]
    res = _run_cmd(cmd, log_cb, timeout=30, dry_run=dry_run)
    return res.returncode == 0


def touch_1200_baud(
    port: str,
    log_cb: Optional[LogCallback] = None,
    dry_run: bool = False,
) -> None:
    """Trigger Adafruit SAMD/SAME51 UF2/BOSSA bootloader with a 1200-baud open/close."""
    _emit(f"[INFO] Triggering 1200-baud bootloader reset on {port}", log_cb)
    if dry_run:
        return
    if serial is None:
        raise RuntimeError("pyserial is required for 1200-baud bootloader reset.")
    try:
        with serial.Serial(port, baudrate=1200, timeout=0.5) as ser:
            ser.dtr = False
            time.sleep(0.1)
    except Exception as exc:
        # Port drop during bootloader jump is normal on USB CDC
        _emit(f"[INFO] 1200-baud touch returned (often expected on reset): {exc}", log_cb)
    time.sleep(config.BOSSAC_BOOTLOADER_WAIT_SEC)


def flash_feather_bossac(
    bin_path: Path,
    port: Optional[str] = None,
    log_cb: Optional[LogCallback] = None,
    dry_run: bool = False,
) -> tuple[bool, str]:
    """Flash a raw .bin file to the Feather M4 CAN at the 16 KB bootloader offset."""
    if not dry_run and shutil.which(config.BOSSAC_BIN) is None:
        return False, f"'{config.BOSSAC_BIN}' not found in PATH."

    current_port = detect_feather_port(port)
    if not current_port and not dry_run:
        return False, "No Feather M4 CAN serial port detected (/dev/ttyACM*)."

    if current_port:
        touch_1200_baud(current_port, log_cb=log_cb, dry_run=dry_run)

    bl_port = detect_feather_port(None) or current_port or "/dev/ttyACM0"
    port_name = Path(bl_port).name  # bossac expects ttyACM0 rather than /dev/ttyACM0

    cmd = [
        config.BOSSAC_BIN,
        "-i",
        "-d",
        f"--port={port_name}",
        "-U",
        "-e",
        "-w",
        "-v",
        f"--offset={config.BOSSAC_OFFSET}",
        str(bin_path),
        "-R",
    ]
    res = _run_cmd(cmd, log_cb, timeout=120, dry_run=dry_run)
    if res.returncode != 0:
        return False, f"bossac exited with code {res.returncode}."
    if not dry_run:
        time.sleep(config.BOSSAC_REBOOT_WAIT_SEC)
    return True, "Firmware flashed and board reset."


def backup_and_install_py_files(
    stage_dir: Path,
    py_files: list[str],
    log_cb: Optional[LogCallback] = None,
    dry_run: bool = False,
) -> Path:
    """Back up current Python files and replace them with validated staged copies."""
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_dir = config.DESKTOP_DIR / f"{config.BACKUP_DIR_PREFIX}{stamp}"
    _emit(f"[INFO] Backing up current files to {backup_dir}", log_cb)
    if not dry_run:
        backup_dir.mkdir(parents=True, exist_ok=True)
    for name in py_files:
        src = stage_dir / name
        dst = config.APP_DIR / name
        if dst.is_file() and not dry_run:
            shutil.copy2(dst, backup_dir / name)
        _emit(f"[INFO] Installing {name} -> {dst}", log_cb)
        if not dry_run:
            shutil.copy2(src, dst)
    return backup_dir


def download_all(
    stage_dir: Path,
    py_files: list[str],
    log_cb: Optional[LogCallback] = None,
    dry_run: bool = False,
) -> tuple[bool, Optional[Path], str]:
    """Download all configured Python files and firmware file into stage_dir."""
    if not dry_run:
        stage_dir.mkdir(parents=True, exist_ok=True)

    failed = []
    for name in py_files:
        url = f"{config.GITHUB_RAW_BASE}/{name}"
        dest = stage_dir / name
        if not download_file_curl(url, dest, log_cb=log_cb, dry_run=dry_run):
            failed.append(name)
        elif not dry_run and not validate_python_file(dest, log_cb=log_cb):
            failed.append(name)

    if failed:
        return False, None, f"Failed/invalid Python downloads: {', '.join(failed)}"

    # Try raw .bin first (required by bossac); fall back to .hex + objcopy conversion
    bin_dest = stage_dir / config.FIRMWARE_BIN_FILE
    bin_url = f"{config.GITHUB_RAW_BASE}/{config.FIRMWARE_BIN_FILE}"
    if download_file_curl(bin_url, bin_dest, log_cb=log_cb, dry_run=dry_run):
        if dry_run or validate_firmware_bin(bin_dest, log_cb=log_cb):
            return True, bin_dest, "All files downloaded and validated."

    hex_dest = stage_dir / config.FIRMWARE_HEX_FILE
    hex_url = f"{config.GITHUB_RAW_BASE}/{config.FIRMWARE_HEX_FILE}"
    _emit(f"[INFO] Falling back to {config.FIRMWARE_HEX_FILE} and objcopy conversion...", log_cb)
    if download_file_curl(hex_url, hex_dest, log_cb=log_cb, dry_run=dry_run):
        if convert_hex_to_bin(hex_dest, bin_dest, log_cb=log_cb, dry_run=dry_run):
            if dry_run or validate_firmware_bin(bin_dest, log_cb=log_cb):
                return True, bin_dest, "Downloaded .hex, converted to .bin, and validated."

    return (
        False,
        None,
        f"Could not obtain valid firmware ({config.FIRMWARE_BIN_FILE} or {config.FIRMWARE_HEX_FILE}).",
    )


def run_update(
    disconnect_cb: Optional[HookCallback] = None,
    reconnect_cb: Optional[HookCallback] = None,
    log_cb: Optional[LogCallback] = None,
    status_cb: Optional[StatusCallback] = None,
    port: Optional[str] = None,
    stage_dir: Path = config.UPDATE_STAGE_DIR,
    fw_file_override: Optional[Path] = None,
    download_only: bool = False,
    flash_only: bool = False,
    skip_py_copy: bool = False,
    dry_run: bool = False,
) -> tuple[bool, str]:
    """Execute the end-to-end YukonFeather update sequence."""
    py_files = config.get_update_python_files()
    _emit(f"=== YukonFeather Updater v{FILE_VERSION} ===", log_cb)
    _emit(f"Stage folder: {stage_dir}", log_cb)

    fw_bin: Optional[Path] = fw_file_override

    if not flash_only:
        _status("Step 1/5: Downloading files from GitHub...", status_cb)
        ok, downloaded_bin, msg = download_all(
            stage_dir, py_files, log_cb=log_cb, dry_run=dry_run
        )
        if not ok:
            _status("Update failed during download.", status_cb)
            return False, msg
        fw_bin = downloaded_bin
        if download_only:
            _status("Download and validation complete.", status_cb)
            return True, msg
    else:
        if fw_bin is None:
            fw_bin = stage_dir / config.FIRMWARE_BIN_FILE
        if not dry_run and not validate_firmware_bin(fw_bin, log_cb=log_cb):
            return False, f"Invalid firmware file: {fw_bin}"

    assert fw_bin is not None
    disconnected = False
    try:
        _status("Step 2/5: Pausing logger and disconnecting serial...", status_cb)
        if disconnect_cb:
            disconnect_cb()
            disconnected = True
        if not dry_run:
            time.sleep(0.5)

        _status("Step 3/5: Flashing Feather M4 CAN via bossac...", status_cb)
        ok, flash_msg = flash_feather_bossac(
            fw_bin, port=port, log_cb=log_cb, dry_run=dry_run
        )
        if not ok:
            _status("Firmware flash failed.", status_cb)
            return False, flash_msg

        if not flash_only and not skip_py_copy:
            _status("Step 4/5: Installing validated Python modules...", status_cb)
            backup_and_install_py_files(
                stage_dir, py_files, log_cb=log_cb, dry_run=dry_run
            )
        else:
            _status("Step 4/5: Skipping Python file install.", status_cb)

        return (
            True,
            "Update complete. Restart feather_logger.py if Python modules were updated.",
        )
    finally:
        if reconnect_cb and (disconnected or flash_only):
            _status("Step 5/5: Reconnecting serial and sending LOG_ON...", status_cb)
            try:
                reconnect_cb()
            except Exception as exc:
                _emit(f"[WARN] Reconnect hook error: {exc}", log_cb)


def _main() -> int:
    parser = argparse.ArgumentParser(description="YukonFeather curl + bossac updater")
    parser.add_argument("--port", default=None, help="Serial device (e.g. /dev/ttyACM0)")
    parser.add_argument("--fw-file", type=Path, default=None, help="Local .bin firmware path")
    parser.add_argument("--stage-dir", type=Path, default=config.UPDATE_STAGE_DIR)
    parser.add_argument("--download-only", action="store_true")
    parser.add_argument("--flash-only", action="store_true")
    parser.add_argument("--skip-py-copy", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    ok, msg = run_update(
        port=args.port,
        stage_dir=args.stage_dir,
        fw_file_override=args.fw_file,
        download_only=args.download_only,
        flash_only=args.flash_only,
        skip_py_copy=args.skip_py_copy,
        dry_run=args.dry_run,
    )
    print(f"\n[{'OK' if ok else 'FAIL'}] {msg}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(_main())
