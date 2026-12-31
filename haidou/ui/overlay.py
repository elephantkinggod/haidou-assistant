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
    QGridLayout,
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
from ..engine.recommender import AugmentRecommender, MergedBuildView
from ..vision.window import Rect, apply_win32_click_through, return_focus_to_game
from .theme import MINI_CARD_STYLESHEET
from .worker import BackgroundScanWorker, ScanTickResult

COIN_SIZE = 32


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
    """右上角常驻小按钮（32x32）：点击切换显示/隐藏出装内容，按钮本身始终保留。"""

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
        btn.setToolTip("点击隐藏或展开右上角出装内容")
        btn.setStyleSheet(
            f"QPushButton {{ background-color: rgba(15, 22, 34, 228); color: #F0E6D2; "
            f"border: 1.5px solid #C8AA6E; border-radius: {COIN_SIZE // 2}px; "
            f"font-weight: bold; font-size: 13px; }}"
            f"QPushButton:hover {{ border-color: #5CE1E6; color: #5CE1E6; }}"
        )
        btn.clicked.connect(self.clicked.emit)


class MiniBuildPopup(QWidget):
    """右上角可折叠的舒朗出装推荐卡：切换流派后立即将所选流派完整出装合并展示在上方网格中。"""

    style_selected = Signal(str)
    augment_removed = Signal(str)
    augment_picked = Signal(str)

    def __init__(self) -> None:
        super().__init__(None)
        self.setWindowFlags(
            Qt.WindowStaysOnTopHint
            | Qt.FramelessWindowHint
            | Qt.Tool
            | Qt.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setStyleSheet(MINI_CARD_STYLESHEET)
        self.setFixedWidth(420)
        self._picker_expanded = False

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        root = QFrame(self)
        root.setObjectName("MiniCardRoot")
        outer.addWidget(root)

        lay = QVBoxLayout(root)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(8)

        # 1) 顶部标题行：英雄名 + 当前流派加点
        head = QHBoxLayout()
        head.setSpacing(8)
        self.hero_lbl = QLabel("等待自动识别英雄")
        self.hero_lbl.setObjectName("HeroTitleLabel")
        head.addWidget(self.hero_lbl)
        head.addStretch(1)
        self.skill_lbl = QLabel("")
        self.skill_lbl.setObjectName("SkillOrderLabel")
        head.addWidget(self.skill_lbl)
        lay.addLayout(head)

        # 2) 局内已选海克斯胶囊行（未选时自动隐藏，不占空间）
        self.aug_row_widget = QWidget(root)
        self.aug_row_layout = QHBoxLayout(self.aug_row_widget)
        self.aug_row_layout.setContentsMargins(0, 0, 0, 0)
        self.aug_row_layout.setSpacing(6)
        self.aug_row_widget.hide()
        lay.addWidget(self.aug_row_widget)

        self.picker_row_widget = QWidget(root)
        self.picker_row_layout = QHBoxLayout(self.picker_row_widget)
        self.picker_row_layout.setContentsMargins(0, 0, 0, 0)
        self.picker_row_layout.setSpacing(6)
        self.picker_row_widget.hide()
        lay.addWidget(self.picker_row_widget)

        # 3) 核心推荐出装区（2列×3行编号网格，选中流派的完整装备直接融合展示于此）
        self.build_box = QFrame(root)
        self.build_box.setObjectName("BuildBox")
        box_lay = QVBoxLayout(self.build_box)
        box_lay.setContentsMargins(10, 8, 10, 10)
        box_lay.setSpacing(7)

        self.build_title_lbl = QLabel("推荐出装")
        self.build_title_lbl.setObjectName("SectionTitleLabel")
        box_lay.addWidget(self.build_title_lbl)

        self.items_grid = QGridLayout()
        self.items_grid.setContentsMargins(0, 0, 0, 0)
        self.items_grid.setHorizontalSpacing(8)
        self.items_grid.setVerticalSpacing(6)
        box_lay.addLayout(self.items_grid)

        self.build_box.hide()
        lay.addWidget(self.build_box)

        # 4) 流派切换栏（横向舒朗胶囊，点击即刻将对应流派装备合并进上方推荐）
        self.style_row_widget = QWidget(root)
        self.style_row_layout = QHBoxLayout(self.style_row_widget)
        self.style_row_layout.setContentsMargins(0, 2, 0, 0)
        self.style_row_layout.setSpacing(6)
        self.style_row_widget.hide()
        lay.addWidget(self.style_row_widget)

        # 5) 底部局势/联动提示
        self.tip_lbl = QLabel("")
        self.tip_lbl.setObjectName("MutedLabel")
        self.tip_lbl.setWordWrap(True)
        self.tip_lbl.hide()
        lay.addWidget(self.tip_lbl)

    @staticmethod
    def _clear_layout(layout) -> None:
        while layout.count():
            item = layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

    def _toggle_picker(self) -> None:
        self._picker_expanded = not self._picker_expanded
        self.picker_row_widget.setVisible(self._picker_expanded and self.picker_row_layout.count() > 0)
        self.adjustSize()

    def update_merged_view(
        self,
        view: MergedBuildView,
        recent_offer_chips: Optional[List[tuple]] = None,
    ) -> None:
        self.hero_lbl.setText(view.hero_name)
        self.skill_lbl.setText(f"加点  {view.primary_skill_order}" if view.primary_skill_order else "")

        # 渲染局内已选海克斯胶囊
        self._clear_layout(self.aug_row_layout)
        self._clear_layout(self.picker_row_layout)
        selected_ids = {aid for aid, _ in view.selected_augment_chips}
        candidates = [
            (aid, aname)
            for aid, aname in (recent_offer_chips or [])
            if aid and aid not in selected_ids
        ]

        if view.selected_augment_chips or candidates:
            lbl = QLabel("海克斯:")
            lbl.setObjectName("MutedLabel")
            self.aug_row_layout.addWidget(lbl)
            for aid, aname in view.selected_augment_chips[-4:]:
                short_name = aname[:5] + ("…" if len(aname) > 5 else "")
                chip = QPushButton(f"{short_name} ×")
                chip.setToolTip(f"已选「{aname}」（点击可移除误记）")
                chip.setStyleSheet(
                    "QPushButton { background-color: rgba(40, 56, 84, 210); color: #9ED8FF; "
                    "border: 1px solid #4E76A8; border-radius: 5px; padding: 2px 7px; font-size: 11px; }"
                    "QPushButton:hover { border-color: #FF7A6B; color: #FF9E94; }"
                )
                chip.clicked.connect(lambda _=False, x=aid: self.augment_removed.emit(x))
                self.aug_row_layout.addWidget(chip)
            if candidates:
                fix_btn = QPushButton("改选" if view.selected_augment_chips else "+记录")
                fix_btn.setToolTip("从刚刷出的海克斯中手动点选/纠错，实时刷新出装")
                fix_btn.setStyleSheet(
                    "QPushButton { background-color: rgba(24, 34, 52, 200); color: #C8AA6E; "
                    "border: 1px solid #6E5D3B; border-radius: 5px; padding: 2px 7px; font-size: 11px; }"
                    "QPushButton:hover { border-color: #FFE49E; color: #FFE49E; }"
                )
                fix_btn.clicked.connect(self._toggle_picker)
                self.aug_row_layout.addWidget(fix_btn)
            self.aug_row_layout.addStretch(1)
            self.aug_row_widget.show()

            for aid, aname in candidates[:4]:
                short_name = aname[:6] + ("…" if len(aname) > 6 else "")
                pbtn = QPushButton(f"+{short_name}")
                pbtn.setToolTip(f"记为已选「{aname}」并立刻重算出装")
                pbtn.setStyleSheet(
                    "QPushButton { background-color: rgba(20, 44, 36, 215); color: #7EE8A8; "
                    "border: 1px solid #3E8E63; border-radius: 5px; padding: 2px 7px; font-size: 11px; }"
                    "QPushButton:hover { border-color: #B4FFD2; color: #FFFFFF; }"
                )
                pbtn.clicked.connect(lambda _=False, x=aid: self._on_pick_clicked(x))
                self.picker_row_layout.addWidget(pbtn)
            self.picker_row_layout.addStretch(1)
            self.picker_row_widget.setVisible(self._picker_expanded and bool(candidates))
        else:
            self._picker_expanded = False
            self.aug_row_widget.hide()
            self.picker_row_widget.hide()

        # 渲染上方主推荐出装（完整包含当前所选流派的全部装备，流派专属装高亮标注）
        self._clear_layout(self.items_grid)
        display_items = list(view.active_items) if view.active_items else list(view.shared_items)
        active_diff_set = set()
        for sl in view.style_lines:
            if sl.is_active:
                active_diff_set = set(sl.diff_items)
                break

        if display_items:
            style_suffix = f" · {view.active_style_name}" if view.active_style_name else ""
            self.build_title_lbl.setText(f"推荐出装{style_suffix}")
            for idx, item_name in enumerate(display_items[:6]):
                is_style_specific = len(view.style_lines) > 1 and item_name in active_diff_set
                prefix = f"{idx + 1}. ★" if is_style_specific else f"{idx + 1}. "
                chip = QLabel(f"{prefix}{item_name}")
                chip.setObjectName("ItemChipAccent" if is_style_specific else "ItemChip")
                if is_style_specific:
                    chip.setToolTip(f"「{view.active_style_name}」专属核心装")
                self.items_grid.addWidget(chip, idx // 2, idx % 2)
            self.build_box.show()
        else:
            self.build_box.hide()

        # 渲染流派切换胶囊（横向紧凑排列，悬停预览差异装，点击后立即合并进上方推荐出装）
        self._clear_layout(self.style_row_layout)
        if len(view.style_lines) > 1:
            lbl = QLabel("流派:")
            lbl.setObjectName("MutedLabel")
            self.style_row_layout.addWidget(lbl)
            for sl in view.style_lines:
                tag_name = f"★{sl.name}" if sl.is_special else sl.name
                if sl.is_active:
                    tag_name = f"● {tag_name}"
                btn = QPushButton(tag_name)
                btn.setObjectName("StylePill")
                btn.setCheckable(True)
                btn.setChecked(sl.is_active)
                preview_items = " / ".join(sl.diff_items[:4]) if sl.diff_items else "与共用装一致"
                btn.setToolTip(f"点击切换「{sl.name}」并合并到上方出装\n加点：{sl.skill_order}\n特色装：{preview_items}")
                btn.clicked.connect(lambda _=False, sid=sl.style_id: self.style_selected.emit(sid))
                self.style_row_layout.addWidget(btn)
            self.style_row_layout.addStretch(1)
            self.style_row_widget.show()
        else:
            self.style_row_widget.hide()

        tip_parts = []
        if view.adapted_tags:
            tip_parts.append(" / ".join(view.adapted_tags[:2]))
        if "物理" in view.defense_tip or "法师" in view.defense_tip or "坦克" in view.defense_tip or "重伤" in view.defense_tip:
            tip_parts.append(view.defense_tip)
        if tip_parts:
            self.tip_lbl.setText(" · ".join(tip_parts))
            self.tip_lbl.show()
        else:
            self.tip_lbl.hide()
        self.adjustSize()

    def _on_pick_clicked(self, aug_id: str) -> None:
        self._picker_expanded = False
        self.picker_row_widget.hide()
        self.augment_picked.emit(aug_id)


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
        parts.append("暴击已满" if "暴击" in item.overflow_warning else "属性溢出")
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
        self._build_content_visible = True  # 默认一直显示出装内容，点击按钮切换隐藏/展开
        self._last_ui_signature: Optional[tuple] = None
        self._cached_overlay_rects_phys: List[Rect] = []

        # 自动追踪刚刚结束的 3 选 1 / 4 选 1 中，玩家鼠标最后指向哪一列（含 2 帧防抖与一键纠错候选）
        self._active_offer_ids: List[str] = []
        self._recent_offer_ids: List[str] = []
        self._active_card_rects_log: List[Rect] = []
        self._last_hovered_col: Optional[int] = None
        self._consecutive_idle_frames = 0

        self.coin.clicked.connect(self._toggle_popup)
        self.popup.style_selected.connect(self._on_style_selected)
        self.popup.augment_removed.connect(self._on_augment_removed)
        self.popup.augment_picked.connect(self._on_augment_picked)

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

        self.live_act = QAction("自动识别英雄与敌方出装 (2999端口)", menu)
        self.live_act.setCheckable(True)
        self.live_act.setChecked(self.settings.enable_live_client_api)
        self.live_act.toggled.connect(self._toggle_live_api)
        menu.addAction(self.live_act)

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
            "已就绪：进游戏后右上角默认显示合并流派出装，点「海」按钮可隐藏或展开出装内容。",
            QSystemTrayIcon.Information,
            2500,
        )

    def _on_tray_activated(self, reason) -> None:
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            self._show_popup_from_tray()

    def _toggle_live_api(self, checked: bool) -> None:
        self.settings.enable_live_client_api = checked
        self.settings.save()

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

    def _position_coin_and_popup(self, game_rect_phys: Optional[Rect]) -> None:
        self._game_rect_phys = game_rect_phys
        x, y = self._anchor_pos_logical()
        self.coin.move(x, y)
        px = max(8, x + COIN_SIZE - self.popup.width())
        py = y + COIN_SIZE + 6
        self.popup.move(px, py)
        self._refresh_cached_overlay_rects()

    def _show_popup_near_coin(self) -> None:
        self._build_content_visible = True
        self._refresh_popup_content()
        self._position_coin_and_popup(self._game_rect_phys)
        self.coin.show()
        self.popup.show()
        self._refresh_cached_overlay_rects()

    def _show_popup_from_tray(self) -> None:
        self._toggle_popup()

    def _toggle_popup(self) -> None:
        """点一下隐藏出装内容，再点一下重新显示；右上角按钮本身始终保留。"""
        self._build_content_visible = not self.popup.isVisible()
        self._position_coin_and_popup(self._game_rect_phys)
        self.coin.show()
        if self._build_content_visible:
            self._refresh_popup_content()
            self.popup.show()
        else:
            self.popup.hide()
        self._refresh_cached_overlay_rects()
        return_focus_to_game()

    def _on_style_selected(self, style_id: str) -> None:
        self._manual_style_id = style_id
        self._last_ui_signature = None
        self._refresh_popup_content()
        return_focus_to_game()

    def _on_augment_removed(self, aug_id: str) -> None:
        if aug_id in self._selected_augments:
            self._selected_augments.remove(aug_id)
            self._manual_style_id = None
            self._last_ui_signature = None
            self._refresh_popup_content()
        return_focus_to_game()

    def _on_augment_picked(self, aug_id: str) -> None:
        if not aug_id:
            return
        # 若刚自动记录了同轮的另一张海克斯，一键纠错时自动替换掉同轮误记的那张
        if self._recent_offer_ids and self._selected_augments:
            last_sel = self._selected_augments[-1]
            if last_sel in self._recent_offer_ids and last_sel != aug_id:
                self._selected_augments.pop()
        if aug_id not in self._selected_augments:
            self._selected_augments.append(aug_id)
        self._manual_style_id = None
        self._last_ui_signature = None
        self._refresh_popup_content()
        return_focus_to_game()

    def _refresh_popup_content(self) -> None:
        view = self.recommender.build_merged_view(
            hero_id=self._current_hero_id,
            selected_augment_ids=self._selected_augments,
            manual_style_id=self._manual_style_id,
            enemy_comp=self._enemy_comp,
            max_styles=3,
        )
        recent_chips = [
            (aid, self.store.augment_name(aid))
            for aid in self._recent_offer_ids
            if aid
        ]
        self.popup.update_merged_view(view, recent_offer_chips=recent_chips)
        self.status_action.setText(f"当前：{view.hero_name} ({view.primary_skill_order})")
        if self.coin.isVisible():
            self._position_coin_and_popup(self._game_rect_phys)

    def _record_offer_hover(self, card_rects_phys: List[Rect], augment_ids: List[str]) -> None:
        dpr = _screen_dpr(self.badge_overlay)
        self._active_offer_ids = list(augment_ids)
        self._recent_offer_ids = [aid for aid in augment_ids if aid]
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
        else:
            # 即使未能自动确定悬停列，也刷新弹出「+记录」快捷入口方便一键补录
            self._refresh_popup_content()
        self._active_offer_ids = []
        self._active_card_rects_log = []
        self._last_hovered_col = None

    def _reset_match_state(self, new_hero_id: Optional[str]) -> None:
        self._current_hero_id = new_hero_id
        self._manual_style_id = None
        self._selected_augments.clear()
        self._build_content_visible = True
        self._active_offer_ids = []
        self._recent_offer_ids = []
        self._last_hovered_col = None
        self._last_ui_signature = None
        self._refresh_popup_content()

    def _handle_scan_result(self, res: ScanTickResult) -> None:
        # 1) 局外：通过选人界面纯视觉同步英雄，并隐藏游戏内浮窗
        if not res.game_running or res.window_rect is None:
            self._was_game_running = False
            self._last_game_time = 0.0
            self._game_rect_phys = None
            self._consecutive_idle_frames = 0
            self.badge_overlay.clear_badges()
            if self.popup.isVisible():
                self.popup.hide()
            if self.coin.isVisible():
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

        # 2) 局内自动认英雄 + 暴击率 + 敌方实际出装构成（来自官方 2999 只读端口）
        if res.live_snapshot is not None:
            if res.live_snapshot.game_time + 30.0 < self._last_game_time:
                self._reset_match_state(self._current_hero_id)
            self._last_game_time = max(self._last_game_time, res.live_snapshot.game_time)

            hid = self.store.resolve_hero_id(res.live_snapshot.hero_name) or self.store.resolve_hero_id(
                res.live_snapshot.raw_hero_name
            )
            prev_comp = (
                self._enemy_comp.physical_count,
                self._enemy_comp.magic_count,
                self._enemy_comp.tank_count,
                self._enemy_comp.heal_count,
            )
            self._enemy_comp = res.live_snapshot.enemy_comp
            self._player_stats = res.live_snapshot.player_stats
            new_comp = (
                self._enemy_comp.physical_count,
                self._enemy_comp.magic_count,
                self._enemy_comp.tank_count,
                self._enemy_comp.heal_count,
            )
            if hid and hid != self._current_hero_id:
                self._reset_match_state(hid)
            elif new_comp != prev_comp:
                # 对面买了非常规装备导致阵容构成变化时，立刻动态刷新右上角出装推荐
                self._refresh_popup_content()

        # 右上角常驻按钮 + 默认常显出装内容（点击按钮仅隐藏/展开出装内容）
        self._position_coin_and_popup(res.window_rect)
        if not self.coin.isVisible():
            self.coin.show()
        if self._build_content_visible and not self.popup.isVisible():
            self.popup.show()
        elif not self._build_content_visible and self.popup.isVisible():
            self.popup.hide()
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
            self._enemy_comp.tank_count,
            self._enemy_comp.heal_count,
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
