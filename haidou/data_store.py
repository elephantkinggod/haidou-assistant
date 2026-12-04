"""本地数据仓库：懒加载大型装备表降内存 + O(1)索引 + 原子校验同步 GitHub 国服数据。"""

from __future__ import annotations

import hashlib
import json
import shutil
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .config import BUNDLED_DIR, RULES_DIR, USER_DATA_DIR

ARAMHEX_DATA_RAW = "https://raw.githubusercontent.com/czgreat/aramhex-data/main"
SYNC_FILES = (
    "heroes.json",
    "augments.json",
    "hero_augments.json",
    "hero_items.json",
    "hero_spells.json",
    "item_metadata.json",
    "meta.json",
)

# 英雄联盟装备唯一被动/互斥组（同一互斥组内不能同时出两件；部分装备如界弓/大天使跨两组）
ITEM_EXCLUSIVE_GROUPS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("armor_pen", ("多米尼克领主的致意", "凡性的提醒", "赛瑞尔达的怨恨", "黑色切割者", "界弓")),
    ("magic_pen", ("虚空之杖", "蜕生", "界弓", "放血者的诅咒")),
    ("lifeline", ("不朽盾弓", "玛莫提乌斯之噬", "斯特拉克的挑战护手", "炽天使之拥", "大天使之杖")),
    ("tear", ("魔宗", "魔切", "大天使之杖", "炽天使之拥", "凛冬之临", "末日寒冬")),
    ("hydra", ("贪欲九头蛇", "巨型九头蛇", "亵渎九头蛇", "挺进破坏者", "终极九头蛇")),
    ("immolate", ("日炎圣盾", "璀璨回响", "虚空献祭")),
    ("boots", ("狂战士胫甲", "法师之靴", "铁板靴", "水银之靴", "明朗之靴", "轻灵之靴", "暴食胫甲")),
    ("quicksilver", ("水银弯刀", "黎明锋刃")),
    ("hat", ("灭世者的死亡之帽", "沃格勒特的巫师帽")),
    # 咒刃（耀光）被动不叠加，避免同时推荐三相 + 巫妖
    ("spellblade", ("三相之力", "巫妖之祸", "冰脉护手")),
)

NON_SHOP_SPECIAL_ITEMS = {"金铲铲", "虚空献祭", "终极九头蛇", "沃格勒特的巫师帽"}

# 出装先后顺序优先级（解决统计数据只有“终局持有”没有“购买顺序”的问题）
# 0: 必须最先出的叠层成长装；1: 常规首件启动装；2: 中期核心装；3: 后期倍率/百分比穿透/终局防装；4: 鞋子
_BUILD_ORDER_PRIORITY: Dict[str, int] = {
    # 0 - 叠层装最优先
    **{
        k: 0
        for k in (
            "狂妄", "心之钢", "时光之杖", "育恩塔尔荒野箭",
            "魔宗", "魔切", "大天使之杖", "炽天使之拥", "凛冬之临", "末日寒冬",
        )
    },
    # 1 - 首件启动装（回蓝/穿甲/特效/清线/辅助核心）
    **{
        k: 1
        for k in (
            "卢登的伙伴", "卢登的回声", "黯炎火炬", "残疫", "兰德里的折磨",
            "收集者", "幽梦之灵", "电震涡流剑", "公理圆弧", "亵渎九头蛇",
            "破败王者之刃", "海妖杀手", "夺萃之镰", "三相之力", "挺进破坏者",
            "贪欲九头蛇", "黑色切割者", "星蚀", "朔极之矛", "纳什之牙", "斯塔缇克电刃",
            "日炎圣盾", "璀璨回响", "月石再生器", "流水法杖",
        )
    },
    # 3 - 后期放大/百分比穿透/终局保命装
    **{
        k: 3
        for k in (
            "灭世者的死亡之帽", "虚空之杖", "蜕生", "放血者的诅咒",
            "多米尼克领主的致意", "凡性的提醒", "赛瑞尔达的怨恨", "界弓",
            "千变者贾修", "霸王血铠", "守护天使", "中娅沙漏", "女妖面纱",
            "水银弯刀", "黎明锋刃",
        )
    },
    # 4 - 鞋子
    **{
        k: 4
        for k in (
            "狂战士胫甲", "法师之靴", "铁板靴", "水银之靴", "明朗之靴", "轻灵之靴", "暴食胫甲",
        )
    },
}

_ITEM_TO_GROUPS: Dict[str, Tuple[str, ...]] = {}
for _gname, _members in ITEM_EXCLUSIVE_GROUPS:
    for _m in _members:
        _ITEM_TO_GROUPS[_m] = _ITEM_TO_GROUPS.get(_m, ()) + (_gname,)


def order_build_items(items: List[str]) -> List[str]:
    """按实战购买顺序稳定重排：叠层装(如狂妄/心之钢)最先，后期穿透/帽子靠后，同档保留原强度顺序。"""
    return [
        name
        for _, _, name in sorted(
            ((_BUILD_ORDER_PRIORITY.get(name, 2), idx, name) for idx, name in enumerate(items))
        )
    ]


def filter_mutually_exclusive_items(items: List[str], limit: Optional[int] = None) -> List[str]:
    """按优先级保留装备并自动剔除游戏内互斥（不能同时购买）或重复的装备。"""
    used_groups: set = set()
    seen: set = set()
    result: List[str] = []
    for name in items:
        clean = str(name).strip()
        if not clean or clean in seen or clean in NON_SHOP_SPECIAL_ITEMS:
            continue
        groups = _ITEM_TO_GROUPS.get(clean, ())
        if any(g in used_groups for g in groups):
            continue
        seen.add(clean)
        used_groups.update(groups)
        result.append(clean)
        if limit is not None and len(result) >= limit:
            break
    return result


@dataclass
class DataMeta:
    patch: str
    matches: int
    source: str


class DataStore:
    """统一管理国服统计大盘 + 自定义机制/流派/锻体/心之钢贴纸规则库。

    内存优化：
    - 启动时仅加载核心英雄与海克斯表（~2.4MB）；
    - 大体积辅助表（hero_items 1.7MB / hero_spells 420KB / item_metadata / 全英雄汇总）按需懒加载，
      显著降低冷启动耗时与后台常驻内存。
    """

    def __init__(
        self,
        bundled_dir: Path = BUNDLED_DIR,
        rules_dir: Path = RULES_DIR,
        cache_dir: Optional[Path] = None,
    ) -> None:
        self.bundled_dir = Path(bundled_dir)
        self.rules_dir = Path(rules_dir)
        self.cache_dir = Path(cache_dir) if cache_dir else (USER_DATA_DIR / "data_cache")

        self.latest: Dict[str, Any] = {}
        self.meta: DataMeta = DataMeta(patch="unknown", matches=0, source="bundled")
        self.heroes: Dict[str, Dict[str, Any]] = {}
        self.augments: Dict[str, Dict[str, Any]] = {}
        self.hero_augments: Dict[str, Dict[str, Dict[str, Any]]] = {}

        # 懒加载大表缓存
        self._hero_items_cache: Optional[Dict[str, Dict[str, Dict[str, Any]]]] = None
        self._hero_spells_cache: Optional[Dict[str, Dict[str, Dict[str, Any]]]] = None
        self._item_metadata_cache: Optional[Dict[str, Dict[str, Any]]] = None
        self._global_augment_stats_cache: Optional[Dict[str, Dict[str, float]]] = None
        self._fallback_items_memo: Dict[Tuple[str, int], List[str]] = {}
        self._archetype_memo: Dict[str, str] = {}
        self._item_name_types_cache: Optional[Dict[str, set]] = None

        # 规则库
        self.synergies: Dict[str, Any] = {}
        self.playstyles: Dict[str, Any] = {}
        self.anvils: Dict[str, Any] = {}
        self.stickers: Dict[str, Any] = {}

        # 反向索引（名称 -> ID）与热重载版本号
        self.hero_name_to_id: Dict[str, str] = {}
        self.augment_name_to_id: Dict[str, str] = {}
        self.reload_version: int = 0

        self.reload()

    def _data_dir(self) -> Path:
        if (self.cache_dir / "heroes.json").exists() and (self.cache_dir / "augments.json").exists():
            return self.cache_dir
        return self.bundled_dir

    @staticmethod
    def _load_json(path: Path, default: Any) -> Any:
        if not path.exists():
            return default
        try:
            with path.open("r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return default

    def reload(self) -> None:
        src = self._data_dir()
        self.latest = self._load_json(src / "latest.json", {})
        self.heroes = self._load_json(src / "heroes.json", {})
        self.augments = self._load_json(src / "augments.json", {})
        self.hero_augments = self._load_json(src / "hero_augments.json", {})

        # 清空懒加载缓存，按需再读取
        self._hero_items_cache = None
        self._hero_spells_cache = None
        self._item_metadata_cache = None
        self._global_augment_stats_cache = None
        self._fallback_items_memo.clear()
        self._archetype_memo.clear()
        self._item_name_types_cache = None

        self.meta = DataMeta(
            patch=str(self.latest.get("patch", "16.23")),
            matches=int(self.latest.get("matches", 0)),
            source="updated_cache" if src == self.cache_dir else "bundled",
        )

        self.synergies = self._load_json(self.rules_dir / "synergies.json", {})
        self.playstyles = self._load_json(self.rules_dir / "playstyles.json", {})
        self.anvils = self._load_json(self.rules_dir / "anvils.json", {})
        self.stickers = self._load_json(self.rules_dir / "heartsteel_stickers.json", {})

        self._build_indices()
        self.reload_version += 1

    @property
    def hero_items(self) -> Dict[str, Dict[str, Dict[str, Any]]]:
        if self._hero_items_cache is None:
            self._hero_items_cache = self._load_json(self._data_dir() / "hero_items.json", {})
        return self._hero_items_cache

    @property
    def hero_spells(self) -> Dict[str, Dict[str, Dict[str, Any]]]:
        if self._hero_spells_cache is None:
            self._hero_spells_cache = self._load_json(self._data_dir() / "hero_spells.json", {})
        return self._hero_spells_cache

    @property
    def item_metadata(self) -> Dict[str, Dict[str, Any]]:
        if self._item_metadata_cache is None:
            self._item_metadata_cache = self._load_json(self._data_dir() / "item_metadata.json", {})
        return self._item_metadata_cache

    @property
    def global_augment_stats(self) -> Dict[str, Dict[str, float]]:
        if self._global_augment_stats_cache is None:
            agg: Dict[str, List[int]] = {}
            for hero_map in self.hero_augments.values():
                for aid, row in hero_map.items():
                    g = int(row.get("games", 0))
                    w = int(row.get("wins", 0))
                    pair = agg.get(aid)
                    if pair is None:
                        agg[aid] = [g, w]
                    else:
                        pair[0] += g
                        pair[1] += w
            self._global_augment_stats_cache = {
                aid: {
                    "games": float(vals[0]),
                    "wins": float(vals[1]),
                    "win_rate": (vals[1] / vals[0]) if vals[0] > 0 else 0.5,
                }
                for aid, vals in agg.items()
            }
        return self._global_augment_stats_cache

    def _build_indices(self) -> None:
        self.hero_name_to_id = {}
        # 优先载入中英文/内部代号全量别名表（支持 Yasuo / MonkeyKing / 疾风剑豪 / 亚索）
        aliases = self._load_json(self.bundled_dir / "champion_aliases.json", {})
        if isinstance(aliases, dict):
            for k, hid in aliases.items():
                key = str(k).strip().lower()
                if key and str(hid) in self.heroes:
                    self.hero_name_to_id[key] = str(hid)

        for hid, info in self.heroes.items():
            name = str(info.get("name", "")).strip()
            title = str(info.get("title", "")).strip()
            if name:
                self.hero_name_to_id[name] = hid
                self.hero_name_to_id[name.lower()] = hid
            if title:
                self.hero_name_to_id[title] = hid
                self.hero_name_to_id[title.lower()] = hid

        self.augment_name_to_id = {}
        for aid, info in self.augments.items():
            name = str(info.get("name", "")).strip()
            if name:
                self.augment_name_to_id[name] = aid

    def resolve_hero_id(self, hero_ref: Optional[str]) -> Optional[str]:
        if not hero_ref:
            return None
        key = str(hero_ref).strip()
        if key in self.heroes:
            return key
        low = key.lower()
        # 兼容 Live Client Data 的 rawChampionName: "game_character_displayname_Yasuo"
        if low.startswith("game_character_displayname_"):
            low = low[len("game_character_displayname_"):]
        return self.hero_name_to_id.get(key) or self.hero_name_to_id.get(low)

    def resolve_augment_id(self, aug_ref: Optional[str]) -> Optional[str]:
        if not aug_ref:
            return None
        key = str(aug_ref).strip()
        if key in self.augments:
            return key
        return self.augment_name_to_id.get(key)

    def hero_name(self, hero_id: str) -> str:
        return str(self.heroes.get(hero_id, {}).get("name", hero_id))

    def augment_name(self, augment_id: str) -> str:
        name = str(self.augments.get(augment_id, {}).get("name", augment_id))
        pk = self.synergies.get("pentakill_labels", {})
        if augment_id in pk and name:
            return f"{name}（强化 {pk[augment_id]}）"
        return name

    def augment_rarity(self, augment_id: str) -> str:
        return str(self.augments.get(augment_id, {}).get("rarity", "gold"))

    def fallback_core_items(self, hero_id: str, limit: int = 6) -> List[str]:
        """当英雄没有手写流派装备时，基于大样本过滤（防顺风幸存者偏差）提取核心成装并缓存结果。"""
        memo_key = (hero_id, limit)
        if memo_key in self._fallback_items_memo:
            return list(self._fallback_items_memo[memo_key])

        raw_items = self.hero_items.get(hero_id, {})
        if not raw_items:
            return []
        hero_games = max(1, int(self.heroes.get(hero_id, {}).get("games", 1)))
        min_games = max(300, int(hero_games * 0.015))
        meta_db = self.item_metadata
        hero_wr = float(self.heroes.get(hero_id, {}).get("win_rate", 0.5))

        candidates: List[Tuple[float, str]] = []
        for iid, row in raw_items.items():
            meta = meta_db.get(iid)
            if not meta:
                continue
            cost = int(meta.get("total", 0))
            name = str(meta.get("name", ""))
            # 跳过小件、6000金棱彩/任务特殊装，只保留商店可正常购买的成装
            if cost < 2200 or cost >= 4500 or name in NON_SHOP_SPECIAL_ITEMS:
                continue
            games = int(row.get("games", 0))
            if games < min_games:
                continue
            wr = float(row.get("win_rate", 0.5))
            smoothed = (wr * games + hero_wr * 600) / (games + 600)
            score = smoothed * 100 + min(3.0, (games / hero_games) * 10)
            candidates.append((score, name))

        candidates.sort(key=lambda x: x[0], reverse=True)
        picked = filter_mutually_exclusive_items([name for _, name in candidates], limit=limit)
        result = order_build_items(picked)

        self._fallback_items_memo[memo_key] = result
        return list(result)

    def infer_hero_archetype(self, hero_id: Optional[str]) -> str:
        """为全部 173 位英雄自动推断流派原型（避免未手写流派表的法师/射手被误判为战士）。"""
        if not hero_id:
            return "bruiser"
        if hero_id in self._archetype_memo:
            return self._archetype_memo[hero_id]

        # 优先使用手写默认流派的原型
        hero_cfg = self.playstyles.get("heroes", {}).get(hero_id)
        if hero_cfg and hero_cfg.get("playstyles"):
            default_id = hero_cfg.get("default_style")
            for st in hero_cfg["playstyles"]:
                if st.get("id") == default_id:
                    arch = str(st.get("archetype", "bruiser"))
                    self._archetype_memo[hero_id] = arch
                    return arch
            arch = str(hero_cfg["playstyles"][0].get("archetype", "bruiser"))
            self._archetype_memo[hero_id] = arch
            return arch

        if self._item_name_types_cache is None:
            self._item_name_types_cache = {
                str(v.get("name", "")): set(v.get("types") or ())
                for v in self.item_metadata.values()
                if v.get("name")
            }

        items = self.fallback_core_items(hero_id, limit=5)
        ap = crit = aspd = lethality = tank = supp = ad = 0
        for it in items:
            t = self._item_name_types_cache.get(it, set())
            if "SpellDamage" in t:
                ap += 1
            if "CriticalStrike" in t:
                crit += 1
            if "AttackSpeed" in t:
                aspd += 1
            if "ArmorPenetration" in t and "CriticalStrike" not in t and "Health" not in t:
                lethality += 1
            if ({"Armor", "SpellBlock", "MagicResist", "Health"} & t) and "Damage" not in t and "SpellDamage" not in t:
                tank += 1
            if "ManaRegen" in t and "SpellDamage" in t:
                supp += 1
            if "Damage" in t:
                ad += 1

        if supp >= 2:
            arch = "support"
        elif tank >= 3:
            arch = "tank"
        elif ap >= 3:
            arch = "ap_burst"
        elif crit >= 2:
            arch = "ad_crit"
        elif aspd >= 2 and ad >= 2:
            arch = "ad_onhit"
        elif lethality >= 2:
            arch = "ad_lethality"
        elif ap >= 2 and ad <= 1:
            arch = "ap_burst"
        elif ad >= 2:
            arch = "bruiser"
        elif tank >= 2:
            arch = "tank"
        else:
            arch = "bruiser"

        self._archetype_memo[hero_id] = arch
        return arch

    def infer_hero_damage_role(self, hero_ref: Optional[str]) -> Tuple[str, bool]:
        """返回 (主要伤害类型 'magic'/'physical', 是否坦克前排)，覆盖全部 173 英雄。"""
        hid = self.resolve_hero_id(hero_ref)
        if not hid:
            return "physical", False
        arch = self.infer_hero_archetype(hid)
        is_magic = arch in ("ap_burst", "ap_poke", "support")
        is_tank = arch == "tank"
        return ("magic" if is_magic else "physical"), is_tank

    def sync_latest_from_github(self, timeout: int = 15) -> Tuple[bool, str]:
        """原子化同步：全部文件下载并 SHA256 校验通过后再一次性切换缓存目录，断网不损旧数据。"""
        staging = self.cache_dir.parent / f"{self.cache_dir.name}_staging"
        try:
            req = urllib.request.Request(
                f"{ARAMHEX_DATA_RAW}/latest.json",
                headers={"User-Agent": "HaidouAssistant/1.0.0"},
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                latest_raw = resp.read()
            latest = json.loads(latest_raw.decode("utf-8"))
            remote_patch = str(latest.get("patch", ""))
            patch_path = str(latest.get("path", ""))
            files_meta = latest.get("files", {})
            if not patch_path:
                return False, "远端 latest.json 缺少 path 字段"

            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
            staging.mkdir(parents=True, exist_ok=True)

            for fn in SYNC_FILES:
                url = f"{ARAMHEX_DATA_RAW}/{patch_path}/{fn}"
                r = urllib.request.Request(url, headers={"User-Agent": "HaidouAssistant/1.0.0"})
                with urllib.request.urlopen(r, timeout=timeout) as resp:
                    payload = resp.read()
                expected_sha = files_meta.get(fn, {}).get("sha256")
                if expected_sha and hashlib.sha256(payload).hexdigest() != expected_sha:
                    shutil.rmtree(staging, ignore_errors=True)
                    return False, f"{fn} 校验失败（SHA256 不匹配），已自动保留原数据"
                (staging / fn).write_bytes(payload)

            (staging / "latest.json").write_bytes(latest_raw)

            # 全部校验通过，原子替换缓存目录
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            for src_file in staging.iterdir():
                src_file.replace(self.cache_dir / src_file.name)
            shutil.rmtree(staging, ignore_errors=True)

            self.reload()
            return True, f"已同步最新国服版本 {remote_patch}（{self.meta.matches:,} 场）"
        except Exception as exc:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
            return False, f"同步失败（已保留原有本地数据）：{exc}"
