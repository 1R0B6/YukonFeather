#!/usr/bin/env python3
"""
hud_tabs.py
Consolidated 7" (800x480) HUD tab views (optimized for Raspberry Pi 3):
  - DecodedTab (Tab 1): Power Mode, RPM, Coolant (°F primary / °C secondary),
                        Voltage (INA vs 0x12A*), VIN, Fuel scan, SW-CAN note,
                        correlated & bench frames
  - SensorsTab (Tab 2): Unified Adafruit sensor + GPS dashboard on one screen:
                        Top    : SCD-30 (CO2, %RH, Temp & Dew Pt °F/°C, status/errors)
                                 and INA228 (Bus V, Current + bar, Power, Shunt mV,
                                 Energy, Die Temp °F/°C, Alert D9, Reset button)
                        Middle : LSM6DSOX + LIS3MDL (G-force bubble + Z bar + ax/ay/az,
                                 compact gyro bars + IMU Temp °F/°C + INT1/INT2 counters,
                                 compass bezel + mx/my/mz + mag status)
                        Bottom : Ultimate GPS Breakout V3 (Lat/Lon, Speed, Course +
                                 cardinal, Altitude ft/m, UTC date/time, En/Fix/q/Sats/HDOP,
                                 Toggle GPS button)
  - FuelIntTab (Tab 3): 0x3Fx fuel candidate scan (with Sweep Now button & sweep readout)
                        and hardware interrupt event log (D6 | D9 | D12)
  - RawCanTab  (Tab 4): Throttled, run-batched color-coded raw CAN/SYS/STAT/SCD stream
  - VersionTab (Tab 5): Logger version, YukonFeather FW version, log target, module matrix

All temperatures across DecodedTab and SensorsTab emphasize Fahrenheit (°F)
with Celsius (°C) displayed smaller directly beneath.

Version: V0.1.2.2
"""

from __future__ import annotations

import math
import time
from typing import TYPE_CHECKING, Optional

from config import (
    ACCENT_AMBER,
    ACCENT_BLUE,
    ACCENT_CYAN,
    ACCENT_GREEN,
    ACCENT_MINT,
    ACCENT_RED,
    ACCENT_YELLOW,
    BENCH_IDS,
    BG_BAR,
    BG_CARD,
    BG_MAIN,
    BG_WELL,
    BORDER_SUBTLE,
    FG_DIM,
    FG_MUTED,
    FG_TEXT,
    RAW_CAN_BUFFER_SIZE,
    RAW_CAN_REFRESH_MS,
    STALE_SIGNAL_SEC,
)
from hud_widgets import (
    format_raw_line,
    make_card,
    make_pill,
    record_matches,
    set_item_cached,
    set_widget_cached,
)

if TYPE_CHECKING:
    from logger_controller import LoggerController
    from telemetry_state import TelemetryState

__version__ = "0.1.2.2"
VERSION_TAG = "V0.1.2.2"

_DIVIDER_STRONG = "#384A63"
_CARDINALS = (
    "N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
    "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW",
)


def _c_to_f(temp_c: float) -> float:
    return temp_c * 9.0 / 5.0 + 32.0


def _temp_alert_color(temp_c: float, default_color: str = ACCENT_CYAN) -> str:
    if temp_c >= 85.0:
        return ACCENT_RED
    if temp_c >= 60.0:
        return ACCENT_AMBER
    return default_color


def _deg_to_cardinal(deg: float) -> str:
    return _CARDINALS[int((deg % 360.0 + 11.25) // 22.5) % 16]


def _split_gps_utc(utc_str: str) -> tuple[str, str]:
    """Splits ISO UTC timestamp into (time_part, date_part) for compact display."""
    if not utc_str or utc_str == "—":
        return "—", "UTC"
    if "T" in utc_str:
        date_part, time_part = utc_str.split("T", 1)
        return time_part, date_part
    return utc_str, "UTC"


def _batch_tagged_runs(frames) -> list[str]:
    """Groups consecutive frames with identical row_type into (text, tag) pairs for 1 insert()."""
    args: list[str] = []
    cur_tag = None
    cur_buf: list[str] = []
    for fr in frames:
        line = format_raw_line(fr)
        if fr.row_type == cur_tag:
            cur_buf.append(line)
        else:
            if cur_tag is not None:
                args.append("".join(cur_buf))
                args.append(cur_tag)
            cur_tag = fr.row_type
            cur_buf = [line]
    if cur_tag is not None:
        args.append("".join(cur_buf))
        args.append(cur_tag)
    return args


# ---------------------------------------------------------------------------
# Tab 1: Decoded Yukon HS-CAN Signals
# ---------------------------------------------------------------------------
class DecodedTab:
    def __init__(self, parent) -> None:
        import tkinter as tk

        self._cache: dict = {}

        for c in range(4):
            parent.columnconfigure(c, weight=1, uniform="dec")
        parent.rowconfigure(0, weight=0, minsize=126)
        parent.rowconfigure(1, weight=0, minsize=84)
        parent.rowconfigure(2, weight=1)

        c_pwr, b_pwr = make_card(parent, "POWER MODE (0x1F1)", ACCENT_YELLOW)
        c_pwr.grid(row=0, column=0, sticky="nsew", padx=3, pady=3)
        self.lbl_pwr_val = tk.Label(
            b_pwr, text="—", bg=BG_CARD, fg=FG_MUTED,
            font=("DejaVu Sans", 14, "bold"), wraplength=172,
        )
        self.lbl_pwr_val.pack(expand=True, pady=(4, 0))
        self.lbl_pwr_sub = tk.Label(
            b_pwr, text="RStart: —  |  B7: —", bg=BG_CARD, fg=FG_MUTED,
            font=("DejaVu Sans Mono", 8),
        )
        self.lbl_pwr_sub.pack(pady=(0, 6))

        c_rpm, b_rpm = make_card(parent, "ENGINE RPM (0x0C9 B1:B2/4)", ACCENT_CYAN)
        c_rpm.grid(row=0, column=1, sticky="nsew", padx=3, pady=3)
        self.lbl_rpm_val = tk.Label(
            b_rpm, text="—", bg=BG_CARD, fg=ACCENT_CYAN,
            font=("DejaVu Sans", 23, "bold"),
        )
        self.lbl_rpm_val.pack(pady=(2, 0))
        self.rpm_bar = tk.Canvas(b_rpm, width=1, height=20, bg=BG_BAR, highlightthickness=0)
        self.rpm_bar.pack(fill="x", padx=10, pady=(4, 2))
        self.rpm_rect = self.rpm_bar.create_rectangle(0, 0, 0, 20, fill=ACCENT_CYAN, width=0)
        tk.Label(
            b_rpm, text="0         3k         6.5k", bg=BG_CARD, fg=FG_DIM,
            font=("DejaVu Sans Mono", 7),
        ).pack(pady=(0, 4))

        c_clt, b_clt = make_card(parent, "COOLANT (0x4C1 B2 - 40)", ACCENT_GREEN)
        c_clt.grid(row=0, column=2, sticky="nsew", padx=3, pady=3)
        self.lbl_clt_f = tk.Label(
            b_clt, text="— °F", bg=BG_CARD, fg=ACCENT_GREEN,
            font=("DejaVu Sans", 21, "bold"),
        )
        self.lbl_clt_f.pack(pady=(2, 0))
        self.lbl_clt_val = tk.Label(
            b_clt, text="— °C", bg=BG_CARD, fg=FG_MUTED, font=("DejaVu Sans", 9),
        )
        self.lbl_clt_val.pack()
        self.clt_bar = tk.Canvas(b_clt, width=1, height=16, bg=BG_BAR, highlightthickness=0)
        self.clt_bar.pack(fill="x", padx=10, pady=(4, 6))
        self.clt_rect = self.clt_bar.create_rectangle(0, 0, 0, 16, fill=ACCENT_GREEN, width=0)

        c_vlt, b_vlt = make_card(parent, "VOLTAGE (INA vs 0x12A*)", ACCENT_GREEN)
        c_vlt.grid(row=0, column=3, sticky="nsew", padx=3, pady=3)
        self.lbl_vlt_ina = tk.Label(
            b_vlt, text="INA  — V", bg=BG_CARD, fg=ACCENT_GREEN,
            font=("DejaVu Sans", 16, "bold"),
        )
        self.lbl_vlt_ina.pack(pady=(8, 2))
        self.lbl_vlt_can = tk.Label(
            b_vlt, text="0x12A*  — V", bg=BG_CARD, fg=ACCENT_YELLOW,
            font=("DejaVu Sans", 12, "bold"),
        )
        self.lbl_vlt_can.pack(pady=(0, 2))
        tk.Label(
            b_vlt, text="*B5 / 8 candidate scale", bg=BG_CARD, fg=FG_DIM,
            font=("DejaVu Sans", 7),
        ).pack()

        c_vin, b_vin = make_card(parent, "VIN — ASCII (0x514 + 0x4E1)", ACCENT_BLUE)
        c_vin.grid(row=1, column=0, columnspan=2, sticky="nsew", padx=3, pady=3)
        self.lbl_vin_full = tk.Label(
            b_vin, text="—", bg=BG_CARD, fg=FG_TEXT,
            font=("DejaVu Sans Mono", 15, "bold"),
        )
        self.lbl_vin_full.pack(pady=(4, 0))
        self.lbl_vin_parts = tk.Label(
            b_vin, text="0x514: —   |   0x4E1: —", bg=BG_CARD, fg=FG_MUTED,
            font=("DejaVu Sans Mono", 8),
        )
        self.lbl_vin_parts.pack(pady=(1, 4))

        c_fuel, b_fuel = make_card(parent, "FUEL LEVEL (UNMAPPED)", ACCENT_AMBER)
        c_fuel.grid(row=1, column=2, sticky="nsew", padx=3, pady=3)
        tk.Label(
            b_fuel, text="Scan 0x3Fx", bg=BG_CARD, fg=ACCENT_AMBER,
            font=("DejaVu Sans", 12, "bold"),
        ).pack(pady=(5, 0))
        self.lbl_fuel_sub = tk.Label(
            b_fuel, text="0x3F9*: —", bg=BG_CARD, fg=FG_MUTED,
            font=("DejaVu Sans Mono", 8),
        )
        self.lbl_fuel_sub.pack(pady=(2, 4))

        c_lock, b_lock = make_card(parent, "LOCK / UNLOCK", FG_DIM)
        c_lock.grid(row=1, column=3, sticky="nsew", padx=3, pady=3)
        tk.Label(
            b_lock, text="SW-CAN Only", bg=BG_CARD, fg=FG_MUTED,
            font=("DejaVu Sans", 12, "bold"),
        ).pack(pady=(6, 0))
        tk.Label(
            b_lock, text="Not on HS-CAN bus", bg=BG_CARD, fg=FG_DIM,
            font=("DejaVu Sans", 8),
        ).pack(pady=(2, 4))

        c_other, b_other = make_card(
            parent,
            "CORRELATED, HANDSHAKE & BENCH CAN FRAMES (● LIVE / ○ STALE)",
            BORDER_SUBTLE,
        )
        c_other.grid(row=2, column=0, columnspan=4, sticky="nsew", padx=3, pady=3)
        b_other.columnconfigure(0, weight=1, uniform="og")
        b_other.columnconfigure(1, weight=1, uniform="og")

        self.corr_rows: dict[int, tuple] = {}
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
            tk.Label(
                left_panel, text=label, bg=BG_CARD, fg=FG_MUTED,
                font=("DejaVu Sans Mono", 8), width=17, anchor="w",
            ).grid(row=r, column=1, sticky="w")
            val = tk.Label(left_panel, text="—", bg=BG_CARD, fg=FG_DIM, font=("DejaVu Sans Mono", 8), anchor="w")
            val.grid(row=r, column=2, sticky="w")
            self.corr_rows[cid] = (dot, val)

        right_panel = tk.Frame(b_other, bg=BG_CARD)
        right_panel.grid(row=0, column=1, sticky="nsew", padx=(6, 8), pady=4)
        self.bench_rows: dict[int, tuple] = {}
        for r, bid in enumerate(BENCH_IDS):
            dot = tk.Label(right_panel, text="○", bg=BG_CARD, fg=FG_DIM, font=("DejaVu Sans", 8))
            dot.grid(row=r, column=0, sticky="w", padx=(0, 4))
            tk.Label(
                right_panel, text=f"0x{bid:03X}  Bench", bg=BG_CARD, fg=FG_MUTED,
                font=("DejaVu Sans Mono", 8), width=14, anchor="w",
            ).grid(row=r, column=1, sticky="w")
            val = tk.Label(right_panel, text="—", bg=BG_CARD, fg=FG_DIM, font=("DejaVu Sans Mono", 8), anchor="w")
            val.grid(row=r, column=2, sticky="w")
            self.bench_rows[bid] = (dot, val)

    def update(self, snap: dict, now_mono: float) -> None:
        seen_ids = snap["seen_ids"]

        pwr_live = (0x1F1 in seen_ids and now_mono - seen_ids[0x1F1] < STALE_SIGNAL_SEC)
        set_widget_cached(
            self.lbl_pwr_val, self._cache, "pwr_val",
            text=snap["pwr_txt"],
            fg=snap["pwr_col"] if pwr_live else FG_DIM,
        )
        rs_act = snap["rs_act"]
        pwr_b7 = snap["pwr_b7"]
        rs_str = "ACTIVE" if rs_act else ("OFF" if rs_act is False else "—")
        set_widget_cached(
            self.lbl_pwr_sub, self._cache, "pwr_sub",
            text=f"RStart: {rs_str}  |  B7: {f'0x{pwr_b7:02X}' if pwr_b7 is not None else '—'}",
        )

        rpm = snap["rpm"]
        if rpm is not None:
            live = (0x0C9 in seen_ids and now_mono - seen_ids[0x0C9] < STALE_SIGNAL_SEC)
            set_widget_cached(
                self.lbl_rpm_val, self._cache, "rpm_val",
                text=f"{rpm:,.0f}", fg=ACCENT_CYAN if live else FG_DIM,
            )
            w = max(140, self.rpm_bar.winfo_width())
            frac = max(0.0, min(1.0, rpm / 6500.0))
            col = ACCENT_RED if rpm >= 5000 else (ACCENT_AMBER if rpm >= 4000 else ACCENT_CYAN)
            rw = round(frac * w)
            if self._cache.get("rpm_rw") != rw:
                self._cache["rpm_rw"] = rw
                self.rpm_bar.coords(self.rpm_rect, 0, 0, rw, 20)
            set_item_cached(self.rpm_bar, self.rpm_rect, self._cache, "rpm_fill", fill=col if live else FG_DIM)
        else:
            set_widget_cached(self.lbl_rpm_val, self._cache, "rpm_val", text="—", fg=FG_MUTED)
            if self._cache.get("rpm_rw") != 0:
                self._cache["rpm_rw"] = 0
                self.rpm_bar.coords(self.rpm_rect, 0, 0, 0, 20)

        clt_c = snap["clt_c"]
        if clt_c is not None:
            clt_f = _c_to_f(clt_c)
            col = ACCENT_RED if clt_c >= 105 else (ACCENT_GREEN if clt_c >= 70 else ACCENT_BLUE)
            set_widget_cached(self.lbl_clt_f, self._cache, "clt_f", text=f"{clt_f:.0f} °F", fg=col)
            set_widget_cached(self.lbl_clt_val, self._cache, "clt_val", text=f"{clt_c} °C")
            w = max(140, self.clt_bar.winfo_width())
            frac = max(0.0, min(1.0, (clt_c - 40.0) / 85.0))
            cw = round(frac * w)
            if self._cache.get("clt_cw") != cw:
                self._cache["clt_cw"] = cw
                self.clt_bar.coords(self.clt_rect, 0, 0, cw, 16)
            set_item_cached(self.clt_bar, self.clt_rect, self._cache, "clt_fill", fill=col)

        ina_v = snap["ina_v"]
        can_v = snap["can_v"]
        v_can_live = (0x12A in seen_ids and now_mono - seen_ids[0x12A] < STALE_SIGNAL_SEC)
        set_widget_cached(
            self.lbl_vlt_ina, self._cache, "vlt_ina",
            text=f"INA  {ina_v:.2f} V" if ina_v is not None else "INA  — V",
            fg=ACCENT_GREEN if snap["ina_online"] else FG_DIM,
        )
        set_widget_cached(
            self.lbl_vlt_can, self._cache, "vlt_can",
            text=f"0x12A*  {can_v:.2f} V" if can_v is not None else "0x12A*  — V",
            fg=ACCENT_YELLOW if v_can_live else FG_DIM,
        )

        vin_514 = snap["vin_514"]
        vin_4e1 = snap["vin_4e1"]
        set_widget_cached(
            self.lbl_vin_full, self._cache, "vin_full",
            text=f"{vin_514}{vin_4e1}" if (vin_514 or vin_4e1) else "—",
        )
        set_widget_cached(
            self.lbl_vin_parts, self._cache, "vin_parts",
            text=f"0x514: {vin_514 or '—'}   |   0x4E1: {vin_4e1 or '—'}",
        )

        cnt_3f9 = snap["cnt_3f9"]
        set_widget_cached(
            self.lbl_fuel_sub, self._cache, "fuel_sub",
            text=f"0x3F9* {cnt_3f9} ({snap['cnt_3f9_hex']})" if cnt_3f9 is not None else "0x3F9*: —",
        )

        b6_1ed = snap["b6_1ed"]
        corr_texts = {
            0x134: f"B2={snap['b2_134']}  [{snap['f_134']}]",
            0x191: snap["f_191"],
            0x1ED: f"{snap['f_1ed']} (B6:{f'0x{b6_1ed:02X}' if b6_1ed is not None else '—'})",
            0x1EF: snap["f_1ef"],
            0x3C1: snap["f_3c1"],
            0x3C9: snap["f_3c9"],
        }
        for cid, (dot, val) in self.corr_rows.items():
            live = (cid in seen_ids and now_mono - seen_ids[cid] < STALE_SIGNAL_SEC)
            set_widget_cached(dot, self._cache, f"cdot_{cid}", text="●" if live else "○", fg=ACCENT_GREEN if live else FG_DIM)
            set_widget_cached(val, self._cache, f"cval_{cid}", text=corr_texts[cid], fg=FG_TEXT if live else FG_DIM)

        bench = snap["bench"]
        for bid, (dot, val) in self.bench_rows.items():
            live = (bid in seen_ids and now_mono - seen_ids[bid] < STALE_SIGNAL_SEC)
            item = bench.get(bid)
            txt = f'{item[0]} "{item[1]}"' if (item and item[1]) else (item[0] if item else "—")
            set_widget_cached(dot, self._cache, f"bdot_{bid}", text="●" if live else "○", fg=ACCENT_CYAN if live else FG_DIM)
            set_widget_cached(val, self._cache, f"bval_{bid}", text=txt, fg=FG_TEXT if live else FG_DIM)


# ---------------------------------------------------------------------------
# Tab 2: Unified Adafruit Sensors + GPS (SCD-30 | INA228 | IMU/MAG | GPS)
# ---------------------------------------------------------------------------
def _make_grid_cell(parent, row: int, col: int, label: str, n_rows: int, n_cols: int, pad_top: int = 1):
    """Creates a high-contrast BG_WELL metric cell with 1 px BORDER_SUBTLE grid lines."""
    import tkinter as tk

    cell = tk.Frame(parent, bg=BG_WELL)
    cell.grid(
        row=row,
        column=col,
        sticky="nsew",
        padx=(0, 1 if col < n_cols - 1 else 0),
        pady=(0, 1 if row < n_rows - 1 else 0),
    )
    tk.Label(
        cell, text=label, bg=BG_WELL, fg=FG_MUTED,
        font=("DejaVu Sans", 6, "bold"), pady=0,
    ).pack(pady=(pad_top, 0))
    return cell


class SensorsTab:
    """
    Single-screen 800x480 dashboard grouping all Adafruit sensor & GPS telemetry:
      - Top Left  : SCD-30  (CO2, %RH, Temperature °F/°C, Dew Point °F/°C)
      - Top Right : INA228  (Bus V, Current ±A, Power, Shunt mV, Energy, Die Temp °F/°C, D9, Reset)
      - Middle    : LSM6DSOX + LIS3MDL (G-force bubble + Z bar + ax/ay/az,
                    gyro bars + IMU Temp °F/°C + INT1/INT2, compass + mx/my/mz + status)
      - Bottom    : Ultimate GPS Breakout V3 (Lat/Lon, Speed, Course + cardinal,
                    Altitude ft/m, UTC date/time, En/Fix/q/Sats/HDOP, Toggle GPS button)
    """

    def __init__(self, parent, controller: LoggerController) -> None:
        import tkinter as tk

        self._cache: dict = {}
        self._last_scd_sig = None
        self._last_ina_sig = None
        self._last_imu_sig = None
        self._last_mag_sig = None
        self._last_gps_sig = None

        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(0, weight=37, minsize=140)
        parent.rowconfigure(1, weight=0, minsize=1)
        parent.rowconfigure(2, weight=40, minsize=152)
        parent.rowconfigure(3, weight=0, minsize=1)
        parent.rowconfigure(4, weight=23, minsize=78)

        # ===================================================================
        # TOP ROW: SCD-30 (Left, 43%) | Divider | INA228 (Right, 57%)
        # ===================================================================
        top_row = tk.Frame(parent, bg=BG_MAIN)
        top_row.grid(row=0, column=0, sticky="nsew", padx=2, pady=(2, 1))
        top_row.columnconfigure(0, weight=43, uniform="sen_top")
        top_row.columnconfigure(1, weight=0, minsize=1)
        top_row.columnconfigure(2, weight=57, uniform="sen_top")
        top_row.rowconfigure(0, weight=1)

        # --- SCD-30 Card ---
        scd_card = tk.Frame(
            top_row, bg=BG_CARD, highlightbackground=BORDER_SUBTLE, highlightthickness=1
        )
        scd_card.grid(row=0, column=0, sticky="nsew", padx=(1, 3))
        tk.Frame(scd_card, bg=ACCENT_MINT, height=2).pack(fill="x", side="top")

        scd_hdr = tk.Frame(scd_card, bg=BG_CARD, height=24)
        scd_hdr.pack(fill="x")
        scd_hdr.pack_propagate(False)
        tk.Label(
            scd_hdr, text="SCD-30", bg=BG_CARD, fg=ACCENT_MINT,
            font=("DejaVu Sans", 8, "bold"), pady=0,
        ).pack(side="left", padx=(8, 3))
        tk.Label(
            scd_hdr, text="• CO₂ & CABIN", bg=BG_CARD, fg=FG_MUTED,
            font=("DejaVu Sans", 8, "bold"), pady=0,
        ).pack(side="left")
        tk.Label(
            scd_hdr, text="UART", bg=BG_CARD, fg=FG_DIM,
            font=("DejaVu Sans Mono", 6, "bold"), pady=0,
        ).pack(side="left", padx=(5, 0))
        self.lbl_scd_pill = make_pill(scd_hdr, "INIT", "#1B2838", ACCENT_CYAN)
        self.lbl_scd_pill.configure(pady=1)
        self.lbl_scd_pill.pack(side="right", padx=(3, 6), pady=3)
        self.lbl_scd_err = tk.Label(
            scd_hdr, text="ERR:0", bg=BG_CARD, fg=FG_DIM,
            font=("DejaVu Sans Mono", 7, "bold"), pady=0,
        )
        self.lbl_scd_err.pack(side="right", padx=(0, 3))

        tk.Frame(scd_card, bg=BORDER_SUBTLE, height=1).pack(fill="x")

        scd_grid = tk.Frame(scd_card, bg=BORDER_SUBTLE)
        scd_grid.pack(fill="both", expand=True)
        for c in range(2):
            scd_grid.columnconfigure(c, weight=1, uniform="scd_c")
        for r in range(2):
            scd_grid.rowconfigure(r, weight=1, uniform="scd_r")

        # (0,0) CO2
        cell_co2 = _make_grid_cell(scd_grid, 0, 0, "CO₂ LEVEL", 2, 2, pad_top=1)
        self.lbl_scd_co2 = tk.Label(
            cell_co2, text="— ppm", bg=BG_WELL, fg=FG_MUTED,
            font=("DejaVu Sans", 13, "bold"), pady=0,
        )
        self.lbl_scd_co2.pack(expand=True)
        self.co2_bar_cv = tk.Canvas(cell_co2, width=1, height=4, bg=BG_BAR, highlightthickness=0)
        self.co2_bar_cv.pack(fill="x", padx=12, pady=0)
        self.co2_bar_rect = self.co2_bar_cv.create_rectangle(0, 0, 0, 4, fill=ACCENT_GREEN, width=0)
        self.lbl_scd_qual = tk.Label(
            cell_co2, text="INIT", bg=BG_WELL, fg=FG_DIM,
            font=("DejaVu Sans", 6, "bold"), pady=0,
        )
        self.lbl_scd_qual.pack(pady=(0, 1))

        # (0,1) Humidity
        cell_rh = _make_grid_cell(scd_grid, 0, 1, "HUMIDITY", 2, 2, pad_top=1)
        self.lbl_scd_rh = tk.Label(
            cell_rh, text="— %RH", bg=BG_WELL, fg=FG_MUTED,
            font=("DejaVu Sans", 13, "bold"), pady=0,
        )
        self.lbl_scd_rh.pack(expand=True)
        self.rh_bar_cv = tk.Canvas(cell_rh, width=1, height=4, bg=BG_BAR, highlightthickness=0)
        self.rh_bar_cv.pack(fill="x", padx=12, pady=0)
        self.rh_bar_rect = self.rh_bar_cv.create_rectangle(0, 0, 0, 4, fill=ACCENT_BLUE, width=0)
        self.lbl_scd_rh_sub = tk.Label(
            cell_rh, text="—", bg=BG_WELL, fg=FG_DIM,
            font=("DejaVu Sans", 6, "bold"), pady=0,
        )
        self.lbl_scd_rh_sub.pack(pady=(0, 1))

        # (1,0) Temperature (°F primary, °C smaller beneath)
        cell_t = _make_grid_cell(scd_grid, 1, 0, "TEMPERATURE", 2, 2, pad_top=1)
        self.lbl_scd_tf = tk.Label(
            cell_t, text="— °F", bg=BG_WELL, fg=ACCENT_CYAN,
            font=("DejaVu Sans", 13, "bold"), pady=0,
        )
        self.lbl_scd_tf.pack(expand=True)
        self.lbl_scd_tc = tk.Label(
            cell_t, text="— °C", bg=BG_WELL, fg=FG_MUTED,
            font=("DejaVu Sans", 7), pady=0,
        )
        self.lbl_scd_tc.pack(pady=(0, 1))

        # (1,1) Dew Point (°F primary, °C smaller beneath)
        cell_dp = _make_grid_cell(scd_grid, 1, 1, "DEW POINT", 2, 2, pad_top=1)
        self.lbl_scd_dpf = tk.Label(
            cell_dp, text="— °F", bg=BG_WELL, fg=ACCENT_BLUE,
            font=("DejaVu Sans", 13, "bold"), pady=0,
        )
        self.lbl_scd_dpf.pack(expand=True)
        self.lbl_scd_dpc = tk.Label(
            cell_dp, text="— °C", bg=BG_WELL, fg=FG_MUTED,
            font=("DejaVu Sans", 7), pady=0,
        )
        self.lbl_scd_dpc.pack(pady=(0, 1))

        # --- Vertical divider between SCD-30 and INA228 ---
        tk.Frame(top_row, bg=_DIVIDER_STRONG, width=1).grid(row=0, column=1, sticky="ns", pady=3)

        # --- INA228 Card ---
        ina_card = tk.Frame(
            top_row, bg=BG_CARD, highlightbackground=BORDER_SUBTLE, highlightthickness=1
        )
        ina_card.grid(row=0, column=2, sticky="nsew", padx=(3, 1))
        tk.Frame(ina_card, bg=ACCENT_GREEN, height=2).pack(fill="x", side="top")

        ina_hdr = tk.Frame(ina_card, bg=BG_CARD, height=24)
        ina_hdr.pack(fill="x")
        ina_hdr.pack_propagate(False)
        tk.Label(
            ina_hdr, text="INA228", bg=BG_CARD, fg=ACCENT_GREEN,
            font=("DejaVu Sans", 8, "bold"), pady=0,
        ).pack(side="left", padx=(8, 3))
        tk.Label(
            ina_hdr, text="• POWER & BUS", bg=BG_CARD, fg=FG_MUTED,
            font=("DejaVu Sans", 8, "bold"), pady=0,
        ).pack(side="left")

        self.btn_ina_reset = tk.Button(
            ina_hdr, text="Reset (r)", bg="#263547", fg=FG_TEXT,
            activebackground="#364B63", activeforeground=FG_TEXT,
            relief="flat", bd=0, highlightthickness=0,
            font=("DejaVu Sans", 7, "bold"),
            padx=7, pady=1, command=lambda: controller.queue_command("r"),
        )
        self.btn_ina_reset.pack(side="right", padx=(3, 6), pady=3)
        self.lbl_ina_pill = make_pill(ina_hdr, "OFFLINE", "#331A1D", ACCENT_RED)
        self.lbl_ina_pill.configure(pady=1)
        self.lbl_ina_pill.pack(side="right", padx=2, pady=3)
        self.lbl_ina_alrt = make_pill(ina_hdr, "D9 OK", "#1E2530", FG_DIM)
        self.lbl_ina_alrt.configure(pady=1)
        self.lbl_ina_alrt.pack(side="right", padx=2, pady=3)

        tk.Frame(ina_card, bg=BORDER_SUBTLE, height=1).pack(fill="x")

        ina_grid = tk.Frame(ina_card, bg=BORDER_SUBTLE)
        ina_grid.pack(fill="both", expand=True)
        for c in range(3):
            ina_grid.columnconfigure(c, weight=1, uniform="ina_c")
        for r in range(2):
            ina_grid.rowconfigure(r, weight=1, uniform="ina_r")

        # (0,0) Bus Voltage
        cell_v = _make_grid_cell(ina_grid, 0, 0, "BUS VOLTAGE", 2, 3, pad_top=1)
        self.lbl_ina_v = tk.Label(
            cell_v, text="— V", bg=BG_WELL, fg=FG_MUTED,
            font=("DejaVu Sans", 13, "bold"), pady=0,
        )
        self.lbl_ina_v.pack(expand=True)
        self.lbl_ina_vsub = tk.Label(
            cell_v, text="WAITING", bg=BG_WELL, fg=FG_DIM,
            font=("DejaVu Sans", 6, "bold"), pady=0,
        )
        self.lbl_ina_vsub.pack(pady=(0, 1))

        # (0,1) Current + bidirectional bar (-10A .. +10A)
        cell_i = _make_grid_cell(ina_grid, 0, 1, "CURRENT", 2, 3, pad_top=1)
        self.lbl_ina_curr = tk.Label(
            cell_i, text="— A", bg=BG_WELL, fg=FG_MUTED,
            font=("DejaVu Sans", 13, "bold"), pady=0,
        )
        self.lbl_ina_curr.pack(expand=True)
        self.curr_bar_cv = tk.Canvas(cell_i, width=1, height=5, bg=BG_BAR, highlightthickness=0)
        self.curr_bar_cv.pack(fill="x", padx=10, pady=0)
        self.curr_bar_rect = self.curr_bar_cv.create_rectangle(0, 1, 0, 4, fill=ACCENT_CYAN, width=0)
        self.curr_bar_mid = self.curr_bar_cv.create_line(0, 0, 0, 5, fill=FG_MUTED, width=1)
        tk.Label(
            cell_i, text="-10A      0      +10A", bg=BG_WELL, fg=FG_DIM,
            font=("DejaVu Sans Mono", 6), pady=0,
        ).pack(pady=(0, 1))

        # (0,2) Power
        cell_p = _make_grid_cell(ina_grid, 0, 2, "POWER", 2, 3, pad_top=1)
        self.lbl_ina_pow = tk.Label(
            cell_p, text="— W", bg=BG_WELL, fg=FG_MUTED,
            font=("DejaVu Sans", 13, "bold"), pady=0,
        )
        self.lbl_ina_pow.pack(expand=True)
        tk.Label(
            cell_p, text="INSTANT", bg=BG_WELL, fg=FG_DIM,
            font=("DejaVu Sans", 6, "bold"), pady=0,
        ).pack(pady=(0, 1))

        # (1,0) Shunt mV
        cell_sh = _make_grid_cell(ina_grid, 1, 0, "SHUNT DROP", 2, 3, pad_top=1)
        self.lbl_ina_shunt = tk.Label(
            cell_sh, text="— mV", bg=BG_WELL, fg=FG_MUTED,
            font=("DejaVu Sans", 12, "bold"), pady=0,
        )
        self.lbl_ina_shunt.pack(expand=True)
        tk.Label(
            cell_sh, text="SENSE mV", bg=BG_WELL, fg=FG_DIM,
            font=("DejaVu Sans", 6, "bold"), pady=0,
        ).pack(pady=(0, 1))

        # (1,1) Energy
        cell_en = _make_grid_cell(ina_grid, 1, 1, "ENERGY", 2, 3, pad_top=1)
        self.lbl_ina_en = tk.Label(
            cell_en, text="— J", bg=BG_WELL, fg=FG_MUTED,
            font=("DejaVu Sans", 12, "bold"), pady=0,
        )
        self.lbl_ina_en.pack(expand=True)
        tk.Label(
            cell_en, text="ACCUMULATED", bg=BG_WELL, fg=FG_DIM,
            font=("DejaVu Sans", 6, "bold"), pady=0,
        ).pack(pady=(0, 1))

        # (1,2) Die Temp (°F primary, °C smaller beneath)
        cell_die = _make_grid_cell(ina_grid, 1, 2, "DIE TEMP", 2, 3, pad_top=1)
        self.lbl_ina_dief = tk.Label(
            cell_die, text="— °F", bg=BG_WELL, fg=FG_MUTED,
            font=("DejaVu Sans", 13, "bold"), pady=0,
        )
        self.lbl_ina_dief.pack(expand=True)
        self.lbl_ina_diec = tk.Label(
            cell_die, text="— °C", bg=BG_WELL, fg=FG_MUTED,
            font=("DejaVu Sans", 7), pady=0,
        )
        self.lbl_ina_diec.pack(pady=(0, 1))

        # ===================================================================
        # HORIZONTAL DIVIDER between Top (Env/Power) & Middle (IMU/Mag)
        # ===================================================================
        tk.Frame(parent, bg=_DIVIDER_STRONG, height=1).grid(
            row=1, column=0, sticky="ew", padx=6, pady=1
        )

        # ===================================================================
        # MIDDLE ROW: LSM6DSOX + LIS3MDL (Full Width)
        # ===================================================================
        imu_card = tk.Frame(
            parent, bg=BG_CARD, highlightbackground=BORDER_SUBTLE, highlightthickness=1
        )
        imu_card.grid(row=2, column=0, sticky="nsew", padx=3, pady=1)

        # Split accent strip: Cyan (LSM6DSOX) | Yellow (LIS3MDL)
        accent_bar = tk.Frame(imu_card, height=2, bg=BG_CARD)
        accent_bar.pack(fill="x", side="top")
        accent_bar.columnconfigure(0, weight=64, uniform="acc_top")
        accent_bar.columnconfigure(1, weight=36, uniform="acc_top")
        tk.Frame(accent_bar, bg=ACCENT_CYAN, height=2).grid(row=0, column=0, sticky="ew")
        tk.Frame(accent_bar, bg=ACCENT_YELLOW, height=2).grid(row=0, column=1, sticky="ew")

        imu_hdr = tk.Frame(imu_card, bg=BG_CARD, height=22)
        imu_hdr.pack(fill="x")
        imu_hdr.pack_propagate(False)
        tk.Label(
            imu_hdr, text="LSM6DSOX", bg=BG_CARD, fg=ACCENT_CYAN,
            font=("DejaVu Sans", 8, "bold"), pady=0,
        ).pack(side="left", padx=(8, 0))
        tk.Label(
            imu_hdr, text=" + ", bg=BG_CARD, fg=FG_DIM,
            font=("DejaVu Sans", 8, "bold"), pady=0,
        ).pack(side="left")
        tk.Label(
            imu_hdr, text="LIS3MDL", bg=BG_CARD, fg=ACCENT_YELLOW,
            font=("DejaVu Sans", 8, "bold"), pady=0,
        ).pack(side="left")
        tk.Label(
            imu_hdr, text="  •  6-DoF IMU & 3-AXIS MAGNETOMETER", bg=BG_CARD, fg=FG_MUTED,
            font=("DejaVu Sans", 8, "bold"), pady=0,
        ).pack(side="left")

        self.lbl_mag_pill = make_pill(imu_hdr, "○ MAG", "#1E2530", FG_DIM)
        self.lbl_mag_pill.configure(pady=1)
        self.lbl_mag_pill.pack(side="right", padx=(2, 6), pady=2)
        self.lbl_imu_pill = make_pill(imu_hdr, "○ IMU", "#1E2530", FG_DIM)
        self.lbl_imu_pill.configure(pady=1)
        self.lbl_imu_pill.pack(side="right", padx=2, pady=2)

        tk.Frame(imu_card, bg=BORDER_SUBTLE, height=1).pack(fill="x")

        imu_body = tk.Frame(imu_card, bg=BG_WELL)
        imu_body.pack(fill="both", expand=True)
        imu_body.columnconfigure(0, weight=35, uniform="imu_z")   # Accel bubble + XYZ
        imu_body.columnconfigure(1, weight=0, minsize=1)          # Inner divider
        imu_body.columnconfigure(2, weight=29, uniform="imu_z")   # Gyro + IMU Temp + INT
        imu_body.columnconfigure(3, weight=0, minsize=2)          # Chip divider (LSM6DSOX | LIS3MDL)
        imu_body.columnconfigure(4, weight=36, uniform="imu_z")   # LIS3MDL compass + mXYZ
        imu_body.rowconfigure(0, weight=1)

        # --- Zone 0: LSM6DSOX Accelerometer G-Force Bubble + Z-Bar + XYZ ---
        z_acc = tk.Frame(imu_body, bg=BG_WELL)
        z_acc.grid(row=0, column=0, sticky="nsew")

        acc_sub = tk.Frame(z_acc, bg=BG_WELL)
        acc_sub.pack(fill="x", padx=8, pady=(1, 0))
        tk.Label(
            acc_sub, text="ACCEL G-FORCE", bg=BG_WELL, fg=FG_MUTED,
            font=("DejaVu Sans", 6, "bold"), pady=0,
        ).pack(side="left")
        tk.Label(
            acc_sub, text="±2g", bg=BG_WELL, fg=FG_DIM,
            font=("DejaVu Sans Mono", 6), pady=0,
        ).pack(side="right")

        acc_mid = tk.Frame(z_acc, bg=BG_WELL)
        acc_mid.pack(fill="both", expand=True, padx=(4, 6), pady=(0, 1))

        self.acc_cv = tk.Canvas(acc_mid, width=152, height=110, bg=BG_WELL, highlightthickness=0)
        self.acc_cv.pack(side="left", anchor="center")
        self.acc_cx, self.acc_cy, self.acc_r = 58, 55, 44
        self.acc_z_span = 40.0
        cx, cy, r = self.acc_cx, self.acc_cy, self.acc_r
        self.acc_cv.create_oval(cx - r, cy - r, cx + r, cy + r, outline="#304054", width=2)
        self.acc_cv.create_oval(cx - r // 2, cy - r // 2, cx + r // 2, cy + r // 2, outline="#1F2A38")
        self.acc_cv.create_line(cx - r, cy, cx + r, cy, fill="#1F2A38")
        self.acc_cv.create_line(cx, cy - r, cx, cy + r, fill="#1F2A38")
        self.acc_cv.create_text(cx + r - 9, cy - 7, text="+X", fill=FG_MUTED, font=("DejaVu Sans Mono", 6))
        self.acc_cv.create_text(cx + 9, cy - r + 8, text="+Y", fill=FG_MUTED, font=("DejaVu Sans Mono", 6))
        self.acc_cv.create_text(cx, cy + r - 7, text="±2g", fill=FG_DIM, font=("DejaVu Sans Mono", 6))
        self.acc_dot = self.acc_cv.create_oval(cx - 6, cy - 6, cx + 6, cy + 6, fill=ACCENT_CYAN, outline="white", width=1)

        # Z-axis bar (symmetric around cy=55, span +/-40 px)
        self.acc_cv.create_text(134, 8, text="Z", fill=FG_MUTED, font=("DejaVu Sans Mono", 7, "bold"))
        self.acc_cv.create_rectangle(128, 15, 140, 95, fill=BG_BAR, outline="")
        self.acc_cv.create_line(125, cy, 143, cy, fill=FG_MUTED)
        self.az_rect = self.acc_cv.create_rectangle(129, cy, 139, cy, fill=ACCENT_AMBER, width=0)
        self.acc_cv.create_text(134, 103, text="±2g", fill=FG_DIM, font=("DejaVu Sans Mono", 6))

        acc_nums = tk.Frame(acc_mid, bg=BG_WELL)
        acc_nums.pack(side="right", fill="y", padx=(2, 2), pady=1)
        tk.Label(
            acc_nums, text="m/s²", bg=BG_WELL, fg=FG_DIM,
            font=("DejaVu Sans Mono", 6), anchor="e", pady=0,
        ).pack(fill="x", pady=(1, 1))
        self.lbl_ax = self._make_axis_row(acc_nums, "AX", ACCENT_CYAN, tk)
        self.lbl_ay = self._make_axis_row(acc_nums, "AY", ACCENT_CYAN, tk)
        self.lbl_az = self._make_axis_row(acc_nums, "AZ", ACCENT_AMBER, tk)
        tk.Frame(acc_nums, bg=BORDER_SUBTLE, height=1).pack(fill="x", pady=(2, 2))
        gtot_row = tk.Frame(acc_nums, bg=BG_WELL)
        gtot_row.pack(fill="x")
        tk.Label(gtot_row, text="|G|", bg=BG_WELL, fg=FG_DIM, font=("DejaVu Sans Mono", 7, "bold"), pady=0).pack(side="left")
        self.lbl_gtot = tk.Label(
            gtot_row, text="0.00 g", bg=BG_WELL, fg=FG_TEXT,
            font=("DejaVu Sans Mono", 8, "bold"), pady=0,
        )
        self.lbl_gtot.pack(side="right", padx=(4, 0))

        # Inner divider (Accel | Gyro/Temp/INT)
        tk.Frame(imu_body, bg=BORDER_SUBTLE, width=1).grid(row=0, column=1, sticky="ns", pady=3)

        # --- Zone 1: LSM6DSOX Gyro Bars + IMU Temp (°F/°C) + INT1/INT2 ---
        z_mid = tk.Frame(imu_body, bg=BG_WELL)
        z_mid.grid(row=0, column=2, sticky="nsew")
        z_mid.columnconfigure(0, weight=1)
        z_mid.rowconfigure(0, weight=0)
        z_mid.rowconfigure(1, weight=0)
        z_mid.rowconfigure(2, weight=0, minsize=1)
        z_mid.rowconfigure(3, weight=1)

        gyr_sub = tk.Frame(z_mid, bg=BG_WELL)
        gyr_sub.grid(row=0, column=0, sticky="ew", padx=8, pady=(1, 0))
        tk.Label(
            gyr_sub, text="GYROSCOPE", bg=BG_WELL, fg=FG_MUTED,
            font=("DejaVu Sans", 6, "bold"), pady=0,
        ).pack(side="left")
        tk.Label(
            gyr_sub, text="±250 °/s", bg=BG_WELL, fg=FG_DIM,
            font=("DejaVu Sans Mono", 6), pady=0,
        ).pack(side="right")

        self.gyr_cv = tk.Canvas(z_mid, width=198, height=54, bg=BG_WELL, highlightthickness=0)
        self.gyr_cv.grid(row=1, column=0, padx=4, pady=(0, 1))
        self._gyr_mid_x = 76
        self._gyr_max_span = 46
        self._gyr_bars: list[int] = []
        self._gyr_vals: list[int] = []
        for idx, (label, col) in enumerate((("GX", ACCENT_CYAN), ("GY", ACCENT_GREEN), ("GZ", ACCENT_AMBER))):
            yc = 9 + idx * 18
            self.gyr_cv.create_text(
                6, yc, text=label, anchor="w", fill=FG_MUTED,
                font=("DejaVu Sans Mono", 8, "bold"),
            )
            self.gyr_cv.create_rectangle(28, yc - 4, 124, yc + 4, fill=BG_BAR, outline="")
            bid = self.gyr_cv.create_rectangle(
                self._gyr_mid_x, yc - 3, self._gyr_mid_x, yc + 3, fill=col, outline=""
            )
            self.gyr_cv.create_line(self._gyr_mid_x, yc - 6, self._gyr_mid_x, yc + 6, fill=FG_MUTED)
            vid = self.gyr_cv.create_text(
                194, yc, text="+0.0", anchor="e", fill=FG_TEXT,
                font=("DejaVu Sans Mono", 8, "bold"),
            )
            self._gyr_bars.append(bid)
            self._gyr_vals.append(vid)

        # Horizontal divider between Gyro & Temp/INT
        tk.Frame(z_mid, bg=BORDER_SUBTLE, height=1).grid(row=2, column=0, sticky="ew", padx=6)

        mid_bot = tk.Frame(z_mid, bg=BORDER_SUBTLE)
        mid_bot.grid(row=3, column=0, sticky="nsew")
        mid_bot.columnconfigure(0, weight=1, uniform="mb")
        mid_bot.columnconfigure(1, weight=1, uniform="mb")
        mid_bot.rowconfigure(0, weight=1)

        # IMU Temp (°F primary, °C smaller beneath)
        f_it = tk.Frame(mid_bot, bg=BG_WELL)
        f_it.grid(row=0, column=0, sticky="nsew", padx=(0, 1))
        tk.Label(
            f_it, text="IMU TEMP", bg=BG_WELL, fg=FG_MUTED,
            font=("DejaVu Sans", 6, "bold"), pady=0,
        ).pack(pady=(2, 0))
        self.lbl_imu_tf = tk.Label(
            f_it, text="— °F", bg=BG_WELL, fg=ACCENT_CYAN,
            font=("DejaVu Sans", 12, "bold"), pady=0,
        )
        self.lbl_imu_tf.pack(expand=True)
        self.lbl_imu_tc = tk.Label(
            f_it, text="— °C", bg=BG_WELL, fg=FG_MUTED,
            font=("DejaVu Sans", 7), pady=0,
        )
        self.lbl_imu_tc.pack(pady=(0, 2))

        # Hardware Interrupts (INT1 / INT2)
        f_int = tk.Frame(mid_bot, bg=BG_WELL)
        f_int.grid(row=0, column=1, sticky="nsew")
        tk.Label(
            f_int, text="INTERRUPTS", bg=BG_WELL, fg=FG_MUTED,
            font=("DejaVu Sans", 6, "bold"), pady=0,
        ).pack(pady=(2, 0))
        r1 = tk.Frame(f_int, bg=BG_WELL)
        r1.pack(fill="x", padx=8, pady=0)
        tk.Label(r1, text="INT1", bg=BG_WELL, fg=FG_DIM, font=("DejaVu Sans Mono", 7, "bold"), pady=0).pack(side="left")
        self.lbl_int1 = tk.Label(r1, text="0", bg=BG_WELL, fg=ACCENT_YELLOW, font=("DejaVu Sans Mono", 8, "bold"), pady=0)
        self.lbl_int1.pack(side="right")
        r2 = tk.Frame(f_int, bg=BG_WELL)
        r2.pack(fill="x", padx=8, pady=0)
        tk.Label(r2, text="INT2", bg=BG_WELL, fg=FG_DIM, font=("DejaVu Sans Mono", 7, "bold"), pady=0).pack(side="left")
        self.lbl_int2 = tk.Label(r2, text="0", bg=BG_WELL, fg=ACCENT_GREEN, font=("DejaVu Sans Mono", 8, "bold"), pady=0)
        self.lbl_int2.pack(side="right")
        tk.Label(
            f_int, text="Wakes / DRDY", bg=BG_WELL, fg=FG_DIM,
            font=("DejaVu Sans", 6), pady=0,
        ).pack(pady=(0, 1))

        # Stronger 2px chip boundary divider (LSM6DSOX | LIS3MDL)
        tk.Frame(imu_body, bg=_DIVIDER_STRONG, width=2).grid(row=0, column=3, sticky="ns")

        # --- Zone 2: LIS3MDL Magnetometer Compass + mX/mY/mZ + Status ---
        z_mag = tk.Frame(imu_body, bg=BG_WELL)
        z_mag.grid(row=0, column=4, sticky="nsew")

        mag_sub = tk.Frame(z_mag, bg=BG_WELL)
        mag_sub.pack(fill="x", padx=8, pady=(1, 0))
        tk.Label(
            mag_sub, text="COMPASS / MAG", bg=BG_WELL, fg=ACCENT_YELLOW,
            font=("DejaVu Sans", 6, "bold"), pady=0,
        ).pack(side="left")
        tk.Label(
            mag_sub, text="LIS3MDL", bg=BG_WELL, fg=FG_DIM,
            font=("DejaVu Sans Mono", 6), pady=0,
        ).pack(side="right")

        mag_mid = tk.Frame(z_mag, bg=BG_WELL)
        mag_mid.pack(fill="both", expand=True, padx=(4, 6), pady=(0, 1))

        self.mag_cv = tk.Canvas(mag_mid, width=136, height=110, bg=BG_WELL, highlightthickness=0)
        self.mag_cv.pack(side="left", anchor="center")
        self.mcx, self.mcy, self.mr = 68, 55, 44
        mcx, mcy, mr = self.mcx, self.mcy, self.mr
        self.mag_cv.create_oval(mcx - mr, mcy - mr, mcx + mr, mcy + mr, outline="#304054", width=2)
        self.mag_cv.create_oval(mcx - 26, mcy - 26, mcx + 26, mcy + 26, outline="#1B2533", width=1)
        for deg in range(0, 360, 30):
            rad = math.radians(deg)
            r_in = mr - (7 if deg % 90 == 0 else 4)
            self.mag_cv.create_line(
                mcx + r_in * math.sin(rad), mcy - r_in * math.cos(rad),
                mcx + mr * math.sin(rad), mcy - mr * math.cos(rad),
                fill="#4A5B73" if deg % 90 == 0 else "#2A3647",
                width=2 if deg % 90 == 0 else 1,
            )
        for deg, lab, col in [(0, "N", ACCENT_RED), (90, "E", FG_MUTED), (180, "S", FG_MUTED), (270, "W", FG_MUTED)]:
            rad = math.radians(deg)
            self.mag_cv.create_text(
                mcx + (mr - 12) * math.sin(rad), mcy - (mr - 12) * math.cos(rad),
                text=lab, fill=col, font=("DejaVu Sans", 7, "bold"),
            )
        self.mag_needle = self.mag_cv.create_line(
            mcx, mcy, mcx, mcy - mr + 16, fill=ACCENT_YELLOW, width=2, arrow="last"
        )
        self.mag_cv.create_oval(mcx - 3, mcy - 3, mcx + 3, mcy + 3, fill=FG_TEXT, outline="")
        # Dark backing box ensures heading remains readable even when needle points south
        self.mag_cv.create_rectangle(
            mcx - 25, mcy + 10, mcx + 25, mcy + 26, fill=BG_WELL, outline="#263142", width=1
        )
        self.mag_hdg_txt = self.mag_cv.create_text(
            mcx, mcy + 18, text="—°", fill=ACCENT_YELLOW, font=("DejaVu Sans", 8, "bold")
        )

        mag_nums = tk.Frame(mag_mid, bg=BG_WELL)
        mag_nums.pack(side="right", fill="y", padx=(2, 2), pady=1)
        tk.Label(
            mag_nums, text="µT", bg=BG_WELL, fg=FG_DIM,
            font=("DejaVu Sans Mono", 6), anchor="e", pady=0,
        ).pack(fill="x", pady=(1, 1))
        self.lbl_mx = self._make_axis_row(mag_nums, "MX", ACCENT_YELLOW, tk)
        self.lbl_my = self._make_axis_row(mag_nums, "MY", ACCENT_YELLOW, tk)
        self.lbl_mz = self._make_axis_row(mag_nums, "MZ", ACCENT_YELLOW, tk)
        tk.Frame(mag_nums, bg=BORDER_SUBTLE, height=1).pack(fill="x", pady=(2, 2))
        tk.Label(
            mag_nums, text="STATUS", bg=BG_WELL, fg=FG_DIM,
            font=("DejaVu Sans", 6, "bold"), pady=0,
        ).pack(anchor="center")
        self.lbl_mag_st = tk.Label(
            mag_nums, text="—", bg="#1E2530", fg=FG_MUTED,
            font=("DejaVu Sans Mono", 7, "bold"), padx=6, pady=1, wraplength=94,
        )
        self.lbl_mag_st.pack(pady=(1, 0))

        # ===================================================================
        # HORIZONTAL DIVIDER between Middle (IMU/Mag) & Bottom (GPS)
        # ===================================================================
        tk.Frame(parent, bg=_DIVIDER_STRONG, height=1).grid(
            row=3, column=0, sticky="ew", padx=6, pady=1
        )

        # ===================================================================
        # BOTTOM ROW: ULTIMATE GPS BREAKOUT V3 (Full Width)
        # ===================================================================
        gps_card = tk.Frame(
            parent, bg=BG_CARD, highlightbackground=BORDER_SUBTLE, highlightthickness=1
        )
        gps_card.grid(row=4, column=0, sticky="nsew", padx=3, pady=(1, 2))
        tk.Frame(gps_card, bg=ACCENT_BLUE, height=2).pack(fill="x", side="top")

        gps_hdr = tk.Frame(gps_card, bg=BG_CARD, height=24)
        gps_hdr.pack(fill="x")
        gps_hdr.pack_propagate(False)
        tk.Label(
            gps_hdr, text="GPS", bg=BG_CARD, fg=ACCENT_BLUE,
            font=("DejaVu Sans", 8, "bold"), pady=0,
        ).pack(side="left", padx=(8, 3))
        tk.Label(
            gps_hdr, text="• ULTIMATE GPS V3", bg=BG_CARD, fg=FG_MUTED,
            font=("DejaVu Sans", 8, "bold"), pady=0,
        ).pack(side="left")
        self.lbl_gps_en = tk.Label(
            gps_hdr, text="EN: NO", bg=BG_CARD, fg=FG_DIM,
            font=("DejaVu Sans Mono", 7, "bold"), pady=0,
        )
        self.lbl_gps_en.pack(side="left", padx=(8, 0))

        self.btn_gps_toggle = tk.Button(
            gps_hdr, text="Toggle GPS (g)", bg="#263547", fg=FG_TEXT,
            activebackground="#364B63", activeforeground=FG_TEXT,
            relief="flat", bd=0, highlightthickness=0,
            font=("DejaVu Sans", 7, "bold"),
            padx=8, pady=1, command=lambda: controller.queue_command("g"),
        )
        self.btn_gps_toggle.pack(side="right", padx=(3, 6), pady=3)
        self.lbl_gps_fix_pill = make_pill(gps_hdr, "NO FIX q=0", "#331A1D", ACCENT_RED)
        self.lbl_gps_fix_pill.configure(pady=1)
        self.lbl_gps_fix_pill.pack(side="right", padx=2, pady=3)
        self.lbl_gps_sats_pill = make_pill(gps_hdr, "SATS 0", "#1E2530", FG_MUTED)
        self.lbl_gps_sats_pill.configure(pady=1)
        self.lbl_gps_sats_pill.pack(side="right", padx=2, pady=3)
        self.lbl_gps_hdop_pill = make_pill(gps_hdr, "HDOP —", "#1E2530", FG_MUTED)
        self.lbl_gps_hdop_pill.configure(pady=1)
        self.lbl_gps_hdop_pill.pack(side="right", padx=2, pady=3)

        tk.Frame(gps_card, bg=BORDER_SUBTLE, height=1).pack(fill="x")

        gps_grid = tk.Frame(gps_card, bg=BORDER_SUBTLE)
        gps_grid.pack(fill="both", expand=True)
        for c, wt in enumerate((27, 15, 13, 19, 26)):
            gps_grid.columnconfigure(c, weight=wt, uniform="gps_c")
        gps_grid.rowconfigure(0, weight=1)

        # Col 0: Lat / Lon
        cell_ll = _make_grid_cell(gps_grid, 0, 0, "LAT / LON", 1, 5, pad_top=1)
        self.lbl_gps_lat = tk.Label(
            cell_ll, text="LAT  —", bg=BG_WELL, fg=FG_MUTED,
            font=("DejaVu Sans Mono", 9, "bold"), pady=0,
        )
        self.lbl_gps_lat.pack(expand=True)
        self.lbl_gps_lon = tk.Label(
            cell_ll, text="LON  —", bg=BG_WELL, fg=FG_MUTED,
            font=("DejaVu Sans Mono", 9, "bold"), pady=0,
        )
        self.lbl_gps_lon.pack(expand=True, pady=(0, 1))

        # Col 1: Speed
        cell_spd = _make_grid_cell(gps_grid, 0, 1, "SPEED", 1, 5, pad_top=1)
        self.lbl_gps_spd = tk.Label(
            cell_spd, text="— mph", bg=BG_WELL, fg=FG_MUTED,
            font=("DejaVu Sans", 13, "bold"), pady=0,
        )
        self.lbl_gps_spd.pack(expand=True)
        tk.Label(
            cell_spd, text="GROUND", bg=BG_WELL, fg=FG_DIM,
            font=("DejaVu Sans", 6, "bold"), pady=0,
        ).pack(pady=(0, 1))

        # Col 2: Course
        cell_crs = _make_grid_cell(gps_grid, 0, 2, "COURSE", 1, 5, pad_top=1)
        self.lbl_gps_crs = tk.Label(
            cell_crs, text="—°", bg=BG_WELL, fg=FG_MUTED,
            font=("DejaVu Sans", 13, "bold"), pady=0,
        )
        self.lbl_gps_crs.pack(expand=True)
        self.lbl_gps_dir = tk.Label(
            cell_crs, text="—", bg=BG_WELL, fg=FG_DIM,
            font=("DejaVu Sans", 6, "bold"), pady=0,
        )
        self.lbl_gps_dir.pack(pady=(0, 1))

        # Col 3: Altitude (ft primary / m secondary)
        cell_alt = _make_grid_cell(gps_grid, 0, 3, "ALTITUDE", 1, 5, pad_top=1)
        self.lbl_gps_alt_ft = tk.Label(
            cell_alt, text="— ft", bg=BG_WELL, fg=FG_MUTED,
            font=("DejaVu Sans", 13, "bold"), pady=0,
        )
        self.lbl_gps_alt_ft.pack(expand=True)
        self.lbl_gps_alt_m = tk.Label(
            cell_alt, text="— m", bg=BG_WELL, fg=FG_MUTED,
            font=("DejaVu Sans", 7), pady=0,
        )
        self.lbl_gps_alt_m.pack(pady=(0, 1))

        # Col 4: UTC Time / Date
        cell_utc = _make_grid_cell(gps_grid, 0, 4, "UTC TIME", 1, 5, pad_top=1)
        self.lbl_gps_utc_t = tk.Label(
            cell_utc, text="—", bg=BG_WELL, fg=FG_MUTED,
            font=("DejaVu Sans Mono", 11, "bold"), pady=0,
        )
        self.lbl_gps_utc_t.pack(expand=True)
        self.lbl_gps_utc_d = tk.Label(
            cell_utc, text="UTC", bg=BG_WELL, fg=FG_MUTED,
            font=("DejaVu Sans Mono", 7), pady=0,
        )
        self.lbl_gps_utc_d.pack(pady=(0, 1))

    @staticmethod
    def _make_axis_row(parent, axis_label: str, label_fg: str, tk):
        row = tk.Frame(parent, bg=BG_WELL)
        row.pack(fill="x", pady=0)
        tk.Label(
            row, text=axis_label, bg=BG_WELL, fg=label_fg,
            font=("DejaVu Sans Mono", 8, "bold"), width=2, anchor="w", pady=0,
        ).pack(side="left", padx=(0, 3))
        val = tk.Label(
            row, text="—", bg=BG_WELL, fg=FG_TEXT,
            font=("DejaVu Sans Mono", 8, "bold"), width=6, anchor="e", pady=0,
        )
        val.pack(side="right")
        return val

    def update(self, snap: dict) -> None:
        self._update_scd(snap)
        self._update_ina(snap)
        self._update_imu(snap)
        self._update_mag(snap)
        self._update_gps(snap)

    def _update_scd(self, snap: dict) -> None:
        co2_w = max(80, self.co2_bar_cv.winfo_width())
        rh_w = max(80, self.rh_bar_cv.winfo_width())
        scd_status = snap["scd_status"]
        scd_err = snap["scd_err"]
        sig = (snap["scd_seq"], scd_status, scd_err, co2_w, rh_w)
        if sig == self._last_scd_sig:
            return
        self._last_scd_sig = sig

        if scd_status == "ONLINE":
            p_bg, p_fg = "#143022", ACCENT_GREEN
        elif scd_status in ("OFFLINE", "READ_ERR", "ERROR"):
            p_bg, p_fg = "#331A1D", ACCENT_RED
        elif scd_status in ("INIT", "WARMUP"):
            p_bg, p_fg = "#1B2838", ACCENT_CYAN
        else:
            p_bg, p_fg = "#1E2530", FG_MUTED
        set_widget_cached(self.lbl_scd_pill, self._cache, "scd_pill", text=scd_status[:8], bg=p_bg, fg=p_fg)
        set_widget_cached(
            self.lbl_scd_err, self._cache, "scd_err",
            text=f"ERR:{scd_err}", fg=ACCENT_AMBER if scd_err > 0 else FG_DIM,
        )

        co2 = snap["scd_co2"]
        if co2 is not None and scd_status == "ONLINE":
            if co2 < 1000:
                col, qual = ACCENT_GREEN, "FRESH"
            elif co2 < 1500:
                col, qual = ACCENT_AMBER, "ELEVATED — VENT"
            else:
                col, qual = ACCENT_RED, "HIGH — OPEN VENT"
            frac = max(0.0, min(1.0, (co2 - 400.0) / 2100.0))
            cw = round(frac * co2_w)
            set_widget_cached(self.lbl_scd_co2, self._cache, "scd_co2", text=f"{co2:.0f} ppm", fg=col)
            set_widget_cached(self.lbl_scd_qual, self._cache, "scd_qual", text=qual, fg=col)
            if self._cache.get("co2_cw") != cw:
                self._cache["co2_cw"] = cw
                self.co2_bar_cv.coords(self.co2_bar_rect, 0, 0, cw, 4)
            set_item_cached(self.co2_bar_cv, self.co2_bar_rect, self._cache, "co2_fill", fill=col)
        else:
            set_widget_cached(self.lbl_scd_co2, self._cache, "scd_co2", text="— ppm", fg=FG_MUTED)
            set_widget_cached(
                self.lbl_scd_qual, self._cache, "scd_qual", text=scd_status,
                fg=ACCENT_AMBER if scd_status == "OFFLINE" else FG_DIM,
            )
            if self._cache.get("co2_cw") != 0:
                self._cache["co2_cw"] = 0
                self.co2_bar_cv.coords(self.co2_bar_rect, 0, 0, 0, 4)

        rh = snap["scd_rh"]
        if rh is not None:
            rh_col = ACCENT_BLUE if rh < 70 else ACCENT_AMBER
            rh_txt = "DRY" if rh < 30 else ("COMFORT" if rh <= 60 else ("HUMID" if rh < 70 else "HIGH RH"))
            rw = round(max(0.0, min(1.0, rh / 100.0)) * rh_w)
            set_widget_cached(self.lbl_scd_rh, self._cache, "scd_rh", text=f"{rh:.1f} %RH", fg=rh_col)
            set_widget_cached(self.lbl_scd_rh_sub, self._cache, "scd_rh_sub", text=rh_txt, fg=rh_col if rh >= 70 else FG_MUTED)
            if self._cache.get("rh_rw") != rw:
                self._cache["rh_rw"] = rw
                self.rh_bar_cv.coords(self.rh_bar_rect, 0, 0, rw, 4)
            set_item_cached(self.rh_bar_cv, self.rh_bar_rect, self._cache, "rh_fill", fill=rh_col)
        else:
            set_widget_cached(self.lbl_scd_rh, self._cache, "scd_rh", text="— %RH", fg=FG_MUTED)
            set_widget_cached(self.lbl_scd_rh_sub, self._cache, "scd_rh_sub", text="—", fg=FG_DIM)
            if self._cache.get("rh_rw") != 0:
                self._cache["rh_rw"] = 0
                self.rh_bar_cv.coords(self.rh_bar_rect, 0, 0, 0, 4)

        scd_t = snap["scd_temp"]
        if scd_t is not None:
            set_widget_cached(self.lbl_scd_tf, self._cache, "scd_tf", text=f"{_c_to_f(scd_t):.1f} °F", fg=ACCENT_CYAN)
            set_widget_cached(self.lbl_scd_tc, self._cache, "scd_tc", text=f"{scd_t:.1f} °C")
        else:
            set_widget_cached(self.lbl_scd_tf, self._cache, "scd_tf", text="— °F", fg=FG_MUTED)
            set_widget_cached(self.lbl_scd_tc, self._cache, "scd_tc", text="— °C")

        scd_dp = snap["scd_dp"]
        if scd_dp is not None:
            set_widget_cached(self.lbl_scd_dpf, self._cache, "scd_dpf", text=f"{_c_to_f(scd_dp):.1f} °F", fg=ACCENT_BLUE)
            set_widget_cached(self.lbl_scd_dpc, self._cache, "scd_dpc", text=f"{scd_dp:.1f} °C")
        else:
            set_widget_cached(self.lbl_scd_dpf, self._cache, "scd_dpf", text="— °F", fg=FG_MUTED)
            set_widget_cached(self.lbl_scd_dpc, self._cache, "scd_dpc", text="— °C")

    def _update_ina(self, snap: dict) -> None:
        curr_w = max(80, self.curr_bar_cv.winfo_width())
        online = snap["ina_online"]
        alrt = snap["ina_alrt"]
        sig = (snap["ina_seq"], online, alrt, curr_w)
        if sig == self._last_ina_sig:
            return
        self._last_ina_sig = sig

        mid = curr_w / 2.0
        if self._cache.get("ina_mid") != mid:
            self._cache["ina_mid"] = mid
            self.curr_bar_cv.coords(self.curr_bar_mid, mid, 0, mid, 5)

        if online:
            set_widget_cached(self.lbl_ina_pill, self._cache, "ina_pill", text="ONLINE", bg="#143022", fg=ACCENT_GREEN)
            if alrt:
                set_widget_cached(self.lbl_ina_alrt, self._cache, "ina_alrt", text="D9 ALERT!", bg="#3D181B", fg=ACCENT_RED)
            else:
                set_widget_cached(self.lbl_ina_alrt, self._cache, "ina_alrt", text="D9 OK", bg="#143022", fg=ACCENT_GREEN)

            v = snap["ina_v"]
            if v is not None:
                if 12.2 <= v <= 14.8:
                    vcol, vsub = ACCENT_GREEN, "NOMINAL"
                elif 10.5 <= v < 12.2:
                    vcol, vsub = ACCENT_AMBER, "LOW"
                else:
                    vcol, vsub = ACCENT_RED, ("HIGH" if v > 14.8 else "CRIT LOW")
                set_widget_cached(self.lbl_ina_v, self._cache, "ina_v", text=f"{v:.2f} V", fg=vcol)
                set_widget_cached(self.lbl_ina_vsub, self._cache, "ina_vsub", text=vsub, fg=vcol)
            else:
                set_widget_cached(self.lbl_ina_v, self._cache, "ina_v", text="— V", fg=FG_MUTED)
                set_widget_cached(self.lbl_ina_vsub, self._cache, "ina_vsub", text="—", fg=FG_DIM)

            curr = snap["ina_curr"]
            if curr is not None:
                c_col = ACCENT_CYAN if curr >= 0 else ACCENT_AMBER
                c_txt = f"{curr:+.2f} A" if abs(curr) >= 100 else f"{curr:+.3f} A"
                set_widget_cached(self.lbl_ina_curr, self._cache, "ina_curr", text=c_txt, fg=c_col)
                frac = max(-1.0, min(1.0, curr / 10.0))
                x2 = mid + frac * (mid - 1.0)
                c_coords = (round(min(mid, x2)), round(max(mid, x2)))
                if self._cache.get("ina_cbox") != c_coords:
                    self._cache["ina_cbox"] = c_coords
                    self.curr_bar_cv.coords(self.curr_bar_rect, c_coords[0], 1, c_coords[1], 4)
                set_item_cached(self.curr_bar_cv, self.curr_bar_rect, self._cache, "ina_cfill", fill=c_col, state="normal")
            else:
                set_widget_cached(self.lbl_ina_curr, self._cache, "ina_curr", text="— A", fg=FG_MUTED)
                set_item_cached(self.curr_bar_cv, self.curr_bar_rect, self._cache, "ina_cfill", state="hidden")

            pw = snap["ina_pow"]
            if pw is not None:
                p_txt = f"{pw:.2f} W" if abs(pw) >= 100 else f"{pw:.3f} W"
                set_widget_cached(self.lbl_ina_pow, self._cache, "ina_pow", text=p_txt, fg=ACCENT_MINT)
            else:
                set_widget_cached(self.lbl_ina_pow, self._cache, "ina_pow", text="— W", fg=FG_MUTED)

            sh = snap["ina_shunt"]
            set_widget_cached(
                self.lbl_ina_shunt, self._cache, "ina_shunt",
                text=f"{sh:.3f} mV" if sh is not None else "— mV",
                fg=FG_TEXT if sh is not None else FG_MUTED,
            )

            en = snap["ina_en"]
            if en is not None:
                e_txt = f"{en:.1f} J" if abs(en) >= 10000 else f"{en:.2f} J"
                set_widget_cached(self.lbl_ina_en, self._cache, "ina_en", text=e_txt, fg=FG_TEXT)
            else:
                set_widget_cached(self.lbl_ina_en, self._cache, "ina_en", text="— J", fg=FG_MUTED)

            die = snap["ina_die"]
            if die is not None:
                d_col = _temp_alert_color(die, ACCENT_CYAN)
                set_widget_cached(self.lbl_ina_dief, self._cache, "ina_dief", text=f"{_c_to_f(die):.1f} °F", fg=d_col)
                set_widget_cached(self.lbl_ina_diec, self._cache, "ina_diec", text=f"{die:.1f} °C")
            else:
                set_widget_cached(self.lbl_ina_dief, self._cache, "ina_dief", text="— °F", fg=FG_MUTED)
                set_widget_cached(self.lbl_ina_diec, self._cache, "ina_diec", text="— °C")
        else:
            set_widget_cached(self.lbl_ina_pill, self._cache, "ina_pill", text="OFFLINE", bg="#331A1D", fg=ACCENT_RED)
            set_widget_cached(self.lbl_ina_alrt, self._cache, "ina_alrt", text="D9 —", bg="#1E2530", fg=FG_DIM)
            set_widget_cached(self.lbl_ina_v, self._cache, "ina_v", text="— V", fg=FG_MUTED)
            set_widget_cached(self.lbl_ina_vsub, self._cache, "ina_vsub", text="OFFLINE", fg=FG_DIM)
            set_widget_cached(self.lbl_ina_curr, self._cache, "ina_curr", text="— A", fg=FG_MUTED)
            set_item_cached(self.curr_bar_cv, self.curr_bar_rect, self._cache, "ina_cfill", state="hidden")
            set_widget_cached(self.lbl_ina_pow, self._cache, "ina_pow", text="— W", fg=FG_MUTED)
            set_widget_cached(self.lbl_ina_shunt, self._cache, "ina_shunt", text="— mV", fg=FG_MUTED)
            set_widget_cached(self.lbl_ina_en, self._cache, "ina_en", text="— J", fg=FG_MUTED)
            set_widget_cached(self.lbl_ina_dief, self._cache, "ina_dief", text="— °F", fg=FG_MUTED)
            set_widget_cached(self.lbl_ina_diec, self._cache, "ina_diec", text="— °C")

    def _update_imu(self, snap: dict) -> None:
        ax, ay, az = snap["ax"], snap["ay"], snap["az"]
        gx, gy, gz = snap["gx"], snap["gy"], snap["gz"]
        imu_t = snap["imu_t"]
        t_r = round(imu_t, 1) if imu_t is not None else None
        online = snap["imu_online"]
        sig = (
            round(ax, 2), round(ay, 2), round(az, 2),
            round(gx, 1), round(gy, 1), round(gz, 1),
            t_r, snap["imu_wakes"], snap["imu_drdy"], online,
        )
        if sig == self._last_imu_sig:
            return
        self._last_imu_sig = sig

        set_widget_cached(
            self.lbl_imu_pill, self._cache, "imu_pill",
            text="● IMU" if online else "○ IMU",
            bg="#143022" if online else "#1E2530",
            fg=ACCENT_GREEN if online else FG_DIM,
        )

        acc_sig = sig[:3]
        if self._cache.get("acc_sig") != acc_sig:
            self._cache["acc_sig"] = acc_sig
            gx_g = max(-2.0, min(2.0, ax / 9.80665))
            gy_g = max(-2.0, min(2.0, ay / 9.80665))
            dx = self.acc_cx + (gx_g / 2.0) * (self.acc_r - 7)
            dy = self.acc_cy - (gy_g / 2.0) * (self.acc_r - 7)
            self.acc_cv.coords(self.acc_dot, dx - 6, dy - 6, dx + 6, dy + 6)
            gz_g = max(-2.0, min(2.0, az / 9.80665))
            cy = float(self.acc_cy)
            z_end = cy - (gz_g / 2.0) * self.acc_z_span
            self.acc_cv.coords(self.az_rect, 129, min(cy, z_end), 139, max(cy, z_end))
            g_tot = math.sqrt(ax * ax + ay * ay + az * az) / 9.80665
            set_widget_cached(self.lbl_ax, self._cache, "ax", text=f"{ax:+.2f}")
            set_widget_cached(self.lbl_ay, self._cache, "ay", text=f"{ay:+.2f}")
            set_widget_cached(self.lbl_az, self._cache, "az", text=f"{az:+.2f}")
            set_widget_cached(self.lbl_gtot, self._cache, "gtot", text=f"{g_tot:.2f} g")

        gyr_sig = sig[3:6]
        if self._cache.get("gyr_sig") != gyr_sig:
            self._cache["gyr_sig"] = gyr_sig
            mid = self._gyr_mid_x
            max_span = self._gyr_max_span
            for idx, val in enumerate((gx, gy, gz)):
                yc = 9 + idx * 18
                frac = max(-1.0, min(1.0, val / 250.0))
                x2 = mid + frac * max_span
                self.gyr_cv.coords(self._gyr_bars[idx], min(mid, x2), yc - 3, max(mid, x2), yc + 3)
                set_item_cached(self.gyr_cv, self._gyr_vals[idx], self._cache, f"gv_{idx}", text=f"{val:+.1f}")

        if imu_t is not None:
            t_col = _temp_alert_color(imu_t, ACCENT_CYAN)
            set_widget_cached(self.lbl_imu_tf, self._cache, "imu_tf", text=f"{_c_to_f(imu_t):.1f} °F", fg=t_col)
            set_widget_cached(self.lbl_imu_tc, self._cache, "imu_tc", text=f"{imu_t:.1f} °C")
        else:
            set_widget_cached(self.lbl_imu_tf, self._cache, "imu_tf", text="— °F", fg=FG_MUTED)
            set_widget_cached(self.lbl_imu_tc, self._cache, "imu_tc", text="— °C")

        set_widget_cached(self.lbl_int1, self._cache, "int1", text=str(snap["imu_wakes"]))
        set_widget_cached(self.lbl_int2, self._cache, "int2", text=str(snap["imu_drdy"]))

    def _update_mag(self, snap: dict) -> None:
        mx, my, mz = snap["mx"], snap["my"], snap["mz"]
        hdg = snap["hdg"]
        mag_st = snap["mag_st"]
        online = snap["mag_online"]
        sig = (round(mx, 1), round(my, 1), round(mz, 1), round(hdg, 1), mag_st, online)
        if sig == self._last_mag_sig:
            return
        self._last_mag_sig = sig

        set_widget_cached(
            self.lbl_mag_pill, self._cache, "mag_pill",
            text="● MAG" if online else "○ MAG",
            bg="#352E14" if online else "#1E2530",
            fg=ACCENT_YELLOW if online else FG_DIM,
        )

        hdg_r = sig[3]
        if self._cache.get("hdg_r") != hdg_r:
            self._cache["hdg_r"] = hdg_r
            hrad = math.radians(hdg)
            self.mag_cv.coords(
                self.mag_needle,
                self.mcx,
                self.mcy,
                self.mcx + (self.mr - 16) * math.sin(hrad),
                self.mcy - (self.mr - 16) * math.cos(hrad),
            )
            set_item_cached(self.mag_cv, self.mag_hdg_txt, self._cache, "hdg_txt", text=f"{hdg:.1f}°")

        set_widget_cached(self.lbl_mx, self._cache, "mx", text=f"{mx:+.1f}")
        set_widget_cached(self.lbl_my, self._cache, "my", text=f"{my:+.1f}")
        set_widget_cached(self.lbl_mz, self._cache, "mz", text=f"{mz:+.1f}")

        st_up = mag_st.upper()
        if not online and st_up in ("OFFLINE", "READ_FAIL"):
            st_bg, st_fg = "#331A1D", ACCENT_RED
        elif online:
            st_bg, st_fg = "#143022", ACCENT_GREEN
        else:
            st_bg, st_fg = "#1E2530", FG_MUTED
        set_widget_cached(self.lbl_mag_st, self._cache, "mag_st", text=mag_st, bg=st_bg, fg=st_fg)

    def _update_gps(self, snap: dict) -> None:
        gps_en = snap["gps_en"]
        gps_fix = snap["gps_fix"]
        gps_q = snap["gps_q"]
        gps_sats = snap["gps_sats"]
        gps_hdop = snap["gps_hdop"]
        gps_utc = snap["gps_utc"]
        gps_lat = snap["gps_lat"]
        gps_lon = snap["gps_lon"]
        gps_mph = snap["gps_mph"]
        gps_crs = snap["gps_crs"]
        gps_alt_m = snap["gps_alt_m"]
        gps_alt_ft = snap["gps_alt_ft"]

        sig = (
            gps_en, gps_fix, gps_q, gps_sats,
            round(gps_hdop, 2) if gps_hdop is not None else None,
            gps_utc,
            round(gps_lat, 6) if gps_lat is not None else None,
            round(gps_lon, 6) if gps_lon is not None else None,
            round(gps_mph, 1) if gps_mph is not None else None,
            round(gps_crs, 1) if gps_crs is not None else None,
            round(gps_alt_m, 1) if gps_alt_m is not None else None,
            round(gps_alt_ft, 0) if gps_alt_ft is not None else None,
        )
        if sig == self._last_gps_sig:
            return
        self._last_gps_sig = sig

        # Header enabled tag & pills
        set_widget_cached(
            self.lbl_gps_en, self._cache, "gps_en",
            text="EN: YES" if gps_en else "EN: NO",
            fg=ACCENT_GREEN if gps_en else FG_DIM,
        )
        if not gps_en:
            set_widget_cached(
                self.lbl_gps_fix_pill, self._cache, "gps_fix_pill",
                text="GPS OFF", bg="#1E2530", fg=FG_DIM,
            )
        elif gps_fix:
            set_widget_cached(
                self.lbl_gps_fix_pill, self._cache, "gps_fix_pill",
                text=f"FIX q={gps_q}", bg="#143022", fg=ACCENT_GREEN,
            )
        else:
            set_widget_cached(
                self.lbl_gps_fix_pill, self._cache, "gps_fix_pill",
                text=f"NO FIX q={gps_q}", bg="#331A1D", fg=ACCENT_RED,
            )

        set_widget_cached(
            self.lbl_gps_sats_pill, self._cache, "gps_sats_pill",
            text=f"SATS {gps_sats}",
            bg="#143022" if gps_fix else "#1E2530",
            fg=ACCENT_GREEN if gps_fix else FG_MUTED,
        )

        if gps_hdop is not None:
            if gps_hdop < 1.5:
                h_bg, h_fg = "#143022", ACCENT_GREEN
            elif gps_hdop < 3.0:
                h_bg, h_fg = "#3A2914", ACCENT_AMBER
            else:
                h_bg, h_fg = "#331A1D", ACCENT_RED
            set_widget_cached(
                self.lbl_gps_hdop_pill, self._cache, "gps_hdop_pill",
                text=f"HDOP {gps_hdop:.2f}", bg=h_bg, fg=h_fg,
            )
        else:
            set_widget_cached(
                self.lbl_gps_hdop_pill, self._cache, "gps_hdop_pill",
                text="HDOP —", bg="#1E2530", fg=FG_MUTED,
            )

        # Coordinates
        set_widget_cached(
            self.lbl_gps_lat, self._cache, "gps_lat",
            text=f"LAT  {gps_lat:+.6f}" if gps_lat is not None else "LAT  —",
            fg=FG_TEXT if gps_lat is not None else FG_MUTED,
        )
        set_widget_cached(
            self.lbl_gps_lon, self._cache, "gps_lon",
            text=f"LON  {gps_lon:+.6f}" if gps_lon is not None else "LON  —",
            fg=FG_TEXT if gps_lon is not None else FG_MUTED,
        )

        # Speed
        set_widget_cached(
            self.lbl_gps_spd, self._cache, "gps_spd",
            text=f"{gps_mph:.1f} mph" if gps_mph is not None else "— mph",
            fg=ACCENT_CYAN if gps_mph is not None else FG_MUTED,
        )

        # Course & cardinal direction
        if gps_crs is not None:
            set_widget_cached(self.lbl_gps_crs, self._cache, "gps_crs", text=f"{gps_crs:.1f}°", fg=ACCENT_YELLOW)
            set_widget_cached(self.lbl_gps_dir, self._cache, "gps_dir", text=_deg_to_cardinal(gps_crs), fg=ACCENT_YELLOW)
        else:
            set_widget_cached(self.lbl_gps_crs, self._cache, "gps_crs", text="—°", fg=FG_MUTED)
            set_widget_cached(self.lbl_gps_dir, self._cache, "gps_dir", text="—", fg=FG_DIM)

        # Altitude (ft primary / m secondary)
        if gps_alt_ft is not None:
            set_widget_cached(self.lbl_gps_alt_ft, self._cache, "gps_alt_ft", text=f"{gps_alt_ft:.0f} ft", fg=ACCENT_MINT)
            m_txt = f"{gps_alt_m:.1f} m" if gps_alt_m is not None else "— m"
            set_widget_cached(self.lbl_gps_alt_m, self._cache, "gps_alt_m", text=m_txt)
        else:
            set_widget_cached(self.lbl_gps_alt_ft, self._cache, "gps_alt_ft", text="— ft", fg=FG_MUTED)
            set_widget_cached(self.lbl_gps_alt_m, self._cache, "gps_alt_m", text="— m")

        # UTC Timestamp
        t_part, d_part = _split_gps_utc(gps_utc)
        has_utc = bool(gps_utc and gps_utc != "—")
        set_widget_cached(
            self.lbl_gps_utc_t, self._cache, "gps_utc_t",
            text=t_part, fg=ACCENT_BLUE if has_utc else FG_MUTED,
        )
        set_widget_cached(self.lbl_gps_utc_d, self._cache, "gps_utc_d", text=d_part)


# ---------------------------------------------------------------------------
# Tab 3: 0x3Fx Fuel Candidates & Hardware Interrupts
# ---------------------------------------------------------------------------
class FuelIntTab:
    def __init__(self, parent, controller: LoggerController) -> None:
        import tkinter as tk

        self.last_int_seq = -1
        self._last_3fx_sig = None
        self._cache: dict = {}

        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(0, weight=48, minsize=168)
        parent.rowconfigure(1, weight=52, minsize=180)

        # --- Top Card: 0x3F0-0x3FF Live Fuel Candidates + Sweep Controls ---
        c_3fx, b_3fx = make_card(parent, "", ACCENT_AMBER)
        c_3fx.grid(row=0, column=0, sticky="nsew", padx=3, pady=3)

        hdr_3fx = tk.Frame(b_3fx, bg=BG_CARD)
        hdr_3fx.pack(fill="x", padx=8, pady=(4, 2))
        tk.Label(
            hdr_3fx, text="0x3F0–0x3FF LIVE (FUEL CANDIDATES)",
            bg=BG_CARD, fg=FG_MUTED, font=("DejaVu Sans", 8, "bold"),
        ).pack(side="left")
        tk.Button(
            hdr_3fx, text="Sweep Now (s)", bg="#263547", fg=FG_TEXT,
            activebackground="#364B63", relief="flat",
            font=("DejaVu Sans", 8, "bold"), padx=12, pady=3,
            command=lambda: controller.queue_command("s"),
        ).pack(side="right", padx=(6, 0))
        self.lbl_sweep = make_pill(hdr_3fx, "Sweep: —", "#1E2530", FG_MUTED)
        self.lbl_sweep.pack(side="right")

        self.txt_3fx = tk.Text(
            b_3fx, bg=BG_WELL, fg=ACCENT_CYAN, font=("DejaVu Sans Mono", 9),
            relief="flat", height=7, state="disabled", undo=False, insertontime=0, insertofftime=0,
        )
        self.txt_3fx.pack(fill="both", expand=True, padx=6, pady=(2, 6))

        # --- Bottom Card: Hardware Interrupts ---
        c_int, b_int = make_card(
            parent, "HARDWARE INTERRUPTS (D6 MARKER | D9 INA | D12 WAKE)", ACCENT_YELLOW
        )
        c_int.grid(row=1, column=0, sticky="nsew", padx=3, pady=(0, 3))
        int_wrap = tk.Frame(b_int, bg=BG_WELL)
        int_wrap.pack(fill="both", expand=True, padx=6, pady=6)
        int_scroll = tk.Scrollbar(int_wrap)
        int_scroll.pack(side="right", fill="y")
        self.txt_int = tk.Text(
            int_wrap, bg=BG_WELL, fg=ACCENT_YELLOW, font=("DejaVu Sans Mono", 9),
            relief="flat", height=7, yscrollcommand=int_scroll.set, state="disabled",
            undo=False, insertontime=0, insertofftime=0,
        )
        self.txt_int.pack(side="left", fill="both", expand=True)
        int_scroll.config(command=self.txt_int.yview)

    def update(self, snap: dict) -> None:
        set_widget_cached(
            self.lbl_sweep, self._cache, "sweep",
            text=f"Sweep: {snap['last_stat_sweep']}",
        )

        cands_3fx = snap["cands_3fx"]
        sig_3fx = tuple(sorted((cid, v[0], v[1]) for cid, v in cands_3fx.items()))
        if sig_3fx != self._last_3fx_sig:
            self._last_3fx_sig = sig_3fx
            self.txt_3fx.config(state="normal")
            self.txt_3fx.delete("1.0", "end")
            if cands_3fx:
                lines = [f"{'ID':<7} {'CHG':>4}  {'LAST_MS':>10}  HEX DATA"]
                for cid in sorted(cands_3fx):
                    hx, chg, ts_ms = cands_3fx[cid]
                    lines.append(f"0x{cid:03X}  {chg:4d}  {str(ts_ms):>10}  {hx}")
                self.txt_3fx.insert("1.0", "\n".join(lines))
            else:
                self.txt_3fx.insert("1.0", "No 0x3F0–0x3FF frames seen yet.")
            self.txt_3fx.config(state="disabled")

        int_snap = snap["int_snap"]
        if int_snap is not None:
            self.last_int_seq = snap["int_seq"]
            self.txt_int.config(state="normal")
            self.txt_int.delete("1.0", "end")
            if int_snap:
                self.txt_int.insert("1.0", "\n".join(int_snap) + "\n")
            self.txt_int.config(state="disabled")


# ---------------------------------------------------------------------------
# Tab 4: Raw CAN / SYS / STAT / SCD Stream
# ---------------------------------------------------------------------------
class RawCanTab:
    def __init__(self, parent) -> None:
        import tkinter as tk

        self.last_raw_seq = 0
        self._last_raw_built = False
        self._last_filter_sig = ("", True)
        self._last_update_mono = 0.0
        self._refresh_interval_sec = max(0.05, RAW_CAN_REFRESH_MS / 1000.0)
        self._cache: dict = {}

        self.raw_paused = tk.BooleanVar(value=False)
        self.raw_show_non_can = tk.BooleanVar(value=True)
        self.raw_filter_var = tk.StringVar(value="")

        raw_toolbar = tk.Frame(
            parent, bg=BG_CARD, height=44, highlightbackground=BORDER_SUBTLE, highlightthickness=1
        )
        raw_toolbar.pack(fill="x", padx=3, pady=3)

        self.btn_pause = tk.Button(
            raw_toolbar, text="Pause", bg="#263547", fg=FG_TEXT, relief="flat",
            font=("DejaVu Sans", 9, "bold"), padx=14, pady=6, command=self._toggle_pause,
        )
        self.btn_pause.pack(side="left", padx=5, pady=4)

        tk.Button(
            raw_toolbar, text="Clear", bg="#263547", fg=FG_TEXT, relief="flat",
            font=("DejaVu Sans", 9, "bold"), padx=14, pady=6, command=self._clear_raw,
        ).pack(side="left", padx=4, pady=4)

        tk.Label(raw_toolbar, text="Filter:", bg=BG_CARD, fg=FG_MUTED, font=("DejaVu Sans", 8)).pack(
            side="left", padx=(8, 2)
        )
        tk.Entry(
            raw_toolbar, textvariable=self.raw_filter_var, width=10, bg=BG_WELL, fg=FG_TEXT,
            insertbackground=FG_TEXT, relief="flat", font=("DejaVu Sans Mono", 9),
        ).pack(side="left", padx=2, ipady=3)

        tk.Checkbutton(
            raw_toolbar, text="SYS/STAT/SCD", variable=self.raw_show_non_can, bg=BG_CARD, fg=FG_TEXT,
            selectcolor=BG_WELL, activebackground=BG_CARD, activeforeground=FG_TEXT,
            font=("DejaVu Sans", 8),
        ).pack(side="left", padx=8)

        self.lbl_raw_rate = tk.Label(
            raw_toolbar, text="0 fps", bg=BG_CARD, fg=ACCENT_CYAN,
            font=("DejaVu Sans Mono", 9, "bold"),
        )
        self.lbl_raw_rate.pack(side="right", padx=10)

        raw_frame = tk.Frame(parent, bg=BG_WELL)
        raw_frame.pack(fill="both", expand=True, padx=3, pady=(0, 3))
        raw_scroll = tk.Scrollbar(raw_frame)
        raw_scroll.pack(side="right", fill="y")
        self.txt_raw = tk.Text(
            raw_frame, bg=BG_WELL, fg="#D3E2F2", font=("DejaVu Sans Mono", 8),
            relief="flat", wrap="none", yscrollcommand=raw_scroll.set, state="disabled",
            undo=False, insertontime=0, insertofftime=0,
        )
        self.txt_raw.pack(side="left", fill="both", expand=True)
        raw_scroll.config(command=self.txt_raw.yview)

        self.txt_raw.tag_configure("RX", foreground="#D6E6F7")
        self.txt_raw.tag_configure("INT", foreground=ACCENT_YELLOW)
        self.txt_raw.tag_configure("SCD", foreground=ACCENT_MINT)
        self.txt_raw.tag_configure("SYS", foreground=FG_MUTED)
        self.txt_raw.tag_configure("STAT", foreground="#7B8FA8")

    def _toggle_pause(self) -> None:
        self.raw_paused.set(not self.raw_paused.get())
        self.btn_pause.config(
            text="Resume" if self.raw_paused.get() else "Pause",
            bg=ACCENT_AMBER if self.raw_paused.get() else "#263547",
            fg="#111" if self.raw_paused.get() else FG_TEXT,
        )

    def _clear_raw(self) -> None:
        self.txt_raw.config(state="normal")
        self.txt_raw.delete("1.0", "end")
        self.txt_raw.config(state="disabled")

    def update(self, snap: dict, state: TelemetryState, force: bool = False) -> None:
        set_widget_cached(
            self.lbl_raw_rate, self._cache, "rate",
            text=f"{snap['fps']} fps | {snap['can_total']} rx",
        )

        flt = self.raw_filter_var.get().strip().upper()
        show_non_can = self.raw_show_non_can.get()
        fsig = (flt, show_non_can)

        if self.raw_paused.get():
            return

        now = time.monotonic()
        filter_changed = fsig != self._last_filter_sig
        if (
            not force
            and self._last_raw_built
            and not filter_changed
            and (now - self._last_update_mono) < self._refresh_interval_sec
        ):
            return
        self._last_update_mono = now

        raw_seq = snap["raw_seq"]
        raw_list = snap["raw_list"]
        need_full_rebuild = (not self._last_raw_built) or filter_changed
        delta = raw_seq - self.last_raw_seq

        if need_full_rebuild or (delta > 0 and (raw_list is None or delta > len(raw_list))):
            if raw_list is None:
                with state.lock:
                    raw_list = list(state.raw_frames)
            self._last_filter_sig = fsig
            self._last_raw_built = True
            self.last_raw_seq = raw_seq

            matched = [fr for fr in raw_list if record_matches(fr, flt, show_non_can)]
            self.txt_raw.config(state="normal")
            self.txt_raw.delete("1.0", "end")
            if matched:
                args = _batch_tagged_runs(matched)
                self.txt_raw.insert("end", *args)
            self.txt_raw.see("end")
            self.txt_raw.config(state="disabled")

        elif delta > 0 and raw_list is not None:
            self.last_raw_seq = raw_seq
            matched = [fr for fr in raw_list[-delta:] if record_matches(fr, flt, show_non_can)]
            if matched:
                args = _batch_tagged_runs(matched)
                self.txt_raw.config(state="normal")
                self.txt_raw.insert("end", *args)
                line_count = int(self.txt_raw.index("end-1c").split(".")[0])
                if line_count > RAW_CAN_BUFFER_SIZE:
                    self.txt_raw.delete("1.0", f"{line_count - RAW_CAN_BUFFER_SIZE + 1}.0")
                self.txt_raw.see("end")
                self.txt_raw.config(state="disabled")


# ---------------------------------------------------------------------------
# Tab 5: Version Compatibility & Active Log Destination
# ---------------------------------------------------------------------------
class VersionTab:
    """Displays feather_logger.py version, YukonFeather FW version, log target, and module check."""

    def __init__(self, parent, initial_report: dict, on_rescan) -> None:
        import tkinter as tk

        self._cache: dict = {}
        self._report = initial_report

        parent.columnconfigure(0, weight=1, uniform="ver")
        parent.columnconfigure(1, weight=1, uniform="ver")
        parent.rowconfigure(0, weight=0, minsize=128)
        parent.rowconfigure(1, weight=1)

        # --- Left Card: Python Logger Script Version ---
        c_py, b_py = make_card(parent, "PYTHON LOGGER (feather_logger.py)", ACCENT_CYAN)
        c_py.grid(row=0, column=0, sticky="nsew", padx=3, pady=3)
        self.lbl_py_ver = tk.Label(
            b_py, text="V—", bg=BG_CARD, fg=ACCENT_CYAN, font=("DejaVu Sans", 20, "bold"), anchor="w"
        )
        self.lbl_py_ver.pack(fill="x", padx=10, pady=(4, 0))
        self.lbl_py_base = tk.Label(
            b_py, text="Base: —", bg=BG_CARD, fg=FG_MUTED, font=("DejaVu Sans Mono", 8), anchor="w"
        )
        self.lbl_py_base.pack(fill="x", padx=10)
        self.lbl_py_summary = tk.Label(
            b_py, text="—", bg=BG_CARD, fg=FG_TEXT, font=("DejaVu Sans Mono", 8),
            anchor="w", justify="left", wraplength=355,
        )
        self.lbl_py_summary.pack(fill="x", padx=10, pady=(2, 2))
        self.lbl_log_dest = tk.Label(
            b_py, text="Log Target: —", bg=BG_CARD, fg=FG_MUTED, font=("DejaVu Sans Mono", 8),
            anchor="w", justify="left", wraplength=355,
        )
        self.lbl_log_dest.pack(fill="x", padx=10, pady=(0, 6))

        # --- Right Card: YukonFeather Firmware Version ---
        c_fw, b_fw = make_card(parent, "YUKON FEATHER FIRMWARE (YukonFeather.ino)", ACCENT_GREEN)
        c_fw.grid(row=0, column=1, sticky="nsew", padx=3, pady=3)
        fw_top = tk.Frame(b_fw, bg=BG_CARD)
        fw_top.pack(fill="x", padx=10, pady=(4, 0))
        self.lbl_fw_ver = tk.Label(
            fw_top, text="Pending", bg=BG_CARD, fg=ACCENT_AMBER, font=("DejaVu Sans", 20, "bold"), anchor="w"
        )
        self.lbl_fw_ver.pack(side="left")
        tk.Button(
            fw_top, text="Re-check Files", bg="#263547", fg=FG_TEXT,
            activebackground="#364B63", relief="flat", font=("DejaVu Sans", 8, "bold"),
            padx=10, pady=4, command=on_rescan,
        ).pack(side="right", pady=2)
        self.lbl_fw_src = tk.Label(
            b_fw, text="Source: awaiting Feather integration", bg=BG_CARD, fg=FG_MUTED,
            font=("DejaVu Sans Mono", 8), anchor="w",
        )
        self.lbl_fw_src.pack(fill="x", padx=10)
        self.lbl_fw_hint = tk.Label(
            b_fw, text="Recognizes fw_ver=, fw=, ver=, yukon_ver= in SYS/STAT.",
            bg=BG_CARD, fg=FG_MUTED, font=("DejaVu Sans Mono", 8), anchor="w",
        )
        self.lbl_fw_hint.pack(fill="x", padx=10, pady=(2, 6))

        # --- Bottom Card: Module Version Matrix ---
        c_tbl, b_tbl = make_card(parent, "MODULE VERSION CHECK (VS MAIN BASE VERSION)", ACCENT_AMBER)
        c_tbl.grid(row=1, column=0, columnspan=2, sticky="nsew", padx=3, pady=3)
        tbl_wrap = tk.Frame(b_tbl, bg=BG_WELL)
        tbl_wrap.pack(fill="both", expand=True, padx=6, pady=6)
        scroll = tk.Scrollbar(tbl_wrap)
        scroll.pack(side="right", fill="y")
        self.txt_mods = tk.Text(
            tbl_wrap, bg=BG_WELL, fg=FG_TEXT, font=("DejaVu Sans Mono", 8),
            relief="flat", wrap="none", yscrollcommand=scroll.set, state="disabled",
            undo=False, insertontime=0, insertofftime=0,
        )
        self.txt_mods.pack(side="left", fill="both", expand=True)
        scroll.config(command=self.txt_mods.yview)

        self.txt_mods.tag_configure("HDR", foreground=FG_MUTED)
        self.txt_mods.tag_configure("OK", foreground=ACCENT_GREEN)
        self.txt_mods.tag_configure("MIXED", foreground=ACCENT_CYAN)
        self.txt_mods.tag_configure("WARN", foreground=ACCENT_RED)
        self.txt_mods.tag_configure("EXTRA", foreground=ACCENT_YELLOW)

        self.set_report(initial_report)

    def set_report(self, report: dict) -> None:
        self._report = report
        status = report["overall_status"]
        col = (
            ACCENT_GREEN
            if status == "VALID"
            else (ACCENT_CYAN if status == "VALID (MIXED)" else ACCENT_RED)
        )
        set_widget_cached(self.lbl_py_ver, self._cache, "py_ver", text=f"V{report['main_version']}", fg=col)
        set_widget_cached(
            self.lbl_py_base, self._cache, "py_base",
            text=f"Base: {report['base_version']}.x  |  Status: {status}  |  Checked: {report['checked_at'][11:]}",
        )
        set_widget_cached(self.lbl_py_summary, self._cache, "py_sum", text=report["summary"], fg=col)

        args: list[str] = [
            f"{'MODULE':<22} {'VER':<10} {'STATUS':<10} NOTE\n", "HDR",
            f"{'-' * 88}\n", "HDR",
        ]
        for m in report["modules"]:
            if not m["ok"]:
                tag = "WARN"
            elif m["status"] == "OK":
                tag = "OK"
            else:
                tag = "MIXED"
            args.append(f"{m['name']:<22} {m['version']:<10} {m['status']:<10} {m['note']}\n")
            args.append(tag)
        if report["extras"]:
            args.append("\n")
            args.append("HDR")
            for ext in report["extras"]:
                args.append(f"{ext['name']:<22} {ext['version']:<10} {ext['status']:<10} {ext['note']}\n")
                args.append("EXTRA")

        self.txt_mods.config(state="normal")
        self.txt_mods.delete("1.0", "end")
        self.txt_mods.insert("end", *args)
        self.txt_mods.config(state="disabled")

    def update(
        self,
        fw_ver: Optional[str],
        fw_src: str,
        log_target_label: Optional[str] = None,
        log_dir: Optional[str] = None,
    ) -> None:
        if fw_ver:
            disp = fw_ver if fw_ver.upper().startswith("V") else f"V{fw_ver}"
            set_widget_cached(self.lbl_fw_ver, self._cache, "fw_ver", text=disp, fg=ACCENT_GREEN)
            set_widget_cached(self.lbl_fw_src, self._cache, "fw_src", text=f"Source: {fw_src}")
            set_widget_cached(self.lbl_fw_hint, self._cache, "fw_hint", text="Live version reported by Feather M4.")
        else:
            set_widget_cached(self.lbl_fw_ver, self._cache, "fw_ver", text="Pending", fg=ACCENT_AMBER)
            set_widget_cached(
                self.lbl_fw_src, self._cache, "fw_src",
                text="Source: awaiting Feather integration",
            )
            set_widget_cached(
                self.lbl_fw_hint, self._cache, "fw_hint",
                text="Recognizes fw_ver=, fw=, ver=, yukon_ver= in SYS/STAT.",
            )

        if log_target_label is not None:
            dest_txt = f"Log Target: {log_target_label}"
            if log_dir:
                dest_txt += f" ({log_dir})"
            fg_col = ACCENT_GREEN if log_target_label.startswith("USB") else FG_MUTED
            set_widget_cached(self.lbl_log_dest, self._cache, "log_dest", text=dest_txt, fg=fg_col)
