"""属性锻造器（锻体碎片）动态评分引擎。

支持三大实战场景：
1. 敌方阵容动态评分（例：墨菲特对5物理时护甲碎片26分首选、魔抗4分；对5法师时魔抗25分首选、护甲6分）
2. 读取自身当前面板防溢出（例：凯特琳暴击率100%时暴击碎片降至10分不选，首选攻击力碎片80分）
3. 计入数值转化类海克斯联动（物理转魔法、魔法转物理、大腕、嗡嗡怪兽等；例：拉克丝拿物理转魔法后攻击力碎片117分反超法强100分）
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence

from ..data_store import DataStore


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
        self._rebuild_aliases()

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
        clean = str(text).strip()
        if clean in self._alias_map:
            return self._alias_map[clean]
        low = clean.lower()
        if low in self._alias_map:
            return self._alias_map[low]
        for alias in self._aliases_desc:
            if alias in clean:
                return self._alias_map[alias]
        return None

    def score_offer(
        self,
        offered_shards: Sequence[str],
        archetype: str = "ad_crit",
        selected_augments: Sequence[str] = (),
        enemy_comp: Optional[EnemyComposition] = None,
        player_stats: Optional[PlayerStats] = None,
    ) -> List[AnvilOptionScore]:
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
            base = float(info.get("archetype_base", {}).get(archetype, 20.0))
            score = base
            reasons: List[str] = []
            conv_tags: List[str] = []
            overflow_warn: Optional[str] = None

            # 1) 敌方阵容动态护甲/魔抗权重（支持墨菲特 5物理 vs 5法师场景）
            defense_type = info.get("defense_type")
            if defense_type == "physical":
                if archetype in ("tank", "bruiser"):
                    score = round(6.0 + phys_cnt * 4.0, 1)
                else:
                    score = round(4.0 + phys_cnt * 3.0, 1)
                if phys_cnt >= 4:
                    reasons.append(f"敌方 {phys_cnt} 物理，护甲收益极高")
                elif phys_cnt <= 1:
                    reasons.append(f"敌方仅 {phys_cnt} 物理，护甲收益极低")
            elif defense_type == "magic":
                if archetype in ("tank", "bruiser"):
                    score = round(4.0 + magic_cnt * 4.2, 1)
                else:
                    score = round(3.0 + magic_cnt * 3.2, 1)
                if magic_cnt >= 4:
                    reasons.append(f"敌方 {magic_cnt} 法师，魔抗收益极高")
                elif magic_cnt <= 1:
                    reasons.append(f"敌方仅 {magic_cnt} 法师，魔抗收益极低")

            # 敌方多坦克时穿透碎片额外加分
            if sid in ("lethality", "mpen") and tank_cnt >= 3:
                score += 10.0
                reasons.append(f"敌方 {tank_cnt} 坦克，穿透收益提升")

            # 2) 数值转化类海克斯联动（O(1) 按目标碎片直查）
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

            # 3) 读取当前英雄面板防属性溢出（凯特琳 100% 暴击 -> 暴击碎片降为 10 分）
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

            if sid == "as" and stats.attack_speed >= float(info.get("soft_cap", 2.45)) and not has_as_cap_breaker:
                score = round(min(score, 18.0), 1)
                overflow_warn = f"攻速已达 {stats.attack_speed:.2f}（接近上限）"
                reasons.append(overflow_warn)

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
