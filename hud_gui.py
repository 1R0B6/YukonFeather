#!/usr/bin/env python3
"""
hud_gui.py
7" (800x480) HUD window shell: compact persistent top status bar (with USB/Desktop
log indicator and clickable Python/YukonFeather version pill), 5-tab ttk Notebook
backed by consolidated hud_tabs.py (with unified Adafruit Sensors + GPS tab and
dedicated INT/0x3Fx tab), active-tab-only TelemetryState snapshot collection,
cached widget updates, and RPi 3-tuned refresh loop.

Version: V0.1.2.2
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
    APP_NAME,
    BG_MAIN,
    BG_TOP,
    EXPECTED_MODULES,
    FG_MUTED,
    FG_TEXT,
    NEO_COLOR_MAP,
    UI_REFRESH_MS,
    VIEW_KEYS,
    WINDOW_HEIGHT,
    WINDOW_WIDTH,
)
from hud_tabs import (
    DecodedTab,
    FuelIntTab,
    RawCanTab,
    SensorsTab,
    VersionTab,
)
from hud_widgets import (
    apply_hud_style,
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

__version__ = "0.1.2.2"
VERSION_TAG = "V0.1.2.2"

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
            "log_target": state.log_target,
            "log_target_label": state.log_target_label,
            "log_dir_str": state.log_dir_str,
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
        elif active_idx == 1:  # SensorsTab (SCD-30 + INA228 + LSM6DSOX + LIS3MDL + GPS)
            snap.update({
                "scd_seq": state.scd_seq,
                "scd_err": state.scd_err_count,
                "scd_temp": state.scd_temp_c,
                "scd_rh": state.scd_rh_pct,
                "scd_dp": state.scd_dew_c,
                "ina_seq": state.ina_seq,
                "ina_online": state.ina_online,
                "ina_v": state.ina_bus_v,
                "ina_shunt": state.ina_shunt_mv,
                "ina_curr": state.ina_curr_a,
                "ina_pow": state.ina_pow_w,
                "ina_en": state.ina_energy_j,
                "ina_die": state.ina_die_c,
                "ina_alrt": state.ina_alert,
                "imu_online": state.imu_online,
                "imu_seq": state.imu_seq,
                "ax": state.ax,
                "ay": state.ay,
                "az": state.az,
                "gx": state.gx,
                "gy": state.gy,
                "gz": state.gz,
                "imu_t": state.imu_temp_c,
                "imu_wakes": state.imu_wakes,
                "imu_drdy": state.imu_drdy,
                "mag_online": state.mag_online,
                "mx": state.mx,
                "my": state.my,
                "mz": state.mz,
                "hdg": state.hdg_deg,
                "mag_st": state.mag_st,
                "gps_q": state.gps_q,
                "gps_hdop": state.gps_hdop,
                "gps_utc": state.gps_utc,
                "gps_lat": state.gps_lat,
                "gps_lon": state.gps_lon,
                "gps_mph": state.gps_mph,
                "gps_crs": state.gps_course,
                "gps_alt_m": state.gps_alt_m,
                "gps_alt_ft": state.gps_alt_ft,
            })
        elif active_idx == 2:  # FuelIntTab (0x3Fx fuel candidates + hardware interrupts)
            int_seq = state.int_seq
            snap.update({
                "last_stat_sweep": state.last_stat_sweep,
                "cands_3fx": {k: list(v) for k, v in state.fuel_candidates_3fx.items()},
                "int_seq": int_seq,
                "int_snap": list(state.int_events) if int_seq != last_int_seq else None,
            })
        elif active_idx == 3:  # RawCanTab
            raw_seq = state.raw_seq
            snap.update({
                "fps": sum(1 for t in state.can_rx_window if now_mono - t <= 1.0),
                "raw_seq": raw_seq,
                "raw_list": list(state.raw_frames) if raw_seq != last_raw_seq else None,
            })

    return snap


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
        command=lambda: open_sw_update_dialog(
            root, controller, btn_fw_update, on_shutdown=on_shutdown, on_restart=on_restart
        ),
    )
    btn_fw_update.pack(side="right", padx=2, pady=5)

    lbl_gps_pill = make_pill(topbar, "NO FIX", "#331A1D", ACCENT_RED)
    lbl_gps_pill.pack(side="right", padx=2)

    lbl_co2_pill = make_pill(topbar, "CO2 —", "#1E2530", FG_MUTED)
    lbl_co2_pill.pack(side="right", padx=2)

    lbl_top_counts = tk.Label(topbar, text="RX:0 INT:0", bg=BG_TOP, fg=FG_MUTED, font=("DejaVu Sans Mono", 7))
    lbl_top_counts.pack(side="right", padx=4)

    # --- Notebook & Consolidated 5-Tab Views ---
    nb = ttk.Notebook(root)
    nb.pack(fill="both", expand=True, padx=4, pady=(2, 4))

    f_dec, f_sen, f_int, f_raw, f_ver = (ttk.Frame(nb) for _ in range(5))
    nb.add(f_dec, text="Decoded")
    nb.add(f_sen, text="Sensors/GPS")
    nb.add(f_int, text="INT/0x3Fx")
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
    sensors_tab = SensorsTab(f_sen, controller)
    fuel_int_tab = FuelIntTab(f_int, controller)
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
        snap = _snapshot_state(
            state, now_mono, active_idx, raw_tab.last_raw_seq, fuel_int_tab.last_int_seq
        )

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
        prefix = "USB:" if snap["log_target"] == "USB" else ""
        max_len = 10 if prefix else 13
        short_name = csv_name if len(csv_name) <= max_len else csv_name[:4] + "…" + csv_name[-(max_len - 5):]
        set_widget_cached(
            lbl_file, top_cache, "csv",
            text=f"{prefix}{short_name}",
            fg=ACCENT_CYAN if snap["gps_locked"] else (ACCENT_GREEN if prefix else FG_TEXT),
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
            sensors_tab.update(snap)
        elif active_idx == 2:
            fuel_int_tab.update(snap)
        elif active_idx == 3:
            raw_tab.update(snap, state, force=force_raw)
        elif active_idx == 4:
            ver_tab.update(fw_ver, fw_src, snap["log_target_label"], snap["log_dir_str"])

    # Keep VIEW_KEYS unchanged so Feather-side VIEW:<NAME> protocol remains compatible
    def on_tab_changed(_event=None) -> None:
        idx = nb.index(nb.select())
        active_idx_ref[0] = idx
        if 0 <= idx < len(VIEW_KEYS):
            controller.set_active_view(VIEW_KEYS[idx], queue_send=True)
        refresh_once(force_raw=(idx == 3))

    nb.bind("<<NotebookTabChanged>>", on_tab_changed)

    def refresh_loop() -> None:
        refresh_once()
        if not is_stopping():
            root.after(UI_REFRESH_MS, refresh_loop)

    _update_ver_pill()
    root.after(UI_REFRESH_MS, refresh_loop)
    root.mainloop()
