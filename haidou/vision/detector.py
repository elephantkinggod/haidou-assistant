"""低延迟纯外部画面识别器：单线程 OCR、rec-only 纯认字加速、卡片与选人界面自识别。

性能优化亮点（学习并融合 czgreat/aramhex 实测架构）：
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

# 16:9 对局三选一卡片右上角心之钢贴纸角标区域
DEFAULT_STICKER_BOXES_16_9: Tuple[Tuple[float, float, float, float], ...] = (
    (0.3520, 0.2550, 0.3980, 0.3200),
    (0.5440, 0.2550, 0.5900, 0.3200),
    (0.7360, 0.2550, 0.7820, 0.3200),
)

# 客户端选人大厅 (1920x1080 基准，参考 czgreat/aramhex champselect.py)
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
        if bgr_crop is None or bgr_crop.size == 0:
            return None
        try:
            import cv2
            import numpy as np

            cv2.setNumThreads(1)
            hsv = cv2.cvtColor(bgr_crop, cv2.COLOR_BGR2HSV)
            sat_mask = (hsv[:, :, 1] >= 90) & (hsv[:, :, 2] >= 95)
            if float(np.mean(sat_mask)) < 0.08:
                return None
            mean_h = float(np.mean(hsv[:, :, 0][sat_mask]))
            mean_s = float(np.mean(hsv[:, :, 1][sat_mask]))
            mean_v = float(np.mean(hsv[:, :, 2][sat_mask]))
            return self.stickers.detect_from_hsv_mean(mean_h, mean_s, mean_v)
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

        if aug_count >= 2 and aug_count >= shard_count:
            return DetectedScreenState(
                mode="augment_offer",
                augment_ids=[x or "" for x in aug_hits],
                sticker_members=stickers_out,
                card_rects=rects,
                raw_texts=list(card_texts),
            )
        if shard_count >= 2:
            return DetectedScreenState(
                mode="anvil_offer",
                shard_ids=[x or "" for x in shard_hits],
                card_rects=rects,
                raw_texts=list(card_texts),
            )
        return DetectedScreenState(mode="idle", raw_texts=list(card_texts))

    def scan_game_window(
        self,
        window_rect: Rect,
        overlay_rects: Sequence[Rect] = (),
        force: bool = False,
    ) -> DetectedScreenState:
        """极低负载扫描：仅截 4.7% 高度标题窄带，经指纹+严格暗底门控后，再做 rec-only 秒级认字。"""
        title_rects = scale_rel_boxes_to_window(window_rect, DEFAULT_TITLE_BOXES_16_9)
        min_x = min(r.left for r in title_rects)
        min_y = min(r.top for r in title_rects)
        max_x = max(r.right for r in title_rects)
        max_y = max(r.bottom for r in title_rects)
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

        texts: List[str] = []
        img_h, img_w = img.shape[:2]
        for t_rect in title_rects:
            tx0 = max(0, min(img_w - 1, t_rect.left - title_band.left))
            ty0 = max(0, min(img_h - 1, t_rect.top - title_band.top))
            tx1 = max(tx0 + 1, min(img_w, t_rect.right - title_band.left))
            ty1 = max(ty0 + 1, min(img_h, t_rect.bottom - title_band.top))
            texts.append(self._ocr_rec_line(img[ty0:ty1, tx0:tx1]))

        prelim = self.classify_texts(texts, card_rects=title_rects)
        if prelim.mode == "augment_offer":
            sticker_rects = scale_rel_boxes_to_window(window_rect, DEFAULT_STICKER_BOXES_16_9)
            hints: List[Optional[str]] = []
            for idx, s_rect in enumerate(sticker_rects):
                s_img = self.capturer.grab_rect(s_rect)
                s_img = mask_overlay_regions(s_img, (s_rect.left, s_rect.top), overlay_rects)
                hint = self._detect_sticker_in_crop(s_img)
                hints.append(hint or prelim.sticker_members[idx])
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
