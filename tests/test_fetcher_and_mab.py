import random
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock

import database as db
from fetcher import ContentFetcher
from pixiv_client import Illust, PixivClient


def _make_illust(iid: int, user_id: int = 1, tags: list[str] = None, bm: int = 100) -> Illust:
    return Illust(
        id=iid,
        title=f"Illust {iid}",
        user_id=user_id,
        user_name=f"Artist {user_id}",
        tags=tags or ["white_hair"],
        bookmark_count=bm,
        view_count=1000,
        page_count=1,
        image_urls=[],
        is_r18=False,
        ai_type=0,
        create_date=datetime.now(),
    )


class FetcherAndMabTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.orig_db_path = db.DB_PATH
        db.DB_PATH = Path(self.tmpdir.name) / "test_fetcher.db"
        await db.init_db()

    async def asyncTearDown(self):
        db.DB_PATH = self.orig_db_path
        self.tmpdir.cleanup()

    async def test_mab_stats_exact_conversion_and_dirty_data_safety(self):
        # 推送 1 次 + 点赞 1 次 -> 1/1 (100%)，而不是 1/2 (50%)
        await db.update_strategy_stats("xp_search", is_success=False)
        await db.update_strategy_stats("xp_search", is_success=True)
        self.assertEqual(await db.get_strategy_stats("xp_search"), (1, 1))

        # 再次调用 is_success=True 不会让 success 超过 total
        await db.update_strategy_stats("xp_search", is_success=True)
        self.assertEqual(await db.get_strategy_stats("xp_search"), (1, 1))

        # 模拟历史脏数据 s > total，select_strategies 不应因 Beta 参数 <= 0 崩溃
        async with db.connect_db() as conn:
            await conn.execute(
                "INSERT OR REPLACE INTO strategy_stats (strategy, success_count, total_count) VALUES ('related', 10, 5)"
            )
            await conn.commit()

        fetcher = ContentFetcher(client=AsyncMock(), ranking_config={"enabled": True})
        quotas = await fetcher.select_strategies(total_limit=100)
        self.assertEqual(sum(quotas.values()), 100)

    async def test_mab_quotas_respect_active_strategies_and_edge_limits(self):
        # 1. 默认 5 策略，即使传 min_quota=0.2 也不会锁死，且高转化率策略拿更多配额
        for _ in range(40):
            await db.update_strategy_stats("xp_search", is_success=False)
            await db.update_strategy_stats("xp_search", is_success=True)
            await db.update_strategy_stats("ranking", is_success=False)

        random.seed(42)
        fetcher = ContentFetcher(
            client=AsyncMock(),
            ranking_config={"enabled": True},
            mab_limits={"min_quota": 0.2, "max_quota": 0.6},
        )
        quotas = await fetcher.select_strategies(total_limit=100)
        self.assertEqual(sum(quotas.values()), 100)
        self.assertGreater(quotas["xp_search"], quotas["ranking"])

        # 2. ranking.enabled=False 时强制排除 ranking，无配额黑洞
        fetcher_no_rank = ContentFetcher(
            client=AsyncMock(),
            ranking_config={"enabled": False},
            strategies=["xp_search", "related", "ranking", "subscription"],
        )
        q_no_rank = await fetcher_no_rank.select_strategies(total_limit=50)
        self.assertNotIn("ranking", q_no_rank)
        self.assertNotIn("engagement_artists", q_no_rank)
        self.assertEqual(sum(q_no_rank.values()), 50)

        # 3. 单策略不丢失 40% 配额
        fetcher_single = ContentFetcher(
            client=AsyncMock(),
            ranking_config={"enabled": False},
            strategies=["xp_search"],
            mab_limits={"min_quota": 0.1, "max_quota": 0.6},
        )
        q_single = await fetcher_single.select_strategies(total_limit=50)
        self.assertEqual(q_single, {"xp_search": 50})

        # 4. --test 模式 total_limit=1 不返回全 0
        q_test = await fetcher.select_strategies(total_limit=1)
        self.assertEqual(sum(q_test.values()), 1)

    async def test_weighted_sample_never_drops_items(self):
        fetcher = ContentFetcher(client=AsyncMock())
        weighted = [("a", 10.0), ("b", 1.0), ("c", 1.0), ("d", 1.0)]
        for _ in range(50):
            picks = fetcher._weighted_sample(weighted, k=3)
            self.assertEqual(len(picks), 3)
            self.assertEqual(len(set(picks)), 3)

        zero_weighted = [("a", 0.0), ("b", 0.0), ("c", 0.0)]
        self.assertEqual(len(fetcher._weighted_sample(zero_weighted, k=2)), 2)

    async def test_subscriptions_prioritize_manual_artists(self):
        sync_client = AsyncMock()
        sync_client.get_user_illusts = AsyncMock(return_value=[_make_illust(10, user_id=777)])
        sync_client.fetch_follow_latest = AsyncMock(
            return_value=[_make_illust(i, user_id=i) for i in range(100, 110)]
        )
        fetcher = ContentFetcher(
            client=AsyncMock(),
            sync_client=sync_client,
            subscribed_artists=[777],
        )
        res = await fetcher.check_subscriptions(limit=3)
        self.assertEqual(len(res), 3)
        self.assertEqual(res[0].id, 10)

    async def test_dynamic_threshold_disables_date_fallback_and_caches_popularity(self):
        client = AsyncMock()
        client.search_illusts = AsyncMock(return_value=[_make_illust(1, bm=20000)])
        fetcher = ContentFetcher(client=client, dynamic_threshold_config={"min": 100, "rate": 0.05})

        t1 = await fetcher._get_dynamic_threshold("white_hair", base=5000)
        self.assertEqual(t1, 1000)
        client.search_illusts.assert_awaited_once()
        _, kwargs = client.search_illusts.call_args
        self.assertFalse(kwargs["allow_date_fallback"])
        self.assertEqual(await db.get_tag_popularity("white_hair", ttl_days=7), 20000)

        # 新实例化 Fetcher 应命中 SQLite 持久化缓存，不再调用 API
        client2 = AsyncMock()
        fetcher2 = ContentFetcher(client=client2, dynamic_threshold_config={"min": 100, "rate": 0.05})
        t2 = await fetcher2._get_dynamic_threshold("white_hair", base=5000)
        self.assertEqual(t2, 1000)
        client2.search_illusts.assert_not_called()

        # popular_desc 无结果时绝不污染持久化缓存
        client3 = AsyncMock()
        client3.search_illusts = AsyncMock(return_value=[])
        fetcher3 = ContentFetcher(client=client3)
        await fetcher3._get_dynamic_threshold("rare_tag", base=5000)
        self.assertIsNone(await db.get_tag_popularity("rare_tag", ttl_days=7))

    async def test_pixiv_client_search_zero_days_and_fallback_and_bookmarks_eof(self):
        client = PixivClient(refresh_token=None, random_delay=(0, 0))
        client._logged_in = True
        client.api = AsyncMock()
        client.api.parse_qs = lambda url: {"offset": 30} if url else None

        # 1. search_illusts: date_range_days=0 不报 UnboundLocalError，且 popular_desc 空时可降级 date_desc
        sample_raw = {
            "id": 501,
            "title": "Demo",
            "user": {"id": 9, "name": "U"},
            "tags": [{"name": "white_hair"}],
            "total_bookmarks": 200,
            "total_view": 1000,
            "page_count": 1,
            "meta_single_page": {"original_image_url": "https://img/501.jpg"},
            "meta_pages": [],
            "illust_ai_type": 0,
            "create_date": "2026-01-01T00:00:00+00:00",
        }
        client.api.search_illust = AsyncMock(
            side_effect=[{"illusts": []}, {"illusts": [sample_raw], "next_url": None}]
        )
        found = await client.search_illusts(["white_hair"], bookmark_threshold=100, date_range_days=0, limit=5)
        self.assertEqual([x.id for x in found], [501])
        first_call_kwargs = client.api.search_illust.call_args_list[0].kwargs
        self.assertNotIn("start_date", first_call_kwargs)
        self.assertEqual(first_call_kwargs["sort"], "popular_desc")
        self.assertEqual(client.api.search_illust.call_args_list[1].kwargs["sort"], "date_desc")

        # 2. get_bookmarks: 触达 limit 时 last_bookmarks_reached_eof=False 且不保存下一页游标
        saved_cursors = []

        async def on_batch(items, next_url):
            saved_cursors.append(next_url)

        client.api.user_bookmarks_illust = AsyncMock(
            return_value={"illusts": [sample_raw, {**sample_raw, "id": 502}], "next_url": "https://next"}
        )
        items = await client.get_bookmarks(user_id=1, limit=1, on_batch=on_batch)
        self.assertEqual(len(items), 1)
        self.assertFalse(client.last_bookmarks_reached_eof)
        self.assertEqual(saved_cursors, [None])

        # API error 时也不应标记 EOF
        client.api.user_bookmarks_illust = AsyncMock(return_value={"error": {"message": "rate limit"}})
        await client.get_bookmarks(user_id=1, limit=10)
        self.assertFalse(client.last_bookmarks_reached_eof)

        # 自然无下一页才标记 EOF
        client.api.user_bookmarks_illust = AsyncMock(return_value={"illusts": [sample_raw], "next_url": None})
        await client.get_bookmarks(user_id=1, limit=10)
        self.assertTrue(client.last_bookmarks_reached_eof)

    async def test_discover_interleaves_dedups_queries_and_related_dedups_pushed(self):
        # 两个不同组合 + 一个展开后重复的组合
        await db.update_xp_tag_pairs([
            ("barefoot", "loli", 10.0),
            ("swimsuit", "white_hair", 10.0),
            ("裸足", "ロリ", 9.0),  # 展开后与 (barefoot, loli) 等价，应被去重
        ])
        await db.mark_pushed(1001, "xp_search")

        class SearchAndRelatedClient:
            def __init__(self):
                self.search_queries = []

            async def search_illusts(self, tags, bookmark_threshold=0, date_range_days=7, limit=50, **kwargs):
                if len(tags) == 1 and kwargs.get("max_pages") == 1:
                    return [_make_illust(9000, bookmark_count=1000)]
                self.search_queries.append(tuple(tags))
                if any("裸足" in t or "barefoot" in t for t in tags):
                    return [
                        _make_illust(1001, user_id=11),  # 已推送，应被过滤
                        _make_illust(1002, user_id=12),
                        _make_illust(1003, user_id=13),
                        _make_illust(1004, user_id=14),
                    ]
                return [
                    _make_illust(2001, user_id=21),
                    _make_illust(2002, user_id=22),
                    _make_illust(2003, user_id=23),
                ]

            async def get_related_illusts(self, illust_id, limit=50):
                # 返回重复 ID + 已推送 ID
                return [
                    _make_illust(1001, user_id=11),
                    _make_illust(3001, user_id=31),
                    _make_illust(3001, user_id=31),
                    _make_illust(3002, user_id=32),
                ]

        client = SearchAndRelatedClient()
        fetcher = ContentFetcher(client=client, user_id=0)
        found = await fetcher.discover([("barefoot", 4.0), ("loli", 4.0), ("swimsuit", 3.0)], limit=4)

        # 等价展开组合只应搜索 2 次，而非 3 次
        self.assertEqual(len(client.search_queries), 2)
        found_ids = [ill.id for ill in found]
        self.assertNotIn(1001, found_ids)
        # 轮询交织应同时包含两组的结果（不能被第一组独占）
        self.assertTrue(any(i in found_ids for i in (1002, 1003, 1004)))
        self.assertTrue(any(i in found_ids for i in (2001, 2002, 2003)))

        # discover_related 应去重 3001 且排除已推送 1001
        await db.record_feedback(9999, "like")
        related = await fetcher.discover_related([("barefoot", 4.0)], limit=5)
        related_ids = [ill.id for ill in related]
        self.assertEqual(sorted(related_ids), [3001, 3002])

        # _build_query 对含括号消歧的标签（如 texas_(arknights)）必须在外层加括号
        self.assertEqual(
            fetcher._build_query("texas_(arknights)", "テキサス(アークナイツ)"),
            "(texas_(arknights) OR テキサス(アークナイツ))",
        )
        self.assertEqual(
            fetcher._build_query("arknights", "アークナイツ_alt"),
            "(アークナイツ OR Arknights OR 明日方舟 OR アークナイツ_alt)",
        )

    async def test_dynamic_threshold_uses_japanese_probe_and_surplus_quota_redistribution(self):
        # 1. 动态阈值探测应使用真实高频日文原词（白タイツ），而非 Danbooru 英文键（white_tights）
        await db.rebuild_tag_mapping_stats({("white_tights", "白タイツ"): 50})
        probed_queries = []

        class ProbeClient:
            async def search_illusts(self, tags, **kwargs):
                probed_queries.append(list(tags))
                if tags == ["白タイツ"]:
                    return [_make_illust(888, bm=10000)]
                return []

        fetcher = ContentFetcher(
            client=ProbeClient(),
            bookmark_threshold={"search": 1000, "subscription": 0},
            dynamic_threshold_config={"min": 100, "rate": 0.05},
        )
        thresh = await fetcher._get_dynamic_threshold("white_tights", base=1000)
        self.assertEqual(probed_queries, [["白タイツ"]])
        self.assertEqual(thresh, 500)
        self.assertEqual(await db.get_tag_popularity("white_tights"), 10000)

        # 2. 稀缺策略（subscription / engagement_artists）未用完的配额应自动回补给弹性策略（xp_search / related）
        recorded_limits = {}

        async def fake_select(total_limit):
            fetcher._last_mab_scores = {"related": 0.6, "xp_search": 0.2}
            return {
                "subscription": 60,
                "engagement_artists": 60,
                "xp_search": 50,
                "related": 30,
            }

        async def fake_subs(limit=None):
            return [_make_illust(i) for i in range(1, 6)]  # 仅返回 5/60，释放 55

        async def fake_engaged(xp_tags, limit=30):
            return []  # 返回 0/60，释放 60 -> 总余量 115

        async def fake_discover(xp_tags, limit=50):
            recorded_limits["xp_search"] = limit
            return [_make_illust(1000 + i) for i in range(limit)]

        async def fake_related(xp_tags, limit=50):
            recorded_limits["related"] = limit
            return [_make_illust(2000 + i) for i in range(limit)]

        fetcher.select_strategies = fake_select
        fetcher.check_subscriptions = fake_subs
        fetcher.discover_from_engaged_artists = fake_engaged
        fetcher.discover = fake_discover
        fetcher.discover_related = fake_related

        items = await fetcher.fetch_content([("white_tights", 4.0)], total_limit=200)
        # 55 + 60 = 115 溢出，按 MAB 分数 0.6 vs 0.2 (75% vs 25%) 分配，related 上限 110 (55%) -> +80 达 110，xp_search +35 达 85
        self.assertEqual(recorded_limits["related"], 110)
        self.assertEqual(recorded_limits["xp_search"], 85)
        self.assertEqual(len(items), 5 + 110 + 85)

    async def test_mab_decay_strategy_stats_and_effective_window(self):
        async with db.connect_db() as conn:
            await conn.execute(
                "INSERT INTO strategy_stats (strategy, success_count, total_count) VALUES (?, ?, ?)",
                ("related", 100, 2000),
            )
            await conn.execute(
                "INSERT INTO strategy_stats (strategy, success_count, total_count) VALUES (?, ?, ?)",
                ("xp_search", 10, 100),
            )
            await conn.commit()

        decayed = await db.decay_strategy_stats(max_total=200, decay_factor=0.9)
        self.assertEqual(decayed, 1)
        # 2000 -> 1800, 100 -> 90（保持 5% 胜率不变）；小样本 xp_search 保持不动
        self.assertEqual(await db.get_strategy_stats("related"), (90, 1800))
        self.assertEqual(await db.get_strategy_stats("xp_search"), (10, 100))

        # select_strategies 应对大样本应用等效窗口，不报错且正确分配总配额
        fetcher = ContentFetcher(client=None, strategies=["related", "xp_search"], mab_limits={"min_quota": 0.1, "max_quota": 0.8})
        quotas = await fetcher.select_strategies(100)
        self.assertEqual(sum(quotas.values()), 100)
        self.assertGreaterEqual(quotas["related"], 10)
        self.assertGreaterEqual(quotas["xp_search"], 10)


if __name__ == "__main__":
    unittest.main()
