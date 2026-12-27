"""
ビンテージVUメーター（クラシカル仕上げ）
画像参照：クレームダイヤル・黒針・赤ゾーン・窪んだフレーム
tkinter + pyaudiowpatch  ※Windowsのみ対応
"""

import ctypes
import json
import math
import os
import sys
import struct
import time
import tkinter as tk
import tkinter.font as tkfont
import zlib
from collections import deque
from ctypes import wintypes
from pathlib import Path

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
DIAL_TEXT = "#4a3c2c"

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

# --- 寸法（倍率1.0のときのピクセル数。表示時に倍率を掛ける）---
BEZEL, MINI_BEZEL = 16, 8
METER_W, METER_H = 467, 295
DIVIDER = 14
LABEL_SPACE = 24
CANVAS_MARGIN = 8
FULL_SIZE = (1000, 420)
MINI_SIZE = (984, 356)
FULL_SCALE_RANGE = (0.75, 3.0)
MINI_SCALE_RANGE = (0.35, 3.0)
MINI_DEFAULT_SCALE = 0.6
DETAIL_MIN_SCALE = 0.75    # これより小さいときは銘板などの細かい文字を省く
RESIZE_CORNER = 28

# フォント（Segoe UI は Windows で ClearType 最適化済み・文字が鮮明）
FONT_UI = "Segoe UI"
FONT_MONO = "Consolas"
PX_PER_POINT = 1.75  # 盤面の寸法に対して読みやすい大きさ


def _px(points, scale, minimum=9):
    """倍率1.0でのポイント数を、倍率込みのピクセル指定（負値）にする。"""
    return -max(minimum, round(points * PX_PER_POINT * scale))


def settings_path():
    return Path(os.environ.get("APPDATA") or Path.home()) / "vu-meter" / "settings.json"


def load_settings():
    """保存済みの設定を返す。壊れた値や未知の値は既定値に戻す。"""
    result = {"reference": DEFAULT_REFERENCE, "sensitivity": "NORMAL", "topmost": False, "mini": False,
              "x": None, "y": None, "full_scale": None, "mini_scale": None}
    try:
        saved = json.loads(settings_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return result
    if not isinstance(saved, dict):
        return result

    def number(value):
        return type(value) in (int, float) and math.isfinite(value) and abs(value) < 1e6

    if saved.get("reference") in [name for name, _ in REFERENCE_PRESETS]:
        result["reference"] = saved["reference"]
    if saved.get("sensitivity") in [name for name, _ in SENSITIVITY_PRESETS]:
        result["sensitivity"] = saved["sensitivity"]
    for key in ("topmost", "mini"):
        result[key] = saved.get(key) is True
    if number(saved.get("x")) and number(saved.get("y")):
        result["x"], result["y"] = int(saved["x"]), int(saved["y"])
    for key in ("full_scale", "mini_scale"):
        if number(saved.get(key)):
            result[key] = float(saved[key])
    return result


def save_settings(values):
    path = settings_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(values, indent=2), encoding="utf-8")
        temp.replace(path)  # 書き込み途中で終了しても元の設定を壊さない
    except OSError:
        pass  # 保存できなくてもメーターは動かし続ける


class _MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]


_user32 = ctypes.WinDLL("user32")
_user32.MonitorFromRect.argtypes = [ctypes.POINTER(wintypes.RECT), wintypes.DWORD]
_user32.MonitorFromRect.restype = wintypes.HMONITOR
_user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(_MONITORINFO)]
_user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
_user32.GetAncestor.restype = wintypes.HWND
# 32bit版 Windows には ...PtrW がない
_get_window_long = getattr(_user32, "GetWindowLongPtrW", None) or _user32.GetWindowLongW
_set_window_long = getattr(_user32, "SetWindowLongPtrW", None) or _user32.SetWindowLongW
_get_window_long.argtypes = [wintypes.HWND, ctypes.c_int]
_get_window_long.restype = ctypes.c_ssize_t
_set_window_long.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
_set_window_long.restype = ctypes.c_ssize_t


def on_any_monitor(x, y, w, h):
    return bool(_user32.MonitorFromRect(ctypes.byref(wintypes.RECT(x, y, x + w, y + h)), 0))


def nearest_work_area(x, y, w, h):
    """最も近いモニターの、タスクバーを除く領域 (left, top, right, bottom)。"""
    monitor = _user32.MonitorFromRect(ctypes.byref(wintypes.RECT(x, y, x + w, y + h)), 2)
    info = _MONITORINFO(cbSize=ctypes.sizeof(_MONITORINFO))
    _user32.GetMonitorInfoW(monitor, ctypes.byref(info))
    r = info.rcWork
    return r.left, r.top, r.right, r.bottom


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


class DialWhisper:
    """状況に応じて文字盤にうっすら浮かぶ一言。指示値には影響しない。"""

    FADE_SEC = 0.6
    # (状態, 続いたら出す秒数, 終わってから残す秒数, 文字)
    RULES = [
        ("pinned", 0.3, 2.5, "Easy, tiger..."),
        ("steady", 3.0, 0.5, "Spot on."),
        ("silent", 20.0, 0.0, "z z z ..."),
    ]

    def __init__(self):
        self.text = ""
        self.opacity = 0.0
        self._since = {}
        self._until = {}
        self._last = None

    def update(self, meter, now):
        """(文字, 不透明度 0〜1) を返す。"""
        dt = 0.0 if self._last is None else now - self._last
        self._last = now
        states = {
            "pinned": meter.pinned,
            "steady": abs(rel_to_db(meter.level)) < 0.15,  # 0VU の校正信号
            "silent": meter.level < 1e-3,
        }
        wanted = ""
        for state, delay, linger, text in self.RULES:
            if states[state]:
                if now - self._since.setdefault(state, now) >= delay:
                    self._until[state] = now + linger
            else:
                self._since.pop(state, None)
            if not wanted and now <= self._until.get(state, -math.inf):
                wanted = text
        if wanted and self.opacity == 0.0:
            self.text = wanted
        # 別の一言に変わるときは、いったん消してから出す
        step = dt / self.FADE_SEC
        if wanted and wanted == self.text:
            self.opacity = min(1.0, self.opacity + step)
        else:
            self.opacity = max(0.0, self.opacity - step)
        return self.text, self.opacity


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


def _dial_image(width, height):
    """電球で裏から照らされた文字盤。中央下の光源から周辺へ、明るさと色温度が落ちる。"""
    x = np.linspace(-1, 1, width)[None, :]
    y = np.linspace(0, 1, height)[:, None]
    # 光源は針の軸の少し上。横長に広がる
    distance = np.sqrt((x / 1.15) ** 2 + ((y - 0.62) / 0.80) ** 2)
    light = 1 / (1 + (distance / 0.95) ** 2.6)
    # 枠の内側にできる影
    edge = np.minimum((1 - np.abs(x)) * width / 2, np.minimum(y, 1 - y) * height) / height
    light = light * (1 - 0.16 * np.exp(-edge / 0.035))
    stops = [0.25, 0.45, 0.70, 1.0]
    channels = ([196, 226, 246, 255], [150, 188, 221, 243], [92, 130, 174, 212])
    pixels = np.stack([np.interp(light, stops, channel) for channel in channels], axis=2)
    # 滑らかな階調が縞に見えないよう、ごく弱いノイズを混ぜる
    pixels += np.random.default_rng(0).uniform(-0.8, 0.8, (height, width, 1))
    data = np.clip(np.rint(pixels), 0, 255).astype(np.uint8).tobytes()
    return tk.PhotoImage(data=b"P6 %d %d 255\n" % (width, height) + data, format="PPM")


LAMP_HALF = 27     # ランプ画像の中心から端まで（にじむ光を含む）
LAMP_LENS_R = 6.6
LAMP_RING_R = 9.2


def _png(rgba):
    """(H, W, 4) の uint8 配列を PNG にする（tkinter で半透明を使うため）。"""
    h, w = rgba.shape[:2]
    rows = np.concatenate((np.zeros((h, 1), np.uint8), rgba.reshape(h, w * 4)), axis=1)

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows.tobytes())) + chunk(b"IEND", b""))


def _lamp_image(scale, lit):
    """OLランプ：金属リング、ガラスのレンズ、映り込み、点灯時のにじむ光。光源は左上。"""
    size = max(8, round(LAMP_HALF * 2 * scale))
    axis = ((np.arange(size) + 0.5) / size * 2 - 1) * LAMP_HALF
    x, y = np.meshgrid(axis, axis)
    d = np.hypot(x, y)
    color = np.zeros((size, size, 3))
    alpha = np.zeros((size, size))

    def disc(radius, dist=d):
        return np.clip((radius - dist) * scale + 0.5, 0, 1)

    def blob(cx, cy, rx, ry):
        return np.exp(-(((x - cx) / rx) ** 2 + ((y - cy) / ry) ** 2))

    def over(rgb, a):
        """rgb を不透明度 a で重ねる。"""
        nonlocal color, alpha
        out = a + alpha * (1 - a)
        rgb = np.broadcast_to(np.asarray(rgb, dtype=float), color.shape)
        mixed = rgb * a[..., None] + color * (alpha * (1 - a))[..., None]
        color = mixed / np.maximum(out, 1e-6)[..., None]
        alpha = out

    # 盤面に落ちる影
    over((40, 30, 20), 0.55 * np.exp(-(np.maximum(np.hypot(x - 1.2, y - 1.6) - LAMP_RING_R, 0) / 1.6) ** 2))
    if lit:
        # 盤面を照らす光。端で必ず 0 になるよう減衰させる
        t = np.clip((d - LAMP_LENS_R) / (LAMP_HALF - LAMP_LENS_R), 0, 1)
        over((255, 60, 30), 0.72 * (1 - t) ** 2.6)

    # 金属リング：外側の斜面は左上が明るく、内側の斜面は逆になる
    facing = -(x + y) / (np.sqrt(2) * np.maximum(d, 1e-6))
    middle = (LAMP_LENS_R + LAMP_RING_R) / 2
    slope = np.clip((d - middle) / 0.7, -1, 1)
    shade = np.clip(0.42 + 0.40 * facing * slope, 0.05, 1)
    ring = shade[..., None] * np.array([205, 200, 192])
    if lit:
        ring = ring + np.array([150, 30, 14]) * np.clip(1 - (d - LAMP_LENS_R) / 2.2, 0, 1)[..., None]
    over(np.clip(ring, 0, 255), disc(LAMP_RING_R))
    over((14, 6, 6), disc(LAMP_LENS_R + 0.5))

    # レンズ
    q = np.clip(d / LAMP_LENS_R, 0, 1)[..., None]
    if lit:
        stops, reds = [0, 0.28, 0.62, 1], ([255, 255, 255, 176], [244, 176, 58, 14], [214, 104, 34, 12])
    else:
        stops, reds = [0, 0.45, 0.8, 1], ([112, 92, 58, 30], [20, 14, 9, 6], [20, 14, 9, 7])
    lens = np.concatenate([np.interp(q, stops, channel) for channel in reds], axis=2)
    if not lit:
        # ガラスを抜けた光が右下の内側に集まる
        lens = lens + np.array([120, 26, 22]) * blob(2.4, 2.8, 2.6, 2.2)[..., None]
    over(np.clip(lens, 0, 255), disc(LAMP_LENS_R))
    # ガラス表面の映り込み
    inside = disc(LAMP_LENS_R - 0.5)
    over((255, 250, 244), (0.55 if lit else 0.78) * blob(-2.3, -2.9, 1.9, 1.2) * inside)
    over((255, 235, 225), (0.10 if lit else 0.16) * inside * np.clip(-y / LAMP_LENS_R, 0, 1))

    rgba = np.dstack((color, alpha * 255))
    return tk.PhotoImage(data=_png(np.clip(np.rint(rgba), 0, 255).astype(np.uint8)), format="png")


def _draw_one_meter(canvas, left, top, scale, meter, label, whisper=("", 0.0)):
    """静的背景は初回のみ描画、毎フレームは動的要素のみ更新。"""
    # 倍率1.0の座標で組み立て、最後にまとめて拡大・移動する
    ox, oy, w, h = 0, 0, METER_W, METER_H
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

    def lw(width):
        return max(1, width * scale)

    def font(family, points, *style):
        return (family, _px(points, scale), *style)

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
        canvas.create_line(*points, fill=color, width=lw(width), capstyle=tk.BUTT, tags=static_tag)

    if not hasattr(canvas, "_meter_cache"):
        canvas._meter_cache = {}
    meter_key = (left, top, scale)
    static_tag = f"{label}_static"
    dynamic_tag = f"{label}_dynamic"
    cache = canvas._meter_cache.get(label)

    if cache is None or cache["meter_key"] != meter_key:
        canvas.delete(static_tag)
        canvas.delete(dynamic_tag)
        scale_font = font(FONT_UI, 8)
        scale_font_red = font(FONT_UI, 8)

        # static background
        canvas.create_rectangle(ox, oy, ox + w, oy + h, fill=CHASSIS_LO, outline="", tags=static_tag)
        canvas.create_rectangle(ox + 2, oy + 2, ox + w - 2, oy + h - 2, fill=CHASSIS_OUTER, outline="", tags=static_tag)
        canvas.create_rectangle(ox + 5, oy + 5, ox + w - 5, oy + h - 5, fill=CHASSIS, outline="", tags=static_tag)
        canvas.create_line(ox + 5, oy + 5, ox + w - 5, oy + 5, fill="#1a1a1a", width=lw(2), tags=static_tag)
        canvas.create_line(ox + 5, oy + 5, ox + 5, oy + h - 5, fill="#1a1a1a", width=lw(2), tags=static_tag)
        canvas.create_line(ox + 5, oy + h - 5, ox + w - 5, oy + h - 5, fill="#404040", width=lw(1), tags=static_tag)
        canvas.create_line(ox + w - 5, oy + 5, ox + w - 5, oy + h - 5, fill="#404040", width=lw(1), tags=static_tag)

        dial_image = _dial_image(round((dial_right - dial_left) * scale), round((dial_bottom - dial_top) * scale))
        canvas.create_image(dial_left, dial_top, image=dial_image, anchor="nw", tags=static_tag)
        canvas.create_rectangle(dial_left, dial_top, dial_right, dial_bottom, outline="#a09068", width=lw(1), tags=static_tag)

        canvas.create_line(dial_left + 2, dial_top + 2, dial_right - 2, dial_top + 2, fill="#c0b090", width=lw(1), tags=static_tag)
        canvas.create_line(dial_left + 2, dial_top + 2, dial_left + 2, dial_bottom - 2, fill="#c0b090", width=lw(1), tags=static_tag)
        canvas.create_line(dial_left + 2, dial_bottom - 2, dial_right - 2, dial_bottom - 2, fill="#2a2820", width=lw(1), tags=static_tag)
        canvas.create_line(dial_right - 2, dial_top + 2, dial_right - 2, dial_bottom - 2, fill="#2a2820", width=lw(1), tags=static_tag)

        canvas.create_text(cx, cy - 125, text="VU", fill="black", font=font(FONT_UI, 14, "bold"), tags=static_tag)

        lamp_x = dial_right - 18
        lamp_y = dial_top + 17
        lamp_images = {lit: _lamp_image(scale, lit) for lit in (False, True)}
        lamp_id = canvas.create_image(lamp_x, lamp_y, image=lamp_images[False], tags=dynamic_tag)
        canvas.create_text(lamp_x - 14, lamp_y, text="OL", fill=DIAL_TEXT, font=font(FONT_UI, 7), anchor="e", tags=static_tag)

        draw_smooth_arc(cx, cy, radius, ANGLE_RIGHT, ANGLE_LEFT - ANGLE_RIGHT, SCALE_BLACK, 2)
        draw_smooth_arc(cx, cy, radius, ANGLE_RIGHT, t_to_angle(db_to_t(0)) - ANGLE_RIGHT, RED_ZONE, 4)

        major_dbs = [-20, -10, -7, -5, -3, -2, -1, 0]
        label_dbs_black = [-20, -10, -7, -5, -3, 0]
        label_dx_black = {-20: -6, -10: 0, -7: 0, -5: 0, -3: 0, 0: 4}
        for db in major_dbs:
            rad = math.radians(t_to_angle(db_to_t(db)))
            x1, y1 = rad_to_xy(radius + 1, rad)
            x2, y2 = rad_to_xy(radius + 48, rad)
            canvas.create_line(x1, y1, x2, y2, fill=SCALE_BLACK, width=lw(2), tags=static_tag)
            if db in label_dbs_black:
                tx = x2 + label_dx_black[db]
                ty = y2 - 16
                canvas.create_text(tx, ty, text=str(db), fill=SCALE_BLACK, font=scale_font, anchor="center", tags=static_tag)

        for db in [-15, -8, -6, -4, -2.5, -1.5, -0.5]:
            rad = math.radians(t_to_angle(db_to_t(db)))
            x1, y1 = rad_to_xy(radius + 1, rad)
            x2, y2 = rad_to_xy(radius + 31, rad)
            canvas.create_line(x1, y1, x2, y2, fill=DIAL_TEXT, width=lw(1), tags=static_tag)

        for db in [1, 2, 3]:
            rad = math.radians(t_to_angle(db_to_t(db)))
            x1, y1 = rad_to_xy(radius + 1, rad)
            x2, y2 = rad_to_xy(radius + 46, rad)
            canvas.create_line(x1, y1, x2, y2, fill=RED_ZONE, width=lw(2), tags=static_tag)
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
            canvas.create_rectangle(x1, box_y, x2, box_y + box_h, fill=READOUT_BG, outline="#333", width=lw(1), tags=static_tag)
            canvas.create_rectangle(x1 + 2, box_y + 2, x2 - 2, box_y + box_h - 2, fill="#0c0c0a", outline="", tags=static_tag)

        curr_text_id = canvas.create_text(box1_x1 + box_w // 2, box_y + box_h // 2, text="---", fill=READOUT_FG, font=font(FONT_MONO, 11, "bold"), tags=dynamic_tag)
        peak_text_id = canvas.create_text(box2_x1 + box_w // 2, box_y + box_h // 2, text="---", fill=READOUT_FG, font=font(FONT_MONO, 11, "bold"), tags=dynamic_tag)

        plate_y2 = box_y - 24
        canvas.create_text(cx, plate_y2 + 2, text="Crimson Turner", fill="#5c4a34", font=font("Times New Roman", 11, "italic"), tags=static_tag)
        if scale >= DETAIL_MIN_SCALE:
            canvas.create_text(box1_x1 + box_w // 2, box_y - 10, text="CURRENT", fill=DIAL_TEXT, font=font(FONT_UI, 7), tags=static_tag)
            canvas.create_text(box2_x1 + box_w // 2, box_y - 10, text="MAX.", fill=DIAL_TEXT, font=font(FONT_UI, 7), tags=static_tag)
            plate_y1 = box_y - 34
            plate_y3 = box_y - 14
            offset_y = -20
            canvas.create_text(dial_left + 10, plate_y1 + offset_y, text="MODEL", fill=DIAL_TEXT, font=font(FONT_UI, 6), anchor="w", tags=static_tag)
            canvas.create_text(dial_left + 52, plate_y1 + offset_y, text="VU-110", fill=DIAL_TEXT, font=font(FONT_UI, 6), anchor="w", tags=static_tag)
            canvas.create_text(dial_left + 10, plate_y2 + offset_y, text="RECTIFIER", fill=DIAL_TEXT, font=font(FONT_UI, 6), anchor="w", tags=static_tag)
            canvas.create_text(dial_left + 72, plate_y2 + offset_y, text="TWO EARS", fill=DIAL_TEXT, font=font(FONT_UI, 6), anchor="w", tags=static_tag)
            canvas.create_text(dial_left + 10, plate_y3 + offset_y, text="HANDLE WITH GROOVE", fill=DIAL_TEXT, font=font(FONT_UI, 6), anchor="w", tags=static_tag)
            canvas.create_text(dial_right - 90, plate_y1 + offset_y, text="SER.", fill=DIAL_TEXT, font=font(FONT_UI, 6), anchor="w", tags=static_tag)
            canvas.create_text(dial_right - 54, plate_y1 + offset_y, text="28C0739", fill=DIAL_TEXT, font=font(FONT_UI, 6), anchor="w", tags=static_tag)
            canvas.create_text(dial_right - 90, plate_y2 + offset_y, text="0VU = 1.228V", fill=DIAL_TEXT, font=font(FONT_UI, 6), anchor="w", tags=static_tag)
            canvas.create_text(dial_right - 90, plate_y3 + offset_y, text="Z=7500 OHM", fill=DIAL_TEXT, font=font(FONT_UI, 6), anchor="w", tags=static_tag)

        screw_y = oy + h - 12
        canvas.create_oval(cx - 6, screw_y - 4, cx + 6, screw_y + 4, fill="#0a0a0a", outline="#333", width=lw(1), tags=static_tag)
        canvas.create_line(cx - 2, screw_y, cx + 2, screw_y, fill="#333", width=lw(1), tags=static_tag)
        whisper_id = canvas.create_text(cx, cy - 92, text="", font=font("Times New Roman", 11, "italic"), tags=dynamic_tag)
        pivot_id = canvas.create_oval(cx - 7, cy - 5, cx + 7, cy + 5, fill=PIVOT, outline="#252018", width=lw(1), tags=dynamic_tag)
        needle_shadow_id = canvas.create_polygon(0, 0, 0, 0, 0, 0, 0, 0, fill="#301810", outline="", tags=dynamic_tag)
        needle_base_id = canvas.create_polygon(0, 0, 0, 0, 0, 0, 0, 0, fill="#803020", outline="", tags=dynamic_tag)
        needle_hi_id = canvas.create_polygon(0, 0, 0, 0, 0, 0, 0, 0, fill="#b05040", outline="#802820", width=lw(1), tags=dynamic_tag)

        cache = {
            "meter_key": meter_key,
            "dial_image": dial_image,  # 参照を保持しないと画像が消える
            "shown": {},
            "lamp_id": lamp_id,
            "whisper_id": whisper_id,
            "lamp_images": lamp_images,
            "curr_text_id": curr_text_id,
            "peak_text_id": peak_text_id,
            "needle_shadow_id": needle_shadow_id,
            "needle_base_id": needle_base_id,
            "needle_hi_id": needle_hi_id,
            "pivot_id": pivot_id,
        }
        canvas._meter_cache[label] = cache
        for tag in (static_tag, dynamic_tag):
            canvas.scale(tag, 0, 0, scale, scale)
            canvas.move(tag, left, top)
        canvas.tag_raise(dynamic_tag)

    # dynamic update only
    shown = cache["shown"]
    t_level = min(PIN_T, meter.level / 10 ** (SCALE_MAX_DB / 20))
    if abs(t_level - shown.get("t", -1)) > 1e-4:
        shown["t"] = t_level
        _move_needle(canvas, cache, (left, top, scale), cx, cy, radius, math.radians(t_to_angle(t_level)), rad_to_xy)

    lamp_on = meter.overload
    if shown.get("lamp") != lamp_on:
        shown["lamp"] = lamp_on
        canvas.itemconfig(cache["lamp_id"], image=cache["lamp_images"][lamp_on])

    text, opacity = whisper
    step = round(opacity * 16)
    if shown.get("whisper") != (text, step):
        shown["whisper"] = (text, step)
        # 盤面の色から文字色へ寄せて、浮かび上がるように見せる
        mix = [round(a + (b - a) * step / 16) for a, b in zip((254, 238, 205), (112, 84, 54))]
        canvas.itemconfig(cache["whisper_id"], text=text if step else "", fill="#%02x%02x%02x" % tuple(mix))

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


def _move_needle(canvas, cache, placement, cx, cy, radius, rad, rad_to_xy):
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

    left, top, scale = placement

    def place(key, points, dx=0.0, dy=0.0):
        canvas.coords(cache[key], *[c for x, y in points for c in (left + (x + dx) * scale, top + (y + dy) * scale)])

    place("needle_shadow_id", (p1, p2, p3, p4), sx, sy)
    place("needle_base_id", (p1, p2, p3, p4))
    place("needle_hi_id", (mid1, mid2, p3, p4))


class SpectrumAnalyzer:
    def __init__(self):
        self.root = tk.Tk()
        self.root.title("VU METER")
        self.root.withdraw()  # 位置とスタイルが決まるまで見せない
        self.root.configure(bg=CHASSIS)
        self.root.minsize(1, 1)

        self.settings = load_settings()
        self.stream = None
        self.pyaudio_instance = None
        self.device = None
        self.channels = 1
        self.rate = 48000

        self.meter = StereoMeter()
        self.meter.reference_db = dict(REFERENCE_PRESETS)[self.settings["reference"]]
        self.meter.sensitivity_db = dict(SENSITIVITY_PRESETS)[self.settings["sensitivity"]]
        self._whispers = (DialWhisper(), DialWhisper())
        self._blocks = deque(maxlen=512)  # 音声スレッド → UI の受け渡し
        self._watcher = DefaultOutputWatcher()
        self._output_id = None
        self._last_data = self._last_tick = time.perf_counter()
        self._next_check = 0.0
        self._error = None
        self._status_source = None
        self._layout = None
        self._save_job = None
        self._drag_start = (0, 0)
        self._resize = None
        self._ui_fonts = {}
        self._mini = self.settings["mini"]

        self._build_ui()
        self._restore_window()
        self._setup_audio()

    def _build_ui(self):
        self.frame = tk.Frame(self.root, bg=CHASSIS, padx=BEZEL, pady=BEZEL)
        self.frame.pack(fill=tk.BOTH, expand=True)

        for event, handler in (("<Motion>", self._on_edge_hover), ("<Button-1>", self._start_resize),
                               ("<B1-Motion>", self._on_resize)):
            self.frame.bind(event, handler)

        header = self.header = tk.Frame(self.frame, bg=CHASSIS)
        def _bind_drag(w):
            w.bind("<Button-1>", self._start_drag)
            w.bind("<B1-Motion>", self._on_drag)
            w.bind("<Double-Button-1>", self._toggle_mini)
        _bind_drag(header)
        lbl_title = tk.Label(header, text="VU  METER", font=self._ui_font(12, True), fg=HEADER_FG, bg=CHASSIS)
        self._title_label = lbl_title
        _bind_drag(lbl_title)

        ctrl_panel = tk.Frame(header, bg=CHASSIS_LO, relief=tk.SUNKEN, bd=2)
        self._ctrl_panel = ctrl_panel
        ctrl_panel.pack(side=tk.RIGHT, padx=12, pady=3)
        ctrl_inner = tk.Frame(ctrl_panel, bg=CHASSIS, padx=14, pady=1)
        ctrl_inner.pack()
        ctrl_row = tk.Frame(ctrl_inner, bg=CHASSIS)
        ctrl_row.pack()

        def _add_menu_control(parent, label_text, var_name, presets, default, callback):
            f = tk.Frame(parent, bg=CHASSIS)
            f.pack(side=tk.LEFT, padx=(0, 14))
            _bind_drag(f)
            tk.Label(f, text=label_text, font=self._ui_font(8), fg=LABEL_FG, bg=CHASSIS).pack(side=tk.LEFT, padx=(0, 4))
            var = tk.StringVar(value=default)
            setattr(self, var_name, var)
            menu = tk.OptionMenu(f, var, *[s[0] for s in presets], command=callback)
            menu.configure(bg="#161616", fg=HEADER_FG, highlightthickness=0, font=self._ui_font(9))
            menu["menu"].configure(bg="#161616", fg=HEADER_FG, font=self._ui_font(9))
            menu.pack(side=tk.LEFT)
            return f

        _add_menu_control(ctrl_row, "0VU", "vu_ref_var", REFERENCE_PRESETS, self.settings["reference"], self._on_reference_change)
        _add_menu_control(ctrl_row, "SENS", "vu_sens_var", SENSITIVITY_PRESETS, self.settings["sensitivity"], self._on_vu_sensitivity_change)

        self._topmost_btn = tk.Button(
            ctrl_row, text="□ TOP", font=self._ui_font(9, True),
            fg="#80c8a0", bg="#161616", activebackground="#252525", activeforeground="#a0e8c0",
            relief=tk.FLAT, bd=0, padx=10, pady=4, cursor="hand2",
            command=self._toggle_always_on_top,
        )
        self._topmost_btn.pack(side=tk.LEFT, padx=(6, 0))
        self._topmost_btn.bind("<Enter>", lambda e: self._topmost_btn.configure(bg="#252525"))
        self._topmost_btn.bind("<Leave>", lambda e: self._topmost_btn.configure(bg="#161616"))

        mini_btn = tk.Button(
            ctrl_row, text="MINI", font=self._ui_font(9, True),
            fg=HEADER_FG, bg="#161616", activebackground="#252525", activeforeground="#e8d090",
            relief=tk.FLAT, bd=0, padx=10, pady=4, cursor="hand2",
            command=self._toggle_mini,
        )
        mini_btn.pack(side=tk.LEFT, padx=(6, 0))
        mini_btn.bind("<Enter>", lambda e: mini_btn.configure(bg="#252525"))
        mini_btn.bind("<Leave>", lambda e: mini_btn.configure(bg="#161616"))

        reload_btn = tk.Button(
            ctrl_row, text="↻ RELOAD", font=self._ui_font(9, True),
            fg="#70a8d8", bg="#161616", activebackground="#252525", activeforeground="#90c8f8",
            relief=tk.FLAT, bd=0, padx=10, pady=4, cursor="hand2",
            command=self._reload_audio_device,
        )
        reload_btn.pack(side=tk.LEFT, padx=(6, 0))
        reload_btn.bind("<Enter>", lambda e: reload_btn.configure(bg="#252525"))
        reload_btn.bind("<Leave>", lambda e: reload_btn.configure(bg="#161616"))

        pwr_btn = tk.Button(
            ctrl_row, text="● POWER", font=self._ui_font(9, True),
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

        header.bind("<Configure>", self._update_title)
        ctrl_panel.bind("<Configure>", self._update_title)

        unit_frame = self._unit_frame = tk.Frame(self.frame, bg=CHASSIS_LO, padx=2, pady=2)
        unit_frame.pack(fill=tk.BOTH, expand=True)
        tk.Frame(unit_frame, bg=CHASSIS_HI, height=1).pack(fill=tk.X)
        meters_frame = tk.Frame(unit_frame, bg=CHASSIS)
        meters_frame.pack(fill=tk.BOTH, expand=True, padx=4, pady=4)

        self.vu_canvas = tk.Canvas(
            meters_frame, width=1, height=1,
            bg=CHASSIS, highlightthickness=0,
        )
        self.vu_canvas.pack(fill=tk.BOTH, expand=True)
        _bind_drag(self.vu_canvas)
        self.vu_canvas.bind("<Configure>", lambda e: self._layout_vu_meters())

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _ui_font(self, points, bold=False):
        """操作部のフォント。ウィンドウの倍率に合わせてまとめて変更する。"""
        key = (points, bold)
        if key not in self._ui_fonts:
            self._ui_fonts[key] = tkfont.Font(
                self.root, family=FONT_UI, size=_px(points, 1.0), weight="bold" if bold else "normal")
        return self._ui_fonts[key]

    # --- ウィンドウの位置と大きさ ---

    @property
    def _base_size(self):
        return MINI_SIZE if self._mini else FULL_SIZE

    @property
    def _scale(self):
        return self._scales[self._mini]

    def _set_scale(self, scale):
        low, high = MINI_SCALE_RANGE if self._mini else FULL_SCALE_RANGE
        self._scales[self._mini] = max(low, min(high, scale))

    def _window_size(self):
        return tuple(round(v * self._scale) for v in self._base_size)

    def _restore_window(self):
        left, _, right, _ = nearest_work_area(0, 0, 1, 1)
        # 初回は画面の拡大率に合わせ、画面幅の6割までに抑える
        dpi_scale = min(self.root.winfo_fpixels("1i") / 96, 0.6 * (right - left) / FULL_SIZE[0])
        self._scales = {
            False: self.settings["full_scale"] or dpi_scale,
            True: self.settings["mini_scale"] or dpi_scale * MINI_DEFAULT_SCALE,
        }
        self._x, self._y = self.settings["x"], self.settings["y"]
        self._set_scale(self._scale)
        if self._x is None:
            left, top, right, bottom = nearest_work_area(0, 0, 1, 1)
            self._fit_to_screen(0, 0)
            w, h = self._window_size()
            self._x, self._y = left + (right - left - w) // 2, top + (bottom - top - h) // 2
        self._apply_mode()
        self._apply_topmost()
        self.root.overrideredirect(True)
        self.root.update_idletasks()
        self._show_in_taskbar()
        self.root.deiconify()

    def _fit_to_screen(self, x, y):
        """画面より大きければ縮める。"""
        w, h = self._window_size()
        left, top, right, bottom = nearest_work_area(x, y, w, h)
        self._set_scale(self._scale * min(1.0, (right - left) / w, (bottom - top) / h))

    def _keep_reachable(self):
        """モニターが外れた場合などに、つかめる位置へ戻す。"""
        self._fit_to_screen(self._x, self._y)
        w, h = self._window_size()
        if not on_any_monitor(self._x + w // 4, self._y + 10, w // 2, 20):
            left, top, right, bottom = nearest_work_area(self._x, self._y, w, h)
            self._x = max(left, min(self._x, right - w))
            self._y = max(top, min(self._y, bottom - h))

    def _show_in_taskbar(self):
        """枠なしウィンドウは既定でタスクバーに出ないため、スタイルで明示する。"""
        hwnd = _user32.GetAncestor(self.root.winfo_id(), 2)
        ex_style = _get_window_long(hwnd, -20)
        _set_window_long(hwnd, -20, (ex_style & ~0x80) | 0x40000)  # TOOLWINDOW を外し APPWINDOW
        # タスクバーのクリックで最小化、右クリックで閉じられるようにする
        _set_window_long(hwnd, -16, _get_window_long(hwnd, -16) | 0x20000 | 0x80000)

    def _apply_mode(self):
        """通常表示とミニ表示を切り替える。"""
        bezel = MINI_BEZEL if self._mini else BEZEL
        self.frame.configure(padx=bezel, pady=bezel)
        if self._mini:
            self.header.pack_forget()
        else:
            self.header.pack(fill=tk.X, before=self._unit_frame)
        self._keep_reachable()
        self._apply_geometry()

    def _apply_geometry(self):
        w, h = self._window_size()
        if not self._mini:
            for (points, _), font in self._ui_fonts.items():
                size = _px(points, self._scale)
                if font.cget("size") != size:
                    font.configure(size=size)
        self.root.geometry(f"{w}x{h}+{self._x}+{self._y}")

    def _update_title(self, event=None):
        """幅が足りないときはタイトルを省き、ボタンを優先する。

        文字幅はフォント変更後の再配置で確定するため、Configure のたびに判断する。
        """
        needed = self._title_label.winfo_reqwidth() + self._ctrl_panel.winfo_reqwidth() + 64
        if needed <= self.header.winfo_width():
            self._title_label.pack(side=tk.LEFT, padx=20, pady=4)
        else:
            self._title_label.pack_forget()

    def _toggle_mini(self, event=None):
        self._mini = not self._mini
        self._set_scale(self._scale)
        self._apply_mode()
        self._schedule_save()

    def _start_drag(self, event):
        self._drag_start = (event.x_root - self._x, event.y_root - self._y)

    def _on_drag(self, event):
        self._x = event.x_root - self._drag_start[0]
        self._y = event.y_root - self._drag_start[1]
        self.root.geometry(f"+{self._x}+{self._y}")
        self._schedule_save()

    def _edge_at(self, x, y):
        """縁の位置を (横, 縦) で返す。-1 = 左/上、1 = 右/下、0 = 対象外。"""
        w, h = self._window_size()
        bezel = MINI_BEZEL if self._mini else BEZEL
        on_side = x < bezel or x >= w - bezel
        on_cap = y < bezel or y >= h - bezel
        near_x = RESIZE_CORNER if on_cap else bezel
        near_y = RESIZE_CORNER if on_side else bezel
        return ((x >= w - near_x) - (x < near_x), (y >= h - near_y) - (y < near_y))

    def _on_edge_hover(self, event):
        dx, dy = self._edge_at(event.x, event.y)
        cursor = {(0, 0): "", (0, 1): "size_ns", (1, 0): "size_we"}.get(
            (abs(dx), abs(dy)), "size_nw_se" if dx == dy else "size_ne_sw")
        if self.frame.cget("cursor") != cursor:
            self.frame.configure(cursor=cursor)

    def _start_resize(self, event):
        edge = self._edge_at(event.x, event.y)
        self._resize = (edge, event.x_root, event.y_root, self._x, self._y, *self._window_size())

    def _on_resize(self, event):
        """縦横比を保って拡大縮小する。つかんだ縁の反対側は動かさない。"""
        if self._resize is None or self._resize[0] == (0, 0):
            return
        (dx, dy), x_root, y_root, x, y, w, h = self._resize
        base_w, base_h = self._base_size
        candidates = []
        if dx:
            candidates.append((w + dx * (event.x_root - x_root)) / base_w)
        if dy:
            candidates.append((h + dy * (event.y_root - y_root)) / base_h)
        self._set_scale(max(candidates))
        new_w, new_h = self._window_size()
        self._x = x + w - new_w if dx < 0 else x
        self._y = y + h - new_h if dy < 0 else y
        self._apply_geometry()
        self._schedule_save()

    # --- 設定 ---

    def _schedule_save(self):
        """ドラッグ中に何度も書かないよう、操作が止まってから保存する。"""
        if self._save_job is not None:
            self.root.after_cancel(self._save_job)
        self._save_job = self.root.after(800, self._save_now)

    def _save_now(self):
        if self._save_job is not None:
            self.root.after_cancel(self._save_job)
            self._save_job = None
        self.settings.update(mini=self._mini, x=self._x, y=self._y,
                             full_scale=self._scales[False], mini_scale=self._scales[True])
        save_settings(self.settings)

    def _on_vu_sensitivity_change(self, value):
        self.meter.sensitivity_db = dict(SENSITIVITY_PRESETS)[value]
        self.settings["sensitivity"] = value
        self._schedule_save()

    def _on_reference_change(self, value):
        self.meter.reference_db = dict(REFERENCE_PRESETS)[value]
        self.settings["reference"] = value
        self._schedule_save()

    def _toggle_always_on_top(self):
        self.settings["topmost"] = not self.settings["topmost"]
        self._apply_topmost()
        self._schedule_save()

    def _apply_topmost(self):
        on = self.settings["topmost"]
        self.root.attributes("-topmost", on)
        self._topmost_btn.configure(text="■ TOP" if on else "□ TOP", fg="#a0e8c0" if on else "#80c8a0")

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
        if text == self._status_source:
            return
        self._status_source = text
        # L と R の間に収まる長さへ詰める
        limit = self.vu_canvas.winfo_width() // 2 - 40
        if self._status_font.measure(text) > limit:
            while text and self._status_font.measure(text + "…") > limit:
                text = text[:-1]
            text += "…"
        self.vu_canvas.itemconfig("status", text=text, fill="#d07040" if self._error else SCALE_GRAY)

    def _layout_vu_meters(self):
        cw = max(1, self.vu_canvas.winfo_width())
        ch = max(1, self.vu_canvas.winfo_height())

        scale = min((cw - CANVAS_MARGIN) / (METER_W * 2 + DIVIDER),
                    (ch - CANVAS_MARGIN) / (METER_H + LABEL_SPACE))
        if scale < 0.1:
            return  # 配置が決まる前の仮の大きさ
        step = (METER_W + DIVIDER) * scale
        ox = round((cw - step - METER_W * scale) / 2)
        oy = round((ch - (METER_H + LABEL_SPACE) * scale) / 2)

        self._layout = (ox, ox + round(step), oy, scale)
        self.vu_canvas.delete("lr_labels", "status")
        label_y = oy + (METER_H + 14) * scale
        label_font = (FONT_UI, _px(10, scale))
        for x, text in ((ox, "L"), (ox + step, "R")):
            self.vu_canvas.create_text(x + METER_W * scale / 2, label_y, text=text, fill=LABEL_FG, font=label_font, tags="lr_labels")
        self._status_font = tkfont.Font(self.root, family=FONT_UI, size=_px(8, scale))
        self.vu_canvas.create_text(cw // 2, label_y, text="", font=self._status_font, tags="status")
        self._status_source = None
        self._draw_vu_meters()

    def _draw_vu_meters(self):
        if self._layout is None:
            return
        left, right, top, scale = self._layout
        now = time.perf_counter()
        for x, meter, label, whisper in ((left, self.meter.left, "vul", self._whispers[0]),
                                         (right, self.meter.right, "vur", self._whispers[1])):
            _draw_one_meter(self.vu_canvas, x, top, scale, meter, label, whisper.update(meter, now))

    def _update_loop(self):
        try:
            if time.perf_counter() >= self._next_check:
                self._check_device()
            self._process_audio()
            self._draw_vu_meters()
            if self._layout is not None:
                self._update_status()
        except Exception as e:
            # UIループは止めず、原因を画面に出してつなぎ直しを待つ
            self._close_audio()
            self._error = f"{type(e).__name__}: {e}"
            self._next_check = time.perf_counter() + RETRY_SEC
            self._status_source = None
            self._update_status()
        finally:
            self.root.after(FRAME_MS, self._update_loop)

    def _on_close(self):
        self._save_now()
        self._close_audio()
        self.root.destroy()

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    app = SpectrumAnalyzer()
    app.run()