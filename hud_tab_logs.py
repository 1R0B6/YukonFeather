#!/usr/bin/env python3
"""
hud_tab_logs.py
Diagnostic & logging tabs for the 7" (800x480) HUD (optimized for RPi 3):
  - GpsIntTab (Tab 5): Ultimate GPS status/controls (dirty-checked), 0x3Fx scan, INT log
  - RawCanTab (Tab 6): Throttled, run-batched color-coded raw CAN/SYS/STAT/SCD stream

Version: V0.1.1.1
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from config import (
    ACCENT_AMBER,
    ACCENT_BLUE,
    ACCENT_CYAN,
    ACCENT_MINT,
    ACCENT_YELLOW,
    BG_CARD,
    BG_WELL,
    BORDER_SUBTLE,
    FG_MUTED,
    FG_TEXT,
    RAW_CAN_BUFFER_SIZE,
    RAW_CAN_REFRESH_MS,
)
from hud_widgets import format_raw_line, make_card, record_matches, set_widget_cached

if TYPE_CHECKING:
    from logger_controller import LoggerController
    from telemetry_state import TelemetryState

__version__ = "0.1.1.1"
VERSION_TAG = "V0.1.1.1"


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


class GpsIntTab:
    def __init__(self, parent, controller: LoggerController) -> None:
        import tkinter as tk

        self.last_int_seq = -1
        self._last_3fx_sig = None
        self._cache: dict = {}

        parent.columnconfigure(0, weight=1, uniform="gps")
        parent.columnconfigure(1, weight=1, uniform="gps")
        parent.rowconfigure(0, weight=0, minsize=216)
        parent.rowconfigure(1, weight=1)

        c_gps, b_gps = make_card(parent, "ULTIMATE GPS BREAKOUT V3", ACCENT_BLUE)
        c_gps.grid(row=0, column=0, sticky="nsew", padx=3, pady=3)
        self.lbl_gps_body = tk.Label(
            b_gps, text="Waiting for GPS row…", bg=BG_CARD, fg=FG_TEXT,
            font=("DejaVu Sans Mono", 9), justify="left", anchor="nw",
        )
        self.lbl_gps_body.pack(fill="both", expand=True, padx=10, pady=4)
        gps_btns = tk.Frame(b_gps, bg=BG_CARD)
        gps_btns.pack(fill="x", padx=8, pady=(0, 8))
        tk.Button(
            gps_btns, text="Toggle GPS (g)", bg="#263547", fg=FG_TEXT, activebackground="#364B63",
            relief="flat", font=("DejaVu Sans", 9, "bold"), pady=8,
            command=lambda: controller.queue_command("g"),
        ).pack(side="left", fill="x", expand=True, padx=(0, 4))
        tk.Button(
            gps_btns, text="Sweep Now (s)", bg="#263547", fg=FG_TEXT, activebackground="#364B63",
            relief="flat", font=("DejaVu Sans", 9, "bold"), pady=8,
            command=lambda: controller.queue_command("s"),
        ).pack(side="left", fill="x", expand=True, padx=(4, 0))

        c_3fx, b_3fx = make_card(parent, "0x3F0–0x3FF LIVE (FUEL CANDIDATES)", ACCENT_AMBER)
        c_3fx.grid(row=0, column=1, sticky="nsew", padx=3, pady=3)
        self.txt_3fx = tk.Text(
            b_3fx, bg=BG_WELL, fg=ACCENT_CYAN, font=("DejaVu Sans Mono", 8),
            relief="flat", state="disabled", height=10, undo=False, insertontime=0, insertofftime=0,
        )
        self.txt_3fx.pack(fill="both", expand=True, padx=6, pady=6)

        c_int, b_int = make_card(
            parent, "HARDWARE INTERRUPTS (D6 MARKER | D9 INA | D12 WAKE)", ACCENT_YELLOW
        )
        c_int.grid(row=1, column=0, columnspan=2, sticky="nsew", padx=3, pady=3)
        self.txt_int = tk.Text(
            b_int, bg=BG_WELL, fg=ACCENT_YELLOW, font=("DejaVu Sans Mono", 9),
            relief="flat", state="disabled", undo=False, insertontime=0, insertofftime=0,
        )
        self.txt_int.pack(fill="both", expand=True, padx=6, pady=6)

    def update(self, snap: dict) -> None:
        gps_lat, gps_lon = snap["gps_lat"], snap["gps_lon"]
        gps_mph, gps_crs = snap["gps_mph"], snap["gps_crs"]
        gps_alt_m, gps_alt_ft = snap["gps_alt_m"], snap["gps_alt_ft"]
        gps_hdop = snap["gps_hdop"]
        lat_s = f"{gps_lat:.6f}" if gps_lat is not None else "—"
        lon_s = f"{gps_lon:.6f}" if gps_lon is not None else "—"
        spd_s = f"{gps_mph:.1f} mph" if gps_mph is not None else "—"
        crs_s = f"{gps_crs:.1f}°" if gps_crs is not None else "—"
        alt_s = f"{gps_alt_ft:.0f} ft ({gps_alt_m:.1f} m)" if gps_alt_ft is not None else "—"
        hdop_s = f"{gps_hdop:.2f}" if gps_hdop is not None else "—"
        body_txt = (
            f"Enabled : {'YES' if snap['gps_en'] else 'NO'}   "
            f"Fix: {'YES' if snap['gps_fix'] else 'NO'} (q={snap['gps_q']})\n"
            f"Sats    : {snap['gps_sats']}     HDOP: {hdop_s}\n"
            f"UTC     : {snap['gps_utc']}\n"
            f"Lat/Lon : {lat_s}, {lon_s}\n"
            f"Speed   : {spd_s}  Course: {crs_s}\n"
            f"Alt     : {alt_s}\n"
            f"Sweep   : {snap['last_stat_sweep']}"
        )
        set_widget_cached(self.lbl_gps_body, self._cache, "gps_body", text=body_txt)

        cands_3fx = snap["cands_3fx"]
        sig_3fx = tuple(sorted((cid, v[0], v[1]) for cid, v in cands_3fx.items()))
        if sig_3fx != self._last_3fx_sig:
            self._last_3fx_sig = sig_3fx
            self.txt_3fx.config(state="normal")
            self.txt_3fx.delete("1.0", "end")
            if cands_3fx:
                lines = ["ID     CHG  HEX DATA"]
                for cid in sorted(cands_3fx):
                    hx, chg, _ts = cands_3fx[cid]
                    lines.append(f"0x{cid:03X} {chg:4d}  {hx}")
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
