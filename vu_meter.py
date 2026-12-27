"""
ビンテージVUメーター（クラシカル仕上げ）
画像参照：クレームダイヤル・黒針・赤ゾーン・窪んだフレーム
tkinter + pyaudiowpatch  ※Windowsのみ対応
"""

import ctypes
import math
import sys
import time
import tkinter as tk
from collections import deque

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
BLOCKSIZE = 512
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

# 感度は dB で加算する（NORMAL = 校正値そのまま）
SENSITIVITY_PRESETS = [("LOW", -10.0), ("NORMAL", 0.0), ("HIGH", 6.0), ("MAX", 12.0)]
# 0VU とする正弦波のレベル。dBFS はピーク基準（フルスケール正弦波 = 0 dBFS）
REFERENCE_PRESETS = [("-20 dBFS", -20.0), ("-18 dBFS", -18.0), ("-14 dBFS", -14.0), ("-10 dBFS", -10.0)]
DEFAULT_REFERENCE = "-20 dBFS"

# --- VU計の特性：約300msで99%に到達、行き過ぎ 1〜1.5% ---
VU_OMEGA = 13.5    # 固有角周波数 [rad/s]
VU_ZETA = 0.8127   # 減衰比（行き過ぎ約1.25%）
SCALE_MAX_DB = 3.0
PIN_T = 1.03       # 針が止まるピンの位置（+3 = 1.0）

OL_THRESHOLD = 10 ** (-0.1 / 20)  # サンプルピーク -0.1 dBFS 以上で点灯
OL_HOLD_SEC = 1.5
MAX_HOLD_SEC = 2.0
MAX_FALL_DB_PER_SEC = 20.0

FRAME_MS = 16
SILENCE_AFTER_SEC = 0.08   # 無音時は WASAPI ループバックからデータが来ない
DEVICE_CHECK_SEC = 1.0
RETRY_SEC = 2.0

# 高解像度表示用に拡大
WIDTH, HEIGHT = 1000, 420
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


class DefaultOutputWatcher:
    """既定の再生デバイスIDを Core Audio から直接取得する。

    PortAudio は初期化時のデバイス一覧を保持し続けるため、切り替えの検出には使えない。
    """

    class _GUID(ctypes.Structure):
        _fields_ = [("d1", ctypes.c_uint32), ("d2", ctypes.c_uint16),
                    ("d3", ctypes.c_uint16), ("d4", ctypes.c_ubyte * 8)]

    def __init__(self):
        self._enum = None
        try:
            self._ole = ctypes.OleDLL("ole32")
            self._ole.CoTaskMemFree.argtypes = [ctypes.c_void_p]
            self._ole.CoTaskMemFree.restype = None
            try:
                self._ole.CoInitializeEx(None, 2)
            except OSError:
                pass  # 別モードで初期化済みでも利用できる
            clsid, iid = self._GUID(), self._GUID()
            self._ole.CLSIDFromString(ctypes.c_wchar_p("{BCDE0395-E52F-467C-8E3D-C4579291692E}"), ctypes.byref(clsid))
            self._ole.CLSIDFromString(ctypes.c_wchar_p("{A95664D2-9614-4F35-A746-DE8DB63617E6}"), ctypes.byref(iid))
            enum = ctypes.c_void_p()
            self._ole.CoCreateInstance(ctypes.byref(clsid), None, 23, ctypes.byref(iid), ctypes.byref(enum))
            self._enum = enum
        except (OSError, AttributeError):
            pass

    @staticmethod
    def _method(obj, index, restype, *argtypes):
        vtable = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        return ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(vtable[index])

    def current_id(self):
        """既定デバイスのID。取得できなければ None。"""
        if not self._enum:
            return None
        device, text = ctypes.c_void_p(), ctypes.c_void_p()
        try:
            # IMMDeviceEnumerator::GetDefaultAudioEndpoint(eRender, eConsole)
            self._method(self._enum, 4, ctypes.HRESULT, ctypes.c_int, ctypes.c_int, ctypes.c_void_p)(
                self._enum, 0, 0, ctypes.byref(device))
            # IMMDevice::GetId
            self._method(device, 5, ctypes.HRESULT, ctypes.c_void_p)(device, ctypes.byref(text))
            return ctypes.wstring_at(text.value)
        except OSError:
            return None
        finally:
            if text:
                self._ole.CoTaskMemFree(text)
            if device:
                self._method(device, 2, ctypes.c_ulong)(device)


def rel_to_db(rel):
    """0VU を 1.0 とする値を VU に変換する。"""
    return 20 * math.log10(max(rel, 1e-6))


def db_to_t(db):
    """目盛り位置。実機と同じく電圧に比例し、+3 が 1.0、0VU は約 0.71。"""
    return 10 ** ((db - SCALE_MAX_DB) / 20)


class ChannelMeter:
    """1チャンネル分の VU 計。値は 0VU = 1.0 の電圧比。"""

    PIN = PIN_T * 10 ** (SCALE_MAX_DB / 20)

    def __init__(self):
        self.level = 0.0
        self.velocity = 0.0
        self.max_level = 0.0
        self._max_hold = 0.0
        self._ol_hold = 0.0
        self._dt = None

    @property
    def overload(self):
        return self._ol_hold > 0

    @property
    def pinned(self):
        return self.level >= self.PIN

    def _set_dt(self, dt):
        # 2次系の厳密な離散化。刻み幅による誤差が出ない
        self._dt = dt
        decay = VU_ZETA * VU_OMEGA
        wd = VU_OMEGA * math.sqrt(1 - VU_ZETA ** 2)
        e = math.exp(-decay * dt)
        c, s = math.cos(wd * dt), math.sin(wd * dt)
        self._a = e * (c + decay / wd * s)
        self._b = e * s / wd
        self._c = -e * s * VU_OMEGA ** 2 / wd
        self._d = e * (c - decay / wd * s)

    def advance(self, targets, dt, peak=0.0):
        """整流平均の列 targets（1要素 = dt 秒）で針を進める。"""
        if dt != self._dt:
            self._set_dt(dt)
        x, v, top = self.level, self.velocity, 0.0
        for u in targets:
            err = x - u
            x, v = u + self._a * err + self._b * v, self._c * err + self._d * v
            if x >= self.PIN:
                x, v = self.PIN, min(v, 0.0)
            elif x < 0.0:
                x, v = 0.0, 0.0
            if x > top:
                top = x
        self.level, self.velocity = x, v

        elapsed = len(targets) * dt
        self._ol_hold = OL_HOLD_SEC if peak >= OL_THRESHOLD else max(0.0, self._ol_hold - elapsed)
        if top >= self.max_level:
            self.max_level, self._max_hold = top, MAX_HOLD_SEC
        elif self._max_hold > 0:
            self._max_hold -= elapsed
        else:
            self.max_level = max(top, self.max_level * 10 ** (-MAX_FALL_DB_PER_SEC * elapsed / 20))


class StereoMeter:
    """PCM ブロックを約1msごとに整流平均し、左右の針へ渡す。"""

    def __init__(self):
        self.left, self.right = ChannelMeter(), ChannelMeter()
        self.reference_db = dict(REFERENCE_PRESETS)[DEFAULT_REFERENCE]
        self.sensitivity_db = 0.0
        self.reset_input()

    def reset_input(self):
        self._rest = np.empty((0, 2), dtype=np.float32)

    def process(self, frames, rate):
        """frames: (N, 2) の float 配列（フルスケール = 1.0）。"""
        data = np.concatenate((self._rest, frames))
        step = max(1, rate // 1000)
        n = len(data) // step
        self._rest = data[n * step:]
        if n == 0:
            return
        rect = np.abs(data[:n * step])
        # 正弦波の整流平均は 振幅×2/π。ピーク換算してから基準レベルとの比にする
        gain = math.pi / 2 * 10 ** ((self.sensitivity_db - self.reference_db) / 20)
        means = rect.reshape(n, step, 2).mean(axis=1) * gain
        peaks = rect.max(axis=0)
        self.left.advance(means[:, 0].tolist(), step / rate, float(peaks[0]))
        self.right.advance(means[:, 1].tolist(), step / rate, float(peaks[1]))

    def silence(self, seconds):
        targets = [0.0] * max(1, round(min(seconds, 2.0) * 1000))
        self.left.advance(targets, 0.001)
        self.right.advance(targets, 0.001)


def _dial_gradient(width, height):
    """文字盤の縦グラデーションを1枚の画像で作る（図形を並べるより再描画が軽い）。"""
    t = np.linspace(0, 1, height)
    fade = 1.0 - 0.25 * (2 * np.abs(t - 0.5)) ** 1.5
    lo, hi = np.array([0xD8, 0xCC, 0xB8]), np.array([0xF0, 0xE8, 0xDC])
    rows = (lo + (hi - lo) * fade[:, None]).astype(np.uint8)
    pixels = np.repeat(rows[:, None, :], width, axis=1)
    return tk.PhotoImage(data=b"P6 %d %d 255\n" % (width, height) + pixels.tobytes(), format="PPM")


def _draw_one_meter(canvas, ox, oy, w, h, meter, label):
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

    def t_to_angle(t):
        return ANGLE_LEFT - (ANGLE_LEFT - ANGLE_RIGHT) * t

    def rad_to_xy(r, rad):
        return cx + r * math.cos(rad), cy - r * math.sin(rad) * ELLIPSE_Y

    def draw_smooth_arc(cx_c, cy_c, r, start_deg, extent_deg, color, width):
        n = max(24, int(abs(extent_deg)))
        points = []
        for i in range(n + 1):
            a = math.radians(start_deg + extent_deg * i / n)
            points += [cx_c + r * math.cos(a), cy_c - r * math.sin(a) * ELLIPSE_Y]
        canvas.create_line(*points, fill=color, width=width, capstyle=tk.BUTT, tags=static_tag)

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

        dial_image = _dial_gradient(dial_right - dial_left, dial_bottom - dial_top)
        canvas.create_image(dial_left, dial_top, image=dial_image, anchor="nw", tags=static_tag)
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
        draw_smooth_arc(cx, cy, radius, ANGLE_RIGHT, t_to_angle(db_to_t(0)) - ANGLE_RIGHT, RED_ZONE, 4)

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

        curr_text_id = canvas.create_text(box1_x1 + box_w // 2, box_y + box_h // 2, text="---", fill=READOUT_FG, font=(FONT_MONO, 11, "bold"), tags=dynamic_tag)
        peak_text_id = canvas.create_text(box2_x1 + box_w // 2, box_y + box_h // 2, text="---", fill=READOUT_FG, font=(FONT_MONO, 11, "bold"), tags=dynamic_tag)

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
            "dial_image": dial_image,  # 参照を保持しないと画像が消える
            "shown": {},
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
    shown = cache["shown"]
    t_level = min(PIN_T, meter.level / 10 ** (SCALE_MAX_DB / 20))
    if abs(t_level - shown.get("t", -1)) > 1e-4:
        shown["t"] = t_level
        _move_needle(canvas, cache, cx, cy, radius, math.radians(t_to_angle(t_level)), rad_to_xy)

    lamp_on = meter.overload
    if shown.get("lamp") != lamp_on:
        shown["lamp"] = lamp_on
        canvas.itemconfig(cache["lamp_inner_id"], fill="#d02020" if lamp_on else "#2a0f0f", outline="#ff7070" if lamp_on else "#4a2020")

    for key, value in (("curr_text_id", meter.level), ("peak_text_id", meter.max_level)):
        text = _format_vu(value)
        if shown.get(key) != text:
            shown[key] = text
            canvas.itemconfig(cache[key], text=text)


def _format_vu(rel):
    if rel >= ChannelMeter.PIN:
        return "OVER"
    db = rel_to_db(rel)
    return "---" if db < -40 else f"{db:+.1f}"


def _move_needle(canvas, cache, cx, cy, radius, rad, rad_to_xy):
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

        self.meter = StereoMeter()
        self._blocks = deque(maxlen=512)  # 音声スレッド → UI の受け渡し
        self._watcher = DefaultOutputWatcher()
        self._output_id = None
        self._last_data = self._last_tick = time.perf_counter()
        self._next_check = 0.0
        self._error = None
        self._status_text = None
        self._layout = None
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
        ctrl_panel.pack(side=tk.RIGHT, padx=12, pady=3)
        ctrl_inner = tk.Frame(ctrl_panel, bg=CHASSIS, padx=14, pady=1)
        ctrl_inner.pack()
        ctrl_row = tk.Frame(ctrl_inner, bg=CHASSIS)
        ctrl_row.pack()

        def _add_menu_control(parent, label_text, var_name, presets, default, callback):
            f = tk.Frame(parent, bg=CHASSIS)
            f.pack(side=tk.LEFT, padx=(0, 14))
            _bind_drag(f)
            tk.Label(f, text=label_text, font=(FONT_UI, 8), fg=LABEL_FG, bg=CHASSIS).pack(side=tk.LEFT, padx=(0, 4))
            var = tk.StringVar(value=default)
            setattr(self, var_name, var)
            menu = tk.OptionMenu(f, var, *[s[0] for s in presets], command=callback)
            menu.configure(bg="#161616", fg=HEADER_FG, highlightthickness=0, font=(FONT_UI, 9))
            menu["menu"].configure(bg="#161616", fg=HEADER_FG)
            menu.pack(side=tk.LEFT)
            return f

        _add_menu_control(ctrl_row, "0VU", "vu_ref_var", REFERENCE_PRESETS, DEFAULT_REFERENCE, self._on_reference_change)
        _add_menu_control(ctrl_row, "SENS", "vu_sens_var", SENSITIVITY_PRESETS, "NORMAL", self._on_vu_sensitivity_change)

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
        self.vu_canvas.bind("<Configure>", lambda e: self._layout_vu_meters())

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _start_drag(self, event):
        self._drag_start_x = event.x_root - self.root.winfo_x()
        self._drag_start_y = event.y_root - self.root.winfo_y()

    def _on_drag(self, event):
        self.root.geometry(f"+{event.x_root - self._drag_start_x}+{event.y_root - self._drag_start_y}")

    def _on_vu_sensitivity_change(self, value):
        self.meter.sensitivity_db = dict(SENSITIVITY_PRESETS)[value]

    def _on_reference_change(self, value):
        self.meter.reference_db = dict(REFERENCE_PRESETS)[value]

    def _toggle_always_on_top(self):
        self._always_on_top = not self._always_on_top
        self.root.attributes("-topmost", self._always_on_top)
        if self._always_on_top:
            self._topmost_btn.configure(text="■ TOP", fg="#a0e8c0")
        else:
            self._topmost_btn.configure(text="□ TOP", fg="#80c8a0")

    def _open_audio(self):
        # PyAudio を作り直さないと、変更後のデバイス一覧が反映されない
        self.pyaudio_instance = pyaudio.PyAudio()
        self.device = get_loopback_device(self.pyaudio_instance)
        self.channels = max(1, self.device["maxInputChannels"])
        self.rate = int(self.device["defaultSampleRate"])
        self.stream = self.pyaudio_instance.open(
            format=FORMAT,
            channels=self.channels,
            rate=self.rate,
            frames_per_buffer=BLOCKSIZE,
            input=True,
            input_device_index=self.device["index"],
            stream_callback=self._on_audio,
        )

    def _on_audio(self, in_data, frame_count, time_info, status):
        """音声スレッドから呼ばれる。溜めるだけにして取りこぼしを防ぐ。"""
        self._blocks.append(in_data)
        return None, pyaudio.paContinue

    def _close_audio(self):
        for obj, names in ((self.stream, ("stop_stream", "close")), (self.pyaudio_instance, ("terminate",))):
            for name in names if obj else ():
                try:
                    getattr(obj, name)()
                except Exception:
                    pass  # デバイスが既に外れている場合
        self.stream = self.pyaudio_instance = None
        self._blocks.clear()
        self.meter.reset_input()

    def _reload_audio_device(self):
        """現在の既定デバイスにつなぎ直す。失敗時は一定間隔で再試行される。"""
        self._close_audio()
        self._output_id = self._watcher.current_id()
        try:
            self._open_audio()
            self._error = None
        except Exception as e:
            self._close_audio()
            self._error = str(e) or type(e).__name__
        self._next_check = time.perf_counter() + (RETRY_SEC if self._error else DEVICE_CHECK_SEC)

    def _check_device(self):
        """既定デバイスの変更やストリーム停止を検出してつなぎ直す。"""
        self._next_check = time.perf_counter() + DEVICE_CHECK_SEC
        if (self.stream is None or not self.stream.is_active()
                or self._watcher.current_id() != self._output_id):
            self._reload_audio_device()

    def _setup_audio(self):
        self._reload_audio_device()
        self._update_loop()

    def _process_audio(self):
        now = time.perf_counter()
        elapsed, self._last_tick = now - self._last_tick, now
        blocks = []
        while self._blocks:
            blocks.append(self._blocks.popleft())
        if blocks:
            self._last_data = now
            data = np.frombuffer(b"".join(blocks), dtype=np.int16).astype(np.float32) / 32768.0
            data = data.reshape(-1, self.channels)
            # モノラルは左右に同じ信号、多チャンネルは先頭2ch（FL/FR）
            self.meter.process(data[:, [0, 0]] if self.channels == 1 else data[:, :2], self.rate)
        elif now - self._last_data > SILENCE_AFTER_SEC:
            self.meter.silence(elapsed)

    def _update_status(self):
        if self._error:
            text = f"ERROR: {self._error}"
        else:
            name = self.device["name"].replace(" [Loopback]", "")
            quiet = max(self.meter.left.level, self.meter.right.level) < 1e-3
            text = f"{name}  -  NO SIGNAL" if quiet else name
        if len(text) > 60:
            text = text[:59] + "…"
        if text != self._status_text:
            self._status_text = text
            self.vu_canvas.itemconfig("status", text=text, fill="#d07040" if self._error else SCALE_GRAY)

    def _layout_vu_meters(self):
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

        self._layout = (ox, oy, meter_w, meter_h, divider)
        self.vu_canvas.delete("lr_labels", "status")
        label_y = oy + meter_h + 14
        self.vu_canvas.create_text(ox + meter_w // 2, label_y, text="L", fill=LABEL_FG, font=(FONT_UI, 10), tags="lr_labels")
        self.vu_canvas.create_text(ox + meter_w + divider + meter_w // 2, label_y, text="R", fill=LABEL_FG, font=(FONT_UI, 10), tags="lr_labels")
        self.vu_canvas.create_text(cw // 2, label_y, text="", font=(FONT_UI, 8), tags="status")
        self._status_text = None
        self._draw_vu_meters()

    def _draw_vu_meters(self):
        if self._layout is None:
            return
        ox, oy, meter_w, meter_h, divider = self._layout
        _draw_one_meter(self.vu_canvas, ox, oy, meter_w, meter_h, self.meter.left, "vul")
        _draw_one_meter(self.vu_canvas, ox + meter_w + divider, oy, meter_w, meter_h, self.meter.right, "vur")

    def _update_loop(self):
        try:
            if time.perf_counter() >= self._next_check:
                self._check_device()
            self._process_audio()
            self._draw_vu_meters()
            self._update_status()
        except Exception as e:
            # UIループは止めず、原因を画面に出してつなぎ直しを待つ
            self._close_audio()
            self._error = f"{type(e).__name__}: {e}"
            self._next_check = time.perf_counter() + RETRY_SEC
            self._status_text = None
            self._update_status()
        finally:
            self.root.after(FRAME_MS, self._update_loop)

    def _on_close(self):
        self._close_audio()
        self.root.destroy()

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    app = SpectrumAnalyzer()
    app.run()