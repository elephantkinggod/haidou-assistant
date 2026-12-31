"""核心算法与 3.36 全场景自动化自测（Python 标准库 unittest，无需额外依赖）。"""

from __future__ import annotations

import unittest

from haidou.adapters.live_client import fetch_live_snapshot, parse_all_game_data
from haidou.config import Settings
from haidou.data_store import DataStore, ITEM_EXCLUSIVE_GROUPS, filter_mutually_exclusive_items, order_build_items
from haidou.engine.anvil import AnvilScorer, EnemyComposition, PlayerStats
from haidou.engine.champ_select import ChampSelectAdvisor
from haidou.engine.recommender import AugmentRecommender
from haidou.engine.stats import bayesian_smooth, compute_augment_stat
from haidou.vision.detector import ScreenOfferDetector, scale_rel_boxes_to_window
from haidou.vision.matcher import NameMatcher
from haidou.vision.window import Rect


class TestHaidouAssistant(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.store = DataStore()
        cls.recommender = AugmentRecommender(cls.store)
        cls.anvil = AnvilScorer(cls.store)
        cls.champ_advisor = ChampSelectAdvisor(cls.store)
        cls.matcher = NameMatcher(cls.store)
        cls.detector = ScreenOfferDetector(cls.store)

    def test_bundled_cn_data_loaded(self) -> None:
        """验证已成功加载国服 16.23 版本 840 万场开源数据集。"""
        self.assertGreaterEqual(len(self.store.heroes), 160)
        self.assertGreaterEqual(len(self.store.augments), 200)
        self.assertGreater(self.store.meta.matches, 1_000_000)
        self.assertEqual(self.store.resolve_hero_id("亚索"), "157")
        self.assertEqual(self.store.resolve_augment_id("秘术冲拳"), "1058")
        self.assertEqual(self.store.resolve_augment_id("双刀流"), "1225")

    def test_bayesian_smoothing_prevents_small_sample_trap(self) -> None:
        """小样本 65% 虚高胜率应被拉回先验附近，且不应超过大样本 56% 成为首选。"""
        small = compute_augment_stat(raw_win_rate=0.65, games=20, hero_base_win_rate=0.50, k=300)
        large = compute_augment_stat(raw_win_rate=0.56, games=5000, hero_base_win_rate=0.50, k=300)
        self.assertLess(small.smoothed_win_rate, 0.52)
        self.assertEqual(small.sample_level, "偏少")
        self.assertGreater(large.delta_pp, small.delta_pp)
        self.assertAlmostEqual(bayesian_smooth(0.50, 0, 0.50), 0.50)

    def test_yasuo_mystic_punch_dual_wield_combo_reversal(self) -> None:
        """3.36 场景1：亚索已有「秘术冲拳」时，「双刀流」触发 +2 联动加分成为首选。"""
        ev = self.recommender.evaluate_offer(
            hero_ref="亚索",
            offered_augments=["双刀流", "战争交响乐", "踢踏舞"],
            selected_augments=["秘术冲拳"],
        )
        by_name = {c.name: c for c in ev.cards}
        dual = by_name["双刀流"]
        self.assertGreaterEqual(dual.synergy_bonus_pp, 2.0)
        self.assertTrue(any("秘术冲拳" in t for t in dual.synergy_tags))
        self.assertEqual(dual.verdict, "留（首选）")

    def test_verdict_always_matches_highest_displayed_score(self) -> None:
        """确保「留（首选）」永远是同屏显示分数最高的卡，绝不出现高分被标「刷」的矛盾。"""
        for hero, offered in (
            ("薇恩", ["弹跳蜜蜂", "双刀流", "战争交响乐"]),
            ("厄运小姐", ["大法师", "纯粹主义者 - 术师", "关键暴击"]),
            ("亚索", ["双刀流", "战争交响乐", "踢踏舞"]),
            ("瑟提", ["星界躯体", "坦克引擎", "加固护盾"]),
        ):
            ev = self.recommender.evaluate_offer(hero, offered)
            valid = [c for c in ev.cards if c.verdict != "无数据"]
            best = next(c for c in valid if c.verdict == "留（首选）")
            max_score = max(c.score_100 for c in valid)
            self.assertEqual(best.score_100, max_score, f"{hero} {offered}: best={best.score_100} != max={max_score}")

    def test_no_mutually_exclusive_items_across_all_heroes(self) -> None:
        """全量 173 英雄自动出装与全部手写流派，绝不出现不能同时出的互斥装备。"""
        # 1) 单元测试典型互斥组合
        filtered = filter_mutually_exclusive_items(
            ["多米尼克领主的致意", "凡性的提醒", "赛瑞尔达的怨恨", "不朽盾弓", "斯特拉克的挑战护手", "日炎圣盾", "璀璨回响", "无尽之刃"]
        )
        self.assertEqual(filtered, ["多米尼克领主的致意", "不朽盾弓", "日炎圣盾", "无尽之刃"])

        # 2) 全量扫描 173 英雄自动出装 + 手写流派
        def assert_no_conflict(label: str, items: list) -> None:
            for gname, members in ITEM_EXCLUSIVE_GROUPS:
                hits = [x for x in items if x in members]
                self.assertLessEqual(len(hits), 1, f"{label} 存在互斥装备({gname}): {hits}")

        for hid in self.store.heroes:
            assert_no_conflict(f"fallback:{hid}", self.store.fallback_core_items(hid))
            for st in self.recommender.get_hero_playstyles(hid):
                plan = self.recommender.resolve_playstyle(hid, manual_style_id=st["id"])
                assert_no_conflict(f"style:{hid}/{st['id']}", plan.core_items)

        # 3) 验证叠层装（狂妄/心之钢/育恩塔尔）永远排在后期穿透/帽子之前，且咒刃不重复推荐
        ordered = order_build_items(["灭世者的死亡之帽", "多米尼克领主的致意", "无尽之刃", "收集者", "狂妄"])
        self.assertEqual(ordered[0], "狂妄")
        self.assertEqual(ordered[1], "收集者")
        self.assertEqual(ordered[-1], "多米尼克领主的致意")
        self.assertEqual(filter_mutually_exclusive_items(["三相之力", "巫妖之祸", "魔宗"]), ["三相之力", "魔宗"])

    def test_unlisted_heroes_archetype_and_enemy_damage_inference(self) -> None:
        """验证未手写流派表的 160+ 英雄能自动推断准确原型，法师不再被误推攻击力碎片。"""
        self.assertEqual(self.store.infer_hero_archetype(self.store.resolve_hero_id("泽拉斯")), "ap_burst")
        self.assertEqual(self.store.infer_hero_archetype(self.store.resolve_hero_id("阿狸")), "ap_burst")
        self.assertEqual(self.store.infer_hero_archetype(self.store.resolve_hero_id("金克丝")), "ad_crit")
        self.assertEqual(self.store.infer_hero_archetype(self.store.resolve_hero_id("索拉卡")), "support")
        self.assertEqual(self.store.infer_hero_archetype(self.store.resolve_hero_id("奥恩")), "tank")

        # 泽拉斯（未手写 playstyles.json）拿锻体碎片，法强必须压倒攻击力成为首选
        xerath_plan = self.recommender.resolve_playstyle(self.store.resolve_hero_id("泽拉斯"))
        res = self.anvil.score_offer(["攻击力碎片", "法术强度碎片", "护甲碎片"], archetype=xerath_plan.archetype)
        by_id = {x.shard_id: x for x in res}
        self.assertEqual(by_id["ap"].verdict, "留（首选）")
        self.assertGreater(by_id["ap"].score, by_id["ad"].score)

        # 全量 173 英雄敌方伤害自动识别（即便是未列在静态表里的冷门法师也准确判为 magic）
        snap = parse_all_game_data(
            {
                "activePlayer": {"riotId": "Me#1", "level": 7, "championStats": {"critChance": 0}},
                "allPlayers": [
                    {"riotId": "Me#1", "team": "ORDER", "championName": "墨菲特"},
                    {"riotId": "E1#1", "team": "CHAOS", "championName": "维克兹"},
                    {"riotId": "E2#1", "team": "CHAOS", "championName": "佐伊"},
                    {"riotId": "E3#1", "team": "CHAOS", "championName": "薇古丝"},
                    {"riotId": "E4#1", "team": "CHAOS", "championName": "丽桑卓"},
                    {"riotId": "E5#1", "team": "CHAOS", "championName": "塔莉垭"},
                ],
            },
            store=self.store,
        )
        self.assertIsNotNone(snap)
        self.assertEqual(snap.enemy_comp.magic_count, 5)
        self.assertEqual(snap.enemy_comp.physical_count, 0)

        # 锻体三张全低分时，仍稳定把最高分标为首选，绝不出现全员不选或分数倒挂
        weak = self.anvil.score_offer(["暴击几率碎片", "穿甲碎片", "攻击力碎片"], archetype="support")
        best = max(weak, key=lambda x: x.score)
        self.assertEqual(best.verdict, "留（首选）")

        # 普通卡片文字不应误触发心之钢贴纸
        st = self.detector.classify_texts(["双刀流", "战争交响乐", "踢踏舞"])
        self.assertEqual(st.sticker_members, [None, None, None])

    def test_enemy_offmeta_builds_override_default_damage_type(self) -> None:
        """对面出非常规流派（AP石头人/AP女枪/AP卡莎/AD卡牌）时，按实际装备动态重判伤害类型。"""
        snap = parse_all_game_data(
            {
                "activePlayer": {"riotId": "Me#1", "level": 11, "championStats": {"critChance": 0}},
                "allPlayers": [
                    {"riotId": "Me#1", "team": "ORDER", "championName": "奥恩"},
                    # AP 墨菲特：风暴狂涌(4646) + 影焰(4645) -> 应识别为法师且非坦克
                    {"riotId": "E1#1", "team": "CHAOS", "championName": "墨菲特", "items": [{"itemID": 4646}, {"itemID": 4645}]},
                    # AP 厄运小姐：黯炎火炬(2503) + 兰德里(6653) -> 应识别为法师
                    {"riotId": "E2#1", "team": "CHAOS", "championName": "厄运小姐", "items": [{"itemID": 2503}, {"itemID": 6653}]},
                    # AP 卢锡安：黯炎火炬(2503) + 虚空之杖(3135) -> 应识别为法师
                    {"riotId": "E3#1", "team": "CHAOS", "championName": "卢锡安", "items": [{"itemID": 2503}, {"itemID": 3135}]},
                    # 常规拉克丝：无装备 -> 默认法师
                    {"riotId": "E4#1", "team": "CHAOS", "championName": "拉克丝", "items": []},
                    # AD 阿狸：收集者(6676) + 无尽(3031) -> 应从法师纠正为物理
                    {"riotId": "E5#1", "team": "CHAOS", "championName": "阿狸", "items": [{"itemID": 6676}, {"itemID": 3031}]},
                ],
            },
            store=self.store,
        )
        self.assertIsNotNone(snap)
        self.assertEqual(snap.enemy_comp.magic_count, 4)
        self.assertEqual(snap.enemy_comp.physical_count, 1)
        self.assertEqual(snap.enemy_comp.tank_count, 0)
        self.assertIn("魔抗", snap.enemy_comp.defense_tip())

        # 出装随敌方动态调整：面对 4 法师时墨菲特自动换水银鞋+自然之力，面对高回复时暴击流自动换凡性的提醒
        malph_vs_ap = self.recommender.resolve_playstyle("54", enemy_comp=snap.enemy_comp)
        self.assertIn("水银之靴", malph_vs_ap.core_items)
        self.assertIn("自然之力", malph_vs_ap.core_items)
        mf_vs_heal = self.recommender.resolve_playstyle(
            "21",
            manual_style_id="mf_crit",
            enemy_comp=EnemyComposition(physical_count=2, magic_count=3, tank_count=1, heal_count=3),
        )
        self.assertIn("凡性的提醒", mf_vs_heal.core_items)
        self.assertNotIn("多米尼克领主的致意", mf_vs_heal.core_items)

        # 多流派合并视图：亚索共有装只列一次，仅分歧处标注流派（16.23 最新暴击流已升级为育恩塔尔+毁坏仪式+死亡之舞）
        merged = self.recommender.build_merged_view("157")
        self.assertIn("死亡之舞", merged.shared_items)
        self.assertEqual(len(merged.style_lines), 2)
        for sl in merged.style_lines:
            self.assertNotIn("死亡之舞", sl.diff_items)

    def test_vayne_bouncing_bee_special_playstyle(self) -> None:
        """3.36 场景2：薇恩刷出「弹跳蜜蜂」识别特殊玩法「弹跳蜜蜂Q流」并切主Q加点。"""
        ev = self.recommender.evaluate_offer(
            hero_ref="薇恩",
            offered_augments=["弹跳蜜蜂", "双刀流", "战争交响乐"],
            selected_augments=["弹跳蜜蜂"],
        )
        bee = next(c for c in ev.cards if c.name == "弹跳蜜蜂")
        self.assertIsNotNone(bee.special_playstyle_alert)
        self.assertIn("弹跳蜜蜂Q流", bee.special_playstyle_alert or "")
        self.assertEqual(ev.playstyle.name, "弹跳蜜蜂Q流")
        self.assertEqual(ev.playstyle.skill_order, "Q > W > E")

    def test_malphite_anvil_enemy_comp_switch(self) -> None:
        """3.36 新1：墨菲特面对 5 物理 vs 5 法师，护甲与魔抗碎片首选自动反转。"""
        vs_ad = self.anvil.score_offer(
            offered_shards=["护甲碎片", "魔抗碎片", "暴击几率碎片"],
            archetype="tank",
            enemy_comp=EnemyComposition(physical_count=5, magic_count=0, tank_count=1),
        )
        ad_map = {x.shard_id: x for x in vs_ad}
        self.assertEqual(ad_map["armor"].score, 26.0)
        self.assertEqual(ad_map["mr"].score, 4.0)
        self.assertEqual(ad_map["armor"].verdict, "留（首选）")

        vs_ap = self.anvil.score_offer(
            offered_shards=["护甲碎片", "魔抗碎片", "暴击几率碎片"],
            archetype="tank",
            enemy_comp=EnemyComposition(physical_count=0, magic_count=5, tank_count=0),
        )
        ap_map = {x.shard_id: x for x in vs_ap}
        self.assertEqual(ap_map["mr"].score, 25.0)
        self.assertEqual(ap_map["armor"].score, 6.0)
        self.assertEqual(ap_map["mr"].verdict, "留（首选）")

    def test_caitlyn_anvil_crit_overflow_protection(self) -> None:
        """3.36 新1：凯特琳暴击率 100% 时，暴击碎片降至 10 分不选，攻击力碎片 80 分首选。"""
        res = self.anvil.score_offer(
            offered_shards=["暴击几率碎片", "攻击力碎片", "法术强度碎片"],
            archetype="ad_crit",
            player_stats=PlayerStats(crit_chance=1.0),
        )
        by_id = {x.shard_id: x for x in res}
        self.assertEqual(by_id["crit"].score, 10.0)
        self.assertEqual(by_id["crit"].verdict, "不选")
        self.assertIsNotNone(by_id["crit"].overflow_warning)
        self.assertEqual(by_id["ad"].score, 80.0)
        self.assertEqual(by_id["ad"].verdict, "留（首选）")

    def test_lux_anvil_ad_to_ap_conversion_reversal(self) -> None:
        """3.36 新1：拉克丝拿「物理转魔法」后，攻击力碎片联动得 117 分反超法强碎片 100 分。"""
        res = self.anvil.score_offer(
            offered_shards=["攻击力碎片", "法术强度碎片", "护甲碎片"],
            archetype="ap_burst",
            selected_augments=["物理转魔法"],
        )
        by_id = {x.shard_id: x for x in res}
        self.assertEqual(by_id["ad"].score, 117.0)
        self.assertEqual(by_id["ap"].score, 100.0)
        self.assertEqual(by_id["ad"].verdict, "留（首选）")
        self.assertTrue(any("物理转魔法" in t for t in by_id["ad"].conversion_tags))

    def test_sett_heartsteel_sticker_overtakes_celestial(self) -> None:
        """3.36 新2：瑟提坦克流，「坦克引擎」带瑟提贴纸（+2.5分）反超「星界躯体」成为首选。"""
        no_sticker = self.recommender.evaluate_offer(
            hero_ref="瑟提",
            offered_augments=["星界躯体", "坦克引擎", "加固护盾"],
            selected_augments=["钢化你心"],
            card_stickers=[None, None, None],
        )
        with_sticker = self.recommender.evaluate_offer(
            hero_ref="瑟提",
            offered_augments=["星界躯体", "坦克引擎", "加固护盾"],
            selected_augments=["钢化你心"],
            card_stickers=[None, "瑟提", None],
        )
        c_no = {c.name: c for c in no_sticker.cards}["坦克引擎"]
        c_yes = {c.name: c for c in with_sticker.cards}["坦克引擎"]
        self.assertAlmostEqual(c_yes.sticker_bonus_pp, 2.5)
        self.assertGreater(c_yes.final_delta_pp, c_no.final_delta_pp)
        self.assertEqual(c_yes.verdict, "留（首选）")

    def test_miss_fortune_skill_order_follows_playstyle(self) -> None:
        """3.36 新3：厄运小姐常规为 Q>W>E，拿到「老练狙神」自动切法术流并切换为 E>W>Q。"""
        default_plan = self.recommender.resolve_playstyle("21")
        self.assertEqual(default_plan.skill_order, "Q > W > E")

        ap_plan = self.recommender.resolve_playstyle("21", selected_augment_ids=["1113"])
        self.assertEqual(ap_plan.name, "法术流")
        self.assertEqual(ap_plan.skill_order, "E > W > Q")
        self.assertIn("兰德里的折磨", ap_plan.core_items)

        # 手动切换回穿甲流 -> 加点同步切回 Q > W > E
        leth_plan = self.recommender.resolve_playstyle("21", selected_augment_ids=["1113"], manual_style_id="mf_lethality")
        self.assertEqual(leth_plan.name, "穿甲流")
        self.assertEqual(leth_plan.skill_order, "Q > W > E")

    def test_champ_select_advisor_and_ocr_matcher(self) -> None:
        """验证选人阶段梯度排序与 OCR 错别字模糊匹配。"""
        badges = self.champ_advisor.evaluate_pool(["亚索", "塔姆", "墨菲特"])
        self.assertEqual(len(badges), 3)
        self.assertTrue(badges[0].recommend_pick)
        self.assertEqual(badges[0].name, "亚索")

        # OCR 常见错字纠偏
        aid, score = self.matcher.match_augment("密术冲拳")
        self.assertEqual(aid, "1058")
        self.assertGreaterEqual(score, 90.0)

        # 自动区分海克斯三选一与锻体碎片三选一
        aug_state = self.detector.classify_texts(["双刀流", "战争交响乐", "踢踏舞"])
        self.assertEqual(aug_state.mode, "augment_offer")

        anvil_state = self.detector.classify_texts(["攻击力碎片", "法术强度碎片", "护甲碎片"])
        self.assertEqual(anvil_state.mode, "anvil_offer")

        # 21:9 带鱼屏坐标换算校验（等高居中）
        boxes = scale_rel_boxes_to_window(Rect(0, 0, 2560, 1080), [(0.25, 0.4, 0.4, 0.45)])
        self.assertGreater(boxes[0].left, 0)
        self.assertGreater(boxes[0].width, 100)

    def test_safe_defaults_and_live_client_parser(self) -> None:
        """默认开启 2999 只读自动认英雄（不扫进程不读内存），关闭时绝不请求；支持中英文与 rawChampionName。"""
        s = Settings()
        self.assertTrue(s.enable_live_client_api)
        self.assertTrue(s.auto_hide_anchor)
        self.assertIsNone(fetch_live_snapshot(enabled=False))

        mock_payload = {
            "activePlayer": {
                "riotId": "Player1#CN1",
                "riotIdGameName": "Player1",
                "level": 11,
                "championStats": {"critChance": 1.0, "attackSpeed": 1.8, "armor": 70, "magicResist": 45, "abilityHaste": 25},
            },
            "allPlayers": [
                {"riotId": "Player1#CN1", "team": "ORDER", "championName": "Caitlyn", "rawChampionName": "game_character_displayname_Caitlyn"},
                {"riotId": "E1#CN1", "team": "CHAOS", "championName": "Lux"},
                {"riotId": "E2#CN1", "team": "CHAOS", "championName": "Xerath"},
                {"riotId": "E3#CN1", "team": "CHAOS", "championName": "Brand"},
                {"riotId": "E4#CN1", "team": "CHAOS", "championName": "Annie"},
                {"riotId": "E5#CN1", "team": "CHAOS", "championName": "Morgana"},
            ],
        }
        snap = parse_all_game_data(mock_payload)
        self.assertIsNotNone(snap)
        self.assertEqual(self.store.resolve_hero_id(snap.hero_name), "51")
        self.assertEqual(self.store.resolve_hero_id("game_character_displayname_Yasuo"), "157")
        self.assertEqual(self.store.resolve_hero_id("MonkeyKing"), "62")
        self.assertEqual(snap.player_stats.crit_chance, 1.0)
        self.assertEqual(snap.enemy_comp.magic_count, 5)
        self.assertEqual(snap.enemy_comp.physical_count, 0)

    def test_jhin_4_choice_portal_detection_and_scoring(self) -> None:
        """特殊城邦（如戏命师城邦 4 选 1）：自动识别 4 张海克斯卡并输出唯一首选。"""
        from haidou.vision.detector import FOUR_CARD_TITLE_BOXES_16_9

        rects_4 = scale_rel_boxes_to_window(Rect(0, 0, 1920, 1080), FOUR_CARD_TITLE_BOXES_16_9)
        self.assertEqual(len(rects_4), 4)
        # 4 张卡必须严格从左到右不重叠
        for i in range(3):
            self.assertLess(rects_4[i].right, rects_4[i + 1].left)

        state4 = self.detector.classify_texts(
            ["双刀流", "战争交响乐", "踢踏舞", "秘术冲拳"],
            card_rects=rects_4,
        )
        self.assertEqual(state4.mode, "augment_offer")
        self.assertEqual(state4.layout_mode, "4_choice")
        self.assertEqual(len(state4.augment_ids), 4)
        self.assertEqual(len(state4.card_rects), 4)

        ev = self.recommender.evaluate_offer(
            hero_ref="亚索",
            offered_augments=state4.augment_ids,
        )
        self.assertEqual(len(ev.cards), 4)
        best_cards = [c for c in ev.cards if c.verdict == "留（首选）"]
        self.assertEqual(len(best_cards), 1)
        self.assertEqual(best_cards[0].score_100, max(c.score_100 for c in ev.cards))

    def test_no_formulaic_essence_reaver_and_high_winrate_core_builds(self) -> None:
        """去除公式化夺萃之镰：无蓝条/非高频技能英雄不推夺萃，高频技能+蓝条英雄保留，且采用最新高胜率核心三件套。"""
        # 1) 无蓝条与普攻为主的英雄（剑圣、雷恩加尔、剑姬、亚索）不应被公式化推夺萃之镰
        for hid in ("11", "107", "114", "157"):
            items = self.store.fallback_core_items(hid, limit=6)
            self.assertNotIn("夺萃之镰", items, f"英雄 {hid} 不应公式化推荐夺萃之镰: {items}")

        # 2) 高频技能+有蓝条英雄（斯莫德）合理保留夺萃之镰
        smolder_items = self.store.fallback_core_items("901", limit=6)
        self.assertIn("夺萃之镰", smolder_items)

        # 3) 伊泽瑞尔与塞拉斯不再出现 AD/AP 缝合怪或三相+夺萃冲突
        ez_styles = self.recommender.get_hero_playstyles("81")
        self.assertGreaterEqual(len(ez_styles), 2)
        for st in ez_styles:
            self.assertNotIn("灭世者的死亡之帽", st["core_items"])
            self.assertFalse("三相之力" in st["core_items"] and "夺萃之镰" in st["core_items"])

    def test_selected_augments_dynamically_adapt_items_for_all_heroes(self) -> None:
        """局内记录已选海克斯后，所有英雄（含未手写流派表英雄）的出装应实时动态调整。"""
        # 1) 金克丝（未手写流派表）拿到「升级：收集者(1320)」-> 收集者立刻置顶首件
        jinx_view = self.recommender.build_merged_view("222", selected_augment_ids=["1320"])
        self.assertEqual(len(jinx_view.selected_augment_chips), 1)
        self.assertIn("升级：收集者", jinx_view.selected_augment_chips[0][1])
        self.assertTrue(any("收集者" in t for t in jinx_view.adapted_tags))
        jinx_plan = self.recommender.resolve_playstyle("222", selected_augment_ids=["1320"])
        self.assertEqual(jinx_plan.core_items[0], "收集者")

        # 2) 阿狸（未手写流派表）拿到「珠光护手(1048)」-> 动态补入无尽之刃与影焰
        ahri_plan = self.recommender.resolve_playstyle("103", selected_augment_ids=["1048"])
        self.assertIn("无尽之刃", ahri_plan.core_items)

        # 3) 安妮（未手写流派表）拿到「命运之武器(3081)」-> 从 hero_augment_items.json 拉取专属高胜率首件
        annie_plan = self.recommender.resolve_playstyle("1", selected_augment_ids=["3081"])
        self.assertIn(annie_plan.core_items[0], ("风暴狂涌", "影焰"))

        # 4) 蒙多（坦克）拿到「钢化你心(1152)」-> 心之钢置顶首件且补霸王血铠
        mundo_plan = self.recommender.resolve_playstyle("36", selected_augment_ids=["1152"])
        self.assertEqual(mundo_plan.core_items[0], "心之钢")
        self.assertIn("霸王血铠", mundo_plan.core_items)

    def test_v4_destiny_weapon_real_scoring_and_round_penalty(self) -> None:
        """命运之武器(3081)按真实首件成装数据评分（不再显示无数据），且非首轮触发可控性扣分。"""
        ev_r1 = self.recommender.evaluate_offer(
            hero_ref="易",
            offered_augments=["3081", "3052"],  # 命运之武器 vs 远射天资
        )
        c_destiny = next(c for c in ev_r1.cards if c.augment_id == "3081")
        c_trap = next(c for c in ev_r1.cards if c.augment_id == "3052")
        self.assertNotEqual(c_destiny.verdict, "无数据")
        self.assertEqual(c_destiny.verdict, "留（首选）")
        self.assertIn(c_destiny.tier, ("OP", "S"))
        self.assertTrue(any("无穷饥渴" in r for r in c_destiny.reasons))
        self.assertTrue(any("陷阱" in r for r in c_trap.reasons))

        ev_r2 = self.recommender.evaluate_offer(
            hero_ref="易",
            offered_augments=["3081"],
            selected_augments=["1058"],
        )
        self.assertLess(ev_r2.cards[0].final_delta_pp, c_destiny.final_delta_pp)
        self.assertTrue(any("非首轮" in r for r in ev_r2.cards[0].reasons))

    def test_v4_synergies_bug_guards_and_hero_fit_rules(self) -> None:
        """验证 4.0 关键联动、巫妖大脑 Bug 避坑、大腕/珠光手镯英雄适配与装甲冲击对菜刀队克制。"""
        # 1) 巫妖大脑(3094) + 歌利亚巨人(1041) 触发已知 Bug 负分警告；+ 钢化你心(1152) 正向联动
        ev_bug = self.recommender.evaluate_offer(
            hero_ref="塔姆",
            offered_augments=["3094"],
            selected_augments=["1041"],
        )
        self.assertLess(ev_bug.cards[0].synergy_bonus_pp, 0)
        self.assertTrue(any("Bug" in r for r in ev_bug.cards[0].reasons))

        ev_steel = self.recommender.evaluate_offer(
            hero_ref="塔姆",
            offered_augments=["3094"],
            selected_augments=["1152"],
        )
        self.assertGreaterEqual(ev_steel.cards[0].synergy_bonus_pp, 2.0)

        # 2) 深红钴蓝闪光(3088) + 虚幻武器(1029) 触发 +2.2 联动，且出装首件黄昏与黎明
        ev_crimson = self.recommender.evaluate_offer(
            hero_ref="沃利贝尔",
            offered_augments=["3088"],
            selected_augments=["1029"],
        )
        self.assertGreaterEqual(ev_crimson.cards[0].synergy_bonus_pp, 2.2)
        voli_plan = self.recommender.resolve_playstyle("106", selected_augment_ids=["3088"])
        self.assertEqual(voli_plan.core_items[0], "黄昏与黎明")

        # 3) 珠光手镯(3123) 与珠光护手(1048) 叠加 +2.0；阿克尚(166) 触发避坑提示
        ev_lucian = self.recommender.evaluate_offer(
            hero_ref="卢锡安",
            offered_augments=["3123"],
            selected_augments=["1048"],
        )
        self.assertGreaterEqual(ev_lucian.cards[0].synergy_bonus_pp, 2.0)

        ev_akshan = self.recommender.evaluate_offer(
            hero_ref="阿克尚",
            offered_augments=["3123"],
        )
        self.assertTrue(any("阿克尚" in r for r in ev_akshan.cards[0].reasons))

        # 4) 装甲冲击(3049) 面对 4 物理菜刀队获得 +1.5 克制加分
        ad_enemy = EnemyComposition(physical_count=4, magic_count=1, tank_count=1)
        ev_armor = self.recommender.evaluate_offer(
            hero_ref="塔里克",
            offered_augments=["3049"],
            enemy_comp=ad_enemy,
        )
        self.assertEqual(ev_armor.cards[0].counter_bonus_pp, 1.5)

    def test_v4_augment_item_builds_butterfly_three_hit_big_shot(self) -> None:
        """验证 4.0 符文驱动出装：迷人蝴蝶分英雄差异、伤不过三特效流、大腕荒野箭、小蜜蜂双烧。"""
        # 1) 迷人蝴蝶(3163)：赛娜电刀+飓风+花晓，宝石不强推月石，娑娜月石+花晓
        senna_plan = self.recommender.resolve_playstyle("235", selected_augment_ids=["3163"])
        self.assertEqual(senna_plan.core_items[:3], ["斯塔缇克电刃", "卢安娜的飓风", "花晓之剑"])

        taric_plan = self.recommender.resolve_playstyle("44", selected_augment_ids=["3163"])
        self.assertNotIn("月石再生器", taric_plan.core_items)

        sona_plan = self.recommender.resolve_playstyle("37", selected_augment_ids=["3163"])
        self.assertEqual(sona_plan.core_items[0], "月石再生器")
        self.assertIn("花晓之剑", sona_plan.core_items)

        # 2) 伤不过三(3016)：远程 AD 推荐海妖杀手 + 鬼索的狂暴之刃
        jinx_plan = self.recommender.resolve_playstyle("222", selected_augment_ids=["3016"])
        self.assertEqual(jinx_plan.core_items[0], "海妖杀手")
        self.assertIn("鬼索的狂暴之刃", jinx_plan.core_items)

        # 3) 大腕(3018)：男枪推荐育恩塔尔荒野箭 + 无尽之刃
        graves_plan = self.recommender.resolve_playstyle("104", selected_augment_ids=["3018"])
        self.assertEqual(graves_plan.core_items[0], "育恩塔尔荒野箭")
        self.assertIn("无尽之刃", graves_plan.core_items)

        # 4) 小蜜蜂！！！(3086)：提莫双烧流（大面具+火炬+残疫）
        teemo_plan = self.recommender.resolve_playstyle("17", selected_augment_ids=["3086"])
        self.assertEqual(teemo_plan.core_items[0], "兰德里的折磨")
        self.assertIn("黯炎火炬", teemo_plan.core_items)
        self.assertIn("残疫", teemo_plan.core_items)

    def test_switching_playstyle_merges_selected_items_into_active_build(self) -> None:
        """切换流派后，MergedBuildView.active_items 应完整包含所选流派的全部推荐装备（含共用+流派专属）。"""
        styles = self.recommender.get_hero_playstyles("21")  # 厄运小姐：AD暴击/穿甲 vs AP消耗流
        self.assertGreaterEqual(len(styles), 2)
        default_view = self.recommender.build_merged_view("21")
        alt_style = next(s for s in styles if s["id"] != default_view.style_lines[0].style_id)
        switched_view = self.recommender.build_merged_view("21", manual_style_id=alt_style["id"])

        self.assertEqual(switched_view.active_style_name, alt_style["name"])
        self.assertEqual(switched_view.primary_skill_order, alt_style["skill_order"])
        self.assertGreaterEqual(len(switched_view.active_items), 3)
        active_line = next(sl for sl in switched_view.style_lines if sl.is_active)
        for it in active_line.diff_items:
            self.assertIn(it, switched_view.active_items)

    def test_v1624_patch_updates_combos_bug_guards_and_meta_builds(self) -> None:
        """验证 16.24 五大视频提炼要点：单曲红人槽位急速联动、新Bug避坑、放倒倒倒打脆皮、法转物EZ与重棍猴。"""
        self.assertEqual(self.store.meta.patch, "16.24")

        # 1) 单曲红人(3060) + 面包和黄油(1103) 在 16.24 触发 +2.1 质变联动；杰斯(126) 命中专属推荐
        ev_jayce = self.recommender.evaluate_offer(
            hero_ref="杰斯",
            offered_augments=["3060"],
            selected_augments=["1103"],
        )
        self.assertGreaterEqual(ev_jayce.cards[0].synergy_bonus_pp, 2.0)
        self.assertTrue(any("16.24" in r for r in ev_jayce.cards[0].reasons))

        # 2) 16.24 新增恶性交互避坑：莫甘娜+回响施放(2062)、卢锡安+奥术公理(3118)、亚索+黄铜爆音(3071)、电涌力场(2134)
        ev_morg = self.recommender.evaluate_offer("莫甘娜", ["2062"])
        self.assertTrue(any("复制体" in r for r in ev_morg.cards[0].reasons))

        ev_luc = self.recommender.evaluate_offer("卢锡安", ["3118"])
        self.assertTrue(any("不返还" in r for r in ev_luc.cards[0].reasons))

        ev_yasuo_brass = self.recommender.evaluate_offer("亚索", ["3071"])
        self.assertTrue(any("亚索" in r for r in ev_yasuo_brass.cards[0].reasons))

        ev_surge = self.recommender.evaluate_offer("瑞兹", ["2134"])
        self.assertTrue(any("电涌力场" in r for r in ev_surge.cards[0].reasons))

        # 3) 将他们放倒倒倒(3116) 16.24 面对脆皮阵容获得正向斩杀加分，不再误扣远程分
        squishy_enemy = EnemyComposition(physical_count=3, magic_count=2, tank_count=0)
        ev_kd = self.recommender.evaluate_offer("赫卡里姆", ["3116"], enemy_comp=squishy_enemy)
        self.assertEqual(ev_kd.cards[0].counter_bonus_pp, 0.6)

        # 4) 16.24 套路出装：法转物(1206) EZ、神射法师(1129) 沃利贝尔、夺萃重棍孙悟空(62)、升级焚天(2143)止损
        ez_plan = self.recommender.resolve_playstyle("81", selected_augment_ids=["1206"])
        self.assertEqual(ez_plan.core_items[:3], ["魔宗", "黄昏与黎明", "影焰"])
        self.assertIn("虚空之杖", ez_plan.core_items)

        voli_plan = self.recommender.resolve_playstyle("106", selected_augment_ids=["1129"])
        self.assertEqual(voli_plan.core_items[:2], ["斯塔缇克电刃", "黄昏与黎明"])
        self.assertIn("纳什之牙", voli_plan.core_items)
        self.assertIn("界弓", voli_plan.core_items)

        wukong_plan = self.recommender.resolve_playstyle("62")
        self.assertEqual(wukong_plan.core_items[0], "夺萃之镰")

        # 脆皮刺客误选升级焚天(2143) 不强拆首件核心去买焚天
        zed_plan = self.recommender.resolve_playstyle("238", selected_augment_ids=["2143"])
        self.assertNotIn("焚天", zed_plan.core_items)

        # 塞拉斯暴击/AP自动补齐不再混入纯肉狂徒铠甲
        for st in self.recommender.get_hero_playstyles("517"):
            self.assertNotIn("狂徒铠甲", st["core_items"])

    def test_dual_stat_anvil_shards_detection_and_scoring(self) -> None:
        """修复双属性锻体碎片（力量碎片=攻击+法强、迅捷碎片=攻速+急速、坚不可摧碎片=双抗）识别冲突与单行漏算。"""
        # 1) 标题直认：「力量碎片」「坚不可摧碎片」「迅捷碎片」不能被误判为海克斯「力量(3171)」「坚不可破(3265)」
        st = self.detector.classify_texts(["力量碎片", "坚不可摧碎片", "攻击力碎片"])
        self.assertEqual(st.mode, "anvil_offer")
        self.assertEqual(st.shard_ids, ["ad_ap", "armor_mr", "ad"])

        # 2) 法师（拉克丝 ap_burst）遇到「力量碎片(攻击+法强)」vs 单「法术强度碎片」vs「攻击力碎片」：
        #    力量碎片两行属性同时计入权重，绝不再因只扫到第一行攻击力而掉到 18 分！
        ap_scores = self.anvil.score_offer(["力量碎片", "法术强度碎片", "攻击力碎片"], archetype="ap_burst")
        self.assertEqual(ap_scores[0].shard_id, "ad_ap")
        self.assertGreater(ap_scores[0].score, ap_scores[1].score)
        self.assertEqual(ap_scores[0].verdict, "留（首选）")
        self.assertTrue(any("双属性" in t for t in ap_scores[0].conversion_tags))

        # 3) 物理射手（ad_crit）遇到两行数值文本 "+18 攻击力\n+30 法术强度"，也能完整合并识别为 ad_ap 并反超单攻击力
        ad_scores = self.anvil.score_offer(["+18 攻击力 +30 法术强度", "攻击力碎片", "护甲碎片"], archetype="ad_crit")
        self.assertEqual(ad_scores[0].shard_id, "ad_ap")
        self.assertGreater(ad_scores[0].score, ad_scores[1].score)
        self.assertEqual(ad_scores[0].verdict, "留（首选）")

        # 4) 转化海克斯双吃（拉克丝带物理转魔法 1205）：力量碎片同时吃直接法强 + 攻击转法强，得分大幅飙升
        conv_scores = self.anvil.score_offer(
            ["力量碎片", "攻击力碎片", "法术强度碎片"],
            archetype="ap_burst",
            selected_augments=["1205"],
        )
        self.assertEqual(conv_scores[0].shard_id, "ad_ap")
        self.assertGreater(conv_scores[0].score, conv_scores[1].score)

        # 5) 100% 暴击英雄拿「暴击伤害碎片」不会误触发「暴击几率已满溢出」惩罚
        crit_dmg_scores = self.anvil.score_offer(
            ["暴击伤害碎片", "暴击碎片", "护甲碎片"],
            archetype="ad_crit",
            player_stats=PlayerStats(crit_chance=1.0),
        )
        self.assertEqual(crit_dmg_scores[0].shard_id, "crit_dmg")
        self.assertEqual(crit_dmg_scores[0].verdict, "留（首选）")
        self.assertIsNone(crit_dmg_scores[0].overflow_warning)
        self.assertEqual(crit_dmg_scores[1].verdict, "不选")

        # 6) 模拟标题区只扫到第一行 "+15 攻击力"、正文第二行才有 "+25 法术强度" 的双行卡片精修恢复
        prelim = self.detector.classify_texts(["+15 攻击力", "护甲碎片", "魔抗碎片"])
        self.assertEqual(prelim.shard_ids[0], "ad")  # 仅看单行时被当成普通攻击力
        orig_grab = self.detector.capturer.grab_rect
        orig_ocr_band = self.detector._ocr_boxes_in_band
        try:
            self.detector.capturer.grab_rect = lambda _r: None
            call_idx = {"n": 0}

            def _fake_ocr_band(_img, _band, _boxes):
                call_idx["n"] += 1
                if call_idx["n"] == 1:
                    return ["+15 攻击力", "+20 护甲", "+20 魔抗"]
                return ["+25 法术强度", "", ""]

            self.detector._ocr_boxes_in_band = _fake_ocr_band
            from haidou.vision.window import Rect
            dummy_rect = Rect(0, 0, 100, 30)
            self.detector._refine_anvil_multilines(
                prelim, [dummy_rect] * 3, [dummy_rect] * 3, dummy_rect, ()
            )
            self.assertEqual(prelim.shard_ids[0], "ad_ap")
        finally:
            self.detector.capturer.grab_rect = orig_grab
            self.detector._ocr_boxes_in_band = orig_ocr_band


if __name__ == "__main__":
    unittest.main()
