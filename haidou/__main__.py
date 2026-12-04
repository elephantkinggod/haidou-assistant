"""程序命令行入口：支持单实例防多开、悬浮窗启动、离线演示与一键更新国服数据。"""

from __future__ import annotations

import argparse

from .data_store import DataStore
from .single_instance import SingleInstanceLock
from .ui.simulator import run_cli_demo


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="海斗一图流助手 v0.3.36（Windows 零注入悬浮窗）")
    parser.add_argument("--demo", action="store_true", help="打开桌面悬浮窗并默认展开 3.36 离线演示模拟器")
    parser.add_argument("--demo-cli", action="store_true", help="在命令行直接演练全部 3.36 核心场景（无需图形界面）")
    parser.add_argument("--update-data", action="store_true", help="从 GitHub 开源仓库 czgreat/aramhex-data 更新最新国服统计数据")
    args = parser.parse_args(argv)

    if args.update_data:
        store = DataStore()
        ok, msg = store.sync_latest_from_github()
        print(msg)
        return 0 if ok else 1

    if args.demo_cli:
        run_cli_demo()
        return 0

    lock = SingleInstanceLock()
    if not lock.acquire():
        msg = (
            "海斗一图流助手已经在运行中！\n"
            "如果桌面看不到悬浮窗，请查看屏幕左上角、底部任务栏，或在任务管理器结束 python/HaidouAssistant 后重试。"
        )
        print(msg)
        if __import__("sys").platform == "win32":
            try:
                import ctypes

                ctypes.windll.user32.MessageBoxW(None, msg, "海斗一图流助手提示", 0x40)
            except Exception:
                pass
        return 0

    try:
        from .ui.overlay import launch_overlay
    except ImportError as exc:
        lock.release()
        print(f"未检测到图形界面组件 PySide6（{exc}）。")
        print("在 Windows 上请先双击「一键安装.bat」，或先运行 python -m haidou --demo-cli 查看命令行演示。")
        return 1

    try:
        return launch_overlay(start_demo=args.demo)
    finally:
        lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
