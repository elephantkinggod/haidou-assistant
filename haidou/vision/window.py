"""Win32 只读窗口定位、前台检测、鼠标穿透加固与焦点归还（零进程内存读写）。"""

from __future__ import annotations

import ctypes
import sys
from dataclasses import dataclass
from typing import Optional

IS_WINDOWS = sys.platform == "win32"
GAME_CLASS = "RiotWindowClass"
GAME_TITLE = "League of Legends (TM) Client"
CLIENT_CLASS = "RCLIENT"

GWL_EXSTYLE = -20
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000


@dataclass(frozen=True)
class Rect:
    left: int
    top: int
    width: int
    height: int

    @property
    def right(self) -> int:
        return self.left + self.width

    @property
    def bottom(self) -> int:
        return self.top + self.height

    def intersects(self, other: "Rect") -> bool:
        return not (
            self.right <= other.left
            or self.left >= other.right
            or self.bottom <= other.top
            or self.top >= other.bottom
        )

    def to_logical(self, dpr: float) -> "Rect":
        """物理像素 -> Qt 逻辑像素（修复 Windows 125%/150%/200% 缩放偏移）。"""
        scale = dpr if dpr and dpr > 0 else 1.0
        return Rect(
            left=int(round(self.left / scale)),
            top=int(round(self.top / scale)),
            width=max(1, int(round(self.width / scale))),
            height=max(1, int(round(self.height / scale))),
        )

    def to_physical(self, dpr: float) -> "Rect":
        """Qt 逻辑像素 -> 物理像素（用于截屏自遮罩精准涂黑浮窗区）。"""
        scale = dpr if dpr and dpr > 0 else 1.0
        return Rect(
            left=int(round(self.left * scale)),
            top=int(round(self.top * scale)),
            width=max(1, int(round(self.width * scale))),
            height=max(1, int(round(self.height * scale))),
        )


if IS_WINDOWS:
    from ctypes import wintypes

    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _user32.FindWindowW.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR)
    _user32.FindWindowW.restype = wintypes.HWND
    _user32.GetForegroundWindow.argtypes = ()
    _user32.GetForegroundWindow.restype = wintypes.HWND
    _user32.IsWindowVisible.argtypes = (wintypes.HWND,)
    _user32.IsWindowVisible.restype = wintypes.BOOL
    _user32.IsIconic.argtypes = (wintypes.HWND,)
    _user32.IsIconic.restype = wintypes.BOOL
    _user32.GetClientRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
    _user32.GetClientRect.restype = wintypes.BOOL
    _user32.ClientToScreen.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.POINT))
    _user32.ClientToScreen.restype = wintypes.BOOL
    _user32.SetForegroundWindow.argtypes = (wintypes.HWND,)
    _user32.SetForegroundWindow.restype = wintypes.BOOL


def find_game_window() -> Optional[int]:
    """查找《英雄联盟》对局窗口句柄（只读）。"""
    if not IS_WINDOWS:
        return None
    hwnd = _user32.FindWindowW(GAME_CLASS, None)
    if hwnd and _user32.IsWindowVisible(hwnd) and not _user32.IsIconic(hwnd):
        return int(hwnd)
    return None


def find_client_window() -> Optional[int]:
    """查找英雄联盟客户端选人大厅窗口句柄（只读）。"""
    if not IS_WINDOWS:
        return None
    hwnd = _user32.FindWindowW(CLIENT_CLASS, None)
    if hwnd and _user32.IsWindowVisible(hwnd) and not _user32.IsIconic(hwnd):
        return int(hwnd)
    return None


def is_window_foreground(hwnd: Optional[int]) -> bool:
    """判断游戏窗口是否处于前台；切出游戏时自动降低后台扫描频率。"""
    if not IS_WINDOWS or not hwnd:
        return False
    try:
        return int(_user32.GetForegroundWindow() or 0) == int(hwnd)
    except Exception:
        return False


def get_client_rect(hwnd: Optional[int]) -> Optional[Rect]:
    if not IS_WINDOWS or not hwnd:
        return None
    from ctypes import wintypes

    rect = wintypes.RECT()
    if not _user32.GetClientRect(hwnd, ctypes.byref(rect)):
        return None
    w = rect.right - rect.left
    h = rect.bottom - rect.top
    if w < 320 or h < 240:
        return None
    pt = wintypes.POINT(0, 0)
    if not _user32.ClientToScreen(hwnd, ctypes.byref(pt)):
        return None
    return Rect(left=pt.x, top=pt.y, width=w, height=h)


def apply_win32_click_through(hwnd: int) -> None:
    """在 Windows 下强制为角标层附加 WS_EX_TRANSPARENT + WS_EX_NOACTIVATE，确保绝不挡点击。"""
    if not IS_WINDOWS or not hwnd:
        return
    try:
        from ctypes import wintypes

        get_long = getattr(_user32, "GetWindowLongPtrW", _user32.GetWindowLongW)
        set_long = getattr(_user32, "SetWindowLongPtrW", _user32.SetWindowLongW)
        get_long.argtypes = (wintypes.HWND, ctypes.c_int)
        get_long.restype = ctypes.c_ssize_t
        set_long.argtypes = (wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t)
        set_long.restype = ctypes.c_ssize_t

        style = get_long(hwnd, GWL_EXSTYLE)
        new_style = style | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW
        if new_style != style:
            set_long(hwnd, GWL_EXSTYLE, new_style)
    except Exception:
        pass


def return_focus_to_game() -> None:
    """点击悬浮窗按钮后把键盘焦点立即归还游戏，防止空格或技能失灵。"""
    if not IS_WINDOWS:
        return
    hwnd = find_game_window()
    if hwnd:
        try:
            _user32.SetForegroundWindow(hwnd)
        except Exception:
            pass


def set_current_thread_below_normal() -> None:
    """在 Windows 下把后台识别线程优先级设为 BELOW_NORMAL (-1)，绝不和游戏抢 CPU。"""
    if not IS_WINDOWS:
        return
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.GetCurrentThread()
        # THREAD_PRIORITY_BELOW_NORMAL = -1 (不用 IDLE 避免低配机饿死，不用 EcoQoS 避免大小核降频翻倍)
        kernel32.SetThreadPriority(handle, -1)
    except Exception:
        pass
