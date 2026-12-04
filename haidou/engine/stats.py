"""统计学防失真模块：贝叶斯平滑、样本分档与梯度映射。

避免三大常见统计陷阱：
1. 小样本专精偏差：用贝叶斯平均把低局数高胜率拉回基准，禁止超小样本霸占首选。
2. 伪精度幻觉：用 S/A/B/C/D 梯度与 0~100 综合分替代只看小数点后一位胜率。
3. 任务替换类失真：剔除完成任务即被替换的海克斯统计干扰。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Tuple

DEFAULT_BAYESIAN_K = 300
RELIABLE_MIN_GAMES = 1000
MEDIUM_MIN_GAMES = 250
TOO_FEW_RATIO = 0.10


@dataclass(frozen=True)
class SmoothedStat:
    raw_win_rate: float
    smoothed_win_rate: float
    delta_pp: float        # 相对英雄基准的百分点差值（如 +2.4 代表高出 2.4 个百分点）
    games: int
    sample_level: str      # "充足" / "中等" / "偏少" / "无数据"
    tier: str              # "OP" / "S" / "A" / "B" / "C"
    score_100: float       # 0 ~ 100 直观综合分


def bayesian_smooth(
    win_rate: float,
    games: int,
    prior_rate: float = 0.50,
    k: int = DEFAULT_BAYESIAN_K,
) -> float:
    """贝叶斯平滑：小样本自动向先验基准 prior_rate 收缩。"""
    if games <= 0:
        return prior_rate
    return (win_rate * games + prior_rate * k) / (games + k)


def sample_level_label(games: int) -> str:
    if games <= 0:
        return "无数据"
    if games >= RELIABLE_MIN_GAMES:
        return "充足"
    if games >= MEDIUM_MIN_GAMES:
        return "中等"
    return "偏少"


def delta_to_tier_and_score(delta_pp: float) -> Tuple[str, float]:
    """将相对基准胜率差值 (百分点) 映射为直观梯度与 0-100 综合分。"""
    # delta_pp = 0 -> 70分；+4pp -> ~94分；-4pp -> ~46分
    score = max(15.0, min(99.0, 70.0 + delta_pp * 6.0))
    if delta_pp >= 3.0:
        tier = "OP"
    elif delta_pp >= 1.4:
        tier = "S"
    elif delta_pp >= 0.0:
        tier = "A"
    elif delta_pp >= -1.5:
        tier = "B"
    else:
        tier = "C"
    return tier, round(score, 1)


def hero_winrate_to_tier(win_rate: float, games: int, k: int = 1000) -> Tuple[str, float]:
    """英雄大盘胜率 -> 平滑后梯度与百分制分（用于选人阶段）。"""
    smoothed = bayesian_smooth(win_rate, games, prior_rate=0.50, k=k)
    delta_pp = (smoothed - 0.50) * 100.0
    if delta_pp >= 3.2:
        tier = "T0"
    elif delta_pp >= 1.5:
        tier = "T1"
    elif delta_pp >= -0.3:
        tier = "T2"
    elif delta_pp >= -2.0:
        tier = "T3"
    else:
        tier = "T4"
    return tier, round(smoothed * 100.0, 1)


def compute_augment_stat(
    raw_win_rate: float,
    games: int,
    hero_base_win_rate: float,
    k: int = DEFAULT_BAYESIAN_K,
) -> SmoothedStat:
    smoothed = bayesian_smooth(raw_win_rate, games, prior_rate=hero_base_win_rate, k=k)
    delta_pp = (smoothed - hero_base_win_rate) * 100.0
    tier, score = delta_to_tier_and_score(delta_pp)
    return SmoothedStat(
        raw_win_rate=raw_win_rate,
        smoothed_win_rate=smoothed,
        delta_pp=round(delta_pp, 2),
        games=games,
        sample_level=sample_level_label(games),
        tier=tier,
        score_100=score,
    )
