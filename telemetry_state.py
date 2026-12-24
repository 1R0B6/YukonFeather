#!/usr/bin/env python3
"""
telemetry_state.py
Thread-safe telemetry store, CSV row dispatcher (including UART SCD-30 rows),
active log destination metadata, and 2013 GMC Yukon HS-CAN signal decoder
shared between background workers and the 7" Tkinter HUD.

Version: V0.1.1.2
"""

from __future__ import annotations

import collections
import math
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

from config import (
    ACCENT_AMBER,
    BENCH_IDS,
    CSV_HEADER,
    FG_MUTED,
    POWER_MODE_MAP,
    RAW_CAN_BUFFER_SIZE,
    SCD30_I2C_ADDR,
    SPARKLINE_POINTS,
)
from utils import (
    ascii_printable,
    calc_dew_point_c,
    parse_hex_bytes,
    parse_kv_note,
    parse_valid_gps_utc,
    try_parse_float,
    try_parse_int,
)

__version__ = "0.1.1.2"
VERSION_TAG = "V0.1.1.2"


def _finite_in_range(val: Optional[float], lo: float, hi: float) -> Optional[float]:
    if val is None or not math.isfinite(val):
        return None
    return val if lo <= val <= hi else None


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
    log_target: str = "Desktop"          # "USB" | "Desktop"
    log_target_label: str = "Desktop"    # e.g. "USB (YUKON)" | "Desktop"
    log_dir_str: str = ""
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

    # SCD-30 (received over UART from YukonFeather.ino)
    scd_status: str = "INIT"   # INIT | ONLINE | OFFLINE | DISABLED | WARMUP
    scd_src: str = "FEATHER_UART"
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
            self.scd_status = "INIT"
            self.scd_last_ok_mono = 0.0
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

    def record_scd_sample(
        self, ts_ms: int, co2: float, temp_c: float, rh: float, dew_c: float, note: str
    ) -> None:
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
                FrameRecord(
                    str(ts_ms), "SCD", SCD30_I2C_ADDR, f"0x{SCD30_I2C_ADDR:03X}", "0", "0", "0", "", note
                )
            )

    def record_scd_state(self, ts_ms: int, status: str, note: str, count_err: bool = False) -> None:
        with self.lock:
            self.scd_status = status
            if count_err:
                self.scd_err_count += 1
            self.scd_seq += 1
            self.raw_seq += 1
            self.raw_frames.append(
                FrameRecord(
                    str(ts_ms), "SCD", SCD30_I2C_ADDR, f"0x{SCD30_I2C_ADDR:03X}", "0", "0", "0", "", note
                )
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

            elif row_type == "SCD":
                kv = parse_kv_note(note)
                status_raw = kv.get("status", "").strip().upper()
                src_val = kv.get("src", "").strip()
                if src_val:
                    self.scd_src = src_val

                co2 = try_parse_float(kv, "co2_ppm")
                if co2 is None:
                    co2 = try_parse_float(kv, "co2")
                co2 = _finite_in_range(co2, 0.0, 40000.0)

                temp_c = try_parse_float(kv, "temp_c")
                if temp_c is None:
                    temp_c = try_parse_float(kv, "temp")
                temp_c = _finite_in_range(temp_c, -40.0, 85.0)

                rh = try_parse_float(kv, "rh_pct")
                if rh is None:
                    rh = try_parse_float(kv, "rh")
                rh = _finite_in_range(rh, 0.0, 100.0)

                dp_c = try_parse_float(kv, "dp_c")
                if dp_c is None:
                    dp_c = try_parse_float(kv, "dew_c")
                dp_c = _finite_in_range(dp_c, -80.0, 85.0)
                if dp_c is None and temp_c is not None and rh is not None:
                    dp_c = calc_dew_point_c(temp_c, rh)

                has_sample = (co2 is not None) or (temp_c is not None) or (rh is not None)
                if status_raw in ("OFFLINE", "READ_ERR", "ERR", "ERROR", "FAIL", "TIMEOUT", "CRC_ERR"):
                    self.scd_status = "OFFLINE"
                    self.scd_err_count += 1
                elif has_sample:
                    self.scd_status = "ONLINE"
                    if co2 is not None:
                        self.scd_co2_ppm = co2
                        self.scd_history_co2.append(co2)
                    if temp_c is not None:
                        self.scd_temp_c = temp_c
                    if rh is not None:
                        self.scd_rh_pct = rh
                        self.scd_history_rh.append(rh)
                    if dp_c is not None:
                        self.scd_dew_c = dp_c
                    self.scd_last_ok_mono = now_mono
                elif status_raw:
                    self.scd_status = status_raw

                self.scd_seq += 1
                self.raw_seq += 1
                self.raw_frames.append(
                    FrameRecord(ts_ms, row_type, can_id, id_str, ext, rtr, dlc, data_hex, note)
                )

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
