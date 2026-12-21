# <pecofence.type>streamable</pecofence.type>
# <pecofence.title>音频总控</pecofence.title>
# PecoFence 音频总控 & 浏览器发声标签直达工具
# 功能：
#   1. 显示系统主音量 + 所有应用的独立音量滑块与静音开关（比 Windows 音量合成器更细致）
#   2. 实时扫描所有主流浏览器（Chrome/Edge/Firefox/Brave/Vivaldi/Opera/Arc/360/QQ/夸克 等）的所有窗口
#   3. 列出每个正在播放音频或已静音的网页标签，点击一键直达该浏览器窗口并切换到该标签页
#   4. 支持一键直达并关闭该发声标签页（校验选中状态后发送 Ctrl+W）
#   5. 支持点击应用名一键切到对应应用窗口、实时电平指示、一键静音全部、打开系统音量合成器

import ctypes
import ctypes.wintypes as wt
import hashlib
import os
import queue
import re
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

# 零外部依赖：纯 Win32 QueryFullProcessImageNameW 替代 psutil

# 确保 stdout/stdin 使用 UTF-8
try:
    sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
    sys.stdin.reconfigure(encoding="utf-8")
except Exception:
    pass

# ---------------- Win32 / COM 基础 ----------------

ole32 = ctypes.windll.ole32
oleaut32 = ctypes.windll.oleaut32
user32 = ctypes.windll.user32
version_dll = ctypes.windll.version
kernel32 = ctypes.windll.kernel32

COINIT_MULTITHREADED = 0x0
CLSCTX_ALL = 23
CLSCTX_INPROC_SERVER = 1

SW_RESTORE = 9
SW_SHOW = 5
SW_MINIMIZE = 6
KEYEVENTF_KEYUP = 0x0002
VK_CONTROL = 0x11
VK_W = 0x57

UIA_TabItemControlTypeId = 50019
UIA_ButtonControlTypeId = 50000
UIA_ControlTypePropertyId = 30003
UIA_SelectionItemPatternId = 10010
UIA_InvokePatternId = 10000
TreeScope_Descendants = 4


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wt.DWORD),
        ("Data2", wt.WORD),
        ("Data3", wt.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    def __init__(self, s: str):
        u = uuid.UUID(s)
        super().__init__(
            u.time_low,
            u.time_mid,
            u.time_hi_version,
            (ctypes.c_ubyte * 8)(*u.bytes[8:]),
        )


class VARIANT_UNION(ctypes.Union):
    _fields_ = [
        ("lVal", ctypes.c_long),
        ("bstrVal", ctypes.c_void_p),
        ("llVal", ctypes.c_longlong),
    ]


class VARIANT(ctypes.Structure):
    _fields_ = [
        ("vt", wt.USHORT),
        ("wReserved1", wt.WORD),
        ("wReserved2", wt.WORD),
        ("wReserved3", wt.WORD),
        ("u", VARIANT_UNION),
    ]


class VS_FIXEDFILEINFO(ctypes.Structure):
    _fields_ = [("raw", ctypes.c_byte * 52)]


CLSID_MMDeviceEnumerator = GUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
IID_IMMDeviceEnumerator = GUID("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
IID_IAudioEndpointVolume = GUID("{5CDF2C82-841E-4546-9722-0CF74078229A}")
IID_IAudioSessionManager2 = GUID("{77AA99A0-1BD6-484F-8BC7-2C654C9A9B6F}")
IID_IAudioSessionControl2 = GUID("{BFB7FF88-7239-4FC9-8FA2-07C950BE9C6D}")
IID_ISimpleAudioVolume = GUID("{87CE5498-68D6-44E5-9215-6DA47EF883D8}")
IID_IAudioMeterInformation = GUID("{C02216F6-8C67-4B5B-9D00-D008E73E0064}")

CLSID_CUIAutomation = GUID("{FF48DBA4-60EF-4201-AA87-54103EEF594E}")
IID_IUIAutomation = GUID("{30CBE57D-D9D0-452A-AB13-7AC5AC4825EE}")
IID_IUIAutomationSelectionItemPattern = GUID("{A8EFA66A-0FDA-421A-9194-38021F3578EA}")
IID_IUIAutomationInvokePattern = GUID("{FB377FBE-8EA6-46D5-9C73-6499642D3059}")


def call_vt(ptr, idx: int, restype, *argtypes_and_vals):
    vt = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    argtypes = [ctypes.c_void_p] + [a[0] for a in argtypes_and_vals]
    args = [ptr] + [a[1] for a in argtypes_and_vals]
    return ctypes.WINFUNCTYPE(restype, *argtypes)(vt[idx])(*args)


def release(ptr) -> None:
    if ptr and getattr(ptr, "value", None):
        try:
            call_vt(ptr, 2, ctypes.c_ulong)
        except Exception:
            pass


def qi(ptr, iid: GUID) -> Optional[ctypes.c_void_p]:
    out = ctypes.c_void_p()
    try:
        hr = call_vt(
            ptr,
            0,
            ctypes.c_long,
            (ctypes.POINTER(GUID), ctypes.byref(iid)),
            (ctypes.POINTER(ctypes.c_void_p), ctypes.byref(out)),
        )
        return out if hr == 0 and out.value else None
    except Exception:
        return None


def bstr_to_str(bstr: ctypes.c_void_p) -> str:
    if not bstr or not bstr.value:
        return ""
    try:
        return ctypes.wstring_at(bstr)
    finally:
        oleaut32.SysFreeString(bstr)


# ---------------- 常量与映射 ----------------

BROWSER_NAMES = {
    "chrome.exe": "Chrome",
    "msedge.exe": "Edge",
    "brave.exe": "Brave",
    "vivaldi.exe": "Vivaldi",
    "opera.exe": "Opera",
    "opera_gx.exe": "Opera GX",
    "arc.exe": "Arc",
    "firefox.exe": "Firefox",
    "librewolf.exe": "LibreWolf",
    "waterfox.exe": "Waterfox",
    "floorp.exe": "Floorp",
    "thorium.exe": "Thorium",
    "chromium.exe": "Chromium",
    "cent.exe": "百分浏览器",
    "360chrome.exe": "360极速浏览器",
    "360chromex.exe": "360极速浏览器X",
    "360se.exe": "360安全浏览器",
    "qqbrowser.exe": "QQ浏览器",
    "quark.exe": "夸克",
    "sogouexplorer.exe": "搜狗浏览器",
    "liebao.exe": "猎豹浏览器",
    "yandex.exe": "Yandex",
    "bitbrowser.exe": "比特浏览器",
    "virtualbrowser.exe": "VirtualBrowser",
    "hubstudio.exe": "HubStudio",
    "imrun browser.exe": "ImRun",
}

# 不是浏览器、但可能使用 Chromium/Electron 窗口类的应用（排除 UIA 标签扫描，省 CPU）
NON_BROWSER_ELECTRON = {
    "alma.exe", "code.exe", "cursor.exe", "windsurf.exe",
    "weixin.exe", "wechat.exe", "qq.exe", "tim.exe", "dingtalk.exe", "feishu.exe", "lark.exe",
    "discord.exe", "telegram.exe", "slack.exe", "mira.exe", "kettu.exe", "ecopaste.exe",
    "steamwebhelper.exe", "obsidian.exe", "siyuan.exe", "myclash.exe", "clash.exe",
    "nvidia overlay.exe", "msedgewebview2.exe", "pecofence.exe", "magpie.exe",
}

FRIENDLY_APP_NAMES = {
    "qqmusic.exe": "QQ音乐",
    "cloudmusic.exe": "网易云音乐",
    "kugou.exe": "酷狗音乐",
    "kuwomusic.exe": "酷我音乐",
    "soda.exe": "汽水音乐",
    "spotify.exe": "Spotify",
    "bilibili.exe": "哔哩哔哩",
    "douyin.exe": "抖音",
    "weixin.exe": "微信",
    "wechat.exe": "微信",
    "qq.exe": "QQ",
    "tim.exe": "TIM",
    "dingtalk.exe": "钉钉",
    "feishu.exe": "飞书",
    "lark.exe": "Lark",
    "discord.exe": "Discord",
    "telegram.exe": "Telegram",
    "steam.exe": "Steam",
    "steamwebhelper.exe": "Steam 网页",
    "potplayermini64.exe": "PotPlayer",
    "potplayermini.exe": "PotPlayer",
    "vlc.exe": "VLC",
    "mpv.exe": "mpv",
    "wmplayer.exe": "Windows Media",
    "msedgewebview2.exe": "WebView2",
    "jianyingpro.exe": "剪映",
    "afterfx.exe": "After Effects",
    "premiere.exe": "Premiere",
    "obs64.exe": "OBS",
    "code.exe": "VS Code",
    "electron.exe": "Electron",
    "epicgameslauncher.exe": "Epic",
    "wegame.exe": "WeGame",
    "yuanshen.exe": "原神",
    "starrail.exe": "崩坏：星穹铁道",
    "zenlesszonezero.exe": "绝区零",
    **BROWSER_NAMES,
}

# 匹配浏览器标签末尾的音频状态（严格按末尾段匹配，防止标题误报）
PLAYING_MARKERS = re.compile(
    r"^(?:"
    r"音频正在播放|正在播放音频|正在播放声音|播放音频|"
    r"音訊播放中|正在播放音訊|"
    r"audio playing|playing audio|playing sound|"
    r"音声を再生中|音声再生中|"
    r"오디오 재생 중|"
    r"audio wird wiedergegeben|"
    r"lecture audio|"
    r"reproduciendo audio|"
    r"воспроизводится аудио|"
    r"🔊"
    r")$",
    re.IGNORECASE,
)

MUTED_MARKERS = re.compile(
    r"^(?:"
    r"音频已静音|静音标签页|已静音|标签页已静音|已将标签页静音|已静音此标签页|"
    r"网站已静音|声音已关闭|音频静音|已关闭声音|"
    r"音訊已靜音|已靜音|分頁已靜音|已將分頁靜音|"
    r"audio muted|tab muted|site muted|muted|"
    r"音声をミュート|ミュート中|"
    r"오디오 음소거|음소거됨"
    r"|🔇"
    r")$",
    re.IGNORECASE,
)

MEMORY_MARKER = re.compile(
    r"^(?:内存用量|記憶體用量|memory usage|high memory usage|メモリ使用量|메모리 사용량|speichernutzung)$",
    re.IGNORECASE,
)

MEMORY_SIZE_MARKER = re.compile(r"^\d+(?:[.,]\d+)?\s*(?:KB|MB|GB|B)$", re.IGNORECASE)

# 浏览器子标签“静音”按钮名称匹配（Edge 等部分浏览器提供）
TAB_MUTE_BTN_RE = re.compile(
    r"(静音|取消静音|mute|unmute|ミュート|음소거)",
    re.IGNORECASE,
)


def clean_text(text: str, max_len: int = 80) -> str:
    """清理外部文本（网页标题/窗口标题/程序名），防止破坏 PecoFence 行参数格式。"""
    if not text:
        return ""
    s = re.sub(r"[\r\n\t]+", " ", str(text))
    s = s.replace("|", "¦").replace("::", ": :")
    s = s.replace('"', "”").replace("'", "’")
    s = re.sub(r"\s{2,}", " ", s).strip()
    if len(s) > max_len:
        s = s[: max_len - 1] + "…"
    return s


def clean_tooltip(lines: List[str], max_len: int = 160) -> str:
    """构造多行 tooltip（用字面量 \\n 换行，PecoFence 会自动解析为多行提示）。"""
    parts = [clean_text(ln, 90) for ln in lines if ln]
    out = r"\n".join(parts)
    if len(out) > max_len:
        out = out[: max_len - 1] + "…"
    return out


def parse_tab_audio_state(raw_name: str) -> Tuple[Optional[str], str]:
    """
    解析浏览器 TabItem 的 Name，返回 (state, clean_title)：
      state: 'playing' | 'muted' | None
    Chromium 通常把状态放在末尾段，例如：
      "视频标题 - 音频正在播放"
      "视频标题 - 音频正在播放 - 内存用量 - 120 MB"
      "视频标题 - 内存用量 - 120 MB - 音频正在播放"
    Firefox 等有时在前缀或标题带 emoji。
    """
    if not raw_name:
        return None, ""
    parts = [p.strip() for p in re.split(r"\s+[-–—]\s+", raw_name.strip())]
    state: Optional[str] = None
    kept: List[str] = []

    # 从末尾剥离音频状态和内存用量标签
    idx = len(parts) - 1
    while idx >= 0:
        seg = parts[idx]
        if state is None and PLAYING_MARKERS.match(seg):
            state = "playing"
            idx -= 1
            continue
        if state is None and MUTED_MARKERS.match(seg):
            state = "muted"
            idx -= 1
            continue
        if MEMORY_SIZE_MARKER.match(seg) and idx >= 1 and MEMORY_MARKER.match(parts[idx - 1]):
            idx -= 2
            continue
        if MEMORY_MARKER.match(seg):
            idx -= 1
            continue
        break

    kept = parts[: idx + 1]
    title = " - ".join(kept).strip() or raw_name.strip()

    # 兼容极少数括号/尾部形式（如 "标题 (正在播放音频)"）
    if state is None:
        m = re.search(r"\s*[\(（]\s*(音频正在播放|正在播放音频|audio playing|playing audio)\s*[\)）]\s*$", title, re.IGNORECASE)
        if m:
            state = "playing"
            title = title[: m.start()].strip()
        else:
            m = re.search(r"\s*[\(（]\s*(音频已静音|audio muted|tab muted)\s*[\)）]\s*$", title, re.IGNORECASE)
            if m:
                state = "muted"
                title = title[: m.start()].strip()

    # 兼容 Firefox/部分浏览器使用喇叭符号开头或结尾
    if state is None:
        if "🔊" in raw_name:
            state = "playing"
            title = title.replace("🔊", "").strip()
        elif "🔇" in raw_name:
            state = "muted"
            title = title.replace("🔇", "").strip()

    return state, title


def make_tab_token(hwnd: int, raw_title: str) -> str:
    h = hashlib.md5(f"{hwnd}:{raw_title}".encode("utf-8", errors="ignore")).hexdigest()
    return h[:10]


# ---------------- 数据结构 ----------------

@dataclass
class AudioApp:
    key: str  # 唯一标识（'MASTER' 或 'pid:<pid>' / 'SYS'）
    pid: int
    exe: str
    name: str
    is_system: bool
    is_browser: bool
    state: int  # 0=inactive, 1=active, 2=expired
    volume: float
    muted: bool
    peak: float
    display_hint: str
    hwnd: Optional[int]
    window_title: str


@dataclass
class AudioTab:
    token: str
    hwnd: int
    pid: int
    exe: str
    browser: str
    win_index: int
    win_count: int
    tab_index: int
    title: str
    raw_name: str
    state: str  # 'playing' | 'muted'
    has_mute_btn: bool
    is_minimized: bool
    is_selected: bool


# ---------------- 文件描述缓存 ----------------

_file_desc_cache: Dict[str, str] = {}


def get_exe_description(exe_path: str) -> str:
    if not exe_path:
        return ""
    if exe_path in _file_desc_cache:
        return _file_desc_cache[exe_path]
    desc = ""
    try:
        handle = wt.DWORD()
        size = version_dll.GetFileVersionInfoSizeW(exe_path, ctypes.byref(handle))
        if size > 0:
            buf = ctypes.create_string_buffer(size)
            if version_dll.GetFileVersionInfoW(exe_path, 0, size, buf):
                ptr = ctypes.c_void_p()
                length = wt.UINT()
                if version_dll.VerQueryValueW(buf, r"\VarFileInfo\Translation", ctypes.byref(ptr), ctypes.byref(length)) and length.value >= 4:
                    lang, cp = ctypes.cast(ptr, ctypes.POINTER(wt.WORD * 2)).contents
                    sub = rf"\StringFileInfo\{lang:04x}{cp:04x}\FileDescription"
                    if version_dll.VerQueryValueW(buf, sub, ctypes.byref(ptr), ctypes.byref(length)) and length.value > 0:
                        desc = ctypes.wstring_at(ptr.value).strip()
                if not desc:
                    for sub in (
                        r"\StringFileInfo\080404b0\FileDescription",
                        r"\StringFileInfo\040904b0\FileDescription",
                    ):
                        if version_dll.VerQueryValueW(buf, sub, ctypes.byref(ptr), ctypes.byref(length)) and length.value > 0:
                            desc = ctypes.wstring_at(ptr.value).strip()
                            if desc:
                                break
    except Exception:
        pass
    _file_desc_cache[exe_path] = desc
    return desc


def friendly_app_name(exe_name: str, exe_path: str = "", display_name: str = "") -> str:
    low = (exe_name or "").lower()
    if low in FRIENDLY_APP_NAMES:
        return FRIENDLY_APP_NAMES[low]
    if display_name and not display_name.startswith("@"):
        return display_name
    desc = get_exe_description(exe_path)
    if desc and len(desc) <= 32:
        return desc
    if exe_name:
        return re.sub(r"\.exe$", "", exe_name, flags=re.IGNORECASE)
    return "未知应用"


# ---------------- Win32 窗口控制 ----------------

WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)


def get_window_text(hwnd: int) -> str:
    length = user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 2)
    user32.GetWindowTextW(hwnd, buf, length + 2)
    return buf.value


def get_window_class(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(128)
    user32.GetClassNameW(hwnd, buf, 128)
    return buf.value


kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
kernel32.OpenProcess.restype = ctypes.c_void_p
kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
kernel32.CloseHandle.restype = wt.BOOL
kernel32.QueryFullProcessImageNameW.argtypes = [ctypes.c_void_p, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
kernel32.QueryFullProcessImageNameW.restype = wt.BOOL
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def _pid_exe_path(pid: int) -> str:
    if pid <= 0:
        return ""
    h = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return ""
    try:
        size = wt.DWORD(1024)
        buf = ctypes.create_unicode_buffer(1024)
        if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return buf.value
        return ""
    finally:
        kernel32.CloseHandle(h)


def _pid_exe_name(pid: int) -> str:
    p = _pid_exe_path(pid)
    return os.path.basename(p) if p else ""


def get_window_pid(hwnd: int) -> int:
    pid = wt.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def force_foreground(hwnd: int) -> bool:
    """可靠地把任意后台/最小化窗口拉到前台。"""
    if not hwnd or not user32.IsWindow(hwnd):
        return False
    try:
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)
        else:
            user32.ShowWindow(hwnd, SW_SHOW)

        fg = user32.GetForegroundWindow()
        cur_tid = kernel32.GetCurrentThreadId()
        fg_tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
        tgt_tid = user32.GetWindowThreadProcessId(hwnd, None)

        attached_fg = False
        attached_tgt = False
        try:
            if fg_tid and fg_tid != cur_tid:
                attached_fg = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
            if tgt_tid and tgt_tid != cur_tid and tgt_tid != fg_tid:
                attached_tgt = bool(user32.AttachThreadInput(cur_tid, tgt_tid, True))
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
        finally:
            if attached_tgt:
                user32.AttachThreadInput(cur_tid, tgt_tid, False)
            if attached_fg:
                user32.AttachThreadInput(cur_tid, fg_tid, False)

        return user32.GetForegroundWindow() == hwnd or True
    except Exception:
        return False


def send_ctrl_w() -> None:
    user32.keybd_event(VK_CONTROL, 0, 0, 0)
    time.sleep(0.015)
    user32.keybd_event(VK_W, 0, 0, 0)
    time.sleep(0.02)
    user32.keybd_event(VK_W, 0, KEYEVENTF_KEYUP, 0)
    time.sleep(0.015)
    user32.keybd_event(VK_CONTROL, 0, KEYEVENTF_KEYUP, 0)


def collect_top_windows() -> Tuple[Dict[int, Tuple[int, str]], List[Tuple[int, int, str, str, bool]]]:
    """
    收集可见的顶级窗口：
      - pid_window: pid -> (hwnd, title)  (选标题非空、面积最大的主窗口)
      - browser_windows: [(hwnd, pid, exe_low, title, is_iconic), ...]
    """
    pid_best: Dict[int, Tuple[int, int, str]] = {}
    browser_windows: List[Tuple[int, int, str, str, bool]] = []
    proc_name_cache: Dict[int, str] = {}

    class RECT(ctypes.Structure):
        _fields_ = [("l", wt.LONG), ("t", wt.LONG), ("r", wt.LONG), ("b", wt.LONG)]

    def cb(hwnd, _lp):
        try:
            if not user32.IsWindowVisible(hwnd):
                return True
            title = get_window_text(hwnd)
            if not title:
                return True
            pid = get_window_pid(hwnd)
            if pid <= 0:
                return True
            pname = proc_name_cache.get(pid)
            if pname is None:
                pname = _pid_exe_name(pid).lower()
                proc_name_cache[pid] = pname
            if not pname:
                return True

            rect = RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(rect))
            area = max(0, rect.r - rect.l) * max(0, rect.b - rect.t)
            iconic = bool(user32.IsIconic(hwnd))
            if iconic:
                area = max(area, 10000)

            prev = pid_best.get(pid)
            if prev is None or area > prev[0]:
                pid_best[pid] = (area, hwnd, title)

            if pname not in NON_BROWSER_ELECTRON:
                cls = get_window_class(hwnd)
                is_known_browser = pname in BROWSER_NAMES or "browser" in pname
                is_browser_cls = cls in ("Chrome_WidgetWin_1", "MozillaWindowClass", "Chrome_WidgetWin_2")
                if is_known_browser and (is_browser_cls or "Widget" in cls or "Browser" in cls or "Frame" in cls):
                    browser_windows.append((hwnd, pid, pname, title, iconic))
        except Exception:
            pass
        return True

    user32.EnumWindows(WNDENUMPROC(cb), 0)
    return {p: (h, t) for p, (_, h, t) in pid_best.items()}, browser_windows


# ---------------- Core Audio (WASAPI) ----------------

class CoreAudioController:
    def __init__(self):
        self.enum = ctypes.c_void_p()
        hr = ole32.CoCreateInstance(
            ctypes.byref(CLSID_MMDeviceEnumerator),
            None,
            CLSCTX_INPROC_SERVER,
            ctypes.byref(IID_IMMDeviceEnumerator),
            ctypes.byref(self.enum),
        )
        if hr != 0:
            self.enum = ctypes.c_void_p()

    def close(self):
        release(self.enum)
        self.enum = ctypes.c_void_p()

    def _get_default_device(self) -> Optional[ctypes.c_void_p]:
        if not self.enum.value:
            return None
        dev = ctypes.c_void_p()
        # eRender=0, eConsole=0
        hr = call_vt(
            self.enum,
            4,
            ctypes.c_long,
            (ctypes.c_int, 0),
            (ctypes.c_int, 0),
            (ctypes.POINTER(ctypes.c_void_p), ctypes.byref(dev)),
        )
        return dev if hr == 0 and dev.value else None

    def _activate(self, dev, iid: GUID) -> Optional[ctypes.c_void_p]:
        out = ctypes.c_void_p()
        hr = call_vt(
            dev,
            3,
            ctypes.c_long,
            (ctypes.POINTER(GUID), ctypes.byref(iid)),
            (ctypes.c_uint, CLSCTX_ALL),
            (ctypes.c_void_p, None),
            (ctypes.POINTER(ctypes.c_void_p), ctypes.byref(out)),
        )
        return out if hr == 0 and out.value else None

    def read_all(self, pid_windows: Dict[int, Tuple[int, str]]) -> Tuple[Optional[AudioApp], List[AudioApp]]:
        master: Optional[AudioApp] = None
        apps: List[AudioApp] = []
        dev = self._get_default_device()
        if not dev:
            return None, []
        try:
            # 1) 系统主音量 + 电平
            epv = self._activate(dev, IID_IAudioEndpointVolume)
            m_peak = 0.0
            meter = self._activate(dev, IID_IAudioMeterInformation)
            if meter:
                p = ctypes.c_float()
                if call_vt(meter, 3, ctypes.c_long, (ctypes.POINTER(ctypes.c_float), ctypes.byref(p))) == 0:
                    m_peak = max(0.0, min(1.0, float(p.value)))
                release(meter)

            if epv:
                vol = ctypes.c_float()
                muted = wt.BOOL()
                call_vt(epv, 9, ctypes.c_long, (ctypes.POINTER(ctypes.c_float), ctypes.byref(vol)))
                call_vt(epv, 15, ctypes.c_long, (ctypes.POINTER(wt.BOOL), ctypes.byref(muted)))
                master = AudioApp(
                    key="MASTER",
                    pid=0,
                    exe="",
                    name="系统声音",
                    is_system=True,
                    is_browser=False,
                    state=1 if m_peak > 0.002 else 0,
                    volume=max(0.0, min(1.0, float(vol.value))),
                    muted=bool(muted.value),
                    peak=m_peak,
                    display_hint="",
                    hwnd=None,
                    window_title="",
                )
                release(epv)

            # 2) 所有应用会话
            mgr = self._activate(dev, IID_IAudioSessionManager2)
            if not mgr:
                return master, apps
            sen = ctypes.c_void_p()
            hr = call_vt(mgr, 5, ctypes.c_long, (ctypes.POINTER(ctypes.c_void_p), ctypes.byref(sen)))
            if hr != 0 or not sen.value:
                release(mgr)
                return master, apps

            count = ctypes.c_int()
            call_vt(sen, 3, ctypes.c_long, (ctypes.POINTER(ctypes.c_int), ctypes.byref(count)))

            # 同一个应用（如 Chrome 子进程或 Steam）可能有多个音频会话，按 exe/pid 合并显示
            grouped: Dict[str, AudioApp] = {}
            for i in range(max(0, count.value)):
                ctl = ctypes.c_void_p()
                if call_vt(sen, 4, ctypes.c_long, (ctypes.c_int, i), (ctypes.POINTER(ctypes.c_void_p), ctypes.byref(ctl))) != 0 or not ctl.value:
                    continue
                try:
                    state = ctypes.c_int()
                    call_vt(ctl, 3, ctypes.c_long, (ctypes.POINTER(ctypes.c_int), ctypes.byref(state)))
                    if state.value == 2:  # Expired
                        continue

                    dn_ptr = ctypes.c_wchar_p()
                    call_vt(ctl, 4, ctypes.c_long, (ctypes.POINTER(ctypes.c_wchar_p), ctypes.byref(dn_ptr)))
                    dn = dn_ptr.value or ""
                    if dn_ptr.value:
                        ole32.CoTaskMemFree(dn_ptr)

                    ctl2 = qi(ctl, IID_IAudioSessionControl2)
                    pid = 0
                    is_sys = False
                    if ctl2:
                        p_val = wt.DWORD()
                        if call_vt(ctl2, 14, ctypes.c_long, (ctypes.POINTER(wt.DWORD), ctypes.byref(p_val))) == 0:
                            pid = int(p_val.value)
                        is_sys = call_vt(ctl2, 15, ctypes.c_long) == 0
                        release(ctl2)

                    sav = qi(ctl, IID_ISimpleAudioVolume)
                    vol_f = 1.0
                    muted_b = False
                    if sav:
                        v = ctypes.c_float()
                        m = wt.BOOL()
                        if call_vt(sav, 4, ctypes.c_long, (ctypes.POINTER(ctypes.c_float), ctypes.byref(v))) == 0:
                            vol_f = max(0.0, min(1.0, float(v.value)))
                        if call_vt(sav, 6, ctypes.c_long, (ctypes.POINTER(wt.BOOL), ctypes.byref(m))) == 0:
                            muted_b = bool(m.value)
                        release(sav)

                    am = qi(ctl, IID_IAudioMeterInformation)
                    peak_f = 0.0
                    if am:
                        pk = ctypes.c_float()
                        if call_vt(am, 3, ctypes.c_long, (ctypes.POINTER(ctypes.c_float), ctypes.byref(pk))) == 0:
                            peak_f = max(0.0, min(1.0, float(pk.value)))
                        release(am)

                    if is_sys or pid == 0:
                        key = "SYS"
                        exe = "SYSTEM"
                        name = "系统提示音"
                        exe_path = ""
                        win_info = None
                    else:
                        exe_path = _pid_exe_path(pid)
                        exe = os.path.basename(exe_path) if exe_path else ""
                        if not exe:
                            if state.value != 1:
                                continue
                            exe = f"pid-{pid}"
                        exe_low = exe.lower()
                        # 合并同浏览器/同程序多个会话（按 exe_low 分组，方便统一调音量/静音）
                        key = f"exe:{exe_low}"
                        name = friendly_app_name(exe, exe_path, dn)
                        win_info = pid_windows.get(pid)
                        if not win_info:
                            # 尝试找同 exe 名的主窗口（如 chrome 子进程 / steamwebhelper）
                            target_exes = {exe_low}
                            if exe_low == "steamwebhelper.exe":
                                target_exes.add("steam.exe")
                            for wpid, wdata in pid_windows.items():
                                if _pid_exe_name(wpid).lower() in target_exes:
                                    win_info = wdata
                                    break

                    prev = grouped.get(key)
                    if prev is None:
                        grouped[key] = AudioApp(
                            key=key,
                            pid=pid,
                            exe=exe,
                            name=name,
                            is_system=is_sys or pid == 0,
                            is_browser=exe.lower() in BROWSER_NAMES,
                            state=int(state.value),
                            volume=vol_f,
                            muted=muted_b,
                            peak=peak_f,
                            display_hint=dn,
                            hwnd=win_info[0] if win_info else None,
                            window_title=win_info[1] if win_info else "",
                        )
                    else:
                        prev.state = max(prev.state, int(state.value))
                        prev.peak = max(prev.peak, peak_f)
                        # 如果任意会话活跃，以活跃会话音量为主
                        if state.value == 1:
                            prev.volume = vol_f
                            prev.muted = muted_b
                        else:
                            prev.muted = prev.muted and muted_b
                        if not prev.hwnd and win_info:
                            prev.hwnd, prev.window_title = win_info
                finally:
                    release(ctl)

            release(sen)
            release(mgr)
            apps = list(grouped.values())
        finally:
            release(dev)
        return master, apps

    def _default_devices(self) -> List[ctypes.c_void_p]:
        """返回去重后的 eConsole / eMultimedia / eCommunications 默认渲染设备列表（调用方负责 release）。"""
        devices: List[ctypes.c_void_p] = []
        seen_ids = set()
        for role in (0, 1, 2):
            rdev = ctypes.c_void_p()
            hr_d = call_vt(
                self.enum,
                4,
                ctypes.c_long,
                (ctypes.c_int, 0),
                (ctypes.c_int, role),
                (ctypes.POINTER(ctypes.c_void_p), ctypes.byref(rdev)),
            )
            if hr_d != 0 or not rdev.value:
                continue
            id_ptr = ctypes.c_wchar_p()
            did = None
            if call_vt(rdev, 5, ctypes.c_long, (ctypes.POINTER(ctypes.c_wchar_p), ctypes.byref(id_ptr))) == 0 and id_ptr.value:
                did = id_ptr.value
                ole32.CoTaskMemFree(id_ptr)
            if did and did in seen_ids:
                release(rdev)
                continue
            if did:
                seen_ids.add(did)
            devices.append(rdev)
        return devices

    def _for_each_matching_session(self, key: str, fn) -> bool:
        dev = self._get_default_device()
        if not dev:
            return False
        hit = False
        try:
            if key == "MASTER":
                # 覆盖 eConsole / eMultimedia / eCommunications 三个默认角色（按设备 ID 去重），
                # 确保耳机、桌面应用与通讯软件的声音都能一并静音/恢复
                for rdev in self._default_devices():
                    try:
                        epv = self._activate(rdev, IID_IAudioEndpointVolume)
                        if epv:
                            try:
                                if fn("master", epv):
                                    hit = True
                            finally:
                                release(epv)
                    finally:
                        release(rdev)
                return hit

            mgr = self._activate(dev, IID_IAudioSessionManager2)
            if not mgr:
                return False
            sen = ctypes.c_void_p()
            if call_vt(mgr, 5, ctypes.c_long, (ctypes.POINTER(ctypes.c_void_p), ctypes.byref(sen))) != 0 or not sen.value:
                release(mgr)
                return False

            count = ctypes.c_int()
            call_vt(sen, 3, ctypes.c_long, (ctypes.POINTER(ctypes.c_int), ctypes.byref(count)))

            target_exe = key[4:].lower() if key.startswith("exe:") else None
            for i in range(max(0, count.value)):
                ctl = ctypes.c_void_p()
                if call_vt(sen, 4, ctypes.c_long, (ctypes.c_int, i), (ctypes.POINTER(ctypes.c_void_p), ctypes.byref(ctl))) != 0 or not ctl.value:
                    continue
                try:
                    ctl2 = qi(ctl, IID_IAudioSessionControl2)
                    pid = 0
                    is_sys = False
                    if ctl2:
                        pv = wt.DWORD()
                        if call_vt(ctl2, 14, ctypes.c_long, (ctypes.POINTER(wt.DWORD), ctypes.byref(pv))) == 0:
                            pid = int(pv.value)
                        is_sys = call_vt(ctl2, 15, ctypes.c_long) == 0
                        release(ctl2)

                    matched = False
                    if key == "ALL_APPS" and not is_sys and pid != 0:
                        matched = True
                    elif key == "SYS" and (is_sys or pid == 0):
                        matched = True
                    elif target_exe and pid != 0 and not is_sys:
                        if _pid_exe_name(pid).lower() == target_exe:
                            matched = True

                    if matched:
                        sav = qi(ctl, IID_ISimpleAudioVolume)
                        if sav:
                            try:
                                if fn("session", sav):
                                    hit = True
                            finally:
                                release(sav)
                finally:
                    release(ctl)

            release(sen)
            release(mgr)
        finally:
            release(dev)
        return hit

    def set_volume(self, key: str, vol: float) -> bool:
        vol = max(0.0, min(1.0, float(vol)))

        def _apply(kind, obj):
            if kind == "master":
                hr = call_vt(obj, 7, ctypes.c_long, (ctypes.c_float, vol), (ctypes.c_void_p, None))
            else:
                hr = call_vt(obj, 3, ctypes.c_long, (ctypes.c_float, vol), (ctypes.c_void_p, None))
            return hr in (0, 1)

        return self._for_each_matching_session(key, _apply)

    def set_mute(self, key: str, muted: bool) -> bool:
        m = wt.BOOL(1 if muted else 0)

        def _apply(kind, obj):
            if kind == "master":
                hr = call_vt(obj, 14, ctypes.c_long, (wt.BOOL, m), (ctypes.c_void_p, None))
            else:
                hr = call_vt(obj, 5, ctypes.c_long, (wt.BOOL, m), (ctypes.c_void_p, None))
            return hr in (0, 1)

        return self._for_each_matching_session(key, _apply)

    def _session_key(self, ctl) -> str:
        ctl2 = qi(ctl, IID_IAudioSessionControl2)
        pid = 0
        is_sys = False
        if ctl2:
            pv = wt.DWORD()
            if call_vt(ctl2, 14, ctypes.c_long, (ctypes.POINTER(wt.DWORD), ctypes.byref(pv))) == 0:
                pid = int(pv.value)
            is_sys = call_vt(ctl2, 15, ctypes.c_long) == 0
            release(ctl2)
        if is_sys or pid == 0:
            return "SYS"
        exe = _pid_exe_name(pid)
        if not exe:
            return f"exe:pid-{pid}"
        return f"exe:{exe.lower()}"

    def mute_unmuted_sessions(self, excluded_keys: Optional[set] = None) -> set:
        """静音所有默认输出设备上当前未静音的音频会话（含系统提示音），返回本次新静音的会话 key 集合。"""
        excluded = excluded_keys or set()
        newly_muted = set()
        for rdev in self._default_devices():
            try:
                mgr = self._activate(rdev, IID_IAudioSessionManager2)
                if not mgr:
                    continue
                sen = ctypes.c_void_p()
                if call_vt(mgr, 5, ctypes.c_long, (ctypes.POINTER(ctypes.c_void_p), ctypes.byref(sen))) != 0 or not sen.value:
                    release(mgr)
                    continue
                try:
                    count = ctypes.c_int()
                    call_vt(sen, 3, ctypes.c_long, (ctypes.POINTER(ctypes.c_int), ctypes.byref(count)))
                    for i in range(max(0, count.value)):
                        ctl = ctypes.c_void_p()
                        if call_vt(sen, 4, ctypes.c_long, (ctypes.c_int, i), (ctypes.POINTER(ctypes.c_void_p), ctypes.byref(ctl))) != 0 or not ctl.value:
                            continue
                        try:
                            state = ctypes.c_int()
                            call_vt(ctl, 3, ctypes.c_long, (ctypes.POINTER(ctypes.c_int), ctypes.byref(state)))
                            if state.value == 2:  # Expired
                                continue
                            skey = self._session_key(ctl)
                            if skey in excluded:
                                continue
                            sav = qi(ctl, IID_ISimpleAudioVolume)
                            if sav:
                                try:
                                    mv = wt.BOOL()
                                    if call_vt(sav, 6, ctypes.c_long, (ctypes.POINTER(wt.BOOL), ctypes.byref(mv))) == 0 and not mv.value:
                                        hr = call_vt(sav, 5, ctypes.c_long, (wt.BOOL, wt.BOOL(1)), (ctypes.c_void_p, None))
                                        if hr in (0, 1):
                                            newly_muted.add(skey)
                                finally:
                                    release(sav)
                        finally:
                            release(ctl)
                finally:
                    release(sen)
                    release(mgr)
            finally:
                release(rdev)
        return newly_muted

    def unmute_session_keys(self, keys: set) -> bool:
        """恢复指定 key 集合对应的音频会话静音状态。"""
        if not keys:
            return False
        hit = False
        for rdev in self._default_devices():
            try:
                mgr = self._activate(rdev, IID_IAudioSessionManager2)
                if not mgr:
                    continue
                sen = ctypes.c_void_p()
                if call_vt(mgr, 5, ctypes.c_long, (ctypes.POINTER(ctypes.c_void_p), ctypes.byref(sen))) != 0 or not sen.value:
                    release(mgr)
                    continue
                try:
                    count = ctypes.c_int()
                    call_vt(sen, 3, ctypes.c_long, (ctypes.POINTER(ctypes.c_int), ctypes.byref(count)))
                    for i in range(max(0, count.value)):
                        ctl = ctypes.c_void_p()
                        if call_vt(sen, 4, ctypes.c_long, (ctypes.c_int, i), (ctypes.POINTER(ctypes.c_void_p), ctypes.byref(ctl))) != 0 or not ctl.value:
                            continue
                        try:
                            skey = self._session_key(ctl)
                            if skey not in keys:
                                continue
                            sav = qi(ctl, IID_ISimpleAudioVolume)
                            if sav:
                                try:
                                    hr = call_vt(sav, 5, ctypes.c_long, (wt.BOOL, wt.BOOL(0)), (ctypes.c_void_p, None))
                                    if hr in (0, 1):
                                        hit = True
                                finally:
                                    release(sav)
                        finally:
                            release(ctl)
                finally:
                    release(sen)
                    release(mgr)
            finally:
                release(rdev)
        return hit


# ---------------- UI Automation 浏览器标签 ----------------

class BrowserTabScanner:
    def __init__(self):
        self.uia = ctypes.c_void_p()
        hr = ole32.CoCreateInstance(
            ctypes.byref(CLSID_CUIAutomation),
            None,
            CLSCTX_INPROC_SERVER,
            ctypes.byref(IID_IUIAutomation),
            ctypes.byref(self.uia),
        )
        self.tab_cond = ctypes.c_void_p()
        self.btn_cond = ctypes.c_void_p()
        if hr == 0 and self.uia.value:
            v_tab = VARIANT()
            v_tab.vt = 3  # VT_I4
            v_tab.u.lVal = UIA_TabItemControlTypeId
            call_vt(
                self.uia,
                23,
                ctypes.c_long,
                (ctypes.c_int, UIA_ControlTypePropertyId),
                (VARIANT, v_tab),
                (ctypes.POINTER(ctypes.c_void_p), ctypes.byref(self.tab_cond)),
            )
            v_btn = VARIANT()
            v_btn.vt = 3
            v_btn.u.lVal = UIA_ButtonControlTypeId
            call_vt(
                self.uia,
                23,
                ctypes.c_long,
                (ctypes.c_int, UIA_ControlTypePropertyId),
                (VARIANT, v_btn),
                (ctypes.POINTER(ctypes.c_void_p), ctypes.byref(self.btn_cond)),
            )

    def close(self):
        release(self.btn_cond)
        release(self.tab_cond)
        release(self.uia)
        self.btn_cond = ctypes.c_void_p()
        self.tab_cond = ctypes.c_void_p()
        self.uia = ctypes.c_void_p()

    def _get_name(self, el) -> str:
        b = ctypes.c_void_p()
        if call_vt(el, 23, ctypes.c_long, (ctypes.POINTER(ctypes.c_void_p), ctypes.byref(b))) == 0:
            return bstr_to_str(b)
        return ""

    def _is_selected(self, el) -> bool:
        pat = ctypes.c_void_p()
        if call_vt(el, 16, ctypes.c_long, (ctypes.c_int, UIA_SelectionItemPatternId), (ctypes.POINTER(ctypes.c_void_p), ctypes.byref(pat))) != 0 or not pat.value:
            return False
        sel = qi(pat, IID_IUIAutomationSelectionItemPattern)
        release(pat)
        if not sel:
            return False
        b = wt.BOOL()
        ok = call_vt(sel, 6, ctypes.c_long, (ctypes.POINTER(wt.BOOL), ctypes.byref(b))) == 0 and bool(b.value)
        release(sel)
        return ok

    def _select_tab(self, el) -> bool:
        pat = ctypes.c_void_p()
        if call_vt(el, 16, ctypes.c_long, (ctypes.c_int, UIA_SelectionItemPatternId), (ctypes.POINTER(ctypes.c_void_p), ctypes.byref(pat))) != 0 or not pat.value:
            return False
        sel = qi(pat, IID_IUIAutomationSelectionItemPattern)
        release(pat)
        if not sel:
            return False
        hr = call_vt(sel, 3, ctypes.c_long)  # Select()
        release(sel)
        return hr == 0

    def _find_mute_button(self, tab_el) -> Optional[ctypes.c_void_p]:
        if not self.btn_cond.value:
            return None
        arr = ctypes.c_void_p()
        if call_vt(tab_el, 6, ctypes.c_long, (ctypes.c_int, TreeScope_Descendants), (ctypes.c_void_p, self.btn_cond), (ctypes.POINTER(ctypes.c_void_p), ctypes.byref(arr))) != 0 or not arr.value:
            return None
        try:
            n = ctypes.c_int()
            call_vt(arr, 3, ctypes.c_long, (ctypes.POINTER(ctypes.c_int), ctypes.byref(n)))
            for i in range(n.value):
                btn = ctypes.c_void_p()
                if call_vt(arr, 4, ctypes.c_long, (ctypes.c_int, i), (ctypes.POINTER(ctypes.c_void_p), ctypes.byref(btn))) != 0 or not btn.value:
                    continue
                nm = self._get_name(btn)
                if nm and TAB_MUTE_BTN_RE.search(nm):
                    return btn
                release(btn)
        finally:
            release(arr)
        return None

    def scan(self, browser_windows: List[Tuple[int, int, str, str, bool]]) -> Tuple[List[AudioTab], int, int]:
        """扫描所有浏览器窗口，返回 (audio_tabs, win_count, total_tab_count)。"""
        if not self.uia.value or not self.tab_cond.value:
            return [], 0, 0

        # 按浏览器类型统计窗口数量，方便多开时标出 窗口1 / 窗口2
        by_browser: Dict[str, List[Tuple[int, int, str, str, bool]]] = {}
        for item in browser_windows:
            by_browser.setdefault(item[2], []).append(item)

        tabs: List[AudioTab] = []
        total_tabs = 0
        scanned_wins = 0

        for exe_low, wlist in by_browser.items():
            # 按 hwnd 排序保持窗口编号稳定
            wlist.sort(key=lambda x: x[0])
            b_name = BROWSER_NAMES.get(exe_low) or re.sub(r"\.exe$", "", exe_low, flags=re.IGNORECASE).title()
            win_count = len(wlist)

            for w_idx, (hwnd, pid, _, _wtitle, iconic) in enumerate(wlist, 1):
                el = ctypes.c_void_p()
                if call_vt(self.uia, 6, ctypes.c_long, (wt.HWND, hwnd), (ctypes.POINTER(ctypes.c_void_p), ctypes.byref(el))) != 0 or not el.value:
                    continue
                arr = ctypes.c_void_p()
                try:
                    if call_vt(el, 6, ctypes.c_long, (ctypes.c_int, TreeScope_Descendants), (ctypes.c_void_p, self.tab_cond), (ctypes.POINTER(ctypes.c_void_p), ctypes.byref(arr))) != 0 or not arr.value:
                        continue
                    n = ctypes.c_int()
                    call_vt(arr, 3, ctypes.c_long, (ctypes.POINTER(ctypes.c_int), ctypes.byref(n)))
                    if n.value > 0:
                        scanned_wins += 1
                    total_tabs += max(0, n.value)
                    for i in range(max(0, n.value)):
                        tab = ctypes.c_void_p()
                        if call_vt(arr, 4, ctypes.c_long, (ctypes.c_int, i), (ctypes.POINTER(ctypes.c_void_p), ctypes.byref(tab))) != 0 or not tab.value:
                            continue
                        try:
                            raw = self._get_name(tab)
                            state, title = parse_tab_audio_state(raw)
                            if state is not None:
                                mute_btn = self._find_mute_button(tab)
                                has_mute = mute_btn is not None
                                if mute_btn:
                                    release(mute_btn)
                                tabs.append(
                                    AudioTab(
                                        token=make_tab_token(hwnd, title),
                                        hwnd=hwnd,
                                        pid=pid,
                                        exe=exe_low,
                                        browser=b_name,
                                        win_index=w_idx,
                                        win_count=win_count,
                                        tab_index=i,
                                        title=title,
                                        raw_name=raw,
                                        state=state,
                                        has_mute_btn=has_mute,
                                        is_minimized=iconic,
                                        is_selected=self._is_selected(tab),
                                    )
                                )
                        finally:
                            release(tab)
                finally:
                    release(arr)
                    release(el)

        # 正在播放排在已静音前面，同一浏览器聚在一起
        tabs.sort(key=lambda t: (0 if t.state == "playing" else 1, t.browser, t.win_index, t.tab_index))
        return tabs, scanned_wins, total_tabs

    def _find_live_tab(self, info: AudioTab) -> Optional[ctypes.c_void_p]:
        if not self.uia.value or not user32.IsWindow(info.hwnd):
            return None
        el = ctypes.c_void_p()
        if call_vt(self.uia, 6, ctypes.c_long, (wt.HWND, info.hwnd), (ctypes.POINTER(ctypes.c_void_p), ctypes.byref(el))) != 0 or not el.value:
            return None
        arr = ctypes.c_void_p()
        try:
            if call_vt(el, 6, ctypes.c_long, (ctypes.c_int, TreeScope_Descendants), (ctypes.c_void_p, self.tab_cond), (ctypes.POINTER(ctypes.c_void_p), ctypes.byref(arr))) != 0 or not arr.value:
                return None
            n = ctypes.c_int()
            call_vt(arr, 3, ctypes.c_long, (ctypes.POINTER(ctypes.c_int), ctypes.byref(n)))
            best_tab = None
            best_score = -1
            for i in range(max(0, n.value)):
                tab = ctypes.c_void_p()
                if call_vt(arr, 4, ctypes.c_long, (ctypes.c_int, i), (ctypes.POINTER(ctypes.c_void_p), ctypes.byref(tab))) != 0 or not tab.value:
                    continue
                raw = self._get_name(tab)
                state, title = parse_tab_audio_state(raw)
                same_raw = bool(info.raw_name and raw == info.raw_name)
                same_title = bool(info.title and title == info.title)
                same_state = bool(info.state and state == info.state)
                same_idx = i == info.tab_index
                fuzzy_title = bool(info.title and title and (info.title[:16] in title or title[:16] in info.title))

                score = -1
                if same_raw and same_idx:
                    if best_tab:
                        release(best_tab)
                    return tab
                elif same_raw:
                    score = 90
                elif same_state and same_title and same_idx:
                    score = 80
                elif same_state and same_title:
                    score = 70
                elif same_state and same_idx and fuzzy_title:
                    score = 55
                elif state is not None and same_title and same_idx:
                    score = 45
                elif state is not None and same_title:
                    score = 40
                elif same_idx and same_title:
                    score = 30
                elif same_idx and fuzzy_title:
                    score = 20
                elif same_title:
                    score = 10

                if score > best_score:
                    if best_tab:
                        release(best_tab)
                    best_tab = tab
                    best_score = score
                    continue
                release(tab)
            return best_tab
        finally:
            release(arr)
            release(el)

    def jump_to_tab(self, info: AudioTab) -> bool:
        if not user32.IsWindow(info.hwnd):
            return False
        force_foreground(info.hwnd)
        time.sleep(0.05)
        tab = self._find_live_tab(info)
        if not tab:
            return False
        try:
            ok = self._select_tab(tab)
            # 再次确保浏览器窗口在前台
            force_foreground(info.hwnd)
            return ok
        finally:
            release(tab)

    def toggle_tab_mute(self, info: AudioTab) -> Optional[bool]:
        """如果浏览器支持标签页级静音按钮（如 Edge），直接点击；否则返回 None。"""
        tab = self._find_live_tab(info)
        if not tab:
            return None
        try:
            btn = self._find_mute_button(tab)
            if not btn:
                return None
            try:
                pat = ctypes.c_void_p()
                if call_vt(btn, 16, ctypes.c_long, (ctypes.c_int, UIA_InvokePatternId), (ctypes.POINTER(ctypes.c_void_p), ctypes.byref(pat))) != 0 or not pat.value:
                    return None
                inv = qi(pat, IID_IUIAutomationInvokePattern)
                release(pat)
                if not inv:
                    return None
                hr = call_vt(inv, 3, ctypes.c_long)
                release(inv)
                return hr == 0
            finally:
                release(btn)
        finally:
            release(tab)

    def close_tab(self, info: AudioTab) -> bool:
        """直达目标标签页，确认选中且标题匹配后再发送 Ctrl+W 关闭。"""
        if not user32.IsWindow(info.hwnd):
            return False
        force_foreground(info.hwnd)
        time.sleep(0.06)
        tab = self._find_live_tab(info)
        if not tab:
            return False
        try:
            self._select_tab(tab)
            time.sleep(0.08)
            force_foreground(info.hwnd)
            time.sleep(0.04)
            if not self._is_selected(tab):
                return False
            raw = self._get_name(tab)
            _, cur_title = parse_tab_audio_state(raw)
            if cur_title != info.title and info.title[:16] not in cur_title:
                return False
        finally:
            release(tab)
        if user32.GetForegroundWindow() != info.hwnd:
            return False
        send_ctrl_w()
        return True


# ---------------- 渲染 ----------------

def fmt_pct(v: float) -> str:
    return f"{int(round(max(0.0, min(1.0, v)) * 100))}"


def peak_dot(peak: float, state: int, muted: bool) -> Tuple[str, str]:
    if muted:
        return "○", "gray"
    if peak > 0.002:
        return "●", "green"
    if state == 1:
        return "●", "blue"
    return "○", "gray"


def render(
    master: Optional[AudioApp],
    apps: List[AudioApp],
    tabs: List[AudioTab],
    only_active: bool,
    scanned_wins: int,
    total_tabs: int,
    flash_msg: str,
) -> str:
    lines: List[str] = ["~~~"]

    # 统计正在发声的应用与标签
    playing_tabs = [t for t in tabs if t.state == "playing"]
    tab_counts_by_exe: Dict[str, int] = {}
    for t in playing_tabs:
        tab_counts_by_exe[t.exe] = tab_counts_by_exe.get(t.exe, 0) + 1

    active_apps = [a for a in apps if a.peak > 0.002 or a.state == 1 or tab_counts_by_exe.get(a.exe.lower(), 0) > 0]
    active_count = len(playing_tabs) + sum(1 for a in active_apps if not a.is_browser)

    # 顶部固定工具栏
    status_txt = f"发声 {active_count}" if active_count > 0 else "当前安静"
    status_color = "green" if active_count > 0 else "gray"
    scan_tip = clean_text(f"已扫描 {scanned_wins} 个浏览器窗口，共 {total_tabs} 个标签页")
    filter_label = "仅发声" if only_active else "全部"
    filter_tip = "当前仅显示发声中应用，点击切换为全部" if only_active else "当前显示全部音频应用，点击切换为仅发声"

    lines.append(
        f":: {status_txt} | color={status_color} bold=true fill=true tooltip=\"{scan_tip}\" "
        f":: {filter_label} | action=toggle_filter checked={'true' if only_active else 'false'} tooltip=\"{filter_tip}\" "
        f":: ↻ | action=refresh width=24 align=center tooltip=\"立即刷新音频与应用标签\""
    )

    if flash_msg:
        lines.append(f"{clean_text(flash_msg, 60)} | color=blue")

    # 系统主音量（类似 Windows 音量合成器）
    if master:
        m_icon = "🔇" if master.muted else "🔊"
        m_tip = "取消系统静音" if master.muted else "静音系统声音"
        m_dot, m_dot_color = peak_dot(master.peak, master.state, master.muted)
        lines.append(
            f":: {m_icon} | action=mute:MASTER checked={'true' if master.muted else 'false'} width=26 align=center tooltip=\"{m_tip}\" "
            f":: 系统声音 | action=open_mixer width=88 bold=true tooltip=\"系统主音量 · 实时电平 {fmt_pct(master.peak)}%（点击打开系统音量合成器）\" "
            f":: {m_dot} | color={m_dot_color} width=12 align=center tooltip=\"实时电平 {fmt_pct(master.peak)}%\" "
            f":: slider | slider={master.volume:.4f} action=vol:MASTER fill=true tooltip=\"拖动调节系统主音量\" "
            f":: {fmt_pct(master.volume)} | width=28 align=right color={'gray' if master.muted else 'blue'}"
        )

    # 固定头部，下面内容可滚动
    lines.append("---")
    lines.append("scroll | hidden=true pane=audio_list")

    # 区块 1：正在播放/已静音的浏览器网页标签（一键直达）
    if tabs:
        lines.append(f"网页音频 · {len(playing_tabs)} 个播放中 | color=blue bold=true")
        for t in tabs:
            win_tag = f"·窗{t.win_index}" if t.win_count > 1 else ""
            if t.is_minimized:
                win_tag += "·最小化"
            is_play = t.state == "playing"
            icon = "♪" if is_play else "🔇"
            icon_color = "green" if is_play else "gray"
            short_title = clean_text(t.title, 42)
            full_tip = clean_tooltip([
                f"{t.browser}{win_tag} · {'正在播放' if is_play else '已静音'}",
                t.title,
                "点击一键直达该网页标签",
            ])
            badge = clean_text(f"{t.browser}{win_tag}", 18)

            mute_cell = (
                f":: {'🔊' if not is_play else '🔇'} | action=tab_mute:{t.token} width=24 align=center "
                f"tooltip=\"{'取消此标签静音' if not is_play else '静音此标签页'}\""
                if t.has_mute_btn
                else f":: ↗ | action=tab_jump:{t.token} width=24 align=center color=blue tooltip=\"一键直达此网页标签\""
            )
            lines.append(
                f":: {icon} | color={icon_color} width=16 align=center action=tab_jump:{t.token} tooltip=\"{full_tip}\" "
                f":: {short_title} | action=tab_jump:{t.token} fill=true color={'green' if is_play else 'gray'} tooltip=\"{full_tip}\" "
                f":: {badge} | action=tab_jump:{t.token} color=gray align=right tooltip=\"{full_tip}\" "
                f"{mute_cell} "
                f":: × | action=tab_close:{t.token} width=22 align=center color=red tooltip=\"直达并关闭该网页标签 (Ctrl+W)\""
            )
    else:
        scan_note = f"已扫 {scanned_wins} 窗 · {total_tabs} 标签" if scanned_wins > 0 else "未检测到打开的浏览器"
        lines.append(f":: ♪ 暂无播放音频的网页 | color=gray fill=true :: {scan_note} | color=gray align=right action=refresh tooltip=\"点击立即重新扫描\"")

    lines.append("---")

    # 区块 2：应用音量控制
    shown_apps = active_apps if only_active else apps
    # 排序：发声中 > 活跃会话 > 静音/空闲，再按名称
    shown_apps = sorted(
        shown_apps,
        key=lambda a: (
            0 if (a.peak > 0.002 or tab_counts_by_exe.get(a.exe.lower(), 0) > 0) else (1 if a.state == 1 else 2),
            0 if not a.is_system else 1,
            a.name.lower(),
        ),
    )

    if shown_apps:
        lines.append(f"应用音量 · {len(shown_apps)} 项 | color=gray bold=true")
        for a in shown_apps:
            icon = "🔇" if a.muted else "🔊"
            dot, dot_color = peak_dot(a.peak, a.state, a.muted)
            tab_n = tab_counts_by_exe.get(a.exe.lower(), 0)
            label = a.name
            if tab_n > 0:
                label = f"{a.name} ({tab_n})"
            label = clean_text(label, 14)

            state_cn = "发声中" if a.peak > 0.002 else ("活跃" if a.state == 1 else "空闲")
            if a.muted:
                state_cn = "已静音"
            tip_parts = [f"{a.name} ({a.exe})", f"状态：{state_cn} · 音量 {fmt_pct(a.volume)}% · 电平 {fmt_pct(a.peak)}%"]
            if a.window_title:
                tip_parts.append(f"窗口：{a.window_title}")
            if a.hwnd:
                tip_parts.append("点击切换到该应用窗口")
            tip = clean_tooltip(tip_parts)

            name_action_attr = f" action=focus:{a.hwnd}" if a.hwnd else ""
            name_color = "green" if (a.peak > 0.002 and not a.muted) else ("gray" if a.muted else "")
            color_attr = f" color={name_color}" if name_color else ""
            pct_color = "gray" if a.muted else ("green" if a.peak > 0.002 else "gray")

            lines.append(
                f":: {icon} | action=mute:{a.key} checked={'true' if a.muted else 'false'} width=26 align=center tooltip=\"{'取消静音' if a.muted else '静音'} {clean_text(a.name, 20)}\" "
                f":: {label} |{name_action_attr} width=88{color_attr} tooltip=\"{tip}\" "
                f":: {dot} | color={dot_color} width=12 align=center tooltip=\"实时电平 {fmt_pct(a.peak)}%\" "
                f":: slider | slider={a.volume:.4f} action=vol:{a.key} fill=true tooltip=\"拖动调节 {clean_text(a.name, 20)} 音量\" "
                f":: {fmt_pct(a.volume)} | width=28 align=right color={pct_color}"
            )
    else:
        lines.append("当前没有正在发声的应用（点右上角「仅发声」可看全部） | color=gray")

    # 底部快捷操作栏
    lines.append("---")
    any_unmuted = any(not a.muted for a in apps if not a.is_system)
    mute_all_lbl = "静音全部应用" if any_unmuted else "恢复全部应用"
    mute_all_act = "mute_all:1" if any_unmuted else "mute_all:0"
    lines.append(
        f":: {mute_all_lbl} | action={mute_all_act} fill=true tooltip=\"一键静音/恢复所有应用（不影响系统主音量）\" "
        f":: 系统音量合成器 | action=open_mixer align=right tooltip=\"打开 Windows 设置中的音量合成器\""
    )

    return "\n".join(lines)


# ---------------- 主循环 ----------------

def stdin_reader(cmd_q: "queue.Queue[str]", wake_ev: threading.Event):
    try:
        for line in sys.stdin:
            cmd = line.strip()
            if cmd:
                cmd_q.put(cmd)
                wake_ev.set()
    except Exception:
        pass


def main():
    ole32.CoInitializeEx(None, COINIT_MULTITHREADED)
    audio = CoreAudioController()
    scanner = BrowserTabScanner()

    cmd_q: "queue.Queue[str]" = queue.Queue()
    wake_ev = threading.Event()
    t_in = threading.Thread(target=stdin_reader, args=(cmd_q, wake_ev), daemon=True)
    t_in.start()

    only_active = False
    last_output = ""
    last_tab_scan = 0.0
    tabs: List[AudioTab] = []
    tab_map: Dict[str, AudioTab] = {}
    scanned_wins = 0
    total_tabs = 0
    pid_windows: Dict[int, Tuple[int, str]] = {}
    browser_windows: List[Tuple[int, int, str, str, bool]] = []
    master: Optional[AudioApp] = None
    apps: List[AudioApp] = []
    flash_msg = ""
    flash_until = 0.0

    def set_flash(msg: str, duration: float = 2.0):
        nonlocal flash_msg, flash_until
        flash_msg = msg
        flash_until = time.monotonic() + duration

    def rescan_tabs(force_windows: bool = True):
        nonlocal tabs, tab_map, scanned_wins, total_tabs, pid_windows, browser_windows, last_tab_scan
        if force_windows:
            pid_windows, browser_windows = collect_top_windows()
        tabs, scanned_wins, total_tabs = scanner.scan(browser_windows)
        tab_map = {t.token: t for t in tabs}
        last_tab_scan = time.monotonic()

    try:
        while True:
            now = time.monotonic()
            need_render = False
            need_tab_scan = (now - last_tab_scan) >= 1.5

            # 处理来自 PecoFence 的点击/滑块事件
            while True:
                try:
                    cmd = cmd_q.get_nowait()
                except queue.Empty:
                    break

                if cmd == "refresh":
                    need_tab_scan = True
                    need_render = True
                elif cmd == "toggle_filter":
                    only_active = not only_active
                    need_render = True
                elif cmd == "open_mixer":
                    try:
                        os.startfile("ms-settings:apps-volume")
                    except Exception:
                        pass
                elif cmd.startswith("vol:"):
                    # 格式: vol:<key>:<fraction>
                    rest = cmd[4:]
                    if ":" in rest:
                        key, frac_s = rest.rsplit(":", 1)
                        try:
                            frac = max(0.0, min(1.0, float(frac_s)))
                            audio.set_volume(key, frac)
                            if key == "MASTER" and master:
                                master.volume = frac
                            else:
                                for a in apps:
                                    if a.key == key:
                                        a.volume = frac
                            need_render = True
                        except Exception:
                            pass
                elif cmd.startswith("mute:"):
                    key = cmd[5:]
                    if key == "MASTER" and master:
                        new_m = not master.muted
                        if audio.set_mute("MASTER", new_m):
                            master.muted = new_m
                            need_render = True
                    else:
                        cur = next((a for a in apps if a.key == key), None)
                        new_m = not cur.muted if cur else True
                        if audio.set_mute(key, new_m):
                            if cur:
                                cur.muted = new_m
                            need_render = True
                elif cmd.startswith("mute_all:"):
                    to_mute = cmd.endswith(":1")
                    audio.set_mute("ALL_APPS", to_mute)
                    for a in apps:
                        if not a.is_system:
                            a.muted = to_mute
                    set_flash("已静音全部应用" if to_mute else "已恢复全部应用声音")
                    need_render = True
                elif cmd.startswith("focus:"):
                    try:
                        hwnd = int(cmd[6:])
                        if hwnd:
                            force_foreground(hwnd)
                    except Exception:
                        pass
                elif cmd.startswith("tab_jump:"):
                    tok = cmd[9:]
                    info = tab_map.get(tok)
                    if info:
                        ok = scanner.jump_to_tab(info)
                        if not ok:
                            set_flash("未能切换到该标签页，可能已关闭")
                        need_tab_scan = True
                        need_render = True
                elif cmd.startswith("tab_mute:"):
                    tok = cmd[9:]
                    info = tab_map.get(tok)
                    if info:
                        res = scanner.toggle_tab_mute(info)
                        if res is None:
                            set_flash("该浏览器不支持标签级静音，已跳过")
                        need_tab_scan = True
                        need_render = True
                elif cmd.startswith("tab_close:"):
                    tok = cmd[10:]
                    info = tab_map.get(tok)
                    if info:
                        ok = scanner.close_tab(info)
                        set_flash("已关闭该标签页" if ok else "未能安全关闭该标签页（请先直达）")
                        need_tab_scan = True
                        need_render = True

            # 如果用户正在拖滑块，优先快速刷新 Core Audio 并输出，避免被 UIA 阻塞
            if cmd_q.empty():
                if need_tab_scan:
                    rescan_tabs(force_windows=True)
                master, apps = audio.read_all(pid_windows)
            else:
                continue

            if flash_msg and time.monotonic() > flash_until:
                flash_msg = ""

            out = render(master, apps, tabs, only_active, scanned_wins, total_tabs, flash_msg)
            if out != last_output or need_render:
                sys.stdout.write(out + "\n")
                sys.stdout.flush()
                last_output = out

            # 等待 0.5s 或被 stdin 事件立刻唤醒
            wake_ev.wait(timeout=0.5)
            wake_ev.clear()
    finally:
        scanner.close()
        audio.close()
        try:
            ole32.CoUninitialize()
        except Exception:
            pass


if __name__ == "__main__":
    main()
