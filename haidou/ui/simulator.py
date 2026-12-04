"""内置 3.36 全场景交互式演示器（支持命令行预览与图形界面一键切换）。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence

from ..data_store import DataStore
from ..engine.anvil import AnvilScorer, EnemyComposition, PlayerStats
from ..engine.champ_select import ChampSelectAdvisor
from ..engine.recommender import AugmentRecommender


@dataclass(frozen=True)
class DemoScenario:
    id: str
    title: str
    kind: str  # "augment" / "anvil" / "champ_select"
    description: str
    payload: Dict[str, Any]


SCENARIOS: List[DemoScenario] = [
    DemoScenario(
        id="yasuo_combo",
        title="1. 联动反超（亚索秘术冲拳+双刀流）",
        kind="augment",
        description="亚索已有「秘术冲拳」，三选一刷出双刀流、战争交响乐、踢踏舞 -> 双刀流触发+2联动反超首选",
        payload={
            "hero": "亚索",
            "selected": ["秘术冲拳"],
            "offered": ["双刀流", "战争交响乐", "踢踏舞"],
            "stickers": [None, None, None],
        },
    ),
    DemoScenario(
        id="vayne_bee_evil",
        title="2. 邪修识别（薇恩弹跳蜜蜂Q流）",
        kind="augment",
        description="薇恩刷出「弹跳蜜蜂」，自动高亮特殊玩法「弹跳蜜蜂Q流」，选后加点自动切为 Q > W > E",
        payload={
            "hero": "薇恩",
            "selected": ["关键暴击"],
            "offered": ["弹跳蜜蜂", "踢踏舞", "战争交响乐"],
            "stickers": [None, None, None],
        },
    ),
    DemoScenario(
        id="malph_anvil_ad",
        title="3a. 锻体碎片（墨菲特对5物理）",
        kind="anvil",
        description="墨菲特面对敌方5物理阵容：护甲碎片 26 分（首选），魔抗碎片仅 4 分（不选）",
        payload={
            "hero": "墨菲特",
            "archetype": "tank",
            "selected": [],
            "shards": ["护甲碎片", "魔抗碎片", "暴击几率碎片"],
            "enemy": EnemyComposition(physical_count=5, magic_count=0, tank_count=1),
            "stats": PlayerStats(),
        },
    ),
    DemoScenario(
        id="malph_anvil_ap",
        title="3b. 锻体碎片（墨菲特对5法师）",
        kind="anvil",
        description="敌方换为5法师阵容：魔抗碎片自动飙升至 25 分（首选），护甲碎片降至 6 分（不选）",
        payload={
            "hero": "墨菲特",
            "archetype": "tank",
            "selected": [],
            "shards": ["护甲碎片", "魔抗碎片", "暴击几率碎片"],
            "enemy": EnemyComposition(physical_count=0, magic_count=5, tank_count=0),
            "stats": PlayerStats(),
        },
    ),
    DemoScenario(
        id="cait_anvil_crit",
        title="4a. 面板防溢出（凯特琳100%暴击）",
        kind="anvil",
        description="凯特琳暴击率已达 100%：暴击碎片降至 10 分（不选），优先推荐攻击力碎片 80 分（首选）",
        payload={
            "hero": "凯特琳",
            "archetype": "ad_crit",
            "selected": [],
            "shards": ["暴击几率碎片", "攻击力碎片", "法术强度碎片"],
            "enemy": EnemyComposition(physical_count=3, magic_count=2, tank_count=1),
            "stats": PlayerStats(crit_chance=1.0),
        },
    ),
    DemoScenario(
        id="lux_anvil_convert",
        title="4b. 转化海克斯联动（拉克丝物理转魔法）",
        kind="anvil",
        description="拉克丝拥有「物理转魔法」：攻击力碎片联动得 117 分反超法强碎片 100 分成为首选",
        payload={
            "hero": "拉克丝",
            "archetype": "ap_burst",
            "selected": ["物理转魔法"],
            "shards": ["攻击力碎片", "法术强度碎片", "护甲碎片"],
            "enemy": EnemyComposition(physical_count=2, magic_count=3, tank_count=1),
            "stats": PlayerStats(),
        },
    ),
    DemoScenario(
        id="sett_heartsteel_sticker",
        title="5. 心之钢贴纸反超（瑟提贴纸+2.5）",
        kind="augment",
        description="瑟提坦克流：坦克引擎附带「瑟提贴纸（每级+30生命）」触发 +2.5 分，反超星界躯体成为首选",
        payload={
            "hero": "瑟提",
            "selected": ["钢化你心"],
            "offered": ["星界躯体", "坦克引擎", "加固护盾"],
            "stickers": [None, "瑟提", None],
        },
    ),
    DemoScenario(
        id="mf_skill_by_style",
        title="6. 加点随流派走（女枪老练狙神切AP）",
        kind="augment",
        description="厄运小姐拿到「老练狙神」自动判定为法术流，加点同步切换为 E > W > Q 并推荐 AP 出装",
        payload={
            "hero": "厄运小姐",
            "selected": ["老练狙神"],
            "offered": ["大法师", "纯粹主义者 - 术师", "关键暴击"],
            "stickers": [None, None, None],
        },
    ),
    DemoScenario(
        id="champ_select_bench",
        title="7. 选人阶段（己方+备战席梯度标注）",
        kind="champ_select",
        description="基于 16.23 版本 840 万场国服数据进行贝叶斯平滑评级，标注英雄梯度与邪修流派",
        payload={
            "pool": ["亚索", "塔姆", "厄运小姐", "薇恩", "拉克丝", "墨菲特"],
        },
    ),
]


def run_cli_demo(store: Optional[DataStore] = None) -> str:
    """在终端完整演练全部 3.36 场景并返回可读报告（适合无桌面环境验收）。"""
    ds = store or DataStore()
    rec = AugmentRecommender(ds)
    anvil = AnvilScorer(ds)
    cs = ChampSelectAdvisor(ds)

    lines: List[str] = [
        f"=== 海斗一图流助手 v0.3.36 离线全功能演示（国服 {ds.meta.patch} / {ds.meta.matches:,} 场） ===",
        "",
    ]

    for sc in SCENARIOS:
        lines.append(f"【{sc.title}】")
        lines.append(f"  场景说明：{sc.description}")
        p = sc.payload
        if sc.kind == "augment":
            ev = rec.evaluate_offer(
                hero_ref=p["hero"],
                offered_augments=p["offered"],
                selected_augments=p["selected"],
                card_stickers=p["stickers"],
            )
            st = ev.playstyle
            lines.append(
                f"  英雄：{ev.hero_name} | 判定流派：{st.name} | 技能加点：{st.skill_order} | 核心装：{' / '.join(st.core_items[:3])}"
            )
            for c in ev.cards:
                extras = " ".join(
                    x for x in [
                        *(c.synergy_tags or []),
                        (c.sticker.badge_text if c.sticker else ""),
                        (c.special_playstyle_alert or ""),
                    ]
                    if x
                )
                lines.append(
                    f"    - [{c.verdict}] {c.name} ({c.rarity_cn}) | {c.tier}级 {c.score_100}分 "
                    f"(Δ={c.final_delta_pp:+.2f}pp, 样本:{c.base_stat.games}局/{c.base_stat.sample_level}) {extras}"
                )
        elif sc.kind == "anvil":
            res = anvil.score_offer(
                offered_shards=p["shards"],
                archetype=p["archetype"],
                selected_augments=p["selected"],
                enemy_comp=p["enemy"],
                player_stats=p["stats"],
            )
            lines.append(f"  英雄：{p['hero']} | 流派原型：{p['archetype']} | {p['enemy'].defense_tip()}")
            for item in res:
                extra = "；".join(item.conversion_tags + item.reasons)
                lines.append(f"    - [{item.verdict}] {item.shard_name}：{item.score:g} 分  {extra}")
        elif sc.kind == "champ_select":
            badges = cs.evaluate_pool(p["pool"])
            for b in badges:
                star = "★推荐" if b.recommend_pick else "     "
                sp = f" | 特殊玩法: {', '.join(b.special_styles)}" if b.special_styles else ""
                lines.append(
                    f"    {star} {b.name} [{b.tier}] 平滑胜率 {b.smoothed_win_rate:.1f}% ({b.games:,}局) | 主流: {b.main_style}{sp}"
                )
        lines.append("")

    report = "\n".join(lines)
    print(report)
    return report
