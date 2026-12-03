"""
内容获取模块
多策略：XP搜索 + 画师订阅 + 排行榜 + 关联推荐 + 互动画师
"""
import asyncio
import json
import logging
import math
import random
from datetime import datetime, timedelta
from typing import Optional

from pixiv_client import Illust, PixivClient
import database as db
from filter import calculate_match_score
from utils import expand_search_query, resolve_tag_with_cache

logger = logging.getLogger(__name__)

ALL_STRATEGIES = [
    "xp_search",
    "subscription",
    "ranking",
    "related",
    "engagement_artists",
]
LEGACY_FOUR_STRATEGIES = {"xp_search", "related", "ranking", "subscription"}


class ContentFetcher:
    """内容获取器"""
    
    def __init__(
        self,
        client: PixivClient,
        bookmark_threshold: dict[str, int] = None,
        date_range_days: int = 7,
        subscribed_artists: Optional[list[int]] = None,
        discovery_rate: float = 0.1,
        ranking_config: Optional[dict] = None,
        mab_limits: Optional[dict] = None,
        sync_client: PixivClient = None,
        dynamic_threshold_config: Optional[dict] = None,  # 动态阈值配置
        search_limit: int = 50,  # 默认搜索数量
        strategies: Optional[list[str]] = None,  # 显式启用的策略列表（None=默认全启）
        user_id: int = 0,  # 目标用户 ID（用于关联策略从收藏选种）
    ):
        self.client = client  # 主客户端 (搜索、排行榜)
        self.sync_client = sync_client or client  # 同步客户端 (订阅、关注)
        self.bookmark_threshold = bookmark_threshold or {"search": 1000, "subscription": 0}
        self.date_range_days = date_range_days
        self.subscribed_artists = subscribed_artists or []
        self.discovery_rate = discovery_rate
        self.mab_limits = mab_limits or {"min_quota": 0.1, "max_quota": 0.6}
        self.configured_strategies = list(strategies) if strategies is not None else None
        self.user_id = user_id
        
        # 排行榜配置
        self.ranking_config = ranking_config or {}
        self.ranking_enabled = self.ranking_config.get("enabled", False)
        self.ranking_modes = self.ranking_config.get("modes", ["day"])
        self.ranking_limit = self.ranking_config.get("limit", 100)
        
        # 动态阈值配置 (冷门标签保底)
        dt_cfg = dynamic_threshold_config or {}
        self.dynamic_threshold_min = dt_cfg.get("min", 100)
        self.dynamic_threshold_rate = dt_cfg.get("rate", 0.05)
        
        # 搜索数量限制
        self.search_limit = search_limit

        # 缓存 Tag 的最高热度，避免重复查询 (Session Valid + DB TTL 7天持久化)
        self._search_max_bookmarks_cache: dict[str, int] = {}
        self._popularity_locks: dict[str, asyncio.Lock] = {}

    def _get_active_strategies(self) -> list[str]:
        """根据配置与开关计算实际生效的 MAB 策略列表"""
        if self.configured_strategies is None:
            active = list(ALL_STRATEGIES)
        else:
            seen = set()
            active = []
            for s in self.configured_strategies:
                if s in ALL_STRATEGIES and s not in seen:
                    seen.add(s)
                    active.append(s)
            if set(active) == LEGACY_FOUR_STRATEGIES:
                logger.warning(
                    "检测到 config.yaml 的 strategies 为旧版默认 4 策略（未包含 engagement_artists），"
                    "如需启用互动画师发现，请在 strategies 中手动添加 engagement_artists。"
                )

        if not self.ranking_enabled and "ranking" in active:
            active.remove("ranking")

        if not active:
            logger.warning("有效策略列表为空，兜底回退为 ['xp_search']")
            return ["xp_search"]

        return active
    
    def _adaptive_threshold(self, base: int, tag_weight: float, is_combination: bool = False) -> int:
        """
        自适应收藏阈值
        """
        multiplier = max(0.3, tag_weight)
        
        if is_combination:
            multiplier *= 0.5
        
        return max(100, int(base * multiplier))
    
    async def discover(
        self,
        xp_tags: list[tuple[str, float]],
        limit: int = 50
    ) -> list[Illust]:
        """
        策略A：基于XP的广泛搜索 (并发优化版)
        - 按配额自适应控制组合任务数与单任务抓取上限，避免无效 API 消耗
        - 按 PMI 权重无放回轮换采样 + 展开后查询去重，杜绝重复搜索
        - 多任务结果轮询交织（Round-Robin）+ 提前过滤已推送作品，保证每个组合公平贡献配额
        """
        if not xp_tags or limit <= 0:
            logger.warning("无XP标签或配额为0，跳过搜索")
            return []
        
        # 获取高权重组合 (Smart Search)
        top_pairs = await db.get_top_tag_pairs(limit=50)
        used_tags: set[tuple[str, str]] = set()
        seen_queries: set[tuple[str, str]] = set()
        
        max_combo_tasks = max(4, min(12, math.ceil(limit / 6)))
        per_pair_limit = min(self.search_limit, max(15, math.ceil(limit * 2 / max_combo_tasks)))
        
        # 按组合权重无放回采样排序，避免每次永远只跑前几个组合
        ordered_pairs: list[tuple[str, str, float]] = []
        if top_pairs:
            remaining_pairs = list(top_pairs)
            while remaining_pairs and len(ordered_pairs) < len(top_pairs):
                weights = [max(0.01, float(p[2])) for p in remaining_pairs]
                total_w = sum(weights)
                r = random.random() * total_w
                cumsum = 0.0
                pick_idx = len(remaining_pairs) - 1
                for idx, w in enumerate(weights):
                    cumsum += w
                    if r <= cumsum:
                        pick_idx = idx
                        break
                ordered_pairs.append(remaining_pairs.pop(pick_idx))

        tasks = []
        combo_count = 0
        
        for t1, t2, _ in ordered_pairs:
            if combo_count >= max_combo_tasks:
                break
            
            pair_key = tuple(sorted([t1, t2]))
            if pair_key in used_tags:
                continue
            used_tags.add(pair_key)
            
            raw_t1 = await db.get_best_search_tag(t1)
            raw_t2 = await db.get_best_search_tag(t2)
            final_q1 = self._build_query(t1, raw_t1)
            final_q2 = self._build_query(t2, raw_t2)
            
            if (
                final_q1.lower() == final_q2.lower()
                or t1.lower() in final_q2.lower()
                or t2.lower() in final_q1.lower()
            ):
                continue
            
            query_key = tuple(sorted([final_q1.lower(), final_q2.lower()]))
            if query_key in seen_queries:
                continue
            seen_queries.add(query_key)
            
            combo_count += 1
            tasks.append(self._search_pair(t1, t2, final_q1=final_q1, final_q2=final_q2, per_limit=per_pair_limit))
        
        result_groups: list[list[Illust]] = []
        if tasks:
            logger.info(f"启动 {len(tasks)} 个组合搜索任务 (每组上限 {per_pair_limit})...")
            results = await asyncio.gather(*tasks, return_exceptions=True)
            for res in results:
                if isinstance(res, list) and res:
                    result_groups.append(res)
                elif isinstance(res, Exception):
                    logger.error(f"组合搜索任务异常: {res}")

        # 轮询交织各组合结果，避免前 1~2 个组合占满全部配额导致其余组合全部丢弃
        all_illusts: list[Illust] = []
        if result_groups:
            max_len = max(len(g) for g in result_groups)
            for idx in range(max_len):
                for group in result_groups:
                    if idx < len(group):
                        all_illusts.append(group[idx])

        # 先去重并剔除已推送，判断是否需要单 Tag 补充
        raw_total = len(all_illusts)
        pushed_ids = await db.get_pushed_ids_batch([ill.id for ill in all_illusts]) if all_illusts else set()
        
        MAX_PER_ARTIST = 3
        artist_counts: dict[int, int] = {}
        seen_ids: set[int] = set()
        filtered_illusts: list[Illust] = []

        def _collect(items: list[Illust], pushed: set[int]):
            for illust in items:
                if illust.id in seen_ids or illust.id in pushed:
                    continue
                artist_id = illust.user_id
                if artist_counts.get(artist_id, 0) < MAX_PER_ARTIST:
                    seen_ids.add(illust.id)
                    filtered_illusts.append(illust)
                    artist_counts[artist_id] = artist_counts.get(artist_id, 0) + 1

        _collect(all_illusts, pushed_ids)

        # 检查新鲜候选数量是否达标，不足则补充单 Tag 搜索
        remaining = limit - len(filtered_illusts)
        if remaining > 0:
            fallback_tasks = []
            used_flat = {t for pair in used_tags for t in pair}
            sample_k = min(3, len(xp_tags))
            candidates = self._weighted_sample(xp_tags, k=min(len(xp_tags), sample_k + len(used_flat)))
            for tag in candidates:
                if len(fallback_tasks) >= 3:
                    break
                if tag in used_flat:
                    continue
                used_flat.add(tag)
                fallback_tasks.append(self._search_single(tag, max(10, remaining // 2)))
                
            if fallback_tasks:
                logger.info(f"启动 {len(fallback_tasks)} 个单Tag补充任务...")
                res_list = await asyncio.gather(*fallback_tasks, return_exceptions=True)
                extra_illusts: list[Illust] = []
                for res in res_list:
                    if isinstance(res, list):
                        extra_illusts.extend(res)
                if extra_illusts:
                    raw_total += len(extra_illusts)
                    extra_pushed = await db.get_pushed_ids_batch([ill.id for ill in extra_illusts])
                    _collect(extra_illusts, extra_pushed)
        
        logger.info(f"XP搜索获取 {len(filtered_illusts)} 个未推作品 (原始 {raw_total})")
        return filtered_illusts[:limit]

    async def _search_pair(
        self,
        t1: str,
        t2: str,
        final_q1: Optional[str] = None,
        final_q2: Optional[str] = None,
        per_limit: Optional[int] = None,
    ) -> list[Illust]:
        """单个组合搜索任务"""
        base_threshold = self.bookmark_threshold["search"]
        
        # 并发获取动态阈值
        t1_thresh, t2_thresh = await asyncio.gather(
            self._get_dynamic_threshold(t1, base_threshold),
            self._get_dynamic_threshold(t2, base_threshold)
        )
        
        # 提高组合搜索质量门槛（0.6x 且在 base >= 100 时保底 100），减少低收藏杂图
        floor_threshold = min(100, base_threshold)
        threshold = max(floor_threshold, int(min(t1_thresh, t2_thresh) * 0.6))
        
        if final_q1 is None:
            raw_t1 = await db.get_best_search_tag(t1)
            final_q1 = self._build_query(t1, raw_t1)
        if final_q2 is None:
            raw_t2 = await db.get_best_search_tag(t2)
            final_q2 = self._build_query(t2, raw_t2)
        
        return await self.client.search_illusts(
            tags=[final_q1, final_q2],
            bookmark_threshold=threshold,
            date_range_days=self.date_range_days,
            limit=per_limit if per_limit is not None else self.search_limit
        )

    async def _search_single(self, tag: str, limit: int) -> list[Illust]:
        """单个Tag搜索任务"""
        dynamic = await self._get_dynamic_threshold(tag, self.bookmark_threshold["search"])
        # 如果是单Tag搜索，也给与一定折扣(0.5)，防止动态阈值过高
        threshold = int(min(dynamic, self.bookmark_threshold["search"] * 0.5))
        
        raw_tag = await db.get_best_search_tag(tag)
        final_q = self._build_query(tag, raw_tag)
        
        return await self.client.search_illusts(
            tags=[final_q],
            bookmark_threshold=threshold,
            date_range_days=self.date_range_days,
            limit=limit
        )

    def _build_query(self, tag: str, raw_tag: str) -> str:
        base_q = expand_search_query(tag)
        if raw_tag and raw_tag.lower() != tag.lower() and raw_tag.lower() not in base_q.lower():
            if base_q.startswith("(") and base_q.endswith(")") and " OR " in base_q:
                return base_q[:-1] + f" OR {raw_tag})"
            else:
                return f"({base_q} OR {raw_tag})"
        return base_q

    async def check_subscriptions(self, limit: Optional[int] = None) -> list[Illust]:
        """
        策略B：检查订阅画师更新 + 关注者新作（优先保留手动配置的 subscribed_artists）
        使用 sync_client 进行低风险操作
        """
        all_illusts: list[Illust] = []
        seen_ids: set[int] = set()
        
        # 1. 优先检查手动配置的特定订阅画师，避免被配额截断切掉
        if self.subscribed_artists:
            since = datetime.now().astimezone() - timedelta(days=self.date_range_days)
            for artist_id in self.subscribed_artists:
                try:
                    illusts = await self.sync_client.get_user_illusts(
                        user_id=artist_id,
                        since=since,
                        limit=5
                    )
                    for illust in illusts:
                        if illust.id not in seen_ids:
                            all_illusts.append(illust)
                            seen_ids.add(illust.id)
                except Exception as e:
                    logger.error(f"获取画师 {artist_id} 作品失败: {e}")

        # 2. 获取关注者时间轴补充
        try:
            feed_limit = max(30, limit) if (limit and limit > 0) else 100
            feed_illusts = await self.sync_client.fetch_follow_latest(limit=feed_limit)
            for illust in feed_illusts:
                if illust.id not in seen_ids:
                    all_illusts.append(illust)
                    seen_ids.add(illust.id)
        except Exception as e:
            logger.error(f"获取关注时间轴失败: {e}")
        
        if all_illusts:
            pushed_ids = await db.get_pushed_ids_batch([ill.id for ill in all_illusts])
            if pushed_ids:
                all_illusts = [ill for ill in all_illusts if ill.id not in pushed_ids]

        if limit is not None and limit > 0:
            all_illusts = all_illusts[:limit]

        logger.info(f"订阅/关注更新获取 {len(all_illusts)} 个未推作品")
        return all_illusts
    
    async def fetch_ranking(self) -> list[Illust]:
        """
        策略C：排行榜抓取
        """
        if not self.ranking_enabled:
            logger.debug("排行榜功能未启用")
            return []
        
        all_illusts = []
        
        for mode in self.ranking_modes:
            try:
                illusts = await self.client.get_ranking(
                    mode=mode,
                    limit=max(1, self.ranking_limit // max(1, len(self.ranking_modes)))
                )
                all_illusts.extend(illusts)
                logger.info(f"排行榜 [{mode}] 获取 {len(illusts)} 个作品")
            except Exception as e:
                logger.error(f"获取 {mode} 排行榜失败: {e}")
        
        logger.info(f"排行榜总计获取 {len(all_illusts)} 个作品")
        return all_illusts
    
    def _weighted_sample(
        self,
        weighted_tags: list[tuple[str, float]],
        k: int
    ) -> list[str]:
        """根据权重无放回随机采样 Tag（每次采样后在剩余候选中重新归一化权重，防漏抽）"""
        if k <= 0 or not weighted_tags:
            return []
        if len(weighted_tags) <= k:
            return [t[0] for t in weighted_tags]
        
        tags = [t[0] for t in weighted_tags]
        weights = [max(0.0, float(t[1])) for t in weighted_tags]
        
        selected: list[str] = []
        available = list(range(len(tags)))
        
        for _ in range(k):
            if not available:
                break
            rem_total = sum(weights[i] for i in available)
            if rem_total <= 0:
                chosen = random.choice(available)
            else:
                r = random.random() * rem_total
                cumsum = 0.0
                chosen = available[-1]
                for i in available:
                    cumsum += weights[i]
                    if r <= cumsum:
                        chosen = i
                        break
            selected.append(tags[chosen])
            available.remove(chosen)
        
        return selected
    
    async def _resolve_popularity_probe_tag(self, tag: str) -> str:
        """解析更贴合 Pixiv 真实标签体系的探测词（优先真实高频日文原词，其次翻译主词，最后回退原标签）"""
        raw_tag = await db.get_best_search_tag(tag)
        if raw_tag and raw_tag.lower() != tag.lower() and " OR " not in raw_tag:
            return raw_tag
        expanded = expand_search_query(tag).strip("() ")
        if expanded:
            first_term = expanded.split(" OR ")[0].strip()
            if first_term:
                return first_term
        return tag

    async def _get_dynamic_threshold(self, tag: str, base: int) -> int:
        """
        基于热度的动态阈值 (Dynamic Threshold)
        - 内存缓存 + SQLite 7天持久化缓存 + 按 Tag 粒度锁消除并发惊群
        - 探测时自动转换为 Pixiv 高频日文原词，避免英文 Danbooru 标签探测返回 0 导致门槛失效
        - 严格禁用 date_desc 降级，避免把刚发布的低收藏新图写入 7 天热度缓存
        """
        if tag in self._search_max_bookmarks_cache:
            max_bookmarks = self._search_max_bookmarks_cache[tag]
        else:
            lock = self._popularity_locks.setdefault(tag, asyncio.Lock())
            async with lock:
                if tag in self._search_max_bookmarks_cache:
                    max_bookmarks = self._search_max_bookmarks_cache[tag]
                else:
                    cached_db = await db.get_tag_popularity(tag, ttl_days=7)
                    if cached_db is not None:
                        max_bookmarks = cached_db
                        self._search_max_bookmarks_cache[tag] = max_bookmarks
                    else:
                        try:
                            probe_tag = await self._resolve_popularity_probe_tag(tag)
                            top_illusts = await self.client.search_illusts(
                                tags=[probe_tag],
                                limit=1,
                                allow_date_fallback=False,
                                max_pages=1,
                            )
                            if not top_illusts and probe_tag != tag:
                                top_illusts = await self.client.search_illusts(
                                    tags=[tag],
                                    limit=1,
                                    allow_date_fallback=False,
                                    max_pages=1,
                                )
                            if top_illusts:
                                max_bookmarks = top_illusts[0].bookmark_count
                                await db.save_tag_popularity(tag, max_bookmarks)
                                self._search_max_bookmarks_cache[tag] = max_bookmarks
                            else:
                                max_bookmarks = 1000  # Fallback (不写持久化缓存)
                                self._search_max_bookmarks_cache[tag] = max_bookmarks
                        except Exception as e:
                            logger.debug(f"获取 Tag '{tag}' 热度失败: {e}")
                            max_bookmarks = 1000  # Fallback (不写持久化缓存)
                            self._search_max_bookmarks_cache[tag] = max_bookmarks

        relative_threshold = max(self.dynamic_threshold_min, int(max_bookmarks * self.dynamic_threshold_rate))
        return min(base, relative_threshold)

    async def select_strategies(self, total_limit: int) -> dict[str, int]:
        """
        MAB 策略调度 (Thompson Sampling)
        仅对实际生效的策略列表分配配额，支持边界保护与余数循环分配。
        """
        strategies = self._get_active_strategies()
        if total_limit <= 0:
            return {s: 0 for s in strategies}

        scores: dict[str, float] = {}
        effective_window = 200.0
        for strategy in strategies:
            s, total = await db.get_strategy_stats(strategy)
            s_val = max(0.0, float(s))
            total_val = max(s_val, float(total))
            f_val = max(0.0, total_val - s_val)  # 防止历史脏数据导致 Beta 参数 <= 0
            # 等效窗口归一化：保留历史胜率比例，同时防止上千样本固化 Beta 分布失去探索弹性
            if total_val > effective_window:
                scale = effective_window / total_val
                s_val *= scale
                f_val *= scale
            scores[strategy] = random.betavariate(s_val + 2.0, f_val + 2.0)
            
        total_score = sum(scores.values()) or 1.0
        ratios = {k: v / total_score for k, v in scores.items()}
        
        n = len(strategies)
        raw_min_q = float(self.mab_limits.get("min_quota", 0.1))
        raw_max_q = float(self.mab_limits.get("max_quota", 0.6))

        # 动态防御：保底总和最多占 50%，至少留 50% 给 Thompson Sampling；上限至少 1/n 防单策略丢配额
        effective_min_q = min(max(0.0, raw_min_q), 0.5 / n)
        effective_max_q = max(min(1.0, raw_max_q), 1.0 / n)

        max_allowed = max(1, int(math.ceil(total_limit * effective_max_q)))
        max_allowed = min(total_limit, max_allowed)
        min_count = min(max_allowed, int(total_limit * effective_min_q))
        if min_count * n > total_limit:
            min_count = total_limit // n

        final_quotas = {s: min_count for s in strategies}
        remaining = total_limit - min_count * n

        # 按采样分数从高到低分配目标份额
        ranked_strategies = sorted(strategies, key=lambda k: scores[k], reverse=True)
        if remaining > 0:
            for s in ranked_strategies:
                if remaining <= 0:
                    break
                current = final_quotas[s]
                target = int(total_limit * ratios[s])
                can_add = max(0, max_allowed - current)
                needed = max(0, target - current)
                actual_add = min(needed, can_add, remaining)
                final_quotas[s] += actual_add
                remaining -= actual_add

        # 余数循环分配（防漏分，带 progressed 防死循环）
        while remaining > 0:
            progressed = False
            for s in ranked_strategies:
                if remaining <= 0:
                    break
                if final_quotas[s] < max_allowed:
                    final_quotas[s] += 1
                    remaining -= 1
                    progressed = True
            if not progressed:
                break
        
        self._last_mab_scores = dict(scores)
        logger.info(f"MAB 分配: {final_quotas} (Scores: { {k: f'{v:.2f}' for k, v in scores.items()} })")
        return final_quotas

    async def discover_related(self, xp_tags: list[tuple[str, float]], limit: int = 50) -> list[Illust]:
        """
        策略D：基于关联作品 (Related Works) 的发现
        1. 按配额加权无放回选 1~4 个 Seed Tag，提升高配额时的多样性
        2. 优先从 xp_bookmarks 中选包含该 Seed Tag 的收藏作为种子，未命中回退 liked_ids / 最近收藏
        3. 调用 API 获取 Related Works，按 illust.id 去重并提前过滤已推送
        4. 使用统一 calculate_match_score (+ ai_tag_cache) 与批量画师分排序
        """
        if not xp_tags or limit <= 0:
            return []
            
        top_tags = xp_tags[:20]
        if not top_tags:
            return []
            
        if limit < 10 or len(top_tags) < 2:
            seed_count = 1
        else:
            seed_count = min(len(top_tags), 4, max(2, math.ceil(limit / 22)))
        seed_tags = self._weighted_sample(top_tags, k=seed_count)
        if not seed_tags:
            return []

        ai_cache = await db.get_ai_cache_map()
        negative_profile = await db.get_negative_profile()
        
        # 2. 找 Seed Illusts（优先匹配含 seed_tag 的收藏，去重避免重复种子）
        seed_pairs: list[tuple[int, str]] = []
        used_seed_ids: set[int] = set()
        try:
            bookmarks = await db.get_xp_bookmarks(self.user_id) if self.user_id > 0 else []
            liked_ids = list(await db.get_liked_illusts()) if not bookmarks or len(seed_tags) > 0 else []
            # 预先解析最近收藏的标签，避免多次遍历重复解析
            parsed_bookmarks: list[tuple[int, set[str]]] = []
            for row in bookmarks:
                try:
                    b_tags = json.loads(row.get("tags") or "[]")
                except Exception:
                    continue
                resolved_set = {
                    r for r in (resolve_tag_with_cache(bt, ai_cache) for bt in b_tags) if r
                }
                parsed_bookmarks.append((row["illust_id"], resolved_set))

            for seed_tag in seed_tags:
                chosen_id = None
                if parsed_bookmarks:
                    matching_ids = [
                        iid for iid, rset in parsed_bookmarks
                        if seed_tag in rset and iid not in used_seed_ids
                    ]
                    if matching_ids:
                        chosen_id = random.choice(matching_ids[:30])

                if chosen_id is None and liked_ids:
                    avail_liked = [iid for iid in liked_ids if iid not in used_seed_ids]
                    if avail_liked:
                        chosen_id = random.choice(avail_liked)

                if chosen_id is None and parsed_bookmarks:
                    avail_bm = [iid for iid, _ in parsed_bookmarks[:30] if iid not in used_seed_ids]
                    if avail_bm:
                        chosen_id = random.choice(avail_bm)

                if chosen_id is not None:
                    used_seed_ids.add(chosen_id)
                    seed_pairs.append((chosen_id, seed_tag))

            if not seed_pairs:
                return []

            seed_desc = ", ".join(f"{sid}({stag})" for sid, stag in seed_pairs)
            logger.info(f"关联策略: 选中种子作品 [{seed_desc}]")
        except Exception as e:
            logger.warning(f"关联策略选种失败: {e}")
            return []
            
        # 3. Fetch Related（多选题并发获取 + 按 ID 去重）
        per_seed_limit = max(limit, math.ceil(limit * 2 / len(seed_pairs)))
        async def _fetch_one(sid: int):
            try:
                return await self.client.get_related_illusts(sid, limit=per_seed_limit)
            except Exception as e:
                logger.error(f"获取种子 {sid} 关联作品失败: {e}")
                return []

        raw_groups = await asyncio.gather(*[_fetch_one(sid) for sid, _ in seed_pairs])
        dedup_related: list[Illust] = []
        seen_ids: set[int] = set()
        for group in raw_groups:
            for ill in (group or []):
                if ill.id not in seen_ids:
                    seen_ids.add(ill.id)
                    dedup_related.append(ill)

        if not dedup_related:
            return []

        pushed_ids = await db.get_pushed_ids_batch([ill.id for ill in dedup_related])
        fresh_related = [ill for ill in dedup_related if ill.id not in pushed_ids]
        if not fresh_related:
            return []
            
        # 4. Filter & Score（统一匹配分 + 批量画师分）
        xp_dict = dict(xp_tags)
        artist_scores = await db.get_artist_scores_batch([ill.user_id for ill in fresh_related])
        scored_candidates = []
        
        for illust in fresh_related:
            _, raw_match = calculate_match_score(
                illust, xp_dict, negative_profile, ai_cache=ai_cache, return_raw=True
            )
            a_score = artist_scores.get(illust.user_id, 0.0)
            score = raw_match + 0.1 * math.tanh(a_score / 3.0)
            scored_candidates.append((illust, score))
            
        scored_candidates.sort(key=lambda x: x[1], reverse=True)
        
        details = [f"{ill.id}({sc:.2f})" for ill, sc in scored_candidates[:5]]
        logger.info(f"关联推荐结果: {details}...")
        
        return [x[0] for x in scored_candidates[:limit]]

    async def discover_from_engaged_artists(
        self, 
        xp_tags: list[tuple[str, float]], 
        limit: int = 30
    ) -> list[Illust]:
        """
        策略E：基于互动画师的发现 (Engagement-Based Discovery)
        """
        if limit <= 0:
            return []
        try:
            top_artists = await db.get_top_engaged_artists(limit=10)
            if not top_artists:
                logger.debug("无互动画师数据，跳过策略E")
                return []
            
            logger.info(f"策略E: 发现 {len(top_artists)} 个互动画师")
            
            since = datetime.now().astimezone() - timedelta(days=self.date_range_days * 2)
            
            async def fetch_artist_works(artist_id: int, artist_name: str):
                try:
                    return await self.sync_client.get_user_illusts(
                        user_id=artist_id,
                        since=since,
                        limit=5
                    )
                except Exception as e:
                    logger.debug(f"获取画师 {artist_name}({artist_id}) 作品失败: {e}")
                    return []
            
            tasks = [fetch_artist_works(aid, aname) for aid, aname, _ in top_artists]
            results = await asyncio.gather(*tasks)

            dedup_illusts: list[Illust] = []
            seen_ids: set[int] = set()
            for group in results:
                for ill in group:
                    if ill.id not in seen_ids:
                        seen_ids.add(ill.id)
                        dedup_illusts.append(ill)
            if not dedup_illusts:
                return []

            pushed_ids = await db.get_pushed_ids_batch([ill.id for ill in dedup_illusts])
            flat_illusts = [ill for ill in dedup_illusts if ill.id not in pushed_ids]
            if not flat_illusts:
                return []
            
            xp_dict = dict(xp_tags)
            ai_cache = await db.get_ai_cache_map()
            negative_profile = await db.get_negative_profile()
            artist_scores = await db.get_artist_scores_batch([ill.user_id for ill in flat_illusts])

            scored_illusts = []
            for illust in flat_illusts:
                _, raw_match = calculate_match_score(
                    illust, xp_dict, negative_profile, ai_cache=ai_cache, return_raw=True
                )
                a_score = artist_scores.get(illust.user_id, 0.0)
                score = raw_match + 0.1 * math.tanh(a_score / 3.0)
                scored_illusts.append((illust, score))
            
            scored_illusts.sort(key=lambda x: x[1], reverse=True)
            
            result = [x[0] for x in scored_illusts[:limit]]
            logger.info(f"策略E: 获取 {len(result)} 个未推作品 (来自 {len(top_artists)} 个互动画师)")
            
            return result
            
        except Exception as e:
            logger.error(f"策略E执行失败: {e}")
            return []

    async def fetch_content(self, xp_tags: list[tuple[str, float]], total_limit: int = 200) -> list[Illust]:
        """
        统一内容获取入口 (MAB 调度 + 稀缺策略配额溢出回补)
        - Phase 1 先执行供给受限策略（subscription / engagement_artists / ranking）
        - 将 Phase 1 未用完的配额自动回补给弹性策略（xp_search / related），避免候选池缩水压缩精排空间
        """
        quotas = await self.select_strategies(total_limit)
        
        all_illusts: list[Illust] = []
        result_counts: dict[str, int] = {}

        # Phase 1: 供给受限策略（关注时间轴 / 互动画师 / 排行榜）
        phase1_tasks = []
        phase1_names = []
        if quotas.get("subscription", 0) > 0:
            phase1_tasks.append(self.check_subscriptions(limit=quotas["subscription"]))
            phase1_names.append("subscription")
        if quotas.get("ranking", 0) > 0 and self.ranking_enabled:
            phase1_tasks.append(self.fetch_ranking_with_limit(quotas["ranking"]))
            phase1_names.append("ranking")
        if quotas.get("engagement_artists", 0) > 0:
            phase1_tasks.append(self.discover_from_engaged_artists(xp_tags, limit=quotas["engagement_artists"]))
            phase1_names.append("engagement_artists")

        surplus = 0
        if phase1_tasks:
            p1_results = await asyncio.gather(*phase1_tasks, return_exceptions=True)
            for name, result in zip(phase1_names, p1_results):
                if isinstance(result, Exception):
                    logger.error(f"策略 {name} 执行异常: {result}")
                    result_counts[name] = 0
                    surplus += quotas.get(name, 0)
                    continue
                illusts = result if isinstance(result, list) else []
                for ill in illusts:
                    ill.source = name
                all_illusts.extend(illusts)
                result_counts[name] = len(illusts)
                surplus += max(0, quotas.get(name, 0) - len(illusts))

        # Phase 2: 弹性策略（xp_search / related），承接 Phase 1 溢出配额
        elastic_quotas: dict[str, int] = {}
        for s in ("xp_search", "related"):
            if quotas.get(s, 0) > 0:
                elastic_quotas[s] = quotas[s]

        if surplus > 0 and elastic_quotas:
            if "xp_search" in elastic_quotas and "related" in elastic_quotas:
                # 按当轮 MAB 分数（未记录时退回初始配额比例）按比例回补，让高转化策略真正吃到余量
                last_scores = getattr(self, "_last_mab_scores", {}) or {}
                w_rel = max(0.05, float(last_scores.get("related", elastic_quotas["related"])))
                w_xp = max(0.05, float(last_scores.get("xp_search", elastic_quotas["xp_search"])))
                rel_share = w_rel / (w_rel + w_xp)
                # 允许高表现 related 最多承接到总配额的 55%（至少保留原配额），其余给 xp_search
                related_cap = max(elastic_quotas["related"], int(round(total_limit * 0.55)))
                desired_rel_add = int(round(surplus * rel_share))
                add_related = min(surplus, max(0, related_cap - elastic_quotas["related"]), desired_rel_add)
                add_xp = surplus - add_related
                elastic_quotas["related"] += add_related
                elastic_quotas["xp_search"] += add_xp
            else:
                only_s = next(iter(elastic_quotas))
                elastic_quotas[only_s] += surplus
            logger.info(f"配额溢出回补: 供给受限策略释放 {surplus} -> 调整后弹性配额 {elastic_quotas}")

        phase2_tasks = []
        phase2_names = []
        if elastic_quotas.get("xp_search", 0) > 0:
            phase2_tasks.append(self.discover(xp_tags, limit=elastic_quotas["xp_search"]))
            phase2_names.append("xp_search")
        if elastic_quotas.get("related", 0) > 0:
            phase2_tasks.append(self.discover_related(xp_tags, limit=elastic_quotas["related"]))
            phase2_names.append("related")

        if phase2_tasks:
            p2_results = await asyncio.gather(*phase2_tasks, return_exceptions=True)
            for name, result in zip(phase2_names, p2_results):
                if isinstance(result, Exception):
                    logger.error(f"策略 {name} 执行异常: {result}")
                    result_counts[name] = 0
                    continue
                illusts = result if isinstance(result, list) else []
                for ill in illusts:
                    ill.source = name
                all_illusts.extend(illusts)
                result_counts[name] = len(illusts)
        
        counts_str = ", ".join(f"{k}={v}" for k, v in result_counts.items())
        logger.info(f"策略获取汇总: {counts_str}")
        
        return all_illusts

    async def fetch_ranking_with_limit(self, limit: int) -> list[Illust]:
        """支持自定义 Limit 的排行榜抓取（提前去重并过滤已推送作品）"""
        if not self.ranking_enabled or limit <= 0:
            return []
            
        all_illusts: list[Illust] = []
        seen_ids: set[int] = set()
        for mode in self.ranking_modes:
            try:
                # 稍微多取一点余量以便过滤已推送后仍尽量满足 limit
                mode_limit = max(3, math.ceil(limit * 1.5 / max(1, len(self.ranking_modes))))
                illusts = await self.client.get_ranking(mode=mode, limit=mode_limit)
                for ill in illusts:
                    if ill.id not in seen_ids:
                        seen_ids.add(ill.id)
                        all_illusts.append(ill)
            except Exception as e:
                logger.error(f"获取 {mode} 排行榜失败: {e}")

        if all_illusts:
            pushed_ids = await db.get_pushed_ids_batch([ill.id for ill in all_illusts])
            if pushed_ids:
                all_illusts = [ill for ill in all_illusts if ill.id not in pushed_ids]

        return all_illusts[:limit]

