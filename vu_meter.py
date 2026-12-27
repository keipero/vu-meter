"""
ビンテージVUメーター（クラシカル仕上げ）
画像参照：クレームダイヤル・黒針・赤ゾーン・窪んだフレーム
tkinter + pyaudiowpatch  ※Windowsのみ対応
"""

import ctypes
import math
import random
import sys
import tkinter as tk

import numpy as np
import pyaudiowpatch as pyaudio

# --- Windows DPI  awareness（拡大時のぼかし防止・文字を鮮明に）---
if sys.platform == "win32":
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

# --- 設定 ---
BLOCKSIZE = 2048
FORMAT = pyaudio.paInt16

# --- ビンテージVUメーター カラーテーマ（高解像度・プロ仕様）---
CHASSIS = "#0c0c0c"
CHASSIS_HI = "#252525"
CHASSIS_LO = "#040404"
CHASSIS_OUTER = "#181818"
# ダイヤル：オフホワイト・ベージュ（端がやや暗いガラス風）
DIAL_EDGE = "#d8ccb8"
DIAL_CENTER = "#f0e8dc"
NEEDLE_COLOR = "#a04030"       # 控えめなオレンジレッド
PIVOT = "#0f0f0f"
RED_ZONE = "#b03030"
RED_ZONE_HI = "#d04040"
SCALE_BLACK = "#1c1c1c"
SCALE_GRAY = "#606060"

HEADER_FG = "#c8b070"
LABEL_FG = "#a89868"
READOUT_BG = "#1a1a18"
READOUT_FG = "#88ff88"
PEAK_LAMP_THRESHOLD = 0.95

SENSITIVITY_PRESETS = [("LOW", 0.25), ("NORMAL", 0.35), ("HIGH", 0.7), ("MAX", 1.4)]
REFERENCE_DBFS = -20  # 0VU = -20 dBFS

# 高解像度表示用に拡大
WIDTH, HEIGHT = 1000, 380
BEZEL = 16
METER_W = 400
METER_H = 280
DIVIDER = 14

# フォント（Segoe UI は Windows で ClearType 最適化済み・文字が鮮明）
FONT_UI = "Segoe UI"
FONT_MONO = "Consolas"


def get_loopback_device(p):
    """WASAPI 既定の再生デバイスに対応するループバック入力を返す。"""
    wasapi_info = p.get_host_api_info_by_type(pyaudio.paWASAPI)
    default_speakers = p.get_device_info_by_index(wasapi_info["defaultOutputDevice"])
    if default_speakers.get("isLoopbackDevice"):
        return default_speakers
    play_name = default_speakers["name"]
    # Bluetooth などで「デバイス名」と「ループバック側の表記」が微妙に違う場合の候補
    name_candidates = [play_name]
    if "(" in play_name:
        left = play_name.split("(")[0].strip()
        if len(left) >= 3:
            name_candidates.append(left)
    for loopback in p.get_loopback_device_info_generator():
        lb = loopback["name"]
        for part in name_candidates:
            if part and part in lb:
                return loopback
    raise RuntimeError("ループバックデバイスが見つかりません")


def _draw_one_meter(canvas, ox, oy, w, h, level, peak, label):
    """静的背景は初回のみ描画、毎フレームは動的要素のみ更新。"""
    cx = ox + w // 2
    cy = oy + h - 18
    radius = min(w * 0.52, h * 0.78)
    dial_top = oy + 14
    dial_h = h - 28
    inset = 4
    dial_left, dial_right = ox + inset, ox + w - inset
    dial_bottom = oy + h - 14

    ANGLE_LEFT = 130
    ANGLE_RIGHT = 50
    ELLIPSE_Y = 0.80
    SCALE_CURVE_EXP = 1.12

    def db_to_t(db):
        x = (db + 20) / 23
        return x ** SCALE_CURVE_EXP

    def level_to_db(v):
        return v * 23 - 20

    def t_to_angle(t):
        return ANGLE_LEFT - (ANGLE_LEFT - ANGLE_RIGHT) * t

    def rad_to_xy(r, rad):
        return cx + r * math.cos(rad), cy - r * math.sin(rad) * ELLIPSE_Y

    def draw_smooth_arc(cx_c, cy_c, r, start_deg, extent_deg, color, width):
        n = max(240, int(abs(extent_deg) * 6.0))
        for i in range(n):
            a1 = math.radians(start_deg + extent_deg * i / n)
            a2 = math.radians(start_deg + extent_deg * (i + 1) / n)
            x1, y1 = cx_c + r * math.cos(a1), cy_c - r * math.sin(a1) * ELLIPSE_Y
            x2, y2 = cx_c + r * math.cos(a2), cy_c - r * math.sin(a2) * ELLIPSE_Y
            canvas.create_line(x1, y1, x2, y2, fill=color, width=width, capstyle=tk.ROUND, tags=static_tag)

    if not hasattr(canvas, "_meter_cache"):
        canvas._meter_cache = {}
    meter_key = (ox, oy, w, h)
    static_tag = f"{label}_static"
    dynamic_tag = f"{label}_dynamic"
    cache = canvas._meter_cache.get(label)

    if cache is None or cache["meter_key"] != meter_key:
        canvas.delete(static_tag)
        canvas.delete(dynamic_tag)
        scale_font = (FONT_UI, 8)
        scale_font_red = (FONT_UI, 8)

        # static background
        canvas.create_rectangle(ox, oy, ox + w, oy + h, fill=CHASSIS_LO, outline="", tags=static_tag)
        canvas.create_rectangle(ox + 2, oy + 2, ox + w - 2, oy + h - 2, fill=CHASSIS_OUTER, outline="", tags=static_tag)
        canvas.create_rectangle(ox + 5, oy + 5, ox + w - 5, oy + h - 5, fill=CHASSIS, outline="", tags=static_tag)
        canvas.create_line(ox + 5, oy + 5, ox + w - 5, oy + 5, fill="#1a1a1a", width=2, tags=static_tag)
        canvas.create_line(ox + 5, oy + 5, ox + 5, oy + h - 5, fill="#1a1a1a", width=2, tags=static_tag)
        canvas.create_line(ox + 5, oy + h - 5, ox + w - 5, oy + h - 5, fill="#404040", width=1, tags=static_tag)
        canvas.create_line(ox + w - 5, oy + 5, ox + w - 5, oy + h - 5, fill="#404040", width=1, tags=static_tag)

        n_bands = 120
        band_h = max(1, dial_h // n_bands)
        for i in range(n_bands):
            t = i / max(1, n_bands - 1)
            fade = 1.0 - 0.25 * (2 * abs(t - 0.5)) ** 1.5
            r = int(0xD8 + (0xF0 - 0xD8) * fade)
            g = int(0xCC + (0xE8 - 0xCC) * fade)
            b = int(0xB8 + (0xDC - 0xB8) * fade)
            color = f"#{r:02x}{g:02x}{b:02x}"
            y1 = dial_top + i * band_h
            y2 = min(dial_top + (i + 1) * band_h, dial_bottom)
            canvas.create_rectangle(dial_left, y1, dial_right, y2, fill=color, outline="", tags=static_tag)
        canvas.create_rectangle(dial_left, dial_top, dial_right, dial_bottom, outline="#a09068", width=1, tags=static_tag)

        canvas.create_line(dial_left + 2, dial_top + 2, dial_right - 2, dial_top + 2, fill="#c0b090", width=1, tags=static_tag)
        canvas.create_line(dial_left + 2, dial_top + 2, dial_left + 2, dial_bottom - 2, fill="#c0b090", width=1, tags=static_tag)
        canvas.create_line(dial_left + 2, dial_bottom - 2, dial_right - 2, dial_bottom - 2, fill="#2a2820", width=1, tags=static_tag)
        canvas.create_line(dial_right - 2, dial_top + 2, dial_right - 2, dial_bottom - 2, fill="#2a2820", width=1, tags=static_tag)

        canvas.create_text(cx, cy - 125, text="VU", fill="black", font=(FONT_UI, 14, "bold"), tags=static_tag)

        lamp_x = dial_right - 6
        lamp_y = dial_top + 8
        canvas.create_oval(lamp_x - 6, lamp_y - 6, lamp_x + 6, lamp_y + 6, fill="#120909", outline="#303030", width=1, tags=static_tag)
        lamp_inner_id = canvas.create_oval(lamp_x - 4, lamp_y - 4, lamp_x + 4, lamp_y + 4, fill="#2a0f0f", outline="#4a2020", width=1, tags=dynamic_tag)
        canvas.create_text(lamp_x - 10, lamp_y + 1, text="OL", fill=SCALE_GRAY, font=(FONT_UI, 7), anchor="e", tags=static_tag)

        draw_smooth_arc(cx, cy, radius, ANGLE_RIGHT, ANGLE_LEFT - ANGLE_RIGHT, SCALE_BLACK, 2)
        draw_smooth_arc(cx, cy, radius, ANGLE_RIGHT, 12, RED_ZONE, 4)

        major_dbs = [-20, -10, -7, -5, -3, -2, -1, 0]
        label_dbs_black = [-20, -10, -7, -5, -3, 0]
        label_dx_black = {-20: -6, -10: 0, -7: 0, -5: 0, -3: 0, 0: 4}
        for db in major_dbs:
            rad = math.radians(t_to_angle(db_to_t(db)))
            x1, y1 = rad_to_xy(radius + 1, rad)
            x2, y2 = rad_to_xy(radius + 48, rad)
            canvas.create_line(x1, y1, x2, y2, fill=SCALE_BLACK, width=2, tags=static_tag)
            if db in label_dbs_black:
                tx = x2 + label_dx_black[db]
                ty = y2 - 16
                canvas.create_text(tx, ty, text=str(db), fill=SCALE_BLACK, font=scale_font, anchor="center", tags=static_tag)

        for db in [-15, -8, -6, -4, -2.5, -1.5, -0.5]:
            rad = math.radians(t_to_angle(db_to_t(db)))
            x1, y1 = rad_to_xy(radius + 1, rad)
            x2, y2 = rad_to_xy(radius + 31, rad)
            canvas.create_line(x1, y1, x2, y2, fill=SCALE_GRAY, width=1, tags=static_tag)

        for db in [1, 2, 3]:
            rad = math.radians(t_to_angle(db_to_t(db)))
            x1, y1 = rad_to_xy(radius + 1, rad)
            x2, y2 = rad_to_xy(radius + 46, rad)
            canvas.create_line(x1, y1, x2, y2, fill=RED_ZONE, width=2, tags=static_tag)
            if db in (1, 3):
                # +1/+3 は赤目盛り先端よりさらに外側・上側へ配置
                tx, ty = rad_to_xy(radius + 62, rad)
                if db == 1:
                    tx -= 3
                    ty -= 3
                else:  # +3
                    tx += 5
                    ty -= 4
                canvas.create_text(tx, ty, text=f"+{db}", fill=RED_ZONE, font=scale_font_red, anchor="center", tags=static_tag)

        box_h, box_w = 28, 58
        box_y = dial_bottom - box_h - 8
        box1_x1, box1_x2 = dial_left + 8, dial_left + 8 + box_w
        box2_x1, box2_x2 = dial_right - 8 - box_w, dial_right - 8
        for (x1, x2) in [(box1_x1, box1_x2), (box2_x1, box2_x2)]:
            canvas.create_rectangle(x1, box_y, x2, box_y + box_h, fill=READOUT_BG, outline="#333", width=1, tags=static_tag)
            canvas.create_rectangle(x1 + 2, box_y + 2, x2 - 2, box_y + box_h - 2, fill="#0c0c0a", outline="", tags=static_tag)
        canvas.create_text(box1_x1 + box_w // 2, box_y - 10, text="CURRENT", fill=SCALE_GRAY, font=(FONT_UI, 7), tags=static_tag)
        canvas.create_text(box2_x1 + box_w // 2, box_y - 10, text="MAX.", fill=SCALE_GRAY, font=(FONT_UI, 7), tags=static_tag)

        curr_text_id = canvas.create_text(box1_x1 + box_w // 2, box_y + box_h // 2, text="-20.0", fill=READOUT_FG, font=(FONT_MONO, 11, "bold"), tags=dynamic_tag)
        peak_text_id = canvas.create_text(box2_x1 + box_w // 2, box_y + box_h // 2, text="-20.0", fill=READOUT_FG, font=(FONT_MONO, 11, "bold"), tags=dynamic_tag)

        plate_y1 = box_y - 34
        plate_y2 = box_y - 24
        plate_y3 = box_y - 14
        center_x = cx
        offset_y = -20
        canvas.create_text(dial_left + 10, plate_y1 + offset_y, text="MODEL", fill=SCALE_GRAY, font=(FONT_UI, 6), anchor="w", tags=static_tag)
        canvas.create_text(dial_left + 52, plate_y1 + offset_y, text="R-702", fill=SCALE_GRAY, font=(FONT_UI, 6), anchor="w", tags=static_tag)
        canvas.create_text(dial_left + 10, plate_y2 + offset_y, text="RECTIFIER", fill=SCALE_GRAY, font=(FONT_UI, 6), anchor="w", tags=static_tag)
        canvas.create_text(dial_left + 72, plate_y2 + offset_y, text="R974", fill=SCALE_GRAY, font=(FONT_UI, 6), anchor="w", tags=static_tag)
        canvas.create_text(dial_left + 10, plate_y3 + offset_y, text="USE EXT. UNIT", fill=SCALE_GRAY, font=(FONT_UI, 6), anchor="w", tags=static_tag)
        canvas.create_text(center_x, plate_y2 + 2, text="Crimson Turner", fill="#6f6656", font=("Times New Roman", 11, "italic"), tags=static_tag)
        canvas.create_text(dial_right - 90, plate_y1 + offset_y, text="SER.", fill=SCALE_GRAY, font=(FONT_UI, 6), anchor="w", tags=static_tag)
        canvas.create_text(dial_right - 54, plate_y1 + offset_y, text="28C0739", fill=SCALE_GRAY, font=(FONT_UI, 6), anchor="w", tags=static_tag)
        canvas.create_text(dial_right - 90, plate_y2 + offset_y, text="0VU = 1.228V", fill=SCALE_GRAY, font=(FONT_UI, 6), anchor="w", tags=static_tag)
        canvas.create_text(dial_right - 90, plate_y3 + offset_y, text="Z=7500 OHM", fill=SCALE_GRAY, font=(FONT_UI, 6), anchor="w", tags=static_tag)

        screw_y = oy + h - 12
        canvas.create_oval(cx - 6, screw_y - 4, cx + 6, screw_y + 4, fill="#0a0a0a", outline="#333", width=1, tags=static_tag)
        canvas.create_line(cx - 2, screw_y, cx + 2, screw_y, fill="#333", width=1, tags=static_tag)
        pivot_id = canvas.create_oval(cx - 7, cy - 5, cx + 7, cy + 5, fill=PIVOT, outline="#252018", width=1, tags=dynamic_tag)
        needle_shadow_id = canvas.create_polygon(0, 0, 0, 0, 0, 0, 0, 0, fill="#301810", outline="", tags=dynamic_tag)
        needle_base_id = canvas.create_polygon(0, 0, 0, 0, 0, 0, 0, 0, fill="#803020", outline="", tags=dynamic_tag)
        needle_hi_id = canvas.create_polygon(0, 0, 0, 0, 0, 0, 0, 0, fill="#b05040", outline="#802820", width=1, tags=dynamic_tag)

        cache = {
            "meter_key": meter_key,
            "lamp_inner_id": lamp_inner_id,
            "curr_text_id": curr_text_id,
            "peak_text_id": peak_text_id,
            "needle_shadow_id": needle_shadow_id,
            "needle_base_id": needle_base_id,
            "needle_hi_id": needle_hi_id,
            "pivot_id": pivot_id,
        }
        canvas._meter_cache[label] = cache
        canvas.tag_raise(dynamic_tag)

    # dynamic update only
    t_level = max(0, min(1, level)) ** SCALE_CURVE_EXP
    rad = math.radians(t_to_angle(t_level))
    needle_len = radius + 50
    nx, ny = rad_to_xy(needle_len, rad)
    perp = rad + math.pi / 2
    hw_pivot, hw_tip = 2.5, 0.3
    px = math.cos(perp)
    py = -math.sin(perp)
    p1 = (cx + hw_pivot * px, cy + hw_pivot * py)
    p2 = (cx - hw_pivot * px, cy - hw_pivot * py)
    p3 = (nx - hw_tip * px, ny - hw_tip * py)
    p4 = (nx + hw_tip * px, ny + hw_tip * py)
    shadow_off = 1.0
    sx = -shadow_off * math.cos(rad)
    sy = shadow_off * math.sin(rad)
    mid1 = ((p1[0] + p3[0]) / 2, (p1[1] + p3[1]) / 2)
    mid2 = ((p2[0] + p4[0]) / 2, (p2[1] + p4[1]) / 2)

    canvas.coords(cache["needle_shadow_id"], p1[0] + sx, p1[1] + sy, p2[0] + sx, p2[1] + sy, p3[0] + sx, p3[1] + sy, p4[0] + sx, p4[1] + sy)
    canvas.coords(cache["needle_base_id"], p1[0], p1[1], p2[0], p2[1], p3[0], p3[1], p4[0], p4[1])
    canvas.coords(cache["needle_hi_id"], mid1[0], mid1[1], mid2[0], mid2[1], p3[0], p3[1], p4[0], p4[1])

    lamp_on = peak >= PEAK_LAMP_THRESHOLD
    canvas.itemconfig(cache["lamp_inner_id"], fill="#d02020" if lamp_on else "#2a0f0f", outline="#ff7070" if lamp_on else "#4a2020")

    db_current = level_to_db(level)
    db_peak = level_to_db(peak)
    txt_current = f"{db_current:+.1f}" if db_current >= 0 else f"{db_current:.1f}"
    txt_peak = f"{db_peak:+.1f}" if db_peak >= 0 else f"{db_peak:.1f}"
    canvas.itemconfig(cache["curr_text_id"], text=txt_current)
    canvas.itemconfig(cache["peak_text_id"], text=txt_peak)


class SpectrumAnalyzer:
    def __init__(self):
        self.root = tk.Tk()
        self.root.title("VU METER")
        self.root.geometry(f"{WIDTH}x{HEIGHT}")
        self.root.configure(bg=CHASSIS)
        self.root.resizable(True, True)
        self.root.minsize(720, 420)

        self.stream = None
        self.pyaudio_instance = None
        self.device = None
        self.channels = 1
        self.rate = 48000

        self.vu_level = 0.0
        self.vu_peak = 0.0
        self.vu_level_r = 0.0
        self.vu_peak_r = 0.0
        self.vu_sensitivity_gain = next(
            (gain for name, gain in SENSITIVITY_PRESETS if name == "NORMAL"),
            1.0,
        )
        self._always_on_top = False
        self._drag_start_x = 0
        self._drag_start_y = 0

        self._build_ui()
        self.root.overrideredirect(True)
        self._setup_audio()

    def _build_ui(self):
        self.frame = tk.Frame(self.root, bg=CHASSIS, padx=BEZEL, pady=BEZEL)
        self.frame.pack(fill=tk.BOTH, expand=True)

        header = tk.Frame(self.frame, bg=CHASSIS, height=48)
        header.pack(fill=tk.X)
        header.pack_propagate(False)
        def _bind_drag(w):
            w.bind("<Button-1>", self._start_drag)
            w.bind("<B1-Motion>", self._on_drag)
        _bind_drag(header)
        lbl_title = tk.Label(header, text="VU  METER", font=(FONT_UI, 12, "bold"), fg=HEADER_FG, bg=CHASSIS)
        lbl_title.pack(side=tk.LEFT, padx=20, pady=8)
        _bind_drag(lbl_title)

        ctrl_panel = tk.Frame(header, bg=CHASSIS_LO, relief=tk.SUNKEN, bd=2)
        ctrl_panel.pack(side=tk.RIGHT, padx=12, pady=6)
        ctrl_inner = tk.Frame(ctrl_panel, bg=CHASSIS, padx=14, pady=8)
        ctrl_inner.pack()
        ctrl_row = tk.Frame(ctrl_inner, bg=CHASSIS)
        ctrl_row.pack()

        def _add_sens_control(parent, label_text, var_name, callback):
            f = tk.Frame(parent, bg=CHASSIS)
            f.pack(side=tk.LEFT, padx=(0, 14))
            _bind_drag(f)
            tk.Label(f, text=label_text, font=(FONT_UI, 8), fg=LABEL_FG, bg=CHASSIS).pack(side=tk.LEFT, padx=(0, 4))
            var = tk.StringVar(value="NORMAL")
            setattr(self, var_name, var)
            menu = tk.OptionMenu(f, var, *[s[0] for s in SENSITIVITY_PRESETS], command=callback)
            menu.configure(bg="#161616", fg=HEADER_FG, highlightthickness=0, font=(FONT_UI, 9))
            menu["menu"].configure(bg="#161616", fg=HEADER_FG)
            menu.pack(side=tk.LEFT)
            return f

        _add_sens_control(ctrl_row, "SENS", "vu_sens_var", self._on_vu_sensitivity_change)

        self._topmost_btn = tk.Button(
            ctrl_row, text="□ TOP", font=(FONT_UI, 9, "bold"),
            fg="#80c8a0", bg="#161616", activebackground="#252525", activeforeground="#a0e8c0",
            relief=tk.FLAT, bd=0, padx=10, pady=4, cursor="hand2",
            command=self._toggle_always_on_top,
        )
        self._topmost_btn.pack(side=tk.LEFT, padx=(6, 0))
        self._topmost_btn.bind("<Enter>", lambda e: self._topmost_btn.configure(bg="#252525"))
        self._topmost_btn.bind("<Leave>", lambda e: self._topmost_btn.configure(bg="#161616"))

        reload_btn = tk.Button(
            ctrl_row, text="↻ RELOAD", font=(FONT_UI, 9, "bold"),
            fg="#70a8d8", bg="#161616", activebackground="#252525", activeforeground="#90c8f8",
            relief=tk.FLAT, bd=0, padx=10, pady=4, cursor="hand2",
            command=self._reload_audio_device,
        )
        reload_btn.pack(side=tk.LEFT, padx=(6, 0))
        reload_btn.bind("<Enter>", lambda e: reload_btn.configure(bg="#252525"))
        reload_btn.bind("<Leave>", lambda e: reload_btn.configure(bg="#161616"))

        pwr_btn = tk.Button(
            ctrl_row, text="● POWER", font=(FONT_UI, 9, "bold"),
            fg="#c45050", bg="#161616", activebackground="#252525", activeforeground="#e06060",
            relief=tk.FLAT, bd=0, padx=12, pady=4, cursor="hand2",
            command=self._on_close,
        )
        pwr_btn.pack(side=tk.LEFT, padx=(6, 0))
        pwr_btn.bind("<Enter>", lambda e: pwr_btn.configure(bg="#252525"))
        pwr_btn.bind("<Leave>", lambda e: pwr_btn.configure(bg="#161616"))
        _bind_drag(ctrl_panel)
        _bind_drag(ctrl_inner)
        _bind_drag(ctrl_row)

        unit_frame = tk.Frame(self.frame, bg=CHASSIS_LO, padx=2, pady=2)
        unit_frame.pack(fill=tk.BOTH, expand=True)
        tk.Frame(unit_frame, bg=CHASSIS_HI, height=1).pack(fill=tk.X)
        meters_frame = tk.Frame(unit_frame, bg=CHASSIS)
        meters_frame.pack(fill=tk.BOTH, expand=True, padx=4, pady=4)

        self.vu_canvas = tk.Canvas(
            meters_frame, width=METER_W * 2 + DIVIDER, height=METER_H + 24,
            bg=CHASSIS, highlightthickness=0,
        )
        self.vu_canvas.pack(fill=tk.BOTH, expand=True)
        self.vu_canvas.bind("<Configure>", lambda e: self._draw_vu_meters())

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _start_drag(self, event):
        self._drag_start_x = event.x_root - self.root.winfo_x()
        self._drag_start_y = event.y_root - self.root.winfo_y()

    def _on_drag(self, event):
        self.root.geometry(f"+{event.x_root - self._drag_start_x}+{event.y_root - self._drag_start_y}")

    def _on_vu_sensitivity_change(self, value):
        for name, gain in SENSITIVITY_PRESETS:
            if name == value:
                self.vu_sensitivity_gain = gain
                break

    def _toggle_always_on_top(self):
        self._always_on_top = not self._always_on_top
        self.root.attributes("-topmost", self._always_on_top)
        if self._always_on_top:
            self._topmost_btn.configure(text="■ TOP", fg="#a0e8c0")
        else:
            self._topmost_btn.configure(text="□ TOP", fg="#80c8a0")

    def _on_spec_sensitivity_change(self, value):
        for name, gain in SENSITIVITY_PRESETS:
            if name == value:
                self.spec_sensitivity_gain = gain
                break

    def _open_loopback_stream(self):
        self.device = get_loopback_device(self.pyaudio_instance)
        self.channels = min(2, self.device["maxInputChannels"])
        self.rate = int(self.device["defaultSampleRate"])
        self.stream = self.pyaudio_instance.open(
            format=FORMAT,
            channels=self.channels,
            rate=self.rate,
            frames_per_buffer=BLOCKSIZE,
            input=True,
            input_device_index=self.device["index"],
        )

    def _close_loopback_stream(self):
        if self.stream:
            try:
                self.stream.stop_stream()
                self.stream.close()
            except Exception:
                pass
            self.stream = None

    def _wasapi_default_output_device_index(self):
        wasapi = self.pyaudio_instance.get_host_api_info_by_type(pyaudio.paWASAPI)
        return wasapi["defaultOutputDevice"]

    def _reload_audio_device(self):
        """再生デバイス変更後など、ループバック入力を現在の既定に付け直す。"""
        if self.pyaudio_instance is None:
            return
        try:
            self._close_loopback_stream()
            self._open_loopback_stream()
            self._cached_default_output_index = self._wasapi_default_output_device_index()
        except Exception:
            try:
                self._close_loopback_stream()
            except Exception:
                pass

    def _maybe_switch_loopback_to_new_default(self):
        """既定の再生デバイスが変わったらループバックを付け替える（Bluetooth 切替など）。"""
        if self.pyaudio_instance is None:
            return
        try:
            cur = self._wasapi_default_output_device_index()
            if cur == getattr(self, "_cached_default_output_index", None):
                return
            self._cached_default_output_index = cur
            self._close_loopback_stream()
            self._open_loopback_stream()
        except Exception:
            try:
                self._close_loopback_stream()
            except Exception:
                pass

    def _setup_audio(self):
        try:
            self.pyaudio_instance = pyaudio.PyAudio()
            self._open_loopback_stream()
            self._cached_default_output_index = self._wasapi_default_output_device_index()
            self._loopback_check_counter = 0
            self._update_loop()
        except Exception as e:
            self.vu_canvas.create_text(
                METER_W + DIVIDER // 2, METER_H // 2,
                text=f"ERROR:\n{e}",
                fill="#aa6600",
                font=(FONT_UI, 10),
                justify="center",
            )

    def _get_audio_data(self):
        if self.stream is None:
            return None
        try:
            available = self.stream.get_read_available()
            if available < BLOCKSIZE:
                return None
            raw_data = self.stream.read(BLOCKSIZE, exception_on_overflow=False)
        except Exception:
            return None

        if not raw_data:
            return None
        # struct.unpack より frombuffer の方が軽い
        data_i16 = np.frombuffer(raw_data, dtype=np.int16)
        if data_i16.size == 0:
            return None
        data = data_i16.astype(np.float32) / 32768.0
        if self.channels == 2:
            data_l = data[::2]
            data_r = data[1::2]
            data_mono = (data_l + data_r) / 2
        else:
            data_l = data
            data_r = data
            data_mono = data

        def to_vu(samples):
            rms = float(np.sqrt(np.mean(samples ** 2)))
            if not math.isfinite(rms):
                return 0.0
            db = 20 * math.log10(rms + 1e-10)
            db_vu = db - REFERENCE_DBFS  # 0VU = -18 dBFS
            return max(0, min(1, (db_vu + 20) / 23))

        vu_l = to_vu(data_l)
        vu_r = to_vu(data_r)
        vu_mono = to_vu(data_mono)

        return (vu_l, vu_r) if self.channels == 2 else (vu_mono, vu_mono)

    def _draw_vu_meters(self):
        cw = max(1, self.vu_canvas.winfo_width())
        ch = max(1, self.vu_canvas.winfo_height())

        bottom_space = 24
        side_margin = 8
        divider = max(8, DIVIDER)

        avail_w = max(200, cw - side_margin)
        meter_w = max(220, int((avail_w - divider) / 2))
        meter_h = max(180, ch - bottom_space - 8)

        total_w = meter_w * 2 + divider
        ox = max(4, (cw - total_w) // 2)
        oy = max(4, (ch - bottom_space - meter_h) // 2)

        _draw_one_meter(self.vu_canvas, ox, oy, meter_w, meter_h, self.vu_level, self.vu_peak, "vul")
        _draw_one_meter(self.vu_canvas, ox + meter_w + divider, oy, meter_w, meter_h, self.vu_level_r, self.vu_peak_r, "vur")

        self.vu_canvas.delete("lr_labels")
        self.vu_canvas.create_text(ox + meter_w // 2, oy + meter_h + 14, text="L", fill=LABEL_FG, font=(FONT_UI, 10), tags="lr_labels")
        self.vu_canvas.create_text(ox + meter_w + divider + meter_w // 2, oy + meter_h + 14, text="R", fill=LABEL_FG, font=(FONT_UI, 10), tags="lr_labels")

    def _update_loop(self):
        try:
            self._loopback_check_counter = getattr(self, "_loopback_check_counter", 0) + 1
            if self._loopback_check_counter >= 25:
                self._loopback_check_counter = 0
                self._maybe_switch_loopback_to_new_default()

            result = self._get_audio_data()
            if result is not None:
                vu_l, vu_r = result
                g = self.vu_sensitivity_gain
                vu_l_g = min(1.0, vu_l * g)
                vu_r_g = min(1.0, vu_r * g)
            else:
                # 入力が取れない/無音時も必ず-20へ落ちるようにする
                vu_l_g = 0.0
                vu_r_g = 0.0

            dt = BLOCKSIZE / self.rate
            tau = 0.08  # メーター時定数
            peak_decay = 0.90  # ピーク保持率
            alpha = min(1.0, dt / tau)

            self.vu_level += (vu_l_g - self.vu_level) * alpha
            if self.vu_level > 0.02 or vu_l_g > 0.02:
                self.vu_level += random.gauss(0.0, 0.001)
            self.vu_level = max(0, min(1, self.vu_level))
            self.vu_peak = max(vu_l_g, self.vu_peak * peak_decay)

            self.vu_level_r += (vu_r_g - self.vu_level_r) * alpha
            if self.vu_level_r > 0.02 or vu_r_g > 0.02:
                self.vu_level_r += random.gauss(0.0, 0.001)
            self.vu_level_r = max(0, min(1, self.vu_level_r))
            self.vu_peak_r = max(vu_r_g, self.vu_peak_r * peak_decay)

            self._draw_vu_meters()
        except Exception:
            # UIループ停止を防ぐ: 一時的なオーディオ/描画エラーは次フレームへ
            pass
        finally:
            self.root.after(60, self._update_loop)

    def _on_close(self):
        self._close_loopback_stream()
        if self.pyaudio_instance:
            try:
                self.pyaudio_instance.terminate()
            except Exception:
                pass
        self.root.destroy()

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    app = SpectrumAnalyzer()
    app.run()