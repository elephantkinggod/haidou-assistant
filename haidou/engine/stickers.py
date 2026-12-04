"""3.36 新2：心之钢贴纸识别与流派加权模块。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional

from ..data_store import DataStore


@dataclass(frozen=True)
class StickerEvaluation:
    member_id: str
    member_name: str
    effect: str
    bonus_pp: float
    badge_text: str


class HeartsteelStickerEngine:
    """识别海克斯卡片附带的心之钢成员贴纸，并按当前流派计算额外评分权重。"""

    def __init__(self, store: DataStore) -> None:
        self.store = store
        self._alias_map: Dict[str, str] = {}
        self._rebuild_aliases()

    def _rebuild_aliases(self) -> None:
        self._alias_map = {}
        members = self.store.stickers.get("members", {})
        for mid, info in members.items():
            self._alias_map[mid.lower()] = mid
            name = str(info.get("name", "")).strip()
            if name:
                self._alias_map[name] = mid
            for alias in info.get("aliases", []):
                self._alias_map[str(alias).strip().lower()] = mid
                self._alias_map[str(alias).strip()] = mid

    def resolve_member(self, ref: Optional[str]) -> Optional[str]:
        if not ref:
            return None
        key = str(ref).strip()
        if key in self._alias_map:
            return self._alias_map[key]
        if key.lower() in self._alias_map:
            return self._alias_map[key.lower()]
        for alias, mid in self._alias_map.items():
            if len(alias) >= 2 and alias in key:
                return mid
        return None

    def evaluate(self, sticker_ref: Optional[str], archetype: str) -> Optional[StickerEvaluation]:
        mid = self.resolve_member(sticker_ref)
        if not mid:
            return None
        info = self.store.stickers.get("members", {}).get(mid)
        if not info:
            return None
        bonuses = info.get("archetype_bonus", {})
        bonus = float(bonuses.get(archetype, 0.8))
        name = str(info.get("name", mid))
        effect = str(info.get("effect", ""))
        return StickerEvaluation(
            member_id=mid,
            member_name=name,
            effect=effect,
            bonus_pp=round(bonus, 2),
            badge_text=f"贴纸 {name} +{bonus:g}（{effect}）",
        )

    def detect_from_hsv_mean(self, h: float, s: float, v: float) -> Optional[str]:
        """纯视觉辅助：根据卡面贴纸角标区域的 HSV 均值匹配心之钢成员。"""
        if s < 85 or v < 95:
            return None
        best_mid: Optional[str] = None
        best_dist = 999.0
        for mid, info in self.store.stickers.get("members", {}).items():
            sig = info.get("hsv_signature")
            if not sig:
                continue
            h_lo, h_hi = sig["h"]
            s_lo, s_hi = sig["s"]
            v_lo, v_hi = sig["v"]
            if h_lo <= h <= h_hi and s_lo <= s <= s_hi and v_lo <= v <= v_hi:
                center_h = (h_lo + h_hi) / 2.0
                dist = abs(h - center_h)
                if dist < best_dist:
                    best_dist = dist
                    best_mid = mid
        return best_mid
