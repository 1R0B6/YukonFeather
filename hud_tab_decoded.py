#!/usr/bin/env python3
"""
hud_tab_decoded.py
Tab 1 ("Decoded") for the 7" (800x480) HUD: Power Mode (0x1F1), Engine RPM
(0x0C9), Coolant Temp (0x4C1), Voltage comparison (INA228 vs 0x12A), VIN
(0x514 + 0x4E1), Fuel placeholder (0x3Fx), SW-CAN note, and correlated/bench
CAN frame monitors.

Version: V0.1.1
"""

from __future__ import annotations

from config import (
    ACCENT_AMBER,
    ACCENT_BLUE,
    ACCENT_CYAN,
    ACCENT_GREEN,
    ACCENT_RED,
    ACCENT_YELLOW,
    BENCH_IDS,
    BG_BAR,
    BG_CARD,
    BORDER_SUBTLE,
    FG_DIM,
    FG_MUTED,
    FG_TEXT,
    STALE_SIGNAL_SEC,
)
from hud_widgets import make_card

__version__ = "0.1.1"
VERSION_TAG = "V0.1.1"


class DecodedTab:
    def __init__(self, parent) -> None:
        import tkinter as tk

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
        self.rpm_bar = tk.Canvas(b_rpm, height=20, bg=BG_BAR, highlightthickness=0)
        self.rpm_bar.pack(fill="x", padx=10, pady=(4, 2))
        self.rpm_rect = self.rpm_bar.create_rectangle(0, 0, 0, 20, fill=ACCENT_CYAN, width=0)
        tk.Label(
            b_rpm, text="0         3k         6.5k", bg=BG_CARD, fg=FG_DIM,
            font=("DejaVu Sans Mono", 7),
        ).pack(pady=(0, 4))

        c_clt, b_clt = make_card(parent, "COOLANT (0x4C1 B2 - 40)", ACCENT_GREEN)
        c_clt.grid(row=0, column=2, sticky="nsew", padx=3, pady=3)
        self.lbl_clt_val = tk.Label(
            b_clt, text="— °C", bg=BG_CARD, fg=ACCENT_GREEN,
            font=("DejaVu Sans", 21, "bold"),
        )
        self.lbl_clt_val.pack(pady=(2, 0))
        self.lbl_clt_f = tk.Label(
            b_clt, text="— °F", bg=BG_CARD, fg=FG_MUTED, font=("DejaVu Sans", 9),
        )
        self.lbl_clt_f.pack()
        self.clt_bar = tk.Canvas(b_clt, height=16, bg=BG_BAR, highlightthickness=0)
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
        self.lbl_pwr_val.config(
            text=snap["pwr_txt"],
            fg=snap["pwr_col"] if pwr_live else FG_DIM,
        )
        rs_act = snap["rs_act"]
        pwr_b7 = snap["pwr_b7"]
        rs_str = "ACTIVE" if rs_act else ("OFF" if rs_act is False else "—")
        self.lbl_pwr_sub.config(
            text=f"RStart: {rs_str}  |  B7: {f'0x{pwr_b7:02X}' if pwr_b7 is not None else '—'}"
        )

        rpm = snap["rpm"]
        if rpm is not None:
            live = (0x0C9 in seen_ids and now_mono - seen_ids[0x0C9] < STALE_SIGNAL_SEC)
            self.lbl_rpm_val.config(text=f"{rpm:,.0f}", fg=ACCENT_CYAN if live else FG_DIM)
            w = max(140, self.rpm_bar.winfo_width())
            frac = max(0.0, min(1.0, rpm / 6500.0))
            col = ACCENT_RED if rpm >= 5000 else (ACCENT_AMBER if rpm >= 4000 else ACCENT_CYAN)
            self.rpm_bar.coords(self.rpm_rect, 0, 0, frac * w, 20)
            self.rpm_bar.itemconfig(self.rpm_rect, fill=col if live else FG_DIM)
        else:
            self.lbl_rpm_val.config(text="—", fg=FG_MUTED)
            self.rpm_bar.coords(self.rpm_rect, 0, 0, 0, 20)

        clt_c = snap["clt_c"]
        if clt_c is not None:
            clt_f = clt_c * 9.0 / 5.0 + 32.0
            col = ACCENT_RED if clt_c >= 105 else (ACCENT_GREEN if clt_c >= 70 else ACCENT_BLUE)
            self.lbl_clt_val.config(text=f"{clt_c} °C", fg=col)
            self.lbl_clt_f.config(text=f"{clt_f:.0f} °F")
            w = max(140, self.clt_bar.winfo_width())
            frac = max(0.0, min(1.0, (clt_c - 40.0) / 85.0))
            self.clt_bar.coords(self.clt_rect, 0, 0, frac * w, 16)
            self.clt_bar.itemconfig(self.clt_rect, fill=col)

        ina_v = snap["ina_v"]
        can_v = snap["can_v"]
        v_can_live = (0x12A in seen_ids and now_mono - seen_ids[0x12A] < STALE_SIGNAL_SEC)
        self.lbl_vlt_ina.config(
            text=f"INA  {ina_v:.2f} V" if ina_v is not None else "INA  — V",
            fg=ACCENT_GREEN if snap["ina_online"] else FG_DIM,
        )
        self.lbl_vlt_can.config(
            text=f"0x12A*  {can_v:.2f} V" if can_v is not None else "0x12A*  — V",
            fg=ACCENT_YELLOW if v_can_live else FG_DIM,
        )

        vin_514 = snap["vin_514"]
        vin_4e1 = snap["vin_4e1"]
        self.lbl_vin_full.config(text=f"{vin_514}{vin_4e1}" if (vin_514 or vin_4e1) else "—")
        self.lbl_vin_parts.config(text=f"0x514: {vin_514 or '—'}   |   0x4E1: {vin_4e1 or '—'}")

        cnt_3f9 = snap["cnt_3f9"]
        self.lbl_fuel_sub.config(
            text=f"0x3F9* {cnt_3f9} ({snap['cnt_3f9_hex']})" if cnt_3f9 is not None else "0x3F9*: —"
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
            dot.config(text="●" if live else "○", fg=ACCENT_GREEN if live else FG_DIM)
            val.config(text=corr_texts[cid], fg=FG_TEXT if live else FG_DIM)

        bench = snap["bench"]
        for bid, (dot, val) in self.bench_rows.items():
            live = (bid in seen_ids and now_mono - seen_ids[bid] < STALE_SIGNAL_SEC)
            item = bench.get(bid)
            txt = f'{item[0]} "{item[1]}"' if (item and item[1]) else (item[0] if item else "—")
            dot.config(text="●" if live else "○", fg=ACCENT_CYAN if live else FG_DIM)
            val.config(text=txt, fg=FG_TEXT if live else FG_DIM)
