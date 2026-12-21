# PecoFence 音频总控本机桥接服务（127.0.0.1:18766）
# 零外部依赖精简版：
#   - 移除了 psutil 与 Pillow，仅用 Python 标准库 + Win32 ctypes/COM
#   - 提供 GET /icon.png?exe=...&pid=... 原生 PNG 图标流，供轻量层 pf.http.save 直接缓存
#   - 音频线程与 UIA 浏览器标签扫描线程完全隔离，滑块/静音操作毫秒级唤醒响应
#   - 仅监听本机回环地址 127.0.0.1

import base64
import ctypes
import ctypes.wintypes as wt
import gc
import json
import os
import re
import shutil
import socket
import sqlite3
import struct
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Dict, List, Optional, Tuple

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ENGINE_DIR = os.path.abspath(os.path.join(SCRIPT_DIR, "..", "..", "config", "scripts"))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)
if ENGINE_DIR not in sys.path:
    sys.path.append(ENGINE_DIR)

import audio_mixer as eng  # noqa: E402

HOST = "127.0.0.1"
PORT = 18766

# ---------------- 纯 Win32 进程路径查找（替代 psutil） ----------------

kernel32 = ctypes.windll.kernel32
TH32CS_SNAPPROCESS = 0x00000002
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD),
        ("cntUsage", wt.DWORD),
        ("th32ProcessID", wt.DWORD),
        ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
        ("th32ModuleID", wt.DWORD),
        ("cntThreads", wt.DWORD),
        ("th32ParentProcessID", wt.DWORD),
        ("pcPriClassBase", wt.LONG),
        ("dwFlags", wt.DWORD),
        ("szExeFile", wt.WCHAR * 260),
    ]


kernel32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
kernel32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
kernel32.Process32FirstW.argtypes = [ctypes.c_void_p, ctypes.POINTER(PROCESSENTRY32W)]
kernel32.Process32FirstW.restype = wt.BOOL
kernel32.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.POINTER(PROCESSENTRY32W)]
kernel32.Process32NextW.restype = wt.BOOL


def _find_exe_by_name(exe_key: str) -> Optional[str]:
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == INVALID_HANDLE_VALUE:
        return None
    try:
        pe = PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if not kernel32.Process32FirstW(snap, ctypes.byref(pe)):
            return None
        while True:
            if pe.szExeFile.lower() == exe_key:
                ep = eng._pid_exe_path(int(pe.th32ProcessID))
                if ep and os.path.isfile(ep):
                    return ep
            if not kernel32.Process32NextW(snap, ctypes.byref(pe)):
                break
        return None
    finally:
        kernel32.CloseHandle(snap)


# ---------------- 纯标准库 PNG 编码与高清图标提取（替代 Pillow） ----------------

shell32 = ctypes.windll.shell32
user32 = ctypes.windll.user32
gdi32 = ctypes.windll.gdi32

# 声明 64 位句柄签名，避免高位 GDI/USER 句柄触发 ctypes OverflowError
user32.GetIconInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
user32.GetIconInfo.restype = wt.BOOL
user32.DestroyIcon.argtypes = [ctypes.c_void_p]
user32.DestroyIcon.restype = wt.BOOL
user32.PrivateExtractIconsW.argtypes = [
    wt.LPCWSTR, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wt.UINT), wt.UINT, wt.UINT,
]
user32.PrivateExtractIconsW.restype = wt.UINT
gdi32.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
gdi32.CreateCompatibleDC.restype = ctypes.c_void_p
gdi32.DeleteDC.argtypes = [ctypes.c_void_p]
gdi32.DeleteDC.restype = wt.BOOL
gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
gdi32.DeleteObject.restype = wt.BOOL
gdi32.GetObjectW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
gdi32.GetObjectW.restype = ctypes.c_int
gdi32.GetDIBits.argtypes = [
    ctypes.c_void_p, ctypes.c_void_p, wt.UINT, wt.UINT,
    ctypes.c_void_p, ctypes.c_void_p, wt.UINT,
]
gdi32.GetDIBits.restype = ctypes.c_int
shell32.SHGetFileInfoW.argtypes = [wt.LPCWSTR, wt.DWORD, ctypes.c_void_p, wt.UINT, wt.UINT]
shell32.SHGetFileInfoW.restype = ctypes.c_size_t

SHGFI_ICON = 0x000000100
SHGFI_LARGEICON = 0x000000000
BI_RGB = 0
DIB_RGB_COLORS = 0


class SHFILEINFOW(ctypes.Structure):
    _fields_ = [
        ("hIcon", wt.HANDLE),
        ("iIcon", ctypes.c_int),
        ("dwAttributes", wt.DWORD),
        ("szDisplayName", wt.WCHAR * 260),
        ("szTypeName", wt.WCHAR * 80),
    ]


class ICONINFO(ctypes.Structure):
    _fields_ = [
        ("fIcon", wt.BOOL),
        ("xHotspot", wt.DWORD),
        ("yHotspot", wt.DWORD),
        ("hbmMask", wt.HBITMAP),
        ("hbmColor", wt.HBITMAP),
    ]


class BITMAP(ctypes.Structure):
    _fields_ = [
        ("bmType", wt.LONG),
        ("bmWidth", wt.LONG),
        ("bmHeight", wt.LONG),
        ("bmWidthBytes", wt.LONG),
        ("bmPlanes", wt.WORD),
        ("bmBitsPixel", wt.WORD),
        ("bmBits", ctypes.c_void_p),
    ]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wt.DWORD),
        ("biWidth", wt.LONG),
        ("biHeight", wt.LONG),
        ("biPlanes", wt.WORD),
        ("biBitCount", wt.WORD),
        ("biCompression", wt.DWORD),
        ("biSizeImage", wt.DWORD),
        ("biXPelsPerMeter", wt.LONG),
        ("biYPelsPerMeter", wt.LONG),
        ("biClrUsed", wt.DWORD),
        ("biClrImportant", wt.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wt.DWORD * 3)]


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    return struct.pack("!I", len(data)) + tag + data + struct.pack("!I", zlib.crc32(tag + data) & 0xFFFFFFFF)


def _bgra_to_png_bytes(bgra: bytearray, w: int, h: int) -> bytes:
    stride = w * 4
    raw = bytearray((stride + 1) * h)
    for y in range(h):
        src_off = y * stride
        dst_off = y * (stride + 1)
        raw[dst_off] = 0  # filter type 0
        row = bgra[src_off : src_off + stride]
        # BGRA -> RGBA
        dst = dst_off + 1
        raw[dst : dst + stride : 4] = row[2::4]
        raw[dst + 1 : dst + stride : 4] = row[1::4]
        raw[dst + 2 : dst + stride : 4] = row[0::4]
        raw[dst + 3 : dst + stride : 4] = row[3::4]
    ihdr = struct.pack("!IIBBBBB", w, h, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(raw), level=6)
    return b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", idat) + _png_chunk(b"IEND", b"")


def _read_bitmap_bgra(hdc, hbmp, w: int, h: int) -> bytes:
    bmi = BITMAPINFO()
    bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bmi.bmiHeader.biWidth = w
    bmi.bmiHeader.biHeight = -h  # top-down
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 32
    bmi.bmiHeader.biCompression = BI_RGB
    buf = ctypes.create_string_buffer(w * h * 4)
    got = gdi32.GetDIBits(hdc, hbmp, 0, h, buf, ctypes.byref(bmi), DIB_RGB_COLORS)
    return buf.raw if got else b""


def _hicon_to_png_bytes(hicon: int) -> Optional[bytes]:
    if not hicon:
        return None
    ii = ICONINFO()
    if not user32.GetIconInfo(hicon, ctypes.byref(ii)):
        return None
    hdc = gdi32.CreateCompatibleDC(None)
    try:
        hbmp = ii.hbmColor or ii.hbmMask
        if not hbmp:
            return None
        bm = BITMAP()
        if not gdi32.GetObjectW(hbmp, ctypes.sizeof(BITMAP), ctypes.byref(bm)):
            return None
        w = int(bm.bmWidth)
        h = int(bm.bmHeight)
        if not ii.hbmColor:
            h = h // 2
        if w <= 0 or h <= 0 or w > 256 or h > 256:
            return None

        color_raw = _read_bitmap_bgra(hdc, hbmp, w, h)
        if not color_raw:
            return None
        arr = bytearray(color_raw)
        has_alpha = any(arr[i] != 0 for i in range(3, len(arr), 4))
        if not has_alpha and ii.hbmMask:
            mask_raw = _read_bitmap_bgra(hdc, ii.hbmMask, w, h)
            if len(mask_raw) == len(arr):
                for i in range(0, len(arr), 4):
                    arr[i + 3] = 0 if mask_raw[i] > 128 else 255
            else:
                for i in range(3, len(arr), 4):
                    arr[i] = 255
        elif not has_alpha:
            for i in range(3, len(arr), 4):
                arr[i] = 255
        return _bgra_to_png_bytes(arr, w, h)
    finally:
        if ii.hbmColor:
            gdi32.DeleteObject(ii.hbmColor)
        if ii.hbmMask:
            gdi32.DeleteObject(ii.hbmMask)
        if hdc:
            gdi32.DeleteDC(hdc)


def _hicon_to_bgra(hicon: int) -> Tuple[Optional[bytearray], int, int]:
    if not hicon:
        return None, 0, 0
    ii = ICONINFO()
    if not user32.GetIconInfo(hicon, ctypes.byref(ii)):
        return None, 0, 0
    hdc = gdi32.CreateCompatibleDC(None)
    try:
        hbmp = ii.hbmColor or ii.hbmMask
        if not hbmp:
            return None, 0, 0
        bm = BITMAP()
        if not gdi32.GetObjectW(hbmp, ctypes.sizeof(BITMAP), ctypes.byref(bm)):
            return None, 0, 0
        w = int(bm.bmWidth)
        h = int(bm.bmHeight)
        if not ii.hbmColor:
            h = h // 2
        if w <= 0 or h <= 0 or w > 256 or h > 256:
            return None, 0, 0
        color_raw = _read_bitmap_bgra(hdc, hbmp, w, h)
        if not color_raw:
            return None, 0, 0
        arr = bytearray(color_raw)
        has_alpha = any(arr[i] != 0 for i in range(3, len(arr), 4))
        if not has_alpha and ii.hbmMask:
            mask_raw = _read_bitmap_bgra(hdc, ii.hbmMask, w, h)
            if len(mask_raw) == len(arr):
                for i in range(0, len(arr), 4):
                    arr[i + 3] = 0 if mask_raw[i] > 128 else 255
            else:
                for i in range(3, len(arr), 4):
                    arr[i] = 255
        elif not has_alpha:
            for i in range(3, len(arr), 4):
                arr[i] = 255
        return arr, w, h
    finally:
        if ii.hbmColor:
            gdi32.DeleteObject(ii.hbmColor)
        if ii.hbmMask:
            gdi32.DeleteObject(ii.hbmMask)
        if hdc:
            gdi32.DeleteDC(hdc)


def _blend_px(buf: bytearray, cw: int, ch: int, x: int, y: int, b: int, g: int, r: int, a: int):
    if x < 0 or y < 0 or x >= cw or y >= ch or a <= 0:
        return
    idx = (y * cw + x) * 4
    sa = a / 255.0
    da = buf[idx + 3] / 255.0
    oa = sa + da * (1.0 - sa)
    if oa <= 0.0:
        return
    buf[idx] = int((b * sa + buf[idx] * da * (1.0 - sa)) / oa)
    buf[idx + 1] = int((g * sa + buf[idx + 1] * da * (1.0 - sa)) / oa)
    buf[idx + 2] = int((r * sa + buf[idx + 2] * da * (1.0 - sa)) / oa)
    buf[idx + 3] = int(oa * 255.0)


def _fill_rrect_bgra(buf: bytearray, cw: int, ch: int, x0: int, y0: int, w: int, h: int, rad: float, color: Tuple[int, int, int, int]):
    b, g, r, a = color
    x1, y1 = x0 + w, y0 + h
    rad = max(0.0, min(rad, w / 2.0, h / 2.0))
    for y in range(max(0, y0), min(ch, y1)):
        for x in range(max(0, x0), min(cw, x1)):
            # 距圆角矩形内部距离，带 1px 抗锯齿
            cx = min(max(x + 0.5, x0 + rad), x1 - rad)
            cy = min(max(y + 0.5, y0 + rad), y1 - rad)
            dx = (x + 0.5) - cx
            dy = (y + 0.5) - cy
            dist = (dx * dx + dy * dy) ** 0.5 - rad
            if dist <= -0.5:
                cov = 1.0
            elif dist >= 0.5:
                cov = 0.0
            else:
                cov = 0.5 - dist
            if cov > 0.0:
                _blend_px(buf, cw, ch, x, y, b, g, r, int(a * cov))


def _compose_badged_icon_png(src_bgra: bytearray, sw: int, sh: int, playing: bool, frame: int = 0) -> bytes:
    # 64x64 2x HiDPI 画布：真实图标 + 右下角清晰音频波形角标（零 Pillow 依赖）
    cw, ch = 64, 64
    out = bytearray(cw * ch * 4)
    # 将源图标双线性缩放到 54x54，放在 (2, 2)
    tw, th = 54, 54
    ox, oy = 2, 2
    for dy in range(th):
        sy = (dy + 0.5) * sh / th - 0.5
        y0 = max(0, min(sh - 1, int(sy)))
        y1 = min(sh - 1, y0 + 1)
        fy = max(0.0, min(1.0, sy - y0))
        for dx in range(tw):
            sx = (dx + 0.5) * sw / tw - 0.5
            x0 = max(0, min(sw - 1, int(sx)))
            x1 = min(sw - 1, x0 + 1)
            fx = max(0.0, min(1.0, sx - x0))
            w00 = (1.0 - fx) * (1.0 - fy)
            w10 = fx * (1.0 - fy)
            w01 = (1.0 - fx) * fy
            w11 = fx * fy
            i00 = (y0 * sw + x0) * 4
            i10 = (y0 * sw + x1) * 4
            i01 = (y1 * sw + x0) * 4
            i11 = (y1 * sw + x1) * 4
            di = ((oy + dy) * cw + (ox + dx)) * 4
            # 预乘 alpha 双线性插值，避免边缘黑边
            a00 = src_bgra[i00 + 3] / 255.0
            a10 = src_bgra[i10 + 3] / 255.0
            a01 = src_bgra[i01 + 3] / 255.0
            a11 = src_bgra[i11 + 3] / 255.0
            oa = a00 * w00 + a10 * w10 + a01 * w01 + a11 * w11
            if oa > 0.002:
                out[di] = int((src_bgra[i00] * a00 * w00 + src_bgra[i10] * a10 * w10 + src_bgra[i01] * a01 * w01 + src_bgra[i11] * a11 * w11) / oa)
                out[di + 1] = int((src_bgra[i00 + 1] * a00 * w00 + src_bgra[i10 + 1] * a10 * w10 + src_bgra[i01 + 1] * a01 * w01 + src_bgra[i11 + 1] * a11 * w11) / oa)
                out[di + 2] = int((src_bgra[i00 + 2] * a00 * w00 + src_bgra[i10 + 2] * a10 * w10 + src_bgra[i01 + 2] * a01 * w01 + src_bgra[i11 + 2] * a11 * w11) / oa)
                out[di + 3] = int(min(1.0, oa) * 255.0)

    # 右下角波形胶囊角标：带柔和投影、纯白外描边、清晰三柱音频波形
    bx, by, bw, bh = 32, 39, 30, 23
    _fill_rrect_bgra(out, cw, ch, bx, by + 1, bw, bh, 8.0, (25, 20, 15, 48))
    if playing:
        # 绿边白底高对比胶囊（在纯白底和深色底上都清晰立体）
        _fill_rrect_bgra(out, cw, ch, bx, by, bw, bh, 8.0, (255, 255, 255, 250))
        _fill_rrect_bgra(out, cw, ch, bx + 1, by + 1, bw - 2, bh - 2, 7.0, (22, 163, 74, 48))
        _fill_rrect_bgra(out, cw, ch, bx + 2, by + 2, bw - 4, bh - 4, 6.0, (255, 255, 255, 255))
        # 三柱动态波形高度预设（BGR 格式）
        bars_seq = [
            (7, 13, 9),
            (11, 8, 13),
            (9, 14, 7),
        ]
        h1, h2, h3 = bars_seq[frame % len(bars_seq)]
        bar_col = (64, 163, 22, 255)  # #16a34a 翠绿
        base_y = by + 18
        for idx, bh_px in enumerate((h1, h2, h3)):
            rx = bx + 7 + idx * 6
            _fill_rrect_bgra(out, cw, ch, rx, base_y - bh_px, 4, bh_px, 2.0, bar_col)
    else:
        _fill_rrect_bgra(out, cw, ch, bx, by, bw, bh, 8.0, (255, 255, 255, 250))
        _fill_rrect_bgra(out, cw, ch, bx + 1, by + 1, bw - 2, bh - 2, 7.0, (148, 163, 184, 75))
        _fill_rrect_bgra(out, cw, ch, bx + 2, by + 2, bw - 4, bh - 4, 6.0, (248, 250, 252, 255))
        bar_col = (148, 163, 184, 255)
        base_y = by + 17
        for idx in range(3):
            rx = bx + 7 + idx * 6
            _fill_rrect_bgra(out, cw, ch, rx, base_y - 4, 4, 4, 2.0, bar_col)

    return _bgra_to_png_bytes(out, cw, ch)


def extract_exe_icon_bgra(exe_path: str, size: int = 48) -> Tuple[Optional[bytearray], int, int]:
    if not exe_path or not os.path.isfile(exe_path):
        return None, 0, 0
    hicon = ctypes.c_void_p()
    icon_id = wt.UINT()
    try:
        cnt = user32.PrivateExtractIconsW(
            exe_path, 0, size, size, ctypes.byref(hicon), ctypes.byref(icon_id), 1, 0
        )
        if cnt > 0 and hicon.value:
            try:
                res = _hicon_to_bgra(hicon.value)
                if res[0] is not None:
                    return res
            finally:
                user32.DestroyIcon(hicon)
    except Exception:
        pass

    try:
        sfi = SHFILEINFOW()
        res = shell32.SHGetFileInfoW(
            exe_path, 0, ctypes.byref(sfi), ctypes.sizeof(sfi), SHGFI_ICON | SHGFI_LARGEICON
        )
        if res and sfi.hIcon:
            try:
                return _hicon_to_bgra(sfi.hIcon)
            finally:
                user32.DestroyIcon(sfi.hIcon)
    except Exception:
        pass
    return None, 0, 0


def extract_exe_icon_png(exe_path: str, size: int = 48) -> Optional[bytes]:
    arr, w, h = extract_exe_icon_bgra(exe_path, size)
    if arr is None:
        return None
    return _bgra_to_png_bytes(arr, w, h)


class IconCache:
    def __init__(self):
        self._lock = threading.Lock()
        self._paths: Dict[str, str] = {}
        self._pngs: Dict[str, Optional[bytes]] = {}
        self._badged: Dict[Tuple[str, bool, int], bytes] = {}

    def remember_pid(self, exe_name: str, pid: int):
        if not exe_name or pid <= 0:
            return
        key = exe_name.lower()
        with self._lock:
            if key in self._paths and os.path.isfile(self._paths[key]):
                return
        p = eng._pid_exe_path(pid)
        if p and os.path.isfile(p):
            with self._lock:
                self._paths[key] = p

    def _find_exe_path(self, exe_key: str, pid: int = 0) -> Optional[str]:
        if pid > 0:
            p = eng._pid_exe_path(pid)
            if p and os.path.isfile(p):
                with self._lock:
                    self._paths[exe_key] = p
                return p
        with self._lock:
            cached = self._paths.get(exe_key)
        if cached and os.path.isfile(cached):
            return cached
        ep = _find_exe_by_name(exe_key)
        if ep:
            with self._lock:
                self._paths[exe_key] = ep
            return ep
        return None

    def get_png(self, exe_name: str, pid: int = 0) -> Optional[bytes]:
        exe_key = (exe_name or "").strip().lower()
        if not exe_key and pid <= 0:
            return None
        with self._lock:
            if exe_key and exe_key in self._pngs and self._pngs[exe_key]:
                return self._pngs[exe_key]
        ep = self._find_exe_path(exe_key, pid)
        if not ep:
            return None
        png = extract_exe_icon_png(ep, 48)
        with self._lock:
            if exe_key:
                # 限制缓存数量，防止长期运行膨胀
                if len(self._pngs) >= 64:
                    self._pngs.clear()
                self._pngs[exe_key] = png
        return png

    def get_badged_png(self, exe_name: str, pid: int = 0, playing: bool = True, frame: int = 0) -> Optional[bytes]:
        exe_key = (exe_name or "").strip().lower()
        if not exe_key and pid <= 0:
            return None
        f = frame % 3 if playing else 0
        ck = (exe_key, playing, f)
        with self._lock:
            hit = self._badged.get(ck)
            if hit:
                return hit
        ep = self._find_exe_path(exe_key, pid)
        if not ep:
            return None
        arr, w, h = extract_exe_icon_bgra(ep, 64)
        if arr is None:
            return None
        png = _compose_badged_icon_png(arr, w, h, playing, f)
        with self._lock:
            if len(self._badged) >= 128:
                self._badged.clear()
            self._badged[ck] = png
        return png

    def get_data_url(self, exe_name: str, pid: int = 0) -> Optional[str]:
        png = self.get_png(exe_name, pid)
        if not png:
            return None
        return "data:image/png;base64," + base64.b64encode(png).decode("ascii")


ICONS = IconCache()

# ---------------- 网站 Favicon 获取与纯标准库 ICO->PNG 缓存 ----------------

SITE_DOMAINS = {
    "哔哩哔哩": "www.bilibili.com",
    "bilibili": "www.bilibili.com",
    "b站": "www.bilibili.com",
    "youtube": "www.youtube.com",
    "抖音": "www.douyin.com",
    "douyin": "www.douyin.com",
    "网易云音乐": "music.163.com",
    "qq音乐": "y.qq.com",
    "汽水音乐": "music.douyin.com",
    "酷狗音乐": "www.kugou.com",
    "酷我音乐": "www.kuwo.cn",
    "咪咕音乐": "music.migu.cn",
    "千千音乐": "music.91q.com",
    "喜马拉雅": "www.ximalaya.com",
    "蜻蜓fm": "www.qingting.fm",
    "荔枝fm": "www.lizhi.fm",
    "猫耳fm": "www.missevan.com",
    "小宇宙": "www.xiaoyuzhoufm.com",
    "youtube music": "music.youtube.com",
    "知乎": "www.zhihu.com",
    "小红书": "www.xiaohongshu.com",
    "微博": "weibo.com",
    "豆瓣": "www.douban.com",
    "百度贴吧": "tieba.baidu.com",
    "快手": "www.kuaishou.com",
    "西瓜视频": "www.ixigua.com",
    "腾讯视频": "v.qq.com",
    "爱奇艺": "www.iqiyi.com",
    "优酷": "www.youku.com",
    "芒果tv": "www.mgtv.com",
    "搜狐视频": "tv.sohu.com",
    "央视网": "tv.cctv.com",
    "斗鱼": "www.douyu.com",
    "虎牙": "www.huya.com",
    "acfun": "www.acfun.cn",
    "spotify": "open.spotify.com",
    "apple music": "music.apple.com",
    "soundcloud": "soundcloud.com",
    "suno": "suno.com",
    "udio": "www.udio.com",
    "tiktok": "www.tiktok.com",
    "netflix": "www.netflix.com",
    "disney+": "www.disneyplus.com",
    "prime video": "www.primevideo.com",
    "twitch": "www.twitch.tv",
    "niconico": "www.nicovideo.jp",
    "vimeo": "vimeo.com",
    "dailymotion": "www.dailymotion.com",
    "discord": "discord.com",
    "telegram": "web.telegram.org",
    "reddit": "www.reddit.com",
    "x": "x.com",
    "twitter": "x.com",
    "chatgpt": "chatgpt.com",
    "gemini": "gemini.google.com",
    "claude": "claude.ai",
    "kimi": "kimi.moonshot.cn",
    "百度网盘": "pan.baidu.com",
    "阿里云盘": "www.alipan.com",
    "夸克网盘": "pan.quark.cn",
    "微云": "www.weiyun.com",
    "steam": "store.steampowered.com",
    "小黑盒": "www.xiaoheihe.cn",
    "taptap": "www.taptap.cn",
}


# 常见域名后缀 -> 规范站点中文/品牌名（即使页面标题不含站点名也能自动识别）
DOMAIN_TO_SITE = {
    "bilibili.com": "哔哩哔哩",
    "b23.tv": "哔哩哔哩",
    "y.qq.com": "QQ音乐",
    "music.163.com": "网易云音乐",
    "music.douyin.com": "汽水音乐",
    "kugou.com": "酷狗音乐",
    "kuwo.cn": "酷我音乐",
    "music.migu.cn": "咪咕音乐",
    "music.91q.com": "千千音乐",
    "ximalaya.com": "喜马拉雅",
    "qingting.fm": "蜻蜓FM",
    "lizhi.fm": "荔枝FM",
    "missevan.com": "猫耳FM",
    "xiaoyuzhoufm.com": "小宇宙",
    "music.youtube.com": "YouTube Music",
    "youtube.com": "YouTube",
    "youtu.be": "YouTube",
    "spotify.com": "Spotify",
    "music.apple.com": "Apple Music",
    "soundcloud.com": "SoundCloud",
    "suno.com": "Suno",
    "udio.com": "Udio",
    "douyin.com": "抖音",
    "tiktok.com": "TikTok",
    "kuaishou.com": "快手",
    "ixigua.com": "西瓜视频",
    "v.qq.com": "腾讯视频",
    "iqiyi.com": "爱奇艺",
    "youku.com": "优酷",
    "mgtv.com": "芒果TV",
    "tv.sohu.com": "搜狐视频",
    "tv.cctv.com": "央视网",
    "douyu.com": "斗鱼",
    "huya.com": "虎牙",
    "acfun.cn": "AcFun",
    "netflix.com": "Netflix",
    "disneyplus.com": "Disney+",
    "primevideo.com": "Prime Video",
    "twitch.tv": "Twitch",
    "nicovideo.jp": "Niconico",
    "vimeo.com": "Vimeo",
    "dailymotion.com": "Dailymotion",
    "zhihu.com": "知乎",
    "xiaohongshu.com": "小红书",
    "weibo.com": "微博",
    "douban.com": "豆瓣",
    "tieba.baidu.com": "百度贴吧",
    "discord.com": "Discord",
    "telegram.org": "Telegram",
    "reddit.com": "Reddit",
    "x.com": "X",
    "twitter.com": "X",
    "chatgpt.com": "ChatGPT",
    "gemini.google.com": "Gemini",
    "claude.ai": "Claude",
    "kimi.moonshot.cn": "Kimi",
    "pan.baidu.com": "百度网盘",
    "alipan.com": "阿里云盘",
    "pan.quark.cn": "夸克网盘",
    "weiyun.com": "微云",
    "steampowered.com": "Steam",
    "xiaoheihe.cn": "小黑盒",
    "taptap.cn": "TapTap",
}


def _strip_edge_seps(s: str) -> str:
    return re.sub(r"^[\s\-—–|_｜:：·,，]+|[\s\-—–|_｜:：·,，]+$", "", s or "").strip()


def _normalize_title(t: str) -> str:
    s = (t or "").strip()
    # 去掉浏览器动态未读数 "(3) " / "[2] " 与末尾多余省略号
    s = re.sub(r"^\(\d+\+?\)\s*", "", s)
    s = re.sub(r"^\[\d+\+?\]\s*", "", s)
    s = s.rstrip(".… ")
    return s.lower()


def _host_of_url(url: str) -> Tuple[str, str]:
    try:
        p = urllib.parse.urlparse(url)
        if p.scheme not in ("http", "https") or not p.netloc:
            return "", ""
        host = p.netloc.lower()
        if host.startswith("www."):
            host = host[4:]
        return host, f"{p.scheme}://{p.netloc}"
    except Exception:
        return "", ""


def _is_local_host(domain: str) -> bool:
    h = (domain or "").split(":", 1)[0].strip().lower()
    return (
        not h
        or h == "localhost"
        or h.startswith("127.")
        or h.startswith("10.")
        or h.startswith("192.168.")
        or bool(re.match(r"^172\.(1[6-9]|2\d|3[01])\.", h))
        or h.endswith(".local")
    )


def _friendly_site_from_domain(domain: str) -> str:
    d = (domain or "").lower()
    if d.startswith("www."):
        d = d[4:]
    bare = d.split(":", 1)[0]
    for k, v in DOMAIN_TO_SITE.items():
        if bare == k or bare.endswith("." + k):
            return v
    return d


class BrowserSiteResolver:
    """自动从本机 Chromium 浏览器（Chrome/Edge/Brave/Vivaldi）的 History 与 Favicons
    SQLite 缓存中解析任意网页标签的真实域名、规范站点名与高清图标（纯标准库、零网络延迟、
    支持内网与小众网站）。"""

    def __init__(self):
        self._lock = threading.Lock()
        # browser_key -> {"dirs": [...]}
        self._profiles = self._discover_profiles()
        # path -> (mtime, last_checked_ts, snapshot_dict)
        self._hist_cache: Dict[str, Tuple[float, float, dict]] = {}
        # path -> (mtime, last_checked_ts)
        self._fav_meta: Dict[str, Tuple[float, float]] = {}
        # (exe_low, title_norm) -> (ts, result_dict)
        self._resolve_cache: Dict[Tuple[str, str], Tuple[float, dict]] = {}

    def _discover_profiles(self) -> List[Tuple[str, str]]:
        local = os.environ.get("LOCALAPPDATA", "")
        roots = [
            ("chrome", os.path.join(local, "Google", "Chrome", "User Data")),
            ("edge", os.path.join(local, "Microsoft", "Edge", "User Data")),
            ("brave", os.path.join(local, "BraveSoftware", "Brave-Browser", "User Data")),
            ("vivaldi", os.path.join(local, "Vivaldi", "User Data")),
        ]
        found: List[Tuple[str, str]] = []
        for kind, root in roots:
            if not os.path.isdir(root):
                continue
            for sub in ("Default", "Profile 1", "Profile 2", "Profile 3"):
                pdir = os.path.join(root, sub)
                if os.path.isdir(pdir):
                    found.append((kind, pdir))
        return found

    def _kind_for_exe(self, exe: str) -> str:
        e = (exe or "").lower()
        if "msedge" in e or "edge" in e:
            return "edge"
        if "brave" in e:
            return "brave"
        if "vivaldi" in e:
            return "vivaldi"
        if "chrome" in e:
            return "chrome"
        return ""

    def _load_history(self, pdir: str) -> dict:
        hpath = os.path.join(pdir, "History")
        if not os.path.isfile(hpath):
            return {"exact": {}, "items": [], "origins": {}}
        now = time.time()
        try:
            mtime = os.path.getmtime(hpath)
        except Exception:
            return {"exact": {}, "items": [], "origins": {}}
        cached = self._hist_cache.get(hpath)
        if cached and (cached[0] == mtime or now - cached[1] < 8.0):
            return cached[2]
        tmp_fd, tmp_path = tempfile.mkstemp(prefix="pf_hist_", suffix=".db")
        os.close(tmp_fd)
        exact: Dict[str, str] = {}
        items: List[Tuple[str, str]] = []
        origins: Dict[str, str] = {}
        try:
            shutil.copy2(hpath, tmp_path)
            con = sqlite3.connect(tmp_path, timeout=1.0)
            try:
                rows = con.execute(
                    "SELECT url, title FROM urls WHERE title IS NOT NULL AND title != '' "
                    "ORDER BY last_visit_time DESC LIMIT 800"
                ).fetchall()
                for url, title in rows:
                    nt = _normalize_title(title)
                    if not nt:
                        continue
                    if nt not in exact:
                        exact[nt] = url
                    items.append((nt, url))
                    dom, origin = _host_of_url(url)
                    if origin and origin not in origins:
                        p = urllib.parse.urlparse(url)
                        if p.path in ("", "/", "/index.html", "/home") and not p.query and not p.fragment:
                            origins[origin] = title.strip()
            finally:
                con.close()
        except Exception:
            if cached:
                return cached[2]
        finally:
            try:
                os.remove(tmp_path)
            except Exception:
                pass
        data = {"exact": exact, "items": items, "origins": origins}
        self._hist_cache[hpath] = (mtime, now, data)
        return data

    def _derive_site_name(self, domain: str, origin: str, tab_title: str, origins_map: dict) -> str:
        known = _friendly_site_from_domain(domain)
        bare = domain.split(":", 1)[0].lower()
        if known != domain and known != bare:
            return known
        # 若首页标题简洁，直接提取作为站点名
        home_title = origins_map.get(origin, "")
        if home_title:
            parts = [p.strip() for p in re.split(r"\s*[-—–|_｜]+\s*", home_title) if p.strip()]
            cand = parts[0] if parts else home_title
            if 1 < len(cand) <= 16 and not cand.startswith("http"):
                return cand
        # 从标签标题中寻找与域名主标签匹配的片段
        dom_token = bare.split(".")[0] if "." in bare and not _is_local_host(domain) else ""
        if dom_token and len(dom_token) >= 2:
            parts = [p.strip() for p in re.split(r"\s*[-—–|_｜]+\s*", tab_title) if p.strip()]
            for seg in parts:
                if dom_token in seg.lower() and len(seg) <= 18:
                    return seg
        return domain

    def resolve_tab(self, exe: str, title: str) -> dict:
        nt = _normalize_title(title)
        exe_low = (exe or "").lower()
        if not nt:
            return {"url": "", "domain": "", "siteName": ""}
        now = time.time()
        ck = (exe_low, nt)
        with self._lock:
            cached = self._resolve_cache.get(ck)
            if cached and now - cached[0] < 20.0:
                return cached[1]
            kind = self._kind_for_exe(exe_low)
            ordered = [p for p in self._profiles if not kind or p[0] == kind]
            ordered += [p for p in self._profiles if p not in ordered]
            matched_url = ""
            matched_origins: dict = {}
            for _, pdir in ordered:
                h = self._load_history(pdir)
                url = h["exact"].get(nt)
                if not url:
                    # 处理 UIA 截断标题或后缀略微变化的页面
                    for ht, hu in h["items"]:
                        if len(nt) >= 4 and (ht.startswith(nt) or nt.startswith(ht)):
                            url = hu
                            break
                if url:
                    matched_url = url
                    matched_origins = h["origins"]
                    break
            res = {"url": "", "domain": "", "siteName": ""}
            if matched_url:
                dom, origin = _host_of_url(matched_url)
                if dom:
                    res = {
                        "url": matched_url,
                        "domain": dom,
                        "siteName": self._derive_site_name(dom, origin, title, matched_origins),
                    }
            if len(self._resolve_cache) > 512:
                self._resolve_cache.clear()
            self._resolve_cache[ck] = (now, res)
            return res

    def get_favicon_png(self, url: str = "", domain: str = "", exe: str = "") -> Optional[bytes]:
        kind = self._kind_for_exe(exe)
        ordered = [p for p in self._profiles if not kind or p[0] == kind]
        ordered += [p for p in self._profiles if p not in ordered]
        dom, origin = _host_of_url(url) if url else ("", "")
        if not dom and domain:
            dom = domain.strip().lower()
            if dom.startswith("www."):
                dom = dom[4:]
        bare = dom.split(":", 1)[0] if dom else ""
        if not url and not dom:
            return None
        for _, pdir in ordered:
            fpath = os.path.join(pdir, "Favicons")
            if not os.path.isfile(fpath):
                continue
            tmp_fd, tmp_path = tempfile.mkstemp(prefix="pf_fav_", suffix=".db")
            os.close(tmp_fd)
            try:
                shutil.copy2(fpath, tmp_path)
                con = sqlite3.connect(tmp_path, timeout=1.0)
                try:
                    row = None
                    if url:
                        row = con.execute(
                            "SELECT fb.image_data FROM icon_mapping im "
                            "JOIN favicon_bitmaps fb ON im.icon_id = fb.icon_id "
                            "WHERE im.page_url = ? AND fb.image_data IS NOT NULL "
                            "ORDER BY CASE WHEN fb.width >= 32 THEN 0 ELSE 1 END, fb.width DESC LIMIT 1",
                            (url,),
                        ).fetchone()
                    if not row and origin:
                        row = con.execute(
                            "SELECT fb.image_data FROM icon_mapping im "
                            "JOIN favicon_bitmaps fb ON im.icon_id = fb.icon_id "
                            "WHERE im.page_url LIKE ? AND fb.image_data IS NOT NULL "
                            "ORDER BY CASE WHEN fb.width >= 32 THEN 0 ELSE 1 END, fb.width DESC LIMIT 1",
                            (origin + "/%",),
                        ).fetchone()
                    if not row and dom:
                        for pat in (
                            f"https://{dom}/%",
                            f"https://www.{dom}/%",
                            f"http://{dom}/%",
                            f"http://www.{dom}/%",
                            f"https://%.{bare}/%" if bare else "",
                        ):
                            if not pat:
                                continue
                            row = con.execute(
                                "SELECT fb.image_data FROM icon_mapping im "
                                "JOIN favicon_bitmaps fb ON im.icon_id = fb.icon_id "
                                "WHERE im.page_url LIKE ? AND fb.image_data IS NOT NULL "
                                "ORDER BY CASE WHEN fb.width >= 32 THEN 0 ELSE 1 END, fb.width DESC LIMIT 1",
                                (pat,),
                            ).fetchone()
                            if row:
                                break
                    if row and row[0]:
                        png = _ico_to_png_bytes(bytes(row[0]))
                        if png:
                            return png
                finally:
                    con.close()
            except Exception:
                continue
            finally:
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass
        return None


BROWSER_SITES = BrowserSiteResolver()


def _ico_to_png_bytes(data: bytes) -> Optional[bytes]:
    if not data:
        return None
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return data
    if len(data) < 6 or data[:4] != b"\x00\x00\x01\x00":
        return None
    cnt = struct.unpack_from("<H", data, 4)[0]
    best = None
    best_score = -1
    for i in range(cnt):
        off_ent = 6 + i * 16
        if off_ent + 16 > len(data):
            break
        w_b, h_b, _, _, _, bpp, sz, off = struct.unpack_from("<BBBBHHII", data, off_ent)
        if off + sz > len(data):
            continue
        w = w_b or 256
        h = h_b or 256
        # 优先选择 32x32~64x64 的高色深图标
        score = (10000 if 24 <= w <= 64 else 1000) + bpp * 10 + min(w, 64)
        if score > best_score:
            best_score = score
            best = (w, h, bpp, data[off : off + sz])
    if not best:
        return None
    w, h, bpp, blob = best
    if blob[:8] == b"\x89PNG\r\n\x1a\n":
        return blob
    if len(blob) < 40:
        return None
    hdr_sz = struct.unpack_from("<I", blob, 0)[0]
    bi_w, bi_h, _, bi_bpp, bi_comp = struct.unpack_from("<iiHHI", blob, 4)
    if bi_comp != 0 or bi_w <= 0 or abs(bi_h) < 2 or bi_bpp not in (24, 32):
        return None
    ih = abs(bi_h) // 2
    iw = bi_w
    if iw > 256 or ih > 256:
        return None
    px_off = hdr_sz
    row_bytes = ((iw * bi_bpp + 31) // 32) * 4
    if px_off + row_bytes * ih > len(blob):
        return None
    bgra = bytearray(iw * ih * 4)
    has_alpha = False
    for y in range(ih):
        src_y = ih - 1 - y  # bottom-up BMP
        src_row = px_off + src_y * row_bytes
        for x in range(iw):
            di = (y * iw + x) * 4
            if bi_bpp == 32:
                si = src_row + x * 4
                b, g, r, a = blob[si], blob[si + 1], blob[si + 2], blob[si + 3]
                if a != 0:
                    has_alpha = True
            else:
                si = src_row + x * 3
                b, g, r, a = blob[si], blob[si + 1], blob[si + 2], 255
            bgra[di] = b
            bgra[di + 1] = g
            bgra[di + 2] = r
            bgra[di + 3] = a
    if bi_bpp == 32 and not has_alpha:
        # 使用 AND mask 还原透明通道
        mask_off = px_off + row_bytes * ih
        mask_row_bytes = ((iw + 31) // 32) * 4
        if mask_off + mask_row_bytes * ih <= len(blob):
            for y in range(ih):
                src_y = ih - 1 - y
                for x in range(iw):
                    bit = (blob[mask_off + src_y * mask_row_bytes + (x // 8)] >> (7 - (x % 8))) & 1
                    bgra[(y * iw + x) * 4 + 3] = 0 if bit else 255
        else:
            for i in range(3, len(bgra), 4):
                bgra[i] = 255
    return _bgra_to_png_bytes(bgra, iw, ih)


class SiteIconCache:
    def __init__(self, cache_dir: str):
        self._dir = cache_dir
        self._lock = threading.Lock()
        self._mem: Dict[str, Optional[bytes]] = {}
        try:
            os.makedirs(self._dir, exist_ok=True)
        except Exception:
            pass

    def _safe_key(self, domain: str) -> str:
        return "".join(ch if ch.isalnum() or ch in ".-_" else "_" for ch in domain.lower())[:48]

    def get_png(self, site: str, domain: str = "", url: str = "", exe: str = "") -> Optional[bytes]:
        name = (site or "").strip().lower()
        dom = (domain or "").strip().lower()
        if dom.startswith("www."):
            dom = dom[4:]
        if not dom and url:
            dom, _ = _host_of_url(url)
        if not dom:
            dom = SITE_DOMAINS.get(name, "")
        if not dom and "." in name and " " not in name and len(name) <= 64:
            dom = name
        if not dom and not url:
            return None
        key = self._safe_key(dom or url)
        with self._lock:
            if key in self._mem and self._mem[key]:
                return self._mem[key]
        fpath = os.path.join(self._dir, f"{key}.png")
        if os.path.isfile(fpath):
            try:
                with open(fpath, "rb") as f:
                    png = f.read()
                if png[:8] == b"\x89PNG\r\n\x1a\n":
                    with self._lock:
                        self._mem[key] = png
                    return png
            except Exception:
                pass
        # 1. 优先从本机浏览器（Chrome/Edge/Brave/Vivaldi）自带 Favicons 数据库零延迟提取
        png = BROWSER_SITES.get_favicon_png(url=url, domain=dom, exe=exe)
        # 2. 若浏览器缓存尚未落盘且不是本机/内网地址，再走网络兜底抓取
        if not png and dom and not _is_local_host(dom):
            bare = dom.split(":", 1)[0]
            candidates = [
                f"https://{dom}/favicon.ico",
                f"https://www.google.com/s2/favicons?sz=64&domain={urllib.parse.quote(bare)}",
            ]
            for cand in candidates:
                try:
                    req = urllib.request.Request(cand, headers={"User-Agent": "Mozilla/5.0"})
                    with urllib.request.urlopen(req, timeout=4.0) as resp:
                        raw = resp.read(256 * 1024)
                    png = _ico_to_png_bytes(raw)
                    if png:
                        break
                except Exception:
                    continue
        if png:
            try:
                with open(fpath, "wb") as f:
                    f.write(png)
            except Exception:
                pass
            with self._lock:
                self._mem[key] = png
        return png


SITE_ICONS = SiteIconCache(os.path.join(SCRIPT_DIR, ".favicons"))


class BridgeState:
    def __init__(self):
        self.lock = threading.Lock()
        self.master = None
        self.apps: List[eng.AudioApp] = []
        self.tabs: List[eng.AudioTab] = []
        self.tab_map: Dict[str, eng.AudioTab] = {}
        self.scanned_wins = 0
        self.total_tabs = 0
        self.pid_windows: Dict[int, Tuple[int, str]] = {}
        self.browser_windows = []
        # 被用户从本工具静音的标签页记忆表：
        #   pinned_muted_tabs[token] = AudioTab (state="muted")
        #   core_audio_muted_tokens[token] = exe_low（当浏览器标签静音按钮不可用时走 Core Audio 静音）
        self.pinned_muted_tabs: Dict[str, eng.AudioTab] = {}
        self.core_audio_muted_tokens: Dict[str, str] = {}
        self.pinned_muted_apps: set = set()
        # 主音量静音时连带静音的会话 key（仅记录原本未静音的会话，取消主静音时精准恢复）
        self.master_mute_active: bool = False
        self.master_muted_keys: set = set()
        self.seq = 0
        self.ts = 0.0

        self.audio_q = []
        self.audio_ev = threading.Event()
        self.scan_q = []
        self.scan_ev = threading.Event()
        self.ready_ev = threading.Event()

        self.audio_thread = threading.Thread(target=self._audio_loop, daemon=True)
        self.scan_thread = threading.Thread(target=self._scan_loop, daemon=True)
        self.audio_thread.start()
        self.scan_thread.start()
        self.ready_ev.wait(timeout=3.0)

    def _enqueue(self, q, ev, action: str, payload: dict, timeout: float = 3.0):
        done = threading.Event()
        box = {"ok": False, "msg": ""}
        with self.lock:
            q.append((action, payload, done, box))
        ev.set()
        done.wait(timeout=timeout)
        with self.lock:
            box["seq"] = self.seq
        return box

    def _audio_loop(self):
        eng.ole32.CoInitializeEx(None, eng.COINIT_MULTITHREADED)
        audio = eng.CoreAudioController()
        try:
            while True:
                while True:
                    with self.lock:
                        item = self.audio_q.pop(0) if self.audio_q else None
                    if item is None:
                        break
                    action, payload, done, box = item
                    try:
                        if action == "volume":
                            key = str(payload.get("key", ""))
                            val = max(0.0, min(1.0, float(payload.get("value", 0.0))))
                            ok = audio.set_volume(key, val)
                            box["ok"] = ok
                            with self.lock:
                                if key == "MASTER" and self.master:
                                    self.master.volume = val
                                self.seq += 1
                        elif action == "mute":
                            key = str(payload.get("key", ""))
                            muted = bool(payload.get("muted", False))
                            if key == "MASTER":
                                ep_ok = audio.set_mute("MASTER", muted)
                                if muted:
                                    with self.lock:
                                        excl = set(self.pinned_muted_apps)
                                    newly_muted = audio.mute_unmuted_sessions(excl)
                                    with self.lock:
                                        self.master_mute_active = True
                                        self.master_muted_keys.update(newly_muted)
                                        if self.master:
                                            self.master.muted = True
                                        for a in self.apps:
                                            if a.key in newly_muted:
                                                a.muted = True
                                        self.seq += 1
                                    box["ok"] = bool(ep_ok or newly_muted)
                                else:
                                    with self.lock:
                                        restore_keys = set(self.master_muted_keys) - set(self.pinned_muted_apps)
                                        self.master_mute_active = False
                                        self.master_muted_keys.clear()
                                    sess_ok = audio.unmute_session_keys(restore_keys) if restore_keys else False
                                    with self.lock:
                                        if self.master:
                                            self.master.muted = False
                                        for a in self.apps:
                                            if a.key in restore_keys:
                                                a.muted = False
                                        self.seq += 1
                                    box["ok"] = bool(ep_ok or sess_ok)
                            else:
                                ok = audio.set_mute(key, muted)
                                box["ok"] = ok
                                with self.lock:
                                    if ok:
                                        if muted:
                                            self.pinned_muted_apps.add(key)
                                            self.master_muted_keys.discard(key)
                                        else:
                                            self.pinned_muted_apps.discard(key)
                                            self.master_muted_keys.discard(key)
                                        for a in self.apps:
                                            if a.key == key:
                                                a.muted = muted
                                    self.seq += 1
                        elif action == "mute_all":
                            muted = bool(payload.get("muted", False))
                            ok = audio.set_mute("ALL_APPS", muted)
                            with self.lock:
                                for a in self.apps:
                                    if not a.is_system:
                                        a.muted = muted
                                self.seq += 1
                        elif action == "focus":
                            hwnd = int(payload.get("hwnd", 0))
                            box["ok"] = eng.force_foreground(hwnd) if hwnd else False
                        elif action == "open_mixer":
                            try:
                                os.startfile("ms-settings:apps-volume")
                                box["ok"] = True
                            except Exception as e:
                                box["msg"] = str(e)
                    except Exception as e:
                        box["ok"] = False
                        box["msg"] = str(e)
                    finally:
                        done.set()

                with self.lock:
                    pid_windows = dict(self.pid_windows)
                try:
                    master, apps = audio.read_all(pid_windows)
                except Exception:
                    master, apps = None, []

                # 同步外部静音键/任务栏切换，并兜底静音主静音期间新出现的未静音会话
                restore_now = None
                mute_excl = None
                with self.lock:
                    if self.master_mute_active and master is not None:
                        if not master.muted:
                            restore_now = set(self.master_muted_keys) - set(self.pinned_muted_apps)
                            self.master_mute_active = False
                            self.master_muted_keys.clear()
                        elif any(not a.muted and a.key not in self.pinned_muted_apps for a in apps):
                            mute_excl = set(self.pinned_muted_apps)
                if restore_now:
                    audio.unmute_session_keys(restore_now)
                    for a in apps:
                        if a.key in restore_now:
                            a.muted = False
                elif mute_excl is not None:
                    added = audio.mute_unmuted_sessions(mute_excl)
                    if added:
                        with self.lock:
                            self.master_muted_keys.update(added)
                        for a in apps:
                            if a.key in added:
                                a.muted = True

                with self.lock:
                    self.master = master
                    self.apps = apps
                    # 仅在读取成功时清理已退出的静音应用记录，避免偶发 COM 失败误清记忆
                    if master is not None:
                        alive_keys = {a.key for a in apps if not a.is_system}
                        self.pinned_muted_apps.intersection_update(alive_keys)
                        alive_all = {a.key for a in apps}
                        self.master_muted_keys.intersection_update(alive_all)
                    self.seq += 1
                    self.ts = time.time()

                self.ready_ev.set()
                self.audio_ev.wait(timeout=0.15)
                self.audio_ev.clear()
        finally:
            audio.close()
            try:
                eng.ole32.CoUninitialize()
            except Exception:
                pass

    def _scan_loop(self):
        eng.ole32.CoInitializeEx(None, eng.COINIT_MULTITHREADED)
        scanner = eng.BrowserTabScanner()
        last_scan = 0.0
        try:
            while True:
                while True:
                    with self.lock:
                        item = self.scan_q.pop(0) if self.scan_q else None
                    if item is None:
                        break
                    action, payload, done, box = item
                    try:
                        if action == "tab_jump":
                            tok = str(payload.get("token", ""))
                            with self.lock:
                                info = self.tab_map.get(tok)
                            if info:
                                ok = scanner.jump_to_tab(info)
                                box["ok"] = ok
                                box["msg"] = "" if ok else "未能切换到该标签页，可能已关闭"
                                last_scan = 0.0
                            else:
                                box["ok"] = False
                                box["msg"] = "标签页已刷新或关闭"
                        elif action == "tab_mute":
                            tok = str(payload.get("token", ""))
                            with self.lock:
                                info = self.tab_map.get(tok) or self.pinned_muted_tabs.get(tok)
                            if info:
                                was_muted = (info.state == "muted") or (tok in self.pinned_muted_tabs)
                                target_muted = not was_muted
                                exe_low = (info.exe or "").lower()
                                used_core_audio = False
                                # 1. 如果本来就是通过 Core Audio 静音的，直接通过 Core Audio 恢复
                                if was_muted and tok in self.core_audio_muted_tokens:
                                    ok = self._set_app_mute_sync(exe_low, False)
                                    used_core_audio = True
                                else:
                                    # 2. 优先尝试浏览器原生标签页静音按钮（仅在 IsEnabled 时触发）
                                    res = scanner.toggle_tab_mute(info)
                                    if res is True:
                                        ok = True
                                    else:
                                        # 3. 浏览器最小化/禁用 UIA 静音按钮时，无缝回退到 Core Audio 静音（不弹窗、零闪烁）
                                        ok = self._set_app_mute_sync(exe_low, target_muted)
                                        used_core_audio = True
                                if ok:
                                    with self.lock:
                                        if was_muted:
                                            self.pinned_muted_tabs.pop(tok, None)
                                            self.core_audio_muted_tokens.pop(tok, None)
                                            for idx_t, cur_t in enumerate(self.tabs):
                                                if cur_t.token == tok:
                                                    cur_t.state = "playing"
                                                    break
                                            if tok in self.tab_map:
                                                self.tab_map[tok].state = "playing"
                                        else:
                                            pinned = eng.AudioTab(
                                                token=info.token,
                                                hwnd=info.hwnd,
                                                pid=info.pid,
                                                exe=info.exe,
                                                browser=info.browser,
                                                win_index=info.win_index,
                                                win_count=info.win_count,
                                                tab_index=info.tab_index,
                                                raw_name=info.raw_name,
                                                title=info.title,
                                                state="muted",
                                                has_mute_btn=True,
                                                is_minimized=info.is_minimized,
                                                is_selected=info.is_selected,
                                            )
                                            self.pinned_muted_tabs[tok] = pinned
                                            if used_core_audio and exe_low:
                                                self.core_audio_muted_tokens[tok] = exe_low
                                            self.tab_map[tok] = pinned
                                            updated = False
                                            for idx_t, cur_t in enumerate(self.tabs):
                                                if cur_t.token == tok:
                                                    self.tabs[idx_t] = pinned
                                                    updated = True
                                                    break
                                            if not updated:
                                                self.tabs.append(pinned)
                                        self.seq += 1
                                    box["ok"] = True
                                    box["msg"] = "已静音" if target_muted else "已取消静音"
                                    last_scan = 0.0
                                else:
                                    box["ok"] = False
                                    box["msg"] = "静音失败"
                            else:
                                box["ok"] = False
                                box["msg"] = "标签已关闭"
                        elif action == "tab_close":
                            tok = str(payload.get("token", ""))
                            with self.lock:
                                info = self.tab_map.get(tok) or self.pinned_muted_tabs.get(tok)
                            if info:
                                ok = scanner.close_tab(info)
                                if ok:
                                    unmute_exe = None
                                    with self.lock:
                                        self.pinned_muted_tabs.pop(tok, None)
                                        ex = self.core_audio_muted_tokens.pop(tok, None)
                                        if ex and ex not in self.core_audio_muted_tokens.values():
                                            unmute_exe = ex
                                        self.seq += 1
                                    # 若该浏览器已无其他被本工具静音的标签，自动恢复浏览器音频会话
                                    if unmute_exe:
                                        self._set_app_mute_sync(unmute_exe, False)
                                box["ok"] = ok
                                box["msg"] = "已关闭标签" if ok else "关闭失败"
                                last_scan = 0.0
                            else:
                                box["ok"] = False
                                box["msg"] = "标签已关闭"
                        elif action == "refresh":
                            last_scan = 0.0
                            box["ok"] = True
                    except Exception as e:
                        box["ok"] = False
                        box["msg"] = str(e)
                    finally:
                        done.set()

                now = time.monotonic()
                if (now - last_scan) >= 0.25:
                    try:
                        pid_windows, browser_windows = eng.collect_top_windows()
                        tabs, scanned_wins, total_tabs = scanner.scan(browser_windows)
                        # 将用户通过本工具静音、但仍存活的标签页继续保留在列表中（灰色静止角标）
                        seen_tokens = {t.token for t in tabs}
                        with self.lock:
                            pinned_items = list(self.pinned_muted_tabs.items())
                        dead_tokens = []
                        for ptok, pinfo in pinned_items:
                            if ptok in seen_tokens:
                                match_t = next((t for t in tabs if t.token == ptok), None)
                                if match_t:
                                    if ptok in self.core_audio_muted_tokens:
                                        # Core Audio 静音时浏览器 UIA 仍可能显示“正在播放音频”，强制保持灰色静音态
                                        match_t.state = "muted"
                                        match_t.has_mute_btn = True
                                    elif match_t.state == "playing":
                                        # 浏览器原生取消静音了，解除静音记忆
                                        dead_tokens.append(ptok)
                                continue
                            live_el = scanner._find_live_tab(pinfo)
                            if live_el:
                                pinfo.is_minimized = bool(eng.user32.IsIconic(pinfo.hwnd))
                                pinfo.is_selected = scanner._is_selected(live_el)
                                eng.release(live_el)
                                tabs.append(pinfo)
                                seen_tokens.add(ptok)
                            else:
                                dead_tokens.append(ptok)
                        tabs.sort(key=lambda t: (0 if t.state == "playing" else 1, t.browser, t.win_index, t.tab_index))
                        tab_map = {t.token: t for t in tabs}
                        unmute_exes = []
                        with self.lock:
                            for dt in dead_tokens:
                                self.pinned_muted_tabs.pop(dt, None)
                                ex = self.core_audio_muted_tokens.pop(dt, None)
                                if ex and ex not in self.core_audio_muted_tokens.values():
                                    unmute_exes.append(ex)
                            self.pid_windows = pid_windows
                            self.browser_windows = browser_windows
                            self.tabs = tabs
                            self.tab_map = tab_map
                            self.scanned_wins = scanned_wins
                            self.total_tabs = total_tabs
                            self.seq += 1
                        for ex in unmute_exes:
                            self._set_app_mute_sync(ex, False)
                    except Exception:
                        pass
                    last_scan = time.monotonic()

                self.scan_ev.wait(timeout=0.10)
                self.scan_ev.clear()
        finally:
            scanner.close()
            try:
                eng.ole32.CoUninitialize()
            except Exception:
                pass

    def snapshot(self) -> dict:
        with self.lock:
            def ser_app(a: eng.AudioApp):
                if not a.is_system and a.exe:
                    ICONS.remember_pid(a.exe, a.pid)
                return {
                    "key": a.key,
                    "pid": a.pid,
                    "exe": a.exe,
                    "name": a.name,
                    "isSystem": a.is_system,
                    "isBrowser": a.is_browser,
                    "state": a.state,
                    "volume": round(a.volume, 4),
                    "muted": a.muted,
                    "masterMuted": (a.key in self.master_muted_keys),
                    "pinnedMuted": (a.key in self.pinned_muted_apps),
                    "peak": round(a.peak, 4),
                    "hwnd": a.hwnd,
                    "windowTitle": a.window_title,
                }

            def ser_tab(t: eng.AudioTab):
                ICONS.remember_pid(t.exe, t.pid)
                return {
                    "token": t.token,
                    "hwnd": t.hwnd,
                    "pid": t.pid,
                    "exe": t.exe,
                    "browser": t.browser,
                    "winIndex": t.win_index,
                    "winCount": t.win_count,
                    "title": t.title,
                    "state": t.state,
                    "hasMuteBtn": t.has_mute_btn,
                    "isMinimized": t.is_minimized,
                    "isSelected": t.is_selected,
                }

            raw_tabs = [ser_tab(t) for t in self.tabs]
            res = {
                "ok": True,
                "seq": self.seq,
                "master": ser_app(self.master) if self.master else None,
                "apps": [ser_app(a) for a in self.apps],
                "tabs": raw_tabs,
                "scannedWins": self.scanned_wins,
                "totalTabs": self.total_tabs,
                "ts": self.ts,
            }
        # 在锁外自动从本机浏览器 History 解析任意网站的 URL / 域名 / 站点名
        for rt in res["tabs"]:
            meta = BROWSER_SITES.resolve_tab(rt["exe"], rt["title"])
            if meta.get("domain"):
                rt["siteUrl"] = meta["url"]
                rt["siteDomain"] = meta["domain"]
                rt["siteName"] = meta["siteName"]
        return res

    def _set_app_mute_sync(self, exe_low: str, muted: bool) -> bool:
        if not exe_low:
            return False
        res = self._enqueue(
            self.audio_q,
            self.audio_ev,
            "mute",
            {"key": f"exe:{exe_low}", "muted": bool(muted)},
            timeout=2.0,
        )
        return bool(res.get("ok"))

    def handle(self, action: str, payload: dict) -> dict:
        if action in ("volume", "mute", "mute_all", "focus", "open_mixer"):
            return self._enqueue(self.audio_q, self.audio_ev, action, payload, timeout=2.0)
        return self._enqueue(self.scan_q, self.scan_ev, action, payload, timeout=4.0)


STATE: BridgeState = None  # type: ignore


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def _send_json(self, code: int, obj: dict):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _send_png(self, png: bytes):
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(png)))
        self.send_header("Cache-Control", "max-age=3600")
        self.end_headers()
        self.wfile.write(png)

    def _read_json(self) -> dict:
        n = int(self.headers.get("Content-Length", "0") or 0)
        if n <= 0 or n > 64 * 1024:
            return {}
        raw = self.rfile.read(n)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path in ("/state", "/health", "/"):
            self._send_json(200, STATE.snapshot())
        elif path == "/site-icon.png":
            qs = urllib.parse.parse_qs(parsed.query)
            site = (qs.get("site") or [""])[0]
            domain = (qs.get("domain") or [""])[0]
            url = (qs.get("url") or [""])[0]
            exe = (qs.get("exe") or [""])[0]
            png = SITE_ICONS.get_png(site, domain=domain, url=url, exe=exe)
            if png:
                self._send_png(png)
            else:
                self._send_json(404, {"ok": False, "msg": "site icon not found"})
        elif path == "/icon-badged.png":
            qs = urllib.parse.parse_qs(parsed.query)
            exe = (qs.get("exe") or [""])[0]
            state_s = (qs.get("state") or ["playing"])[0].lower()
            try:
                pid = int((qs.get("pid") or ["0"])[0] or 0)
            except ValueError:
                pid = 0
            try:
                frame = int((qs.get("frame") or ["0"])[0] or 0)
            except ValueError:
                frame = 0
            png = ICONS.get_badged_png(exe, pid, playing=(state_s != "muted"), frame=frame)
            if png:
                self._send_png(png)
            else:
                self._send_json(404, {"ok": False, "msg": "icon not found"})
        elif path == "/icon.png":
            qs = urllib.parse.parse_qs(parsed.query)
            exe = (qs.get("exe") or [""])[0]
            try:
                pid = int((qs.get("pid") or ["0"])[0] or 0)
            except ValueError:
                pid = 0
            png = ICONS.get_png(exe, pid)
            if png:
                self._send_png(png)
            else:
                self._send_json(404, {"ok": False, "msg": "icon not found"})
        elif path == "/icon":
            qs = urllib.parse.parse_qs(parsed.query)
            exe = (qs.get("exe") or [""])[0]
            try:
                pid = int((qs.get("pid") or ["0"])[0] or 0)
            except ValueError:
                pid = 0
            data_url = ICONS.get_data_url(exe, pid)
            if data_url:
                self._send_json(200, {"ok": True, "exe": exe.lower(), "dataUrl": data_url})
            else:
                self._send_json(200, {"ok": False, "exe": exe.lower(), "dataUrl": None})
        else:
            self._send_json(404, {"ok": False, "msg": "not found"})

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        body = self._read_json()
        routes = {
            "/volume": "volume",
            "/mute": "mute",
            "/mute-all": "mute_all",
            "/focus": "focus",
            "/tab/jump": "tab_jump",
            "/tab/mute": "tab_mute",
            "/tab/close": "tab_close",
            "/open-mixer": "open_mixer",
            "/refresh": "refresh",
        }
        action = routes.get(path)
        if not action:
            self._send_json(404, {"ok": False, "msg": "not found"})
            return
        res = STATE.handle(action, body)
        self._send_json(200, res)


def already_running() -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.3)
    try:
        s.connect((HOST, PORT))
        return True
    except OSError:
        return False
    finally:
        s.close()


def main():
    global STATE
    if already_running():
        return
    STATE = BridgeState()
    gc.collect()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
