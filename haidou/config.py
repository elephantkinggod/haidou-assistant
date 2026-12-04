"""应用与安全模式配置管理（兼容源码运行与 PyInstaller 绿色版 EXE）。"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

IS_FROZEN = bool(getattr(sys, "frozen", False))

if IS_FROZEN:
    # PyInstaller 打包后：只读资源位于 _MEIPASS，可写用户数据放在 EXE 同级目录（绿色便携）
    RESOURCE_ROOT = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
    RUNTIME_ROOT = Path(sys.executable).resolve().parent
else:
    RESOURCE_ROOT = Path(__file__).resolve().parent.parent
    RUNTIME_ROOT = RESOURCE_ROOT

PROJECT_ROOT = RUNTIME_ROOT
DATA_DIR = RESOURCE_ROOT / "data"
BUNDLED_DIR = DATA_DIR / "bundled"
RULES_DIR = DATA_DIR / "rules"
USER_DATA_DIR = RUNTIME_ROOT / "userdata"
CONFIG_PATH = USER_DATA_DIR / "settings.json"


def atomic_write_text(path: Path, text: str) -> None:
    """原子写文件：先写临时文件再替换，避免异常退出导致配置损坏。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


@dataclass
class Settings:
    # === 自动识别与合规开关 ===
    # 默认开启官方本机只读状态页 https://127.0.0.1:2999/liveclientdata/allgamedata
    # 仅发起本地只读 HTTP GET 请求，用于自动识别当前英雄、暴击率与敌方阵容；不扫进程/不读内存/不改文件。
    enable_live_client_api: bool = True

    # === 极简悬浮窗设置 ===
    click_through_badges: bool = True
    auto_hide_anchor: bool = True    # 第一次选完海克斯后自动隐身，鼠标移到右上角才浮出

    # === 性能与低占用轮询节奏（毫秒） ===
    scan_interval_ms: int = 350        # 选卡界面弹出期间的响应式扫描间隔
    idle_in_game_ms: int = 1000        # 对局平时低频轻量门控抽检间隔
    background_interval_ms: int = 1500 # 游戏切到后台时的降频间隔
    idle_interval_ms: int = 1800       # 未开游戏时的极低占用休眠间隔

    # === 数据统计口径 ===
    bayesian_k: int = 300
    reliable_min_games: int = 1000

    def clamp(self) -> "Settings":
        self.scan_interval_ms = max(200, min(1500, int(self.scan_interval_ms)))
        self.idle_in_game_ms = max(500, min(3000, int(self.idle_in_game_ms)))
        self.background_interval_ms = max(800, min(5000, int(self.background_interval_ms)))
        self.idle_interval_ms = max(1000, min(5000, int(self.idle_interval_ms)))
        self.bayesian_k = max(50, min(2000, int(self.bayesian_k)))
        self.reliable_min_games = max(100, min(10000, int(self.reliable_min_games)))
        return self

    def save(self, path: Path = CONFIG_PATH) -> None:
        self.clamp()
        atomic_write_text(path, json.dumps(asdict(self), ensure_ascii=False, indent=2))

    @classmethod
    def load(cls, path: Path = CONFIG_PATH) -> "Settings":
        if not path.exists():
            return cls()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return cls()
            valid_keys = {f.name for f in cls.__dataclass_fields__.values()}
            filtered = {k: v for k, v in raw.items() if k in valid_keys}
            return cls(**filtered).clamp()
        except Exception:
            return cls()
