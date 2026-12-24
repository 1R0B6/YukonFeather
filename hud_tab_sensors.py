#!/usr/bin/env python3
"""
hud_tab_sensors.py
Sensor dashboard tabs for the 7" (800x480) HUD (optimized for RPi 3):
  - PowerTab  (Tab 2): INA228 voltage gauge, metrics, persistent history chart, current bar
  - ImuTab    (Tab 3): LSM6DSOX accel/gyro + INT counters & LIS3MDL compass (dirty-checked!)
  - CabinTab  (Tab 4): SCD-30 CO2 gauge (Feather UART), temp/dew point, %RH bar, trend chart

Version: V0.1.1.2
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

from config import (
    ACCENT_AMBER,
    ACCENT_BLUE,
    ACCENT_CYAN,
    ACCENT_GREEN,
    ACCENT_MINT,
    ACCENT_RED,
    ACCENT_YELLOW,
    BG_BAR,
    BG_CARD,
    BG_MAIN,
    BG_WELL,
    BORDER_SUBTLE,
    FG_DIM,
    FG_MUTED,
    FG_TEXT,
)
from hud_widgets import (
    CabinChartView,
    CurrentBarView,
    GyroBarsView,
    VoltageChartView,
    make_card,
    set_item_cached,
    set_widget_cached,
)

if TYPE_CHECKING:
    from logger_controller import LoggerController

__version__ = "0.1.1.2"
VERSION_TAG = "V0.1.1.2"


class PowerTab:
    def __init__(self, parent, controller: LoggerController) -> None:
        import tkinter as tk

        self._last_draw_sig = None
        self._cache: dict = {}

        parent.columnconfigure(0, weight=0, minsize=308)
        parent.columnconfigure(1, weight=1)
        parent.rowconfigure(0, weight=1)

        ina_left = tk.Frame(parent, bg=BG_MAIN)
        ina_left.grid(row=0, column=0, sticky="nsew", padx=3, pady=3)
        ina_right = tk.Frame(parent, bg=BG_MAIN)
        ina_right.grid(row=0, column=1, sticky="nsew", padx=3, pady=3)

        c_gauge, b_gauge = make_card(ina_left, "INA228 BUS VOLTAGE (6–18 V)", ACCENT_GREEN)
        c_gauge.pack(fill="x", pady=(0, 4))
        self.gauge_cv = tk.Canvas(b_gauge, width=292, height=192, bg=BG_CARD, highlightthickness=0)
        self.gauge_cv.pack(padx=4, pady=(0, 2))
        arc_box = (34, 14, 258, 238)
        self.gauge_cv.create_arc(arc_box, start=210, extent=-90, style="arc", width=15, outline=ACCENT_RED)
        self.gauge_cv.create_arc(arc_box, start=120, extent=-34, style="arc", width=15, outline=ACCENT_AMBER)
        self.gauge_cv.create_arc(arc_box, start=86, extent=-52, style="arc", width=15, outline=ACCENT_GREEN)
        self.gauge_cv.create_arc(arc_box, start=34, extent=-64, style="arc", width=15, outline=ACCENT_RED)
        for v_tick in (6, 9, 12, 15, 18):
            ang = math.radians(210.0 - ((v_tick - 6.0) / 12.0) * 240.0)
            tx = 146 + 88 * math.cos(ang)
            ty = 126 - 88 * math.sin(ang)
            self.gauge_cv.create_text(tx, ty, text=f"{v_tick}", fill=FG_MUTED, font=("DejaVu Sans Mono", 7))
        self.gauge_needle = self.gauge_cv.create_line(146, 126, 146, 48, fill=FG_TEXT, width=4, capstyle="round")
        self.gauge_cv.create_oval(138, 118, 154, 134, fill=FG_TEXT, outline=BG_CARD)
        self.gauge_txt_v = self.gauge_cv.create_text(146, 166, text="— V", fill=FG_MUTED, font=("DejaVu Sans", 19, "bold"))

        c_ina_stats, b_ina_stats = make_card(ina_left, "POWER METRICS", ACCENT_CYAN)
        c_ina_stats.pack(fill="both", expand=True)
        self.lbl_ina_stats = tk.Label(
            b_ina_stats, text="Waiting for INA228…", bg=BG_CARD, fg=FG_TEXT,
            font=("DejaVu Sans Mono", 9), justify="left", anchor="nw",
        )
        self.lbl_ina_stats.pack(fill="x", padx=10, pady=4)
        tk.Button(
            b_ina_stats, text="Reset Accumulators (r)", bg="#263547", fg=FG_TEXT,
            activebackground="#364B63", relief="flat", font=("DejaVu Sans", 9, "bold"),
            pady=8, command=lambda: controller.queue_command("r"),
        ).pack(fill="x", padx=8, pady=(2, 8))

        c_chart, b_chart = make_card(ina_right, "VOLTAGE HISTORY", ACCENT_GREEN)
        c_chart.pack(fill="both", expand=True, pady=(0, 4))
        self.chart_cv = tk.Canvas(b_chart, bg=BG_WELL, highlightthickness=0)
        self.chart_cv.pack(fill="both", expand=True, padx=6, pady=6)
        self._chart_view = VoltageChartView(self.chart_cv)

        c_curr, b_curr = make_card(ina_right, "SHUNT CURRENT DRAW", ACCENT_CYAN)
        c_curr.pack(fill="x")
        self.curr_cv = tk.Canvas(b_curr, height=62, bg=BG_CARD, highlightthickness=0)
        self.curr_cv.pack(fill="x", padx=6, pady=(2, 6))
        self._curr_view = CurrentBarView(self.curr_cv)

    def update(self, snap: dict) -> None:
        cw = max(320, self.chart_cv.winfo_width())
        ch = max(180, self.chart_cv.winfo_height())
        curr_w = max(200, self.curr_cv.winfo_width())
        sig = (snap["ina_seq"], cw, ch, curr_w)
        if sig == self._last_draw_sig:
            return
        self._last_draw_sig = sig

        ina_v = snap["ina_v"]
        if ina_v is not None:
            v_clamp = max(6.0, min(18.0, ina_v))
            rad = math.radians(210.0 - ((v_clamp - 6.0) / 12.0) * 240.0)
            self.gauge_cv.coords(
                self.gauge_needle, 146, 126, 146 + 80 * math.cos(rad), 126 - 80 * math.sin(rad)
            )
            col = ACCENT_GREEN if 12.2 <= ina_v <= 14.8 else (ACCENT_AMBER if 10.5 <= ina_v < 12.2 else ACCENT_RED)
            set_item_cached(self.gauge_cv, self.gauge_txt_v, self._cache, "v_txt", text=f"{ina_v:.2f} V", fill=col)
        else:
            set_item_cached(self.gauge_cv, self.gauge_txt_v, self._cache, "v_txt", text="— V", fill=FG_MUTED)

        if snap["ina_online"]:
            ina_shunt = snap["ina_shunt"]
            ina_curr = snap["ina_curr"]
            ina_pow = snap["ina_pow"]
            ina_en = snap["ina_en"]
            ina_die = snap["ina_die"]
            stats_txt = (
                (f"Shunt mV : {ina_shunt:.3f}\n" if ina_shunt is not None else "Shunt mV : —\n")
                + (f"Current  : {ina_curr:+.3f} A\n" if ina_curr is not None else "Current  : —\n")
                + (f"Power    : {ina_pow:.3f} W\n" if ina_pow is not None else "Power    : —\n")
                + (f"Energy   : {ina_en:.2f} J\n" if ina_en is not None else "Energy   : —\n")
                + (f"Die Temp : {ina_die:.1f} °C\n" if ina_die is not None else "Die Temp : —\n")
                + f"ALERT D9 : {'ACTIVE!' if snap['ina_alrt'] else 'Clear'}"
            )
        else:
            stats_txt = "INA228 OFFLINE / waiting…"
        set_widget_cached(self.lbl_ina_stats, self._cache, "stats", text=stats_txt)

        self._chart_view.update(snap["hist_ina_v"], snap["hist_can_v"], cw, ch)
        self._curr_view.update(snap["ina_curr"], curr_w)


class ImuTab:
    def __init__(self, parent) -> None:
        import tkinter as tk

        self._last_sig = None
        self._cache: dict = {}

        for c in range(3):
            parent.columnconfigure(c, weight=1, uniform="imu")
        parent.rowconfigure(0, weight=1)

        c_acc, b_acc = make_card(parent, "ACCEL G-FORCE (X / Y / Z)", ACCENT_CYAN)
        c_acc.grid(row=0, column=0, sticky="nsew", padx=3, pady=3)
        self.acc_cv = tk.Canvas(b_acc, width=228, height=212, bg=BG_WELL, highlightthickness=0)
        self.acc_cv.pack(padx=6, pady=4)
        self.acc_cx, self.acc_cy, self.acc_r = 104, 106, 84
        cx, cy, r = self.acc_cx, self.acc_cy, self.acc_r
        self.acc_cv.create_oval(cx - r, cy - r, cx + r, cy + r, outline="#304054", width=2)
        self.acc_cv.create_oval(cx - r // 2, cy - r // 2, cx + r // 2, cy + r // 2, outline="#212C3B")
        self.acc_cv.create_line(cx - r, cy, cx + r, cy, fill="#212C3B")
        self.acc_cv.create_line(cx, cy - r, cx, cy + r, fill="#212C3B")
        self.acc_cv.create_text(cx + r - 11, cy - 10, text="+X", fill=FG_MUTED, font=("DejaVu Sans Mono", 7))
        self.acc_cv.create_text(cx + 12, cy - r + 10, text="+Y", fill=FG_MUTED, font=("DejaVu Sans Mono", 7))
        self.acc_cv.create_text(cx, cy + r - 10, text="±2g", fill=FG_DIM, font=("DejaVu Sans Mono", 7))
        self.acc_dot = self.acc_cv.create_oval(cx - 8, cy - 8, cx + 8, cy + 8, fill=ACCENT_CYAN, outline="white")
        self.acc_cv.create_rectangle(204, 24, 218, 188, fill=BG_BAR, outline="")
        self.acc_cv.create_line(201, 106, 221, 106, fill=FG_MUTED)
        self.acc_cv.create_text(211, 14, text="Z", fill=FG_MUTED, font=("DejaVu Sans Mono", 7, "bold"))
        self.az_rect = self.acc_cv.create_rectangle(205, 106, 217, 106, fill=ACCENT_AMBER, width=0)
        self.lbl_acc_txt = tk.Label(
            b_acc, text="ax: —\nay: —\naz: —", bg=BG_CARD, fg=FG_TEXT,
            font=("DejaVu Sans Mono", 9), justify="left",
        )
        self.lbl_acc_txt.pack(anchor="w", padx=12, pady=4)

        c_gyr, b_gyr = make_card(parent, "GYROSCOPE (°/s) & INT", ACCENT_GREEN)
        c_gyr.grid(row=0, column=1, sticky="nsew", padx=3, pady=3)
        self.gyr_cv = tk.Canvas(b_gyr, width=228, height=212, bg=BG_WELL, highlightthickness=0)
        self.gyr_cv.pack(padx=6, pady=4)
        self._gyro_view = GyroBarsView(self.gyr_cv)
        self.lbl_gyr_txt = tk.Label(
            b_gyr, text="IMU Temp   : —\nINT1 Wakes : —\nINT2 DRDY  : —",
            bg=BG_CARD, fg=FG_TEXT, font=("DejaVu Sans Mono", 9), justify="left",
        )
        self.lbl_gyr_txt.pack(anchor="w", padx=12, pady=4)

        c_mag, b_mag = make_card(parent, "COMPASS / LIS3MDL", ACCENT_YELLOW)
        c_mag.grid(row=0, column=2, sticky="nsew", padx=3, pady=3)
        self.mag_cv = tk.Canvas(b_mag, width=228, height=212, bg=BG_WELL, highlightthickness=0)
        self.mag_cv.pack(padx=6, pady=4)
        self.mcx, self.mcy, self.mr = 114, 106, 84
        mcx, mcy, mr = self.mcx, self.mcy, self.mr
        self.mag_cv.create_oval(mcx - mr, mcy - mr, mcx + mr, mcy + mr, outline="#304054", width=2)
        for deg in range(0, 360, 30):
            rad = math.radians(deg)
            r_in = mr - (8 if deg % 90 == 0 else 4)
            self.mag_cv.create_line(
                mcx + r_in * math.sin(rad), mcy - r_in * math.cos(rad),
                mcx + mr * math.sin(rad), mcy - mr * math.cos(rad),
                fill="#4A5B73" if deg % 90 == 0 else "#2B3749", width=2 if deg % 90 == 0 else 1,
            )
        for deg, lab, col in [(0, "N", ACCENT_RED), (90, "E", FG_MUTED), (180, "S", FG_MUTED), (270, "W", FG_MUTED)]:
            rad = math.radians(deg)
            self.mag_cv.create_text(
                mcx + (mr - 18) * math.sin(rad), mcy - (mr - 18) * math.cos(rad),
                text=lab, fill=col, font=("DejaVu Sans", 10, "bold"),
            )
        self.mag_needle = self.mag_cv.create_line(mcx, mcy, mcx, mcy - mr + 28, fill=ACCENT_YELLOW, width=4, arrow="last")
        self.mag_cv.create_oval(mcx - 5, mcy - 5, mcx + 5, mcy + 5, fill=FG_TEXT, outline="")
        self.mag_hdg_txt = self.mag_cv.create_text(mcx, mcy + 34, text="—°", fill=ACCENT_YELLOW, font=("DejaVu Sans", 13, "bold"))
        self.lbl_mag_txt = tk.Label(
            b_mag, text="mx/my/mz (µT):\n—\nSTATUS: —", bg=BG_CARD, fg=FG_TEXT,
            font=("DejaVu Sans Mono", 9), justify="left",
        )
        self.lbl_mag_txt.pack(anchor="w", padx=12, pady=4)

    def update(self, snap: dict) -> None:
        ax, ay, az = snap["ax"], snap["ay"], snap["az"]
        gx, gy, gz = snap["gx"], snap["gy"], snap["gz"]
        mx, my, mz = snap["mx"], snap["my"], snap["mz"]
        hdg = snap["hdg"]
        imu_t = snap["imu_t"]
        t_r = round(imu_t, 1) if imu_t is not None else None
        sig = (
            round(ax, 2), round(ay, 2), round(az, 2),
            round(gx, 1), round(gy, 1), round(gz, 1),
            round(mx, 1), round(my, 1), round(mz, 1),
            round(hdg, 1), t_r, snap["imu_wakes"], snap["imu_drdy"], snap["mag_st"],
        )
        if sig == self._last_sig:
            return
        self._last_sig = sig

        acc_sig = sig[:3]
        if self._cache.get("acc_sig") != acc_sig:
            self._cache["acc_sig"] = acc_sig
            gx_g = max(-2.0, min(2.0, ax / 9.80665))
            gy_g = max(-2.0, min(2.0, ay / 9.80665))
            dx = self.acc_cx + (gx_g / 2.0) * (self.acc_r - 10)
            dy = self.acc_cy - (gy_g / 2.0) * (self.acc_r - 10)
            self.acc_cv.coords(self.acc_dot, dx - 8, dy - 8, dx + 8, dy + 8)
            gz_g = max(-2.0, min(2.0, az / 9.80665))
            z_end = 106 - (gz_g / 2.0) * 80
            self.acc_cv.coords(self.az_rect, 205, min(106, z_end), 217, max(106, z_end))
            set_widget_cached(
                self.lbl_acc_txt, self._cache, "acc_txt",
                text=f"ax: {ax:+.2f} m/s²\nay: {ay:+.2f} m/s²\naz: {az:+.2f} m/s²",
            )

        gyr_sig = sig[3:6]
        if self._cache.get("gyr_sig") != gyr_sig:
            self._cache["gyr_sig"] = gyr_sig
            self._gyro_view.update(gx, gy, gz)

        t_str = f"{imu_t:.1f} °C" if imu_t is not None else "—"
        set_widget_cached(
            self.lbl_gyr_txt, self._cache, "gyr_txt",
            text=f"IMU Temp   : {t_str}\nINT1 Wakes : {snap['imu_wakes']}\nINT2 DRDY  : {snap['imu_drdy']}",
        )

        mag_sig = (sig[9],)
        if self._cache.get("hdg_sig") != mag_sig:
            self._cache["hdg_sig"] = mag_sig
            hrad = math.radians(hdg)
            self.mag_cv.coords(
                self.mag_needle,
                self.mcx,
                self.mcy,
                self.mcx + (self.mr - 28) * math.sin(hrad),
                self.mcy - (self.mr - 28) * math.cos(hrad),
            )
            set_item_cached(self.mag_cv, self.mag_hdg_txt, self._cache, "hdg_txt", text=f"{hdg:.1f}°")

        set_widget_cached(
            self.lbl_mag_txt, self._cache, "mag_txt",
            text=f"mx/my/mz (µT):\n{mx:+.1f} / {my:+.1f} / {mz:+.1f}\nSTATUS: {snap['mag_st']}",
        )


class CabinTab:
    def __init__(self, parent) -> None:
        import tkinter as tk

        self._last_draw_sig = None
        self._cache: dict = {}

        parent.columnconfigure(0, weight=0, minsize=316)
        parent.columnconfigure(1, weight=1)
        parent.rowconfigure(0, weight=0, minsize=216)
        parent.rowconfigure(1, weight=1)

        c_co2, b_co2 = make_card(parent, "CABIN CO₂ — SCD-30 (FEATHER UART)", ACCENT_MINT)
        c_co2.grid(row=0, column=0, sticky="nsew", padx=3, pady=3)
        self.co2_cv = tk.Canvas(b_co2, width=296, height=184, bg=BG_CARD, highlightthickness=0)
        self.co2_cv.pack(padx=4, pady=0)
        co2_box = (36, 12, 260, 236)
        self.co2_cv.create_arc(co2_box, start=210, extent=-69, style="arc", width=15, outline=ACCENT_GREEN)
        self.co2_cv.create_arc(co2_box, start=141, extent=-57, style="arc", width=15, outline=ACCENT_AMBER)
        self.co2_cv.create_arc(co2_box, start=84, extent=-114, style="arc", width=15, outline=ACCENT_RED)
        for ppm_tick in (400, 1000, 1500, 2000, 2500):
            ang = math.radians(210.0 - ((ppm_tick - 400.0) / 2100.0) * 240.0)
            tx = 148 + 86 * math.cos(ang)
            ty = 124 - 86 * math.sin(ang)
            lbl = (
                f"{ppm_tick // 1000}k"
                if ppm_tick in (1000, 2000)
                else ("1.5k" if ppm_tick == 1500 else ("2.5k" if ppm_tick == 2500 else "400"))
            )
            self.co2_cv.create_text(tx, ty, text=lbl, fill=FG_MUTED, font=("DejaVu Sans Mono", 7))
        self.co2_needle = self.co2_cv.create_line(148, 124, 148, 48, fill=FG_TEXT, width=4, capstyle="round")
        self.co2_cv.create_oval(140, 116, 156, 132, fill=FG_TEXT, outline=BG_CARD)
        self.co2_txt_val = self.co2_cv.create_text(148, 156, text="— ppm", fill=FG_MUTED, font=("DejaVu Sans", 18, "bold"))
        self.co2_txt_sub = self.co2_cv.create_text(148, 176, text="INIT", fill=FG_DIM, font=("DejaVu Sans Mono", 8, "bold"))

        c_env, b_env = make_card(parent, "TEMP, HUMIDITY & DEW POINT", ACCENT_BLUE)
        c_env.grid(row=0, column=1, sticky="nsew", padx=3, pady=3)
        env_top = tk.Frame(b_env, bg=BG_CARD)
        env_top.pack(fill="x", padx=10, pady=(6, 4))
        env_top.columnconfigure(0, weight=1)
        env_top.columnconfigure(1, weight=1)

        t_box = tk.Frame(env_top, bg=BG_WELL, highlightbackground=BORDER_SUBTLE, highlightthickness=1)
        t_box.grid(row=0, column=0, sticky="nsew", padx=(0, 4))
        tk.Label(t_box, text="TEMPERATURE", bg=BG_WELL, fg=FG_MUTED, font=("DejaVu Sans", 7, "bold")).pack(pady=(6, 0))
        self.lbl_scd_temp = tk.Label(t_box, text="— °C", bg=BG_WELL, fg=ACCENT_CYAN, font=("DejaVu Sans", 20, "bold"))
        self.lbl_scd_temp.pack()
        self.lbl_scd_tempf = tk.Label(t_box, text="— °F", bg=BG_WELL, fg=FG_MUTED, font=("DejaVu Sans", 9))
        self.lbl_scd_tempf.pack(pady=(0, 6))

        dp_box = tk.Frame(env_top, bg=BG_WELL, highlightbackground=BORDER_SUBTLE, highlightthickness=1)
        dp_box.grid(row=0, column=1, sticky="nsew", padx=(4, 0))
        tk.Label(dp_box, text="DEW POINT", bg=BG_WELL, fg=FG_MUTED, font=("DejaVu Sans", 7, "bold")).pack(pady=(6, 0))
        self.lbl_scd_dp = tk.Label(dp_box, text="— °C", bg=BG_WELL, fg=ACCENT_BLUE, font=("DejaVu Sans", 20, "bold"))
        self.lbl_scd_dp.pack()
        self.lbl_scd_dpf = tk.Label(dp_box, text="— °F", bg=BG_WELL, fg=FG_MUTED, font=("DejaVu Sans", 9))
        self.lbl_scd_dpf.pack(pady=(0, 6))

        tk.Label(
            b_env, text="RELATIVE HUMIDITY", bg=BG_CARD, fg=FG_MUTED,
            font=("DejaVu Sans", 7, "bold"), anchor="w",
        ).pack(fill="x", padx=12, pady=(4, 2))
        self.rh_bar_cv = tk.Canvas(b_env, height=24, bg=BG_BAR, highlightthickness=0)
        self.rh_bar_cv.pack(fill="x", padx=12)
        self.rh_rect = self.rh_bar_cv.create_rectangle(0, 0, 0, 24, fill=ACCENT_BLUE, width=0)
        self.rh_txt = self.rh_bar_cv.create_text(
            10, 12, text="— %RH", anchor="w", fill=FG_TEXT, font=("DejaVu Sans Mono", 9, "bold")
        )

        self.lbl_scd_meta = tk.Label(
            b_env, text="Status: INIT  |  Errors: 0  |  Src: Feather UART",
            bg=BG_CARD, fg=FG_MUTED, font=("DejaVu Sans Mono", 8), anchor="w",
        )
        self.lbl_scd_meta.pack(fill="x", padx=12, pady=(8, 4))

        c_cab_chart, b_cab_chart = make_card(parent, "CO₂ (ppm) & HUMIDITY (%RH) TREND", ACCENT_MINT)
        c_cab_chart.grid(row=1, column=0, columnspan=2, sticky="nsew", padx=3, pady=3)
        self.cab_chart_cv = tk.Canvas(b_cab_chart, bg=BG_WELL, highlightthickness=0)
        self.cab_chart_cv.pack(fill="both", expand=True, padx=6, pady=6)
        self._cab_chart_view = CabinChartView(self.cab_chart_cv)

    def update(self, snap: dict) -> None:
        cw = max(400, self.cab_chart_cv.winfo_width())
        ch = max(110, self.cab_chart_cv.winfo_height())
        rh_w = max(140, self.rh_bar_cv.winfo_width())
        sig = (snap["scd_seq"], cw, ch, rh_w)
        if sig == self._last_draw_sig:
            return
        self._last_draw_sig = sig

        scd_co2 = snap["scd_co2"]
        scd_status = snap["scd_status"]
        if scd_co2 is not None and scd_status == "ONLINE":
            p_clamp = max(400.0, min(2500.0, scd_co2))
            rad = math.radians(210.0 - ((p_clamp - 400.0) / 2100.0) * 240.0)
            self.co2_cv.coords(
                self.co2_needle, 148, 124, 148 + 78 * math.cos(rad), 124 - 78 * math.sin(rad)
            )
            if scd_co2 < 1000:
                col, qual = ACCENT_GREEN, "FRESH"
            elif scd_co2 < 1500:
                col, qual = ACCENT_AMBER, "ELEVATED — VENT"
            else:
                col, qual = ACCENT_RED, "HIGH — OPEN VENT"
            set_item_cached(self.co2_cv, self.co2_txt_val, self._cache, "co2_val", text=f"{scd_co2:.0f} ppm", fill=col)
            set_item_cached(self.co2_cv, self.co2_txt_sub, self._cache, "co2_sub", text=qual, fill=col)
        else:
            set_item_cached(self.co2_cv, self.co2_txt_val, self._cache, "co2_val", text="— ppm", fill=FG_MUTED)
            set_item_cached(
                self.co2_cv, self.co2_txt_sub, self._cache, "co2_sub", text=scd_status,
                fill=ACCENT_AMBER if scd_status == "OFFLINE" else FG_DIM,
            )

        scd_temp = snap["scd_temp"]
        if scd_temp is not None:
            set_widget_cached(self.lbl_scd_temp, self._cache, "temp", text=f"{scd_temp:.1f} °C")
            set_widget_cached(self.lbl_scd_tempf, self._cache, "tempf", text=f"{scd_temp * 9.0 / 5.0 + 32.0:.1f} °F")
        else:
            set_widget_cached(self.lbl_scd_temp, self._cache, "temp", text="— °C")
            set_widget_cached(self.lbl_scd_tempf, self._cache, "tempf", text="— °F")

        scd_dp = snap["scd_dp"]
        if scd_dp is not None:
            set_widget_cached(self.lbl_scd_dp, self._cache, "dp", text=f"{scd_dp:.1f} °C")
            set_widget_cached(self.lbl_scd_dpf, self._cache, "dpf", text=f"{scd_dp * 9.0 / 5.0 + 32.0:.1f} °F")
        else:
            set_widget_cached(self.lbl_scd_dp, self._cache, "dp", text="— °C")
            set_widget_cached(self.lbl_scd_dpf, self._cache, "dpf", text="— °F")

        scd_rh = snap["scd_rh"]
        if scd_rh is not None:
            rh_frac = max(0.0, min(1.0, scd_rh / 100.0))
            self.rh_bar_cv.coords(self.rh_rect, 0, 0, rh_frac * rh_w, 24)
            set_item_cached(
                self.rh_bar_cv, self.rh_rect, self._cache, "rh_fill",
                fill=ACCENT_BLUE if scd_rh < 70 else ACCENT_AMBER,
            )
            set_item_cached(self.rh_bar_cv, self.rh_txt, self._cache, "rh_txt", text=f"{scd_rh:.1f} %RH")
        else:
            self.rh_bar_cv.coords(self.rh_rect, 0, 0, 0, 24)
            set_item_cached(self.rh_bar_cv, self.rh_txt, self._cache, "rh_txt", text="— %RH")

        set_widget_cached(
            self.lbl_scd_meta, self._cache, "meta",
            text=f"Status: {scd_status}  |  Errors: {snap['scd_err']}  |  Src: Feather UART",
        )
        self._cab_chart_view.update(snap["hist_co2"], snap["hist_rh"], cw, ch)
