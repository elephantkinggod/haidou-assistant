"""低延迟纯外部画面识别器：单线程 OCR、rec-only 纯认字加速、卡片与选人界面自识别。

性能优化设计：
1. 强制锁定 ONNX Runtime / OpenCV 单核单线程推理，绝不抢游戏帧率；
2. 已知卡片标题固定区域，跳过最耗时的文字框检测 (det) 和方向分类 (cls)，缩放到 48px 高直跑 rec-only；
3. 支持启动后台静默预热模型，第一次弹出海克斯三选一时秒出结果；
4. 新增选人界面纯视觉英雄自识别：抓取客户端左侧我方 5 栏，自动认出金色名字行即本局自选英雄。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import List, Optional, Sequence, Tuple

from ..data_store import DataStore
from ..engine.stickers import HeartsteelStickerEngine
from .capture import ScreenCapturer, frame_fingerprint, looks_like_dark_card_strip, mask_overlay_regions
from .matcher import NameMatcher
from .window import Rect

# 16:9 对局三选一卡片标题区域
DEFAULT_TITLE_BOXES_16_9: Tuple[Tuple[float, float, float, float], ...] = (
    (0.2309, 0.3869, 0.3923, 0.4335),
    (0.4231, 0.3869, 0.5845, 0.4335),
    (0.6152, 0.3869, 0.7767, 0.4335),
)

# 16:9 特殊城邦（如戏命师城邦）四选一卡片标题区域（4 卡水平居中对称分布）
FOUR_CARD_TITLE_BOXES_16_9: Tuple[Tuple[float, float, float, float], ...] = (
    (0.1450, 0.3869, 0.3030, 0.4335),
    (0.3290, 0.3869, 0.4870, 0.4335),
    (0.5130, 0.3869, 0.6710, 0.4335),
    (0.6970, 0.3869, 0.8550, 0.4335),
)

# 16:9 对局三选一卡片右上角心之钢贴纸角标区域
DEFAULT_STICKER_BOXES_16_9: Tuple[Tuple[float, float, float, float], ...] = (
    (0.3520, 0.2550, 0.3980, 0.3200),
    (0.5440, 0.2550, 0.5900, 0.3200),
    (0.7360, 0.2550, 0.7820, 0.3200),
)

# 16:9 特殊城邦四选一卡片右上角心之钢贴纸角标区域
FOUR_CARD_STICKER_BOXES_16_9: Tuple[Tuple[float, float, float, float], ...] = (
    (0.2600, 0.2550, 0.3080, 0.3200),
    (0.4440, 0.2550, 0.4920, 0.3200),
    (0.6280, 0.2550, 0.6760, 0.3200),
    (0.8120, 0.2550, 0.8600, 0.3200),
)

# 4 卡外侧快速探针区域（区分 3 选 1 与 戏命师城邦 4 选 1）
FOUR_CARD_OUTER_PROBES_16_9: Tuple[Tuple[float, float, float, float], ...] = (
    (0.1480, 0.3880, 0.2200, 0.4320),
    (0.7800, 0.3880, 0.8520, 0.4320),
)

# 客户端选人大厅相对坐标 (1920x1080 基准)
CLIENT_MARKER_BOX = (420 / 1920, 28 / 1080, 500 / 1920, 64 / 1080)  # "可用" 标志位
CLIENT_TEAM_NAME_BOXES: Tuple[Tuple[float, float, float, float], ...] = tuple(
    (188 / 1920, (176 + 120 * i) / 1080, 330 / 1920, (206 + 120 * i) / 1080)
    for i in range(5)
)
CLIENT_BENCH_BOXES: Tuple[Tuple[float, float, float, float], ...] = tuple(
    ((528 + 88 * i) / 1920, 16 / 1080, (600 + 88 * i) / 1920, 88 / 1080)
    for i in range(10)
)

REC_TARGET_HEIGHT = 48


@dataclass
class DetectedScreenState:
    mode: str = "idle"                     # "idle" / "augment_offer" / "anvil_offer"
    augment_ids: List[str] = field(default_factory=list)
    shard_ids: List[str] = field(default_factory=list)
    sticker_members: List[Optional[str]] = field(default_factory=list)
    card_rects: List[Rect] = field(default_factory=list)
    raw_texts: List[str] = field(default_factory=list)
    layout_mode: str = "3_choice"          # "3_choice" / "4_choice"（戏命师城邦等四选一）


def scale_rel_boxes_to_window(
    window_rect: Rect,
    rel_boxes: Sequence[Tuple[float, float, float, float]],
) -> List[Rect]:
    """将 16:9 基准相对坐标按「等高水平居中」换算到任意分辨率，并安全裁剪到窗口边界内。"""
    h = max(1, window_rect.height)
    w = max(1, window_rect.width)
    virtual_w = h * (16.0 / 9.0)
    offset_x = (w - virtual_w) / 2.0

    out: List[Rect] = []
    for x0, y0, x1, y1 in rel_boxes:
        raw_l = int(round(window_rect.left + offset_x + x0 * virtual_w))
        raw_t = int(round(window_rect.top + y0 * h))
        raw_r = int(round(window_rect.left + offset_x + x1 * virtual_w))
        raw_b = int(round(window_rect.top + y1 * h))

        left = max(window_rect.left, min(window_rect.right - 8, raw_l))
        top = max(window_rect.top, min(window_rect.bottom - 8, raw_t))
        right = max(left + 8, min(window_rect.right, raw_r))
        bottom = max(top + 8, min(window_rect.bottom, raw_b))
        out.append(Rect(left=left, top=top, width=right - left, height=bottom - top))
    return out


def scale_client_boxes_to_rect(
    client_rect: Rect,
    rel_boxes: Sequence[Tuple[float, float, float, float]],
) -> List[Rect]:
    """客户端选人大厅按客户区等比缩放换算。"""
    w = max(1, client_rect.width)
    h = max(1, client_rect.height)
    out: List[Rect] = []
    for x0, y0, x1, y1 in rel_boxes:
        left = max(client_rect.left, int(round(client_rect.left + x0 * w)))
        top = max(client_rect.top, int(round(client_rect.top + y0 * h)))
        right = min(client_rect.right, max(left + 8, int(round(client_rect.left + x1 * w))))
        bottom = min(client_rect.bottom, max(top + 8, int(round(client_rect.top + y1 * h))))
        out.append(Rect(left=left, top=top, width=right - left, height=bottom - top))
    return out


def prepare_rec_crop(bgr_crop):
    """将裁好的标题条等比缩放到 48px 高度（PaddleOCR 识别最佳输入尺寸），显著降低耗时。"""
    if bgr_crop is None or bgr_crop.size == 0:
        return bgr_crop
    h, w = bgr_crop.shape[:2]
    if h <= 0 or w <= 0 or h == REC_TARGET_HEIGHT:
        return bgr_crop
    try:
        import cv2

        cv2.setNumThreads(1)
        new_w = max(8, int(round(w * (REC_TARGET_HEIGHT / h))))
        interp = cv2.INTER_AREA if h > REC_TARGET_HEIGHT else cv2.INTER_LINEAR
        return cv2.resize(bgr_crop, (new_w, REC_TARGET_HEIGHT), interpolation=interp)
    except Exception:
        return bgr_crop


def is_gold_text_crop(bgr_crop) -> bool:
    """选人界面左侧列表里，玩家自己那一行的英雄称号呈金色高亮字样。"""
    if bgr_crop is None or bgr_crop.size == 0:
        return False
    try:
        b = bgr_crop[:, :, 0].astype("int16")
        g = bgr_crop[:, :, 1].astype("int16")
        r = bgr_crop[:, :, 2].astype("int16")
        gold_mask = (r >= 145) & (g >= 115) & (b <= 115) & ((r - b) >= 45)
        return float(gold_mask.mean()) >= 0.015
    except Exception:
        return False


class ScreenOfferDetector:
    """外部截屏识别海克斯三选一、锻体碎片、心之钢贴纸与选人界面英雄。"""

    def __init__(self, store: DataStore) -> None:
        self.store = store
        self.matcher = NameMatcher(store)
        self.stickers = HeartsteelStickerEngine(store)
        self.capturer = ScreenCapturer()
        self._ocr = None
        self._warmed = False
        self._last_fp: bytes = b""
        self._last_state: DetectedScreenState = DetectedScreenState()
        self._last_cs_fp: bytes = b""
        self._last_cs_hero_id: Optional[str] = None

    def _ensure_ocr(self):
        if self._ocr is None:
            # 强制单核单线程，绝对不与游戏抢 CPU
            os.environ.setdefault("OMP_NUM_THREADS", "1")
            os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
            os.environ.setdefault("MKL_NUM_THREADS", "1")
            try:
                import cv2
                cv2.setNumThreads(1)
            except Exception:
                pass
            from rapidocr_onnxruntime import RapidOCR

            try:
                self._ocr = RapidOCR(intra_op_num_threads=1, inter_op_num_threads=1)
            except TypeError:
                self._ocr = RapidOCR()
        return self._ocr

    def warmup_ocr(self) -> None:
        """后台静默预热 OCR 模型，避免第一次弹出海克斯卡时卡顿。"""
        if self._warmed:
            return
        try:
            import numpy as np

            dummy = np.zeros((REC_TARGET_HEIGHT, 160, 3), dtype=np.uint8)
            self._ocr_rec_line(dummy)
            self._warmed = True
        except Exception:
            pass

    def _ocr_rec_line(self, bgr_crop) -> str:
        """单行直认模式（rec-only）：跳过文字检测和方向分类，单卡识别耗时压至 ~20ms。"""
        ocr = self._ensure_ocr()
        resized = prepare_rec_crop(bgr_crop)
        try:
            result, _ = ocr(resized, use_det=False, use_cls=False, use_rec=True)
        except TypeError:
            result, _ = ocr(resized)
        if not result:
            return ""
        # rapidocr_onnxruntime 在 use_det=False 时常返回 [('文本', 置信度)] 或 [[box, '文本', conf]]
        parts: List[str] = []
        for item in result:
            if isinstance(item, (list, tuple)):
                if len(item) >= 2 and isinstance(item[0], str):
                    parts.append(item[0].strip())
                elif len(item) >= 2 and isinstance(item[1], str):
                    parts.append(item[1].strip())
        return "".join(parts)

    def _detect_sticker_in_crop(self, bgr_crop) -> Optional[str]:
        """仅基于明确贴纸文字特征识别心之钢成员，避免普通金卡/棱彩卡动态流光触发假贴纸闪烁。"""
        if bgr_crop is None or bgr_crop.size == 0:
            return None
        try:
            # 只有贴纸区域同时存在清晰文字对比度时才做高阈值文本确认，彻底杜绝纯颜色误报
            if not looks_like_dark_card_strip(bgr_crop):
                return None
            txt = self._ocr_rec_line(bgr_crop)
            if not txt:
                return None
            member, score = self.matcher.match_sticker(txt, min_score=88.0)
            return member if score >= 88.0 else None
        except Exception:
            return None

    def classify_texts(
        self,
        card_texts: Sequence[str],
        sticker_hints: Optional[Sequence[Optional[str]]] = None,
        card_rects: Optional[Sequence[Rect]] = None,
    ) -> DetectedScreenState:
        aug_hits: List[Optional[str]] = []
        shard_hits: List[Optional[str]] = []
        stickers_out: List[Optional[str]] = []

        for idx, txt in enumerate(card_texts):
            aid, _ = self.matcher.match_augment(txt)
            sid, _ = self.matcher.match_shard(txt)
            aug_hits.append(aid)
            shard_hits.append(sid)

            hint = sticker_hints[idx] if (sticker_hints and idx < len(sticker_hints)) else None
            if not hint:
                m_id, _ = self.matcher.match_sticker(txt)
                hint = m_id
            stickers_out.append(hint)

        aug_count = sum(1 for x in aug_hits if x)
        shard_count = sum(1 for x in shard_hits if x)
        rects = list(card_rects) if card_rects else []
        layout_mode = "4_choice" if len(card_texts) >= 4 else "3_choice"

        if aug_count >= 2 and aug_count >= shard_count:
            return DetectedScreenState(
                mode="augment_offer",
                augment_ids=[x or "" for x in aug_hits],
                sticker_members=stickers_out,
                card_rects=rects,
                raw_texts=list(card_texts),
                layout_mode=layout_mode,
            )
        if shard_count >= 2:
            return DetectedScreenState(
                mode="anvil_offer",
                shard_ids=[x or "" for x in shard_hits],
                card_rects=rects,
                raw_texts=list(card_texts),
                layout_mode=layout_mode,
            )
        return DetectedScreenState(mode="idle", raw_texts=list(card_texts), layout_mode=layout_mode)

    def _ocr_boxes_in_band(self, img, band: Rect, boxes: Sequence[Rect]) -> List[str]:
        texts: List[str] = []
        img_h, img_w = img.shape[:2]
        for t_rect in boxes:
            tx0 = max(0, min(img_w - 1, t_rect.left - band.left))
            ty0 = max(0, min(img_h - 1, t_rect.top - band.top))
            tx1 = max(tx0 + 1, min(img_w, t_rect.right - band.left))
            ty1 = max(ty0 + 1, min(img_h, t_rect.bottom - band.top))
            texts.append(self._ocr_rec_line(img[ty0:ty1, tx0:tx1]))
        return texts

    def _slice_rect_from_band(self, img, band: Rect, sub: Rect):
        img_h, img_w = img.shape[:2]
        x0 = max(0, min(img_w - 1, sub.left - band.left))
        y0 = max(0, min(img_h - 1, sub.top - band.top))
        x1 = max(x0 + 1, min(img_w, sub.right - band.left))
        y1 = max(y0 + 1, min(img_h, sub.bottom - band.top))
        return img[y0:y1, x0:x1]

    def scan_game_window(
        self,
        window_rect: Rect,
        overlay_rects: Sequence[Rect] = (),
        force: bool = False,
    ) -> DetectedScreenState:
        """极低负载扫描：单次截取 4.7% 高度宽标题窄带，自动兼容常规 3 选 1 与特殊城邦（如戏命师）4 选 1。"""
        rects_3 = scale_rel_boxes_to_window(window_rect, DEFAULT_TITLE_BOXES_16_9)
        rects_4 = scale_rel_boxes_to_window(window_rect, FOUR_CARD_TITLE_BOXES_16_9)
        probes_4 = scale_rel_boxes_to_window(window_rect, FOUR_CARD_OUTER_PROBES_16_9)

        all_rects = rects_3 + rects_4
        min_x = min(r.left for r in all_rects)
        min_y = min(r.top for r in all_rects)
        max_x = max(r.right for r in all_rects)
        max_y = max(r.bottom for r in all_rects)
        title_band = Rect(left=min_x, top=min_y, width=max_x - min_x, height=max_y - min_y)

        img = self.capturer.grab_rect(title_band)
        img = mask_overlay_regions(img, (title_band.left, title_band.top), overlay_rects)

        fp = frame_fingerprint(img)
        if not force and fp and fp == self._last_fp:
            return self._last_state
        self._last_fp = fp

        if not force and not looks_like_dark_card_strip(img):
            self._last_state = DetectedScreenState(mode="idle")
            return self._last_state

        # 快速检测外侧 4 卡探针：戏命师城邦 4 选 1 时左右最外侧均存在暗底卡片标题条
        outer_dark = all(
            looks_like_dark_card_strip(self._slice_rect_from_band(img, title_band, p))
            for p in probes_4
        )

        prelim = DetectedScreenState(mode="idle")
        if outer_dark:
            texts_4 = self._ocr_boxes_in_band(img, title_band, rects_4)
            cand_4 = self.classify_texts(texts_4, card_rects=rects_4)
            hits_4 = sum(1 for x in (cand_4.augment_ids or cand_4.shard_ids) if x)
            if cand_4.mode != "idle" and hits_4 >= 3:
                prelim = cand_4
            else:
                texts_3 = self._ocr_boxes_in_band(img, title_band, rects_3)
                cand_3 = self.classify_texts(texts_3, card_rects=rects_3)
                hits_3 = sum(1 for x in (cand_3.augment_ids or cand_3.shard_ids) if x)
                prelim = cand_4 if (cand_4.mode != "idle" and hits_4 > hits_3) else cand_3
        else:
            texts_3 = self._ocr_boxes_in_band(img, title_band, rects_3)
            cand_3 = self.classify_texts(texts_3, card_rects=rects_3)
            if cand_3.mode != "idle":
                prelim = cand_3
            else:
                # 兜底：若 3 卡未对齐（例如 4 选 1 场景外侧被特效提亮），补试 4 卡布局
                texts_4 = self._ocr_boxes_in_band(img, title_band, rects_4)
                cand_4 = self.classify_texts(texts_4, card_rects=rects_4)
                if cand_4.mode != "idle":
                    prelim = cand_4

        if prelim.mode == "augment_offer":
            sticker_boxes = (
                FOUR_CARD_STICKER_BOXES_16_9
                if prelim.layout_mode == "4_choice"
                else DEFAULT_STICKER_BOXES_16_9
            )
            sticker_rects = scale_rel_boxes_to_window(window_rect, sticker_boxes)
            hints: List[Optional[str]] = []
            for idx, s_rect in enumerate(sticker_rects):
                s_img = self.capturer.grab_rect(s_rect)
                s_img = mask_overlay_regions(s_img, (s_rect.left, s_rect.top), overlay_rects)
                hint = self._detect_sticker_in_crop(s_img)
                existing = prelim.sticker_members[idx] if idx < len(prelim.sticker_members) else None
                hints.append(hint or existing)
            prelim.sticker_members = hints

        self._last_state = prelim
        return self._last_state

    def scan_champ_select_self_hero(self, client_rect: Rect) -> Optional[str]:
        """纯视觉选人兜底识别：确认在选人界面后，识别左侧金色字行对应的己方英雄 ID。"""
        marker_rect = scale_client_boxes_to_rect(client_rect, [CLIENT_MARKER_BOX])[0]
        m_img = self.capturer.grab_rect(marker_rect)
        if "可用" not in self._ocr_rec_line(m_img):
            self._last_cs_fp = b""
            return None

        name_rects = scale_client_boxes_to_rect(client_rect, CLIENT_TEAM_NAME_BOXES)
        min_x = min(r.left for r in name_rects)
        min_y = min(r.top for r in name_rects)
        max_x = max(r.right for r in name_rects)
        max_y = max(r.bottom for r in name_rects)
        band = Rect(left=min_x, top=min_y, width=max_x - min_x, height=max_y - min_y)

        img = self.capturer.grab_rect(band)
        fp = frame_fingerprint(img)
        if fp and fp == self._last_cs_fp and self._last_cs_hero_id:
            return self._last_cs_hero_id
        self._last_cs_fp = fp

        img_h, img_w = img.shape[:2]
        # 先找金色字行（玩家自己）
        ordered_rects = sorted(
            name_rects,
            key=lambda r: is_gold_text_crop(
                img[
                    max(0, r.top - band.top):min(img_h, r.bottom - band.top),
                    max(0, r.left - band.left):min(img_w, r.right - band.left),
                ]
            ),
            reverse=True,
        )
        for r in ordered_rects[:2]:
            crop = img[
                max(0, r.top - band.top):min(img_h, r.bottom - band.top),
                max(0, r.left - band.left):min(img_w, r.right - band.left),
            ]
            txt = self._ocr_rec_line(crop)
            hid, _ = self.matcher.match_hero(txt)
            if hid:
                self._last_cs_hero_id = hid
                return hid
        return None

    def close(self) -> None:
        self.capturer.close()
