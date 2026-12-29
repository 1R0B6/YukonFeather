#!/usr/bin/env python3
"""YukonFeather Raspberry Pi logger and full-screen 7-inch HUD.

Version: V0.1.2.1
Features:
  - Full-screen startup by default (F11 / Esc toggles fullscreen; post-map re-assert for RPi WMs)
  - Consolidated single Sensors tab via hud_widgets.SensorsTab
  - Working Stop button with explicit user-stop latch (prevents auto-reconnect)
  - Working SW Update button with confirmation pop-up and live curl/bossac dialog
  - Safe Shutdown Pi button (sends LOG_OFF + shutdown notification first)
  - GPS-timestamped CSV logging to ~/Desktop
  - Safe headless CLI mode when DISPLAY is unavailable or --headless is passed
"""

from __future__ import annotations

import argparse
import atexit
import csv
import json
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

import config
import fw_updater

FILE_VERSION = "0.1.2.1"
APP_VERSION = FILE_VERSION

try:
    import serial
except ImportError:
    serial = None

try:
    import RPi.GPIO as GPIO  # type: ignore
except ImportError:
    GPIO = None

# Optional integration with sibling repo modules if present
try:
    import hud_tab_decoded  # type: ignore
except Exception:
    hud_tab_decoded = None

KEYVAL_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=([^,\s;]+)")
GPS_STAMP_RE = re.compile(r"(\d{4})[-/](\d{2})[-/](\d{2})[ T](\d{2}):(\d{2}):(\d{2})")

CSV_COLUMNS = [
    "pc_timestamp",
    "gps_datetime",
    "event_type",
    "can_id",
    "can_data",
    "co2_ppm",
    "scd_temp_c",
    "scd_humidity",
    "ina_v",
    "ina_a",
    "ina_w",
    "ina_shunt_mv",
    "ina_temp_c",
    "ax",
    "ay",
    "az",
    "gx",
    "gy",
    "gz",
    "mx",
    "my",
    "mz",
    "gps_fix",
    "gps_sats",
    "gps_lat",
    "gps_lon",
    "gps_speed_mph",
    "gps_alt_m",
    "gps_course",
    "gps_hdop",
    "raw_line",
]

# Normalize common UART keys from YukonFeather.ino to canonical HUD/CSV keys
KEY_ALIASES = {
    "co2": "co2_ppm",
    "scd_co2": "co2_ppm",
    "temp_c": "scd_temp_c",
    "rh": "scd_humidity",
    "humidity": "scd_humidity",
    "bus_v": "ina_v",
    "voltage": "ina_v",
    "voltage_v": "ina_v",
    "current": "ina_a",
    "current_a": "ina_a",
    "power": "ina_w",
    "power_w": "ina_w",
    "shunt_mv": "ina_shunt_mv",
    "die_temp_c": "ina_temp_c",
    "accel_x": "ax",
    "accel_y": "ay",
    "accel_z": "az",
    "gyro_x": "gx",
    "gyro_y": "gy",
    "gyro_z": "gz",
    "mag_x": "mx",
    "mag_y": "my",
    "mag_z": "mz",
    "sats": "gps_sats",
    "lat": "gps_lat",
    "lon": "gps_lon",
    "speed_mph": "gps_speed_mph",
    "speed_kmh": "gps_speed_kmh",
    "alt_m": "gps_alt_m",
    "course_deg": "gps_course",
    "hdop": "gps_hdop",
    "fw": "fw_version",
    "fw_ver": "fw_version",
}


def parse_uart_line(line: str) -> dict[str, Any]:
    """Parse JSON, CAN frame, or KEY=VAL UART output into normalized fields."""
    line = line.strip()
    if not line:
        return {}
    parsed: dict[str, Any] = {}

    if line.startswith("{") and line.endswith("}"):
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                for k, v in obj.items():
                    canon = KEY_ALIASES.get(k.lower(), k.lower())
                    parsed[canon] = v
                return parsed
        except json.JSONDecodeError:
            pass

    if line.upper().startswith("CAN"):
        parts = re.split(r"[\s,]+", line)
        if len(parts) >= 2:
            parsed["event_type"] = "CAN"
            parsed["can_id"] = parts[1]
            if len(parts) > 2:
                parsed["can_data"] = " ".join(parts[2:])
            return parsed

    if line.upper().startswith(("BTN", "MARKER", "INT")):
        parsed["event_type"] = "MARKER"

    for k, v in KEYVAL_RE.findall(line):
        canon = KEY_ALIASES.get(k.lower(), k.lower())
        low = v.lower()
        if low in ("true", "1", "yes", "on") and canon.endswith(("online", "fix")):
            parsed[canon] = True
        elif low in ("false", "0", "no", "off") and canon.endswith(("online", "fix")):
            parsed[canon] = False
        else:
            try:
                parsed[canon] = float(v) if ("." in v or "e" in low) else int(v)
            except ValueError:
                parsed[canon] = v

    if "gps_datetime" not in parsed:
        m = GPS_STAMP_RE.search(line)
        if m:
            parsed["gps_datetime"] = m.group(0).replace("/", "-")

    return parsed


def sanitize_stamp_for_filename(gps_dt: str) -> Optional[str]:
    m = GPS_STAMP_RE.search(gps_dt)
    if not m:
        return None
    yyyy, mm, dd, hh, mi, ss = m.groups()
    return f"{yyyy}{mm}{dd}_{hh}{mi}{ss}"


class LoggerEngine:
    """Thread-safe serial manager, parser, and GPS-timestamped CSV logger."""

    def __init__(self, port: Optional[str] = None, baud: int = config.SERIAL_BAUD):
        self.preferred_port = port
        self.baud = baud
        self.active_port: Optional[str] = None

        self._lock = threading.Lock()
        self._ser: Any = None
        self._csv_file: Any = None
        self._csv_writer: Optional[csv.DictWriter] = None
        self.csv_path: Optional[Path] = None
        self._renamed_to_gps = False
        self.rows_written = 0

        # Explicit state latches — critical so Stop doesn't immediately reconnect
        self.user_stopped = False
        self.updating = False
        self.shutting_down = False
        self._stop_event = threading.Event()
        self._worker: Optional[threading.Thread] = None

        self.conn_state = "DISCONNECTED"
        self.latest_data: dict[str, Any] = {
            "ina_online": False,
            "scd_online": False,
            "imu_online": False,
            "mag_online": False,
            "gps_fix": False,
            "fw_version": config.FEATHER_FW_VERSION_PLACEHOLDER,
        }
        self.raw_buffer: deque[str] = deque(maxlen=config.RAW_LOG_MAX_LINES)
        self.decoded_can: dict[str, str] = {
            "VIN": "--",
            "RPM": "--",
            "Fuel Level": "--",
            "Power Mode": "--",
            "Last CAN ID": "--",
        }

    def start(self) -> None:
        self.user_stopped = False
        self.updating = False
        self._stop_event.clear()
        self._open_csv()
        if self._worker is None or not self._worker.is_alive():
            self._worker = threading.Thread(target=self._run_loop, daemon=True)
            self._worker.start()

    def stop_by_user(self) -> None:
        """Halt serial connection, send LOG_OFF, and prevent automatic reconnect."""
        self.user_stopped = True
        self._set_state("STOPPED")
        self._close_serial(send_log_off=True)
        self._close_csv()

    def pause_for_update(self) -> None:
        """Send LOG_OFF and release serial port for bossac flashing."""
        self.updating = True
        self._set_state("FLASHING")
        self._close_serial(send_log_off=True)

    def resume_after_update(self) -> None:
        """Clear update latch and reconnect (unless user explicitly stopped)."""
        self.updating = False
        if not self.user_stopped and not self.shutting_down:
            self._set_state("RECONNECTING")

    def shutdown_all(self, notify_feather: bool = True) -> None:
        """Clean exit path for GUI close, SIGTERM, SIGINT, atexit, and Pi shutdown."""
        if self.shutting_down:
            return
        self.shutting_down = True
        self.user_stopped = True
        self._stop_event.set()
        if notify_feather:
            self.send_command(config.CMD_LOG_OFF)
            self.send_command(config.CMD_SHUTDOWN)
            time.sleep(0.15)
        self._close_serial(send_log_off=False)
        self._close_csv()

    def send_command(self, cmd: str) -> bool:
        with self._lock:
            ser = self._ser
            if ser is None or not getattr(ser, "is_open", False):
                return False
            try:
                ser.write((cmd.strip() + "\n").encode("utf-8"))
                ser.flush()
                return True
            except Exception:
                return False

    def snapshot(self) -> tuple[str, dict[str, Any], dict[str, str], list[str], int, Optional[Path]]:
        with self._lock:
            return (
                self.conn_state,
                dict(self.latest_data),
                dict(self.decoded_can),
                list(self.raw_buffer),
                self.rows_written,
                self.csv_path,
            )

    def _set_state(self, state: str) -> None:
        with self._lock:
            self.conn_state = state

    def _open_csv(self) -> None:
        with self._lock:
            if self._csv_file is not None:
                return
            config.LOG_DIR.mkdir(parents=True, exist_ok=True)
            fallback_stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            self.csv_path = config.LOG_DIR / f"yukon_pending_{fallback_stamp}.csv"
            self._renamed_to_gps = False
            self._csv_file = self.csv_path.open("a", newline="", encoding="utf-8")
            self._csv_writer = csv.DictWriter(self._csv_file, fieldnames=CSV_COLUMNS)
            if self.csv_path.stat().st_size == 0:
                self._csv_writer.writeheader()
                self._csv_file.flush()

    def _maybe_rename_csv_for_gps(self, gps_dt: str) -> None:
        if self._renamed_to_gps or not self.csv_path:
            return
        stamp = sanitize_stamp_for_filename(gps_dt)
        if not stamp:
            return
        target = config.LOG_DIR / f"yukon_{stamp}.csv"
        if target == self.csv_path:
            self._renamed_to_gps = True
            return
        suffix = 1
        while target.exists():
            target = config.LOG_DIR / f"yukon_{stamp}_{suffix}.csv"
            suffix += 1
        try:
            self._csv_file.flush()
            self._csv_file.close()
            self.csv_path.rename(target)
            self.csv_path = target
            self._csv_file = self.csv_path.open("a", newline="", encoding="utf-8")
            self._csv_writer = csv.DictWriter(self._csv_file, fieldnames=CSV_COLUMNS)
            self._renamed_to_gps = True
        except OSError:
            self._csv_file = self.csv_path.open("a", newline="", encoding="utf-8")
            self._csv_writer = csv.DictWriter(self._csv_file, fieldnames=CSV_COLUMNS)

    def _close_csv(self) -> None:
        with self._lock:
            if self._csv_file is not None:
                try:
                    self._csv_file.flush()
                    self._csv_file.close()
                except Exception:
                    pass
                self._csv_file = None
                self._csv_writer = None

    def _close_serial(self, send_log_off: bool) -> None:
        with self._lock:
            ser = self._ser
            self._ser = None
            self.active_port = None
        if ser is not None:
            if send_log_off:
                try:
                    ser.write((config.CMD_LOG_OFF + "\n").encode("utf-8"))
                    ser.flush()
                    time.sleep(0.1)
                except Exception:
                    pass
            try:
                ser.close()
            except Exception:
                pass

    def _connect_serial(self) -> bool:
        if serial is None:
            self._set_state("NO PYSERIAL")
            return False
        port = fw_updater.detect_feather_port(self.preferred_port)
        if not port:
            self._set_state("WAITING FOR FEATHER")
            return False
        try:
            ser = serial.Serial(port, self.baud, timeout=config.SERIAL_TIMEOUT)
            time.sleep(0.25)
            ser.write((config.CMD_LOG_ON + "\n").encode("utf-8"))
            ser.flush()
        except Exception:
            self._set_state("CONNECT FAILED")
            return False

        with self._lock:
            if self.user_stopped or self.updating or self.shutting_down:
                try:
                    ser.close()
                except Exception:
                    pass
                return False
            self._ser = ser
            self.active_port = port
            self.conn_state = f"CONNECTED ({Path(port).name})"
        return True

    def _record_line(self, line: str) -> None:
        parsed = parse_uart_line(line)
        now_str = datetime.now().isoformat(timespec="milliseconds")

        with self._lock:
            self.raw_buffer.append(line)
            if parsed:
                self.latest_data.update(parsed)
                if "ina_v" in parsed or "ina_a" in parsed:
                    self.latest_data.setdefault("ina_online", True)
                if "co2_ppm" in parsed:
                    self.latest_data.setdefault("scd_online", True)
                if "ax" in parsed or "gx" in parsed:
                    self.latest_data.setdefault("imu_online", True)
                if "mx" in parsed or "my" in parsed:
                    self.latest_data.setdefault("mag_online", True)
                if "can_id" in parsed:
                    self.decoded_can["Last CAN ID"] = str(parsed["can_id"])
                for field, label in (
                    ("vin", "VIN"),
                    ("rpm", "RPM"),
                    ("fuel_pct", "Fuel Level"),
                    ("power_mode", "Power Mode"),
                ):
                    if field in parsed:
                        self.decoded_can[label] = str(parsed[field])

                gps_dt = parsed.get("gps_datetime")
                if isinstance(gps_dt, str) and not self._renamed_to_gps:
                    self._maybe_rename_csv_for_gps(gps_dt)

            if self._csv_writer is not None and self._csv_file is not None:
                row = {col: "" for col in CSV_COLUMNS}
                row["pc_timestamp"] = now_str
                row["raw_line"] = line
                for col in CSV_COLUMNS:
                    if col in parsed:
                        row[col] = parsed[col]
                    elif col in self.latest_data and col in ("gps_datetime",):
                        row[col] = self.latest_data[col]
                try:
                    self._csv_writer.writerow(row)
                    self.rows_written += 1
                    if self.rows_written % 20 == 0:
                        self._csv_file.flush()
                except Exception:
                    pass

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            if self.user_stopped or self.updating:
                time.sleep(0.2)
                continue

            with self._lock:
                ser = self._ser

            if ser is None:
                if not self._connect_serial():
                    time.sleep(config.SERIAL_RECONNECT_SEC)
                continue

            try:
                raw_bytes = ser.readline()
                if raw_bytes:
                    line = raw_bytes.decode("utf-8", errors="replace").strip()
                    if line:
                        self._record_line(line)
            except Exception:
                if not self.user_stopped and not self.updating:
                    self._set_state("SERIAL LOST")
                self._close_serial(send_log_off=False)
                time.sleep(config.SERIAL_RECONNECT_SEC)


def _setup_sleepy_pi_watcher(on_shutdown_cb) -> None:
    if not config.ENABLE_SLEEPY_PI_GPIO or GPIO is None:
        return
    try:
        GPIO.setmode(GPIO.BCM)
        GPIO.setup(config.SLEEPY_PI_SHUTDOWN_PIN, GPIO.IN, pull_up_down=GPIO.PUD_DOWN)

        def _poll() -> None:
            while True:
                if GPIO.input(config.SLEEPY_PI_SHUTDOWN_PIN):
                    on_shutdown_cb()
                    return
                time.sleep(0.5)

        threading.Thread(target=_poll, daemon=True).start()
    except Exception:
        pass


def run_gui(engine: LoggerEngine, fullscreen: bool = True) -> None:
    import tkinter as tk
    from tkinter import messagebox, ttk
    import hud_widgets

    C = config.COLORS
    root = tk.Tk()
    root.title(f"YukonFeather V{APP_VERSION}")
    root.configure(bg=C["bg"])
    def _get_screen_geometry() -> str:
        sw = max(config.SCREEN_WIDTH, root.winfo_screenwidth())
        sh = max(config.SCREEN_HEIGHT, root.winfo_screenheight())
        return f"{sw}x{sh}+0+0"

    if fullscreen:
        root.geometry(_get_screen_geometry())
    else:
        root.geometry(f"{config.SCREEN_WIDTH}x{config.SCREEN_HEIGHT}")
    root.resizable(True, True)

    fs_state = {"on": fullscreen}

    def apply_fullscreen(on: bool) -> None:
        fs_state["on"] = on
        if on:
            root.geometry(_get_screen_geometry())
            try:
                root.attributes("-fullscreen", True)
            except tk.TclError:
                pass
        else:
            try:
                root.attributes("-fullscreen", False)
            except tk.TclError:
                pass
            root.geometry(f"{config.SCREEN_WIDTH}x{config.SCREEN_HEIGHT}")

    def toggle_fullscreen(_event=None) -> None:
        apply_fullscreen(not fs_state["on"])

    root.bind("<F11>", toggle_fullscreen)
    root.bind("<Escape>", lambda _e: apply_fullscreen(False))

    # --- Top Status & Controls Bar ---
    topbar = tk.Frame(
        root, bg=C["surface"], highlightbackground=C["divider"], highlightthickness=1
    )
    topbar.pack(fill="x", side="top")

    tk.Label(
        topbar,
        text=f"YukonFeather V{APP_VERSION}",
        bg=C["surface"],
        fg=C["text"],
        font=("TkDefaultFont", 10, "bold"),
    ).pack(side="left", padx=(8, 6), pady=5)

    fw_var = tk.StringVar(value=config.FEATHER_FW_VERSION_PLACEHOLDER)
    tk.Label(
        topbar,
        textvariable=fw_var,
        bg=C["surface"],
        fg=C["muted"],
        font=("TkFixedFont", 8),
    ).pack(side="left", padx=4)

    status_var = tk.StringVar(value="STARTING")
    status_lbl = tk.Label(
        topbar,
        textvariable=status_var,
        bg=C["warn"],
        fg="#111111",
        font=("TkDefaultFont", 8, "bold"),
        padx=6,
        pady=2,
    )
    status_lbl.pack(side="left", padx=6)

    csv_var = tk.StringVar(value="Rows: 0")
    tk.Label(
        topbar,
        textvariable=csv_var,
        bg=C["surface"],
        fg=C["muted"],
        font=("TkFixedFont", 8),
    ).pack(side="left", padx=6)

    # Action handlers with explicit confirmation pop-ups
    def on_start_click() -> None:
        engine.start()
        start_btn.configure(state="disabled")
        stop_btn.configure(state="normal")

    def on_stop_click() -> None:
        if not messagebox.askyesno(
            "Stop Logger",
            "Stop logging, send LOG_OFF, and close the serial connection?\n\n"
            "Auto-reconnect will stay paused until you press Start.",
            parent=root,
        ):
            return
        engine.stop_by_user()
        stop_btn.configure(state="disabled")
        start_btn.configure(state="normal")
        messagebox.showinfo("Logger Stopped", "Serial disconnected and CSV saved.", parent=root)

    def on_sw_update_click() -> None:
        if engine.updating:
            return
        msg = (
            "Run YukonFeather SW Update?\n\n"
            "1. Download Python modules & firmware to Desktop via curl\n"
            "2. Validate syntax and firmware binary\n"
            "3. Send LOG_OFF & disconnect serial\n"
            "4. Flash Feather M4 CAN via bossac\n"
            "5. Install Python files, reconnect & send LOG_ON"
        )
        if not messagebox.askyesno("SW Update", msg, parent=root):
            return

        dlg = hud_widgets.UpdateProgressDialog(root)
        ui_q: queue.Queue[tuple[str, Any]] = queue.Queue()

        def worker() -> None:
            try:
                ok, summary = fw_updater.run_update(
                    disconnect_cb=engine.pause_for_update,
                    reconnect_cb=engine.resume_after_update,
                    log_cb=lambda line: ui_q.put(("log", line)),
                    status_cb=lambda st: ui_q.put(("status", st)),
                )
            except Exception as exc:
                ok, summary = False, str(exc)
            ui_q.put(("done", (ok, summary)))

        def pump() -> None:
            done = False
            while True:
                try:
                    kind, payload = ui_q.get_nowait()
                except queue.Empty:
                    break
                if kind == "log":
                    dlg.append_log(payload)
                elif kind == "status":
                    dlg.set_status(payload)
                elif kind == "done":
                    ok, summary = payload
                    dlg.finish(ok, summary)
                    done = True
            if not done:
                root.after(100, pump)

        threading.Thread(target=worker, daemon=True).start()
        root.after(100, pump)

    def perform_pi_shutdown() -> None:
        engine.shutdown_all(notify_feather=True)
        try:
            subprocess.Popen(config.SHUTDOWN_CMD)
        except Exception:
            pass
        root.after(200, root.destroy)

    def on_shutdown_click() -> None:
        if not messagebox.askyesno(
            "Shutdown Raspberry Pi",
            "Send LOG_OFF + SHUTDOWN to the Feather and shut down the Raspberry Pi now?",
            parent=root,
        ):
            return
        perform_pi_shutdown()

    def on_window_close() -> None:
        engine.shutdown_all(notify_feather=True)
        root.destroy()

    # Pack buttons right-to-left
    shutdown_btn = tk.Button(
        topbar,
        text="Shutdown",
        command=on_shutdown_click,
        bg=C["bad"],
        fg="#FFFFFF",
        font=("TkDefaultFont", 8, "bold"),
        relief="flat",
        padx=8,
        pady=3,
    )
    shutdown_btn.pack(side="right", padx=(2, 6), pady=4)

    sw_btn = tk.Button(
        topbar,
        text="SW Update",
        command=on_sw_update_click,
        bg=C["accent"],
        fg="#0F1419",
        font=("TkDefaultFont", 8, "bold"),
        relief="flat",
        padx=8,
        pady=3,
    )
    sw_btn.pack(side="right", padx=2, pady=4)

    stop_btn = tk.Button(
        topbar,
        text="Stop",
        command=on_stop_click,
        bg=C["button"],
        fg=C["text"],
        activebackground=C["button_hover"],
        activeforeground=C["text"],
        font=("TkDefaultFont", 8, "bold"),
        relief="flat",
        padx=8,
        pady=3,
    )
    stop_btn.pack(side="right", padx=2, pady=4)

    start_btn = tk.Button(
        topbar,
        text="Start",
        command=on_start_click,
        state="disabled",
        bg=C["button"],
        fg=C["text"],
        activebackground=C["button_hover"],
        activeforeground=C["text"],
        font=("TkDefaultFont", 8, "bold"),
        relief="flat",
        padx=8,
        pady=3,
    )
    start_btn.pack(side="right", padx=2, pady=4)

    # --- Notebook Styling & Tabs ---
    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure("TNotebook", background=C["bg"], borderwidth=0)
    style.configure(
        "TNotebook.Tab",
        background=C["surface"],
        foreground=C["muted"],
        padding=[12, 5],
        font=("TkDefaultFont", 9, "bold"),
    )
    style.map(
        "TNotebook.Tab",
        background=[("selected", C["card"])],
        foreground=[("selected", C["accent"])],
    )

    notebook = ttk.Notebook(root)
    notebook.pack(fill="both", expand=True)

    # Tab 1: Consolidated Sensors Tab
    sensors_tab = hud_widgets.SensorsTab(notebook)
    notebook.add(sensors_tab, text="Sensors")

    # Tab 2: Decoded CAN Tab (use existing module if compatible, else built-in fallback)
    decoded_frame = tk.Frame(notebook, bg=C["bg"])
    decoded_vars: dict[str, tk.StringVar] = {}
    external_decoded_tab = None
    if hud_tab_decoded is not None and hasattr(hud_tab_decoded, "DecodedTab"):
        try:
            external_decoded_tab = hud_tab_decoded.DecodedTab(notebook)
            notebook.add(external_decoded_tab, text="Decoded CAN")
        except Exception:
            external_decoded_tab = None

    if external_decoded_tab is None:
        grid_box = tk.Frame(decoded_frame, bg=C["bg"])
        grid_box.pack(fill="both", expand=True, padx=14, pady=14)
        for idx, label in enumerate(("VIN", "RPM", "Fuel Level", "Power Mode", "Last CAN ID")):
            card = hud_widgets.SectionCard(grid_box, label, show_dot=False)
            card.grid(row=idx // 2, column=idx % 2, sticky="nsew", padx=6, pady=6)
            grid_box.columnconfigure(idx % 2, weight=1)
            grid_box.rowconfigure(idx // 2, weight=1)
            var = tk.StringVar(value="--")
            decoded_vars[label] = var
            tk.Label(
                card.body,
                textvariable=var,
                bg=C["card"],
                fg=C["text"],
                font=("TkFixedFont", 18, "bold"),
            ).pack(expand=True)
        notebook.add(decoded_frame, text="Decoded CAN")

    # Tab 3: Raw CAN / UART Stream
    raw_frame = tk.Frame(notebook, bg=C["bg"])
    raw_text = tk.Text(
        raw_frame,
        bg=C["surface"],
        fg=C["text"],
        font=("TkFixedFont", 8),
        wrap="none",
        state="disabled",
    )
    raw_text.pack(fill="both", expand=True, padx=6, pady=6)
    notebook.add(raw_frame, text="Raw UART / CAN")

    def on_tab_changed(_event=None) -> None:
        tab_text = notebook.tab(notebook.select(), "text").upper().replace(" ", "_")
        engine.send_command(f"{config.CMD_VIEW_PREFIX}{tab_text}")

    notebook.bind("<<NotebookTabChanged>>", on_tab_changed)

    def refresh_ui() -> None:
        state, latest, decoded, raw_lines, rows, csv_path = engine.snapshot()
        status_var.set(state)
        if state.startswith("CONNECTED"):
            status_lbl.configure(bg=C["good"], fg="#0F1419")
        elif state in ("STOPPED", "FLASHING"):
            status_lbl.configure(bg=C["bad"], fg="#FFFFFF")
        else:
            status_lbl.configure(bg=C["warn"], fg="#111111")

        fw_val = latest.get("fw_version", config.FEATHER_FW_VERSION_PLACEHOLDER)
        fw_var.set(fw_val if str(fw_val).startswith("FW") else f"FW: {fw_val}")
        name = csv_path.name if csv_path else "--"
        csv_var.set(f"{name} ({rows})")

        sensors_tab.update_data(latest)

        if external_decoded_tab is not None and hasattr(external_decoded_tab, "update_data"):
            try:
                external_decoded_tab.update_data(decoded)
            except Exception:
                pass
        else:
            for k, var in decoded_vars.items():
                var.set(decoded.get(k, "--"))

        if notebook.tab(notebook.select(), "text") == "Raw UART / CAN":
            raw_text.configure(state="normal")
            raw_text.delete("1.0", "end")
            raw_text.insert("end", "\n".join(raw_lines[-80:]))
            raw_text.see("end")
            raw_text.configure(state="disabled")

        root.after(config.UI_REFRESH_MS, refresh_ui)

    _setup_sleepy_pi_watcher(lambda: root.after(0, perform_pi_shutdown))
    root.protocol("WM_DELETE_WINDOW", on_window_close)
    root.update_idletasks()
    if fullscreen:
        apply_fullscreen(True)

        def _reassert_fullscreen() -> None:
            if fs_state["on"]:
                try:
                    root.attributes("-fullscreen", True)
                except tk.TclError:
                    pass

        def _verify_fullscreen() -> None:
            if not fs_state["on"]:
                return
            try:
                is_fs = bool(root.attributes("-fullscreen"))
            except tk.TclError:
                is_fs = False
            if not is_fs:
                apply_fullscreen(True)

        root.after(150, _reassert_fullscreen)
        root.after(450, _verify_fullscreen)

    root.after(config.UI_REFRESH_MS, refresh_ui)
    root.mainloop()


def run_headless(engine: LoggerEngine) -> None:
    print(f"YukonFeather V{APP_VERSION} running headless (Ctrl+C to stop).", flush=True)
    _setup_sleepy_pi_watcher(lambda: engine.shutdown_all(notify_feather=True))
    try:
        while not engine.shutting_down:
            time.sleep(1.0)
    except KeyboardInterrupt:
        pass
    finally:
        engine.shutdown_all(notify_feather=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="YukonFeather Raspberry Pi Logger & HUD")
    parser.add_argument("--port", default=config.SERIAL_PORT, help="Serial device override")
    parser.add_argument("--headless", action="store_true", help="Run CLI logging without GUI")
    parser.add_argument(
        "--windowed", action="store_true", help="Start GUI windowed instead of fullscreen"
    )
    args = parser.parse_args()

    engine = LoggerEngine(port=args.port)
    atexit.register(engine.shutdown_all, True)

    def _sig_handler(_signum, _frame) -> None:
        engine.shutdown_all(notify_feather=True)
        sys.exit(0)

    signal.signal(signal.SIGTERM, _sig_handler)
    signal.signal(signal.SIGINT, _sig_handler)

    engine.start()
    has_display = bool(os.environ.get("DISPLAY")) or sys.platform in ("win32", "darwin")
    if args.headless or not has_display:
        run_headless(engine)
    else:
        run_gui(engine, fullscreen=(config.FULLSCREEN_DEFAULT and not args.windowed))
    return 0


if __name__ == "__main__":
    sys.exit(main())
