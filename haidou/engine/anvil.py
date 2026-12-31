"""属性锻造器（锻体碎片）动态评分引擎。

支持四大实战场景：
1. 敌方阵容动态评分（例：墨菲特对5物理时护甲碎片26分首选、魔抗4分；对5法师时魔抗25分首选、护甲6分）
2. 读取自身当前面板防溢出（例：凯特琳暴击率100%时暴击几率碎片降至10分不选，而暴击伤害碎片吃满加成）
3. 计入数值转化类海克斯联动（物理转魔法、魔法转物理、大腕、嗡嗡怪兽、巫妖大脑等）
4. 双属性复合碎片完整估值（力量碎片：攻击力+法术强度；迅捷碎片：攻速+急速；坚不可摧碎片：护甲+魔抗）
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Set, Tuple

from ..data_store import DataStore


def detect_composite_shard_from_text(text: str) -> Optional[str]:
    """从单行或多行合并 OCR 文本中优先识别双属性复合碎片与易混淆棱彩碎片。"""
    s = str(text or "").strip()
    if not s:
        return None

    has_ad = ("攻击力" in s) or ("物理攻击" in s)
    has_ap = ("法术强度" in s) or ("法强" in s)
    if has_ad and has_ap:
        return "ad_ap"

    has_as = ("攻击速度" in s) or ("攻速" in s)
    has_ah = ("技能急速" in s) or ("冷却缩减" in s)
    if has_as and has_ah:
        return "as_ah"

    has_armor = ("护甲" in s and "穿透" not in s) or ("物理防御" in s)
    has_mr = ("魔法抗性" in s) or ("魔抗" in s) or ("法抗" in s)
    if has_armor and has_mr:
        return "armor_mr"

    # 防止「暴击伤害碎片」被短词「暴击」抢先误匹配成「暴击几率碎片」
    if "暴击伤害" in s:
        return "crit_dmg"

    return None


@dataclass
class EnemyComposition:
    physical_count: int = 2
    magic_count: int = 2
    tank_count: int = 1
    heal_count: int = 0

    @property
    def total(self) -> int:
        return max(1, self.physical_count + self.magic_count)

    @property
    def physical_ratio(self) -> float:
        return min(1.0, max(0.0, self.physical_count / 5.0))

    @property
    def magic_ratio(self) -> float:
        return min(1.0, max(0.0, self.magic_count / 5.0))

    def defense_tip(self) -> str:
        tips: List[str] = []
        if self.physical_count >= 4:
            tips.append(f"敌方 {self.physical_count} 物理：优先补护甲/兰顿/反甲")
        elif self.magic_count >= 4:
            tips.append(f"敌方 {self.magic_count} 法师：优先补魔抗/自然之力/振奋")
        elif self.tank_count >= 3:
            tips.append(f"敌方 {self.tank_count} 前排坦克：优先补百分比穿透与破败/面具")
        if self.heal_count >= 2:
            tips.append("对面高回复：建议补重伤")
        return " | ".join(tips) if tips else "敌方伤害均衡：按核心流派正常出装"


@dataclass
class PlayerStats:
    crit_chance: float = 0.0        # 0.0 ~ 1.0 (1.0 代表 100% 暴击)
    attack_speed: float = 1.0
    armor: float = 60.0
    magic_resist: float = 45.0
    ability_haste: float = 20.0
    level: int = 7


@dataclass
class AnvilOptionScore:
    shard_id: str
    shard_name: str
    score: float
    verdict: str                    # "留（首选）" / "可选" / "不选"
    reasons: List[str] = field(default_factory=list)
    conversion_tags: List[str] = field(default_factory=list)
    overflow_warning: Optional[str] = None


class AnvilScorer:
    """属性锻造器（锻体碎片）动态推荐打分器。"""

    def __init__(self, store: DataStore) -> None:
        self.store = store
        self._alias_map: Dict[str, str] = {}
        self._aliases_desc: List[str] = []
        self._conversions_by_shard: Dict[str, List[Dict]] = {}
        self._seen_reload_ver: int = -1
        self._ensure_fresh()

    def _ensure_fresh(self) -> None:
        if self._seen_reload_ver != self.store.reload_version:
            self._rebuild_aliases()
            self._seen_reload_ver = self.store.reload_version

    def _rebuild_aliases(self) -> None:
        self._alias_map = {}
        for sid, info in self.store.anvils.get("shards", {}).items():
            self._alias_map[sid.lower()] = sid
            self._alias_map[str(info.get("name", ""))] = sid
            for alias in info.get("aliases", []):
                self._alias_map[str(alias)] = sid
                self._alias_map[str(alias).lower()] = sid
        self._aliases_desc = [k for k in sorted(self._alias_map.keys(), key=len, reverse=True) if len(k) >= 2]

        self._conversions_by_shard = {}
        for conv in self.store.anvils.get("conversion_augments", []):
            target = str(conv.get("target_shard", ""))
            if target:
                self._conversions_by_shard.setdefault(target, []).append(conv)

    def resolve_shard(self, text: str) -> Optional[str]:
        self._ensure_fresh()
        clean = str(text).strip()
        if not clean:
            return None
        comp_id = detect_composite_shard_from_text(clean)
        if comp_id and comp_id in self.store.anvils.get("shards", {}):
            return comp_id
        if clean in self._alias_map:
            return self._alias_map[clean]
        low = clean.lower()
        if low in self._alias_map:
            return self._alias_map[low]
        for alias in self._aliases_desc:
            if alias in clean:
                return self._alias_map[alias]
        return None

    def _score_single_shard(
        self,
        sid: str,
        shards_db: Dict[str, Dict],
        archetype: str,
        selected_ids: Set[str],
        phys_cnt: int,
        magic_cnt: int,
        tank_cnt: int,
        crit_ratio: float,
        stats: PlayerStats,
        has_as_cap_breaker: bool,
    ) -> Tuple[float, List[str], List[str], Optional[str]]:
        info = shards_db[sid]
        score = float(info.get("archetype_base", {}).get(archetype, 20.0))
        reasons: List[str] = []
        conv_tags: List[str] = []
        overflow_warn: Optional[str] = None

        defense_type = info.get("defense_type")
        if defense_type == "physical":
            score = round((6.0 + phys_cnt * 4.0) if archetype in ("tank", "bruiser") else (4.0 + phys_cnt * 3.0), 1)
            if phys_cnt >= 4:
                reasons.append(f"敌方 {phys_cnt} 物理，护甲收益极高")
            elif phys_cnt <= 1:
                reasons.append(f"敌方仅 {phys_cnt} 物理，护甲收益极低")
        elif defense_type == "magic":
            score = round((4.0 + magic_cnt * 4.2) if archetype in ("tank", "bruiser") else (3.0 + magic_cnt * 3.2), 1)
            if magic_cnt >= 4:
                reasons.append(f"敌方 {magic_cnt} 法师，魔抗收益极高")
            elif magic_cnt <= 1:
                reasons.append(f"敌方仅 {magic_cnt} 法师，魔抗收益极低")

        if sid in ("lethality", "mpen") and tank_cnt >= 3:
            score += 10.0
            reasons.append(f"敌方 {tank_cnt} 坦克，穿透收益提升")

        for conv in self._conversions_by_shard.get(sid, ()):
            aid = str(conv["augment_id"])
            if aid in selected_ids:
                allowed = conv.get("archetypes", [])
                if not allowed or archetype in allowed:
                    bonus = float(conv["bonus"])
                    score += bonus
                    aug_name = str(conv["augment_name"])
                    conv_tags.append(f"联动「{aug_name}」+{bonus:g}")
                    reasons.append(str(conv["reason"]))

        if sid == "crit":
            cap = float(info.get("overflow_cap", 1.0))
            if crit_ratio >= cap:
                score = float(info.get("overflow_score", 10.0))
                overflow_warn = f"暴击率已达 {crit_ratio * 100:.0f}%（已满溢出）"
                reasons.append(overflow_warn)
            elif crit_ratio >= 0.85:
                score = round(score * 0.45, 1)
                overflow_warn = f"暴击率已达 {crit_ratio * 100:.0f}%（接近溢出）"
                reasons.append(overflow_warn)
        elif sid == "crit_dmg" and (crit_ratio >= 0.75 or (selected_ids & {"1048", "3123"})):
            score += 15.0
            reasons.append("高暴击率/珠光放大暴击伤害碎片收益")

        if sid == "as" and stats.attack_speed >= float(info.get("soft_cap", 2.45)) and not has_as_cap_breaker:
            score = round(min(score, 18.0), 1)
            overflow_warn = f"攻速已达 {stats.attack_speed:.2f}（接近上限）"
            reasons.append(overflow_warn)

        return score, reasons, conv_tags, overflow_warn

    def score_offer(
        self,
        offered_shards: Sequence[str],
        archetype: str = "ad_crit",
        selected_augments: Sequence[str] = (),
        enemy_comp: Optional[EnemyComposition] = None,
        player_stats: Optional[PlayerStats] = None,
    ) -> List[AnvilOptionScore]:
        self._ensure_fresh()
        enemy = enemy_comp or EnemyComposition()
        stats = player_stats or PlayerStats()
        selected_ids = {
            aid for ref in selected_augments
            if (aid := self.store.resolve_augment_id(ref)) is not None
        }
        has_as_cap_breaker = bool(selected_ids & {"1079", "3018", "1081"})

        shards_db = self.store.anvils.get("shards", {})
        results: List[AnvilOptionScore] = []
        phys_cnt = max(0, min(5, int(enemy.physical_count)))
        magic_cnt = max(0, min(5, int(enemy.magic_count)))
        tank_cnt = max(0, min(5, int(enemy.tank_count)))
        crit_ratio = (stats.crit_chance / 100.0) if stats.crit_chance > 1.0 else max(0.0, float(stats.crit_chance))

        for raw in offered_shards:
            sid = self.resolve_shard(raw)
            if not sid or sid not in shards_db:
                results.append(
                    AnvilOptionScore(
                        shard_id="unknown",
                        shard_name=str(raw),
                        score=0.0,
                        verdict="不选",
                        reasons=["未识别碎片类型"],
                    )
                )
                continue

            info = shards_db[sid]
            name = str(info["name"])
            components = info.get("components")
            if isinstance(components, list) and len(components) >= 2:
                comp_scores: List[float] = []
                reasons: List[str] = []
                conv_tags: List[str] = []
                overflow_warn: Optional[str] = None
                dual_badge = str(info.get("dual_badge", "双属性碎片"))
                conv_tags.append(dual_badge)
                for c_sid in components:
                    if c_sid not in shards_db:
                        continue
                    c_sc, c_reasons, c_tags, c_warn = self._score_single_shard(
                        c_sid, shards_db, archetype, selected_ids,
                        phys_cnt, magic_cnt, tank_cnt, crit_ratio, stats, has_as_cap_breaker,
                    )
                    comp_scores.append(c_sc)
                    for t in c_tags:
                        if t not in conv_tags:
                            conv_tags.append(t)
                    for r in c_reasons:
                        if r not in reasons:
                            reasons.append(r)
                    if c_warn and overflow_warn is None:
                        overflow_warn = c_warn
                if comp_scores:
                    comp_scores.sort(reverse=True)
                    sec_w = float(info.get("secondary_weight", 0.75))
                    score = comp_scores[0] + sum(x * sec_w for x in comp_scores[1:])
                else:
                    score = 50.0
                reasons.insert(0, f"{dual_badge}：两行属性同时计入权重")
            else:
                score, reasons, conv_tags, overflow_warn = self._score_single_shard(
                    sid, shards_db, archetype, selected_ids,
                    phys_cnt, magic_cnt, tank_cnt, crit_ratio, stats, has_as_cap_breaker,
                )

            results.append(
                AnvilOptionScore(
                    shard_id=sid,
                    shard_name=name,
                    score=round(score, 1),
                    verdict="可选",
                    reasons=reasons,
                    conversion_tags=conv_tags,
                    overflow_warning=overflow_warn,
                )
            )

        # 标记首选与不选：严格保证分数与结论单调一致，即使三张都偏弱也选相对最优
        valid_items = [r for r in results if r.shard_id != "unknown"]
        best_item = max(valid_items, key=lambda r: r.score) if valid_items else None
        best_score = best_item.score if best_item else 0.0
        for item in results:
            if item.shard_id == "unknown":
                item.verdict = "不选"
            elif item is best_item and best_score > 0.0:
                item.verdict = "留（首选）"
            elif item.overflow_warning and item.score <= 15.0:
                item.verdict = "不选"
            elif item.score <= 15.0 or (item.score < 50.0 and (best_score - item.score) >= 12.0):
                item.verdict = "不选"
            else:
                item.verdict = "可选"

        return results
