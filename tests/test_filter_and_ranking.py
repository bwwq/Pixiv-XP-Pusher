import math
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import database as db
from ai_scorer import AIScorer
from embedder import Embedder
from filter import ContentFilter, calculate_match_score
from pixiv_client import Illust


def _make_illust(
    iid: int,
    tags: list[str],
    user_id: int = 1,
    bm: int = 100,
    views: int = 1000,
    source: str = "xp_search",
) -> Illust:
    return Illust(
        id=iid,
        title=f"Illust {iid}",
        user_id=user_id,
        user_name=f"Artist {user_id}",
        tags=tags,
        bookmark_count=bm,
        view_count=views,
        page_count=1,
        image_urls=[],
        is_r18=False,
        ai_type=0,
        create_date=datetime.now(),
        source=source,
    )


class FilterAndRankingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.orig_db_path = db.DB_PATH
        db.DB_PATH = Path(self.tmpdir.name) / "test_filter.db"
        await db.init_db()

    async def asyncTearDown(self):
        db.DB_PATH = self.orig_db_path
        self.tmpdir.cleanup()

    async def test_calculate_match_score_monotonic_ai_cache_and_negative_scale(self):
        xp_profile = {
            "white_hair": 10.0,
            "cat_ears": 2.0,
            "maid": 2.0,
            "glasses": 2.0,
            "genshin_impact": 8.0,
        }
        negative_profile = {"nasty_tag": 0.9}
        ai_cache = {"原神_jp": "genshin_impact", "noise_tag": None}

        ill_single = _make_illust(1, ["white_hair"])
        ill_multi = _make_illust(2, ["white_hair", "cat_ears", "maid", "glasses"])
        ill_jp_ai = _make_illust(3, ["原神_jp", "noise_tag"])
        ill_neg_only = _make_illust(4, ["nasty_tag"])
        ill_neutral = _make_illust(5, ["unrelated"])

        s_single = calculate_match_score(ill_single, xp_profile, negative_profile, ai_cache=ai_cache)
        s_multi = calculate_match_score(ill_multi, xp_profile, negative_profile, ai_cache=ai_cache)
        s_jp = calculate_match_score(ill_jp_ai, xp_profile, negative_profile, ai_cache=ai_cache)
        disp_neg, raw_neg = calculate_match_score(
            ill_neg_only, xp_profile, negative_profile, ai_cache=ai_cache, return_raw=True
        )
        disp_neu, raw_neu = calculate_match_score(
            ill_neutral, xp_profile, negative_profile, ai_cache=ai_cache, return_raw=True
        )

        # 多命中正向标签严格不降分
        self.assertGreater(s_multi, s_single)
        # 接入 ai_tag_cache 后日文原生标签成功匹配英文画像
        self.assertGreater(s_jp, 0.5)
        # 负向画像：display 保持 0.0，raw 保留负压制以区分中性作品
        self.assertEqual(disp_neg, 0.0)
        self.assertEqual(disp_neu, 0.0)
        self.assertLess(raw_neg, raw_neu)

    async def test_filter_enforces_db_blocklists_display_bounds_and_preserves_popularity(self):
        await db.block_tag("blocked_tag")
        await db.block_artist(999, "BlockedArtist")
        await db.update_artist_score(2, -10.0)  # 负画师分

        xp_profile = {"white_hair": 5.0}
        candidates = [
            _make_illust(1, ["white_hair"], user_id=1, bm=50000, views=200000, source="engagement_artists"),
            _make_illust(2, ["white_hair"], user_id=1, bm=100, views=1000, source="engagement_artists"),
            _make_illust(3, ["white_hair", "blocked_tag"], user_id=3, bm=10000),
            _make_illust(4, ["white_hair"], user_id=999, bm=10000),
            _make_illust(5, ["unrelated"], user_id=2, bm=0, views=0),  # 负画师分 + 0收藏
            _make_illust(6, ["unrelated"], user_id=4, bm=0, views=0),  # 中性画师 + 0收藏
        ]

        cf = ContentFilter(
            daily_limit=10,
            match_weight=0.5,
            author_diversity={"enabled": True, "decay_factor": 0.5, "floor": 0.1},
            source_boost={"engagement_artists": 1.5, "xp_search": 1.0},
        )
        res = await cf.filter(candidates, xp_profile=xp_profile)
        res_ids = [r.id for r in res]

        # 屏蔽标签和屏蔽画师被过滤
        self.assertNotIn(3, res_ids)
        self.assertNotIn(4, res_ids)
        # 热度分在 AuthorDiversity 后依然生效：高收藏的 1 排在低收藏的 2 前面
        self.assertLess(res_ids.index(1), res_ids.index(2))
        # 负画师分的 5 排在中性画师 6 后面（且不会被衰减反向提权）
        self.assertLess(res_ids.index(6), res_ids.index(5))
        # illust.match_score 严格是纯内容匹配度 [0, 1]，绝不因 source_boost=1.5 超过 1.0
        for r in res:
            self.assertGreaterEqual(r.match_score, 0.0)
            self.assertLessEqual(r.match_score, 1.0)

    async def test_zero_bookmark_and_zero_views_no_zero_division(self):
        cf = ContentFilter(daily_limit=5, match_weight=0.5)
        res = await cf.filter(
            [_make_illust(1, ["white_hair"], bm=0, views=0), _make_illust(2, ["white_hair"], bm=0, views=0)],
            xp_profile={"white_hair": 0.0},
        )
        self.assertEqual(len(res), 2)

    async def test_ai_scorer_topk_remapping_prevents_rank_inversion_after_diversity(self):
        # 构造 7 个候选，AIScorer max_candidates=6，第 7 名在粗排略低于第 6 名
        xp_profile = {"a": 10.0, "b": 1.0}
        candidates = [
            _make_illust(i, ["a"], user_id=i, bm=1000 - i * 10, views=5000)
            for i in range(1, 7)
        ]
        # 第 7 名低分
        candidates.append(_make_illust(7, ["b"], user_id=7, bm=50, views=5000))

        fake_scorer = AIScorer({"enabled": False})
        fake_scorer.enabled = True
        fake_scorer.max_candidates = 6
        fake_scorer.score_weight = 0.8
        # LLM 给前 6 名都打极低分 0.01~0.06，检验保序区间重映射后不会跌到第 7 名后面
        fake_scorer.score_candidates = AsyncMock(
            return_value={1: 0.01, 2: 0.02, 3: 0.03, 4: 0.04, 5: 0.05, 6: 0.06}
        )

        cf = ContentFilter(
            daily_limit=7,
            match_weight=0.6,
            author_diversity={"enabled": True, "decay_factor": 0.7, "floor": 0.1},
            ai_scorer=fake_scorer,
        )
        res = await cf.filter(candidates, xp_profile=xp_profile)
        res_ids = [r.id for r in res]
        # 第 7 名（未进精排的低分作品）绝不能反超进入前 6
        self.assertEqual(res_ids[-1], 7)
        # 前 6 名内部按 AI 分重排：6 排在 1 前面
        self.assertLess(res_ids.index(6), res_ids.index(1))

    async def test_embedder_weighted_average_and_dimensions_fallback(self):
        emb = Embedder({"enabled": False})
        emb.enabled = True
        emb.provider = "openai"
        emb.model = "custom-emb"
        emb.dimensions = 256

        # 模拟第一次带 dimensions 报 400，第二次不带 dimensions 成功
        async def fake_create(**kwargs):
            if "dimensions" in kwargs:
                raise RuntimeError("Error code: 400 - unsupported parameter dimensions")
            inp = kwargs["input"]
            items = inp if isinstance(inp, list) else [inp]
            vec_map = {"t1": [1.0, 0.0], "t2": [0.0, 1.0]}
            return SimpleNamespace(
                data=[SimpleNamespace(index=i, embedding=vec_map[text]) for i, text in enumerate(items)]
            )

        emb._client = SimpleNamespace(embeddings=SimpleNamespace(create=AsyncMock(side_effect=fake_create)))
        vec = await emb.embed_tags(["t1", "t2"], weights=[3.0, 4.0])
        self.assertIsNotNone(vec)
        # 加权平均 (3, 4) L2 归一化 -> (0.6, 0.8)
        self.assertAlmostEqual(vec[0], 0.6, places=5)
        self.assertAlmostEqual(vec[1], 0.8, places=5)
        # 维度不匹配安全返回 0.0
        self.assertEqual(emb.cosine_similarity([1.0, 0.0], [1.0, 0.0, 0.0]), 0.0)
        # 绝对锚点归一化
        self.assertAlmostEqual(emb.normalize_similarity(0.2), 0.0)
        self.assertAlmostEqual(emb.normalize_similarity(0.5), 0.5)
        self.assertAlmostEqual(emb.normalize_similarity(0.8), 1.0)

    async def test_ai_scorer_parses_string_ids_and_falls_back_from_json_mode(self):
        scorer = AIScorer({"enabled": False})
        scorer.enabled = True
        scorer.model = "compat-model"
        scorer.batch_size = 2

        async def fake_create(**kwargs):
            if "response_format" in kwargs:
                raise RuntimeError("400 response_format json_object not supported")
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content='```json\n{"scores": [{"id": "101", "score": 0.9}]}\n```')
                    )
                ]
            )

        scorer._client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(side_effect=fake_create))))
        scores = await scorer.score_candidates([_make_illust(101, ["white_hair"])], {"white_hair": 5.0})
        self.assertEqual(scores, {101: 0.9})

    async def test_embedder_multi_interest_clusters_and_telegram_badrequest_no_retry(self):
        emb = Embedder({"enabled": False, "provider": "openai", "model": "test-emb"})
        emb.enabled = True

        # 两组正交兴趣标签（每组 4 个）
        vec_map = {
            "ark1": [1.0, 0.0, 0.0],
            "ark2": [0.99, 0.05, 0.0],
            "ark3": [0.98, -0.05, 0.0],
            "ark4": [0.99, 0.0, 0.05],
            "gen1": [0.0, 1.0, 0.0],
            "gen2": [0.05, 0.99, 0.0],
            "gen3": [-0.05, 0.98, 0.0],
            "gen4": [0.0, 0.99, 0.05],
        }

        async def fake_embed_batch(texts, chunk_size=64):
            return [vec_map[t] for t in texts]

        emb.embed_batch = fake_embed_batch
        tags = list(vec_map.keys())
        weights = [5.0] * 4 + [4.0] * 4
        centers = await emb.embed_tag_clusters(tags, weights=weights, max_clusters=4)
        self.assertIsNotNone(centers)
        self.assertEqual(len(centers), 2)

        # 单一方向作品与多兴趣中心最大余弦应接近 1.0（不会被另一组兴趣稀释成 ~0.7）
        sim_ark = emb.max_cosine_similarity(centers, [1.0, 0.0, 0.0])
        sim_gen = emb.max_cosine_similarity(centers, [0.0, 1.0, 0.0])
        sim_other = emb.max_cosine_similarity(centers, [0.0, 0.0, 1.0])
        self.assertGreater(sim_ark, 0.98)
        self.assertGreater(sim_gen, 0.98)
        self.assertLess(sim_other, 0.1)
        # 兼容旧版单向量格式
        self.assertAlmostEqual(emb.max_cosine_similarity([1.0, 0.0, 0.0], [1.0, 0.0, 0.0]), 1.0, places=5)

        # Telegram _retry_on_flood 遇到 BadRequest 不应重试 3 次
        from telegram.error import BadRequest
        from notifier.telegram import _retry_on_flood

        calls = 0

        async def fail_bad_request():
            nonlocal calls
            calls += 1
            raise BadRequest("Failed to get http url content")

        with self.assertRaises(BadRequest):
            await _retry_on_flood(fail_bad_request, max_retries=3)
        self.assertEqual(calls, 1)

    async def test_ai_scorer_blend_scores_group_normalizes_variance(self):
        scorer = AIScorer({"enabled": False, "score_weight": 0.3})
        # base_scores 跨度窄 (0.10)，ai_scores 跨度宽 (0.80)
        base_scores = {1: 0.70, 2: 0.60}
        ai_scores = {1: 0.10, 2: 0.90}
        blended = scorer.blend_scores(base_scores, ai_scores)
        # 组内归一化后: id=1 -> 0.7*1.0 + 0.3*0.0 = 0.70; id=2 -> 0.7*0.0 + 0.3*1.0 = 0.30
        # 严格体现 70% 基础分 vs 30% AI 权重，而非被 AI 的大方差反超
        self.assertAlmostEqual(blended[1], 0.70, places=5)
        self.assertAlmostEqual(blended[2], 0.30, places=5)
        self.assertGreater(blended[1], blended[2])


if __name__ == "__main__":
    unittest.main()
