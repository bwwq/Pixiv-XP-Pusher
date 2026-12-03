import asyncio
import hashlib
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

import yaml
from fastapi.testclient import TestClient

import database as db
import main as main_mod
from pixiv_client import Illust
from profiler import XPProfiler
from web import app as web_app_mod


def _make_illust(iid: int, tags: list[str], user_id: int = 10) -> Illust:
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
        create_date=datetime.now(),
    )


class WebAndConcurrencyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.orig_db_path = db.DB_PATH
        self.orig_web_cfg = web_app_mod.CONFIG_PATH
        db.DB_PATH = Path(self.tmpdir.name) / "test_web.db"
        web_app_mod.CONFIG_PATH = Path(self.tmpdir.name) / "config.yaml"
        web_app_mod.sessions.clear()
        await db.init_db()

    async def asyncTearDown(self):
        web_app_mod.sessions.clear()
        db.DB_PATH = self.orig_db_path
        web_app_mod.CONFIG_PATH = self.orig_web_cfg
        self.tmpdir.cleanup()

    async def test_parse_cron_and_resolve_match_score_config(self):
        self.assertEqual(main_mod.parse_cron_expressions("0 12,21 * * *"), ["0 12,21 * * *"])
        self.assertEqual(
            main_mod.parse_cron_expressions("0 12 * * *, 0 21 * * *"),
            ["0 12 * * *", "0 21 * * *"],
        )

        both_cfg = {
            "filter": {"match_score": {"min_threshold": 0.2}},
            "fetcher": {"match_score": {"min_threshold": 0.4}},
        }
        self.assertEqual(main_mod.resolve_match_score_config(both_cfg)["min_threshold"], 0.2)
        legacy_cfg = {"fetcher": {"match_score": {"min_threshold": 0.4}}}
        self.assertEqual(main_mod.resolve_match_score_config(legacy_cfg)["min_threshold"], 0.4)

    async def test_main_task_lock_skips_concurrent_reentry(self):
        entered = asyncio.Event()
        release = asyncio.Event()
        call_count = 0

        async def slow_build_profile(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            entered.set()
            await release.wait()
            return {}

        client = AsyncMock()
        client.login = AsyncMock(return_value=True)
        client.fetch_following = AsyncMock(return_value=set())
        profiler = XPProfiler(client=client)
        profiler.build_profile = slow_build_profile
        profiler.get_top_tags = AsyncMock(return_value=[])

        cfg = {"pixiv": {"user_id": 1}, "fetcher": {"discovery_limit": 0}}
        t1 = asyncio.create_task(main_mod.main_task(cfg, client, profiler, []))
        await entered.wait()

        # 第二次并发调用应立即跳过而不排队再执行一次
        await main_mod.main_task(cfg, client, profiler, [])
        release.set()
        await t1
        self.assertEqual(call_count, 1)

    async def test_chain_push_does_not_filter_stopwords_and_tags_chain_related(self):
        # 构造一个含 original / 1girl / white_hair 的正常作品与一个被屏蔽画师的作品
        seed = _make_illust(100, ["white_hair"], user_id=1)
        normal_related = _make_illust(101, ["original", "1girl", "white_hair"], user_id=2)
        blocked_artist_related = _make_illust(102, ["white_hair"], user_id=999)

        await db.cache_illust(100, seed.tags, seed.user_id, seed.user_name, source="related")
        await db.mark_pushed(100, "related")
        await db.update_strategy_stats("related", is_success=False)
        await db.update_xp_profile({"white_hair": 5.0})
        await db.block_artist(999, "Blocked")

        client = AsyncMock()
        client.get_related_illusts = AsyncMock(return_value=[normal_related, blocked_artist_related])
        client.add_bookmark = AsyncMock(return_value=True)

        captured_on_feedback = {}
        pushed_batches = []

        class FakeNotifier:
            def __init__(self, on_feedback, on_action, **kwargs):
                captured_on_feedback["cb"] = on_feedback
                captured_on_feedback["action"] = on_action
                self._message_illust_map = {555: 100}

            async def push_illusts(self, illusts, message_prefix="", reply_to_message_id=None):
                pushed_batches.append((illusts, reply_to_message_id))
                return {ill.id: 666 for ill in illusts}

            async def send_text(self, text, buttons=None):
                pass

        profiler = XPProfiler(client=client)
        cfg = {
            "strategies": ["xp_search", "related"],
            "filter": {"exclude_ai": True, "r18_mode": "mixed", "blacklist_tags": []},
            "feedback": {"max_chain_depth": 3, "related_push_limit": 2},
            "notifier": {"types": ["telegram"], "telegram": {"bot_token": "tok", "chat_ids": [1]}},
        }

        with patch.object(main_mod, "TelegramNotifier", FakeNotifier):
            await main_mod.setup_notifiers(cfg, client, profiler, client)

        # 点赞种子 100（来源 related）-> 策略 D 拿正反馈，同时触发连锁推送 101（来源 chain_related）
        await captured_on_feedback["cb"](100, "like")
        await asyncio.sleep(0.05)

        self.assertEqual(await db.get_strategy_stats("related"), (1, 1))
        self.assertEqual(len(pushed_batches), 1)
        pushed_ids = [ill.id for ill in pushed_batches[0][0]]
        self.assertEqual(pushed_ids, [101])
        self.assertEqual(await db.get_push_source(101), "chain_related")

        # 点赞连锁推送出来的 101（来源 chain_related）-> 不应污染策略 D 或任何 MAB 统计
        await captured_on_feedback["cb"](101, "like")
        await asyncio.sleep(0.05)
        self.assertEqual(await db.get_strategy_stats("related"), (1, 1))
        self.assertEqual(await db.get_strategy_stats("chain_related"), (0, 0))

    async def test_web_auth_proxy_legacy_password_upgrade_and_feedback(self):
        # 写入旧版无盐 SHA-256 密码配置
        raw_pw = "secret123"
        legacy_sha = hashlib.sha256(raw_pw.encode("utf-8")).hexdigest()
        web_app_mod.CONFIG_PATH.write_text(
            yaml.dump({"web": {"password": legacy_sha}, "feedback": {"like_boost": 0.5}}),
            encoding="utf-8",
        )

        # 预置作品缓存与策略曝光
        await db.cache_illust(301, ["white_hair"], user_id=33, user_name="WebArtist", source="xp_search")
        await db.mark_pushed(301, "xp_search")
        await db.update_strategy_stats("xp_search", is_success=False)

        with TestClient(web_app_mod.app) as client:
            # 未登录访问图片代理必须 401
            resp_unauth = client.get("/api/proxy/image/301")
            self.assertEqual(resp_unauth.status_code, 401)

            # 旧 SHA-256 密码可登录，且登录后自动无感升级为 scrypt
            resp_login = client.post("/login", data={"password": raw_pw}, follow_redirects=False)
            self.assertEqual(resp_login.status_code, 303)
            set_cookie = resp_login.headers.get("set-cookie", "").lower()
            self.assertIn("samesite=lax", set_cookie)

            upgraded_cfg = yaml.safe_load(web_app_mod.CONFIG_PATH.read_text(encoding="utf-8"))
            self.assertTrue(upgraded_cfg["web"]["password"].startswith("scrypt$"))

            # 登录后访问 /api/feedback 走共享处理器（更新画像增量、画师分、MAB 且二次幂等）
            fb1 = client.post("/api/feedback", json={"illust_id": 301, "action": "like"})
            self.assertEqual(fb1.status_code, 200)
            self.assertTrue(fb1.json()["applied"])

            fb2 = client.post("/api/feedback", json={"illust_id": 301, "action": "like"})
            self.assertEqual(fb2.status_code, 200)
            self.assertFalse(fb2.json()["applied"])

            # 登录后调用图片代理（mock 上游全部失败 -> 返回内联 SVG 占位图而非外链）
            class _FailSession:
                closed = False

                def get(self, *args, **kwargs):
                    raise RuntimeError("network down")

            orig_session = web_app_mod.app.state.http_session
            web_app_mod.app.state.http_session = _FailSession()
            try:
                resp_img = client.get("/api/proxy/image/301")
                self.assertEqual(resp_img.status_code, 200)
                self.assertEqual(resp_img.headers["content-type"], "image/svg+xml")
                self.assertIn(b"<svg", resp_img.content)
            finally:
                web_app_mod.app.state.http_session = orig_session

        # 验证 Web 端反馈已真实写入画师分、增量表和 MAB 统计
        self.assertEqual(await db.get_artist_score(33), 1.0)
        self.assertEqual((await db.get_tag_feedback_deltas())["white_hair"], 0.5)
        self.assertEqual(await db.get_strategy_stats("xp_search"), (1, 1))

    async def test_daily_report_handles_scheduler_object_and_offline_reverse_onebot(self):
        from apscheduler.schedulers.asyncio import AsyncIOScheduler

        sent_texts = []

        class OfflineReverseOneBot:
            mode = "reverse"
            is_connected = False

            async def send_text(self, text, buttons=None):
                raise AssertionError("离线反向 OneBot 应被快速跳过")

        class FakeTelegram:
            async def send_text(self, text, buttons=None):
                sent_texts.append(text)

        cfg = {
            "scheduler": AsyncIOScheduler(),
            "scheduler_config": {"cron": "0 3,21 * * *", "history_retention_days": 365},
        }
        self.assertEqual(main_mod._get_scheduler_config(cfg).get("cron"), "0 3,21 * * *")
        await main_mod.daily_report_task(cfg, [OfflineReverseOneBot(), FakeTelegram()], profiler=None)
        self.assertEqual(len(sent_texts), 1)
        self.assertIn("每日 XP 日报", sent_texts[0])

        # _safe_send_text 隔离异常：第一个渠道抛错不影响第二个渠道
        class FailingNotifier:
            async def send_text(self, text, buttons=None):
                raise RuntimeError("boom")

        ok = await main_mod._safe_send_text([OfflineReverseOneBot(), FailingNotifier(), FakeTelegram()], "ping")
        self.assertTrue(ok)
        self.assertEqual(len(sent_texts), 2)

    async def test_telegram_html_and_markdown_escaping(self):
        from notifier.telegram import TelegramNotifier, _escape_md

        tg = TelegramNotifier(bot_token="123:ABC", chat_ids=[-1001])
        ill = _make_illust(555, tags=["A&B", "<3_tag"])
        ill.title = "Title <3 & > All"
        ill.user_name = "Artist <A&B>"
        msg = tg.format_message(ill)
        self.assertIn("<b>Title &lt;3 &amp; &gt; All</b>", msg)
        self.assertIn("Artist &lt;A&amp;B&gt;", msg)
        self.assertIn("#A&amp;B #&lt;3_tag", msg)

        self.assertEqual(_escape_md("dang_geun* [test]`"), r"dang\_geun\* \[test\]\`")

        # 测试 /menu -> 策略表现回调不会输出未转义的 xp_search / engagement_artists
        await db.update_strategy_stats("xp_search", is_success=True)
        await db.update_strategy_stats("engagement_artists", is_success=False)

        edited_texts = []

        class FakeQuery:
            async def edit_message_text(self, text, reply_markup=None, parse_mode=None):
                edited_texts.append((text, parse_mode))

        await tg._handle_menu_callback(FakeQuery(), "menu:stats")
        self.assertEqual(len(edited_texts), 1)
        rendered, pm = edited_texts[0]
        self.assertEqual(pm, "Markdown")
        self.assertNotIn("xp_search", rendered)
        self.assertNotIn("engagement_artists", rendered)
        self.assertIn("XP搜索", rendered)
        self.assertIn("互动画师", rendered)

    async def test_telegram_ux_one_click_block_tag_and_dismiss(self):
        from types import SimpleNamespace
        from notifier.telegram import TelegramNotifier

        tg = TelegramNotifier(bot_token="123:ABC", chat_ids=[-1001])

        # 1. 短标签与超长多字节 CJK 标签均须严格满足 Telegram 64 字节 callback_data 限制
        short_btns = tg.build_block_tag_buttons("guro")
        long_tag = "超长测试中文标签名称用于验证六十四字节回调上限不会被触发报错"
        long_btns = tg.build_block_tag_buttons(long_tag)
        self.assertEqual(len(short_btns), 1)
        self.assertEqual(len(short_btns[0]), 2)
        for row in short_btns + long_btns:
            for _label, cb_data in row:
                self.assertLessEqual(len(cb_data.encode("utf-8")), 64)
        self.assertEqual(short_btns[0][0][1], "cbt:guro")
        self.assertTrue(long_btns[0][0][1].startswith("cbt:#"))

        class MockQuery:
            def __init__(self, data, uid=1001):
                self.data = data
                self.from_user = SimpleNamespace(id=uid)
                self.message = SimpleNamespace(chat_id=-1001, message_id=99, reply_text=self._reply_text)
                self.answers = []
                self.edited_texts = []
                self.edited_markups = []
                self.replies = []

            async def answer(self, text=None, show_alert=False):
                self.answers.append((text, show_alert))

            async def edit_message_text(self, text, reply_markup=None, parse_mode=None):
                self.edited_texts.append((text, reply_markup, parse_mode))

            async def edit_message_reply_markup(self, reply_markup=None):
                self.edited_markups.append(reply_markup)

            async def _reply_text(self, text, **kwargs):
                self.replies.append(text)

        # 2. 点击「一键屏蔽」：写 blocked_tags + 立刻清 XP 画像/反馈增量 + 原地变为撤销按钮
        await db.update_xp_profile({long_tag: 5.0, "keep_tag": 8.0})
        await db.adjust_tag_feedback_delta(long_tag, 1.5)
        q_block = MockQuery(long_btns[0][0][1])
        await tg._handle_callback_query(q_block)

        self.assertTrue(await db.is_tag_blocked(long_tag))
        self.assertNotIn(long_tag, await db.get_xp_profile())
        self.assertNotIn(long_tag, await db.get_tag_feedback_deltas())
        self.assertEqual(len(q_block.answers), 1)
        self.assertIn("已屏蔽", q_block.answers[0][0])
        self.assertEqual(len(q_block.edited_texts), 1)
        undo_cb = q_block.edited_texts[0][1].inline_keyboard[0][0].callback_data
        self.assertTrue(undo_cb.startswith("ubt:"))

        # 3. 点击「撤销屏蔽」：恢复未屏蔽状态
        q_undo = MockQuery(undo_cb)
        await tg._handle_callback_query(q_undo)
        self.assertFalse(await db.is_tag_blocked(long_tag))
        self.assertIn("已取消屏蔽", q_undo.answers[0][0])

        # 4. 点击「暂不屏蔽」：重置 tag_blacklist.dislike_count 为 0，且移除按钮
        for _ in range(3):
            await db.increment_tag_dislike("furry")
        self.assertIn("furry", await db.get_all_blocked_tags(dislike_threshold=3))
        q_dismiss = MockQuery("dbt:furry")
        await tg._handle_callback_query(q_dismiss)
        self.assertNotIn("furry", await db.get_all_blocked_tags(dislike_threshold=3))
        self.assertIsNone(q_dismiss.edited_texts[0][1])

    async def test_telegram_ux_zero_spam_feedback_artist_block_and_menus(self):
        from types import SimpleNamespace
        from notifier.telegram import TelegramNotifier

        feedback_calls = []

        async def fake_on_feedback(illust_id, action):
            feedback_calls.append((illust_id, action))
            await db.record_feedback(illust_id, action)

        tg = TelegramNotifier(bot_token="123:ABC", chat_ids=[-1001], on_feedback=fake_on_feedback)

        # 1. format_message 显示匹配度与来源
        ill = _make_illust(808, user_id=777, tags=["white_hair"])
        ill.source = "related"
        ill.match_score = 0.92
        caption = tg.format_message(ill)
        self.assertIn("🎯 匹配度: 92% | 📡 关联推荐", caption)

        # 2. _build_settings_menu 展示实时配置
        menu_kb = tg._build_settings_menu({
            "filter": {"exclude_ai": True, "r18_mode": "safe", "daily_limit": 35}
        })
        btn_texts = [b.text for row in menu_kb.inline_keyboard for b in row]
        self.assertIn("🤖 AI过滤: 开", btn_texts)
        self.assertIn("🔞 R18: 全年龄", btn_texts)
        self.assertIn("📊 每日上限: 35", btn_texts)

        # 3. 卡片点赞：Toast 轻提示 + 原地更新键盘（✅ 已喜欢 / 👎 改踩 + 🚫 屏蔽画师），零群聊回复刷屏
        await db.cache_illust(808, ["white_hair"], user_id=777, user_name="FavArtist")

        class MockQuery:
            def __init__(self, data, uid=1001):
                self.data = data
                self.from_user = SimpleNamespace(id=uid)
                self.message = SimpleNamespace(chat_id=-1001, message_id=100, reply_text=self._reply_text)
                self.answers = []
                self.edited_texts = []
                self.edited_markups = []
                self.replies = []

            async def answer(self, text=None, show_alert=False):
                self.answers.append((text, show_alert))

            async def edit_message_text(self, text, reply_markup=None, parse_mode=None):
                self.edited_texts.append((text, reply_markup, parse_mode))

            async def edit_message_reply_markup(self, reply_markup=None):
                self.edited_markups.append(reply_markup)

            async def _reply_text(self, text, **kwargs):
                self.replies.append(text)

        q_like = MockQuery("like:808")
        await tg._handle_callback_query(q_like)
        self.assertEqual(feedback_calls, [(808, "like")])
        self.assertEqual(len(q_like.replies), 0)  # 零群聊刷屏
        self.assertIn("已喜欢", q_like.answers[0][0])
        kb_after_like = q_like.edited_markups[0].inline_keyboard
        self.assertEqual(kb_after_like[0][0].text, "✅ 已喜欢")
        self.assertEqual(kb_after_like[0][1].text, "👎 改踩")
        self.assertEqual(kb_after_like[1][1].callback_data, "qba:777:808")

        # 4. 卡片一键屏蔽画师 -> 撤销屏蔽画师
        q_ba = MockQuery("qba:777:808")
        await tg._handle_callback_query(q_ba)
        self.assertTrue(await db.is_artist_blocked(777))
        self.assertEqual(q_ba.edited_markups[0].inline_keyboard[1][1].callback_data, "uba:777:808")

        q_uba = MockQuery("uba:777:808")
        await tg._handle_callback_query(q_uba)
        self.assertFalse(await db.is_artist_blocked(777))
        self.assertEqual(q_uba.edited_markups[0].inline_keyboard[1][1].callback_data, "qba:777:808")

        # 5. /menu 屏蔽列表支持一键解封标签与画师
        await db.block_tag("spam_tag")
        await db.block_artist(999, "Bad<Artist>")
        q_list = MockQuery("menu:block:list")
        await tg._handle_callback_query(q_list)
        list_text, list_kb, list_pm = q_list.edited_texts[0]
        self.assertEqual(list_pm, "HTML")
        self.assertIn("Bad&lt;Artist&gt;", list_text)
        list_cbs = [b.callback_data for row in list_kb.inline_keyboard for b in row]
        self.assertIn("mubt:spam_tag", list_cbs)
        self.assertIn("muba:999", list_cbs)

        q_unblock_tag = MockQuery("mubt:spam_tag")
        await tg._handle_callback_query(q_unblock_tag)
        self.assertFalse(await db.is_tag_blocked("spam_tag"))

        q_unblock_art = MockQuery("muba:999")
        await tg._handle_callback_query(q_unblock_art)
        self.assertFalse(await db.is_artist_blocked(999))

        # 6. 日报双通道格式：HTML 渠道收到 <b>/<code>，纯文本渠道不含原始 ** 和反引号
        await db.update_xp_profile({"arknights": 12.0})
        html_received = []
        plain_received = []

        class HtmlNotifier:
            async def send_text(self, text, buttons=None, parse_mode=None):
                html_received.append((text, parse_mode))

        class PlainNotifier:
            async def send_text(self, text, buttons=None):
                plain_received.append(text)

        await main_mod.daily_report_task({}, [HtmlNotifier(), PlainNotifier()], profiler=None)
        self.assertEqual(html_received[0][1], "HTML")
        self.assertIn("<b>每日 XP 日报</b>", html_received[0][0])
        self.assertIn("<code>arknights</code>", html_received[0][0])
        self.assertNotIn("**", plain_received[0])
        self.assertNotIn("`", plain_received[0])


if __name__ == "__main__":
    unittest.main()
