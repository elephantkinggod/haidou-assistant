"""极简隐身悬浮层 + 系统托盘控制器（PySide6）。

设计原则（极致轻量、零臃肿、零遮挡）：
1. 平时主界面彻底隐藏（真实 hide()，不占 DWM 图层合成帧率）；
2. 仅在三选一 / 锻体碎片弹出时，在 3 张卡上方显示鼠标穿透的简洁角标，选完立刻消失；
3. 选卡结束自动按最后悬停/点击列记录已选海克斯，同步联动切换流派与加点（零按键钩子）；
4. 游戏窗口右上角仅在鼠标靠近时浮现硬币小锚点 + 3 行极简出装/加点小卡片，离开即隐；
5. 所有设置、数据更新与退出收进 Windows 右下角系统托盘图标。
"""

from __future__ import annotations

import sys
from typing import List, Optional, Tuple

from PySide6.QtCore import QObject, QPoint, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QColor, QCursor, QFont, QGuiApplication, QIcon, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QMessageBox,
    QPushButton,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from .. import APP_TITLE, __version__
from ..config import Settings
from ..data_store import DataStore
from ..engine.anvil import AnvilOptionScore, AnvilScorer, EnemyComposition, PlayerStats
from ..engine.recommender import AugmentRecommender, OfferEvaluation, PlaystylePlan
from ..vision.window import Rect, apply_win32_click_through, return_focus_to_game
from .theme import MINI_CARD_STYLESHEET
from .worker import BackgroundScanWorker, ScanTickResult

COIN_SIZE = 32
HOTZONE_SIZE = 72
AUTO_HIDE_DELAY_MS = 1400


def _screen_dpr(widget: Optional[QWidget] = None, pos: Optional[QPoint] = None) -> float:
    scr = None
    if pos is not None:
        scr = QGuiApplication.screenAt(pos)
    if scr is None and widget is not None:
        scr = widget.screen()
    if scr is None:
        scr = QGuiApplication.primaryScreen()
    return float(scr.devicePixelRatio()) if scr is not None else 1.0


def build_tray_icon() -> QIcon:
    """用矢量绘制生成海克斯暗金徽章图标（无需依赖外部图片资源）。"""
    pm = QPixmap(64, 64)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    p.setBrush(QColor(15, 22, 34, 245))
    p.setPen(QPen(QColor(200, 170, 110), 4))
    p.drawEllipse(4, 4, 56, 56)
    p.setPen(QPen(QColor(92, 225, 230), 3))
    p.setFont(QFont("Microsoft YaHei UI", 26, QFont.Bold))
    p.drawText(pm.rect(), Qt.AlignCenter, "海")
    p.end()
    return QIcon(pm)


class _WorkerBridge(QObject):
    tick_ready = Signal(object)


class CardBadgeOverlay(QWidget):
    """三选一卡片上方鼠标穿透角标层（仅选卡时显示，选完立刻 hide()）。"""

    def __init__(self) -> None:
        super().__init__(None)
        self.setWindowFlags(
            Qt.WindowStaysOnTopHint
            | Qt.FramelessWindowHint
            | Qt.Tool
            | Qt.WindowTransparentForInput
            | Qt.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self._labels: List[QLabel] = []
        self._last_key: Optional[tuple] = None

    def showEvent(self, event) -> None:
        super().showEvent(event)
        try:
            apply_win32_click_through(int(self.winId()))
        except Exception:
            pass

    def clear_badges(self) -> None:
        if not self._labels and not self.isVisible():
            return
        self._last_key = None
        for lbl in self._labels:
            lbl.deleteLater()
        self._labels.clear()
        self.hide()

    def show_card_badges(
        self,
        window_rect_phys: Rect,
        card_rects_phys: List[Rect],
        texts: List[str],
        colors: List[str],
    ) -> None:
        if not card_rects_phys or not texts:
            self.clear_badges()
            return
        render_key = (window_rect_phys, tuple(card_rects_phys), tuple(texts), tuple(colors))
        if render_key == self._last_key and self.isVisible():
            return
        self._last_key = render_key

        for lbl in self._labels:
            lbl.deleteLater()
        self._labels.clear()

        dpr = _screen_dpr(self)
        win_log = window_rect_phys.to_logical(dpr)
        self.setGeometry(win_log.left, win_log.top, win_log.width, win_log.height)

        for rect_p, txt, color in zip(card_rects_phys, texts, colors):
            rect_l = rect_p.to_logical(dpr)
            lbl = QLabel(txt, self)
            lbl.setAlignment(Qt.AlignCenter)
            lbl.setWordWrap(True)
            lbl.setStyleSheet(
                f"background-color: rgba(14, 20, 32, 232); color: {color}; "
                f"border: 1.5px solid {color}; border-radius: 6px; padding: 3px 6px; "
                f"font-weight: bold; font-size: 13px;"
            )
            lbl.adjustSize()
            x = max(4, rect_l.left - win_log.left)
            y = max(4, rect_l.top - win_log.top - lbl.height() - 6)
            lbl.setGeometry(x, y, max(rect_l.width, lbl.width()), lbl.height())
            lbl.show()
            self._labels.append(lbl)

        self.show()
        try:
            apply_win32_click_through(int(self.winId()))
        except Exception:
            pass


class CornerCoinWidget(QWidget):
    """右上角硬币大小微缩锚点（32x32），平时可自动隐身，悬停展开 3 行出装卡。"""

    hovered = Signal()
    clicked = Signal()

    def __init__(self) -> None:
        super().__init__(None)
        self.setWindowFlags(
            Qt.WindowStaysOnTopHint
            | Qt.FramelessWindowHint
            | Qt.Tool
            | Qt.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setFixedSize(COIN_SIZE, COIN_SIZE)

        btn = QPushButton("海", self)
        btn.setGeometry(0, 0, COIN_SIZE, COIN_SIZE)
        btn.setCursor(Qt.PointingHandCursor)
        btn.setToolTip("海斗助手（悬停查看当前流派加点与出装）")
        btn.setStyleSheet(
            f"QPushButton {{ background-color: rgba(15, 22, 34, 228); color: #F0E6D2; "
            f"border: 1.5px solid #C8AA6E; border-radius: {COIN_SIZE // 2}px; "
            f"font-weight: bold; font-size: 13px; }}"
            f"QPushButton:hover {{ border-color: #5CE1E6; color: #5CE1E6; }}"
        )
        btn.clicked.connect(self.clicked.emit)

    def enterEvent(self, event) -> None:
        super().enterEvent(event)
        self.hovered.emit()


class MiniBuildPopup(QWidget):
    """3 行极简浮出卡：英雄&流派切换 / 技能加点 / 核心出装（平时完全 hide()）。"""

    style_selected = Signal(str)
    mouse_left = Signal()

    def __init__(self) -> None:
        super().__init__(None)
        self.setWindowFlags(Qt.WindowStaysOnTopHint | Qt.FramelessWindowHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setStyleSheet(MINI_CARD_STYLESHEET)
        self.setFixedWidth(340)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        root = QFrame(self)
        root.setObjectName("MiniCardRoot")
        outer.addWidget(root)

        lay = QVBoxLayout(root)
        lay.setContentsMargins(10, 8, 10, 9)
        lay.setSpacing(5)

        # 第 1 行：当前英雄 + 可点击流派标签
        row1 = QHBoxLayout()
        row1.setSpacing(4)
        self.hero_lbl = QLabel("等待识别英雄")
        self.hero_lbl.setObjectName("HeroTitleLabel")
        row1.addWidget(self.hero_lbl)
        self.style_row = QHBoxLayout()
        self.style_row.setSpacing(4)
        row1.addLayout(self.style_row, 1)
        lay.addLayout(row1)

        # 第 2 行：技能加点（跟着流派走）
        self.skill_lbl = QLabel("加点：-")
        self.skill_lbl.setObjectName("SkillOrderLabel")
        lay.addWidget(self.skill_lbl)

        # 第 3 行：核心出装 + 简短阵容防装提示
        self.items_lbl = QLabel("出装：-")
        self.items_lbl.setWordWrap(True)
        lay.addWidget(self.items_lbl)

        self.tip_lbl = QLabel("")
        self.tip_lbl.setObjectName("MutedLabel")
        self.tip_lbl.setWordWrap(True)
        self.tip_lbl.hide()
        lay.addWidget(self.tip_lbl)

    def update_plan(self, hero_name: str, plan: PlaystylePlan) -> None:
        self.hero_lbl.setText(hero_name)
        while self.style_row.count():
            item = self.style_row.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

        for st in plan.available_styles[:3]:
            label = f"★{st['name']}" if st.get("is_special") else st["name"]
            btn = QPushButton(label)
            btn.setObjectName("StylePill")
            btn.setCheckable(True)
            btn.setChecked(st["id"] == plan.style_id)
            btn.clicked.connect(lambda _=False, sid=st["id"]: self.style_selected.emit(sid))
            self.style_row.addWidget(btn)
        self.style_row.addStretch(1)

        tag = f"（{plan.special_tag}）" if plan.is_special else ""
        self.skill_lbl.setText(f"加点：{plan.skill_order}  {tag}")
        items = " → ".join(plan.core_items[:6]) if plan.core_items else "按局内推荐"
        self.items_lbl.setText(f"出装：{items}")

        if "物理" in plan.defense_tip or "法师" in plan.defense_tip or "坦克" in plan.defense_tip:
            self.tip_lbl.setText(plan.defense_tip)
            self.tip_lbl.show()
        else:
            self.tip_lbl.hide()
        self.adjustSize()

    def leaveEvent(self, event) -> None:
        super().leaveEvent(event)
        self.mouse_left.emit()


def _format_augment_badge(card) -> str:
    parts = [f"{card.verdict} {card.score_100:g}分"]
    if card.base_stat.sample_level == "偏少":
        parts.append("样本少")
    if card.synergy_tags:
        parts.append(card.synergy_tags[0])
    if card.sticker:
        parts.append(f"贴纸{card.sticker.member_name}+{card.sticker.bonus_pp:g}")
    if card.special_playstyle_alert:
        parts.append(card.special_playstyle_alert.split("（", 1)[0])
    return " · ".join(parts)


def _format_anvil_badge(item: AnvilOptionScore) -> str:
    parts = [f"{item.verdict} {item.score:g}分"]
    if item.conversion_tags:
        parts.append(item.conversion_tags[0])
    elif item.overflow_warning:
        parts.append("暴击已满")
    return " · ".join(parts)


class HaidouTrayController(QObject):
    """极简隐身助手主控：系统托盘 + 后台扫描 + 穿透角标 + 右上角隐身微缩卡片。"""

    def __init__(self, store: DataStore, settings: Settings) -> None:
        super().__init__()
        self.store = store
        self.settings = settings
        self.recommender = AugmentRecommender(store, bayesian_k=settings.bayesian_k)
        self.anvil_scorer = AnvilScorer(store)

        self.badge_overlay = CardBadgeOverlay()
        self.coin = CornerCoinWidget()
        self.popup = MiniBuildPopup()

        self._current_hero_id: Optional[str] = None
        self._manual_style_id: Optional[str] = None
        self._selected_augments: List[str] = []
        self._enemy_comp = EnemyComposition(2, 2, 1)
        self._player_stats = PlayerStats()
        self._game_rect_phys: Optional[Rect] = None
        self._was_game_running = False
        self._last_game_time = 0.0
        self._has_completed_first_offer = False
        self._last_ui_signature: Optional[tuple] = None
        self._cached_overlay_rects_phys: List[Rect] = []

        # 自动追踪刚刚结束的三选一中，玩家鼠标最后指向哪一列（含 2 帧防抖，防止切屏/刷新误记）
        self._active_offer_ids: List[str] = []
        self._active_card_rects_log: List[Rect] = []
        self._last_hovered_col: Optional[int] = None
        self._consecutive_idle_frames = 0

        self.coin.hovered.connect(self._show_popup_near_coin)
        self.coin.clicked.connect(self._toggle_popup)
        self.popup.style_selected.connect(self._on_style_selected)
        self.popup.mouse_left.connect(self._schedule_hide_popup)

        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self._hide_popup_if_outside)

        # 轻量右上角鼠标靠近唤醒（仅对局且主界面隐身时启用）
        self._hover_poll = QTimer(self)
        self._hover_poll.timeout.connect(self._check_corner_hotzone)
        self._hover_poll.start(300)

        self._init_tray()
        self._refresh_popup_content()

        self._bridge = _WorkerBridge()
        self._bridge.tick_ready.connect(self._handle_scan_result)
        self._worker = BackgroundScanWorker(
            store=self.store,
            settings=self.settings,
            on_result=self._bridge.tick_ready.emit,
            get_overlay_rects=self._current_physical_overlay_rects,
            is_paused=lambda: False,
            warmup=True,
        )
        self._worker.start()

    def _init_tray(self) -> None:
        self.tray = QSystemTrayIcon(build_tray_icon(), self)
        self.tray.setToolTip(f"{APP_TITLE} v{__version__}")

        menu = QMenu()
        self.status_action = QAction("当前：等待进入游戏", menu)
        self.status_action.setEnabled(False)
        menu.addAction(self.status_action)
        menu.addSeparator()

        show_act = QAction("查看当前出装与加点", menu)
        show_act.triggered.connect(self._show_popup_from_tray)
        menu.addAction(show_act)

        self.live_act = QAction("自动识别英雄与敌方阵容 (2999端口)", menu)
        self.live_act.setCheckable(True)
        self.live_act.setChecked(self.settings.enable_live_client_api)
        self.live_act.toggled.connect(self._toggle_live_api)
        menu.addAction(self.live_act)

        self.autohide_act = QAction("选卡后右上角自动隐身", menu)
        self.autohide_act.setCheckable(True)
        self.autohide_act.setChecked(self.settings.auto_hide_anchor)
        self.autohide_act.toggled.connect(self._toggle_autohide)
        menu.addAction(self.autohide_act)

        sync_act = QAction(f"同步最新国服数据（当前 {self.store.meta.patch}）", menu)
        sync_act.triggered.connect(lambda: self._sync_data(sync_act))
        menu.addAction(sync_act)
        menu.addSeparator()

        quit_act = QAction("退出海斗助手", menu)
        quit_act.triggered.connect(self.shutdown)
        menu.addAction(quit_act)

        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.show()
        self.tray.showMessage(
            f"{APP_TITLE} v{__version__}",
            "已最小化到右下角托盘：选卡自动弹角标，平时零遮挡不掉帧。",
            QSystemTrayIcon.Information,
            2500,
        )

    def _on_tray_activated(self, reason) -> None:
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            self._show_popup_from_tray()

    def _toggle_live_api(self, checked: bool) -> None:
        self.settings.enable_live_client_api = checked
        self.settings.save()

    def _toggle_autohide(self, checked: bool) -> None:
        self.settings.auto_hide_anchor = checked
        self.settings.save()
        if not checked and self._game_rect_phys is not None:
            self._position_coin(self._game_rect_phys)
            self.coin.show()

    def _sync_data(self, action: QAction) -> None:
        action.setEnabled(False)
        ok, msg = self.store.sync_latest_from_github()
        action.setEnabled(True)
        if ok:
            self.recommender._build_synergy_index()
            self.recommender.sticker_engine._rebuild_aliases()
            self.anvil_scorer._rebuild_aliases()
            self._last_ui_signature = None
            self._refresh_popup_content()
            action.setText(f"同步最新国服数据（当前 {self.store.meta.patch}）")
        QMessageBox.information(None, "国服数据更新", msg)

    def _refresh_cached_overlay_rects(self) -> None:
        """在 Qt 主线程刷新悬浮窗物理矩形缓存，供后台线程无锁只读。"""
        rects: List[Rect] = []
        dpr = _screen_dpr(self.popup)
        if self.coin.isVisible():
            rects.append(Rect(self.coin.x(), self.coin.y(), self.coin.width(), self.coin.height()).to_physical(dpr))
        if self.popup.isVisible():
            rects.append(Rect(self.popup.x(), self.popup.y(), self.popup.width(), self.popup.height()).to_physical(dpr))
        self._cached_overlay_rects_phys = rects

    def _current_physical_overlay_rects(self) -> List[Rect]:
        return list(self._cached_overlay_rects_phys)

    def _anchor_pos_logical(self) -> Tuple[int, int]:
        if self._game_rect_phys is not None:
            dpr = _screen_dpr(self.coin, QPoint(self._game_rect_phys.left + 8, self._game_rect_phys.top + 8))
            g_log = self._game_rect_phys.to_logical(dpr)
            return g_log.right - COIN_SIZE - 14, g_log.top + 14
        scr = QGuiApplication.primaryScreen()
        geo = scr.availableGeometry() if scr else None
        if geo:
            return geo.right() - COIN_SIZE - 24, geo.top() + 24
        return 1200, 40

    def _position_coin(self, game_rect_phys: Optional[Rect]) -> None:
        self._game_rect_phys = game_rect_phys
        x, y = self._anchor_pos_logical()
        self.coin.move(x, y)
        self._refresh_cached_overlay_rects()

    def _show_popup_near_coin(self) -> None:
        self._hide_timer.stop()
        self._refresh_popup_content()
        x, y = self._anchor_pos_logical()
        self.coin.move(x, y)
        self.coin.show()
        px = max(8, x + COIN_SIZE - self.popup.width())
        py = y + COIN_SIZE + 6
        self.popup.move(px, py)
        self.popup.show()
        self._refresh_cached_overlay_rects()

    def _show_popup_from_tray(self) -> None:
        if self.popup.isVisible():
            self.popup.hide()
            if self.settings.auto_hide_anchor and self._has_completed_first_offer:
                self.coin.hide()
            self._refresh_cached_overlay_rects()
        else:
            self._show_popup_near_coin()

    def _toggle_popup(self) -> None:
        if self.popup.isVisible():
            self.popup.hide()
            self._refresh_cached_overlay_rects()
        else:
            self._show_popup_near_coin()
        return_focus_to_game()

    def _schedule_hide_popup(self) -> None:
        self._hide_timer.start(AUTO_HIDE_DELAY_MS)

    def _hide_popup_if_outside(self) -> None:
        pos = QCursor.pos()
        if self.popup.isVisible() and self.popup.geometry().contains(pos):
            return
        if self.coin.isVisible() and self.coin.geometry().contains(pos):
            return
        self.popup.hide()
        if self.settings.auto_hide_anchor and (self._has_completed_first_offer or self._game_rect_phys is None):
            self.coin.hide()
        self._refresh_cached_overlay_rects()

    def _check_corner_hotzone(self) -> None:
        if self._game_rect_phys is None:
            return
        pos = QCursor.pos()
        ax, ay = self._anchor_pos_logical()
        hot = (ax - HOTZONE_SIZE <= pos.x() <= ax + COIN_SIZE + 16) and (
            ay - 16 <= pos.y() <= ay + HOTZONE_SIZE
        )
        if hot:
            self._hide_timer.stop()
            if not self.coin.isVisible():
                self.coin.move(ax, ay)
                self.coin.show()
        elif self.popup.isVisible() and not self.popup.geometry().contains(pos):
            if not self._hide_timer.isActive():
                self._hide_timer.start(AUTO_HIDE_DELAY_MS)
        elif (
            self.coin.isVisible()
            and not self.popup.isVisible()
            and self.settings.auto_hide_anchor
            and self._has_completed_first_offer
        ):
            self.coin.hide()

    def _on_style_selected(self, style_id: str) -> None:
        self._manual_style_id = style_id
        self._last_ui_signature = None
        self._refresh_popup_content()
        return_focus_to_game()

    def _refresh_popup_content(self) -> None:
        hero_name = self.store.hero_name(self._current_hero_id) if self._current_hero_id else "等待自动识别英雄"
        plan = self.recommender.resolve_playstyle(
            hero_id=self._current_hero_id,
            selected_augment_ids=self._selected_augments,
            manual_style_id=self._manual_style_id,
            enemy_comp=self._enemy_comp,
        )
        self.popup.update_plan(hero_name, plan)
        self.status_action.setText(f"当前：{hero_name} · {plan.name} ({plan.skill_order})")

    def _record_offer_hover(self, card_rects_phys: List[Rect], augment_ids: List[str]) -> None:
        dpr = _screen_dpr(self.badge_overlay)
        self._active_offer_ids = list(augment_ids)
        self._active_card_rects_log = [r.to_logical(dpr) for r in card_rects_phys]
        pos = QCursor.pos()
        for idx, r in enumerate(self._active_card_rects_log):
            if r.left - 24 <= pos.x() <= r.right + 24:
                self._last_hovered_col = idx
                break

    def _commit_last_offer_if_any(self) -> None:
        if not self._active_offer_ids:
            return
        if self._last_hovered_col is not None and 0 <= self._last_hovered_col < len(self._active_offer_ids):
            chosen_id = self._active_offer_ids[self._last_hovered_col]
            if chosen_id and chosen_id not in self._selected_augments:
                self._selected_augments.append(chosen_id)
                self._manual_style_id = None
                self._refresh_popup_content()
        self._has_completed_first_offer = True
        self._active_offer_ids = []
        self._active_card_rects_log = []
        self._last_hovered_col = None

    def _reset_match_state(self, new_hero_id: Optional[str]) -> None:
        self._current_hero_id = new_hero_id
        self._manual_style_id = None
        self._selected_augments.clear()
        self._has_completed_first_offer = False
        self._active_offer_ids = []
        self._last_hovered_col = None
        self._last_ui_signature = None
        self._refresh_popup_content()

    def _handle_scan_result(self, res: ScanTickResult) -> None:
        # 1) 局外：通过选人界面纯视觉同步英雄，并彻底隐藏游戏内浮窗
        if not res.game_running or res.window_rect is None:
            self._was_game_running = False
            self._last_game_time = 0.0
            self._game_rect_phys = None
            self._consecutive_idle_frames = 0
            self.badge_overlay.clear_badges()
            if not self.popup.isVisible():
                self.coin.hide()
                self._refresh_cached_overlay_rects()
            if res.champ_select_hero_id and res.champ_select_hero_id != self._current_hero_id:
                self._reset_match_state(res.champ_select_hero_id)
            return

        # 刚进入新对局（包括连玩两把相同英雄）：强制清空上一局的已选海克斯状态
        if not self._was_game_running:
            self._was_game_running = True
            self._last_game_time = 0.0
            self._reset_match_state(self._current_hero_id)

        # 2) 局内自动认英雄 + 暴击率 + 敌方阵容（来自官方 2999 只读端口）
        if res.live_snapshot is not None:
            if res.live_snapshot.game_time + 30.0 < self._last_game_time:
                self._reset_match_state(self._current_hero_id)
            self._last_game_time = max(self._last_game_time, res.live_snapshot.game_time)

            hid = self.store.resolve_hero_id(res.live_snapshot.hero_name) or self.store.resolve_hero_id(
                res.live_snapshot.raw_hero_name
            )
            if hid and hid != self._current_hero_id:
                self._reset_match_state(hid)
            self._enemy_comp = res.live_snapshot.enemy_comp
            self._player_stats = res.live_snapshot.player_stats

        self._position_coin(res.window_rect)
        if not self.settings.auto_hide_anchor or not self._has_completed_first_offer:
            if not self.coin.isVisible():
                self.coin.show()
                self._refresh_cached_overlay_rects()

        # 玩家切屏到后台时：只隐藏角标，绝不误判为“已选完海克斯”
        if not res.game_foreground or res.detected is None:
            self.badge_overlay.clear_badges()
            return

        detected = res.detected
        if detected.mode == "idle":
            self._consecutive_idle_frames += 1
            if self._consecutive_idle_frames >= 2:
                self.badge_overlay.clear_badges()
                self._commit_last_offer_if_any()
            return

        self._consecutive_idle_frames = 0
        if detected.mode == "augment_offer" and detected.card_rects:
            self._record_offer_hover(detected.card_rects, detected.augment_ids)

        sig = (
            detected.mode,
            tuple(detected.augment_ids),
            tuple(detected.shard_ids),
            tuple(detected.sticker_members),
            self._current_hero_id,
            self._manual_style_id,
            tuple(self._selected_augments),
            self._enemy_comp.physical_count,
            self._enemy_comp.magic_count,
            self._player_stats.crit_chance,
        )
        if sig == self._last_ui_signature:
            return
        self._last_ui_signature = sig

        if detected.mode == "augment_offer":
            ev = self.recommender.evaluate_offer(
                hero_ref=self._current_hero_id,
                offered_augments=detected.augment_ids,
                selected_augments=self._selected_augments,
                card_stickers=detected.sticker_members,
                manual_style_id=self._manual_style_id,
                enemy_comp=self._enemy_comp,
            )
            self._refresh_popup_content()
            if self.settings.click_through_badges and detected.card_rects:
                texts = [_format_augment_badge(c) for c in ev.cards]
                colors = [
                    "#5FD38D" if c.verdict == "留（首选）" else ("#FF7A6B" if c.verdict == "刷" else "#62A8FF")
                    for c in ev.cards
                ]
                self.badge_overlay.show_card_badges(res.window_rect, detected.card_rects, texts, colors)
        elif detected.mode == "anvil_offer":
            plan = self.recommender.resolve_playstyle(
                hero_id=self._current_hero_id,
                selected_augment_ids=self._selected_augments,
                manual_style_id=self._manual_style_id,
                enemy_comp=self._enemy_comp,
            )
            items = self.anvil_scorer.score_offer(
                offered_shards=detected.shard_ids,
                archetype=plan.archetype,
                selected_augments=self._selected_augments,
                enemy_comp=self._enemy_comp,
                player_stats=self._player_stats,
            )
            if self.settings.click_through_badges and detected.card_rects:
                texts = [_format_anvil_badge(r) for r in items]
                colors = [
                    "#5FD38D" if r.verdict == "留（首选）" else ("#FF7A6B" if r.verdict == "不选" else "#62A8FF")
                    for r in items
                ]
                self.badge_overlay.show_card_badges(res.window_rect, detected.card_rects, texts, colors)

    def shutdown(self) -> None:
        self._hover_poll.stop()
        self._hide_timer.stop()
        self._worker.stop()
        self.badge_overlay.close()
        self.popup.close()
        self.coin.close()
        self.tray.hide()
        self.settings.save()
        QApplication.quit()


def launch_overlay(start_demo: bool = False) -> int:
    app = QApplication(sys.argv)
    # 隐身模式下主窗口会 hide()，由托盘控制生命周期
    app.setQuitOnLastWindowClosed(False)
    store = DataStore()
    settings = Settings.load()
    controller = HaidouTrayController(store=store, settings=settings)
    if start_demo:
        controller._reset_match_state("21")
        controller._show_popup_near_coin()
    app.aboutToQuit.connect(controller.settings.save)
    return app.exec()
