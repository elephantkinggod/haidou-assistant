"""独立后台扫描线程：单核低优先级、静默预热、选人+局内双路自动认英雄与按需截屏。

核心机制：
1. 线程启动后在 Windows 下自动降为 BELOW_NORMAL (-1) 优先级，绝不和游戏抢 CPU；
2. 静默预热 RapidOCR 模型，首次弹出海克斯三选一时秒出结果；
3. 对局中平时每 1000ms 做极轻窄带检测；仅当真正弹出三选一卡片时，才保持 350ms 响应式刷新；
4. 选人大厅通过纯视觉识别金色己方行，对局内通过 127.0.0.1:2999 秒认英雄、暴击率与敌方阵容。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Callable, List, Optional

from ..adapters.live_client import LiveSnapshot, fetch_live_snapshot
from ..config import Settings
from ..data_store import DataStore
from ..vision.detector import DetectedScreenState, ScreenOfferDetector
from ..vision.window import (
    Rect,
    find_client_window,
    find_game_window,
    get_client_rect,
    is_window_foreground,
    set_current_thread_below_normal,
)


@dataclass
class ScanTickResult:
    game_running: bool
    game_foreground: bool = False
    window_rect: Optional[Rect] = None
    detected: Optional[DetectedScreenState] = None
    live_snapshot: Optional[LiveSnapshot] = None
    champ_select_hero_id: Optional[str] = None


class BackgroundScanWorker:
    """纯 Python 后台低占用扫描器。"""

    def __init__(
        self,
        store: DataStore,
        settings: Settings,
        on_result: Callable[[ScanTickResult], None],
        get_overlay_rects: Callable[[], List[Rect]],
        is_paused: Callable[[], bool],
        warmup: bool = True,
    ) -> None:
        self.store = store
        self.settings = settings
        self._on_result = on_result
        self._get_overlay_rects = get_overlay_rects
        self._is_paused = is_paused
        self._warmup = warmup
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_live_poll = 0.0
        self._last_live_snap: Optional[LiveSnapshot] = None
        self._last_cs_hero_id: Optional[str] = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, name="HaidouScanWorker", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 1.5) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        self._thread = None

    def _run_loop(self) -> None:
        set_current_thread_below_normal()
        detector = ScreenOfferDetector(self.store)
        seen_data_ver = self.store.reload_version
        warmed = False

        try:
            while not self._stop_event.is_set():
                if self.store.reload_version != seen_data_ver:
                    detector.matcher.rebuild()
                    detector.stickers._rebuild_aliases()
                    seen_data_ver = self.store.reload_version

                if self._is_paused():
                    self._stop_event.wait(0.5)
                    continue

                hwnd = find_game_window()
                rect = get_client_rect(hwnd)
                if not rect:
                    # 局外：检查选人大厅兜底识别当前英雄
                    self._last_live_snap = None
                    cs_hwnd = find_client_window()
                    cs_rect = get_client_rect(cs_hwnd)
                    if cs_rect and is_window_foreground(cs_hwnd):
                        try:
                            cs_hid = detector.scan_champ_select_self_hero(cs_rect)
                            if cs_hid:
                                self._last_cs_hero_id = cs_hid
                        except Exception:
                            pass

                    self._emit(
                        ScanTickResult(
                            game_running=False,
                            champ_select_hero_id=self._last_cs_hero_id,
                        )
                    )
                    if self._warmup and not warmed:
                        warmed = True
                        detector.warmup_ocr()
                    self._stop_event.wait(self.settings.idle_interval_ms / 1000.0)
                    continue

                if self._warmup and not warmed:
                    warmed = True
                    detector.warmup_ocr()

                # 读取官方本机 2999 只读面板（传入 store 实现全量 173 英雄敌方物理/法师分类）
                now = time.monotonic()
                if self.settings.enable_live_client_api:
                    interval = 2.5 if self._last_live_snap is not None else 0.8
                    if now - self._last_live_poll >= interval:
                        self._last_live_poll = now
                        snap = fetch_live_snapshot(enabled=True, timeout=0.5, store=self.store)
                        if snap is not None:
                            self._last_live_snap = snap
                else:
                    self._last_live_snap = None

                if not is_window_foreground(hwnd):
                    self._emit(
                        ScanTickResult(
                            game_running=True,
                            game_foreground=False,
                            window_rect=rect,
                            live_snapshot=self._last_live_snap,
                            champ_select_hero_id=self._last_cs_hero_id,
                        )
                    )
                    self._stop_event.wait(self.settings.background_interval_ms / 1000.0)
                    continue

                try:
                    overlay_rects = self._get_overlay_rects()
                    detected = detector.scan_game_window(rect, overlay_rects=overlay_rects)
                except Exception:
                    detected = None

                self._emit(
                    ScanTickResult(
                        game_running=True,
                        game_foreground=True,
                        window_rect=rect,
                        detected=detected,
                        live_snapshot=self._last_live_snap,
                        champ_select_hero_id=self._last_cs_hero_id,
                    )
                )

                # 自适应节奏：仅在选卡弹窗期间用 350ms 响应刷新，平时对线用 1000ms 极低占用
                is_offering = detected is not None and detected.mode in ("augment_offer", "anvil_offer")
                wait_ms = self.settings.scan_interval_ms if is_offering else self.settings.idle_in_game_ms
                self._stop_event.wait(wait_ms / 1000.0)
        finally:
            detector.close()

    def _emit(self, result: ScanTickResult) -> None:
        if not self._stop_event.is_set():
            try:
                self._on_result(result)
            except Exception:
                pass
