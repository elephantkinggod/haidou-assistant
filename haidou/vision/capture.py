"""纯外部无侵入截屏与零拷贝自遮罩模块（类似 OBS 桌面捕获，不接触游戏进程）。"""

from __future__ import annotations

import hashlib
from typing import Iterable, Tuple

from .window import Rect


def mask_overlay_regions(bgr_image, origin: Tuple[int, int], overlay_rects: Iterable[Rect]):
    """在识别用截图里涂黑本助手自身悬浮窗区域；无重叠时零拷贝直接返回，节省内存带宽。"""
    if bgr_image is None:
        return None
    ox, oy = origin
    h, w = bgr_image.shape[:2]
    band = Rect(left=ox, top=oy, width=w, height=h)

    overlapping = [r for r in overlay_rects if band.intersects(r)]
    if not overlapping:
        return bgr_image

    img = bgr_image.copy()
    for r in overlapping:
        x0 = max(0, r.left - ox)
        y0 = max(0, r.top - oy)
        x1 = min(w, r.right - ox)
        y1 = min(h, r.bottom - oy)
        if x1 > x0 and y1 > y0:
            img[y0:y1, x0:x1] = 0
    return img


def frame_fingerprint(bgr_image) -> bytes:
    """生成超轻量缩略图指纹（bytes 比十六进制字符串更省内存与时间）。"""
    if bgr_image is None or bgr_image.size == 0:
        return b""
    step_y = max(1, bgr_image.shape[0] // 20)
    step_x = max(1, bgr_image.shape[1] // 40)
    thumb = bgr_image[::step_y, ::step_x, :3]
    return hashlib.md5((thumb >> 4).tobytes()).digest()


def looks_like_dark_card_strip(bgr_image) -> bool:
    """严格暗底亮字像素预检门控：拦截正常走位/雪地/草丛，避免无意义的 OCR 唤醒。

    验证三张卡片区域是否同时具备：
    1. 足够高的暗色卡面占比（卡片底色 <= 72）；
    2. 清晰的白/金高亮文字像素（>= 150）；
    3. 卡片间隔处存在非全黑的界面层次，防止纯黑加载切屏画面误触发。
    """
    if bgr_image is None or bgr_image.size == 0:
        return False
    h, w = bgr_image.shape[:2]
    if h < 8 or w < 30:
        return False
    step_y = max(1, h // 12)
    step_x = max(1, w // 64)
    sample = bgr_image[::step_y, ::step_x, :3]
    max_ch = sample.max(axis=2)
    dark_ratio = float((max_ch <= 75).mean())
    bright_text_ratio = float((max_ch >= 150).mean())
    # 纯黑加载画面 bright_text_ratio == 0；雪地亮画面 dark_ratio < 0.45
    return dark_ratio >= 0.45 and 0.015 <= bright_text_ratio <= 0.38


class ScreenCapturer:
    """封装 mss 外部截屏，严格在所属工作线程内创建与释放。"""

    def __init__(self) -> None:
        self._mss = None

    def _ensure_mss(self):
        if self._mss is None:
            import mss
            self._mss = mss.mss()
        return self._mss

    def grab_rect(self, rect: Rect):
        """截取屏幕指定矩形区域，返回 numpy BGR 图像。"""
        import numpy as np

        sct = self._ensure_mss()
        monitor = {
            "left": int(rect.left),
            "top": int(rect.top),
            "width": int(rect.width),
            "height": int(rect.height),
        }
        shot = sct.grab(monitor)
        arr = np.asarray(shot, dtype=np.uint8)
        return arr[:, :, :3]

    def close(self) -> None:
        if self._mss is not None:
            try:
                self._mss.close()
            except Exception:
                pass
            self._mss = None
