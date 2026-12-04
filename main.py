
import argparse
import asyncio
import html
import inspect
import logging
import os
import sys
from pathlib import Path
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

# Ensure project root in path
sys.path.append(os.path.dirname(os.path.abspath(__file__)))

from config import load_config, get_proxy_url, CONFIG_PATH
from database import init_db, cache_illust, get_cached_illust_tags, get_cached_illust, mark_pushed
from pixiv_client import PixivClient
from profiler import XPProfiler
from fetcher import ContentFetcher
from filter import ContentFilter
from notifier.telegram import TelegramNotifier
from notifier.onebot import OneBotNotifier
import math
from utils import setup_logging, normalize_feedback_action, normalize_tag

logger = logging.getLogger(__name__)


def parse_cron_expressions(schedule_str: str) -> list[str]:
    """
    解析单个或多个逗号分隔的 Cron 表达式：
    1. 优先将整个字符串作为单个 Cron 解析（正确支持 '0 12,21 * * *'）；
    2. 失败后再按逗号拆分为多个独立 Cron 表达式。
    """
    cleaned = (schedule_str or "").strip()
    if not cleaned:
        return []
    try:
        CronTrigger.from_crontab(cleaned)
        return [cleaned]
    except ValueError:
        potential_crons = [c.strip() for c in cleaned.split(",") if c.strip()]
        valid_crons = []
        for c in potential_crons:
            try:
                CronTrigger.from_crontab(c)
                valid_crons.append(c)
            except ValueError:
                logger.warning(f"忽略无效的 Cron 表达式片段: {c}")
        return valid_crons if valid_crons else [cleaned]


def resolve_match_score_config(config: dict) -> dict:
    """统一解析 match_score 配置：优先 filter.match_score，缺失回退 fetcher.match_score，双配时打警告"""
    filter_match = (config.get("filter") or {}).get("match_score")
    fetcher_match = (config.get("fetcher") or {}).get("match_score")
    if filter_match and fetcher_match:
        logger.warning(
            "检测到 config.yaml 同时配置了 filter.match_score 与 fetcher.match_score，"
            "已优先使用 filter.match_score，建议删除旧的 fetcher.match_score 配置。"
        )
        return filter_match
    return filter_match or fetcher_match or {}


async def retry_async(coro_func, *args, max_retries: int = 3, delay: float = 5.0, backoff: float = 2.0, **kwargs):
    """
    通用异步重试函数
    
    Args:
        coro_func: 要执行的异步函数
        max_retries: 最大重试次数
        delay: 初始延迟秒数
        backoff: 延迟倍增系数
    
    Returns:
        函数返回值，或在所有重试失败后返回 None
    """
    last_error = None
    current_delay = delay
    
    for attempt in range(max_retries + 1):
        try:
            return await coro_func(*args, **kwargs)
        except Exception as e:
            last_error = e
            if attempt < max_retries:
                logger.warning(f"操作失败 (尝试 {attempt + 1}/{max_retries + 1}): {e}，{current_delay:.1f}s 后重试...")
                await asyncio.sleep(current_delay)
                current_delay *= backoff
            else:
                logger.error(f"操作最终失败 (已重试 {max_retries} 次): {e}")
    
    return None


# 全局运行锁，防止任务并发
_task_lock = asyncio.Lock()


def _get_scheduler_config(config: dict) -> dict:
    """安全获取 scheduler 配置字典（兼容 run_scheduler 将 config['scheduler'] 替换为 AsyncIOScheduler 的场景）"""
    sched_cfg = config.get("scheduler_config")
    if isinstance(sched_cfg, dict):
        return sched_cfg
    maybe_sched = config.get("scheduler")
    return maybe_sched if isinstance(maybe_sched, dict) else {}


def _reload_runtime_config(config: dict) -> bool:
    """从磁盘 config.yaml 热重载可变运行参数，保留内存中的 scheduler 实例"""
    try:
        if not CONFIG_PATH.exists():
            return False
        fresh = load_config()
        if not isinstance(fresh, dict):
            return False
        for key in ("filter", "fetcher", "feedback", "profiler", "strategies", "ai"):
            if key in fresh:
                config[key] = fresh[key]
        if isinstance(fresh.get("scheduler"), dict):
            config["scheduler_config"] = dict(fresh["scheduler"])
        return True
    except Exception as e:
        logger.warning(f"热重载 config.yaml 失败（继续使用当前内存配置）: {e}")
        return False


def _is_reverse_onebot_offline(notifier) -> bool:
    """判断反向模式 OneBotNotifier 当前是否未连接客户端"""
    return (
        getattr(notifier, "mode", None) == "reverse"
        and hasattr(notifier, "is_connected")
        and not notifier.is_connected
    )


def _supports_kwarg(func, kwarg_name: str) -> bool:
    """检查可调用对象是否支持指定关键字参数"""
    try:
        sig = inspect.signature(func)
        if kwarg_name in sig.parameters:
            return True
        return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
    except (ValueError, TypeError):
        return False


async def _safe_send_text(
    notifiers,
    msg: str,
    buttons=None,
    first_only: bool = False,
    html_msg: str | None = None,
    buttons_builder=None,
) -> bool:
    """安全发送文本通知：跳过离线反向 OneBot，按渠道能力自动选择 HTML/纯文本，隔离单渠道异常"""
    any_sent = False
    for n in (notifiers or []):
        if _is_reverse_onebot_offline(n):
            continue
        if not hasattr(n, "send_text"):
            continue
        try:
            use_html = html_msg is not None and _supports_kwarg(n.send_text, "parse_mode")
            text_to_send = html_msg if use_html else msg
            resolved_buttons = buttons_builder(n) if buttons_builder is not None else buttons

            if use_html:
                await n.send_text(text_to_send, buttons=resolved_buttons, parse_mode="HTML")
            elif resolved_buttons is not None:
                await n.send_text(text_to_send, resolved_buttons)
            else:
                await n.send_text(text_to_send)
            any_sent = True
            if first_only:
                break
        except Exception as e:
            logger.error(f"向 {type(n).__name__} 发送文本消息失败: {e}")
    return any_sent

async def setup_notifiers(config: dict, client: PixivClient, profiler: XPProfiler, sync_client: PixivClient = None):
    """创建并配置推送器（支持多推送渠道）"""
    if sync_client is None:
        sync_client = client
    notifier_cfg = config.get("notifier", {})
    proxy_url = get_proxy_url(config)
    notifier_types = notifier_cfg.get("types") or [notifier_cfg.get("type", "telegram")]
    if isinstance(notifier_types, str):
        notifier_types = [notifier_types]
    
    # 统一使用单个 notifiers 列表供回调闭包引用
    notifiers = []
    max_pages = notifier_cfg.get("max_pages", 10)

    async def push_related_task(seed_illust, parent_msg_id: int = None, current_depth: int = 1):
        """
        异步：推送关联作品（连锁反应，来源标记为 chain_related，不计入策略 D MAB 统计）
        """
        try:
            logger.info(f"🔗 触发连锁反应 (深度={current_depth}): 正在获取 {seed_illust.id} 的关联作品...")
            related = await client.get_related_illusts(seed_illust.id, limit=20)
            if not related:
                logger.info(f"🔗 作品 {seed_illust.id} 无关联推荐，连锁结束")
                return

            from filter import ContentFilter, calculate_match_score
            import database as db_mod

            # 严禁将 profiler.stop_words（含 original/1girl/R-18 等）当黑名单传入，改用配置黑名单 + DB 实时屏蔽
            _reload_runtime_config(config)
            filter_cfg = config.get("filter", {})
            db_blocked_tags = await db_mod.get_blocked_tags()
            db_blocked_artists = {aid for aid, _ in await db_mod.get_blocked_artists()}
            merged_blacklist = list(filter_cfg.get("blacklist_tags") or []) + list(db_blocked_tags)

            c_filter = ContentFilter(
                blacklist_tags=merged_blacklist,
                blocked_artists=db_blocked_artists,
                exclude_ai=filter_cfg.get("exclude_ai", True),
                r18_mode=filter_cfg.get("r18_mode", False),
                min_create_days=filter_cfg.get("min_create_days", 0)
            )
            
            xp_profile = await db_mod.get_xp_profile()
            negative_profile = await db_mod.get_negative_profile()
            ai_cache = await db_mod.get_ai_cache_map()
            pushed_ids = await db_mod.get_pushed_ids_batch([ill.id for ill in related])
            artist_scores = await db_mod.get_artist_scores_batch([ill.user_id for ill in related])

            filtered = []
            for ill in related:
                if int(ill.id) == int(seed_illust.id):
                    continue
                if ill.id in pushed_ids:
                    logger.debug(f"🔗 作品 {ill.id} 已推送过，跳过推荐")
                    continue
                if not c_filter.check_illust(ill, ai_cache=ai_cache):
                    continue
                
                display_match, raw_match = calculate_match_score(
                    ill, xp_profile, negative_profile, ai_cache=ai_cache, return_raw=True
                )
                a_score = artist_scores.get(ill.user_id, 0.0)
                score = raw_match + 0.1 * math.tanh(a_score / 3.0)
                ill.match_score = display_match
                ill.source = "chain_related"
                filtered.append((ill, score))
            
            filtered.sort(key=lambda x: x[1], reverse=True)
            
            push_limit = config.get("feedback", {}).get("related_push_limit", 1)
            top_results = [x[0] for x in filtered[:push_limit]]
            
            if top_results:
                source_title = getattr(seed_illust, 'title', f'#{seed_illust.id}')
                message_prefix = f"🔗 连锁推荐 (源自: {source_title})"
                
                logger.info(f"🔗 连锁推送: {len(top_results)} 个关联作品")
                any_pushed = False
                first_msg_map: dict[int, int] = {}
                for n in notifiers:
                    if getattr(n, "mode", None) == "reverse" and hasattr(n, "is_connected") and not n.is_connected:
                        logger.info(f"⏭️ {type(n).__name__} 反向客户端未连接，跳过连锁推送")
                        continue
                    if hasattr(n, 'push_illusts'):
                        try:
                            sent_map = await n.push_illusts(
                                top_results,
                                message_prefix=message_prefix,
                                reply_to_message_id=parent_msg_id
                            )
                            if sent_map:
                                any_pushed = True
                                for iid, mid in sent_map.items():
                                    first_msg_map.setdefault(iid, mid)
                        except Exception as notify_err:
                            logger.error(f"连锁推送到 {type(n).__name__} 失败: {notify_err}")

                if any_pushed:
                    for ill in top_results:
                        msg_id = first_msg_map.get(ill.id)
                        await db_mod.cache_illust(
                            illust_id=ill.id,
                            tags=ill.tags,
                            user_id=ill.user_id,
                            user_name=ill.user_name,
                            source='chain_related',  # 独立来源，不污染主链路策略 D 'related'
                            chain_depth=current_depth,
                            chain_parent_id=seed_illust.id,
                            chain_msg_id=msg_id
                        )
                        await db_mod.mark_pushed(ill.id, 'chain_related')
            else:
                logger.info("🔗 关联作品过滤后为空")

        except Exception as e:
            logger.error(f"连锁推送失败: {e}")

    async def on_feedback(illust_id: int, action: str):
        """反馈回调 (优化版：动作规范化 + 幂等保护 + 缓存回退 API)"""
        normalized_action = normalize_feedback_action(action)
        if normalized_action is None:
            logger.warning(f"收到无效反馈动作: illust_id={illust_id}, action={action}")
            return

        illust = None
        
        # 1. 尝试从缓存获取
        cached = await get_cached_illust(illust_id)
        if cached:
            from pixiv_client import Illust
            from datetime import datetime
            illust = Illust(
                id=cached["id"],
                title="",
                user_id=cached.get("user_id", 0),
                user_name=cached.get("user_name", ""),
                tags=cached.get("tags", []),
                bookmark_count=0,
                view_count=0,
                page_count=1,
                image_urls=[],
                is_r18=False,
                ai_type=0,
                create_date=datetime.now()
            )
            if normalized_action == "like" and illust.user_id == 0:
                try:
                    full = await client.get_illust_detail(illust_id)
                    if full:
                        illust = full
                except Exception as e:
                    logger.warning(f"补充详情失败: {e}")
        
        # 2. 缓存未命中，回退到 API
        if not illust:
            logger.warning(f"未找到作品缓存: {illust_id}，尝试从 API 获取...")
            try:
                illust = await client.get_illust_detail(illust_id)
                if illust:
                    await cache_illust(illust.id, illust.tags, illust.user_id, illust.user_name)
                    logger.info(f"API 获取成功并已缓存: {illust.title}")
            except Exception as e:
                logger.error(f"API 回退获取失败: {e}")
        
        if not illust:
            logger.error(f"无法获取作品信息: {illust_id}，反馈处理中止")
            return

        # 3. 执行核心反馈逻辑（含幂等检查、持久化增量、画师分与 MAB 正反馈更新）
        fb_result = await profiler.apply_feedback(
            illust=illust,
            action=normalized_action,
            config=config.get("feedback", {}),
            update_mab=True
        )
        if not fb_result.get("applied"):
            logger.info(f"重复反馈已幂等跳过: illust_id={illust_id}, action={normalized_action}")
            return

        suggested_block_tag = fb_result.get("suggested_block_tag")
        if suggested_block_tag:
            sb_cnt = fb_result.get("suggested_block_count")
            sb_thr = fb_result.get("suggested_block_threshold")
            detail_suffix = (
                f"（累计踩 {sb_cnt} 次 / 容忍阈值 {sb_thr}）"
                if sb_cnt and sb_thr
                else "已达阈值"
            )
            plain_msg = (
                f"🚫 标签 #{suggested_block_tag} 不喜欢{detail_suffix}，是否屏蔽？\n"
                f"发送 /block {suggested_block_tag} 确认屏蔽。"
            )
            html_msg = (
                f"🚫 标签 <code>{html.escape(str(suggested_block_tag))}</code> "
                f"不喜欢{html.escape(detail_suffix)}，是否加入屏蔽列表？"
            )
            await _safe_send_text(
                notifiers,
                plain_msg,
                html_msg=html_msg,
                buttons_builder=lambda n, tag=suggested_block_tag: (
                    n.build_block_tag_buttons(tag) if hasattr(n, "build_block_tag_buttons") else None
                ),
            )
        
        # 如果是"喜欢"，同步添加到 Pixiv 收藏并触发连锁反应
        if normalized_action == "like":
            try:
                await sync_client.add_bookmark(illust_id)
                
                # === Chain Reaction Logic (Per-Image Depth) ===
                if "related" in config.get("strategies", ["related"]):
                    max_depth = config.get("feedback", {}).get("max_chain_depth", 3)
                    
                    chain_depth = cached.get("chain_depth", 0) if cached else 0
                    chain_msg_id = cached.get("chain_msg_id") if cached else None
                    
                    if chain_msg_id is None:
                        for n in notifiers:
                            if hasattr(n, '_message_illust_map'):
                                for msg_id, ill_id in n._message_illust_map.items():
                                    if ill_id == illust_id:
                                        chain_msg_id = msg_id
                                        break
                            if chain_msg_id:
                                break
                    
                    next_depth = chain_depth + 1
                    if next_depth <= max_depth:
                        logger.info(f"🔗 触发连锁 (当前深度={chain_depth}, 下一层={next_depth})")
                        asyncio.create_task(push_related_task(
                            illust, 
                            parent_msg_id=chain_msg_id,
                            current_depth=next_depth
                        ))
                    else:
                        logger.info(f"🔗 作品 {illust_id} 连锁深度已达上限 ({chain_depth}/{max_depth})，跳过")
                    
            except Exception as e:
                logger.error(f"同步收藏/连锁处理失败: {e}")
        
        logger.info(f"反馈处理完成: illust_id={illust_id}, action={normalized_action}")
            
    async def on_action(action: str, data: any):
        """通用动作回调"""
        if action == "retry_ai":
            error_id = int(data)
            logger.info(f"收到重试请求: error_id={error_id}")
            
            try:
                from database import get_ai_error, update_ai_error_status
                import json
                
                error_record = await get_ai_error(error_id)
                if not error_record:
                    logger.error("错误记录不存在")
                    return
                
                if error_record["status"] == "resolved":
                    logger.info("该错误已修复")
                    return

                tags = json.loads(error_record["tags_content"])
                
                logger.info(f"正在重试 AI 处理 {len(tags)} 个标签...")
                valid, mapping = await profiler.ai_processor.process_tags(tags)
                
                await update_ai_error_status(error_id, "resolved")
                
                msg = f"✅ 修复成功！\n已验证 AI 配置可用。\n({len(tags)} 个标签已正确处理)"
                await _safe_send_text(notifiers, msg, first_only=True)
                
            except Exception as e:
                logger.error(f"重试失败: {e}")
        
        elif action in ("run_task", "push"):
            logger.info("🤖 收到 Bot 手动推送指令")
            asyncio.create_task(main_task(config, client, profiler, notifiers, sync_client))

        elif action == "show_schedule":
            from database import get_state
            db_cron = await get_state("schedule_cron")
            current_cron = db_cron or _get_scheduler_config(config).get("cron", "0 20 * * *")
            plain_msg = f"⏰ 当前定时计划: {current_cron}\n使用 /schedule <时间> 修改。"
            html_msg = (
                f"⏰ 当前定时计划: <code>{html.escape(str(current_cron))}</code>\n"
                f"使用 <code>/schedule &lt;时间&gt;</code> 修改。"
            )
            await _safe_send_text(notifiers, plain_msg, html_msg=html_msg, first_only=True)
             
        elif action == "update_schedule":
            schedule_str = str(data)
            logger.info(f"📅 收到调度更新请求: {schedule_str}")
            try:
                from database import set_state
                await set_state("schedule_cron", schedule_str)
                
                sched = config.get('scheduler')
                if sched is not None and hasattr(sched, 'get_jobs'):
                    for job in sched.get_jobs():
                        if job.id.startswith('push_job'):
                            sched.remove_job(job.id)
                    
                    cron_list = parse_cron_expressions(schedule_str)
                    for i, cron_expr in enumerate(cron_list):
                        try:
                            sched.add_job(
                                main_task, 
                                CronTrigger.from_crontab(cron_expr),
                                args=[config, client, profiler, notifiers, sync_client],
                                id=f'push_job_{i}'
                            )
                        except Exception as e:
                            logger.error(f"添加任务失败 ({cron_expr}): {e}")
                    
                    logger.info(f"✅ 调度任务已更新，共 {len(cron_list)} 个时间点")
            except Exception as e:
                logger.error(f"更新调度失败: {e}")

        elif action == "reload_config":
            if _reload_runtime_config(config):
                logger.info("♻️ 已热重载 config.yaml 运行时配置")
    
    if "telegram" in notifier_types:
        tg_cfg = notifier_cfg.get("telegram", {})
        chat_ids = tg_cfg.get("chat_ids") or tg_cfg.get("chat_id")
        if tg_cfg.get("bot_token") and chat_ids:
            notifiers.append(TelegramNotifier(
                bot_token=tg_cfg["bot_token"],
                chat_ids=chat_ids,
                client=client,
                multi_page_mode=notifier_cfg.get("multi_page_mode", "cover_link"),
                allowed_users=tg_cfg.get("allowed_users"),
                thread_id=tg_cfg.get("thread_id"),
                on_feedback=on_feedback,
                on_action=on_action,
                proxy_url=proxy_url,
                max_pages=max_pages,
                image_quality=tg_cfg.get("image_quality", 85),
                max_image_size=tg_cfg.get("max_image_size", 2000),
                topic_rules=tg_cfg.get("topic_rules"),
                topic_tag_mapping=tg_cfg.get("topic_tag_mapping"),
                batch_mode=tg_cfg.get("batch_mode", "single"),
                batch_show_title=tg_cfg.get("batch_show_title", True),
                batch_show_artist=tg_cfg.get("batch_show_artist", True),
                batch_show_tags=tg_cfg.get("batch_show_tags", True),
            ))
            logger.info("已启用 Telegram 推送")
    
    if "onebot" in notifier_types:
        ob_cfg = notifier_cfg.get("onebot", {})
        ob_mode = str(ob_cfg.get("mode", "forward")).lower().strip()
        if ob_mode == "reverse" or ob_cfg.get("ws_url"):
            ob_notifier = None
            try:
                ob_notifier = OneBotNotifier(
                    ws_url=ob_cfg.get("ws_url"),
                    mode=ob_mode,
                    reverse_config=ob_cfg.get("reverse"),
                    private_id=ob_cfg.get("private_id"),
                    group_id=ob_cfg.get("group_id"),
                    push_to_private=ob_cfg.get("push_to_private", True),
                    push_to_group=ob_cfg.get("push_to_group", False),
                    master_id=ob_cfg.get("master_id"),
                    on_feedback=on_feedback,
                    on_action=on_action,
                    client=client,
                    max_pages=max_pages,
                    proxy_url=proxy_url
                )
                if ob_mode == "reverse":
                    await ob_notifier.start_reverse_server()
                else:
                    await ob_notifier.connect()
                notifiers.append(ob_notifier)
                logger.info(f"已启用 OneBot 推送 ({ob_mode})")
            except Exception as e:
                logger.error(f"OneBot 连接失败: {e}")
                if ob_notifier:
                    await ob_notifier.close()
    
    if "astrbot" in notifier_types:
        ab_cfg = notifier_cfg.get("astrbot", {})
        if ab_cfg.get("http_url") and ab_cfg.get("unified_msg_origin"):
            from notifier.astrbot import AstrBotNotifier
            ab_notifier = AstrBotNotifier(
                http_url=ab_cfg["http_url"],
                unified_msg_origin=ab_cfg["unified_msg_origin"],
                api_key=ab_cfg.get("api_key"),
                on_feedback=on_feedback,
                on_action=on_action,
                client=client,
                max_pages=max_pages,
                image_quality=ab_cfg.get("image_quality", 85),
                max_image_size=ab_cfg.get("max_image_size", 1500)
            )
            notifiers.append(ab_notifier)
            logger.info("已启用 AstrBot 推送")
    
    return notifiers if notifiers else None


async def setup_services(config: dict):
    """初始化全局服务 (DB, Client, Profiler, Notifiers)"""
    await init_db()
    
    network_cfg = config.get("network", {})
    pixiv_cfg = config.get("pixiv", {})
    proxy_url = get_proxy_url(config)
    
    client_kwargs = {
        "requests_per_minute": network_cfg.get("requests_per_minute", 60),
        "random_delay": tuple(network_cfg.get("random_delay", [1.0, 3.0])),
        "max_concurrency": network_cfg.get("max_concurrency", 5),
        "proxy_url": proxy_url
    }
    
    main_client = PixivClient(
        refresh_token=pixiv_cfg.get("refresh_token"),
        **client_kwargs
    )
    await main_client.login()
    
    sync_token = pixiv_cfg.get("sync_token")
    if sync_token:
        sync_client = PixivClient(
            refresh_token=sync_token,
            **client_kwargs
        )
        await sync_client.login()
        logger.info("✅ 已启用同步专用 Token (sync_token)")
    else:
        sync_client = main_client
        logger.info("未配置 sync_token，收藏同步将使用主 Token")

    profiler_cfg = config.get("profiler", {})
    profiler = XPProfiler(
        client=sync_client,
        stop_words=profiler_cfg.get("stop_words"),
        discovery_rate=profiler_cfg.get("discovery_rate", 0.1),
        time_decay_days=profiler_cfg.get("time_decay_days", 180),
        ai_config=profiler_cfg.get("ai"),
        saturation_threshold=profiler_cfg.get("saturation_threshold", 0.5)
    )
    
    notifiers = await setup_notifiers(config, main_client, profiler, sync_client)
    
    return main_client, sync_client, profiler, notifiers


async def main_task(config: dict, client: PixivClient, profiler: XPProfiler, notifiers: list, sync_client: PixivClient = None):
    """
    执行一次完整的推送任务 (依赖外部服务，全程受 _task_lock 互斥保护)
    """
    if sync_client is None:
        sync_client = client
        
    if _task_lock.locked():
        logger.info("⏳ 推送任务正在运行中，本次触发已跳过")
        return
    
    async with _task_lock:
        logger.info("=== 开始推送任务 ===")
        _reload_runtime_config(config)
        # 每次任务前清空上次 AI 清洗错误队列，避免历史失败反复告警
        if hasattr(profiler, "ai_processor") and hasattr(profiler.ai_processor, "occurred_errors"):
            profiler.ai_processor.occurred_errors.clear()
        
        # 刷新 Access Token (防止长时间运行后过期)
        try:
            await client.login()
            if sync_client and sync_client is not client:
                await sync_client.login()
        except Exception as e:
            logger.warning(f"Token 刷新失败: {e}")
    
        try:
            # 1. 构建/更新 XP 画像
            profiler_cfg = config.get("profiler", {})
            pixiv_uid = config.get("pixiv", {}).get("user_id", 0)
            
            await profiler.build_profile(
                user_id=pixiv_uid,
                scan_limit=profiler_cfg.get("scan_limit", 500),
                include_private=profiler_cfg.get("include_private", True)
            )
            
            top_tags = await profiler.get_top_tags(profiler_cfg.get("top_n", 20))
            logger.info(f"Top XP Tags: {[t[0] for t in top_tags[:10]]}")
            
            import database as db_module
            xp_profile = await db_module.get_xp_profile()
            
            # 2. 获取内容
            fetcher_cfg = config.get("fetcher", {})
            
            following_ids = set()
            if pixiv_uid:
                try:
                    following_ids = await sync_client.fetch_following(user_id=pixiv_uid)
                except Exception as e:
                    logger.warning(f"获取关注列表失败: {e}")
            
            manual_subs = set(fetcher_cfg.get("subscribed_artists") or [])
            all_subs = list(following_ids | manual_subs)
            logger.info(f"有效关注画师数: {len(all_subs)} (API获取: {len(following_ids)}, 手动: {len(manual_subs)})")

            fetcher = ContentFetcher(
                client=client,
                sync_client=sync_client,
                bookmark_threshold=fetcher_cfg.get("bookmark_threshold", {"search": 1000, "subscription": 0}),
                date_range_days=fetcher_cfg.get("date_range_days", 7),
                subscribed_artists=list(manual_subs),
                discovery_rate=profiler_cfg.get("discovery_rate", 0.1),
                ranking_config=fetcher_cfg.get("ranking"),
                mab_limits=fetcher_cfg.get("mab_limits"),
                dynamic_threshold_config=fetcher_cfg.get("dynamic_threshold"),
                search_limit=fetcher_cfg.get("search_limit", 50),
                strategies=config.get("strategies"),
                user_id=pixiv_uid,
            )
            
            all_illusts = await fetcher.fetch_content(
                xp_tags=top_tags, 
                total_limit=fetcher_cfg.get("discovery_limit", 200)
            )
            logger.info(f"共获取 {len(all_illusts)} 个候选作品")
            
            # 3. 过滤与排序
            filter_cfg = config.get("filter", {})
            match_cfg = resolve_match_score_config(config)
            
            # 初始化可选的 Embedder (AI 语义匹配)
            embedder = None
            ai_cfg = config.get("ai", {})
            embedding_cfg = ai_cfg.get("embedding", {})
            if embedding_cfg.get("enabled", False):
                try:
                    from embedder import Embedder
                    embedder = Embedder(embedding_cfg)
                    if embedder.enabled:
                        logger.info(f"已启用 AI 语义匹配 (model={embedder.model})")
                except Exception as e:
                    logger.warning(f"Embedder 初始化失败: {e}")
            
            # 初始化可选的 AIScorer (LLM 精排)
            ai_scorer = None
            scorer_cfg = ai_cfg.get("scorer", {})
            if scorer_cfg.get("enabled", False):
                try:
                    from ai_scorer import AIScorer
                    
                    if scorer_cfg.get("use_profiler_api", True):
                        profiler_ai_cfg = config.get("profiler", {}).get("ai", {})
                        merged_cfg = {
                            "enabled": scorer_cfg.get("enabled", False),
                            "provider": scorer_cfg.get("provider") or profiler_ai_cfg.get("provider", "openai"),
                            "api_key": scorer_cfg.get("api_key") or profiler_ai_cfg.get("api_key", ""),
                            "base_url": scorer_cfg.get("base_url") or profiler_ai_cfg.get("base_url", ""),
                            "model": scorer_cfg.get("model") or profiler_ai_cfg.get("model", "gpt-4o-mini"),
                            "max_candidates": scorer_cfg.get("max_candidates", 50),
                            "score_weight": scorer_cfg.get("score_weight", 0.3),
                        }
                        ai_scorer = AIScorer(merged_cfg)
                    else:
                        ai_scorer = AIScorer(scorer_cfg)
                    
                    if ai_scorer.enabled:
                        logger.info(f"已启用 AI 精排评分 (model={ai_scorer.model})")
                except Exception as e:
                    logger.warning(f"AIScorer 初始化失败: {e}")
            
            content_filter = ContentFilter(
                blacklist_tags=filter_cfg.get("blacklist_tags"),
                blocked_artists=profiler._blocked_artist_ids,
                daily_limit=filter_cfg.get("daily_limit", 20),
                exclude_ai=filter_cfg.get("exclude_ai", True),
                min_match_score=match_cfg.get("min_threshold", 0.0),
                match_weight=match_cfg.get("weight_in_sort", 0.5),
                max_per_artist=filter_cfg.get("max_per_artist", 3),
                subscribed_artists=all_subs,
                artist_boost=filter_cfg.get("artist_boost", 0.3),
                min_create_days=filter_cfg.get("min_create_days", 0),
                r18_mode=filter_cfg.get("r18_mode", False),
                author_diversity=filter_cfg.get("author_diversity"),
                source_boost=filter_cfg.get("source_boost"),
                embedder=embedder,
                ai_scorer=ai_scorer,
                shuffle_factor=filter_cfg.get("shuffle_factor", 0.0),
                exploration_ratio=filter_cfg.get("exploration_ratio", 0.0)
            )
            
            filtered = await content_filter.filter(all_illusts, xp_profile=xp_profile, user_id=pixiv_uid)
            logger.info(f"过滤后 {len(filtered)} 个作品")
            
            # 4. 推送
            if notifiers and filtered:
                try:
                    for illust in filtered:
                        await cache_illust(illust.id, illust.tags, illust.user_id, illust.user_name, source=illust.source)
                    
                    all_sent_ids = set()
                    recorded_ids: set[int] = set()
                    filtered_map = {ill.id: ill for ill in filtered}

                    async def _record_sent_item(pid: int, msg_id: int | None = None):
                        """每成功推送一张图立即落盘 push_history / MAB 曝光 / chain_msg_id，防止中途重启重复推送或连锁回复丢失"""
                        if pid not in recorded_ids and pid in filtered_map:
                            recorded_ids.add(pid)
                            illust = filtered_map[pid]
                            source = getattr(illust, 'source', 'unknown')
                            await mark_pushed(pid, source)
                            if source in ['xp_search', 'subscription', 'ranking', 'related', 'engagement_artists']:
                                await db_module.update_strategy_stats(source, is_success=False)
                        if msg_id is not None:
                            await db_module.set_chain_meta(pid, chain_depth=0, chain_msg_id=msg_id)

                    async def _on_item_sent(illust, msg_id: int | None = None):
                        try:
                            await _record_sent_item(illust.id, msg_id=msg_id)
                        except Exception as e:
                            logger.warning(f"即时记录推送状态失败 ({illust.id}): {e}")

                    async def _dispatch_notifier(notifier):
                        if getattr(notifier, "mode", None) == "reverse" and hasattr(notifier, "is_connected") and not notifier.is_connected:
                            logger.info(f"⏭️ {type(notifier).__name__} 反向客户端未连接，跳过本次推送")
                            return []
                        try:
                            if _supports_kwarg(notifier.send, "on_item_sent"):
                                return await notifier.send(filtered, on_item_sent=_on_item_sent)
                            return await notifier.send(filtered)
                        except Exception as e:
                            logger.error(f"推送器 {type(notifier).__name__} 发送失败: {e}")
                            return []

                    dispatch_results = await asyncio.gather(*(_dispatch_notifier(n) for n in notifiers))
                    for sent_ids in dispatch_results:
                        if sent_ids:
                            all_sent_ids.update(sent_ids)
                    
                    if all_sent_ids:
                        # 兜底补齐未通过 on_item_sent 回调上报的渠道（如 OneBot / Telegraph 批量模式）
                        for pid in all_sent_ids:
                            if pid not in recorded_ids:
                                await _record_sent_item(pid)
                        
                        for notifier in notifiers:
                            if hasattr(notifier, '_message_illust_map'):
                                for msg_id, illust_id in notifier._message_illust_map.items():
                                    if illust_id in all_sent_ids:
                                        await db_module.set_chain_meta(illust_id, chain_depth=0, chain_msg_id=msg_id)
                                
                        logger.info(f"推送完成: {len(all_sent_ids)}/{len(filtered)} 个作品成功")
                    else:
                        logger.error("没有任何作品被成功推送")
                        
                    # 5. AI 错误报警
                    ai_errors = profiler.ai_processor.occurred_errors
                    if ai_errors:
                        err_count = len(ai_errors)
                        err_id = ai_errors[0]
                        msg = f"⚠️ 警告：本次任务有 {err_count} 批 Tag AI 优化失败。\n已自动记录并降级处理。"
                        buttons = [("🔄 重试修复", f"retry_ai:{err_id}")]
                        logger.warning(f"AI 优化失败 {err_count} 次，发送警告")
                        await _safe_send_text(notifiers, msg, buttons=buttons)
                except Exception as e:
                    logger.error(f"推送过程出错: {e}")
            elif not filtered:
                logger.info("无新作品可推送")
            else:
                logger.warning("未配置推送器")
            
        except Exception as e:
            logger.error(f"任务执行出错: {e}", exc_info=True)
        
        logger.info("=== 推送任务结束 ===")


async def run_once(config: dict):
    """立即执行一次"""
    main_client, sync_client, profiler, notifiers = await setup_services(config)
    
    # 即使是 Run Once，如果用于测试，可能也需要 Feedback?
    # 但 cli --once 通常是脚本调用，跑完即走。
    # 这里我们还是启动监听 (如果是 Test 模式也许不需要?)
    # 如果是 --test, 我们不启动监听? 
    # 如果用户想测试反馈，OneBot/TG 需要跑。
    # 但 script ends immediately. Feedback needs loop.
    # 所以 --once 真的就是 "Fire and Forget".
    
    try:
        await main_task(config, main_client, profiler, notifiers, sync_client)
    finally:
        await main_client.close()
        # 如果 sync_client 是独立实例，也需要关闭
        if sync_client is not main_client:
            await sync_client.close()
        for n in (notifiers or []):
            if hasattr(n, 'close'): 
                try: 
                    await n.close() 
                except: 
                    pass

async def daily_report_task(config: dict, notifiers: list, profiler=None):
    """每日维护任务：生成日报 + 数据清理 + AI 标签刷新
    
    设计原则：
    - 每个步骤独立 try/except，即使某一步失败，其他步骤仍可继续
    - 网络相关操作（AI、发送）使用 retry_async 自动重试
    """
    logger.info("📊 开始执行每日维护任务...")
    
    maintenance_summary = []
    plain_lines = ["📊 每日 XP 日报\n"]
    html_lines = ["📊 <b>每日 XP 日报</b>\n"]
    
    # ========== 1. 生成日报 (Top Tags + MAB Stats) ==========
    try:
        from database import get_top_xp_tags, get_all_strategy_stats
        
        top_tags = await get_top_xp_tags(10)
        stats = await get_all_strategy_stats()
        
        if top_tags:
            plain_lines.append("🎯 Top 10 XP 标签")
            html_lines.append("🎯 <b>Top 10 XP 标签</b>")
            for i, (tag, weight) in enumerate(top_tags[:10], 1):
                plain_lines.append(f"  {i}. {tag} ({weight:.1f})")
                html_lines.append(f"  {i}. <code>{html.escape(str(tag))}</code> ({weight:.1f})")
            plain_lines.append("")
            html_lines.append("")
        
        if stats:
            plain_lines.append("📈 MAB 策略表现")
            html_lines.append("📈 <b>MAB 策略表现</b>")
            strategy_names = {
                "search": "XP搜索",
                "xp_search": "XP搜索",
                "subscription": "订阅",
                "ranking": "排行榜",
                "related": "关联推荐",
                "engagement_artists": "互动画师",
                "chain_related": "连锁推荐",
            }
            for strategy, data in stats.items():
                name = strategy_names.get(strategy, strategy)
                rate_pct = data["rate"] * 100
                plain_lines.append(f"  • {name}: {data['success']}/{data['total']} ({rate_pct:.1f}%)")
                html_lines.append(
                    f"  • <b>{html.escape(str(name))}</b>: {data['success']}/{data['total']} ({rate_pct:.1f}%)"
                )
    except Exception as e:
        logger.error(f"生成日报统计失败: {e}")
        maintenance_summary.append(f"⚠️ 日报统计失败: {e}")

    # ========== 2~5. 写操作受 _task_lock 保护，避免与 main_task 并发竞争 AI 缓存与数据库 ==========
    async with _task_lock:
        # 2. 同步屏蔽标签到 XP 画像与反馈增量表
        try:
            from database import sync_blocked_tags_to_xp
            blocked_removed = await sync_blocked_tags_to_xp()
            if blocked_removed > 0:
                maintenance_summary.append(f"🚫 从画像中移除 {blocked_removed} 个已屏蔽标签")
                logger.info(f"已从 XP 画像中移除 {blocked_removed} 个屏蔽标签")
        except Exception as e:
            logger.error(f"同步屏蔽标签失败: {e}")
            maintenance_summary.append(f"⚠️ 同步屏蔽标签失败: {e}")
        
        # 3. AI 标签增量处理 (带重试)
        if profiler and hasattr(profiler, 'ai_processor') and profiler.ai_processor.enabled:
            try:
                from database import get_uncached_tags
                uncached_tags = await get_uncached_tags(limit=200)
                if uncached_tags:
                    logger.info(f"发现 {len(uncached_tags)} 个未处理标签，启动 AI 清洗...")
                    
                    async def _ai_process():
                        return await profiler.ai_processor.process_tags(uncached_tags)
                    
                    result = await retry_async(_ai_process, max_retries=3, delay=10.0)
                    if result:
                        valid_tags, mapping = result
                        maintenance_summary.append(f"🤖 AI 清洗 {len(uncached_tags)} 个标签 → {len(valid_tags)} 个有效")
                        logger.info(f"AI 清洗完成: {len(valid_tags)}/{len(uncached_tags)} 有效")
                    else:
                        maintenance_summary.append("⚠️ AI 清洗失败 (已重试)")
            except Exception as e:
                logger.error(f"AI 清洗失败: {e}")
                maintenance_summary.append(f"⚠️ AI 清洗失败: {e}")
        
        # 4. 清理旧推送历史（默认保留 365 天防止老神图重复推送）
        history_days = int(_get_scheduler_config(config).get("history_retention_days", 365))
        try:
            from database import cleanup_old_sent_history
            old_removed = await cleanup_old_sent_history(days=history_days)
            if old_removed > 0:
                maintenance_summary.append(f"🗑️ 清理 {old_removed} 条过期推送记录 ({history_days}天前)")
                logger.info(f"已清理 {old_removed} 条 {history_days} 天前的推送历史")
        except Exception as e:
            logger.error(f"清理推送历史失败: {e}")
            maintenance_summary.append(f"⚠️ 清理推送历史失败: {e}")
        
        # 5. 清理旧作品缓存（保留仍有 feedback 关联的作品，保护策略 E）
        try:
            from database import cleanup_old_illust_cache
            cache_removed = await cleanup_old_illust_cache(days=60)
            if cache_removed > 0:
                maintenance_summary.append(f"🗑️ 清理 {cache_removed} 条过期作品缓存")
                logger.info(f"已清理 {cache_removed} 条 60 天前的作品缓存")
        except Exception as e:
            logger.error(f"清理作品缓存失败: {e}")
            maintenance_summary.append(f"⚠️ 清理作品缓存失败: {e}")

        # 5.1 清理过期 Embedding 与 Telegraph 批量映射
        try:
            from database import cleanup_old_embeddings, cleanup_old_batch_mappings
            emb_removed = await cleanup_old_embeddings(days=60)
            batch_removed = await cleanup_old_batch_mappings(days=7)
            if emb_removed > 0 or batch_removed > 0:
                maintenance_summary.append(
                    f"🧹 清理 {emb_removed} 条旧向量缓存 / {batch_removed} 条旧批量映射"
                )
        except Exception as e:
            logger.error(f"清理向量/批量映射缓存失败: {e}")

        # 5.2 非平稳 MAB 滑动窗口衰减（防止陈旧历史固化策略配额）
        try:
            from database import decay_strategy_stats
            decayed_cnt = await decay_strategy_stats(max_total=200, decay_factor=0.9)
            if decayed_cnt > 0:
                maintenance_summary.append(f"📉 MAB 滑动窗口衰减 {decayed_cnt} 个策略统计")
                logger.info(f"已对 {decayed_cnt} 个策略执行 MAB 滑动窗口衰减")
        except Exception as e:
            logger.error(f"MAB 统计衰减失败: {e}")
    
    # ========== 6. 添加维护摘要到日报 ==========
    if maintenance_summary:
        plain_lines.append("")
        plain_lines.append("🛠️ 维护记录")
        html_lines.append("")
        html_lines.append("🛠️ <b>维护记录</b>")
        for item in maintenance_summary:
            plain_lines.append(f"  {item}")
            html_lines.append(f"  {html.escape(str(item))}")
    
    report_plain = "\n".join(plain_lines)
    report_html = "\n".join(html_lines)
    
    # ========== 7. 发送日报 (带重试) ==========
    async def _send_report():
        sent = await _safe_send_text(notifiers, report_plain, html_msg=report_html)
        if not sent:
            raise RuntimeError("没有可用推送渠道成功发送日报")
        return True
    
    result = await retry_async(_send_report, max_retries=5, delay=30.0, backoff=2.0)
    if not result:
        logger.error("发送日报最终失败")
    
    logger.info("✅ 每日维护任务完成")


async def run_scheduler(config: dict, run_immediately: bool = False):
    """启动调度器 (Daemon Mode)"""
    main_client, sync_client, profiler, notifiers = await setup_services(config)
    
    if notifiers:
        for n in notifiers:
            if isinstance(n, TelegramNotifier):
                 await n.start_polling()
            elif isinstance(n, OneBotNotifier):
                 asyncio.create_task(n.start_listening())
    
    if run_immediately:
        logger.info("🚀 正在立即执行首次任务...")
        asyncio.create_task(main_task(config, main_client, profiler, notifiers, sync_client))

    scheduler = AsyncIOScheduler()
    raw_sched = config.get("scheduler", {})
    scheduler_cfg = dict(raw_sched) if isinstance(raw_sched, dict) else {}
    coalesce = scheduler_cfg.get("coalesce", True)
    
    from database import get_state
    db_cron = await get_state("schedule_cron")
    config_cron = scheduler_cfg.get("cron", "0 20 * * *")
    
    schedule_str = db_cron if db_cron else config_cron
    config['scheduler_config'] = scheduler_cfg
    config['scheduler'] = scheduler
    
    cron_list = parse_cron_expressions(schedule_str)
    logger.info(f"解析定时任务表达式: {cron_list}")
    
    for i, cron_expr in enumerate(cron_list):
        try:
            scheduler.add_job(
                main_task, 
                CronTrigger.from_crontab(cron_expr),
                args=[config, main_client, profiler, notifiers, sync_client],
                id=f'push_job_{i}',
                coalesce=coalesce,
                misfire_grace_time=3600
            )
            logger.info(f"已添加定时任务 #{i+1}: {cron_expr}")
        except Exception as e:
            logger.error(f"添加定时任务失败 ({cron_expr}): {e}")
    
    daily_cron = scheduler_cfg.get("daily_report_cron", "0 0 * * *")
    try:
        scheduler.add_job(
            daily_report_task,
            CronTrigger.from_crontab(daily_cron),
            args=[config, notifiers, profiler],
            id='daily_report_job',
            coalesce=True,
            misfire_grace_time=3600
        )
        logger.info(f"已添加每日维护任务: {daily_cron}")
    except Exception as e:
        logger.error(f"添加每日维护任务失败: {e}")
    
    scheduler.start()
    logger.info(f"调度器已启动，共 {len(cron_list)} 个推送任务 + 1 个每日维护任务")
    
    try:
        while True:
            await asyncio.sleep(1800)  # 每 30 分钟检查一次
            
            for n in (notifiers or []):
                if isinstance(n, TelegramNotifier):
                    need_restart = False
                    
                    if not n._app or not n._app.updater or not n._app.updater.running:
                        logger.warning("Telegram updater 未运行，需要重启...")
                        need_restart = True
                    else:
                        try:
                            await n._app.bot.get_me()
                            logger.debug("Telegram 连接健康检查通过")
                        except Exception as e:
                            logger.warning(f"Telegram 健康检查失败: {e}，需要重启轮询...")
                            need_restart = True
                    
                    if need_restart:
                        try:
                            await n.stop_polling()
                            await asyncio.sleep(5)
                            await n.start_polling()
                            logger.info("✅ Telegram 轮询已重启")
                        except Exception as restart_err:
                            logger.error(f"重启 Telegram 轮询失败: {restart_err}")
    except (KeyboardInterrupt, SystemExit):
        scheduler.shutdown()
    finally:
        await main_client.close()
        if sync_client is not main_client:
            await sync_client.close()
        for n in (notifiers or []):
            if hasattr(n, 'close'): 
                try:
                    await n.close()
                except Exception:
                    pass


def main():
    """CLI 入口"""
    parser = argparse.ArgumentParser(description="Pixiv-XP-Pusher")
    parser.add_argument("--once", action="store_true", help="立即执行一次并退出")
    parser.add_argument("--now", action="store_true", help="启动时立即执行一次，然后保持后台运行（调度模式）")
    parser.add_argument("--reset-xp", action="store_true", help="重置 XP 数据")
    parser.add_argument("--test", action="store_true", help="快速测试模式")
    parser.add_argument("--config", type=str, default=str(CONFIG_PATH), help="配置文件路径")
    args = parser.parse_args()
    
    setup_logging()
    
    if args.reset_xp:
        from database import reset_xp_data, init_db
        logger.info("正在清除 XP 数据...")
        asyncio.run(init_db())
        asyncio.run(reset_xp_data())
        logger.info("✅ XP 数据已清除。")
        return
    
    config = load_config(Path(args.config))
    
    # 测试模式 override
    if args.test:
        logger.info("🔧 启用测试模式：参数最小化")
        config.setdefault("profiler", {})["scan_limit"] = 10
        config["profiler"]["discovery_rate"] = 0
        config.setdefault("fetcher", {})["bookmark_threshold"] = {"search": 0, "subscription": 0}
        config["fetcher"]["discovery_limit"] = 1
        config["fetcher"]["ranking"] = {"enabled": True, "modes": ["day"], "limit": 1}
        args.once = True
    
    if args.once:
        asyncio.run(run_once(config))
    else:
        asyncio.run(run_scheduler(config, run_immediately=args.now))


if __name__ == "__main__":
    main()
