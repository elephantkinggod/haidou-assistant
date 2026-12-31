"""第 1~3 轮优化与极端边界条件回归压测套件。"""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from haidou.adapters.live_client import parse_all_game_data
from haidou.config import Settings
from haidou.data_store import DataStore
from haidou.engine.anvil import AnvilScorer, EnemyComposition, PlayerStats
from haidou.engine.recommender import AugmentRecommender
from haidou.single_instance import SingleInstanceLock
from haidou.ui.worker import BackgroundScanWorker
from haidou.vision.capture import looks_like_dark_card_strip, mask_overlay_regions
from haidou.vision.detector import (
    CLIENT_TEAM_NAME_BOXES,
    DEFAULT_TITLE_BOXES_16_9,
    scale_client_boxes_to_rect,
    scale_rel_boxes_to_window,
)
from haidou.vision.matcher import NameMatcher
from haidou.vision.window import Rect


class _FakeArray:
    """无需依赖 numpy 也能验证零拷贝自遮罩和暗底门控边界逻辑。"""

    def __init__(self, shape, fill_val: int):
        self.shape = shape
        self.size = shape[0] * shape[1] * shape[2]
        self._val = fill_val
        self.copied = False

    def copy(self):
        c = _FakeArray(self.shape, self._val)
        c.copied = True
        return c

    def __setitem__(self, key, value):
        self._val = value


class TestPerfAndEdgeCases(unittest.TestCase):
    def test_settings_corrupt_recovery_and_atomic_save(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "settings.json"
            # 损坏 JSON 不应崩溃，自动恢复默认配置
            cfg_path.write_text("{corrupt json!!!", encoding="utf-8")
            recovered = Settings.load(cfg_path)
            self.assertTrue(recovered.enable_live_client_api)
            self.assertEqual(recovered.scan_interval_ms, 350)

            # 越界值自动钳位并原子写盘
            recovered.idle_in_game_ms = 99999
            recovered.scan_interval_ms = 5
            recovered.save(cfg_path)
            loaded = Settings.load(cfg_path)
            self.assertEqual(loaded.idle_in_game_ms, 3000)
            self.assertEqual(loaded.scan_interval_ms, 200)
            self.assertFalse(cfg_path.with_suffix(".json.tmp").exists())

    def test_single_instance_lock_prevents_duplicate_process(self) -> None:
        lock_name = f"HaidouTestLock_{time.time_ns()}"
        l1 = SingleInstanceLock(lock_name)
        l2 = SingleInstanceLock(lock_name)
        try:
            self.assertTrue(l1.acquire())
            self.assertFalse(l2.acquire())
        finally:
            l1.release()
            l2.release()
        # 释放后可再次获取
        l3 = SingleInstanceLock(lock_name)
        try:
            self.assertTrue(l3.acquire())
        finally:
            l3.release()

    def test_background_worker_fast_clean_shutdown(self) -> None:
        store = DataStore()
        settings = Settings(idle_interval_ms=1000)
        ticks = []
        worker = BackgroundScanWorker(
            store=store,
            settings=settings,
            on_result=ticks.append,
            get_overlay_rects=lambda: [],
            is_paused=lambda: False,
            warmup=False,
        )
        worker.start()
        time.sleep(0.08)
        t0 = time.perf_counter()
        worker.stop(timeout=1.0)
        elapsed = time.perf_counter() - t0
        self.assertLess(elapsed, 0.3, "后台线程退出过慢，可能存在阻塞泄漏")
        self.assertGreaterEqual(len(ticks), 1)
        self.assertFalse(ticks[0].game_running)

        # 验证客户端选人左侧 5 行坐标换算严格落在客户区内
        cs_boxes = scale_client_boxes_to_rect(Rect(100, 50, 1280, 720), CLIENT_TEAM_NAME_BOXES)
        self.assertEqual(len(cs_boxes), 5)
        for b in cs_boxes:
            self.assertGreaterEqual(b.left, 100)
            self.assertLessEqual(b.right, 1380)
            self.assertGreaterEqual(b.top, 50)
            self.assertLessEqual(b.bottom, 770)

    def test_dpi_scaling_and_extreme_aspect_ratios(self) -> None:
        # 150% Windows 高分屏物理 <-> 逻辑像素往返精度
        phys = Rect(300, 150, 1920, 1080)
        logical = phys.to_logical(1.5)
        self.assertEqual((logical.left, logical.top, logical.width, logical.height), (200, 100, 1280, 720))
        back = logical.to_physical(1.5)
        self.assertEqual(back, phys)

        # 4:3 窄窗口 + 左侧副屏负坐标：所有裁剪框必须严格落在窗口边界内
        for win in (
            Rect(0, 0, 1024, 768),
            Rect(-1920, 0, 1920, 1080),
            Rect(0, 0, 3440, 1440),
            Rect(0, 0, 3840, 2160),
        ):
            boxes = scale_rel_boxes_to_window(win, DEFAULT_TITLE_BOXES_16_9)
            self.assertEqual(len(boxes), 3)
            for b in boxes:
                self.assertGreaterEqual(b.left, win.left)
                self.assertGreaterEqual(b.top, win.top)
                self.assertLessEqual(b.right, win.right)
                self.assertLessEqual(b.bottom, win.bottom)

    def test_zero_copy_mask_when_no_overlap(self) -> None:
        img = _FakeArray((60, 800, 3), 128)
        # 悬浮窗在左上角 (0, 0, 300, 300)，标题窄带在 (500, 420) 无交集 -> 零拷贝原样返回
        res = mask_overlay_regions(img, (500, 420), [Rect(0, 0, 300, 300)])
        self.assertIs(res, img)
        self.assertFalse(res.copied)

        # 有交集时才拷贝并涂黑
        res2 = mask_overlay_regions(img, (500, 420), [Rect(520, 430, 100, 40)])
        self.assertIsNot(res2, img)
        self.assertTrue(res2.copied)

    def test_lazy_loading_and_reload_version(self) -> None:
        t0 = time.perf_counter()
        store = DataStore()
        load_ms = (time.perf_counter() - t0) * 1000.0
        self.assertLess(load_ms, 250.0, f"DataStore 冷启动偏慢: {load_ms:.1f}ms")
        # 证明大型辅助装备表在启动时未加载进内存
        self.assertIsNone(store._hero_items_cache)
        self.assertIsNone(store._hero_spells_cache)
        self.assertIsNone(store._item_metadata_cache)
        self.assertEqual(store.reload_version, 1)

        # 触发一次 fallback 装备查询后按需加载并缓存
        items = store.fallback_core_items("1")
        self.assertGreater(len(items), 0)
        self.assertIsNotNone(store._hero_items_cache)

        store.reload()
        self.assertEqual(store.reload_version, 2)

    def test_empty_duplicate_and_percent_edge_cases(self) -> None:
        store = DataStore()
        rec = AugmentRecommender(store)
        anvil = AnvilScorer(store)

        # 空列表/空字符串/重复卡不崩溃
        ev = rec.evaluate_offer(None, ["", "不存在的海克斯", "双刀流"], selected_augments=["双刀流"])
        self.assertEqual(len(ev.cards), 3)

        # 暴击率传 100（百分比形式）也能正确识别溢出，敌方人数越界自动钳位
        res = anvil.score_offer(
            offered_shards=["暴击几率碎片", "护甲碎片"],
            archetype="ad_crit",
            enemy_comp=EnemyComposition(physical_count=99, magic_count=-3, tank_count=10),
            player_stats=PlayerStats(crit_chance=100.0),
        )
        self.assertEqual(res[0].score, 10.0)
        self.assertEqual(res[0].verdict, "不选")

        # Live Client Data 字段含 None 时不抛出 TypeError
        snap = parse_all_game_data(
            {
                "activePlayer": {
                    "riotIdGameName": "P1",
                    "level": None,
                    "championStats": {"critChance": None, "attackSpeed": None, "armor": None},
                },
                "allPlayers": [{"riotIdGameName": "P1", "team": "ORDER", "championName": "亚索"}],
            }
        )
        self.assertIsNotNone(snap)
        self.assertEqual(snap.player_stats.crit_chance, 0.0)

    def test_throughput_performance_sla(self) -> None:
        """压力回归测试：确保高频调用下推荐/锻体/匹配耗时全部远低于 1ms/次。"""
        store = DataStore()
        rec = AugmentRecommender(store)
        anvil = AnvilScorer(store)
        matcher = NameMatcher(store)

        t0 = time.perf_counter()
        for _ in range(1000):
            rec.evaluate_offer("亚索", ["双刀流", "战争交响乐", "踢踏舞"], ["秘术冲拳"], [None, "瑟提", None])
        rec_ms = (time.perf_counter() - t0) * 1000.0

        t0 = time.perf_counter()
        for _ in range(1000):
            anvil.score_offer(["攻击力碎片", "法术强度碎片", "护甲碎片"], "ap_burst", ["物理转魔法"])
        anvil_ms = (time.perf_counter() - t0) * 1000.0

        t0 = time.perf_counter()
        for _ in range(2000):
            matcher.match_augment("密术冲拳")
            matcher.match_shard("攻击力碎片+25")
        match_ms = (time.perf_counter() - t0) * 1000.0

        self.assertLess(rec_ms, 250.0, f"1000x recommend too slow: {rec_ms:.1f}ms")
        self.assertLess(anvil_ms, 100.0, f"1000x anvil too slow: {anvil_ms:.1f}ms")
        self.assertLess(match_ms, 50.0, f"4000x match too slow: {match_ms:.1f}ms")

        # 验证 MergedBuildView 缓存命中与模糊回退剪枝吞吐
        t0 = time.perf_counter()
        for _ in range(2000):
            rec.build_merged_view("157", selected_augment_ids=["1058"])
        merged_ms = (time.perf_counter() - t0) * 1000.0
        self.assertLess(merged_ms, 40.0, f"2000x cached build_merged_view too slow: {merged_ms:.1f}ms")


if __name__ == "__main__":
    unittest.main()
