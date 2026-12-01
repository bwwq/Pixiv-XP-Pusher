import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

import aiosqlite

import database as db


class DatabaseIntegrityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.orig_db_path = db.DB_PATH
        db.DB_PATH = Path(self.tmpdir.name) / "test_pixiv_xp.db"
        await db.init_db()

    async def asyncTearDown(self):
        db.DB_PATH = self.orig_db_path
        self.tmpdir.cleanup()

    async def test_legacy_db_migration_and_wal_mode(self):
        legacy_path = Path(self.tmpdir.name) / "legacy.db"
        async with aiosqlite.connect(legacy_path) as conn:
            await conn.executescript("""
                CREATE TABLE xp_bookmarks (
                    illust_id INTEGER PRIMARY KEY,
                    user_id INTEGER,
                    tags TEXT,
                    illust_create_date TIMESTAMP,
                    scanned_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE illust_cache (
                    illust_id INTEGER PRIMARY KEY,
                    tags TEXT,
                    user_id INTEGER,
                    user_name TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                INSERT INTO xp_bookmarks (illust_id, user_id, tags, illust_create_date)
                VALUES (1001, 42, '["white_hair"]', '2025-01-01T00:00:00');
            """)
            await conn.commit()

        db.DB_PATH = legacy_path
        await db.init_db()

        async with db.connect_db() as conn:
            cur = await conn.execute("PRAGMA journal_mode")
            mode = (await cur.fetchone())[0]
            self.assertEqual(mode.lower(), "wal")

            cur = await conn.execute("PRAGMA table_info(xp_bookmarks)")
            cols = {row[1] for row in await cur.fetchall()}
            self.assertIn("bookmark_order", cols)

            cur = await conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            tables = {row[0] for row in await cur.fetchall()}
            self.assertIn("tag_feedback_deltas", tables)
            self.assertIn("tag_popularity_cache", tables)

        rows = await db.get_xp_bookmarks(42)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["illust_id"], 1001)

    async def test_unblock_and_get_all_blocked_tags_use_tag_blacklist(self):
        await db.block_tag("White Hair")
        await db.increment_tag_dislike("white_hair")
        await db.increment_tag_dislike("white_hair")
        await db.increment_tag_dislike("white_hair")
        await db.increment_tag_dislike("guro_tag")
        await db.increment_tag_dislike("guro_tag")
        await db.increment_tag_dislike("guro_tag")

        all_blocked = set(await db.get_all_blocked_tags(dislike_threshold=3))
        self.assertIn("white hair", all_blocked)
        self.assertIn("white_hair", all_blocked)
        self.assertIn("guro_tag", all_blocked)

        # 用空格/别名形式解封应同时清理 blocked_tags 和 tag_blacklist
        removed = await db.unblock_tag("白髪")
        self.assertTrue(removed)
        self.assertFalse(await db.is_tag_blocked("white_hair"))
        all_after = set(await db.get_all_blocked_tags(dislike_threshold=3))
        self.assertNotIn("white_hair", all_after)
        self.assertIn("guro_tag", all_after)

    async def test_cleanup_preserves_feedback_linked_cache_and_bookmarks(self):
        old_time = (datetime.now() - timedelta(days=90)).strftime("%Y-%m-%d %H:%M:%S")
        await db.cache_illust(101, ["cat_ears"], user_id=7, user_name="ArtistA", source="xp_search")
        await db.cache_illust(102, ["maid"], user_id=8, user_name="ArtistB", source="ranking")
        await db.record_feedback(101, "like")
        await db.save_xp_bookmarks(1, [{"id": 500, "tags": ["white_hair"], "create_date": old_time}])

        async with db.connect_db() as conn:
            await conn.execute("UPDATE illust_cache SET created_at = ?", (old_time,))
            await conn.commit()

        removed = await db.cleanup_old_illust_cache(days=60)
        self.assertEqual(removed, 1)
        self.assertIsNotNone(await db.get_cached_illust(101))
        self.assertIsNone(await db.get_cached_illust(102))

        await db.cleanup_old_records(days=30)
        self.assertEqual(len(await db.get_xp_bookmarks(1)), 1)
        self.assertIsNotNone(await db.get_cached_illust(101))

    async def test_embedding_cache_filters_by_model(self):
        await db.save_user_embedding(1, [0.1, 0.2], "model-v1", "hash1")
        await db.save_illust_embeddings_batch([(10, [0.1, 0.2], "model-v1"), (11, [0.3, 0.4], "model-v2")])

        self.assertIsNotNone(await db.get_user_embedding(1, model="model-v1"))
        self.assertIsNone(await db.get_user_embedding(1, model="model-v2"))

        batch_v1 = await db.get_illust_embeddings_batch([10, 11], model="model-v1")
        self.assertEqual(list(batch_v1.keys()), [10])
        batch_v2 = await db.get_illust_embeddings_batch([10, 11], model="model-v2")
        self.assertEqual(list(batch_v2.keys()), [11])

    async def test_get_push_source_fallback_and_engaged_artists_excludes_blocked(self):
        await db.cache_illust(201, ["t1"], user_id=55, user_name="GoodArtist", source="related")
        await db.cache_illust(202, ["t2"], user_id=66, user_name="BadArtist", source="xp_search")
        await db.mark_pushed(201, "ranking")

        # 优先 push_history，缺失回退 illust_cache
        self.assertEqual(await db.get_push_source(201), "ranking")
        self.assertEqual(await db.get_push_source(202), "xp_search")

        await db.record_feedback(201, "like")
        await db.record_feedback(202, "like")
        await db.block_artist(66, "BadArtist")

        engaged = await db.get_top_engaged_artists(limit=10)
        artist_ids = [a[0] for a in engaged]
        self.assertIn(55, artist_ids)
        self.assertNotIn(66, artist_ids)

    async def test_batch_artist_scores_and_tag_popularity_ttl(self):
        await db.update_artist_score(10, 2.5)
        await db.update_artist_score(20, -1.5)
        scores = await db.get_artist_scores_batch([10, 20, 30])
        self.assertEqual(scores[10], 2.5)
        self.assertEqual(scores[20], -1.5)
        self.assertNotIn(30, scores)

        await db.save_tag_popularity("white_hair", 12345)
        self.assertEqual(await db.get_tag_popularity("white_hair", ttl_days=7), 12345)

        expired = (datetime.now() - timedelta(days=10)).isoformat()
        async with db.connect_db() as conn:
            await conn.execute("UPDATE tag_popularity_cache SET updated_at = ? WHERE tag = ?", (expired, "white_hair"))
            await conn.commit()
        self.assertIsNone(await db.get_tag_popularity("white_hair", ttl_days=7))


if __name__ == "__main__":
    unittest.main()
