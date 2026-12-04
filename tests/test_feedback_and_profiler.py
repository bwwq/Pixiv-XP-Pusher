import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

import database as db
from pixiv_client import Illust
from profiler import XPProfiler, process_feedback_in_db


def _make_illust(iid: int, tags: list[str], user_id: int = 100, days_ago: int = 0) -> Illust:
    return Illust(
        id=iid,
        title=f"Illust {iid}",
        user_id=user_id,
        user_name=f"Artist {user_id}",
        tags=tags,
        bookmark_count=500,
        view_count=5000,
        page_count=1,
        image_urls=[],
        is_r18=False,
        ai_type=0,
        create_date=datetime.now() - timedelta(days=days_ago),
    )


class FakeBookmarkClient:
    def __init__(self, pages: list[list[Illust]], eof: bool = True):
        self._pages = pages
        self._eof = eof
        self._logged_in = False
        self.last_bookmarks_reached_eof = False

    async def get_bookmarks(
        self,
        user_id: int,
        limit: int = 500,
        private: bool = False,
        stop_ids=None,
        skip_ids=None,
        on_batch=None,
        start_url=None,
    ):
        self.last_bookmarks_reached_eof = False
        collected = []
        for idx, page in enumerate(self._pages):
            batch = []
            for ill in page:
                if stop_ids and ill.id in stop_ids:
                    if on_batch:
                        await on_batch(batch, None)
                    collected.extend(batch)
                    return collected
                if len(collected) + len(batch) >= limit:
                    if on_batch:
                        await on_batch(batch, None)
                    collected.extend(batch)
                    return collected
                batch.append(ill)
            next_url = f"https://pixiv.fake/next?page={idx + 2}" if idx + 1 < len(self._pages) or not self._eof else None
            if on_batch:
                await on_batch(batch, next_url)
            collected.extend(batch)
        self.last_bookmarks_reached_eof = self._eof
        return collected


class FeedbackAndProfilerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.orig_db_path = db.DB_PATH
        db.DB_PATH = Path(self.tmpdir.name) / "test_profiler.db"
        await db.init_db()

    async def asyncTearDown(self):
        db.DB_PATH = self.orig_db_path
        self.tmpdir.cleanup()

    async def test_feedback_persists_across_build_profile_and_is_idempotent(self):
        bm = _make_illust(1, ["white_hair", "cat_ears"], user_id=77)
        client = FakeBookmarkClient([[bm]], eof=True)
        profiler = XPProfiler(client=client)

        base_profile = await profiler.build_profile(user_id=1, scan_limit=50)
        base_w = base_profile["white_hair"]

        await db.mark_pushed(999, "related")
        await db.update_strategy_stats("related", is_success=False)

        liked_illust = _make_illust(999, ["白髪", "bunny_suit"], user_id=88)
        # 传 "1" 应规范化为 "like" 且不倒扣画师分
        res1 = await profiler.apply_feedback(liked_illust, "1", {"like_boost": 0.6}, update_mab=True)
        self.assertTrue(res1["applied"])
        self.assertEqual(res1["action"], "like")
        self.assertEqual(await db.get_artist_score(88), 1.0)
        self.assertEqual(await db.get_strategy_stats("related"), (1, 1))

        # 重复点赞严格幂等
        res2 = await profiler.apply_feedback(liked_illust, "like", {"like_boost": 0.6}, update_mab=True)
        self.assertFalse(res2["applied"])
        self.assertEqual(await db.get_artist_score(88), 1.0)
        self.assertEqual(await db.get_strategy_stats("related"), (1, 1))

        # 重建画像后反馈增量仍然保留，且与实时写入严格一致（无锯齿跳变）
        from profiler import compress_feedback_delta
        expected_delta = compress_feedback_delta(0.6)
        realtime_profile = await db.get_xp_profile()
        rebuilt = await profiler.build_profile(user_id=1, scan_limit=50)
        self.assertAlmostEqual(realtime_profile["white_hair"], base_w + expected_delta, places=5)
        self.assertAlmostEqual(rebuilt["white_hair"], base_w + expected_delta, places=5)
        self.assertAlmostEqual(rebuilt["bunny_suit"], expected_delta, places=5)

        # 改主意 like -> dislike：画师分应补差值 -2.0（1.0 -> -1.0）
        res3 = await profiler.apply_feedback(liked_illust, "dislike", {"dislike_penalty": 0.3}, update_mab=True)
        self.assertTrue(res3["applied"])
        self.assertEqual(await db.get_artist_score(88), -1.0)

    async def test_block_prevents_resurrection_and_unblock_clears_memory_stopwords(self):
        bm = _make_illust(1, ["white_hair", "glasses"], user_id=10)
        client = FakeBookmarkClient([[bm]], eof=True)
        profiler = XPProfiler(client=client)

        await profiler.apply_feedback(_make_illust(2, ["glasses"]), "like", {"like_boost": 1.0})
        await db.block_tag("glasses")
        await db.sync_blocked_tags_to_xp()

        profile = await profiler.build_profile(user_id=1, scan_limit=50)
        self.assertNotIn("glasses", profile)
        self.assertIn("glasses", profiler.stop_words)

        await db.unblock_tag("glasses")
        await profiler.load_blacklist()
        self.assertNotIn("glasses", profiler.stop_words)

    async def test_no_personal_idf_kill_for_core_xp_and_old_bookmark_floor(self):
        # 10 张收藏中 9 张都含 white_hair (90% > 50%)，且是 5 年前的老图
        bookmarks = [
            _make_illust(i, ["white_hair", f"rare_{i}"], days_ago=1800)
            for i in range(1, 10)
        ]
        bookmarks.append(_make_illust(10, ["black_hair"], days_ago=0))

        client = FakeBookmarkClient([bookmarks], eof=True)
        profiler = XPProfiler(client=client, saturation_threshold=0.5)
        profile = await profiler.build_profile(user_id=1, scan_limit=50)

        # 本命 XP (90% 占比) 绝对不能被杀成 0，且依然显著高于只出现 1 次的标签
        self.assertIn("white_hair", profile)
        self.assertGreater(profile["white_hair"], profile["rare_1"])
        self.assertGreater(profile["white_hair"], profile["black_hair"])

    async def test_bookmark_order_monotonic_on_multi_page_head_and_tail_resume(self):
        # 首次同步（两页但未到 EOF）
        initial_client = FakeBookmarkClient(
            pages=[
                [_make_illust(100, ["tag_a"]), _make_illust(99, ["tag_a"])],
                [_make_illust(98, ["tag_a"]), _make_illust(97, ["tag_a"])],
            ],
            eof=False,
        )
        profiler = XPProfiler(client=initial_client)
        await profiler.build_profile(user_id=1, scan_limit=50)

        # 未到达 EOF 不应标记完成
        self.assertNotEqual(await db.get_state("sync_completed_1_public"), "true")

        # 二次增量（头部新增两页 104,103 / 102,101，新->老）
        await db.set_state("sync_completed_1_public", "true")
        update_client = FakeBookmarkClient(
            pages=[
                [_make_illust(104, ["tag_a"]), _make_illust(103, ["tag_a"])],
                [_make_illust(102, ["tag_a"]), _make_illust(101, ["tag_a"]), _make_illust(100, ["tag_a"])],
            ],
            eof=False,
        )
        profiler.client = update_client
        await profiler.build_profile(user_id=1, scan_limit=50)

        rows = await db.get_xp_bookmarks(1)
        ordered_ids = [r["illust_id"] for r in rows]
        self.assertEqual(ordered_ids, [104, 103, 102, 101, 100, 99, 98, 97])

    async def test_pmi_uses_ai_merged_tags_and_filters_singletons(self):
        bookmarks = [
            _make_illust(1, ["原神_raw", "白髪_raw", "suzuran", "suzuran_(arknights)"]),
            _make_illust(2, ["genshin_raw", "white_hair", "suzuran", "suzuran_(arknights)"]),
            _make_illust(3, ["genshin_raw", "white_hair", "arknights", "suzuran_(arknights)"]),
            _make_illust(4, ["rare_a", "rare_b", "arknights", "suzuran_(arknights)"]),
        ]
        client = FakeBookmarkClient([bookmarks], eof=True)
        profiler = XPProfiler(client=client)
        # 模拟 AI 同义词清洗
        profiler.ai_processor.enabled = True

        async def fake_process(tags):
            syn = {"原神_raw": "genshin_impact", "genshin_raw": "genshin_impact", "白髪_raw": "white_hair"}
            valid = list({syn.get(t, t) for t in tags})
            return valid, syn

        profiler.ai_processor.process_tags = fake_process
        await profiler.build_profile(user_id=1, scan_limit=50)

        pairs = await db.get_top_tag_pairs(limit=20)
        pair_keys = {(p[0], p[1]) for p in pairs}
        self.assertIn(("genshin_impact", "white_hair"), pair_keys)
        self.assertNotIn(("rare_a", "rare_b"), pair_keys)
        # 冗余的包含/同义/骨架组合不应进入 PMI 组合表
        self.assertNotIn(("suzuran", "suzuran_(arknights)"), pair_keys)
        self.assertNotIn(("arknights", "suzuran_(arknights)"), pair_keys)
        self.assertTrue(profiler._is_redundant_tag_pair("loli", "ロリ"))
        self.assertTrue(profiler._is_redundant_tag_pair("kal'tsit_(arknights)", "kaltsit"))
        self.assertTrue(profiler._is_redundant_tag_pair("golden_glow", "goldenglow"))
        self.assertFalse(profiler._is_redundant_tag_pair("maid", "ai"))

    async def test_real_tag_mapping_stats_and_conditional_pmi_filter(self):
        # 25 个收藏：1 个拼写错误 arkinghts，6 个高频 アークナイツ；
        # 强蕴含对 (megumin -> konosuba, P=1.0) 应被条件概率过滤，互补对 (barefoot, loli, max_cond=0.5) 应保留
        bookmarks = []
        bookmarks.append(_make_illust(1, ["arkinghts", "megumin", "konosuba"]))
        for i in range(2, 7):
            bookmarks.append(_make_illust(i, ["アークナイツ", "megumin", "konosuba"]))
        for i in range(7, 13):
            bookmarks.append(_make_illust(i, ["裸足", "ロリ"]))
        for i in range(13, 19):
            bookmarks.append(_make_illust(i, ["裸足", "swimsuit"]))
        for i in range(19, 26):
            bookmarks.append(_make_illust(i, ["ロリ", "maid"]))
        for i in range(26, 41):
            bookmarks.append(_make_illust(i, [f"other_{i}", "glasses"]))

        client = FakeBookmarkClient([bookmarks], eof=True)
        profiler = XPProfiler(client=client)
        profiler.ai_processor.enabled = True

        async def fake_process(tags):
            syn = {"arkinghts": "arknights"}
            valid = list({syn.get(t, t) for t in tags})
            return valid, syn

        profiler.ai_processor.process_tags = fake_process
        await profiler.build_profile(user_id=1, scan_limit=100)

        # 高频真实原词 アークナイツ 必须击败单次拼写错误 arkinghts
        self.assertEqual(await db.get_best_search_tag("arknights"), "アークナイツ")

        pairs = await db.get_top_tag_pairs(limit=20)
        pair_keys = {(p[0], p[1]) for p in pairs}
        self.assertIn(("barefoot", "loli"), pair_keys)
        self.assertNotIn(("konosuba", "megumin"), pair_keys)

    async def test_frequency_aware_dislike_tolerance_and_like_recovery(self):
        from profiler import compute_tag_dislike_tolerance, process_feedback_in_db

        # 1. 公式单调性：小众标签容忍度严 (3, 1.0)，高频大类容忍度高且负向归因大幅衰减
        niche_thr, niche_scale = compute_tag_dislike_tolerance(
            base_threshold=3, bookmark_count=0, push_count=1, like_count=0, weight_ratio=0.0
        )
        broad_thr, broad_scale = compute_tag_dislike_tolerance(
            base_threshold=3, bookmark_count=489, push_count=29, like_count=1, weight_ratio=0.33
        )
        self.assertEqual(niche_thr, 3)
        self.assertAlmostEqual(niche_scale, 1.0, places=5)
        self.assertGreaterEqual(broad_thr, 15)
        self.assertLess(broad_scale, 0.25)

        # 2. 写入 50 条 genshin_impact 历史收藏，验证连踩 3 次 ["genshin_impact", "niche_fetish"] 时：
        #    - 仅推荐屏蔽具体雷点 niche_fetish，绝不误推高频大类 genshin_impact；
        #    - genshin_impact 写入 negative_profile 的权重远小于 niche_fetish。
        bms = [_make_illust(5000 + i, ["原神", f"char_{i}"], user_id=100 + i) for i in range(50)]
        await db.save_xp_bookmarks(1, bms)
        await db.update_ai_cache({"原神": "genshin_impact"})
        await db.update_xp_profile({"genshin_impact": 6.0, "arknights": 12.0})

        last_res = None
        for idx in range(3):
            last_res = await process_feedback_in_db(
                illust_id=9000 + idx,
                action="dislike",
                tags=["原神", "niche_fetish"],
                user_id=700 + idx,
                config={"dislike_penalty": 0.3, "dislike_threshold": 3},
            )

        self.assertEqual(last_res["suggested_block_tag"], "niche_fetish")
        self.assertEqual(last_res["suggested_block_count"], 3)
        self.assertEqual(last_res["suggested_block_threshold"], 3)

        neg = await db.get_negative_profile()
        self.assertIn("niche_fetish", neg)
        self.assertIn("genshin_impact", neg)
        self.assertLess(neg["genshin_impact"], neg["niche_fetish"] * 0.4)

        # 3. 点赞任意一张 genshin_impact 作品后，负向画像自动回血且 dislike_count 递减
        neg_before = neg["genshin_impact"]
        await process_feedback_in_db(
            illust_id=9100,
            action="like",
            tags=["原神"],
            user_id=800,
            config={"like_boost": 0.5, "dislike_penalty": 0.3},
        )
        neg_after = (await db.get_negative_profile()).get("genshin_impact", 0.0)
        self.assertLess(neg_after, neg_before)
        async with db.connect_db() as conn:
            cur = await conn.execute(
                "SELECT dislike_count FROM tag_blacklist WHERE tag = ?", ("genshin_impact",)
            )
            row = await cur.fetchone()
            self.assertEqual(row[0], 2)

    async def test_feedback_saturation_prevents_explosion_and_sawtooth(self):
        from profiler import compress_feedback_delta

        bms = [_make_illust(7000 + i, ["arknights_endfield"], user_id=200 + i) for i in range(10)]
        client = FakeBookmarkClient([bms], eof=True)
        profiler = XPProfiler(client=client)
        base_profile = await profiler.build_profile(user_id=1, scan_limit=50)
        base_w = base_profile["arknights_endfield"]

        # 连续 25 次点赞 (+0.5 * 25 = +12.5 原始增量)
        for i in range(25):
            await profiler.apply_feedback(
                _make_illust(8000 + i, ["arknights_endfield"], user_id=300 + i),
                "like",
                {"like_boost": 0.5},
            )

        realtime_w = (await db.get_xp_profile())["arknights_endfield"]
        rebuilt_w = (await profiler.build_profile(user_id=1, scan_limit=50))["arknights_endfield"]
        expected = base_w + compress_feedback_delta(12.5)

        # 必须平滑饱和在 base_w + 2.5 以内（绝不爆炸到 base_w + 12.5），且实时值 == 重建值无锯齿
        self.assertLessEqual(realtime_w, base_w + 2.501)
        self.assertAlmostEqual(realtime_w, expected, places=5)
        self.assertAlmostEqual(rebuilt_w, realtime_w, places=5)


if __name__ == "__main__":
    unittest.main()
