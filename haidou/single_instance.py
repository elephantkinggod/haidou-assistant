"""单实例互斥锁：防止误连点两次「启动助手.bat」开出多个后台进程占双倍内存。"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Optional

from .config import USER_DATA_DIR

IS_WINDOWS = sys.platform == "win32"


class SingleInstanceLock:
    """跨平台轻量单实例锁（Windows 使用原生 CreateMutexW，非 Windows 使用 fcntl 文件锁）。"""

    def __init__(self, name: str = "HaidouAssistantSingleInstanceMutex") -> None:
        self.name = name
        self._mutex_handle: Optional[int] = None
        self._lock_file = None
        self._lock_path: Optional[Path] = None

    def acquire(self) -> bool:
        if IS_WINDOWS:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateMutexW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
            kernel32.CreateMutexW.restype = wintypes.HANDLE
            handle = kernel32.CreateMutexW(None, False, f"Local\\{self.name}")
            if not handle:
                return True
            last_err = ctypes.get_last_error()
            ERROR_ALREADY_EXISTS = 183
            if last_err == ERROR_ALREADY_EXISTS:
                kernel32.CloseHandle(handle)
                return False
            self._mutex_handle = int(handle)
            return True

        # POSIX / macOS fallback
        fp = None
        try:
            import fcntl

            USER_DATA_DIR.mkdir(parents=True, exist_ok=True)
            lock_path = Path(USER_DATA_DIR) / f"{self.name}.lock"
            fp = lock_path.open("w", encoding="utf-8")
            fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fp.write(str(os.getpid()))
            fp.flush()
            self._lock_file = fp
            self._lock_path = lock_path
            return True
        except OSError:
            if fp is not None:
                try:
                    fp.close()
                except Exception:
                    pass
            return False
        except Exception:
            if fp is not None:
                try:
                    fp.close()
                except Exception:
                    pass
            return True

    def release(self) -> None:
        if IS_WINDOWS and self._mutex_handle is not None:
            try:
                import ctypes
                from ctypes import wintypes

                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
                kernel32.CloseHandle.restype = wintypes.BOOL
                kernel32.CloseHandle(self._mutex_handle)
            except Exception:
                pass
            self._mutex_handle = None
        if self._lock_file is not None:
            try:
                self._lock_file.close()
            except Exception:
                pass
            self._lock_file = None
        if self._lock_path is not None:
            try:
                self._lock_path.unlink(missing_ok=True)
            except Exception:
                pass
            self._lock_path = None
