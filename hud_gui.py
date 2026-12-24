#!/usr/bin/env python3
"""
hud_gui.py
7" (800x480) HUD window shell: compact persistent top status bar (with live
Python/YukonFeather version pill), 7-tab ttk Notebook including Version tab
with boot-time module compatibility matrix, active-tab-only TelemetryState
snapshot collection, cached widget updates, and RPi 3-tuned refresh loop.

Version: V0.1.1.3
"""

from __future__ import annotations

import logging
import time
import traceback
from pathlib import Path
from typing import Optional

from config import (
    ACCENT_AMBER,
    ACCENT_CYAN,
    ACCENT_GREEN,
    ACCENT_RED,
    ACCENT_YELLOW,
    APP_NAME,
    BG_CARD,
    BG_MAIN,
    BG_TOP,
    BG_WELL,
    EXPECTED_MODULES,
    FG_MUTED,
    FG_TEXT,
    NEO_COLOR_MAP,
    UI_REFRESH_MS,
    VIEW_KEYS,
    WINDOW_HEIGHT,
    WINDOW_WIDTH,
)
from hud_tab_decoded import DecodedTab
from hud_tab_logs import GpsIntTab, RawCanTab
from hud_tab_sensors import CabinTab, ImuTab, PowerTab
from hud_widgets import (
    apply_hud_style,
    make_card,
    make_pill,
    open_sw_update_dialog,
    set_item_cached,
    set_widget_cached,
)
from logger_controller import LoggerController
from telemetry_state import TelemetryState
from utils import (
    check_module_versions,
    crash_requested,
    is_os_shutdown_requested,
    is_stopping,
    log_version_report,
    request_os_shutdown,
    restart_requested,
    stop_requested,
    ui_stop_requested,
)

__version__ = "0.1.1.3"
VERSION_TAG = "V0.1.1.3"

log = logging.getLogger("feather_logger")

_SCRIPT_DIR = Path(__file__).resolve().parent


def _snapshot_state(
    state: TelemetryState,
    now_mono: float,
    active_idx: int,
    last_raw_seq: int,
    last_int_seq: int,
) -> dict:
    """
    Copies ONLY the top-bar scalars plus fields required by the currently active
    tab under a single short lock acquisition (eliminates off-screen deque copies).
    """
    with state.lock:
        snap: dict = {
            # Top-bar lightweight scalars (always needed)
            "conn_status": state.conn_status,
            "uart_linked": state.uart_linked,
            "csv_name": state.csv_filename,
            "gps_locked": state.gps_filename_locked,
            "neo_led": state.neo_led,
            "can_total": state.can_rx_total,
            "int_total": state.int_total,
            "scd_co2": state.scd_co2_ppm,
            "scd_status": state.scd_status,
            "gps_en": state.gps_en,
            "gps_fix": state.gps_fix,
            "gps_sats": state.gps_sats,
        }

        if active_idx == 0:  # DecodedTab
            snap.update({
                "seen_ids": dict(state.last_seen_ids),
                "vin_514": state.vin_514,
                "vin_4e1": state.vin_4e1,
                "pwr_txt": state.power_mode_text,
                "pwr_col": state.power_mode_color,
                "rs_act": state.remote_start_active,
                "pwr_b7": state.pwr_b7_raw,
                "rpm": state.rpm_0c9,
                "clt_c": state.coolant_c_4c1,
                "can_v": state.can_volt_12a,
                "ina_online": state.ina_online,
                "ina_v": state.ina_bus_v,
                "cnt_3f9": state.counter_3f9,
                "cnt_3f9_hex": state.counter_3f9_hex,
                "b2_134": state.b2_134_hex,
                "f_134": state.full_134_hex,
                "f_191": state.frame_191_hex,
                "f_1ed": state.frame_1ed_hex,
                "b6_1ed": state.b6_1ed_raw,
                "f_1ef": state.frame_1ef_hex,
                "f_3c1": state.frame_3c1_hex,
                "f_3c9": state.frame_3c9_hex,
                "bench": dict(state.bench_frames),
                "fps": sum(1 for t in state.can_rx_window if now_mono - t <= 1.0),
                "last_stat_sweep": state.last_stat_sweep,
                "gps_mph": state.gps_mph,
                "gps_utc": state.gps_utc,
            })
        elif active_idx == 1:  # PowerTab
            snap.update({
                "ina_seq": state.ina_seq,
                "ina_online": state.ina_online,
                "ina_v": state.ina_bus_v,
                "can_v": state.can_volt_12a,
                "ina_shunt": state.ina_shunt_mv,
                "ina_curr": state.ina_curr_a,
                "ina_pow": state.ina_pow_w,
                "ina_en": state.ina_energy_j,
                "ina_die": state.ina_die_c,
                "ina_alrt": state.ina_alert,
                "hist_ina_v": list(state.ina_history_v),
                "hist_can_v": list(state.can_history_v),
            })
        elif active_idx == 2:  # ImuTab
            snap.update({
                "ax": state.ax,
                "ay": state.ay,
                "az": state.az,
                "gx": state.gx,
                "gy": state.gy,
                "gz": state.gz,
                "imu_t": state.imu_temp_c,
                "imu_wakes": state.imu_wakes,
                "imu_drdy": state.imu_drdy,
                "mx": state.mx,
                "my": state.my,
                "mz": state.mz,
                "hdg": state.hdg_deg,
                "mag_st": state.mag_st,
            })
        elif active_idx == 3:  # CabinTab
            snap.update({
                "scd_seq": state.scd_seq,
                "scd_err": state.scd_err_count,
                "scd_temp": state.scd_temp_c,
                "scd_rh": state.scd_rh_pct,
                "scd_dp": state.scd_dew_c,
                "hist_co2": list(state.scd_history_co2),
                "hist_rh": list(state.scd_history_rh),
            })
        elif active_idx == 4:  # GpsIntTab
            int_seq = state.int_seq
            snap.update({
                "last_stat_sweep": state.last_stat_sweep,
                "cands_3fx": {k: list(v) for k, v in state.fuel_candidates_3fx.items()},
                "gps_q": state.gps_q,
                "gps_hdop": state.gps_hdop,
                "gps_utc": state.gps_utc,
                "gps_lat": state.gps_lat,
                "gps_lon": state.gps_lon,
                "gps_mph": state.gps_mph,
                "gps_crs": state.gps_course,
                "gps_alt_m": state.gps_alt_m,
                "gps_alt_ft": state.gps_alt_ft,
                "int_seq": int_seq,
                "int_snap": list(state.int_events) if int_seq != last_int_seq else None,
            })
        elif active_idx == 5:  # RawCanTab
            raw_seq = state.raw_seq
            snap.update({
                "fps": sum(1 for t in state.can_rx_window if now_mono - t <= 1.0),
                "raw_seq": raw_seq,
                "raw_list": list(state.raw_frames) if raw_seq != last_raw_seq else None,
            })

    return snap


class VersionTab:
    """Displays feather_logger.py version, YukonFeather FW version, and boot module check."""

    def __init__(self, parent, initial_report: dict, on_rescan) -> None:
        import tkinter as tk

        self._cache: dict = {}
        self._report = initial_report

        parent.columnconfigure(0, weight=1, uniform="ver")
        parent.columnconfigure(1, weight=1, uniform="ver")
        parent.rowconfigure(0, weight=0, minsize=120)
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
        self.lbl_py_summary.pack(fill="x", padx=10, pady=(2, 6))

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

    def update(self, fw_ver: Optional[str], fw_src: str) -> None:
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


def build_and_run_gui(
    controller: LoggerController,
    state: TelemetryState,
    fullscreen: bool,
    version_report: Optional[dict] = None,
) -> None:
    import tkinter as tk
    from tkinter import ttk

    if version_report is None:
        version_report = check_module_versions(_SCRIPT_DIR, EXPECTED_MODULES, "feather_logger.py")
        log_version_report(version_report, log)

    active_report = [version_report]
    top_cache: dict = {}

    root = tk.Tk()
    root.title(f"{APP_NAME} V{version_report['main_version']} — 7\" HUD")
    root.geometry(f"{WINDOW_WIDTH}x{WINDOW_HEIGHT}")
    root.minsize(WINDOW_WIDTH, WINDOW_HEIGHT)
    root.configure(bg=BG_MAIN)
    if fullscreen:
        root.update_idletasks()
        sw = max(WINDOW_WIDTH, root.winfo_screenwidth())
        sh = max(WINDOW_HEIGHT, root.winfo_screenheight())
        # Explicit geometry fills the display cleanly even under bare xinit (no WM)
        root.geometry(f"{sw}x{sh}+0+0")
        try:
            root.attributes("-fullscreen", True)
        except tk.TclError:
            pass

    def on_crash_callback(exc_type, exc_value, exc_tb) -> None:
        log.error(
            "Unhandled GUI exception:\n%s",
            "".join(traceback.format_exception(exc_type, exc_value, exc_tb)),
        )
        crash_requested.set()
        stop_requested.set()
        controller.send_log_off_safe("gui_crash")
        try:
            root.destroy()
        except tk.TclError:
            pass

    root.report_callback_exception = on_crash_callback

    def on_close() -> None:
        if controller.fw_update_active.is_set() and not is_os_shutdown_requested():
            log.warning("Ignoring close request while firmware update is in progress.")
            return
        if not is_os_shutdown_requested():
            log.info("GUI close requested — sending LOG_OFF.")
            ui_stop_requested.set()
            stop_requested.set()
        try:
            root.destroy()
        except tk.TclError:
            pass

    def on_restart() -> None:
        if controller.fw_update_active.is_set():
            log.warning("Ignoring restart request while firmware update is in progress.")
            return
        log.info("GUI restart requested — exiting cleanly for systemd auto-restart.")
        restart_requested.set()
        try:
            root.destroy()
        except tk.TclError:
            pass

    def on_shutdown() -> None:
        if controller.fw_update_active.is_set():
            log.warning("Ignoring shutdown request while firmware update is in progress.")
            return
        log.warning("UI Shutdown confirmed — sending LOG_OFF + SHUTDOWN and halting Pi.")
        request_os_shutdown("ui")
        try:
            root.destroy()
        except tk.TclError:
            pass

    def set_fullscreen(enabled: bool) -> None:
        if enabled:
            sw = max(WINDOW_WIDTH, root.winfo_screenwidth())
            sh = max(WINDOW_HEIGHT, root.winfo_screenheight())
            root.geometry(f"{sw}x{sh}+0+0")
        else:
            root.geometry(f"{WINDOW_WIDTH}x{WINDOW_HEIGHT}+0+0")
        try:
            root.attributes("-fullscreen", enabled)
        except tk.TclError:
            pass

    def toggle_fullscreen(_event=None) -> None:
        try:
            cur_fs = bool(root.attributes("-fullscreen"))
        except tk.TclError:
            cur_fs = False
        set_fullscreen(not cur_fs)

    root.protocol("WM_DELETE_WINDOW", on_close)
    root.bind("<F11>", toggle_fullscreen)
    root.bind("<Escape>", lambda _e: set_fullscreen(False))

    apply_hud_style(root)

    # --- Compact Persistent Top Status Bar (40 px, budgeted for 800 px width) ---
    topbar = tk.Frame(root, bg=BG_TOP, height=40)
    topbar.pack(fill="x", side="top")
    topbar.pack_propagate(False)

    neo_canvas = tk.Canvas(topbar, width=16, height=16, bg=BG_TOP, highlightthickness=0)
    neo_canvas.pack(side="left", padx=(6, 2), pady=12)
    neo_dot = neo_canvas.create_oval(2, 2, 14, 14, fill=ACCENT_RED, outline="#3B4656")

    lbl_conn = tk.Label(topbar, text="SEARCHING", bg=BG_TOP, fg=ACCENT_AMBER, font=("DejaVu Sans", 8, "bold"))
    lbl_conn.pack(side="left", padx=(0, 4))

    lbl_file = tk.Label(topbar, text="CSV:—", bg=BG_TOP, fg=FG_TEXT, font=("DejaVu Sans Mono", 7))
    lbl_file.pack(side="left", padx=(0, 4))

    # Clickable compact version badge (Python + YukonFeather FW) -> opens Version tab
    lbl_ver_pill = make_pill(topbar, "PY — | FW —", "#1B2838", ACCENT_CYAN)
    lbl_ver_pill.pack(side="left", padx=(2, 2))
    lbl_ver_pill.configure(cursor="hand2")

    btn_stop = tk.Button(
        topbar, text="STOP", bg="#A82428", fg="white", activebackground="#D13438",
        font=("DejaVu Sans", 8, "bold"), relief="flat", padx=8, pady=4, command=on_close,
    )
    btn_stop.pack(side="right", padx=(2, 6), pady=5)

    btn_fw_update = tk.Button(
        topbar, text="SW Update", bg="#263547", fg=ACCENT_CYAN,
        activebackground="#364B63", font=("DejaVu Sans", 8, "bold"),
        relief="flat", padx=6, pady=4,
        command=lambda: open_sw_update_dialog(root, controller, btn_fw_update, on_shutdown=on_shutdown, on_restart=on_restart),
    )
    btn_fw_update.pack(side="right", padx=2, pady=5)

    lbl_gps_pill = make_pill(topbar, "NO FIX", "#331A1D", ACCENT_RED)
    lbl_gps_pill.pack(side="right", padx=2)

    lbl_co2_pill = make_pill(topbar, "CO2 —", "#1E2530", FG_MUTED)
    lbl_co2_pill.pack(side="right", padx=2)

    lbl_top_counts = tk.Label(topbar, text="RX:0 INT:0", bg=BG_TOP, fg=FG_MUTED, font=("DejaVu Sans Mono", 7))
    lbl_top_counts.pack(side="right", padx=4)

    # --- Notebook & Modular Tab Views ---
    nb = ttk.Notebook(root)
    nb.pack(fill="both", expand=True, padx=4, pady=(2, 4))

    f_dec, f_ina, f_imu, f_cab, f_gps, f_raw, f_ver = (ttk.Frame(nb) for _ in range(7))
    nb.add(f_dec, text="Decoded")
    nb.add(f_ina, text="Power")
    nb.add(f_imu, text="IMU/Mag")
    nb.add(f_cab, text="Cabin")
    nb.add(f_gps, text="GPS/INT")
    nb.add(f_raw, text="Raw CAN")
    nb.add(f_ver, text="Version")

    def rescan_versions() -> None:
        rep = check_module_versions(_SCRIPT_DIR, EXPECTED_MODULES, "feather_logger.py")
        active_report[0] = rep
        log_version_report(rep, log)
        ver_tab.set_report(rep)
        top_cache.pop("ver_pill", None)
        _update_ver_pill()

    decoded_tab = DecodedTab(f_dec)
    power_tab = PowerTab(f_ina, controller)
    imu_tab = ImuTab(f_imu)
    cabin_tab = CabinTab(f_cab)
    gps_tab = GpsIntTab(f_gps, controller)
    raw_tab = RawCanTab(f_raw)
    ver_tab = VersionTab(f_ver, version_report, rescan_versions)

    lbl_ver_pill.bind("<Button-1>", lambda _e: nb.select(f_ver))

    active_idx_ref = [0]

    def _update_ver_pill() -> tuple[Optional[str], str]:
        fw_ver, fw_src = controller.get_feather_fw_version()
        rep = active_report[0]
        py_short = rep["main_version"]
        fw_short = fw_ver.lstrip("Vv") if fw_ver else "—"
        if len(fw_short) > 8:
            fw_short = fw_short[:8]
        if not rep["overall_ok"]:
            p_txt, p_bg, p_fg = f"PY {py_short}! | FW {fw_short}", "#3D181B", ACCENT_RED
        elif rep["overall_status"] == "VALID (MIXED)":
            p_txt, p_bg, p_fg = f"PY {py_short} | FW {fw_short}", "#1B2838", ACCENT_CYAN
        else:
            p_txt, p_bg, p_fg = f"PY {py_short} | FW {fw_short}", "#143022", ACCENT_GREEN
        set_widget_cached(lbl_ver_pill, top_cache, "ver_pill", text=p_txt, bg=p_bg, fg=p_fg)
        return fw_ver, fw_src

    def refresh_once(force_raw: bool = False) -> None:
        if is_stopping():
            try:
                root.destroy()
            except tk.TclError:
                pass
            return

        now_mono = time.monotonic()
        active_idx = active_idx_ref[0]
        snap = _snapshot_state(state, now_mono, active_idx, raw_tab.last_raw_seq, gps_tab.last_int_seq)

        # --- Top Bar (cached so unchanged widgets skip Tcl/X11 calls) ---
        conn_status = snap["conn_status"]
        if conn_status == "CONNECTED":
            uart_linked = snap["uart_linked"]
            set_widget_cached(
                lbl_conn, top_cache, "conn",
                text="LINKED" if uart_linked else "WAIT LINK",
                fg=ACCENT_GREEN if uart_linked else ACCENT_CYAN,
            )
        else:
            set_widget_cached(lbl_conn, top_cache, "conn", text=conn_status, fg=ACCENT_AMBER)

        set_item_cached(
            neo_canvas, neo_dot, top_cache, "neo",
            fill=NEO_COLOR_MAP.get(snap["neo_led"], FG_MUTED),
        )
        csv_name = snap["csv_name"]
        short_name = csv_name if len(csv_name) <= 13 else csv_name[:6] + "…" + csv_name[-6:]
        set_widget_cached(
            lbl_file, top_cache, "csv",
            text=short_name, fg=ACCENT_CYAN if snap["gps_locked"] else FG_TEXT,
        )
        fw_ver, fw_src = _update_ver_pill()
        set_widget_cached(
            lbl_top_counts, top_cache, "counts",
            text=f"RX:{snap['can_total']} INT:{snap['int_total']}",
        )

        scd_co2, scd_status = snap["scd_co2"], snap["scd_status"]
        if scd_co2 is not None and scd_status == "ONLINE":
            c_fg = ACCENT_GREEN if scd_co2 < 1000 else (ACCENT_AMBER if scd_co2 < 1500 else ACCENT_RED)
            c_bg = "#143022" if scd_co2 < 1000 else ("#3A2914" if scd_co2 < 1500 else "#3A181A")
            set_widget_cached(lbl_co2_pill, top_cache, "co2", text=f"CO2 {scd_co2:.0f}", bg=c_bg, fg=c_fg)
        else:
            set_widget_cached(lbl_co2_pill, top_cache, "co2", text=f"CO2 {scd_status[:3]}", bg="#1E2530", fg=FG_MUTED)

        if snap["gps_fix"]:
            set_widget_cached(lbl_gps_pill, top_cache, "gps", text=f"FIX {snap['gps_sats']}", bg="#143022", fg=ACCENT_GREEN)
        else:
            set_widget_cached(
                lbl_gps_pill, top_cache, "gps",
                text=f"NO FIX({snap['gps_sats']})" if snap["gps_en"] else "GPS OFF",
                bg="#331A1D", fg=ACCENT_RED,
            )

        # --- Active Tab Only ---
        if active_idx == 0:
            decoded_tab.update(snap, now_mono)
        elif active_idx == 1:
            power_tab.update(snap)
        elif active_idx == 2:
            imu_tab.update(snap)
        elif active_idx == 3:
            cabin_tab.update(snap)
        elif active_idx == 4:
            gps_tab.update(snap)
        elif active_idx == 5:
            raw_tab.update(snap, state, force=force_raw)
        elif active_idx == 6:
            ver_tab.update(fw_ver, fw_src)

    def on_tab_changed(_event=None) -> None:
        idx = nb.index(nb.select())
        active_idx_ref[0] = idx
        if 0 <= idx < len(VIEW_KEYS):
            controller.set_active_view(VIEW_KEYS[idx], queue_send=True)
        refresh_once(force_raw=(idx == 5))

    nb.bind("<<NotebookTabChanged>>", on_tab_changed)

    def refresh_loop() -> None:
        refresh_once()
        if not is_stopping():
            root.after(UI_REFRESH_MS, refresh_loop)

    _update_ver_pill()
    root.after(UI_REFRESH_MS, refresh_loop)
    root.mainloop()