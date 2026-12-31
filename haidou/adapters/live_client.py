"""官方只读 Live Client Data API 适配器（用于自动识别英雄、敌方阵容与暴击率）。

安全红线声明：
- 仅向 Riot 官方公开的本机只读端口 https://127.0.0.1:2999/liveclientdata/allgamedata 发起 GET 请求。
- 不扫描游戏进程、不读取 lockfile、不连接 LCU、不读取内存、不修改任何文件。
"""

from __future__ import annotations

import json
import ssl
import urllib.request
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from ..engine.anvil import EnemyComposition, PlayerStats

LIVE_CLIENT_URL = "https://127.0.0.1:2999/liveclientdata/allgamedata"

# 常见法师与坦克英雄表（同时兼容中文名与常见英文代号）
MAGIC_HEROES = {
    "拉克丝", "泽拉斯", "布兰德", "莫甘娜", "安妮", "萨勒芬妮", "阿狸", "辛德拉", "维克托",
    "吉格斯", "维迦", "黑默丁格", "卡西奥佩娅", "奥莉安娜", "阿兹尔", "瑞兹", "婕拉", "妮蔻",
    "赫威", "彗", "莉莉娅", "卡尔玛", "娑娜", "索拉卡", "娜美", "露露", "米利欧", "奥瑞利安·索尔",
    "斯维因", "玛尔扎哈", "艾尼维亚", "费德提克", "卡萨丁", "勒布朗", "弗拉基米尔", "卡尔萨斯",
    "lux", "xerath", "brand", "morgana", "annie", "seraphine", "ahri", "syndra", "viktor",
    "ziggs", "veigar", "heimerdinger", "cassiopeia", "orianna", "azir", "ryze", "zyra", "neeko",
    "hwei", "lillia", "karma", "sona", "soraka", "nami", "lulu", "milio", "aurelionsol",
    "swain", "malzahar", "anivia", "fiddlesticks", "kassadin", "leblanc", "vladimir", "karthus",
}
TANK_HEROES = {
    "墨菲特", "塔姆", "瑟提", "奥恩", "赛恩", "蒙多医生", "科加斯", "扎克", "阿木木", "茂凯",
    "蕾欧娜", "诺提勒斯", "布隆", "阿利斯塔", "波比", "慎", "加里奥", "拉莫斯", "斯卡纳",
    "奎桑提", "内瑟斯", "乌迪尔", "沃利贝尔", "瑟庄妮", "古拉加斯",
    "malphite", "tahmkench", "sett", "ornn", "sion", "drmundo", "chogath", "zac", "amumu", "maokai",
    "leona", "nautilus", "braum", "alistar", "poppy", "shen", "galio", "rammus", "skarner",
    "ksante", "nasus", "udyr", "volibear", "sejuani", "gragas",
}


@dataclass
class LiveSnapshot:
    hero_name: str
    raw_hero_name: str
    player_stats: PlayerStats
    enemy_comp: EnemyComposition
    enemy_names: List[str]
    game_time: float = 0.0


_SSL_CTX: Optional[ssl.SSLContext] = None


def _build_local_ssl_context() -> ssl.SSLContext:
    global _SSL_CTX
    if _SSL_CTX is None:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        _SSL_CTX = ctx
    return _SSL_CTX


def _clean_raw_champ(raw_name: str) -> str:
    s = str(raw_name or "").strip()
    prefix = "game_character_displayname_"
    if s.lower().startswith(prefix):
        s = s[len(prefix):]
    return s


def _classify_enemy_from_items(
    player: Dict[str, Any],
    default_dmg: str,
    default_tank: bool,
    store=None,
) -> tuple[str, bool, bool]:
    """根据敌方玩家当前实际购买的装备动态纠正伤害类型与坦克身份（应对 AP石头人/AP女枪/AD卡牌 等非常规流派）。

    返回: (damage_type 'magic'|'physical', is_tank, is_heavy_heal)
    """
    raw_items = player.get("items") or []
    if not raw_items or store is None:
        return default_dmg, default_tank, False

    meta_db = store.item_metadata
    ap_gold = 0
    ad_gold = 0
    tank_gold = 0
    heal_items = 0

    for it in raw_items:
        if not isinstance(it, dict):
            continue
        iid = str(it.get("itemID") or "")
        meta = meta_db.get(iid)
        if not meta:
            continue
        types = set(meta.get("types") or ())
        if "Boots" in types:
            continue
        cost = int(meta.get("total") or it.get("price") or 0)
        if cost < 800:
            continue

        has_ap = "SpellDamage" in types
        has_ad = bool(types & {"Damage", "CriticalStrike", "ArmorPenetration", "AttackSpeed"})
        has_tank = bool(types & {"Armor", "SpellBlock", "MagicResist", "Health"})

        if has_ap and not has_ad:
            ap_gold += cost
        elif has_ad and not has_ap:
            ad_gold += cost
        elif has_ap and has_ad:
            ap_gold += cost // 2
            ad_gold += cost // 2

        if has_tank and not has_ap and not has_ad:
            tank_gold += cost

        if bool(types & {"LifeSteal", "SpellVamp"}) or meta.get("name") in {"月石再生器", "无终恨意", "狂徒铠甲", "振奋盔甲"}:
            heal_items += 1

    dmg = default_dmg
    is_tank = default_tank

    # 装备投入达到阈值后，以实际出装为准覆盖英雄常规标签
    if ap_gold >= 1200 and ap_gold >= ad_gold * 1.3:
        dmg = "magic"
        if tank_gold < 2000:
            is_tank = False
    elif ad_gold >= 1200 and ad_gold >= ap_gold * 1.3:
        dmg = "physical"
        if tank_gold < 2000:
            is_tank = False

    if tank_gold >= 2400 and tank_gold >= max(ap_gold, ad_gold):
        is_tank = True

    return dmg, is_tank, (heal_items >= 1 and (ap_gold + ad_gold + tank_gold) >= 2000)


def parse_all_game_data(payload: Dict[str, Any], store=None) -> Optional[LiveSnapshot]:
    active = payload.get("activePlayer") or {}
    players = payload.get("allPlayers") or []
    if not active or not players:
        return None

    stats_raw = active.get("championStats") or {}
    active_riot_id = str(active.get("riotId") or "")
    active_name = str(active.get("riotIdGameName") or active.get("summonerName") or "")

    my_team = None
    my_hero = ""
    my_raw_hero = ""
    for p in players:
        p_riot_id = str(p.get("riotId") or "")
        pname = str(p.get("riotIdGameName") or p.get("summonerName") or "")
        matched = (active_riot_id and p_riot_id == active_riot_id) or (active_name and pname == active_name)
        if matched:
            my_team = p.get("team")
            my_hero = str(p.get("championName") or "")
            my_raw_hero = _clean_raw_champ(p.get("rawChampionName") or "")
            break

    if my_team is None and players:
        my_team = players[0].get("team")
        my_hero = str(players[0].get("championName") or "")
        my_raw_hero = _clean_raw_champ(players[0].get("rawChampionName") or "")

    enemy_names: List[str] = []
    phys = 0
    magic = 0
    tanks = 0
    healers = 0
    for p in players:
        if p.get("team") == my_team:
            continue
        cname = str(p.get("championName") or "")
        rname = _clean_raw_champ(p.get("rawChampionName") or "")
        enemy_names.append(cname or rname)

        ehid = (store.resolve_hero_id(cname) or store.resolve_hero_id(rname)) if store is not None else None
        if store is not None and ehid:
            default_dmg, default_tank = store.infer_hero_damage_role(ehid)
        else:
            c_low, r_low = cname.lower(), rname.lower()
            default_tank = cname in TANK_HEROES or c_low in TANK_HEROES or r_low in TANK_HEROES
            default_dmg = "magic" if (cname in MAGIC_HEROES or c_low in MAGIC_HEROES or r_low in MAGIC_HEROES) else "physical"

        dmg_type, is_tank, is_heal = _classify_enemy_from_items(p, default_dmg, default_tank, store=store)
        if is_tank:
            tanks += 1
        if is_heal:
            healers += 1
        if dmg_type == "magic":
            magic += 1
        else:
            phys += 1

    crit = float(stats_raw.get("critChance") or 0.0)
    if crit > 1.0:
        crit = crit / 100.0

    game_time = float((payload.get("gameData") or {}).get("gameTime") or 0.0)
    p_stats = PlayerStats(
        crit_chance=round(max(0.0, crit), 3),
        attack_speed=round(float(stats_raw.get("attackSpeed") or 1.0), 2),
        armor=round(float(stats_raw.get("armor") or 60.0), 1),
        magic_resist=round(float(stats_raw.get("magicResist") or 45.0), 1),
        ability_haste=round(float(stats_raw.get("abilityHaste") or 0.0), 1),
        level=int(active.get("level") or 3),
    )
    return LiveSnapshot(
        hero_name=my_hero or my_raw_hero,
        raw_hero_name=my_raw_hero or my_hero,
        player_stats=p_stats,
        enemy_comp=EnemyComposition(physical_count=phys, magic_count=magic, tank_count=tanks, heal_count=healers),
        enemy_names=enemy_names,
        game_time=game_time,
    )


def fetch_live_snapshot(enabled: bool = True, timeout: float = 0.5, store=None) -> Optional[LiveSnapshot]:
    """读取本机 2999 官方只读端口（不扫进程/不读内存/不碰文件）。"""
    if not enabled:
        return None
    try:
        req = urllib.request.Request(LIVE_CLIENT_URL, headers={"User-Agent": "HaidouAssistant/1.0.0"})
        with urllib.request.urlopen(req, timeout=timeout, context=_build_local_ssl_context()) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return parse_all_game_data(data, store=store)
    except Exception:
        return None
