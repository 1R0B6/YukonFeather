"""YukonFeather HUD widgets and consolidated single Sensors tab.

Consolidates SCD-30, INA228, LSM6DSOX, LIS3MDL, and Ultimate GPS V3 onto a
balanced full-space layout tuned for a 7-inch (800x480) display:
  - Emphasized Fahrenheit readouts with smaller Celsius directly beneath
  - LSM6DSOX g-force bubble visual + gyro readout
  - LIS3MDL magnetometer compass visual + raw uT readout
  - SCD-30 and INA228 numeric readouts
  - GPS fix, coordinates, speed, altitude, satellites, and timestamp
  - Modal UpdateProgressDialog for live SW Update pop-ups and bossac logs
"""

from __future__ import annotations

import math
import tkinter as tk
from tkinter import ttk
from typing import Any, Optional

import config

FILE_VERSION = "0.1.2"
C = config.COLORS


def _to_float(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _pick(data: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in data and data[key] is not None:
            return data[key]
    return None


def c_to_f(temp_c: Optional[float]) -> Optional[float]:
    if temp_c is None:
        return None
    return temp_c * 9.0 / 5.0 + 32.0


def _cardinal_from_deg(deg: float) -> str:
    dirs = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")
    idx = int((deg + 22.5) // 45.0) % 8
    return dirs[idx]


class SectionCard(tk.Frame):
    """Dark grouped sensor card with header, divider, and status indicator dot."""

    def __init__(self, parent: tk.Widget, title: str, show_dot: bool = True, **kwargs):
        super().__init__(
            parent,
            bg=C["card"],
            highlightbackground=C["divider"],
            highlightthickness=1,
            **kwargs,
        )
        header = tk.Frame(self, bg=C["card"])
        header.pack(fill="x", padx=8, pady=(5, 3))

        self.title_lbl = tk.Label(
            header,
            text=title.upper(),
            bg=C["card"],
            fg=C["accent"],
            font=("TkDefaultFont", 8, "bold"),
            anchor="w",
        )
        self.title_lbl.pack(side="left")

        self.dot_canvas: Optional[tk.Canvas] = None
        self._dot_id: Optional[int] = None
        if show_dot:
            self.dot_canvas = tk.Canvas(
                header, width=10, height=10, bg=C["card"], highlightthickness=0
            )
            self._dot_id = self.dot_canvas.create_oval(1, 1, 9, 9, fill=C["muted"], outline="")
            self.dot_canvas.pack(side="right", pady=1)

        tk.Frame(self, bg=C["divider"], height=1).pack(fill="x", padx=6)

        self.body = tk.Frame(self, bg=C["card"])
        self.body.pack(fill="both", expand=True, padx=8, pady=5)

    def set_online(self, online: Optional[bool]) -> None:
        if self.dot_canvas is None or self._dot_id is None:
            return
        if online is True:
            color = C["good"]
        elif online is False:
            color = C["bad"]
        else:
            color = C["muted"]
        self.dot_canvas.itemconfig(self._dot_id, fill=color)


class TempReadout(tk.Frame):
    """Emphasized Fahrenheit readout with smaller Celsius line underneath."""

    def __init__(
        self,
        parent: tk.Widget,
        label: str = "TEMP",
        f_font_size: int = 18,
        c_font_size: int = 9,
    ):
        super().__init__(parent, bg=C["card"])
        tk.Label(
            self,
            text=label,
            bg=C["card"],
            fg=C["muted"],
            font=("TkDefaultFont", 7, "bold"),
        ).pack(anchor="center")

        self.f_var = tk.StringVar(value="--.- °F")
        self.c_var = tk.StringVar(value="--.- °C")

        tk.Label(
            self,
            textvariable=self.f_var,
            bg=C["card"],
            fg=C["text"],
            font=("TkDefaultFont", f_font_size, "bold"),
        ).pack(anchor="center")

        tk.Label(
            self,
            textvariable=self.c_var,
            bg=C["card"],
            fg=C["muted"],
            font=("TkDefaultFont", c_font_size),
        ).pack(anchor="center")

    def set_celsius(self, temp_c: Optional[float]) -> None:
        if temp_c is None:
            self.f_var.set("--.- °F")
            self.c_var.set("--.- °C")
            return
        temp_f = c_to_f(temp_c)
        self.f_var.set(f"{temp_f:.1f} °F")
        self.c_var.set(f"{temp_c:.1f} °C")


class MetricBlock(tk.Frame):
    """Compact labeled numeric readout block with optional secondary line."""

    def __init__(
        self,
        parent: tk.Widget,
        label: str,
        default_val: str = "--",
        font_size: int = 15,
        sub_default: str = "",
    ):
        super().__init__(parent, bg=C["card"])
        tk.Label(
            self,
            text=label,
            bg=C["card"],
            fg=C["muted"],
            font=("TkDefaultFont", 7, "bold"),
        ).pack(anchor="center")

        self.val_var = tk.StringVar(value=default_val)
        self.val_lbl = tk.Label(
            self,
            textvariable=self.val_var,
            bg=C["card"],
            fg=C["text"],
            font=("TkDefaultFont", font_size, "bold"),
        )
        self.val_lbl.pack(anchor="center")

        self.sub_var: Optional[tk.StringVar] = None
        if sub_default != "" or sub_default is None:
            self.sub_var = tk.StringVar(value=sub_default or "")
            tk.Label(
                self,
                textvariable=self.sub_var,
                bg=C["card"],
                fg=C["muted"],
                font=("TkDefaultFont", 8),
            ).pack(anchor="center")

    def set(self, value: str, color: Optional[str] = None, sub: Optional[str] = None) -> None:
        self.val_var.set(value)
        if color is not None:
            self.val_lbl.config(fg=color)
        if sub is not None and self.sub_var is not None:
            self.sub_var.set(sub)


class KeyValueRow(tk.Frame):
    """Single-line label/value pair with monospace value for crisp alignment."""

    def __init__(self, parent: tk.Widget, label: str, default: str = "--", font_size: int = 9):
        super().__init__(parent, bg=C["card"])
        tk.Label(
            self,
            text=label,
            bg=C["card"],
            fg=C["muted"],
            font=("TkDefaultFont", font_size),
            anchor="w",
        ).pack(side="left")
        self.val_var = tk.StringVar(value=default)
        self.val_lbl = tk.Label(
            self,
            textvariable=self.val_var,
            bg=C["card"],
            fg=C["text"],
            font=("TkFixedFont", font_size, "bold"),
            anchor="e",
        )
        self.val_lbl.pack(side="right")

    def set(self, value: str, color: Optional[str] = None) -> None:
        self.val_var.set(value)
        if color is not None:
            self.val_lbl.config(fg=color)


class GForceBubble(tk.Frame):
    """LSM6DSOX 2D g-force bubble target with peak marker and axis readouts."""

    def __init__(self, parent: tk.Widget, size: int = 116, max_g: float = 2.0):
        super().__init__(parent, bg=C["card"])
        self.size = size
        self.max_g = max_g
        self.peak_g = 0.0

        self.canvas = tk.Canvas(
            self, width=size, height=size, bg=C["surface"], highlightthickness=0
        )
        self.canvas.pack(anchor="center")

        self.readout_var = tk.StringVar(value="X:+0.00  Y:+0.00  Z:+1.00 g")
        tk.Label(
            self,
            textvariable=self.readout_var,
            bg=C["card"],
            fg=C["text"],
            font=("TkFixedFont", 8),
        ).pack(anchor="center", pady=(3, 0))

        bottom = tk.Frame(self, bg=C["card"])
        bottom.pack(fill="x", pady=(1, 0))
        self.peak_var = tk.StringVar(value="Peak: 0.00 g")
        tk.Label(
            bottom,
            textvariable=self.peak_var,
            bg=C["card"],
            fg=C["muted"],
            font=("TkDefaultFont", 8),
        ).pack(side="left")
        tk.Button(
            bottom,
            text="Reset Peak",
            command=self.reset_peak,
            bg=C["button"],
            fg=C["text"],
            activebackground=C["button_hover"],
            activeforeground=C["text"],
            relief="flat",
            font=("TkDefaultFont", 7),
            padx=5,
            pady=1,
        ).pack(side="right")

        self._draw_static()
        self.dot_id = self.canvas.create_oval(
            0, 0, 0, 0, fill=C["accent"], outline=C["text"], width=1
        )
        self.update_g(0.0, 0.0, 1.0)

    def _draw_static(self) -> None:
        s = self.size
        c = s / 2.0
        r_max = c - 8
        for frac in (0.25, 0.5, 0.75, 1.0):
            r = r_max * frac
            self.canvas.create_oval(
                c - r, c - r, c + r, c + r, outline=C["divider"], width=1
            )
        self.canvas.create_line(c, 8, c, s - 8, fill=C["divider"], dash=(2, 2))
        self.canvas.create_line(8, c, s - 8, c, fill=C["divider"], dash=(2, 2))
        self.canvas.create_text(c, 10, text="F", fill=C["muted"], font=("TkDefaultFont", 6))
        self.canvas.create_text(c, s - 10, text="B", fill=C["muted"], font=("TkDefaultFont", 6))
        self.canvas.create_text(10, c, text="L", fill=C["muted"], font=("TkDefaultFont", 6))
        self.canvas.create_text(s - 10, c, text="R", fill=C["muted"], font=("TkDefaultFont", 6))

    def reset_peak(self) -> None:
        self.peak_g = 0.0
        self.peak_var.set("Peak: 0.00 g")

    def update_g(
        self, gx: Optional[float], gy: Optional[float], gz: Optional[float]
    ) -> None:
        x = gx if gx is not None else 0.0
        y = gy if gy is not None else 0.0
        z = gz if gz is not None else 0.0

        lat_mag = math.hypot(x, y)
        if lat_mag > self.peak_g:
            self.peak_g = lat_mag
            self.peak_var.set(f"Peak: {self.peak_g:.2f} g")

        c = self.size / 2.0
        r_max = c - 10
        clamped_mag = min(lat_mag, self.max_g)
        if lat_mag > 1e-6:
            nx = (x / lat_mag) * (clamped_mag / self.max_g)
            ny = (-y / lat_mag) * (clamped_mag / self.max_g)
        else:
            nx = ny = 0.0

        px = c + nx * r_max
        py = c + ny * r_max
        dot_r = 6
        color = C["good"] if lat_mag < 0.6 else (C["warn"] if lat_mag < 1.1 else C["bad"])
        self.canvas.coords(self.dot_id, px - dot_r, py - dot_r, px + dot_r, py + dot_r)
        self.canvas.itemconfig(self.dot_id, fill=color)
        self.readout_var.set(f"X:{x:+.2f}  Y:{y:+.2f}  Z:{z:+.2f} g")


class MagnetometerCompass(tk.Frame):
    """LIS3MDL circular compass rose with heading needle and raw uT values."""

    def __init__(self, parent: tk.Widget, size: int = 110):
        super().__init__(parent, bg=C["card"])
        self.size = size

        self.canvas = tk.Canvas(
            self, width=size, height=size, bg=C["surface"], highlightthickness=0
        )
        self.canvas.pack(anchor="center")

        self.heading_var = tk.StringVar(value="---° --")
        tk.Label(
            self,
            textvariable=self.heading_var,
            bg=C["card"],
            fg=C["text"],
            font=("TkDefaultFont", 10, "bold"),
        ).pack(anchor="center", pady=(2, 0))

        self.raw_var = tk.StringVar(value="uT X:-- Y:-- Z:--")
        tk.Label(
            self,
            textvariable=self.raw_var,
            bg=C["card"],
            fg=C["muted"],
            font=("TkFixedFont", 8),
        ).pack(anchor="center")

        self._draw_static()
        c = size / 2.0
        self.needle_id = self.canvas.create_line(
            c, c, c, 18, fill=C["accent"], width=3, arrow=tk.LAST
        )
        self.tail_id = self.canvas.create_line(
            c, c, c, size - 22, fill=C["muted"], width=2
        )
        self.canvas.create_oval(c - 3, c - 3, c + 3, c + 3, fill=C["text"], outline="")

    def _draw_static(self) -> None:
        s = self.size
        c = s / 2.0
        r = c - 8
        self.canvas.create_oval(c - r, c - r, c + r, c + r, outline=C["divider"], width=2)
        for deg in range(0, 360, 30):
            rad = math.radians(deg - 90)
            inner = r - (8 if deg % 90 == 0 else 4)
            self.canvas.create_line(
                c + math.cos(rad) * inner,
                c + math.sin(rad) * inner,
                c + math.cos(rad) * r,
                c + math.sin(rad) * r,
                fill=C["muted"] if deg % 90 == 0 else C["divider"],
                width=2 if deg % 90 == 0 else 1,
            )
        self.canvas.create_text(c, 16, text="N", fill=C["bad"], font=("TkDefaultFont", 7, "bold"))
        self.canvas.create_text(c, s - 16, text="S", fill=C["muted"], font=("TkDefaultFont", 7))
        self.canvas.create_text(16, c, text="W", fill=C["muted"], font=("TkDefaultFont", 7))
        self.canvas.create_text(s - 16, c, text="E", fill=C["muted"], font=("TkDefaultFont", 7))

    def update_mag(
        self,
        mx: Optional[float],
        my: Optional[float],
        mz: Optional[float],
        heading_deg: Optional[float] = None,
    ) -> None:
        if heading_deg is None and mx is not None and my is not None:
            heading_deg = (math.degrees(math.atan2(my, mx)) + 360.0) % 360.0

        c = self.size / 2.0
        r_tip = c - 18
        r_tail = c - 26
        if heading_deg is not None:
            rad = math.radians(heading_deg - 90.0)
            self.canvas.coords(
                self.needle_id,
                c,
                c,
                c + math.cos(rad) * r_tip,
                c + math.sin(rad) * r_tip,
            )
            self.canvas.coords(
                self.tail_id,
                c,
                c,
                c - math.cos(rad) * r_tail,
                c - math.sin(rad) * r_tail,
            )
            self.heading_var.set(f"{heading_deg:05.1f}° {_cardinal_from_deg(heading_deg)}")
        else:
            self.heading_var.set("---° --")

        if mx is not None and my is not None and mz is not None:
            self.raw_var.set(f"uT {mx:+.0f} {my:+.0f} {mz:+.0f}")
        else:
            self.raw_var.set("uT X:-- Y:-- Z:--")


class SensorsTab(tk.Frame):
    """Unified Sensors tab combining SCD-30, INA228, LSM6DSOX, LIS3MDL, and GPS."""

    def __init__(self, parent: tk.Widget):
        super().__init__(parent, bg=C["bg"])

        # Balanced 3-column grid filling full 7-inch screen space
        self.columnconfigure(0, weight=1, uniform="col")
        self.columnconfigure(1, weight=1, uniform="col")
        self.columnconfigure(2, weight=1, uniform="col")
        self.rowconfigure(0, weight=1)

        # --- Column 0: Motion (LSM6DSOX + LIS3MDL) ---
        col_motion = tk.Frame(self, bg=C["bg"])
        col_motion.grid(row=0, column=0, sticky="nsew", padx=(6, 3), pady=6)
        col_motion.rowconfigure(0, weight=1)
        col_motion.rowconfigure(1, weight=1)
        col_motion.columnconfigure(0, weight=1)

        self.card_imu = SectionCard(col_motion, "LSM6DSOX · Accel / Gyro")
        self.card_imu.grid(row=0, column=0, sticky="nsew", pady=(0, 3))
        self.g_bubble = GForceBubble(self.card_imu.body, size=116, max_g=2.0)
        self.g_bubble.pack(fill="both", expand=True)
        self.gyro_var = tk.StringVar(value="Gyro °/s  X:--  Y:--  Z:--")
        tk.Label(
            self.card_imu.body,
            textvariable=self.gyro_var,
            bg=C["card"],
            fg=C["muted"],
            font=("TkFixedFont", 7),
        ).pack(anchor="center", pady=(1, 0))

        self.card_mag = SectionCard(col_motion, "LIS3MDL · Magnetometer")
        self.card_mag.grid(row=1, column=0, sticky="nsew", pady=(3, 0))
        self.compass = MagnetometerCompass(self.card_mag.body, size=110)
        self.compass.pack(fill="both", expand=True)

        # --- Column 1: Environment & Power (SCD-30 + INA228) ---
        col_env = tk.Frame(self, bg=C["bg"])
        col_env.grid(row=0, column=1, sticky="nsew", padx=3, pady=6)
        col_env.rowconfigure(0, weight=1)
        col_env.rowconfigure(1, weight=1)
        col_env.columnconfigure(0, weight=1)

        self.card_scd = SectionCard(col_env, "SCD-30 · Cabin Air")
        self.card_scd.grid(row=0, column=0, sticky="nsew", pady=(0, 3))
        scd_grid = self.card_scd.body
        scd_grid.columnconfigure(0, weight=1)
        scd_grid.columnconfigure(1, weight=1)
        scd_grid.rowconfigure(0, weight=1)
        scd_grid.rowconfigure(1, weight=1)

        self.scd_co2 = MetricBlock(
            scd_grid, "CO2 (ppm)", "--", font_size=22, sub_default="Air Quality"
        )
        self.scd_co2.grid(row=0, column=0, columnspan=2, sticky="nsew", pady=(0, 4))

        tk.Frame(scd_grid, bg=C["divider"], height=1).grid(
            row=1, column=0, columnspan=2, sticky="new", pady=(0, 4)
        )

        self.scd_temp = TempReadout(scd_grid, label="TEMP", f_font_size=17, c_font_size=9)
        self.scd_temp.grid(row=1, column=0, sticky="nsew", pady=(6, 0))

        self.scd_rh = MetricBlock(scd_grid, "HUMIDITY", "--.- %", font_size=17)
        self.scd_rh.grid(row=1, column=1, sticky="nsew", pady=(6, 0))

        self.card_ina = SectionCard(col_env, "INA228 · Vehicle Power")
        self.card_ina.grid(row=1, column=0, sticky="nsew", pady=(3, 0))
        ina_grid = self.card_ina.body
        ina_grid.columnconfigure(0, weight=1)
        ina_grid.columnconfigure(1, weight=1)
        ina_grid.rowconfigure(0, weight=1)
        ina_grid.rowconfigure(1, weight=1)
        ina_grid.rowconfigure(2, weight=1)

        self.ina_volt = MetricBlock(ina_grid, "BUS VOLTAGE", "--.-- V", font_size=17)
        self.ina_volt.grid(row=0, column=0, sticky="nsew")

        self.ina_curr = MetricBlock(ina_grid, "CURRENT", "--.-- A", font_size=17)
        self.ina_curr.grid(row=0, column=1, sticky="nsew")

        tk.Frame(ina_grid, bg=C["divider"], height=1).grid(
            row=1, column=0, columnspan=2, sticky="new", pady=(2, 2)
        )

        self.ina_pwr = MetricBlock(ina_grid, "POWER", "--.- W", font_size=15)
        self.ina_pwr.grid(row=1, column=0, sticky="nsew", pady=(5, 0))

        self.ina_temp = TempReadout(ina_grid, label="DIE TEMP", f_font_size=14, c_font_size=8)
        self.ina_temp.grid(row=1, column=1, sticky="nsew", pady=(5, 0))

        self.ina_shunt = KeyValueRow(ina_grid, "Shunt:", "-- mV", font_size=9)
        self.ina_shunt.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(4, 0))

        # --- Column 2: Ultimate GPS V3 ---
        col_gps = tk.Frame(self, bg=C["bg"])
        col_gps.grid(row=0, column=2, sticky="nsew", padx=(3, 6), pady=6)
        col_gps.rowconfigure(0, weight=1)
        col_gps.columnconfigure(0, weight=1)

        self.card_gps = SectionCard(col_gps, "Ultimate GPS V3")
        self.card_gps.grid(row=0, column=0, sticky="nsew")
        gps_body = self.card_gps.body

        fix_bar = tk.Frame(gps_body, bg=C["card"])
        fix_bar.pack(fill="x", pady=(0, 6))
        self.gps_fix_var = tk.StringVar(value="NO FIX")
        self.gps_fix_lbl = tk.Label(
            fix_bar,
            textvariable=self.gps_fix_var,
            bg=C["bad"],
            fg="#FFFFFF",
            font=("TkDefaultFont", 8, "bold"),
            padx=8,
            pady=2,
        )
        self.gps_fix_lbl.pack(side="left")
        self.gps_sat_var = tk.StringVar(value="Sats: --")
        tk.Label(
            fix_bar,
            textvariable=self.gps_sat_var,
            bg=C["card"],
            fg=C["text"],
            font=("TkFixedFont", 9, "bold"),
        ).pack(side="right")

        self.gps_speed = MetricBlock(
            gps_body, "SPEED", "--.- mph", font_size=22, sub_default="--.- km/h"
        )
        self.gps_speed.pack(fill="x", pady=(2, 6))

        tk.Frame(gps_body, bg=C["divider"], height=1).pack(fill="x", pady=4)

        self.gps_lat = KeyValueRow(gps_body, "Latitude:", "--")
        self.gps_lat.pack(fill="x", pady=2)
        self.gps_lon = KeyValueRow(gps_body, "Longitude:", "--")
        self.gps_lon.pack(fill="x", pady=2)
        self.gps_alt = KeyValueRow(gps_body, "Altitude:", "-- ft (-- m)")
        self.gps_alt.pack(fill="x", pady=2)
        self.gps_course = KeyValueRow(gps_body, "Course:", "--°")
        self.gps_course.pack(fill="x", pady=2)
        self.gps_hdop = KeyValueRow(gps_body, "HDOP:", "--")
        self.gps_hdop.pack(fill="x", pady=2)

        tk.Frame(gps_body, bg=C["divider"], height=1).pack(fill="x", pady=6)

        tk.Label(
            gps_body,
            text="GPS DATE / TIME",
            bg=C["card"],
            fg=C["muted"],
            font=("TkDefaultFont", 7, "bold"),
        ).pack(anchor="center")
        self.gps_time_var = tk.StringVar(value="--/--/---- --:--:--")
        tk.Label(
            gps_body,
            textvariable=self.gps_time_var,
            bg=C["card"],
            fg=C["text"],
            font=("TkFixedFont", 10, "bold"),
        ).pack(anchor="center", pady=(2, 0))

    def update_data(self, data: dict[str, Any]) -> None:
        """Safely refresh all sensor cards using defensive .get() lookups."""
        # --- SCD-30 ---
        co2 = _to_float(_pick(data, "co2_ppm", "scd_co2", "co2"))
        scd_t = _to_float(_pick(data, "scd_temp_c", "temp_c", "cabin_temp_c"))
        scd_rh = _to_float(_pick(data, "scd_humidity", "humidity", "rh"))
        scd_online = data.get("scd_online", co2 is not None or scd_t is not None)
        self.card_scd.set_online(bool(scd_online) if scd_online is not None else None)
        if co2 is not None:
            if co2 < 1000:
                col, label = C["good"], "Fresh"
            elif co2 < 2000:
                col, label = C["warn"], "Moderate"
            else:
                col, label = C["bad"], "High — Ventilate"
            self.scd_co2.set(f"{co2:.0f}", color=col, sub=label)
        else:
            self.scd_co2.set("--", color=C["text"], sub="Waiting...")
        self.scd_temp.set_celsius(scd_t)
        self.scd_rh.set(f"{scd_rh:.1f} %" if scd_rh is not None else "--.- %")

        # --- INA228 ---
        ina_v = _to_float(_pick(data, "ina_v", "bus_v", "voltage_v", "voltage"))
        ina_a = _to_float(_pick(data, "ina_a", "current_a", "current"))
        ina_w = _to_float(_pick(data, "ina_w", "power_w", "power"))
        if ina_w is None and ina_v is not None and ina_a is not None:
            ina_w = ina_v * ina_a
        ina_shunt_mv = _to_float(_pick(data, "ina_shunt_mv", "shunt_mv"))
        ina_temp_c = _to_float(_pick(data, "ina_temp_c", "die_temp_c"))
        ina_online = data.get("ina_online", ina_v is not None or ina_a is not None)
        self.card_ina.set_online(bool(ina_online) if ina_online is not None else None)
        if ina_v is not None:
            v_col = C["good"] if ina_v >= 12.2 else (C["warn"] if ina_v >= 11.8 else C["bad"])
            self.ina_volt.set(f"{ina_v:.2f} V", color=v_col)
        else:
            self.ina_volt.set("--.-- V", color=C["text"])
        self.ina_curr.set(f"{ina_a:+.2f} A" if ina_a is not None else "--.-- A")
        self.ina_pwr.set(f"{ina_w:.1f} W" if ina_w is not None else "--.- W")
        self.ina_temp.set_celsius(ina_temp_c)
        self.ina_shunt.set(f"{ina_shunt_mv:+.2f} mV" if ina_shunt_mv is not None else "-- mV")

        # --- LSM6DSOX ---
        ax = _to_float(_pick(data, "ax", "accel_x", "gx_g"))
        ay = _to_float(_pick(data, "ay", "accel_y", "gy_g"))
        az = _to_float(_pick(data, "az", "accel_z", "gz_g"))
        gx = _to_float(_pick(data, "gx", "gyro_x"))
        gy = _to_float(_pick(data, "gy", "gyro_y"))
        gz = _to_float(_pick(data, "gz", "gyro_z"))
        imu_online = data.get("imu_online", ax is not None or gx is not None)
        self.card_imu.set_online(bool(imu_online) if imu_online is not None else None)
        self.g_bubble.update_g(ax, ay, az)
        if gx is not None and gy is not None and gz is not None:
            self.gyro_var.set(f"Gyro °/s  X:{gx:+.1f}  Y:{gy:+.1f}  Z:{gz:+.1f}")
        else:
            self.gyro_var.set("Gyro °/s  X:--  Y:--  Z:--")

        # --- LIS3MDL ---
        mx = _to_float(_pick(data, "mx", "mag_x"))
        my = _to_float(_pick(data, "my", "mag_y"))
        mz = _to_float(_pick(data, "mz", "mag_z"))
        hdg = _to_float(_pick(data, "mag_heading", "heading_deg"))
        mag_online = data.get("mag_online", mx is not None or my is not None)
        self.card_mag.set_online(bool(mag_online) if mag_online is not None else None)
        self.compass.update_mag(mx, my, mz, heading_deg=hdg)

        # --- GPS ---
        fix_raw = data.get("gps_fix")
        has_fix = bool(fix_raw) if fix_raw is not None else False
        sats = _pick(data, "gps_sats", "sats")
        lat = _to_float(_pick(data, "gps_lat", "lat"))
        lon = _to_float(_pick(data, "gps_lon", "lon"))
        speed_mph = _to_float(_pick(data, "gps_speed_mph", "speed_mph"))
        speed_kmh = _to_float(_pick(data, "gps_speed_kmh", "speed_kmh"))
        if speed_mph is None and speed_kmh is not None:
            speed_mph = speed_kmh * 0.621371
        if speed_kmh is None and speed_mph is not None:
            speed_kmh = speed_mph / 0.621371
        alt_m = _to_float(_pick(data, "gps_alt_m", "alt_m"))
        course = _to_float(_pick(data, "gps_course", "course_deg"))
        hdop = _to_float(_pick(data, "gps_hdop", "hdop"))
        gps_dt = _pick(data, "gps_datetime", "gps_time")

        self.card_gps.set_online(has_fix)
        if has_fix:
            self.gps_fix_var.set("FIX LOCKED")
            self.gps_fix_lbl.config(bg=C["good"])
        else:
            self.gps_fix_var.set("NO FIX")
            self.gps_fix_lbl.config(bg=C["bad"])
        self.gps_sat_var.set(f"Sats: {sats}" if sats is not None else "Sats: --")
        self.gps_speed.set(
            f"{speed_mph:.1f} mph" if speed_mph is not None else "--.- mph",
            sub=f"{speed_kmh:.1f} km/h" if speed_kmh is not None else "--.- km/h",
        )
        self.gps_lat.set(f"{lat:.5f}" if lat is not None else "--")
        self.gps_lon.set(f"{lon:.5f}" if lon is not None else "--")
        if alt_m is not None:
            alt_ft = alt_m * 3.28084
            self.gps_alt.set(f"{alt_ft:.0f} ft ({alt_m:.0f} m)")
        else:
            self.gps_alt.set("-- ft (-- m)")
        self.gps_course.set(f"{course:.1f}°" if course is not None else "--°")
        self.gps_hdop.set(f"{hdop:.2f}" if hdop is not None else "--")
        self.gps_time_var.set(str(gps_dt) if gps_dt else "--/--/---- --:--:--")


class UpdateProgressDialog(tk.Toplevel):
    """Modal pop-up window showing SW Update progress and curl/bossac output."""

    def __init__(self, parent: tk.Widget, title: str = "YukonFeather SW Update"):
        super().__init__(parent)
        self.title(title)
        self.configure(bg=C["bg"])
        self.geometry("680x390")
        self.transient(parent)
        self.grab_set()
        self.protocol("WM_DELETE_WINDOW", self._on_close_attempt)
        self._running = True

        self.status_var = tk.StringVar(value="Starting update...")
        tk.Label(
            self,
            textvariable=self.status_var,
            bg=C["bg"],
            fg=C["accent"],
            font=("TkDefaultFont", 11, "bold"),
            anchor="w",
        ).pack(fill="x", padx=12, pady=(10, 4))

        self.pbar = ttk.Progressbar(self, mode="indeterminate")
        self.pbar.pack(fill="x", padx=12, pady=(0, 8))
        self.pbar.start(15)

        log_frame = tk.Frame(
            self, bg=C["surface"], highlightbackground=C["divider"], highlightthickness=1
        )
        log_frame.pack(fill="both", expand=True, padx=12, pady=(0, 8))

        self.log_text = tk.Text(
            log_frame,
            bg=C["surface"],
            fg=C["text"],
            font=("TkFixedFont", 8),
            wrap="word",
            state="disabled",
            relief="flat",
        )
        sb = tk.Scrollbar(log_frame, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.log_text.pack(side="left", fill="both", expand=True, padx=4, pady=4)

        btn_row = tk.Frame(self, bg=C["bg"])
        btn_row.pack(fill="x", padx=12, pady=(0, 10))
        self.close_btn = tk.Button(
            btn_row,
            text="Running...",
            command=self.destroy,
            state="disabled",
            bg=C["button"],
            fg=C["text"],
            font=("TkDefaultFont", 9, "bold"),
            padx=14,
            pady=4,
            relief="flat",
        )
        self.close_btn.pack(side="right")

    def _on_close_attempt(self) -> None:
        if not self._running:
            self.destroy()

    def set_status(self, text: str) -> None:
        self.status_var.set(text)

    def append_log(self, line: str) -> None:
        self.log_text.configure(state="normal")
        self.log_text.insert("end", line + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def finish(self, ok: bool, summary: str) -> None:
        self._running = False
        self.pbar.stop()
        self.pbar.configure(mode="determinate", maximum=100, value=100)
        self.status_var.set(("SUCCESS: " if ok else "FAILED: ") + summary)
        self.close_btn.configure(text="Close", state="normal")
