"""海斗一图流助手顶层启动入口（单线程 CPU 锁定 + 中文路径兼容 + PyInstaller 打包 EXE 入口）。"""

from __future__ import annotations

import os
import sys
import traceback
from pathlib import Path

# 必须在加载 numpy / cv2 / onnxruntime 前限制线程，彻底防止与游戏争抢 CPU
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")


def _win_short_path(path: Path) -> str:
    """将含中文字符的 Windows 路径转为 8.3 短路径，规避 Qt/C++ 插件在非 ASCII 路径下加载失败。"""
    s = str(path)
    if sys.platform != "win32" or s.isascii():
        return s
    try:
        import ctypes
        from ctypes import wintypes

        buf = ctypes.create_unicode_buffer(1024)
        get_short = ctypes.windll.kernel32.GetShortPathNameW
        get_short.argtypes = (wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD)
        get_short.restype = wintypes.DWORD
        n = get_short(s, buf, len(buf))
        if 0 < n < len(buf):
            return buf.value
    except Exception:
        pass
    return s


def _configure_qt_plugin_path() -> None:
    """在导入 PySide6/创建 QApplication 之前显式配置 Qt 插件路径。"""
    if sys.platform != "win32":
        return
    try:
        import PySide6

        pyside_dir = Path(PySide6.__file__).resolve().parent
        plugins_dir = pyside_dir / "plugins"
        platforms_dir = plugins_dir / "platforms"
        if plugins_dir.exists():
            os.environ.setdefault("QT_PLUGIN_PATH", _win_short_path(plugins_dir))
        if platforms_dir.exists():
            os.environ.setdefault("QT_QPA_PLATFORM_PLUGIN_PATH", _win_short_path(platforms_dir))
    except Exception:
        pass


def _show_error_box(title: str, message: str) -> None:
    if sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(None, message, title, 0x10)
            return
        except Exception:
            pass
    print(f"[{title}]\n{message}", file=sys.stderr)


def _write_crash_log(tb_text: str) -> Path:
    from haidou.config import USER_DATA_DIR

    USER_DATA_DIR.mkdir(parents=True, exist_ok=True)
    log_path = USER_DATA_DIR / "crash.log"
    log_path.write_text(tb_text, encoding="utf-8")
    return log_path


def run() -> int:
    try:
        _configure_qt_plugin_path()
        from haidou.__main__ import main

        return main()
    except Exception:
        tb = traceback.format_exc()
        try:
            log_path = _write_crash_log(tb)
            hint = f"详细错误日志已保存到：\n{log_path}\n\n"
        except Exception:
            hint = ""
        _show_error_box(
            "海斗一图流助手启动遇到问题",
            f"程序启动失败，请把此弹窗截图发给开发者排查：\n\n{hint}{tb[-900:]}",
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(run())
