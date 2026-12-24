#!/usr/bin/env python3
"""
logger_controller.py
Background session controller managing Feather M4 USB UART streaming
(chunked reads + batched CSV writes/throttled fsync for RPi 3),
LOG_ON/LOG_OFF/SHUTDOWN/VIEW command handshaking, YukonFeather FW version capture,
USB-first CSV logging with automatic ~/Desktop fallback & failover,
GPS-based renaming, and safe pause/resume coordination for FW updates.

No I2C bus access is performed here; SCD-30 data arrives over UART from
YukonFeather.ino and is logged/dispatched like all other telemetry rows.

Version: V0.1.1.3
"""

from __future__ import annotations

import logging
import os
import queue
import subprocess
import threading
import time
import traceback
from datetime import datetime
from pathlib import Path
from typing import Optional

import serial

from config import (
    BAUD_RATE,
    CSV_FILE_BUFFER_BYTES,
    CSV_HEADER,
    DESKTOP_DIR,
    FEATHER_FW_VERSION_KEYS,
    FEATHER_SHUTDOWN_CMD,
    FEATHER_SHUTDOWN_WAIT_SEC,
    FLUSH_INTERVAL_SEC,
    FSYNC_INTERVAL_SEC,
    MAX_SERIAL_LINE_BYTES,
    RECONNECT_DELAY_SEC,
    SERIAL_READ_CHUNK_MAX,
    SERIAL_TIMEOUT_SEC,
    UART_ACK_WAIT_SEC,
    UART_KEEPALIVE_SEC,
    UART_RECONNECT_WAIT_SEC,
    USB_AUTO_MOUNT,
    USB_LOG_ENABLED,
    USB_LOG_SUBDIR,
)
from hardware_io import find_feather_port
from telemetry_state import TelemetryState
from utils import (
    chown_for_sudo_user,
    crash_requested,
    format_log_stamp,
    is_os_shutdown_requested,
    is_stopping,
    parse_kv_note,
    resolve_log_dir,
    sleep_interruptible,
    stop_requested,
    ui_shutdown_requested,
    unique_path,
)

__version__ = "0.1.1.3"
VERSION_TAG = "V0.1.1.3"

log = logging.getLogger("feather_logger")


def _sanitize_note_value(text: str) -> str:
    return text.replace(",", " ").replace(";", " ").replace("\r", " ").replace("\n", " ").strip()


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
        self.log_dir: Path = DESKTOP_DIR
        self.log_target: str = "Desktop"
        self.log_target_label: str = "Desktop"
        self.log_path: Optional[Path] = None
        self.pending_stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.last_gps_dt: Optional[datetime] = None
        self.gps_renamed = False
        self.log_off_sent = False
        self.shutdown_cmd_sent = False
        self._shutdown_event_logged = False

        # Captured YukonFeather firmware version (works independently of telemetry_state.py)
        self._fw_ver_lock = threading.Lock()
        self.feather_fw_version: Optional[str] = None
        self.feather_fw_source: str = "pending"

        self.fw_pause_requested = threading.Event()
        self.fw_serial_busy = threading.Event()
        self.fw_update_active = threading.Event()
        self.last_connected_port: Optional[str] = None

        self.connect_gen = 0
        self.connect_cond = threading.Condition(threading.Lock())

        self.serial_thread: Optional[threading.Thread] = None

    def get_feather_fw_version(self) -> tuple[Optional[str], str]:
        """Returns (version_str_or_None, source_label)."""
        with self._fw_ver_lock:
            if self.feather_fw_version:
                return self.feather_fw_version, self.feather_fw_source
        # Optional fallback if telemetry_state.py later exposes feather_fw_version
        for attr in ("feather_fw_version", "yukon_fw_version", "fw_version"):
            val = getattr(self.state, attr, None)
            if val:
                return str(val), f"TelemetryState.{attr}"
        return None, "pending"

    def clear_feather_fw_version(self) -> None:
        with self._fw_ver_lock:
            self.feather_fw_version = None
            self.feather_fw_source = "pending"

    def _check_fw_version_note(self, row_type: str, note: str) -> None:
        if row_type not in ("SYS", "STAT") or not note or "=" not in note:
            return
        kv = parse_kv_note(note)
        for key in FEATHER_FW_VERSION_KEYS:
            val = kv.get(key)
            if val:
                with self._fw_ver_lock:
                    if val != self.feather_fw_version:
                        log.info("Detected YukonFeather FW version via %s (%s): %s", row_type, key, val)
                    self.feather_fw_version = val
                    self.feather_fw_source = f"{row_type} ({key})"
                return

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

    def wait_for_uart_reconnect(
        self, prev_gen: int, timeout_sec: float = UART_RECONNECT_WAIT_SEC
    ) -> Optional[str]:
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

    def _sync_log_state_unlocked(self) -> None:
        with self.state.lock:
            self.state.csv_filename = self.log_path.name if self.log_path is not None else "—"
            self.state.gps_filename_locked = self.gps_renamed
            self.state.log_target = self.log_target
            self.state.log_target_label = self.log_target_label
            self.state.log_dir_str = str(self.log_dir)

    def _open_new_csv_unlocked(self, target_dir: Path, stem: str) -> Path:
        target_dir.mkdir(parents=True, exist_ok=True)
        path = unique_path(target_dir, stem)
        fh = open(path, "a", encoding="utf-8", buffering=CSV_FILE_BUFFER_BYTES)
        try:
            fh.write(CSV_HEADER + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        except OSError:
            try:
                fh.close()
            except OSError:
                pass
            raise
        chown_for_sudo_user(path)
        self.log_file = fh
        self.log_path = path
        return path

    def _failover_to_desktop_unlocked(
        self,
        pending_text: str,
        reason: str,
        gps_dt: Optional[datetime] = None,
    ) -> None:
        """Switches active CSV logging from USB to ~/Desktop after an I/O error."""
        if self.log_target == "Desktop":
            return

        old_label = self.log_target_label
        if self.log_file is not None:
            try:
                self.log_file.close()
            except OSError:
                pass
            self.log_file = None

        self.log_dir = DESKTOP_DIR
        self.log_target = "Desktop"
        self.log_target_label = "Desktop"
        eff_dt = gps_dt or self.last_gps_dt
        if eff_dt is not None:
            stem = f"yukon_{format_log_stamp(eff_dt)}_fallback"
            self.gps_renamed = True
        else:
            stem = f"yukon_PENDING_{self.pending_stamp}_fallback"
            self.gps_renamed = False

        safe_err = _sanitize_note_value(reason)
        log.error(
            "Log write failed on %s (%s) — failing over CSV logging to Desktop.",
            old_label,
            safe_err,
        )
        try:
            self._open_new_csv_unlocked(DESKTOP_DIR, stem)
            ts_ms = self.state.estimate_timestamp_ms()
            sys_line = f"{ts_ms},SYS,0x000,0,0,0,,cmd=LOG_FAILOVER;from=USB;to=Desktop;err={safe_err}"
            self.log_file.write(sys_line + "\n")
            if pending_text:
                self.log_file.write(pending_text)
            self.log_file.flush()
            os.fsync(self.log_file.fileno())
            self._sync_log_state_unlocked()
            log.warning("Fallback CSV active on Desktop: %s", self.log_path)
            self.state.update_from_csv_line(sys_line)
        except OSError as exc2:
            log.error("Failed to open fallback CSV on Desktop: %s", exc2)

    def open_initial_csv(self) -> None:
        with self.file_lock:
            if self.log_file is not None and not self.log_file.closed:
                return

            resolved_dir, target_kind, target_label = resolve_log_dir(
                DESKTOP_DIR,
                usb_enabled=USB_LOG_ENABLED,
                usb_subdir=USB_LOG_SUBDIR,
                auto_mount=USB_AUTO_MOUNT,
            )
            self.log_dir = resolved_dir
            self.log_target = target_kind
            self.log_target_label = target_label
            stem = f"yukon_PENDING_{self.pending_stamp}"

            try:
                self._open_new_csv_unlocked(self.log_dir, stem)
            except OSError as exc:
                if self.log_target == "USB":
                    log.warning(
                        "Could not open initial CSV on %s (%s); falling back to Desktop.",
                        self.log_target_label,
                        exc,
                    )
                    self.log_dir = DESKTOP_DIR
                    self.log_target = "Desktop"
                    self.log_target_label = "Desktop"
                    self._open_new_csv_unlocked(DESKTOP_DIR, stem)
                else:
                    raise

            self.gps_renamed = False
            self._sync_log_state_unlocked()
            log.info("Opened pending CSV on %s: %s", self.log_target_label, self.log_path)

    def rename_csv_with_gps(self, dt_utc: datetime) -> None:
        self.last_gps_dt = dt_utc
        if self.gps_renamed:
            return
        with self.file_lock:
            if self.gps_renamed or self.log_path is None:
                return
            self._flush_and_close_unlocked()
            target = unique_path(self.log_dir, f"yukon_{format_log_stamp(dt_utc)}")
            try:
                self.log_path.rename(target)
                self.log_path = target
                self.gps_renamed = True
                chown_for_sudo_user(self.log_path)
                log.info(
                    "Renamed CSV on %s from first GPS UTC timestamp: %s",
                    self.log_target_label,
                    target,
                )
            except OSError as exc:
                if self.log_target == "USB":
                    self._failover_to_desktop_unlocked(
                        pending_text="", reason=f"rename_err:{exc}", gps_dt=dt_utc
                    )
                    return
                log.error("Failed to rename CSV to %s: %s", target, exc)

            try:
                self.log_file = open(
                    self.log_path, "a", encoding="utf-8", buffering=CSV_FILE_BUFFER_BYTES
                )
            except OSError as exc:
                if self.log_target == "USB":
                    self._failover_to_desktop_unlocked(
                        pending_text="", reason=f"reopen_err:{exc}", gps_dt=dt_utc
                    )
                    return
                raise
            self._sync_log_state_unlocked()

    def finalize_csv(self) -> None:
        with self.file_lock:
            self._flush_and_close_unlocked()
            if not self.gps_renamed and self.log_path is not None:
                try:
                    exists = self.log_path.exists()
                except OSError as exc:
                    log.warning("Could not stat CSV on %s during finalize: %s", self.log_target_label, exc)
                    exists = False
                if exists:
                    target = unique_path(self.log_dir, f"yukon_NO_GPS_{self.pending_stamp}")
                    try:
                        self.log_path.rename(target)
                        self.log_path = target
                        chown_for_sudo_user(self.log_path)
                        log.info(
                            "No valid GPS timestamp received; saved on %s as %s",
                            self.log_target_label,
                            target,
                        )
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
            log.error("Error flushing CSV on %s: %s", self.log_target_label, exc)
        finally:
            try:
                self.log_file.close()
            except OSError:
                pass

    def write_csv_line(
        self, text: str, force_flush: bool = False, force_fsync: bool = False
    ) -> None:
        with self.file_lock:
            if self.log_file is None or self.log_file.closed:
                return
            try:
                if text:
                    self.log_file.write(text)
                if force_flush or force_fsync:
                    self.log_file.flush()
                if force_fsync:
                    os.fsync(self.log_file.fileno())
            except OSError as exc:
                if self.log_target == "USB":
                    self._failover_to_desktop_unlocked(pending_text=text, reason=str(exc))
                else:
                    log.error("Error writing CSV on Desktop: %s", exc)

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

    def _send_log_off_unlocked(self, reason: str) -> None:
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

    def send_log_off_safe(self, reason: str) -> None:
        with self.ser_lock:
            self._send_log_off_unlocked(reason)

    def send_shutdown_safe(self, reason: str) -> None:
        """Sends LOG_OFF (if not already sent) followed immediately by SHUTDOWN command."""
        payload = (FEATHER_SHUTDOWN_CMD.strip() + "\n").encode("ascii", errors="ignore")
        with self.ser_lock:
            if self.ser is None or not self.ser.is_open:
                return
            # Always transmit LOG_OFF before SHUTDOWN
            self._send_log_off_unlocked(reason)
            if self.shutdown_cmd_sent:
                return
            try:
                self.ser.write(payload)
                self.ser.flush()
                time.sleep(FEATHER_SHUTDOWN_WAIT_SEC)
                self.shutdown_cmd_sent = True
                log.info("Sent %s to Feather (%s).", FEATHER_SHUTDOWN_CMD, reason)
            except (serial.SerialException, OSError) as exc:
                log.warning("Could not send %s (%s): %s", FEATHER_SHUTDOWN_CMD, reason, exc)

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

    def stop(
        self,
        reason: str = "shutdown",
        join_timeout: float = 2.0,
        send_shutdown: bool = False,
    ) -> None:
        should_shutdown = send_shutdown or is_os_shutdown_requested()
        with self.state.lock:
            self.state.conn_status = "SHUTDOWN" if should_shutdown else "STOPPING"
        if self.fw_update_active.is_set():
            log.warning("Stop requested while firmware update is active!")
        if should_shutdown:
            # Send LOG_OFF + SHUTDOWN before joining so the serial port is still open
            self.send_shutdown_safe(reason)
        else:
            self.send_log_off_safe(reason)
        cur = threading.current_thread()
        if self.serial_thread is not None and self.serial_thread.is_alive() and cur is not self.serial_thread:
            self.serial_thread.join(timeout=join_timeout)
        if should_shutdown:
            self.send_shutdown_safe(reason)
            if not self._shutdown_event_logged:
                self._shutdown_event_logged = True
                self.log_sys_event(f"cmd=OS_SHUTDOWN;src={reason}", force_fsync=True)
        else:
            self.send_log_off_safe(reason)
        self.close_serial_safe()
        self.finalize_csv()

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
                    self.clear_feather_fw_version()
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
                        self.shutdown_cmd_sent = False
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
                    last_flush = time.monotonic()
                    last_fsync = last_flush
                    last_keepalive = last_flush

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

                        # Chunked read: drains queued USB CDC bursts in one syscall instead of 1/line
                        try:
                            waiting = ser.in_waiting
                            if waiting and waiting > 0:
                                raw_chunk = ser.read(min(SERIAL_READ_CHUNK_MAX, waiting))
                            else:
                                first = ser.read(1)
                                if first:
                                    extra = ser.in_waiting
                                    raw_chunk = (
                                        first + ser.read(min(SERIAL_READ_CHUNK_MAX, extra))
                                        if extra and extra > 0
                                        else first
                                    )
                                else:
                                    raw_chunk = b""
                        except (serial.SerialException, OSError, TypeError, AttributeError):
                            if is_stopping() or self.fw_pause_requested.is_set():
                                break
                            raise

                        if is_stopping() or self.fw_pause_requested.is_set():
                            break

                        if raw_chunk:
                            line_buf.extend(raw_chunk)
                            csv_batch: list[str] = []

                            while True:
                                nl_idx = line_buf.find(b"\n")
                                if nl_idx < 0:
                                    break
                                raw_line = bytes(line_buf[:nl_idx])
                                del line_buf[: nl_idx + 1]
                                stripped = raw_line.decode("utf-8", errors="replace").strip()
                                if not stripped or stripped == CSV_HEADER:
                                    continue

                                parts = stripped.split(",", 7)
                                if len(parts) == 8:
                                    csv_batch.append(stripped + "\n")
                                    self._check_fw_version_note(parts[1], parts[7])
                                    gps_dt = self.state.update_from_csv_line(stripped)
                                    if gps_dt is not None and not self.gps_renamed:
                                        self.write_csv_line("".join(csv_batch))
                                        csv_batch.clear()
                                        self.rename_csv_with_gps(gps_dt)
                                else:
                                    log.debug("Ignoring non-CSV serial line: %r", stripped[:120])

                            if csv_batch:
                                self.write_csv_line("".join(csv_batch))

                            if len(line_buf) > MAX_SERIAL_LINE_BYTES:
                                log.warning(
                                    "Discarding oversized unterminated serial buffer (%d bytes).",
                                    len(line_buf),
                                )
                                line_buf.clear()

                        now = time.monotonic()
                        if now - last_fsync >= FSYNC_INTERVAL_SEC:
                            self.write_csv_line("", force_fsync=True)
                            last_fsync = now
                            last_flush = now
                        elif now - last_flush >= FLUSH_INTERVAL_SEC:
                            self.write_csv_line("", force_flush=True)
                            last_flush = now

                except (serial.SerialException, OSError) as exc:
                    if not is_stopping() and not self.fw_pause_requested.is_set():
                        log.warning(
                            "Serial error (%s); reconnecting in %.1fs...", exc, RECONNECT_DELAY_SEC
                        )
                        with self.state.lock:
                            self.state.conn_status = "RECONNECT"
                            self.state.uart_linked = False
                        self.close_serial_safe()
                        sleep_interruptible(RECONNECT_DELAY_SEC, self.fw_pause_requested)
                finally:
                    if self.fw_pause_requested.is_set() and not is_os_shutdown_requested():
                        self.send_log_off_safe("fw_update")
                    elif is_stopping():
                        if is_os_shutdown_requested():
                            sd_reason = "ui_shutdown" if ui_shutdown_requested.is_set() else "sleepy_pi_shutdown"
                            self.send_shutdown_safe(sd_reason)
                        else:
                            self.send_log_off_safe("worker_exit")
                    self.close_serial_safe()

        except BaseException:
            log.error("Unhandled crash in serial worker thread:\n%s", traceback.format_exc())
            crash_requested.set()
            stop_requested.set()
            self.send_log_off_safe("worker_crash")
            self.close_serial_safe()
        finally:
            self.fw_serial_busy.clear()
