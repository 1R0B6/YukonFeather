#!/usr/bin/env python3
"""
hud_widgets.py
Reusable Tkinter HUD styling helpers, cached widget updaters, card/pill
factories, persistent (no-delete-all) Canvas chart/bar views tuned for
Raspberry Pi 3, raw CAN log formatting/filtering, and the SW Update / System
Power modal dialog.

Version: V0.1.2
"""

from __future__ import annotations

import queue
import threading
from typing import TYPE_CHECKING, Any, Optional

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
    BG_CARD_ALT,
    BG_MAIN,
    BG_WELL,
    BORDER_SUBTLE,
    FG_DIM,
    FG_MUTED,
    FG_TEXT,
    FW_BIN_NAME,
    GITHUB_RAW_BASE,
    PYTHON_UPDATE_FILES,
    SPARKLINE_POINTS,
    UPDATE_TARGET_DIR,
)
from fw_updater import run_feather_fw_update
from telemetry_state import FrameRecord
from utils import is_os_shutdown_requested, request_os_shutdown, restart_requested

if TYPE_CHECKING:
    from logger_controller import LoggerController

__version__ = "0.1.2"
VERSION_TAG = "V0.1.2"


def apply_hud_style(root) -> None:
    from tkinter import ttk

    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure("TFrame", background=BG_MAIN)
    style.configure("TNotebook", background=BG_MAIN, borderwidth=0, tabmargins=(4, 2, 4, 0))
    style.configure(
        "TNotebook.Tab",
        background=BG_CARD_ALT,
        foreground=FG_MUTED,
        padding=(8, 8),
        font=("DejaVu Sans", 9, "bold"),
        borderwidth=0,
    )
    style.map(
        "TNotebook.Tab",
        background=[("selected", BG_CARD)],
        foreground=[("selected", ACCENT_CYAN)],
    )


def make_card(parent, title: str, accent: str = BORDER_SUBTLE):
    import tkinter as tk

    outer = tk.Frame(parent, bg=BG_CARD, highlightbackground=BORDER_SUBTLE, highlightthickness=1)
    tk.Frame(outer, bg=accent, height=2).pack(fill="x", side="top")
    if title:
        tk.Label(
            outer, text=title, bg=BG_CARD, fg=FG_MUTED,
            font=("DejaVu Sans", 8, "bold"), anchor="w",
        ).pack(fill="x", padx=8, pady=(4, 0))
    body = tk.Frame(outer, bg=BG_CARD)
    body.pack(fill="both", expand=True)
    return outer, body


def make_pill(parent, text: str, bg: str, fg: str):
    import tkinter as tk

    return tk.Label(
        parent, text=text, bg=bg, fg=fg,
        font=("DejaVu Sans Mono", 7, "bold"), padx=5, pady=3,
    )


def set_widget_cached(widget, cache: dict[str, Any], key: str, **kwargs) -> bool:
    """Calls widget.config(**kwargs) only when kwargs differ from the cached state."""
    sig = tuple(sorted(kwargs.items()))
    if cache.get(key) == sig:
        return False
    cache[key] = sig
    widget.config(**kwargs)
    return True


def set_item_cached(canvas, item_id, cache: dict[str, Any], key: str, **kwargs) -> bool:
    """Calls canvas.itemconfig(item_id, **kwargs) only when kwargs differ from cached state."""
    sig = tuple(sorted(kwargs.items()))
    if cache.get(key) == sig:
        return False
    cache[key] = sig
    canvas.itemconfig(item_id, **kwargs)
    return True


def format_raw_line(fr: FrameRecord) -> str:
    if fr.row_type == "RX":
        flags = ("E" if fr.ext == "1" else "S") + ("R" if fr.rtr == "1" else "D")
        return f"{fr.ts_ms:>8} | {fr.id_str:<10} | {flags} {fr.dlc} | {fr.data_hex}\n"
    return f"{fr.ts_ms:>8} | {fr.row_type:<10} |     | {fr.note}\n"


def record_matches(fr: FrameRecord, flt: str, show_non_can: bool) -> bool:
    if not show_non_can and fr.row_type in ("SYS", "STAT", "SCD"):
        return False
    if flt and flt not in fr.id_str.upper() and flt not in fr.note.upper() and flt not in fr.row_type:
        return False
    return True


def _split_segments(vals, v_min: float, v_max: float, pad_l: float, pad_t: float, pw: float, ph: float):
    """Converts a value sequence (possibly containing None gaps) into flat coord lists."""
    denom_x = max(1, SPARKLINE_POINTS - 1)
    span_v = v_max - v_min
    segments: list[list[float]] = []
    pts: list[float] = []
    for i, val in enumerate(vals):
        if val is None:
            if len(pts) >= 4:
                segments.append(pts)
            pts = []
            continue
        x = pad_l + (i / denom_x) * pw
        vc = v_min if val < v_min else (v_max if val > v_max else val)
        y = pad_t + ph - ((vc - v_min) / span_v) * ph
        pts.extend((x, y))
    if len(pts) >= 4:
        segments.append(pts)
    return segments


# ---------------------------------------------------------------------------
# Persistent Canvas Views (static grid built once per resize; data updated via coords)
# ---------------------------------------------------------------------------
class VoltageChartView:
    def __init__(self, canvas) -> None:
        self.cv = canvas
        self._size: Optional[tuple[int, int]] = None
        self._pad = (34, 10, 20, 16)
        self._ina_lines: list[int] = []
        self._can_lines: list[int] = []

    def _rebuild_static(self, w: int, h: int) -> None:
        self.cv.delete("all")
        self._ina_lines.clear()
        self._can_lines.clear()
        self._size = (w, h)
        pad_l, pad_r, pad_t, pad_b = self._pad
        pw, ph = max(20, w - pad_l - pad_r), max(20, h - pad_t - pad_b)
        v_min, v_max = 8.0, 16.0

        self.cv.create_line(pad_l, 8, pad_l + 14, 8, fill=ACCENT_GREEN, width=2)
        self.cv.create_text(pad_l + 18, 8, text="INA228", anchor="w", fill=FG_MUTED, font=("DejaVu Sans Mono", 7))
        self.cv.create_line(pad_l + 78, 8, pad_l + 92, 8, fill=ACCENT_YELLOW, width=2)
        self.cv.create_text(pad_l + 96, 8, text="0x12A* B5/8", anchor="w", fill=FG_MUTED, font=("DejaVu Sans Mono", 7))

        for v in (8, 10, 12, 14, 16):
            y = pad_t + ph - ((v - v_min) / (v_max - v_min)) * ph
            self.cv.create_line(pad_l, y, pad_l + pw, y, fill="#1E2733")
            self.cv.create_text(pad_l - 6, y, text=f"{v}V", anchor="e", fill=FG_DIM, font=("DejaVu Sans Mono", 7))

        self._can_lines.append(self.cv.create_line(0, 0, 0, 0, fill=ACCENT_YELLOW, width=2, state="hidden"))
        self._ina_lines.append(self.cv.create_line(0, 0, 0, 0, fill=ACCENT_GREEN, width=2, state="hidden"))

    def _update_series(self, pool: list[int], segments: list[list[float]], color: str) -> None:
        while len(pool) < len(segments):
            pool.append(self.cv.create_line(0, 0, 0, 0, fill=color, width=2, state="hidden"))
        for idx, seg in enumerate(segments):
            item = pool[idx]
            self.cv.coords(item, *seg)
            self.cv.itemconfigure(item, state="normal")
        for idx in range(len(segments), len(pool)):
            self.cv.itemconfigure(pool[idx], state="hidden")

    def update(self, ina_v, can_v, w: int, h: int) -> None:
        if self._size != (w, h):
            self._rebuild_static(w, h)
        pad_l, pad_r, pad_t, pad_b = self._pad
        pw, ph = max(20, w - pad_l - pad_r), max(20, h - pad_t - pad_b)
        self._update_series(self._can_lines, _split_segments(can_v, 8.0, 16.0, pad_l, pad_t, pw, ph), ACCENT_YELLOW)
        self._update_series(self._ina_lines, _split_segments(ina_v, 8.0, 16.0, pad_l, pad_t, pw, ph), ACCENT_GREEN)


class CurrentBarView:
    def __init__(self, canvas) -> None:
        self.cv = canvas
        self._width: Optional[int] = None
        self._fill_rect = None
        self._val_txt = None
        self._last_txt_sig = None

    def _rebuild_static(self, w: int) -> None:
        self.cv.delete("all")
        self._width = w
        self._last_txt_sig = None
        mid = w // 2
        self.cv.create_rectangle(10, 20, w - 10, 42, fill=BG_BAR, outline="")
        self._fill_rect = self.cv.create_rectangle(mid, 22, mid, 40, fill=ACCENT_CYAN, outline="", state="hidden")
        self.cv.create_line(mid, 16, mid, 46, fill=FG_MUTED, width=2)
        self.cv.create_text(14, 52, text="-10A", anchor="w", fill=FG_DIM, font=("DejaVu Sans Mono", 7))
        self.cv.create_text(mid, 52, text="0A", fill=FG_DIM, font=("DejaVu Sans Mono", 7))
        self.cv.create_text(w - 14, 52, text="+10A", anchor="e", fill=FG_DIM, font=("DejaVu Sans Mono", 7))
        self._val_txt = self.cv.create_text(mid, 9, text="— A", fill=FG_MUTED, font=("DejaVu Sans Mono", 9, "bold"))

    def update(self, curr_a: Optional[float], w: int) -> None:
        w = max(200, w)
        if self._width != w:
            self._rebuild_static(w)
        mid = w // 2
        if curr_a is None:
            self.cv.itemconfigure(self._fill_rect, state="hidden")
            sig = ("— A", FG_MUTED)
        else:
            span = (w - 20) / 2.0
            frac = max(-1.0, min(1.0, curr_a / 10.0))
            x2 = mid + frac * span
            col = ACCENT_CYAN if curr_a >= 0 else ACCENT_AMBER
            self.cv.coords(self._fill_rect, min(mid, x2), 22, max(mid, x2), 40)
            self.cv.itemconfigure(self._fill_rect, fill=col, state="normal")
            sig = (f"{curr_a:+.3f} A", col)
        if sig != self._last_txt_sig:
            self._last_txt_sig = sig
            self.cv.itemconfigure(self._val_txt, text=sig[0], fill=sig[1])


class GyroBarsView:
    def __init__(self, canvas) -> None:
        self.cv = canvas
        self._w = 228
        self._mid = 114
        self._max_dps = 250.0
        self._labels: list[int] = []
        self._bars: list[int] = []
        self._last_txt: list[str] = ["", "", ""]

        for idx, (label, col) in enumerate([("GX", ACCENT_CYAN), ("GY", ACCENT_GREEN), ("GZ", ACCENT_AMBER)]):
            y = 34 + idx * 60
            tid = self.cv.create_text(
                12, y - 11, text=f"{label}: +0.0 °/s", anchor="w",
                fill=FG_TEXT, font=("DejaVu Sans Mono", 9, "bold"),
            )
            self.cv.create_rectangle(12, y, self._w - 12, y + 24, fill=BG_BAR, outline="")
            bid = self.cv.create_rectangle(self._mid, y + 2, self._mid, y + 22, fill=col, outline="")
            self.cv.create_line(self._mid, y - 2, self._mid, y + 26, fill=FG_MUTED)
            self._labels.append(tid)
            self._bars.append(bid)

    def update(self, gx: float, gy: float, gz: float) -> None:
        mid = self._mid
        max_span = mid - 14
        for idx, (label, val) in enumerate((("GX", gx), ("GY", gy), ("GZ", gz))):
            y = 34 + idx * 60
            frac = max(-1.0, min(1.0, val / self._max_dps))
            x2 = mid + frac * max_span
            self.cv.coords(self._bars[idx], min(mid, x2), y + 2, max(mid, x2), y + 22)
            txt = f"{label}: {val:+.1f} °/s"
            if txt != self._last_txt[idx]:
                self._last_txt[idx] = txt
                self.cv.itemconfigure(self._labels[idx], text=txt)


class CabinChartView:
    def __init__(self, canvas) -> None:
        self.cv = canvas
        self._size: Optional[tuple[int, int]] = None
        self._pad = (42, 36, 20, 12)
        self._co2_line = None
        self._rh_line = None

    def _rebuild_static(self, w: int, h: int) -> None:
        self.cv.delete("all")
        self._size = (w, h)
        pad_l, pad_r, pad_t, pad_b = self._pad
        pw, ph = max(20, w - pad_l - pad_r), max(20, h - pad_t - pad_b)

        self.cv.create_line(pad_l, 8, pad_l + 14, 8, fill=ACCENT_MINT, width=2)
        self.cv.create_text(pad_l + 18, 8, text="CO₂ ppm", anchor="w", fill=FG_MUTED, font=("DejaVu Sans Mono", 7))
        self.cv.create_line(pad_l + 82, 8, pad_l + 96, 8, fill=ACCENT_BLUE, width=2)
        self.cv.create_text(pad_l + 100, 8, text="%RH", anchor="w", fill=FG_MUTED, font=("DejaVu Sans Mono", 7))

        for ppm in (400, 1000, 1500, 2000, 2500):
            y = pad_t + ph - ((ppm - 400.0) / 2100.0) * ph
            self.cv.create_line(pad_l, y, pad_l + pw, y, fill="#1E2733")
            self.cv.create_text(pad_l - 6, y, text=str(ppm), anchor="e", fill=FG_DIM, font=("DejaVu Sans Mono", 7))
        for rh in (0, 50, 100):
            y = pad_t + ph - (rh / 100.0) * ph
            self.cv.create_text(pad_l + pw + 6, y, text=f"{rh}%", anchor="w", fill=ACCENT_BLUE, font=("DejaVu Sans Mono", 7))

        self._rh_line = self.cv.create_line(0, 0, 0, 0, fill=ACCENT_BLUE, width=2, state="hidden")
        self._co2_line = self.cv.create_line(0, 0, 0, 0, fill=ACCENT_MINT, width=2, state="hidden")

    def update(self, co2_vals, rh_vals, w: int, h: int) -> None:
        if self._size != (w, h):
            self._rebuild_static(w, h)
        pad_l, pad_r, pad_t, pad_b = self._pad
        pw, ph = max(20, w - pad_l - pad_r), max(20, h - pad_t - pad_b)

        rh_segs = _split_segments(rh_vals, 0.0, 100.0, pad_l, pad_t, pw, ph)
        if rh_segs:
            self.cv.coords(self._rh_line, *rh_segs[0])
            self.cv.itemconfigure(self._rh_line, state="normal")
        else:
            self.cv.itemconfigure(self._rh_line, state="hidden")

        co2_segs = _split_segments(co2_vals, 400.0, 2500.0, pad_l, pad_t, pw, ph)
        if co2_segs:
            self.cv.coords(self._co2_line, *co2_segs[0])
            self.cv.itemconfigure(self._co2_line, state="normal")
        else:
            self.cv.itemconfigure(self._co2_line, state="hidden")


# Backwards-compatible functional wrappers (reuse persistent view per canvas if called directly)
_VIEW_CACHE: dict[int, Any] = {}


def draw_voltage_chart(chart_cv, ina_v, can_v, w: int, h: int) -> None:
    key = id(chart_cv)
    view = _VIEW_CACHE.get(key)
    if not isinstance(view, VoltageChartView) or view.cv is not chart_cv:
        view = VoltageChartView(chart_cv)
        _VIEW_CACHE[key] = view
    view.update(ina_v, can_v, w, h)


def draw_current_bar(curr_cv, curr_a: Optional[float], w: int) -> None:
    key = id(curr_cv)
    view = _VIEW_CACHE.get(key)
    if not isinstance(view, CurrentBarView) or view.cv is not curr_cv:
        view = CurrentBarView(curr_cv)
        _VIEW_CACHE[key] = view
    view.update(curr_a, w)


def draw_gyro_bars(gyr_cv, gx: float, gy: float, gz: float) -> None:
    key = id(gyr_cv)
    view = _VIEW_CACHE.get(key)
    if not isinstance(view, GyroBarsView) or view.cv is not gyr_cv:
        view = GyroBarsView(gyr_cv)
        _VIEW_CACHE[key] = view
    view.update(gx, gy, gz)


def draw_cabin_chart(cab_chart_cv, co2_vals, rh_vals, w: int, h: int) -> None:
    key = id(cab_chart_cv)
    view = _VIEW_CACHE.get(key)
    if not isinstance(view, CabinChartView) or view.cv is not cab_chart_cv:
        view = CabinChartView(cab_chart_cv)
        _VIEW_CACHE[key] = view
    view.update(co2_vals, rh_vals, w, h)


def _center_geometry(root, width: int, height: int) -> str:
    """Centers a modal over `root` while clamping cleanly within display bounds."""
    root.update_idletasks()
    sw = max(width, root.winfo_screenwidth())
    sh = max(height, root.winfo_screenheight())
    rw = root.winfo_width() if root.winfo_width() > 100 else sw
    rh = root.winfo_height() if root.winfo_height() > 100 else sh
    pos_x = max(0, min(sw - width, root.winfo_rootx() + (rw - width) // 2))
    pos_y = max(0, min(sh - height, root.winfo_rooty() + (rh - height) // 2))
    return f"{width}x{height}+{pos_x}+{pos_y}"


def _safe_grab(win, tries: int = 10) -> None:
    """Brings a Toplevel above fullscreen windows and grabs focus once viewable."""
    import tkinter as tk

    try:
        win.attributes("-topmost", True)
        win.lift()
    except tk.TclError:
        pass

    def _apply(left: int) -> None:
        try:
            if not win.winfo_exists():
                return
            if not win.winfo_viewable():
                if left > 0:
                    win.after(30, lambda: _apply(left - 1))
                return
            win.attributes("-topmost", True)
            win.lift()
            win.grab_set()
            win.focus_force()
        except tk.TclError:
            pass

    win.after(20, lambda: _apply(tries))


def open_sw_update_dialog(
    root,
    controller: LoggerController,
    btn_fw_update,
    on_shutdown=None,
    on_restart=None,
) -> None:
    import tkinter as tk

    if is_os_shutdown_requested() or controller.fw_update_active.is_set():
        return

    modal_w, modal_h = 680, 430
    modal = tk.Toplevel(root)
    modal.title("Yukon SW Update & Power")
    modal.geometry(_center_geometry(root, modal_w, modal_h))
    modal.configure(bg=BG_CARD)
    modal.transient(root)
    _safe_grab(modal)

    tk.Label(
        modal,
        text=(
            f"GitHub curl -> {UPDATE_TARGET_DIR} "
            f"({len(PYTHON_UPDATE_FILES)} .py modules + {FW_BIN_NAME}) -> Flash Feather"
        ),
        bg=BG_CARD, fg=FG_TEXT, font=("DejaVu Sans", 9, "bold"),
        anchor="w", wraplength=650,
    ).pack(fill="x", padx=12, pady=(10, 4))

    out_box = tk.Text(
        modal, bg=BG_WELL, fg=FG_TEXT, font=("DejaVu Sans Mono", 8),
        relief="flat", height=11, state="disabled", undo=False, insertontime=0, insertofftime=0,
    )
    out_box.pack(fill="both", expand=True, padx=12, pady=(4, 6))

    btn_row = tk.Frame(modal, bg=BG_CARD)
    btn_row.pack(fill="x", padx=12, pady=(0, 8))

    # --- System Power / Shutdown Section ---
    pwr_outer = tk.Frame(
        modal, bg=BG_CARD_ALT, highlightbackground=BORDER_SUBTLE, highlightthickness=1
    )
    pwr_outer.pack(fill="x", padx=12, pady=(0, 12))
    tk.Frame(pwr_outer, bg=ACCENT_RED, height=2).pack(fill="x", side="top")

    pwr_body = tk.Frame(pwr_outer, bg=BG_CARD_ALT)
    pwr_body.pack(fill="x", padx=10, pady=8)

    pwr_text = tk.Frame(pwr_body, bg=BG_CARD_ALT)
    pwr_text.pack(side="left", fill="x", expand=True, padx=(0, 10))
    tk.Label(
        pwr_text, text="SYSTEM POWER", bg=BG_CARD_ALT, fg=ACCENT_RED,
        font=("DejaVu Sans", 8, "bold"), anchor="w",
    ).pack(fill="x")
    tk.Label(
        pwr_text,
        text="Sends LOG_OFF and SHUTDOWN to Feather M4, finalizes CSV logs, then powers off the Raspberry Pi.",
        bg=BG_CARD_ALT, fg=FG_MUTED, font=("DejaVu Sans", 8),
        anchor="w", justify="left", wraplength=470,
    ).pack(fill="x", pady=(2, 0))

    ui_q: queue.Queue[Optional[str]] = queue.Queue()
    update_result: dict[str, Any] = {
        "py_updated": False,
        "py_updated_count": 0,
        "fw_flashed": False,
        "py_failed": [],
    }
    confirm_ref: list[Optional[tk.Toplevel]] = [None]

    def append_line(text: str) -> None:
        out_box.config(state="normal")
        out_box.insert("end", text + "\n")
        out_box.see("end")
        out_box.config(state="disabled")

    append_line("Ready. If Wi-Fi/network is connected, curl will download from:")
    append_line(f"  {GITHUB_RAW_BASE}")
    append_line(f"  - {len(PYTHON_UPDATE_FILES)} Python modules:")
    for idx in range(0, len(PYTHON_UPDATE_FILES), 4):
        chunk = ", ".join(PYTHON_UPDATE_FILES[idx:idx + 4])
        append_line(f"      {chunk}")
    append_line(f"  - Firmware: {FW_BIN_NAME}")
    append_line("All .py files validate before replacing (all-or-nothing).")
    append_line("Tap 'Restart Logger' after update to reload updated modules.")
    append_line("Ensure only YukonFeather is plugged in (or TARGET_SERIAL_NUMBER is set).")

    def set_action_buttons(enabled: bool) -> None:
        st = "normal" if enabled else "disabled"
        if modal.winfo_exists():
            btn_flash.config(state=st)
            btn_restart.config(state=st)
            btn_close.config(state=st)
            btn_shutdown.config(state="disabled" if (not enabled or is_os_shutdown_requested()) else "normal")

    def poll_queue() -> None:
        try:
            while True:
                item = ui_q.get_nowait()
                if item is None:
                    if btn_fw_update.winfo_exists():
                        btn_fw_update.config(state="normal")
                    set_action_buttons(True)
                    if modal.winfo_exists() and update_result.get("py_updated"):
                        btn_restart.config(bg=ACCENT_AMBER, fg="#081018")
                    return
                if modal.winfo_exists():
                    append_line(item)
        except queue.Empty:
            pass
        if modal.winfo_exists():
            modal.after(100, poll_queue)

    def start_update() -> None:
        if is_os_shutdown_requested():
            append_line("Shutdown requested — update blocked.")
            return
        controller.fw_update_active.set()
        update_result["py_updated"] = False
        update_result["py_updated_count"] = 0
        update_result["fw_flashed"] = False
        update_result["py_failed"] = []
        btn_restart.config(bg="#263547", fg=ACCENT_CYAN)
        btn_fw_update.config(state="disabled")
        set_action_buttons(False)
        append_line("\n--- Starting Update ---")

        def worker() -> None:
            try:
                run_feather_fw_update(controller, ui_q.put, result_info=update_result)
            finally:
                controller.fw_update_active.clear()
                ui_q.put(None)

        threading.Thread(target=worker, name="fw_update", daemon=True).start()
        modal.after(100, poll_queue)

    def do_restart() -> None:
        if controller.fw_update_active.is_set():
            append_line("Restart blocked while firmware update is active.")
            return
        if is_os_shutdown_requested():
            return
        try:
            modal.destroy()
        except tk.TclError:
            pass
        if on_restart is not None:
            on_restart()
        else:
            restart_requested.set()
            try:
                root.destroy()
            except tk.TclError:
                pass

    def open_shutdown_confirm() -> None:
        if controller.fw_update_active.is_set():
            append_line("Shutdown blocked while firmware update is active.")
            return
        if is_os_shutdown_requested():
            return
        existing = confirm_ref[0]
        if existing is not None and existing.winfo_exists():
            _safe_grab(existing)
            return

        cw, ch = 460, 220
        cmodal = tk.Toplevel(modal)
        confirm_ref[0] = cmodal
        cmodal.title("Confirm Shutdown")
        cmodal.geometry(_center_geometry(modal, cw, ch))
        cmodal.configure(bg=BG_CARD)
        cmodal.transient(modal)
        _safe_grab(cmodal)

        tk.Frame(cmodal, bg=ACCENT_RED, height=3).pack(fill="x", side="top")
        tk.Label(
            cmodal, text="Confirm Raspberry Pi Shutdown",
            bg=BG_CARD, fg=ACCENT_RED, font=("DejaVu Sans", 12, "bold"), anchor="w",
        ).pack(fill="x", padx=16, pady=(14, 6))
        tk.Label(
            cmodal,
            text="This will stop logging, send LOG_OFF and SHUTDOWN to the Feather M4, "
                 "save & sync the CSV log, and safely shut down the Raspberry Pi.",
            bg=BG_CARD, fg=FG_TEXT, font=("DejaVu Sans", 9),
            anchor="w", justify="left", wraplength=428,
        ).pack(fill="x", padx=16, pady=(0, 6))
        tk.Label(
            cmodal,
            text="Wait until the Pi activity LED stops blinking before removing power.",
            bg=BG_CARD, fg=FG_MUTED, font=("DejaVu Sans", 8),
            anchor="w", justify="left", wraplength=428,
        ).pack(fill="x", padx=16, pady=(0, 12))

        c_btn_row = tk.Frame(cmodal, bg=BG_CARD)
        c_btn_row.pack(fill="x", side="bottom", padx=16, pady=(0, 14))

        def cancel_confirm() -> None:
            confirm_ref[0] = None
            try:
                cmodal.grab_release()
                cmodal.destroy()
            except tk.TclError:
                pass
            if modal.winfo_exists():
                _safe_grab(modal)

        def execute_shutdown() -> None:
            if controller.fw_update_active.is_set():
                cancel_confirm()
                append_line("Shutdown blocked while firmware update is active.")
                return
            confirm_ref[0] = None
            try:
                cmodal.grab_release()
                cmodal.destroy()
            except tk.TclError:
                pass
            try:
                modal.destroy()
            except tk.TclError:
                pass
            if on_shutdown is not None:
                on_shutdown()
            else:
                request_os_shutdown("ui")
                try:
                    root.destroy()
                except tk.TclError:
                    pass

        cmodal.protocol("WM_DELETE_WINDOW", cancel_confirm)

        tk.Button(
            c_btn_row, text="Cancel", bg="#263547", fg=FG_TEXT,
            activebackground="#364B63", font=("DejaVu Sans", 9, "bold"),
            relief="flat", padx=20, pady=8, command=cancel_confirm,
        ).pack(side="left")

        tk.Button(
            c_btn_row, text="Confirm Shutdown", bg="#A82428", fg="white",
            activebackground="#D13438", font=("DejaVu Sans", 9, "bold"),
            relief="flat", padx=20, pady=8, command=execute_shutdown,
        ).pack(side="right")

    def close_modal() -> None:
        if not controller.fw_update_active.is_set():
            modal.destroy()

    modal.protocol("WM_DELETE_WINDOW", close_modal)

    btn_flash = tk.Button(
        btn_row, text="Update & Flash", bg=ACCENT_BLUE, fg="#081018",
        font=("DejaVu Sans", 9, "bold"), relief="flat", padx=16, pady=7, command=start_update,
    )
    btn_flash.pack(side="left")

    btn_restart = tk.Button(
        btn_row, text="Restart Logger", bg="#263547", fg=ACCENT_CYAN,
        activebackground="#364B63", font=("DejaVu Sans", 9, "bold"),
        relief="flat", padx=14, pady=7, command=do_restart,
    )
    btn_restart.pack(side="left", padx=(8, 0))

    btn_close = tk.Button(
        btn_row, text="Close", bg="#263547", fg=FG_TEXT,
        font=("DejaVu Sans", 9, "bold"), relief="flat", padx=16, pady=7, command=close_modal,
    )
    btn_close.pack(side="right")

    btn_shutdown = tk.Button(
        pwr_body, text="Shutdown Pi", bg="#A82428", fg="white",
        activebackground="#D13438", font=("DejaVu Sans", 9, "bold"),
        relief="flat", padx=16, pady=8, command=open_shutdown_confirm,
    )
    btn_shutdown.pack(side="right")