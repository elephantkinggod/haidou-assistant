"""中文海克斯、锻体碎片、英雄与心之钢贴纸模糊匹配器（预排序索引 + LRU 缓存）。"""

from __future__ import annotations

import re
from difflib import SequenceMatcher
from functools import lru_cache
from typing import Dict, List, Optional, Tuple

from ..data_store import DataStore
from ..engine.anvil import detect_composite_shard_from_text

try:
    from rapidfuzz import fuzz as _rf_fuzz
except Exception:
    _rf_fuzz = None

_CLEAN_RE = re.compile(r"[\s·•:：\-—_（）()【】\[\]「」!！?？,，.。]+")

COMMON_OCR_FIXES = {
    "密术冲拳": "秘术冲拳",
    "双刀留": "双刀流",
    "弹跳密蜂": "弹跳蜜蜂",
    "物里转魔法": "物理转魔法",
    "老炼狙神": "老练狙神",
    "星界驱体": "星界躯体",
    "坦克引警": "坦克引擎",
    "嗡嗡怪受": "嗡嗡怪兽",
    "钢化你新": "钢化你心",
    "命运武器": "命运之武器",
    "命定武器": "命运之武器",
    "将他们放倒倒": "将他们放倒倒倒",
    "电涌立场": "电涌力场",
    "坚不可催碎片": "坚不可摧碎片",
    "碎片增福碎片": "碎片增幅碎片",
}


def normalize_cn(text: str) -> str:
    clean = _CLEAN_RE.sub("", str(text or "").strip())
    return COMMON_OCR_FIXES.get(clean, clean)


def _similarity(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a == b:
        return 100.0
    if _rf_fuzz is not None:
        return float(_rf_fuzz.ratio(a, b))
    return SequenceMatcher(None, a, b).ratio() * 100.0


class NameMatcher:
    """统一模糊匹配器：预排序包含键 + LRU 缓存，消除热路径重复排序。"""

    def __init__(self, store: DataStore) -> None:
        self.store = store
        self._aug_norm: Dict[str, str] = {}
        self._hero_norm: Dict[str, str] = {}
        self._shard_norm: Dict[str, str] = {}
        self._sticker_norm: Dict[str, str] = {}
        self._aug_keys_desc: List[str] = []
        self._hero_keys_desc: List[str] = []
        self._shard_keys_desc: List[str] = []
        self._sticker_keys_desc: List[str] = []
        self._cached_lookup = lru_cache(maxsize=512)(self._lookup_uncached)
        self.rebuild()

    def rebuild(self) -> None:
        self._aug_norm = {}
        for aid, info in self.store.augments.items():
            norm = normalize_cn(info.get("name", ""))
            if norm:
                self._aug_norm[norm] = aid

        self._hero_norm = {}
        for hid, info in self.store.heroes.items():
            for field in ("name", "title"):
                norm = normalize_cn(info.get(field, ""))
                if norm:
                    self._hero_norm[norm] = hid

        self._shard_norm = {}
        for sid, info in self.store.anvils.get("shards", {}).items():
            for txt in [info.get("name", ""), *info.get("aliases", [])]:
                norm = normalize_cn(txt)
                if norm:
                    self._shard_norm[norm] = sid

        self._sticker_norm = {}
        for mid, info in self.store.stickers.get("members", {}).items():
            for txt in [info.get("name", ""), *info.get("aliases", [])]:
                norm = normalize_cn(txt)
                if norm:
                    self._sticker_norm[norm] = mid

        self._aug_keys_desc = [k for k in sorted(self._aug_norm, key=len, reverse=True) if len(k) >= 2]
        self._hero_keys_desc = [k for k in sorted(self._hero_norm, key=len, reverse=True) if len(k) >= 2]
        self._shard_keys_desc = [k for k in sorted(self._shard_norm, key=len, reverse=True) if len(k) >= 2]
        self._sticker_keys_desc = [k for k in sorted(self._sticker_norm, key=len, reverse=True) if len(k) >= 2]
        self._cached_lookup.cache_clear()

    def _lookup_uncached(self, kind: str, norm: str, min_score: float) -> Tuple[Optional[str], float]:
        if not norm:
            return None, 0.0
        tables = {
            "aug": (self._aug_norm, self._aug_keys_desc),
            "hero": (self._hero_norm, self._hero_keys_desc),
            "shard": (self._shard_norm, self._shard_keys_desc),
            "sticker": (self._sticker_norm, self._sticker_keys_desc),
        }
        table, keys_desc = tables[kind]
        if norm in table:
            return table[norm], 100.0

        for k in keys_desc:
            if k in norm:
                return table[k], 95.0

        best_id: Optional[str] = None
        best_score = 0.0
        la = len(norm)
        for k, target_id in table.items():
            lk = len(k)
            if not lk:
                continue
            # 数学长度上界剪枝：2*min(la,lk)/(la+lk)*100 若低于当前门槛则不可能刷新最优分
            threshold = best_score if best_score > min_score else min_score
            if (200.0 * (la if la < lk else lk) / (la + lk)) < threshold:
                continue
            sc = _similarity(norm, k)
            if sc > best_score:
                best_score = sc
                best_id = target_id
        if best_score >= min_score:
            return best_id, round(best_score, 1)
        return None, round(best_score, 1)

    def match_augment(self, text: str, min_score: float = 72.0) -> Tuple[Optional[str], float]:
        return self._cached_lookup("aug", normalize_cn(text), min_score)

    def match_shard(self, text: str, min_score: float = 70.0) -> Tuple[Optional[str], float]:
        comp_id = detect_composite_shard_from_text(text)
        if comp_id and comp_id in self.store.anvils.get("shards", {}):
            return comp_id, 100.0
        return self._cached_lookup("shard", normalize_cn(text), min_score)

    def match_hero(self, text: str, min_score: float = 75.0) -> Tuple[Optional[str], float]:
        return self._cached_lookup("hero", normalize_cn(text), min_score)

    def match_sticker(self, text: str, min_score: float = 78.0) -> Tuple[Optional[str], float]:
        return self._cached_lookup("sticker", normalize_cn(text), min_score)
