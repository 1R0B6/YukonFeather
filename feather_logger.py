#!/usr/bin/env python3
"""
feather_logger.py
Main entry point for the Raspberry Pi 3 + Sleepy Pi 2 UART Telemetry Logger
& 7" (800x480) HUD for YukonFeather.ino (including Feather-forwarded SCD-30
CO2/Temp/RH over UART — no I2C bus usage on the Raspberry Pi).

Logs are saved to any writable attached USB stick if found, falling back to
~/Desktop if no USB stick is available or if a USB write error occurs.

Runs an AST-based module version compatibility check on boot against this file's
3-part base version (e.g. 0.1.1.3 -> base 0.1.1, allowing 0.1.1 and 0.1.1.x).

Keep all sibling modules in the same directory as this file:
  config.py, utils.py, hardware_io.py, telemetry_state.py,
  logger_controller.py, fw_updater.py, hud_widgets.py, hud_gui.py,
  hud_tab_decoded.py, hud_tab_sensors.py, hud_tab_logs.py

Version: V0.1.1.3
"""

from __future__ import annotations

import argparse
import atexit
import logging
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

# Ensure sibling modules resolve even if invoked from another working directory
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from config import (
    APP_NAME,
    DESKTOP_DIR,
    EXIT_CODE_NO_RESTART,
    EXPECTED_MODULES,
    STOP_PREVENT_SYSTEMD_RESTART,
)
from hardware_io import SleepyPiGPIO
from logger_controller import LoggerController
from telemetry_state import TelemetryState
from utils import (
    check_module_versions,
    crash_requested,
    handle_os_signal,
    is_os_shutdown_requested,
    is_stopping,
    log_version_report,
    restart_requested,
    stop_requested,
    ui_shutdown_requested,
    ui_stop_requested,
)

__version__ = "0.1.1.3"
VERSION_TAG = "V0.1.1.3"

log = logging.getLogger("feather_logger")


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        stream=sys.stdout,
    )


def main() -> int:
    configure_logging()

    parser = argparse.ArgumentParser(
        description=f"{APP_NAME} {VERSION_TAG} — YukonFeather UART logger (USB-first) & 7\" HUD"
    )
    parser.add_argument("--no-gui", action="store_true", help="Run headless without Tkinter dashboard")
    parser.add_argument("--windowed", action="store_true", help="Start dashboard in a window instead of fullscreen")
    parser.add_argument("--version", action="version", version=f"{APP_NAME} {VERSION_TAG}")
    parser.add_argument("--fullscreen", action="store_true", help=argparse.SUPPRESS)  # Backwards compatibility
    args = parser.parse_args()

    # Boot-time sibling module version compatibility verification
    version_report = check_module_versions(_SCRIPT_DIR, EXPECTED_MODULES, Path(__file__).name)
    log_version_report(version_report, log)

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
        "%s %s ready (base %s, check=%s). LogMode=USB-first (fallback=%s), InitialView=%s, Fullscreen=%s.",
        APP_NAME,
        VERSION_TAG,
        version_report["base_version"],
        version_report["overall_status"],
        DESKTOP_DIR,
        initial_view,
        start_fullscreen if use_gui else False,
    )

    exit_code = 0
    try:
        controller.start(initial_view=initial_view)
        if use_gui:
            from hud_gui import build_and_run_gui

            build_and_run_gui(
                controller, state, fullscreen=start_fullscreen, version_report=version_report
            )
        else:
            while not is_stopping():
                time.sleep(0.2)
    except BaseException:
        log.error("Fatal error in main():\n%s", traceback.format_exc())
        crash_requested.set()
        exit_code = 1
    finally:
        os_shutdown = is_os_shutdown_requested()
        if os_shutdown:
            stop_reason = "ui_shutdown" if ui_shutdown_requested.is_set() else "sleepy_pi_shutdown"
        elif crash_requested.is_set():
            stop_reason = "crash"
            if exit_code == 0:
                exit_code = 1
        elif restart_requested.is_set():
            stop_reason = "restart"
        elif ui_stop_requested.is_set():
            stop_reason = "ui_stop"
        else:
            stop_reason = "exit"

        controller.stop(reason=stop_reason, send_shutdown=os_shutdown)

        if os_shutdown:
            shutdown_bin = shutil.which("shutdown") or "/sbin/shutdown"
            cmd = [shutdown_bin, "-h", "now"] if os.geteuid() == 0 else ["sudo", shutdown_bin, "-h", "now"]
            log.warning("Executing safe shutdown (%s): %s", stop_reason, " ".join(cmd))
            try:
                subprocess.run(cmd, check=True)
                while not stop_requested.is_set():
                    time.sleep(0.5)
            except Exception as exc:
                log.error("Shutdown command failed: %s", exc)
                exit_code = 1
        elif restart_requested.is_set():
            exit_code = 0
            log.info("Logger exiting cleanly (code 0) for systemd auto-restart.")
        elif ui_stop_requested.is_set() and STOP_PREVENT_SYSTEMD_RESTART and not crash_requested.is_set():
            exit_code = EXIT_CODE_NO_RESTART
            log.info(
                "Logger stopped by user (exit code %d; stays stopped if RestartPreventExitStatus=%d is set).",
                exit_code,
                EXIT_CODE_NO_RESTART,
            )
        else:
            log.info("Logger exited cleanly without shutting down the Pi (exit code %d).", exit_code)

        sleepy_pi.stop(shutting_down=os_shutdown)

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
