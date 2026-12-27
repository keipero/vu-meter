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
import time
import tkinter as tk
import tkinter.font as tkfont
from collections import deque
from ctypes import wintypes
from functools import lru_cache
from pathlib import Path

# 行列計算は使わないため、OpenBLAS のスレッド別バッファを確保させない（numpy より先に設定）
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")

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
SCALE_GRAY = "#606060"

LABEL_FG = "#a89868"
POWER_FG = "#b04848"
POWER_HOVER = "#ff7068"

# 0VU とする正弦波のレベル。dBFS はピーク基準（フルスケール正弦波 = 0 dBFS）
REFERENCE_PRESETS = [("-30 dBFS", -30.0), ("-20 dBFS", -20.0), ("-18 dBFS", -18.0), ("-14 dBFS", -14.0), ("-10 dBFS", -10.0)]
DEFAULT_REFERENCE = "-20 dBFS"

# --- VU計の特性：約300msで99%に到達、行き過ぎ 1〜1.5% ---
VU_OMEGA = 13.5    # 固有角周波数 [rad/s]
VU_ZETA = 0.8127   # 減衰比（行き過ぎ約1.25%）
SCALE_MAX_DB = 3.0
PIN_T = 1.03       # 針が止まるピンの位置（+3 = 1.0）

OL_THRESHOLD = 10 ** (-1.0 / 20)  # 針の振り切れか、サンプルピーク -1 dBFS 以上で点灯
OL_HOLD_SEC = 1.5

FRAME_MS = 33              # 描画は約30fps。針の計算は1ms刻みなので応答には影響しない
NEEDLE_MIN_PX = 0.25       # 針先の動きがこれ未満なら描き直さない
SILENCE_AFTER_SEC = 0.08   # 無音時は WASAPI ループバックからデータが来ない
DEVICE_CHECK_SEC = 1.0
RETRY_SEC = 2.0

# --- 寸法（倍率1.0のときのピクセル数。表示時に倍率を掛ける）---
BEZEL = 8
METER_W, METER_H = 467, 295
DIVIDER = 14
LABEL_SPACE = 24
CANVAS_MARGIN = 8
WINDOW_SIZE = (984, 356)
SCALE_RANGE = (0.35, 3.0)
DEFAULT_SCALE = 0.6
DETAIL_MIN_SCALE = 0.6     # これより小さいときは銘板などの細かい文字を省く
RESIZE_CORNER = 28

# フォント（Segoe UI は Windows で ClearType 最適化済み・文字が鮮明）
FONT_UI = "Segoe UI"
PX_PER_POINT = 1.75  # 盤面の寸法に対して読みやすい大きさ


def _px(points, scale, minimum=9):
    """倍率1.0でのポイント数を、倍率込みのピクセル指定（負値）にする。"""
    return -max(minimum, round(points * PX_PER_POINT * scale))


def settings_path():
    return Path(os.environ.get("APPDATA") or Path.home()) / "vu-meter" / "settings.json"


def load_settings():
    """保存済みの設定を返す。壊れた値や未知の値は既定値に戻す。"""
    result = {"reference": DEFAULT_REFERENCE, "topmost": False,
              "x": None, "y": None, "scale": None}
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
    result["topmost"] = saved.get("topmost") is True
    if number(saved.get("x")) and number(saved.get("y")):
        result["x"], result["y"] = int(saved["x"]), int(saved["y"])
    # v1.1.0 はミニ表示の大きさを別に保存していた
    scale = saved.get("scale", saved.get("mini_scale"))
    if number(scale):
        result["scale"] = float(scale)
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
        self._ol_hold = OL_HOLD_SEC if peak >= OL_THRESHOLD or top >= self.PIN else max(0.0, self._ol_hold - elapsed)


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
        gain = math.pi / 2 * 10 ** (-self.reference_db / 20)
        means = rect.reshape(n, step, 2).mean(axis=1) * gain
        peaks = rect.max(axis=0)
        self.left.advance(means[:, 0].tolist(), step / rate, float(peaks[0]))
        self.right.advance(means[:, 1].tolist(), step / rate, float(peaks[1]))

    def silence(self, seconds):
        targets = [0.0] * max(1, round(min(seconds, 2.0) * 1000))
        self.left.advance(targets, 0.001)
        self.right.advance(targets, 0.001)


# --- 文字盤の描画 ---
# 盤面は倍率ごとに1度だけ作り、以後は針の周辺だけを書き換えて直接転送する。

ANGLE_LEFT, ANGLE_RIGHT = 130, 50
ELLIPSE_Y = 0.80
DIAL_LEFT, DIAL_TOP, DIAL_RIGHT, DIAL_BOTTOM = 4, 14, METER_W - 4, METER_H - 14
PIVOT_X, PIVOT_Y = METER_W // 2, METER_H - 18
RADIUS = min(METER_W * 0.52, METER_H * 0.78)
NEEDLE_LEN = RADIUS + 50
LAMP_X, LAMP_Y = DIAL_RIGHT - 18, DIAL_TOP + 17
LAMP_HALF = 27     # ランプ画像の中心から端まで（にじむ光を含む）
LAMP_LENS_R = 6.6
LAMP_RING_R = 9.2
PLATE_Y = DIAL_BOTTOM - 40


def t_to_rad(t):
    return math.radians(ANGLE_LEFT - (ANGLE_LEFT - ANGLE_RIGHT) * t)


def dial_xy(r, rad):
    return PIVOT_X + r * math.cos(rad), PIVOT_Y - r * math.sin(rad) * ELLIPSE_Y


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG),
                ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD)]

    @classmethod
    def top_down(cls, width, height):
        return cls(ctypes.sizeof(cls), width, -height, 1, 32)


def _api(function, restype, *argtypes):
    function.restype, function.argtypes = restype, argtypes
    return function


_gdi32 = ctypes.WinDLL("gdi32")
_GetDC = _api(_user32.GetDC, wintypes.HDC, wintypes.HWND)
_ReleaseDC = _api(_user32.ReleaseDC, ctypes.c_int, wintypes.HWND, wintypes.HDC)
_IsIconic = _api(_user32.IsIconic, wintypes.BOOL, wintypes.HWND)
_CreateCompatibleDC = _api(_gdi32.CreateCompatibleDC, wintypes.HDC, wintypes.HDC)
_DeleteDC = _api(_gdi32.DeleteDC, wintypes.BOOL, wintypes.HDC)
_SelectObject = _api(_gdi32.SelectObject, wintypes.HGDIOBJ, wintypes.HDC, wintypes.HGDIOBJ)
_DeleteObject = _api(_gdi32.DeleteObject, wintypes.BOOL, wintypes.HGDIOBJ)
_CreateFont = _api(_gdi32.CreateFontW, wintypes.HFONT, *[ctypes.c_int] * 5, *[wintypes.DWORD] * 8, wintypes.LPCWSTR)
_CreateDIBSection = _api(_gdi32.CreateDIBSection, wintypes.HBITMAP, wintypes.HDC, ctypes.POINTER(_BITMAPINFOHEADER),
                         wintypes.UINT, ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD)
_GetTextExtent = _api(_gdi32.GetTextExtentPoint32W, wintypes.BOOL, wintypes.HDC, wintypes.LPCWSTR, ctypes.c_int,
                      ctypes.POINTER(wintypes.SIZE))
_SetTextColor = _api(_gdi32.SetTextColor, wintypes.COLORREF, wintypes.HDC, wintypes.COLORREF)
_SetBkMode = _api(_gdi32.SetBkMode, ctypes.c_int, wintypes.HDC, ctypes.c_int)
_TextOut = _api(_gdi32.TextOutW, wintypes.BOOL, wintypes.HDC, ctypes.c_int, ctypes.c_int, wintypes.LPCWSTR, ctypes.c_int)
_GdiFlush = _api(_gdi32.GdiFlush, wintypes.BOOL)
_SetStretchMode = _api(_gdi32.SetStretchBltMode, ctypes.c_int, wintypes.HDC, ctypes.c_int)
_StretchDIBits = _api(_gdi32.StretchDIBits, ctypes.c_int, wintypes.HDC, *[ctypes.c_int] * 8, ctypes.c_void_p,
                      ctypes.POINTER(_BITMAPINFOHEADER), wintypes.UINT, wintypes.DWORD)
_SRCCOPY = 0x00CC0020
_TEXT_PAD = 3


@lru_cache(maxsize=256)
def _text_mask(text, family, pixels, bold=False, italic=False):
    """文字の濃度 (0〜1)。4倍で描いて縮小し、輪郭をなめらかにする。周囲に余白が付く。"""
    ss = 4
    dc = _CreateCompatibleDC(None)
    font = _CreateFont(-pixels * ss, 0, 0, 0, 700 if bold else 400, int(italic), 0, 0, 1, 0, 0, 4, 0, family)
    old_font = _SelectObject(dc, font)
    size = wintypes.SIZE()
    _GetTextExtent(dc, text, len(text), ctypes.byref(size))
    w = (size.cx + ss - 1) // ss + _TEXT_PAD * 2
    h = (size.cy + ss - 1) // ss + _TEXT_PAD * 2
    bits = ctypes.c_void_p()
    bitmap = _CreateDIBSection(dc, ctypes.byref(_BITMAPINFOHEADER.top_down(w * ss, h * ss)), 0, ctypes.byref(bits), None, 0)
    old_bitmap = _SelectObject(dc, bitmap)
    _SetTextColor(dc, 0xFFFFFF)
    _SetBkMode(dc, 1)
    _TextOut(dc, _TEXT_PAD * ss, _TEXT_PAD * ss, text, len(text))
    _GdiFlush()
    raw = np.frombuffer(ctypes.string_at(bits, w * h * ss * ss * 4), np.uint8).reshape(h, ss, w, ss, 4)
    mask = raw[..., 0].astype(np.float32).mean(axis=(1, 3)) / 255
    _SelectObject(dc, old_bitmap)
    _SelectObject(dc, old_font)
    _DeleteObject(bitmap)
    _DeleteObject(font)
    _DeleteDC(dc)
    return mask


def _blend(image, alpha, color, x=0, y=0):
    """image の (x, y) に alpha の濃さで color を重ねる。はみ出しは切り捨てる。"""
    h, w = alpha.shape
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(image.shape[1], x + w), min(image.shape[0], y + h)
    if x0 >= x1 or y0 >= y1:
        return
    a = alpha[y0 - y:y1 - y, x0 - x:x1 - x, None]
    color = np.asarray(color, dtype=np.float32)
    if color.ndim == 3:
        color = color[y0 - y:y1 - y, x0 - x:x1 - x]
    target = image[y0:y1, x0:x1]
    target += (color - target) * a


def _put_text(image, scale, x, y, text, color, points, family=FONT_UI, bold=False, italic=False,
              anchor="center", alpha=1.0, minimum=9):
    mask = _text_mask(text, family, -_px(points, scale, minimum), bold, italic)
    h, w = mask.shape
    left = {"center": x * scale - w / 2, "w": x * scale - _TEXT_PAD, "e": x * scale - w + _TEXT_PAD}[anchor]
    _blend(image, mask * alpha, color, round(left), round(y * scale - h / 2))


def _lamp_image(scale, lit):
    """OLランプ：金属リング、ガラスのレンズ、映り込み、点灯時のにじむ光。(色, 濃度) を返す。光源は左上。"""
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
    return np.clip(color, 0, 255).astype(np.float32), alpha.astype(np.float32)


class DialFace:
    """ある倍率での文字盤。針より下の層と、針の上に重なるガラス・軸カバーを持つ。"""

    def __init__(self, scale):
        self.scale = scale
        self.width, self.height = round(METER_W * scale), round(METER_H * scale)
        self.x = ((np.arange(self.width, dtype=np.float32) + 0.5) / scale)[None, :]
        self.y = ((np.arange(self.height, dtype=np.float32) + 0.5) / scale)[:, None]
        self.lower = np.zeros((self.height, self.width, 3), np.float32)
        self._draw_frame()
        self._draw_paper()
        self._draw_scale()
        self._draw_plate()
        self._build_upper()
        self.lamps = {lit: _lamp_image(scale, lit) for lit in (False, True)}

    def _slice(self, x0, y0, x1, y1):
        s = self.scale
        return slice(round(y0 * s), round(y1 * s)), slice(round(x0 * s), round(x1 * s))

    def _rect(self, x0, y0, x1, y1, color):
        self.lower[self._slice(x0, y0, x1, y1)] = color

    def _line(self, x1, y1, x2, y2, width, color, alpha=1.0):
        """線分からの距離で濃度を決める（斜めの線もなめらかになる）。"""
        s = self.scale
        half = max(width * s, 1.0) / 2
        pad = half + 1
        left, right = int(min(x1, x2) * s - pad), int(max(x1, x2) * s + pad) + 1
        top, bottom = int(min(y1, y2) * s - pad), int(max(y1, y2) * s + pad) + 1
        px = np.arange(left, right)[None, :] + 0.5 - x1 * s
        py = np.arange(top, bottom)[:, None] + 0.5 - y1 * s
        dx, dy = (x2 - x1) * s, (y2 - y1) * s
        along = np.clip((px * dx + py * dy) / (dx * dx + dy * dy), 0, 1)
        distance = np.hypot(px - along * dx, py - along * dy)
        _blend(self.lower, np.clip(half + 0.5 - distance, 0, 1) * alpha, color, left, top)

    def _arc(self, r, start_deg, end_deg, width, color):
        dx, dy = self.x - PIVOT_X, (PIVOT_Y - self.y) / ELLIPSE_Y
        rho = np.maximum(np.hypot(dx, dy), 1e-3)
        slope = np.hypot(dx / rho, dy / rho / ELLIPSE_Y)
        distance = np.abs(rho - r) / slope
        angle = np.degrees(np.arctan2(dy, dx))
        half = max(width * self.scale, 1.0) / 2
        inside = (angle >= start_deg) & (angle <= end_deg)
        _blend(self.lower, np.clip(half + 0.5 - distance * self.scale, 0, 1) * inside, color)

    def _draw_frame(self):
        w, h = METER_W, METER_H
        self._rect(0, 0, w, h, (4, 4, 4))
        self._rect(2, 2, w - 2, h - 2, (24, 24, 24))
        self._rect(5, 5, w - 5, h - 5, (12, 12, 12))
        self._line(5, 5, w - 5, 5, 2, (30, 30, 30))
        self._line(5, h - 5, w - 5, h - 5, 1, (64, 64, 64))

    def _draw_paper(self):
        """裏から電球で照らされた紙。明るさと色温度が周辺へ落ち、わずかな繊維とむらがある。"""
        area = self._slice(DIAL_LEFT, DIAL_TOP, DIAL_RIGHT, DIAL_BOTTOM)
        x = (self.x[:, area[1]] - DIAL_LEFT) / (DIAL_RIGHT - DIAL_LEFT) * 2 - 1
        y = (self.y[area[0]] - DIAL_TOP) / (DIAL_BOTTOM - DIAL_TOP)
        distance = np.sqrt((x / 1.15) ** 2 + ((y - 0.62) / 0.80) ** 2)
        light = 1 / (1 + (distance / 0.95) ** 2.6)
        stops = [0.25, 0.45, 0.70, 1.0]
        channels = ([196, 226, 246, 255], [150, 188, 221, 243], [92, 130, 174, 212])
        paper = np.stack([np.interp(light, stops, c) for c in channels], axis=2)

        h, w = light.shape
        rng = np.random.default_rng(702)
        grain = rng.normal(0, 1, (h + 2, w + 6))
        # 横方向に少し長くならして、紙の繊維らしくする
        fiber = sum(np.roll(grain, i, axis=1) for i in range(5))[1:-1, 3:-3] / math.sqrt(5)
        speck = (grain[:-2] + grain[1:-1] + grain[2:])[:, 3:-3] / math.sqrt(3)
        cells = rng.normal(0, 1, (h // 14 + 3, w // 14 + 3))
        rows = np.stack([np.interp(np.arange(w) / 14, np.arange(cells.shape[1]), row) for row in cells])
        at = np.arange(h) / 14
        low = at.astype(int)
        blotch = rows[low] + (rows[low + 1] - rows[low]) * (at - low)[:, None]
        texture = 1 + 0.0085 * fiber + 0.006 * speck + 0.007 * blotch

        # 奥まった盤面に落ちる枠の影（光源は左上）と、縁の暗がり
        dx, dy = self.x[:, area[1]], self.y[area[0]]
        shadow = 0.50 * np.exp(-(dy - DIAL_TOP) / 5.0) + 0.30 * np.exp(-(dx - DIAL_LEFT) / 4.5)
        shadow = shadow + 0.16 * np.exp(-(DIAL_RIGHT - dx) / 5) + 0.14 * np.exp(-(DIAL_BOTTOM - dy) / 5)
        self.lower[area] = np.clip(paper * (texture * (1 - np.minimum(shadow, 0.7)))[..., None], 0, 255)

    def _tick(self, db, inner, outer, width, color):
        rad = t_to_rad(db_to_t(db))
        self._line(*dial_xy(RADIUS + inner, rad), *dial_xy(RADIUS + outer, rad), width, color, 0.95)
        return rad

    def _draw_scale(self):
        ink, gray, red = (28, 26, 24), (74, 60, 44), (172, 38, 34)
        zero = math.degrees(t_to_rad(db_to_t(0)))
        self._arc(RADIUS, zero, ANGLE_LEFT, 2, ink)
        self._arc(RADIUS, ANGLE_RIGHT, zero, 4, red)
        for db in (-15, -8, -6, -4, -2.5, -1.5, -0.5):
            self._tick(db, 1, 31, 1, gray)
        nudge = {-20: -6, 0: 4}
        for db in (-20, -10, -7, -5, -3, -2, -1, 0):
            rad = self._tick(db, 1, 48, 2, ink)
            if db not in (-2, -1):
                x, y = dial_xy(RADIUS + 48, rad)
                _put_text(self.lower, self.scale, x + nudge.get(db, 0), y - 16, str(db), ink, 8)
        for db in (1, 2, 3):
            rad = self._tick(db, 1, 46, 2, red)
            if db != 2:
                x, y = dial_xy(RADIUS + 62, rad)
                dx, dy = (-3, -3) if db == 1 else (5, -4)
                _put_text(self.lower, self.scale, x + dx, y + dy, f"+{db}", red, 8)

    def _draw_plate(self):
        def put(x, y, text, points=6, color=(74, 60, 44), **style):
            _put_text(self.lower, self.scale, x, y, text, color, points, **style)

        put(PIVOT_X, PIVOT_Y - 125, "VU", 14, (16, 14, 12), bold=True)
        put(LAMP_X - 14, LAMP_Y, "OL", 7, anchor="e")
        put(PIVOT_X, DIAL_BOTTOM - 60, "Crimson Turner", 11, (92, 74, 52), family="Times New Roman", italic=True)
        if self.scale < DETAIL_MIN_SCALE:
            return
        left, right = DIAL_LEFT + 10, DIAL_RIGHT - 90
        for x, row, text in ((left, 0, "MODEL"), (left + 42, 0, "VU-110"), (left, 1, "RECTIFIER"), (left + 62, 1, "TWO EARS"),
                             (left, 2, "HANDLE WITH GROOVE"), (right, 0, "SER."), (right + 36, 0, "28C0739"),
                             (right, 1, "0VU = 1.228V"), (right, 2, "Z=7500 OHM")):
            put(x, PLATE_Y + row * 11, text, anchor="w", minimum=6)

    def _build_upper(self):
        """針の上に重なる層。最終色 = 下の色 × keep + add。"""
        shape = (self.height, self.width)
        color = np.zeros(shape + (3,), np.float32)
        alpha = np.zeros(shape, np.float32)
        x, y = self.x, self.y

        # 針の軸カバー：黒い樹脂のドームと、すり割りネジ
        dx, dy = (x - PIVOT_X) / 25, (y - DIAL_BOTTOM - 1) / 21
        rho = np.hypot(dx, dy)
        in_dial = (y < DIAL_BOTTOM) & (y > DIAL_TOP) & (x > DIAL_LEFT) & (x < DIAL_RIGHT)
        _blend(self.lower, 0.45 * np.exp(-(np.maximum(np.hypot(dx - 0.10, dy - 0.10) - 1, 0) / 0.16) ** 2) * in_dial, (40, 26, 12))
        cap = np.clip((1 - rho) * 22 * self.scale + 0.5, 0, 1) * in_dial
        dome = np.sqrt(np.clip(1 - rho ** 2, 0, 1))
        shine = np.exp(-(((dx + 0.30) / 0.34) ** 2 + ((dy + 0.62) / 0.15) ** 2))
        tone = 16 + 26 * dome * np.clip(0.5 - 0.5 * (dx + dy), 0, 1) + 105 * shine
        _blend(color, np.ones(shape, np.float32), tone[..., None] * np.array([1.0, 0.97, 0.92]))
        alpha[:] = cap
        screw = np.hypot(x - PIVOT_X, y - (DIAL_BOTTOM - 8)) - 4.2
        metal = 118 - 9 * ((x - PIVOT_X) + (y - DIAL_BOTTOM + 8))
        slot = np.abs((x - PIVOT_X) * 0.5 + (y - DIAL_BOTTOM + 8) * 0.866) < 0.8
        metal = np.where(slot, 22, metal)
        _blend(color, np.clip(0.5 - (screw - 0.9) * self.scale, 0, 1), (6, 6, 6))
        _blend(color, np.clip(0.5 - screw * self.scale, 0, 1), metal[..., None] * np.array([1.0, 0.96, 0.88]))

        # 前面ガラスの映り込み：斜めの柔らかい帯
        u = (x - DIAL_LEFT) / (DIAL_RIGHT - DIAL_LEFT) + 0.42 * (y - DIAL_TOP) / (DIAL_BOTTOM - DIAL_TOP)

        def band(start, end, soft=0.012):
            return 1 / (1 + np.exp(np.clip(-(u - start) / soft, -50, 50))) / (1 + np.exp(np.clip((u - end) / soft, -50, 50)))

        fade = np.clip(1.05 - (y - DIAL_TOP) / (DIAL_BOTTOM - DIAL_TOP), 0, 1)
        glass = (0.17 * band(0.16, 0.40) + 0.11 * band(0.44, 0.49)) * fade * in_dial
        self.keep = ((1 - alpha) * (1 - glass))[..., None].astype(np.float32)
        self.add = (color * (alpha * (1 - glass))[..., None] + np.array([255, 253, 248]) * glass[..., None]).astype(np.float32)


class DialView:
    """1つのメーターの表示。変わった部分だけを計算してウィンドウへ転送する。"""

    def __init__(self, parent):
        # 背景を空にして Tk に塗らせない。塗らせると、直接転送した盤面が後から消される
        self.widget = tk.Frame(parent, bg="", bd=0, highlightthickness=0)
        self.widget.bind("<Expose>", lambda e: self.repaint())
        self.widget.bind("<Map>", lambda e: self.widget.after_idle(self.repaint))
        self.face = None

    def set_face(self, face):
        self.face = face
        self._scene = face.lower.copy()   # 針より下の現在の状態
        self._frame = np.empty((face.height, face.width, 4), np.uint8)  # BGRX
        self._still = self._finish(self._scene, face.keep, face.add)    # 針のない完成図
        self._frame[..., :3] = self._still
        self._shown = {}
        self._needle = None

    @staticmethod
    def _finish(rgb, keep, add):
        return np.clip(rgb * keep + add + 0.5, 0, 255).astype(np.uint8)[..., ::-1]

    def repaint(self):
        """全体を転送する。大きさの変更中は、作り直すまで引き伸ばして見せる。"""
        if self.face is not None:
            self._blit(0, 0, self.face.width, self.face.height, stretch=True)

    def _blit(self, x0, y0, x1, y1, stretch=False):
        hwnd = self.widget.winfo_id()
        dc = _GetDC(hwnd)
        rows = y1 - y0
        target = (x0, y0, x1 - x0, rows)
        if stretch:
            target = (0, 0, self.widget.winfo_width(), self.widget.winfo_height())
            _SetStretchMode(dc, 4 if target[2:] != (x1, y1) else 3)
        _StretchDIBits(dc, *target, x0, 0, x1 - x0, rows, self._frame.ctypes.data + y0 * self._frame.strides[0],
                       ctypes.byref(_BITMAPINFOHEADER.top_down(self.face.width, rows)), 0, _SRCCOPY)
        _ReleaseDC(hwnd, dc)

    def _redraw_region(self, area, paint):
        """針より下の一部を描き直し、転送が必要な範囲を返す。"""
        self._scene[area] = self.face.lower[area]
        paint()
        self._still[area] = self._finish(self._scene[area], self.face.keep[area], self.face.add[area])
        self._frame[area + (slice(0, 3),)] = self._still[area]
        return area[1].start, area[0].start, area[1].stop, area[0].stop

    def update(self, meter, whisper):
        face, shown, scale = self.face, self._shown, self.face.scale
        dirty = []

        if shown.get("lamp") != meter.overload:
            lit = shown["lamp"] = meter.overload
            color, alpha = face.lamps[lit]
            x, y = round((LAMP_X - LAMP_HALF) * scale), round((LAMP_Y - LAMP_HALF) * scale)
            area = (slice(max(0, y), y + alpha.shape[0]), slice(x, min(face.width, x + alpha.shape[1])))
            dirty.append(self._redraw_region(area, lambda: _blend(self._scene, alpha, color, x, y)))

        text, opacity = whisper
        step = round(opacity * 16)
        if shown.get("whisper", ("", 0)) != (text, step):
            shown["whisper"] = (text, step)
            area = face._slice(PIVOT_X - 80, PIVOT_Y - 105, PIVOT_X + 80, PIVOT_Y - 79)
            dirty.append(self._redraw_region(area, lambda: step and _put_text(
                self._scene, scale, PIVOT_X, PIVOT_Y - 92, text, (104, 76, 46), 11,
                family="Times New Roman", italic=True, alpha=step / 16)))

        t = min(PIN_T, meter.level / 10 ** (SCALE_MAX_DB / 20))
        moved = abs(t - shown.get("t", -1)) * math.radians(ANGLE_LEFT - ANGLE_RIGHT) * NEEDLE_LEN * scale
        if dirty or moved >= NEEDLE_MIN_PX:
            shown["t"] = t
            dirty.append(self._move_needle(t))
        for box in dirty:
            self._blit(*box)

    def _move_needle(self, t):
        """前の針を消して新しい針と影を描く。針に沿った細い帯だけを計算する。"""
        face, s = self.face, self.face.scale
        old = self._needle
        if old is not None:
            self._frame[old[0], old[1], :3] = self._still[old[0], old[1]]

        tip_x, tip_y = (c * s for c in dial_xy(NEEDLE_LEN, t_to_rad(t)))
        base_x, base_y = PIVOT_X * s, PIVOT_Y * s
        length = math.hypot(tip_x - base_x, tip_y - base_y)
        ux, uy = (tip_x - base_x) / length, (tip_y - base_y) / length
        ys = np.arange(int(tip_y) - 2, int(base_y))
        center = base_x + (ys + 0.5 - base_y) * (ux / uy)
        cols = np.floor(center).astype(np.intp)[:, None] + np.arange(-math.ceil(5 * s + 2), math.ceil(13 * s + 3))
        rows = ys[:, None]
        px = (cols + 0.5 - base_x).astype(np.float32)
        py = (rows + 0.5 - base_y).astype(np.float32)
        along = px * ux + py * uy
        across = py * ux - px * uy    # 右側が正

        # 先細りの金属棒。左上からの光で円柱のように陰影を付ける
        half = np.maximum((2.4 - 1.85 * np.clip(along / length, 0, 1)) * s, 0.6)
        cover = np.clip(half + 0.5 - np.abs(across), 0, 1) * np.clip(length + 0.5 - along, 0, 1)
        q = np.clip(across / half, -1, 1)
        shine = 0.62 * np.exp(-((q + 0.35) / 0.30) ** 2)
        metal = np.array([148, 40, 26], np.float32) * (0.92 - 0.50 * q)[..., None]
        metal = metal + (np.array([255, 222, 200], np.float32) - metal) * shine[..., None]

        # 盤面に落ちる柔らかい影
        sx, sy = 3.4 * s, 4.2 * s
        soft = 1.5 * s + 0.4
        off = np.maximum(np.abs(across - (sy * ux - sx * uy)) - half * 0.5, 0)
        shadow = 0.36 * np.exp(-(off / soft) ** 2) * np.clip((length - along + sx * ux + sy * uy) / soft + 0.5, 0, 1)

        color = self._scene[rows, cols] * (1 - shadow)[..., None]
        color += (metal - color) * cover[..., None]
        self._frame[rows, cols, :3] = self._finish(color, face.keep[rows, cols], face.add[rows, cols])

        box = (int(cols.min()), int(ys[0]), int(cols.max()) + 1, int(ys[-1]) + 1)
        self._needle = (rows, cols, box)
        if old is not None:
            o = old[2]
            box = (min(box[0], o[0]), min(box[1], o[1]), max(box[2], o[2]), max(box[3], o[3]))
        return box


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
        self._whispers = (DialWhisper(), DialWhisper())
        self._blocks = deque(maxlen=512)  # 音声スレッド → UI の受け渡し
        self._watcher = DefaultOutputWatcher()
        self._output_id = None
        self._last_data = self._last_tick = time.perf_counter()
        self._next_check = 0.0
        self._error = None
        self._status_source = None
        self._layout_scale = None
        self._face = None
        self._face_job = None
        self._hwnd = None
        self._save_job = None
        self._drag_start = (0, 0)
        self._resize = None

        self._build_ui()
        self._restore_window()
        self._setup_audio()

    def _build_ui(self):
        self.frame = tk.Frame(self.root, bg=CHASSIS, padx=BEZEL, pady=BEZEL)
        self.frame.pack(fill=tk.BOTH, expand=True)

        for event, handler in (("<Motion>", self._on_edge_hover), ("<Button-1>", self._start_resize),
                               ("<B1-Motion>", self._on_resize)):
            self.frame.bind(event, handler)

        def _bind_drag(w):
            w.bind("<Button-1>", self._start_drag)
            w.bind("<B1-Motion>", self._on_drag)
        self._build_menu()

        unit_frame = tk.Frame(self.frame, bg=CHASSIS_LO, padx=2, pady=2)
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
        self._views = (DialView(self.vu_canvas), DialView(self.vu_canvas))
        for view in self._views:
            _bind_drag(view.widget)
        self.vu_canvas.bind("<Configure>", lambda e: self._layout_vu_meters())

        # ルートへのバインドは、中のすべての部品にも効く
        self.root.bind("<Button-3>", self._show_menu)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _build_menu(self):
        """右クリックメニュー。電源以外の操作はすべてここにまとめる。"""
        self._reference_var = tk.StringVar(value=self.settings["reference"])
        self._topmost_var = tk.BooleanVar(value=self.settings["topmost"])

        menu = self.menu = tk.Menu(self.root, tearoff=False)
        reference = tk.Menu(menu, tearoff=False)
        hints = {"-30 dBFS": "（小さい音向け）", DEFAULT_REFERENCE: "（標準）", "-10 dBFS": "（大きい音向け）"}
        for name, _ in REFERENCE_PRESETS:
            reference.add_radiobutton(label=name + hints.get(name, ""), value=name, variable=self._reference_var, command=self._on_reference_change)
        menu.add_cascade(label="0VU の基準", menu=reference)
        menu.add_checkbutton(label="常に手前に表示", variable=self._topmost_var, command=self._on_topmost_change)
        menu.add_separator()
        menu.add_command(label="音声デバイスに再接続", command=self._reload_audio_device)
        menu.add_separator()
        menu.add_command(label="終了", command=self._on_close)

    def _show_menu(self, event):
        try:
            self.menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.menu.grab_release()

    # --- ウィンドウの位置と大きさ ---

    def _set_scale(self, scale):
        self._scale = max(SCALE_RANGE[0], min(SCALE_RANGE[1], scale))

    def _window_size(self):
        return tuple(round(v * self._scale) for v in WINDOW_SIZE)

    def _restore_window(self):
        left, _, right, _ = nearest_work_area(0, 0, 1, 1)
        # 初回は画面の拡大率に合わせる
        dpi_scale = min(self.root.winfo_fpixels("1i") / 96, 0.6 * (right - left) / WINDOW_SIZE[0])
        self._set_scale(self.settings["scale"] or dpi_scale * DEFAULT_SCALE)
        self._x, self._y = self.settings["x"], self.settings["y"]
        if self._x is None:
            left, top, right, bottom = nearest_work_area(0, 0, 1, 1)
            self._fit_to_screen(0, 0)
            w, h = self._window_size()
            self._x, self._y = left + (right - left - w) // 2, top + (bottom - top - h) // 2
        self._keep_reachable()
        self._apply_geometry()
        self.root.attributes("-topmost", self.settings["topmost"])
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
        hwnd = self._hwnd = _user32.GetAncestor(self.root.winfo_id(), 2)
        ex_style = _get_window_long(hwnd, -20)
        _set_window_long(hwnd, -20, (ex_style & ~0x80) | 0x40000)  # TOOLWINDOW を外し APPWINDOW
        # タスクバーのクリックで最小化、右クリックで閉じられるようにする
        _set_window_long(hwnd, -16, _get_window_long(hwnd, -16) | 0x20000 | 0x80000)

    def _apply_geometry(self):
        w, h = self._window_size()
        self.root.geometry(f"{w}x{h}+{self._x}+{self._y}")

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
        on_side = x < BEZEL or x >= w - BEZEL
        on_cap = y < BEZEL or y >= h - BEZEL
        near_x = RESIZE_CORNER if on_cap else BEZEL
        near_y = RESIZE_CORNER if on_side else BEZEL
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
        base_w, base_h = WINDOW_SIZE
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
        self.settings.update(x=self._x, y=self._y, scale=self._scale)
        save_settings(self.settings)

    def _on_reference_change(self):
        name = self.settings["reference"] = self._reference_var.get()
        self.meter.reference_db = dict(REFERENCE_PRESETS)[name]
        self._schedule_save()

    def _on_topmost_change(self):
        on = self.settings["topmost"] = self._topmost_var.get()
        self.root.attributes("-topmost", on)
        self._schedule_save()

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

        self._layout_scale = scale
        self.vu_canvas.delete("lr_labels", "status")
        label_y = oy + (METER_H + 14) * scale
        label_font = (FONT_UI, _px(10, scale))
        for x, text in ((ox, "L"), (ox + step, "R")):
            self.vu_canvas.create_text(x + METER_W * scale / 2, label_y, text=text, fill=LABEL_FG, font=label_font, tags="lr_labels")
        self._draw_power_button(ox + 16 * scale, label_y, max(5.5, 7 * scale))
        self._status_font = tkfont.Font(self.root, family=FONT_UI, size=_px(8, scale))
        self.vu_canvas.create_text(cw // 2, label_y, text="", font=self._status_font, tags="status")
        self._status_source = None

        for view, x in zip(self._views, (ox, ox + round(step))):
            view.widget.place(x=x, y=oy, width=round(METER_W * scale), height=round(METER_H * scale))
        if self._face_job is not None:
            self.root.after_cancel(self._face_job)
            self._face_job = None
        if self._face is None:
            self._build_face()
        elif self._face.scale != scale:
            # 盤面の作成は重いので、大きさの変更が落ち着いてから行う
            self._face_job = self.root.after(120, self._build_face)

    def _draw_power_button(self, x, y, r):
        """本体左下の電源ボタン。"""
        canvas, line = self.vu_canvas, max(1.5, r * 0.24)
        canvas.delete("power")
        hit = r * 1.5
        canvas.create_rectangle(x - hit, y - hit, x + hit, y + hit, fill=CHASSIS, outline="", tags="power")
        canvas.create_arc(x - r, y - r, x + r, y + r, start=125, extent=290, style=tk.ARC,
                          outline=POWER_FG, width=line, tags=("power", "power_mark"))
        canvas.create_line(x, y - r * 1.15, x, y - r * 0.1, fill=POWER_FG, width=line, tags=("power", "power_mark"))

        def tint(color, cursor):
            for item in canvas.find_withtag("power_mark"):
                canvas.itemconfig(item, **{"outline" if canvas.type(item) == "arc" else "fill": color})
            canvas.configure(cursor=cursor)

        def release(event):
            # ボタンの外で離したときは終了しない
            if abs(event.x - x) <= hit and abs(event.y - y) <= hit:
                self._on_close()

        canvas.tag_bind("power", "<Enter>", lambda e: tint(POWER_HOVER, "hand2"))
        canvas.tag_bind("power", "<Leave>", lambda e: tint(POWER_FG, ""))
        canvas.tag_bind("power", "<ButtonRelease-1>", release)

    def _build_face(self):
        self._face_job = None
        self._face = DialFace(self._layout_scale)
        for view in self._views:
            view.set_face(self._face)
            view.repaint()
        self._draw_vu_meters()

    def _draw_vu_meters(self):
        if self._face is None or self._face_job is not None or (self._hwnd and _IsIconic(self._hwnd)):
            return
        now = time.perf_counter()
        for view, meter, whisper in zip(self._views, (self.meter.left, self.meter.right), self._whispers):
            view.update(meter, whisper.update(meter, now))

    def _update_loop(self):
        try:
            if time.perf_counter() >= self._next_check:
                self._check_device()
            self._process_audio()
            self._draw_vu_meters()
            if self._layout_scale is not None:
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