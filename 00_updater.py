#!/usr/bin/env python3
"""
Standalone updater and firmware flasher for YukonFeather (Raspberry Pi 3 + Adafruit Feather M4 CAN).

Run separately from feather_logger.py so it never collides with the active logger or serial port.

Workflow:
  1. Acquires a lock file so two updater runs cannot overlap.
  2. Stops feather-logger.service (if active) and checks for any running feather_logger.py process.
  3. Downloads Python modules and YukonFeather.bin from GitHub via curl into a staging directory.
  4. Validates every downloaded .py file (py_compile) and sanity-checks the .bin firmware file.
  5. Atomically replaces the live .py files (and saves the .bin) in the install directory.
  6. Opens the Feather M4 CAN port at 115200 baud, sends LOG_OFF, and triggers a 1200-baud reset.
  7. Waits for the BOSSA bootloader port to enumerate and runs bossac to flash and reset the Feather.
  8. Restarts feather-logger.service if it was running beforehand (unless --no-restart is passed).

Examples:
  python3 00_updater.py
  python3 00_updater.py --discover
  python3 00_updater.py --dir ~/Desktop/YukonFeather --yes
  python3 00_updater.py --skip-flash
  python3 00_updater.py --skip-download --no-reset
"""

from __future__ import annotations

import argparse
import array
import fcntl
import json
import os
import py_compile
import shutil
import signal
import subprocess
import sys
import tempfile
import termios
import time
from pathlib import Path

VERSION = "1.0.0"

# --- GitHub configuration ---
GITHUB_OWNER = "1R0B6"
GITHUB_REPO = "YukonFeather"
GITHUB_BRANCH = "main"
GITHUB_RAW_BASE = f"https://raw.githubusercontent.com/{GITHUB_OWNER}/{GITHUB_REPO}/{GITHUB_BRANCH}"
GITHUB_API_URL = (
    f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/contents?ref={GITHUB_BRANCH}"
)

# Confirmed core YukonFeather Python modules.
# Add any extra tab modules here, or pass --discover to query GitHub's root .py list directly.
PYTHON_FILES = [
    "config.py",
    "feather_logger.py",
    "fw_updater.py",
    "hardware_io.py",
    "hud_gui.py",
    "hud_tabs.py",
    "hud_widgets.py",
    "logger_controller.py",
    "telemetry_state.py",
    "utils.py",
]

DEFAULT_FIRMWARE_FILE = "YukonFeather.bin"
SELF_FILENAMES = {"00_updater.py"}

# --- Service / process collision guard ---
SERVICE_NAME = "feather-logger.service"
LOGGER_SCRIPT_NAME = "feather_logger.py"
LOCK_FILE = "/tmp/yukon_updater.lock"

# --- Adafruit Feather M4 CAN / bossac configuration ---
FEATHER_VID = "239a"
SERIAL_BAUD = 115200
DEFAULT_BOSSAC_PATH = "/usr/bin/bossac"
BOSSAC_OFFSET = "0x4000"
BOOTLOADER_WAIT_SEC = 12.0
SETTLE_DELAY_SEC = 0.6

# Optional pyserial support (falls back cleanly to Linux termios if unavailable).
try:
    import serial  # type: ignore
except ImportError:
    serial = None


def log(msg: str) -> None:
    print(f"[updater] {msg}", flush=True)


def run_cmd(
    cmd: list[str],
    check: bool = False,
    capture: bool = True,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        check=check,
        text=True,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
    )


def with_sudo(cmd: list[str]) -> list[str]:
    if os.geteuid() == 0:
        return cmd
    return ["sudo", *cmd]


def resolve_install_dir(explicit_dir: str | None) -> Path:
    """Pick the YukonFeather install directory on the Raspberry Pi."""
    if explicit_dir:
        return Path(explicit_dir).expanduser().resolve()

    home_desktop = Path.home() / "Desktop"
    candidates = [
        home_desktop,
        home_desktop / "YukonFeather",
        Path(__file__).resolve().parent,
    ]
    for candidate in candidates:
        if (candidate / LOGGER_SCRIPT_NAME).is_file():
            return candidate
    return home_desktop


def resolve_bossac_path(explicit_bossac: str | None) -> str | None:
    if explicit_bossac:
        return explicit_bossac if Path(explicit_bossac).is_file() else None
    if Path(DEFAULT_BOSSAC_PATH).is_file():
        return DEFAULT_BOSSAC_PATH
    return shutil.which("bossac")


def acquire_lock(lock_path: str = LOCK_FILE):
    """Prevent two instances of 00_updater.py from running simultaneously."""
    fh = open(lock_path, "w", encoding="utf-8")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        raise RuntimeError(f"Another updater instance is already running ({lock_path}).")
    fh.write(f"{os.getpid()}\n")
    fh.flush()
    return fh


def is_service_active(service_name: str = SERVICE_NAME) -> bool:
    if shutil.which("systemctl") is None:
        return False
    res = run_cmd(["systemctl", "is-active", "--quiet", service_name], capture=True)
    return res.returncode == 0


def stop_service(service_name: str = SERVICE_NAME) -> None:
    log(f"Stopping {service_name}...")
    res = run_cmd(with_sudo(["systemctl", "stop", service_name]), capture=True)
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip()
        raise RuntimeError(f"Failed to stop {service_name}: {detail}")


def start_service(service_name: str = SERVICE_NAME) -> None:
    log(f"Starting {service_name}...")
    res = run_cmd(with_sudo(["systemctl", "start", service_name]), capture=True)
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip()
        log(f"WARNING: Could not restart {service_name}: {detail}")
    else:
        log(f"{service_name} is running.")


def find_logger_pids(script_name: str = LOGGER_SCRIPT_NAME) -> list[tuple[int, str]]:
    """Return list of (pid, cmdline) for running feather_logger.py processes."""
    if shutil.which("pgrep") is None:
        return []
    # Bracket trick stops pgrep from matching itself.
    pattern = f"[{script_name[0]}]{script_name[1:]}"
    res = run_cmd(["pgrep", "-fa", pattern], capture=True)
    if res.returncode != 0 or not res.stdout.strip():
        return []
    matches: list[tuple[int, str]] = []
    my_pid = os.getpid()
    for line in res.stdout.strip().splitlines():
        parts = line.split(maxsplit=1)
        try:
            pid = int(parts[0])
        except ValueError:
            continue
        if pid == my_pid:
            continue
        cmdline = parts[1] if len(parts) > 1 else ""
        matches.append((pid, cmdline))
    return matches


def wait_for_logger_exit(timeout_sec: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if not find_logger_pids():
            return True
        time.sleep(0.25)
    return not find_logger_pids()


def ensure_logger_stopped(assume_yes: bool, allow_kill: bool, skip_service: bool) -> bool:
    """Stop systemd service if active and ensure no stray feather_logger.py holds the port."""
    service_was_active = False
    if not skip_service and is_service_active():
        service_was_active = True
        stop_service()
        wait_for_logger_exit(5.0)

    running = find_logger_pids()
    if running:
        desc = "\n".join(f"  PID {pid}: {cmd}" for pid, cmd in running)
        log(f"Detected running {LOGGER_SCRIPT_NAME} process(es):\n{desc}")
        should_kill = allow_kill or assume_yes
        if not should_kill:
            reply = input("Send SIGTERM to stop it before updating? [y/N]: ").strip().lower()
            should_kill = reply in {"y", "yes"}
        if not should_kill:
            raise RuntimeError(f"Aborted: {LOGGER_SCRIPT_NAME} is still running.")
        for pid, _ in running:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        if not wait_for_logger_exit(5.0):
            raise RuntimeError(f"{LOGGER_SCRIPT_NAME} did not exit within 5s after SIGTERM.")
        log(f"Stopped running {LOGGER_SCRIPT_NAME} process(es).")

    return service_was_active


def check_curl() -> None:
    if shutil.which("curl") is None:
        raise RuntimeError("curl is not installed. Install it with: sudo apt install -y curl")


def curl_download(url: str, dest: Path) -> None:
    cmd = ["curl", "-fsSL", "-o", str(dest), url]
    res = run_cmd(cmd, capture=True)
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip()
        raise RuntimeError(f"curl failed for {url}: {detail}")


def discover_github_files(fw_filename: str) -> tuple[list[str], str]:
    """Query GitHub API for root-level .py files and confirm/locate the firmware .bin file."""
    check_curl()
    log(f"Querying {GITHUB_API_URL} ...")
    res = run_cmd(
        ["curl", "-fsSL", "-H", "Accept: application/vnd.github+json", GITHUB_API_URL],
        capture=True,
    )
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip()
        raise RuntimeError(f"GitHub API lookup failed: {detail}")

    items = json.loads(res.stdout)
    if not isinstance(items, list):
        raise RuntimeError("Unexpected GitHub API response format.")

    self_names = SELF_FILENAMES | {Path(__file__).name}
    py_files = sorted(
        item["name"]
        for item in items
        if item.get("type") == "file"
        and str(item.get("name", "")).endswith(".py")
        and item["name"] not in self_names
    )
    bin_files = sorted(
        item["name"]
        for item in items
        if item.get("type") == "file" and str(item.get("name", "")).endswith(".bin")
    )
    hex_files = sorted(
        item["name"]
        for item in items
        if item.get("type") == "file" and str(item.get("name", "")).endswith(".hex")
    )

    resolved_fw = fw_filename
    if fw_filename not in bin_files:
        if len(bin_files) == 1:
            resolved_fw = bin_files[0]
            log(f"Using firmware file found in repo: {resolved_fw}")
        elif not bin_files and hex_files:
            raise RuntimeError(
                f"Found {hex_files} in repo, but bossac requires a raw .bin file (not .hex)."
            )
    return py_files, resolved_fw


def validate_python_file(path: Path) -> None:
    if not path.is_file() or path.stat().st_size == 0:
        raise RuntimeError(f"Downloaded file is empty or missing: {path.name}")
    py_compile.compile(str(path), doraise=True)


def validate_firmware_file(path: Path) -> None:
    if not path.is_file():
        raise RuntimeError(f"Firmware file not found: {path}")
    size = path.stat().st_size
    if size < 1024:
        raise RuntimeError(f"Firmware file looks too small ({size} bytes): {path}")
    head = path.read_bytes()[:64].lstrip()
    if head.startswith(b":"):
        raise RuntimeError(
            f"{path.name} appears to be an Intel HEX file (starts with ':'). "
            "bossac requires a raw binary (.bin) file."
        )
    if head.lower().startswith((b"<!doctype", b"<html")):
        raise RuntimeError(
            f"{path.name} appears to be an HTML page instead of firmware binary."
        )


def download_and_stage(
    install_dir: Path,
    py_files: list[str],
    fw_filename: str,
    download_fw: bool,
    used_discover: bool,
) -> tuple[list[Path], Path | None]:
    """Download all files to a temp directory inside install_dir and validate before replacing."""
    check_curl()
    install_dir.mkdir(parents=True, exist_ok=True)
    self_names = SELF_FILENAMES | {Path(__file__).name}
    targets = [f for f in py_files if f not in self_names]

    staging = Path(tempfile.mkdtemp(prefix=".yukon_update_", dir=str(install_dir)))
    staged_py: list[Path] = []
    staged_fw: Path | None = None

    try:
        log(f"Downloading {len(targets)} Python file(s) from {GITHUB_RAW_BASE} ...")
        for name in targets:
            url = f"{GITHUB_RAW_BASE}/{name}"
            dest = staging / name
            log(f"  curl {name}")
            try:
                curl_download(url, dest)
            except RuntimeError as exc:
                hint = "" if used_discover else " (Tip: re-run with --discover to sync exact repo filenames.)"
                raise RuntimeError(f"{exc}{hint}") from exc
            validate_python_file(dest)
            staged_py.append(dest)

        if download_fw:
            fw_url = f"{GITHUB_RAW_BASE}/{fw_filename}"
            fw_dest = staging / fw_filename
            log(f"  curl {fw_filename}")
            curl_download(fw_url, fw_dest)
            validate_firmware_file(fw_dest)
            staged_fw = fw_dest

        # Atomic replacement inside the same filesystem (install_dir).
        installed_py: list[Path] = []
        for src in staged_py:
            final = install_dir / src.name
            os.replace(src, final)
            installed_py.append(final)
        log(f"Installed {len(installed_py)} validated Python file(s) into {install_dir}")

        installed_fw: Path | None = None
        if staged_fw is not None:
            installed_fw = install_dir / staged_fw.name
            os.replace(staged_fw, installed_fw)
            log(f"Saved firmware binary: {installed_fw} ({installed_fw.stat().st_size} bytes)")

        return installed_py, installed_fw
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _read_usb_ids(tty_name: str) -> tuple[str, str]:
    """Walk up sysfs from /sys/class/tty/<tty_name>/device to read USB idVendor and idProduct."""
    dev_path = Path(f"/sys/class/tty/{tty_name}/device")
    if not dev_path.exists():
        return "", ""
    cur = dev_path.resolve()
    for _ in range(4):
        vid_file = cur / "idVendor"
        pid_file = cur / "idProduct"
        if vid_file.is_file():
            vid = vid_file.read_text(encoding="utf-8").strip().lower()
            pid = pid_file.read_text(encoding="utf-8").strip().lower() if pid_file.is_file() else ""
            return vid, pid
        if cur.parent == cur:
            break
        cur = cur.parent
    return "", ""


def find_feather_ports(vid_hex: str = FEATHER_VID) -> list[tuple[str, str]]:
    """Return list of (dev_path, pid_hex) for connected Adafruit USB serial devices (VID 0x239A)."""
    target_vid = vid_hex.lower().removeprefix("0x")
    found: list[tuple[str, str]] = []
    tty_root = Path("/sys/class/tty")
    if not tty_root.is_dir():
        return found
    for entry in sorted(tty_root.glob("ttyACM*")):
        vid, pid = _read_usb_ids(entry.name)
        if vid == target_vid:
            found.append((f"/dev/{entry.name}", pid))
    return found


def _termios_set_baud(fd: int, baud_const: int) -> None:
    attrs = termios.tcgetattr(fd)
    attrs[0] = 0  # iflag: raw
    attrs[1] = 0  # oflag: raw
    attrs[2] = (attrs[2] & ~termios.CBAUD) | baud_const | termios.CS8 | termios.CREAD | termios.CLOCAL
    attrs[3] = 0  # lflag: raw
    attrs[4] = baud_const  # ispeed
    attrs[5] = baud_const  # ospeed
    termios.tcsetattr(fd, termios.TCSANOW, attrs)


def _termios_set_dtr(fd: int, assert_high: bool) -> None:
    modem_bits = array.array("i", [termios.TIOCM_DTR])
    req = termios.TIOCMBIS if assert_high else termios.TIOCMBIC
    fcntl.ioctl(fd, req, modem_bits)


def send_log_off(port: str) -> None:
    """Open serial at 115200 baud and send LOG_OFF before entering bootloader."""
    log(f"Sending LOG_OFF to {port} at {SERIAL_BAUD} baud...")
    try:
        if serial is not None:
            with serial.Serial(port, SERIAL_BAUD, timeout=0.5, write_timeout=2.0) as ser:
                ser.write(b"LOG_OFF\n")
                ser.flush()
                time.sleep(0.3)
        else:
            fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
            try:
                _termios_set_baud(fd, termios.B115200)
                os.write(fd, b"LOG_OFF\n")
                time.sleep(0.3)
            finally:
                os.close(fd)
    except OSError as exc:
        log(f"WARNING: Could not send LOG_OFF on {port}: {exc}")


def trigger_1200_baud_reset(port: str) -> None:
    """Perform the SAMD51 1200-baud touch to reboot the Feather M4 CAN into BOSSA bootloader mode."""
    log(f"Triggering 1200-baud bootloader reset on {port}...")
    try:
        if serial is not None:
            with serial.Serial(port, 1200, timeout=0.5) as ser:
                ser.dtr = True
                time.sleep(0.05)
                ser.dtr = False
                time.sleep(0.1)
        else:
            fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
            try:
                _termios_set_baud(fd, termios.B1200)
                _termios_set_dtr(fd, True)
                time.sleep(0.05)
                _termios_set_dtr(fd, False)
                time.sleep(0.1)
            finally:
                os.close(fd)
    except OSError as exc:
        # On fast USB disconnect the device may drop the connection right as DTR clears.
        log(f"Note during 1200-baud reset (often normal if board reset immediately): {exc}")


def wait_for_bootloader_port(
    pre_ports: set[tuple[str, str]],
    timeout_sec: float = BOOTLOADER_WAIT_SEC,
) -> str:
    """Wait for the Feather M4 CAN to disconnect and re-enumerate in bootloader mode."""
    log("Waiting for Feather bootloader port to enumerate...")
    start = time.monotonic()
    deadline = start + timeout_sec
    saw_change = False

    while time.monotonic() < deadline:
        current = find_feather_ports()
        current_set = set(current)
        if not current:
            saw_change = True
        elif current_set != pre_ports:
            saw_change = True
            new_entries = [p for p in current if p not in pre_ports]
            chosen = new_entries[0][0] if new_entries else current[0][0]
            time.sleep(SETTLE_DELAY_SEC)
            if Path(chosen).exists():
                return chosen
        elif saw_change and current:
            chosen = current[0][0]
            time.sleep(SETTLE_DELAY_SEC)
            if Path(chosen).exists():
                return chosen
        elif (time.monotonic() - start) >= 4.0 and current:
            return current[0][0]
        time.sleep(0.2)

    raise RuntimeError(
        "Timed out waiting for Feather bootloader port (VID 0x239A). "
        "Double-tap the Feather reset button and re-run with: --skip-download --no-reset"
    )


def build_bossac_cmd(bossac_bin: str, port_path: str, fw_path: Path) -> list[str]:
    """Build bossac command using port basename (e.g. ttyACM0) for broad Linux bossac compatibility."""
    port_name = Path(port_path).name
    return [
        bossac_bin,
        "-i",
        "-d",
        f"--port={port_name}",
        "-U",
        "-e",
        "-w",
        "-v",
        f"--offset={BOSSAC_OFFSET}",
        str(fw_path),
        "-R",
    ]


def flash_firmware(
    fw_path: Path,
    bossac_bin: str,
    explicit_port: str | None,
    no_reset: bool,
) -> None:
    """Send LOG_OFF, reset Feather into bootloader (unless --no-reset), and run bossac."""
    validate_firmware_file(fw_path)

    if explicit_port:
        if not Path(explicit_port).exists():
            raise RuntimeError(f"Specified port does not exist: {explicit_port}")
        app_port = explicit_port
        pre_ports = set(find_feather_ports())
    else:
        ports = find_feather_ports()
        if not ports:
            raise RuntimeError(
                "No Adafruit Feather M4 CAN detected (VID 0x239A). Check USB cable and connection."
            )
        if len(ports) > 1:
            listing = ", ".join(f"{p} (PID {pid})" for p, pid in ports)
            raise RuntimeError(
                f"Multiple VID 0x239A devices found ({listing}). Specify one with --port /dev/ttyACM0."
            )
        app_port = ports[0][0]
        pre_ports = set(ports)
        log(f"Detected Feather on {app_port} (PID 0x{ports[0][1] or '????'})")

    if no_reset:
        boot_port = app_port
        log(f"Skipping LOG_OFF and 1200-baud reset (--no-reset); flashing {boot_port} directly.")
    else:
        send_log_off(app_port)
        trigger_1200_baud_reset(app_port)
        boot_port = wait_for_bootloader_port(pre_ports)
        log(f"Bootloader port ready: {boot_port}")

    cmd = build_bossac_cmd(bossac_bin, boot_port, fw_path)
    log(f"Running: {' '.join(cmd)}")
    try:
        res = run_cmd(cmd, capture=False)
    except KeyboardInterrupt:
        log(
            "WARNING: Flash interrupted! Do not leave the Feather partially written; "
            "double-tap reset and re-run --skip-download --no-reset."
        )
        raise

    if res.returncode != 0:
        raise RuntimeError(
            f"bossac exited with code {res.returncode}. "
            "If the board was not in bootloader mode, double-tap reset and re-run with --skip-download --no-reset."
        )

    log("bossac flash + verify succeeded! Waiting briefly for Feather to reboot into app mode...")
    time.sleep(2.0)
    post_ports = find_feather_ports()
    if post_ports:
        log(f"Feather re-enumerated on {post_ports[0][0]}.")
    else:
        log("Note: Feather has not re-enumerated yet; check USB if it does not reappear shortly.")


def find_local_firmware(install_dir: Path, fw_filename: str) -> Path:
    candidates = [
        install_dir / fw_filename,
        Path.home() / "Desktop" / fw_filename,
    ]
    for path in candidates:
        if path.is_file():
            return path
    raise RuntimeError(
        f"Local firmware file {fw_filename} not found in {install_dir} or {Path.home() / 'Desktop'}."
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Standalone GitHub updater and bossac flasher for YukonFeather."
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    parser.add_argument(
        "--dir",
        dest="install_dir",
        default=None,
        help="Target folder for YukonFeather Python files and .bin (auto-detects ~/Desktop or ~/Desktop/YukonFeather).",
    )
    parser.add_argument(
        "--fw",
        dest="fw_filename",
        default=DEFAULT_FIRMWARE_FILE,
        help=f"Firmware binary filename in GitHub repo (default: {DEFAULT_FIRMWARE_FILE}).",
    )
    parser.add_argument(
        "--port",
        dest="port",
        default=None,
        help="Explicit serial port (e.g. /dev/ttyACM0). Default auto-detects VID 0x239A.",
    )
    parser.add_argument(
        "--bossac",
        dest="bossac",
        default=None,
        help=f"Path to bossac executable (default: {DEFAULT_BOSSAC_PATH}).",
    )
    parser.add_argument(
        "--discover",
        action="store_true",
        help="Fetch the exact list of root-level .py files from GitHub API instead of the hardcoded list.",
    )
    parser.add_argument(
        "--skip-download",
        action="store_true",
        help="Skip GitHub downloads and flash the existing local .bin file only.",
    )
    parser.add_argument(
        "--skip-flash",
        action="store_true",
        help="Download and install updated files only; do not flash the Feather.",
    )
    parser.add_argument(
        "--no-reset",
        action="store_true",
        help="Skip LOG_OFF and 1200-baud reset (use if you already double-tapped Feather reset).",
    )
    parser.add_argument(
        "--no-service",
        action="store_true",
        help=f"Do not stop/restart {SERVICE_NAME}.",
    )
    parser.add_argument(
        "--no-restart",
        action="store_true",
        help=f"Stop {SERVICE_NAME} if active, but leave it stopped when finished.",
    )
    parser.add_argument(
        "--kill",
        action="store_true",
        help=f"Send SIGTERM to any stray manual {LOGGER_SCRIPT_NAME} process without prompting.",
    )
    parser.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Run non-interactively without confirmation prompts.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()

    if args.skip_download and args.skip_flash:
        log("Nothing to do: both --skip-download and --skip-flash were specified.")
        return 0

    install_dir = resolve_install_dir(args.install_dir)
    bossac_bin: str | None = None
    if not args.skip_flash:
        bossac_bin = resolve_bossac_path(args.bossac)
        if not bossac_bin:
            log(f"ERROR: bossac not found (checked {DEFAULT_BOSSAC_PATH} and PATH).")
            return 1

    log(f"YukonFeather standalone updater v{VERSION}")
    log(f"Install dir : {install_dir}")
    log(f"Repo        : {GITHUB_RAW_BASE}")
    log(f"Firmware    : {args.fw_filename}")
    if bossac_bin:
        log(f"bossac      : {bossac_bin}")

    if not args.yes:
        reply = input("Proceed? [y/N]: ").strip().lower()
        if reply not in {"y", "yes"}:
            log("Cancelled.")
            return 0

    lock_fh = None
    service_was_active = False
    try:
        lock_fh = acquire_lock()

        service_was_active = ensure_logger_stopped(
            assume_yes=args.yes,
            allow_kill=args.kill,
            skip_service=args.no_service,
        )

        fw_path: Path | None = None
        if not args.skip_download:
            if args.discover:
                py_files, fw_filename = discover_github_files(args.fw_filename)
            else:
                py_files = list(PYTHON_FILES)
                fw_filename = args.fw_filename
            _, fw_path = download_and_stage(
                install_dir=install_dir,
                py_files=py_files,
                fw_filename=fw_filename,
                download_fw=not args.skip_flash,
                used_discover=args.discover,
            )
        elif not args.skip_flash:
            fw_path = find_local_firmware(install_dir, args.fw_filename)
            log(f"Using local firmware: {fw_path}")

        if not args.skip_flash:
            assert fw_path is not None and bossac_bin is not None
            flash_firmware(
                fw_path=fw_path,
                bossac_bin=bossac_bin,
                explicit_port=args.port,
                no_reset=args.no_reset,
            )

        log("Update complete.")
        return 0
    except KeyboardInterrupt:
        log("Interrupted by user.")
        return 130
    except Exception as exc:
        log(f"ERROR: {exc}")
        return 1
    finally:
        if service_was_active and not args.no_restart:
            start_service()
        if lock_fh is not None:
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
                lock_fh.close()
            except OSError:
                pass


if __name__ == "__main__":
    sys.exit(main())
