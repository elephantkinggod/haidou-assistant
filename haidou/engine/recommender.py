"""核心三选一海克斯推荐引擎：防失真统计 + 联动加分 + 邪修识别 + 心之钢贴纸 + 加点随流派走。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..data_store import DataStore, filter_mutually_exclusive_items
from .anvil import EnemyComposition
from .stats import (
    DEFAULT_BAYESIAN_K,
    RELIABLE_MIN_GAMES,
    TOO_FEW_RATIO,
    SmoothedStat,
    compute_augment_stat,
    delta_to_tier_and_score,
)
from .stickers import HeartsteelStickerEngine, StickerEvaluation

RARITY_CN = {"silver": "白银", "gold": "黄金", "prismatic": "棱彩"}


@dataclass
class PlaystylePlan:
    style_id: str
    name: str
    archetype: str
    is_special: bool
    special_tag: str
    skill_order: str
    skill_note: str
    starter_items: List[str]
    core_items: List[str]
    defense_tip: str
    available_styles: List[Dict[str, Any]] = field(default_factory=list)


@dataclass
class AugmentCardRecommendation:
    augment_id: str
    name: str
    rarity: str
    rarity_cn: str
    verdict: str                         # "留（首选）" / "可选" / "刷" / "无数据"
    tier: str                            # OP / S / A / B / C
    score_100: float
    final_delta_pp: float
    base_stat: SmoothedStat
    synergy_bonus_pp: float = 0.0
    sticker_bonus_pp: float = 0.0
    counter_bonus_pp: float = 0.0
    synergy_tags: List[str] = field(default_factory=list)
    sticker: Optional[StickerEvaluation] = None
    special_playstyle_alert: Optional[str] = None
    reasons: List[str] = field(default_factory=list)


@dataclass
class OfferEvaluation:
    hero_id: Optional[str]
    hero_name: str
    hero_base_win_rate: float
    playstyle: PlaystylePlan
    cards: List[AugmentCardRecommendation]


class AugmentRecommender:
    """融合国服贝叶斯大盘 + 联动/邪修/心之钢贴纸/敌方阵容的动态推荐引擎。"""

    def __init__(self, store: DataStore, bayesian_k: int = DEFAULT_BAYESIAN_K) -> None:
        self.store = store
        self.bayesian_k = bayesian_k
        self.sticker_engine = HeartsteelStickerEngine(store)
        self._combos_by_aug: Dict[str, List[Dict[str, Any]]] = {}
        self._tags_by_aug: Dict[str, frozenset] = {}
        self._build_synergy_index()

    def _build_synergy_index(self) -> None:
        self._combos_by_aug = {}
        for combo in self.store.synergies.get("explicit_combos", []):
            pair = combo.get("pair", [])
            if len(pair) == 2:
                self._combos_by_aug.setdefault(str(pair[0]), []).append(combo)
                self._combos_by_aug.setdefault(str(pair[1]), []).append(combo)
        self._tags_by_aug = {
            str(aid): frozenset(tags)
            for aid, tags in self.store.synergies.get("augment_tags", {}).items()
        }

    def get_hero_playstyles(self, hero_id: Optional[str]) -> List[Dict[str, Any]]:
        if not hero_id:
            return []
        hero_cfg = self.store.playstyles.get("heroes", {}).get(hero_id)
        if hero_cfg and hero_cfg.get("playstyles"):
            return list(hero_cfg["playstyles"])
        # 对未手写流派表的英雄，自动生成通用流派并推断真实原型（法师/射手/坦克/辅助/战士）
        fallback_items = self.store.fallback_core_items(hero_id, limit=6)
        inferred_arch = self.store.infer_hero_archetype(hero_id)
        arch_label_map = {
            "ap_burst": "法术输出流",
            "ap_poke": "法术消耗流",
            "ad_crit": "暴击射手流",
            "ad_onhit": "特效攻速流",
            "ad_lethality": "穿甲刺客流",
            "tank": "前排坦克流",
            "support": "辅助保排流",
            "bruiser": "战士常规流",
        }
        return [
            {
                "id": f"default_{hero_id}",
                "name": arch_label_map.get(inferred_arch, "常规主流"),
                "archetype": inferred_arch,
                "is_special": False,
                "trigger_augments": [],
                "prefer_tags": [],
                "skill_order": "按常规主升核心输出技能",
                "skill_note": "基于国服大样本出装胜率（已过滤互斥装并按购买顺序重排）",
                "starter_items": ["守护者装备", "复用型药水"],
                "core_items": fallback_items or ["参考局内推荐核心三件套"],
            }
        ]

    def resolve_playstyle(
        self,
        hero_id: Optional[str],
        selected_augment_ids: Sequence[str] = (),
        manual_style_id: Optional[str] = None,
        enemy_comp: Optional[EnemyComposition] = None,
    ) -> PlaystylePlan:
        styles = self.get_hero_playstyles(hero_id)
        enemy = enemy_comp or EnemyComposition()
        chosen: Optional[Dict[str, Any]] = None

        # 1) 用户手动切换流派优先
        if manual_style_id:
            for st in styles:
                if st["id"] == manual_style_id or st["name"] == manual_style_id:
                    chosen = st
                    break

        # 2) 根据已选海克斯自动判定（优先命中邪修/特殊流派）
        if chosen is None and selected_augment_ids:
            sel_set = set(selected_augment_ids)
            special_hits = [
                st for st in styles
                if st.get("is_special") and (sel_set & set(st.get("trigger_augments", [])))
            ]
            normal_hits = [
                st for st in styles
                if not st.get("is_special") and (sel_set & set(st.get("trigger_augments", [])))
            ]
            if special_hits:
                chosen = special_hits[0]
            elif normal_hits:
                chosen = normal_hits[0]

        # 3) 默认流派
        if chosen is None and styles:
            hero_cfg = self.store.playstyles.get("heroes", {}).get(hero_id or "", {})
            default_id = hero_cfg.get("default_style")
            for st in styles:
                if st["id"] == default_id:
                    chosen = st
                    break
            if chosen is None:
                chosen = styles[0]

        if chosen is None:
            return PlaystylePlan(
                style_id="unknown",
                name="通用流派",
                archetype="bruiser",
                is_special=False,
                special_tag="",
                skill_order="常规加点",
                skill_note="未识别英雄，暂显示通用参考",
                starter_items=[],
                core_items=[],
                defense_tip=enemy.defense_tip(),
                available_styles=[],
            )

        return PlaystylePlan(
            style_id=str(chosen["id"]),
            name=str(chosen["name"]),
            archetype=str(chosen.get("archetype", "bruiser")),
            is_special=bool(chosen.get("is_special", False)),
            special_tag=str(chosen.get("special_tag", "特殊玩法" if chosen.get("is_special") else "")),
            skill_order=str(chosen.get("skill_order", "Q > W > E")),
            skill_note=str(chosen.get("skill_note", "")),
            starter_items=list(chosen.get("starter_items", [])),
            core_items=filter_mutually_exclusive_items(list(chosen.get("core_items", []))),
            defense_tip=enemy.defense_tip(),
            available_styles=[
                {
                    "id": s["id"],
                    "name": s["name"],
                    "is_special": bool(s.get("is_special", False)),
                    "skill_order": s.get("skill_order", ""),
                }
                for s in styles
            ],
        )

    def _compute_synergy(
        self,
        candidate_id: str,
        selected_ids: Sequence[str],
    ) -> Tuple[float, List[str], List[str]]:
        """计算显式 Combo 联动 + 机制标签共现加分。"""
        if not selected_ids:
            return 0.0, [], []
        sel_set = set(selected_ids)
        bonus = 0.0
        tags: List[str] = []
        reasons: List[str] = []
        combo_matched_partners = set()

        # 1) 显式高价值 Combo 规则表（O(1) 索引直查）
        for combo in self._combos_by_aug.get(candidate_id, ()):
            pair = combo["pair"]
            partner = pair[1] if pair[0] == candidate_id else pair[0]
            if partner in sel_set:
                cb = float(combo.get("bonus", 1.5))
                bonus += cb
                partner_name = self.store.augment_name(partner)
                label = str(combo.get("label") or f"搭配「{partner_name}」+{cb:g}")
                tags.append(label)
                reasons.append(str(combo.get("reason", label)))
                combo_matched_partners.add(partner)

        # 2) 标签共现矩阵（跳过已命中显式 Combo 的同伴及自身，避免重复叠分）
        cand_tags = self._tags_by_aug.get(candidate_id)
        if cand_tags:
            other_tags = set()
            for sid in selected_ids:
                if sid != candidate_id and sid not in combo_matched_partners:
                    other_tags.update(self._tags_by_aug.get(sid, ()))
            shared = sorted(cand_tags & other_tags)
            if shared:
                per = float(self.store.synergies.get("tag_synergy_per_match", 0.8))
                cap = float(self.store.synergies.get("tag_synergy_cap", 1.6))
                tag_bonus = min(cap, len(shared) * per)
                bonus += tag_bonus
                tags.append(f"机制共鸣({ '/'.join(shared[:2]) }) +{tag_bonus:g}")
                reasons.append(f"与已选海克斯共享「{'、'.join(shared)}」机制标签")

        return round(bonus, 2), tags, reasons

    def _compute_counter_bonus(
        self,
        candidate_id: str,
        enemy_comp: EnemyComposition,
    ) -> Tuple[float, Optional[str]]:
        tags = self._tags_by_aug.get(candidate_id)
        if not tags:
            return 0.0, None
        if enemy_comp.tank_count >= 3 and (tags & {"灼烧", "攻击特效"}):
            return 0.6, f"敌方 {enemy_comp.tank_count} 前排，持续打坦收益+0.6"
        if (enemy_comp.physical_count >= 4 or enemy_comp.magic_count >= 4) and ("坦度" in tags or "生命值" in tags):
            return 0.5, "敌方输出集中，坦度容错收益+0.5"
        return 0.0, None

    def _detect_special_playstyle_alert(
        self,
        hero_id: Optional[str],
        candidate_id: str,
    ) -> Optional[str]:
        if not hero_id:
            return None
        for st in self.get_hero_playstyles(hero_id):
            if st.get("is_special") and candidate_id in st.get("trigger_augments", []):
                tag = st.get("special_tag") or "特殊玩法"
                return f"{tag}：{st['name']}（加点 {st.get('skill_order', '')}）"
        return None

    def evaluate_offer(
        self,
        hero_ref: Optional[str],
        offered_augments: Sequence[str],
        selected_augments: Sequence[str] = (),
        card_stickers: Optional[Sequence[Optional[str]]] = None,
        manual_style_id: Optional[str] = None,
        enemy_comp: Optional[EnemyComposition] = None,
    ) -> OfferEvaluation:
        hero_id = self.store.resolve_hero_id(hero_ref)
        hero_info = self.store.heroes.get(hero_id, {}) if hero_id else {}
        hero_name = str(hero_info.get("name", hero_ref or "未识别英雄"))
        hero_base_wr = float(hero_info.get("win_rate", 0.50))
        enemy = enemy_comp or EnemyComposition()

        selected_ids = [
            aid for ref in selected_augments
            if (aid := self.store.resolve_augment_id(ref)) is not None
        ]
        playstyle = self.resolve_playstyle(
            hero_id=hero_id,
            selected_augment_ids=selected_ids,
            manual_style_id=manual_style_id,
            enemy_comp=enemy,
        )

        stickers_list = list(card_stickers) if card_stickers is not None else [None] * len(offered_augments)
        if len(stickers_list) < len(offered_augments):
            stickers_list.extend([None] * (len(offered_augments) - len(stickers_list)))

        hero_aug_map = self.store.hero_augments.get(hero_id, {}) if hero_id else {}
        excluded_map = self.store.synergies.get("excluded_augments", {})
        cards: List[AugmentCardRecommendation] = []

        for idx, raw_ref in enumerate(offered_augments):
            aid = self.store.resolve_augment_id(raw_ref)
            if not aid:
                dummy_stat = compute_augment_stat(0.50, 0, hero_base_wr, self.bayesian_k)
                cards.append(
                    AugmentCardRecommendation(
                        augment_id="unknown",
                        name=str(raw_ref),
                        rarity="gold",
                        rarity_cn="未知",
                        verdict="无数据",
                        tier="B",
                        score_100=50.0,
                        final_delta_pp=0.0,
                        base_stat=dummy_stat,
                        reasons=["未在字典中匹配到该海克斯"],
                    )
                )
                continue

            name = self.store.augment_name(aid)
            rarity = self.store.augment_rarity(aid)
            rarity_cn = RARITY_CN.get(rarity, rarity)
            reasons: List[str] = []

            if aid in excluded_map:
                dummy_stat = compute_augment_stat(hero_base_wr, 0, hero_base_wr, self.bayesian_k)
                cards.append(
                    AugmentCardRecommendation(
                        augment_id=aid,
                        name=name,
                        rarity=rarity,
                        rarity_cn=rarity_cn,
                        verdict="无数据",
                        tier="A",
                        score_100=70.0,
                        final_delta_pp=0.0,
                        base_stat=dummy_stat,
                        reasons=[str(excluded_map[aid])],
                    )
                )
                continue

            row = hero_aug_map.get(aid)
            if row and int(row.get("games", 0)) > 0:
                base_stat = compute_augment_stat(
                    raw_win_rate=float(row["win_rate"]),
                    games=int(row["games"]),
                    hero_base_win_rate=hero_base_wr,
                    k=self.bayesian_k,
                )
            else:
                g_row = self.store.global_augment_stats.get(aid)
                if g_row and g_row["games"] > 0:
                    base_stat = compute_augment_stat(
                        raw_win_rate=float(g_row["win_rate"]),
                        games=int(g_row["games"]),
                        hero_base_win_rate=0.50,
                        k=self.bayesian_k,
                    )
                    reasons.append("本英雄样本缺失，使用全英雄大盘兜底")
                else:
                    base_stat = compute_augment_stat(hero_base_wr, 0, hero_base_wr, self.bayesian_k)
                    reasons.append("新海克斯或暂无足够对局样本")

            # 联动加分
            syn_bonus, syn_tags, syn_reasons = self._compute_synergy(aid, selected_ids)
            reasons.extend(syn_reasons)

            # 敌方阵容微调
            cnt_bonus, cnt_reason = self._compute_counter_bonus(aid, enemy)
            if cnt_reason:
                reasons.append(cnt_reason)

            # 心之钢贴纸加分
            sticker_eval = self.sticker_engine.evaluate(stickers_list[idx], playstyle.archetype)
            sticker_bonus = sticker_eval.bonus_pp if sticker_eval else 0.0
            if sticker_eval:
                reasons.append(f"心之钢{sticker_eval.badge_text}（偏{playstyle.name}）")

            # 邪修/特殊玩法触发检测
            special_alert = self._detect_special_playstyle_alert(hero_id, aid)
            if special_alert:
                reasons.append(special_alert)

            # 真正低样本 (<1000局) 时直接对综合分做置信度折减，确保「显示分数」与「留/刷」100% 同向一致
            low_sample_penalty = 0.0
            if base_stat.games > 0 and base_stat.games < RELIABLE_MIN_GAMES:
                confidence = base_stat.games / float(RELIABLE_MIN_GAMES)
                if base_stat.delta_pp > 0:
                    low_sample_penalty = -round(base_stat.delta_pp * (1.0 - confidence) * 0.55, 2)
                    reasons.append(f"样本偏少（{base_stat.games}局），已自动折减高估分")

            final_delta = round(base_stat.delta_pp + low_sample_penalty + syn_bonus + sticker_bonus + cnt_bonus, 2)
            tier, score_100 = delta_to_tier_and_score(final_delta)

            cards.append(
                AugmentCardRecommendation(
                    augment_id=aid,
                    name=name,
                    rarity=rarity,
                    rarity_cn=rarity_cn,
                    verdict="可选",
                    tier=tier,
                    score_100=score_100,
                    final_delta_pp=final_delta,
                    base_stat=base_stat,
                    synergy_bonus_pp=syn_bonus,
                    sticker_bonus_pp=sticker_bonus,
                    counter_bonus_pp=cnt_bonus,
                    synergy_tags=syn_tags,
                    sticker=sticker_eval,
                    special_playstyle_alert=special_alert,
                    reasons=reasons,
                )
            )

        # 决定「留（首选）」与「刷」：严格按最终分（与显示分数完全单调一致），绝不出现高分反被标「刷」
        valid_cards = [c for c in cards if c.verdict != "无数据"]
        if valid_cards:
            best_card = max(valid_cards, key=lambda c: (c.score_100, c.final_delta_pp, c.base_stat.games))
            best_card.verdict = "留（首选）"

            for c in valid_cards:
                if c is best_card:
                    continue
                if c.final_delta_pp <= -0.5 or (
                    c.final_delta_pp < 1.4 and (best_card.final_delta_pp - c.final_delta_pp) >= 2.0
                ):
                    c.verdict = "刷"
                else:
                    c.verdict = "可选"

        return OfferEvaluation(
            hero_id=hero_id,
            hero_name=hero_name,
            hero_base_win_rate=hero_base_wr,
            playstyle=playstyle,
            cards=cards,
        )
