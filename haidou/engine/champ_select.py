"""选人阶段英雄胜率/梯度与流派标注模块（含备战席排序）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Sequence

from ..data_store import DataStore
from .stats import hero_winrate_to_tier


@dataclass
class ChampSelectBadge:
    hero_id: str
    name: str
    tier: str
    smoothed_win_rate: float   # 百分比，如 58.6
    raw_win_rate: float
    games: int
    main_style: str
    special_styles: List[str] = field(default_factory=list)
    recommend_pick: bool = False


class ChampSelectAdvisor:
    """为选人界面及备战席英雄生成抗失真梯度与特殊玩法标签。"""

    def __init__(self, store: DataStore) -> None:
        self.store = store

    def evaluate_pool(self, hero_refs: Sequence[str]) -> List[ChampSelectBadge]:
        badges: List[ChampSelectBadge] = []
        for ref in hero_refs:
            hid = self.store.resolve_hero_id(ref)
            if not hid:
                continue
            info = self.store.heroes.get(hid, {})
            wr = float(info.get("win_rate", 0.50))
            games = int(info.get("games", 0))
            tier, smoothed_pct = hero_winrate_to_tier(wr, games)

            style_cfg = self.store.playstyles.get("heroes", {}).get(hid, {})
            styles = style_cfg.get("playstyles", [])
            main_style = styles[0]["name"] if styles else "常规主流"
            specials = [s["name"] for s in styles if s.get("is_special")]

            badges.append(
                ChampSelectBadge(
                    hero_id=hid,
                    name=str(info.get("name", ref)),
                    tier=tier,
                    smoothed_win_rate=smoothed_pct,
                    raw_win_rate=round(wr * 100.0, 1),
                    games=games,
                    main_style=main_style,
                    special_styles=specials,
                )
            )

        badges.sort(key=lambda b: b.smoothed_win_rate, reverse=True)
        if badges:
            badges[0].recommend_pick = True
        return badges
