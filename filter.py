"""
内容过滤模块
去重、黑名单、质量过滤、匹配度评分与排序管道
"""
import hashlib
import logging
import math
import random
from datetime import datetime, timedelta
from typing import Optional

from pixiv_client import Illust
import database as db
from utils import normalize_tag, resolve_tag_with_cache

logger = logging.getLogger(__name__)


def _scale_positive_only(score: float, multiplier: float) -> float:
    """
    仅对正向得分应用乘性缩放，负向压制保持原值：
    避免负分乘以 <1 的衰减系数后反而数值变大（反向提权），同时保留负向排序区分度。
    """
    return max(0.0, score) * multiplier + min(0.0, score)


def calculate_match_score(
    illust: Illust,
    xp_profile: dict[str, float],
    negative_profile: Optional[dict[str, float]] = None,
    ai_cache: Optional[dict[str, str | None]] = None,
    return_raw: bool = False,
):
    """
    计算作品与 XP 画像的匹配度（单调递增饱和版）

    算法:
    1. 结合 normalize_tag 与 ai_tag_cache 将原始标签映射到标准 Tag，跳过 AI 过滤的无意义词，并按标准 Tag 去重；
    2. 正向参考尺度 W_ref 取 xp_profile 正向权重 Top 10 的均值，避免全体分位数过小导致过饱和或除零；
    3. 正向分采用单调饱和曲线: pos_score = 1 - exp(-0.7 * sum(w_t / W_ref))，彻底消除“多命中反而稀释降分”；
    4. 负向惩罚使用独立参考尺度 W_neg = 1.0: neg_penalty = 0.6 * (1 - exp(-0.7 * sum(neg_w)))；
    5. raw_match = pos_score - neg_penalty（保留未截断负向压制供排序区分），
       display_match = clamp(raw_match, 0.0, 1.0)（供展示与阈值过滤）。

    Returns:
        return_raw=False: display_match (0.0 ~ 1.0)
        return_raw=True:  (display_match, raw_match)
    """
    if not illust.tags:
        return (0.0, 0.0) if return_raw else 0.0

    # 构建正向参考尺度 W_ref（Top 10 正权重均值）与无歧义裸名索引（如 suzuran -> suzuran_(arknights)）
    pos_weights = sorted((float(w) for w in (xp_profile or {}).values() if float(w) > 0), reverse=True)
    if pos_weights:
        top_k = pos_weights[:10]
        w_ref = max(sum(top_k) / len(top_k), 1e-6)
    else:
        w_ref = 1.0

    base_to_qualified: dict[str, list[str]] = {}
    if xp_profile:
        for k in xp_profile:
            if "_(" in k and k.endswith(")"):
                b = k.split("_(", 1)[0]
                if len(b) >= 3:
                    base_to_qualified.setdefault(b, []).append(k)
    unique_base_map = {b: ks[0] for b, ks in base_to_qualified.items() if len(ks) == 1}

    pos_strength = 0.0
    neg_strength = 0.0
    seen_pos: set[str] = set()
    seen_neg: set[str] = set()

    for tag in illust.tags:
        if not tag:
            continue
        resolved = resolve_tag_with_cache(tag, ai_cache)
        normalized = normalize_tag(tag)
        raw_lower = tag.strip().lower()

        # 若 AI 明确判为无意义（resolved is None），跳过正向匹配
        if resolved is not None and xp_profile:
            matched_key = None
            weight = 0.0
            for cand in (resolved, normalized, raw_lower):
                if cand in xp_profile:
                    matched_key = cand
                    weight = float(xp_profile[cand])
                    break
                if cand in unique_base_map:
                    q_key = unique_base_map[cand]
                    matched_key = q_key
                    weight = float(xp_profile[q_key])
                    break

            if matched_key and weight > 0 and matched_key not in seen_pos:
                seen_pos.add(matched_key)
                pos_strength += weight / w_ref

        # 负向匹配（独立参考尺度 W_neg = 1.0）
        if negative_profile:
            neg_key = None
            neg_w = 0.0
            for candidate_key in (resolved, normalized, raw_lower):
                if candidate_key and candidate_key in negative_profile:
                    val = float(negative_profile[candidate_key])
                    if val > 0:
                        neg_key = candidate_key
                        neg_w = val
                        break
            if neg_key and neg_key not in seen_neg:
                seen_neg.add(neg_key)
                neg_strength += neg_w

    pos_score = 1.0 - math.exp(-0.45 * pos_strength) if pos_strength > 0 else 0.0
    neg_penalty = 0.6 * (1.0 - math.exp(-0.7 * neg_strength)) if neg_strength > 0 else 0.0

    raw_match = pos_score - neg_penalty
    display_match = max(0.0, min(1.0, raw_match))

    if return_raw:
        return display_match, raw_match
    return display_match


class ContentFilter:
    """内容过滤器"""
    
    def __init__(
        self,
        blacklist_tags: Optional[list[str]] = None,
        blocked_artists: Optional[set[int] | list[int]] = None,
        daily_limit: int = 20,
        exclude_ai: bool = True,
        min_match_score: float = 0.0,
        match_weight: float = 0.5,
        max_per_artist: int = 3,
        subscribed_artists: Optional[list[int]] = None,  # 关注的画师 ID
        artist_boost: float = 0.3,  # 关注画师的匹配度加成
        min_create_days: int = 0,  # 过滤 N 天前的老图 (0=不过滤)
        r18_mode: bool = False,  # 涩涩模式：只推送 R-18
        # === 借鉴 X 算法的增强选项 ===
        author_diversity: Optional[dict] = None,  # 画师多样性衰减配置
        source_boost: Optional[dict] = None,  # 来源加成配置
        embedder=None,  # 可选的 Embedder 实例 (用于语义匹配)
        ai_scorer=None,  # 可选的 AIScorer 实例 (用于 LLM 精排)
        # 多样性增强
        shuffle_factor: float = 0.0,  # 随机打散因子 (0-0.5)
        exploration_ratio: float = 0.0  # 探索比例 (0-0.5)
    ):
        self.blacklist_tags: set[str] = set()
        for t in (blacklist_tags or []):
            if not t:
                continue
            self.blacklist_tags.add(t.strip().lower())
            norm = normalize_tag(t)
            if norm:
                self.blacklist_tags.add(norm)

        self.blocked_artists: set[int] = {int(aid) for aid in (blocked_artists or []) if aid}
        self.daily_limit = daily_limit
        self.exclude_ai = exclude_ai
        self.min_match_score = min_match_score
        self.match_weight = match_weight
        self.max_per_artist = max_per_artist
        self.subscribed_artists = set(subscribed_artists or [])
        self.artist_boost = artist_boost
        self.min_create_days = min_create_days
        self.r18_mode = r18_mode
        
        # 画师多样性衰减 (借鉴 X 算法 AuthorDiversityScorer)
        # 公式: multiplier(position) = (1.0 - floor) × decay^position + floor
        diversity_cfg = author_diversity or {}
        self.diversity_enabled = diversity_cfg.get("enabled", False)
        self.diversity_decay = diversity_cfg.get("decay_factor", 0.7)
        self.diversity_floor = diversity_cfg.get("floor", 0.1)
        
        # 来源加成 (借鉴 X 算法 OON Scorer)
        self.source_boost = source_boost or {
            "xp_search": 1.0,
            "subscription": 1.1,
            "ranking": 0.9,
            "related": 1.15,
            "engagement_artists": 1.2,
        }
        
        # AI Embedding 语义匹配 (可选)
        self.embedder = embedder
        
        # AI Scorer LLM 精排 (可选)
        self.ai_scorer = ai_scorer
        
        # 多样性增强
        self.shuffle_factor = min(0.5, max(0.0, shuffle_factor))  # 限制在 0-0.5
        self.exploration_ratio = min(0.5, max(0.0, exploration_ratio))
        
        # 硬性过滤Tag
        self.blacklist_tags.update({"r-18g", "guro", "gore"})
    
    async def filter(
        self,
        illusts: list[Illust],
        xp_profile: Optional[dict[str, float]] = None,
        user_id: int = 0  # 用于 Embedding 缓存
    ) -> list[Illust]:
        """
        过滤与排序管道:
        1. 去重（已推送 + 同批次）
        2. 时间过滤（老图片）
        3. 硬性过滤（屏蔽画师、R-18G、AI、R-18模式、黑名单Tag）
        4. 内容匹配度（Tag + ai_tag_cache + 负向画像 + 可选语义匹配）与 min_match_score 过滤
        5. 关注画师加成 + 画师好感度平滑项 + 来源加成（仅缩放正分）
        6. 对数收藏热度 + 安全收藏率融合（持久化到 rank_score_map）
        6.1 AI 精排（Top-K 保序区间重映射 + 零跨度保护）
        7. AuthorDiversity 衰减（仅缩放正分） -> shuffle_factor 随机打散 -> 单画师数量上限
        8. 探索比例与每日上限（illust.match_score 仅赋纯内容匹配度 display_match）
        """
        if not illusts:
            return []
        
        # 计算时间阈值
        time_threshold = None
        if self.min_create_days > 0:
            time_threshold = datetime.now(illusts[0].create_date.tzinfo if illusts else None) - timedelta(days=self.min_create_days)
        
        # 批量预加载 DB 状态：已推送 ID、最新黑名单标签/画师、AI 标签缓存、负向画像
        all_ids = [illust.id for illust in illusts]
        pushed_ids = await db.get_pushed_ids_batch(all_ids)
        ai_cache = await db.get_ai_cache_map()
        negative_profile = await db.get_negative_profile()

        effective_blacklist = set(self.blacklist_tags)
        try:
            for bt in await db.get_blocked_tags():
                if not bt:
                    continue
                effective_blacklist.add(bt.strip().lower())
                norm_bt = normalize_tag(bt)
                if norm_bt:
                    effective_blacklist.add(norm_bt)
        except Exception as e:
            logger.warning(f"加载数据库屏蔽标签失败: {e}")

        effective_blocked_artists = set(self.blocked_artists)
        try:
            for aid, _ in await db.get_blocked_artists():
                effective_blocked_artists.add(int(aid))
        except Exception as e:
            logger.warning(f"加载数据库屏蔽画师失败: {e}")

        result = []
        filtered_by_time = 0
        seen_ids: set[int] = set()
        
        for illust in illusts:
            # 1. 去重（已推送 & 批内重复）
            if illust.id in pushed_ids or illust.id in seen_ids:
                continue
            
            # 2. 时间过滤
            if time_threshold and illust.create_date < time_threshold:
                filtered_by_time += 1
                continue

            # 3. 画师屏蔽
            if illust.user_id in effective_blocked_artists:
                continue
            
            # 4. 黑名单Tag / R-18G 排除（兼容原始、归一化与 AI 映射）
            if self._has_blacklisted_tag(illust, blacklist=effective_blacklist, ai_cache=ai_cache):
                continue
            
            # 5. AI 生成排除
            if self.exclude_ai and illust.ai_type == 2:
                continue
            
            # 6. 涩涩模式 (R-18 Mode Control)
            mode_str = str(self.r18_mode).lower()
            if mode_str in ("true", "r18_only", "pure"):
                if not illust.is_r18:
                    continue
            elif mode_str in ("safe", "18-", "clean"):
                if illust.is_r18:
                    continue
            
            seen_ids.add(illust.id)
            result.append(illust)
        
        if filtered_by_time > 0:
            logger.debug(f"过滤 {filtered_by_time} 个超过 {self.min_create_days} 天的老图")

        unique_result = result
        if not unique_result:
            logger.info("过滤后剩余 0 个作品")
            return []

        # 批量加载画师好感度分（消除 N+1）
        artist_scores = await db.get_artist_scores_batch([ill.user_id for ill in unique_result])

        # 准备语义匹配 (如果启用)
        user_embedding = None
        illust_embeddings_cache: dict[int, list[float]] = {}
        
        if self.embedder and self.embedder.enabled and xp_profile and user_id > 0:
            try:
                sorted_pos = sorted(
                    ((t, float(w)) for t, w in xp_profile.items() if float(w) > 0),
                    key=lambda x: x[1],
                    reverse=True
                )[:24]
                if sorted_pos:
                    # 稳定缓存键：v3 多兴趣中心模式，包含 model、dimensions 与 Top-24 标签权重
                    hash_payload = f"v3|clusters=4|{self.embedder.model}|{self.embedder.dimensions}|" + "|".join(
                        f"{t}:{round(w, 1)}" for t, w in sorted_pos
                    )
                    profile_hash = hashlib.md5(hash_payload.encode()).hexdigest()[:16]
                    
                    cached = await db.get_user_embedding(user_id, model=self.embedder.model)
                    if cached and cached[1] == profile_hash and cached[0]:
                        user_embedding = cached[0]
                        logger.debug("使用缓存的多兴趣中心用户 Embedding")
                    else:
                        top_tags = [t for t, _ in sorted_pos]
                        top_weights = [w for _, w in sorted_pos]
                        if hasattr(self.embedder, "embed_tag_clusters"):
                            user_embedding = await self.embedder.embed_tag_clusters(
                                top_tags, weights=top_weights, max_clusters=4
                            )
                        else:
                            user_embedding = await self.embedder.embed_tags(top_tags, weights=top_weights)
                        if user_embedding:
                            await db.save_user_embedding(user_id, user_embedding, self.embedder.model, profile_hash)
                            center_cnt = len(user_embedding) if isinstance(user_embedding[0], list) else 1
                            logger.info(f"已更新用户画像 Embedding ({center_cnt} 个兴趣中心)")
                    
                    if user_embedding:
                        illust_ids = [ill.id for ill in unique_result]
                        raw_emb_cache = await db.get_illust_embeddings_batch(illust_ids, model=self.embedder.model)
                        expected_dim = len(user_embedding[0]) if isinstance(user_embedding[0], list) else len(user_embedding)
                        illust_embeddings_cache = {
                            iid: vec for iid, vec in raw_emb_cache.items()
                            if vec and len(vec) == expected_dim
                        }
                        logger.debug(f"Embedding 缓存命中: {len(illust_embeddings_cache)}/{len(illust_ids)}")
            except Exception as e:
                logger.warning(f"语义匹配初始化失败: {e}")
                user_embedding = None

        # 批量补算缺失的作品 Embedding（先算完语义分再做 min_match_score 过滤，避免纯语义召回被提前误杀）
        if user_embedding and self.embedder:
            missing_illusts = [ill for ill in unique_result if ill.id not in illust_embeddings_cache]
            if missing_illusts:
                try:
                    texts = [", ".join(ill.tags[:10]) for ill in missing_illusts]
                    embeddings = await self.embedder.embed_batch(texts)
                    expected_dim = len(user_embedding[0]) if isinstance(user_embedding[0], list) else len(user_embedding)
                    to_save = []
                    for ill, emb in zip(missing_illusts, embeddings):
                        if emb and len(emb) == expected_dim:
                            illust_embeddings_cache[ill.id] = emb
                            to_save.append((ill.id, emb, self.embedder.model))
                    if to_save:
                        await db.save_illust_embeddings_batch(to_save)
                        logger.info(f"已缓存 {len(to_save)} 个作品 Embedding")
                except Exception as e:
                    logger.error(f"批量 Embedding 计算失败: {e}")

        # 5. 计算展示匹配度 (display_match_map) 与初始排序分 (rank_score_map)
        display_match_map: dict[int, float] = {}
        rank_score_map: dict[int, float] = {}
        scored_result: list[tuple[Illust, float]] = []

        for illust in unique_result:
            if xp_profile:
                display_tag, raw_tag = calculate_match_score(
                    illust, xp_profile, negative_profile, ai_cache=ai_cache, return_raw=True
                )
            else:
                display_tag, raw_tag = 0.0, 0.0

            # 融合语义分（若有，支持多兴趣中心最高相似度）
            display_match = display_tag
            raw_match = raw_tag
            if user_embedding and self.embedder:
                illust_emb = illust_embeddings_cache.get(illust.id)
                if illust_emb:
                    if hasattr(self.embedder, "max_cosine_similarity"):
                        similarity = self.embedder.max_cosine_similarity(user_embedding, illust_emb)
                    else:
                        similarity = self.embedder.cosine_similarity(user_embedding, illust_emb)
                    semantic_score = self.embedder.normalize_similarity(similarity)
                    sw = self.embedder.semantic_weight
                    display_match = max(0.0, min(1.0, (1.0 - sw) * display_tag + sw * semantic_score))
                    raw_match = (1.0 - sw) * raw_tag + sw * semantic_score

            # 关注画师加成（用于匹配度保底与排序）
            is_subscribed = illust.user_id in self.subscribed_artists
            if is_subscribed:
                display_match = min(1.0, display_match + self.artist_boost)
                raw_match = raw_match + self.artist_boost

            # 融合语义与关注加成后再应用 min_match_score 过滤
            if xp_profile and display_match < self.min_match_score:
                continue

            display_match_map[illust.id] = display_match

            # 画师历史好感度平滑项
            artist_score = artist_scores.get(illust.user_id, 0.0)
            artist_term = 0.1 * math.tanh(artist_score / 3.0) if artist_score != 0.0 else 0.0

            # 来源加成（仅缩放正分，保留负向压制与负画师分区分度，不反向提权）
            source = getattr(illust, 'source', 'xp_search')
            source_multiplier = float(self.source_boost.get(source, 1.0))
            base_rank = _scale_positive_only(raw_match + artist_term, source_multiplier)

            rank_score_map[illust.id] = base_rank
            scored_result.append((illust, base_rank))

        if not scored_result:
            logger.info("过滤后剩余 0 个作品")
            return []

        # 6. 热度融合：对数收藏数 + 安全收藏率（持久化写回 rank_score_map，后续步骤不再丢失）
        max_bookmark = max((ill.bookmark_count for ill, _ in scored_result), default=0)
        log_max_bookmark = math.log1p(max_bookmark) if max_bookmark > 0 else 0.0

        updated_scored: list[tuple[Illust, float]] = []
        for illust, base_rank in scored_result:
            if log_max_bookmark > 0:
                log_bm = math.log1p(max(0, illust.bookmark_count)) / log_max_bookmark
                if illust.view_count and illust.view_count > 0:
                    bm_ratio = min(1.0, (illust.bookmark_count / max(illust.view_count, 100)) / 0.15)
                    pop_score = 0.7 * log_bm + 0.3 * bm_ratio
                else:
                    pop_score = log_bm
            else:
                pop_score = 0.0

            combined = base_rank * self.match_weight + pop_score * (1.0 - self.match_weight)
            rank_score_map[illust.id] = combined
            updated_scored.append((illust, combined))

        updated_scored.sort(key=lambda x: x[1], reverse=True)
        scored_result = updated_scored
        sorted_illusts = [item[0] for item in scored_result]

        # 6.1 AI 精排 (可选) — 仅重排 Top-K 并在 [min_topk_base, max_topk_base] 内保序重映射
        if self.ai_scorer and self.ai_scorer.enabled and xp_profile:
            try:
                candidates_for_ai = sorted_illusts[:self.ai_scorer.max_candidates]
                if len(candidates_for_ai) > 5:
                    recent_likes = await db.get_recent_liked_tags(limit=5)
                    recent_dislikes = await db.get_recent_disliked_tags(limit=5)
                    
                    ai_scores = await self.ai_scorer.score_candidates(
                        candidates_for_ai,
                        xp_profile,
                        recent_likes,
                        recent_dislikes
                    )
                    
                    if ai_scores:
                        topk_base = {ill.id: rank_score_map[ill.id] for ill in candidates_for_ai}
                        blended_topk = self.ai_scorer.blend_scores(topk_base, ai_scores)

                        base_vals = list(topk_base.values())
                        blended_vals = list(blended_topk.values())
                        min_base, max_base = min(base_vals), max(base_vals)
                        min_blend, max_blend = min(blended_vals), max(blended_vals)

                        if max_blend > min_blend:
                            target_low = min_base
                            target_high = max_base if max_base > min_base else (min_base + 1e-4)
                            span_blend = max_blend - min_blend
                            span_target = target_high - target_low
                            for iid, b_val in blended_topk.items():
                                rank_score_map[iid] = target_low + ((b_val - min_blend) / span_blend) * span_target
                        else:
                            # 所有混合分相等，跳过重映射防除零
                            pass

                        scored_result = [(ill, rank_score_map[ill.id]) for ill in sorted_illusts]
                        scored_result.sort(key=lambda x: x[1], reverse=True)
                        sorted_illusts = [item[0] for item in scored_result]
                        logger.info("AI 精排已应用（Top-K 保序区间重映射）")
            except Exception as e:
                logger.warning(f"AI 精排失败: {e}")

        # 7. 多样性控制：先画师多样性衰减（仅缩放正分），再施加随机打散，最后单画师硬性上限
        if self.diversity_enabled:
            artist_position: dict[int, int] = {}
            for illust, score in scored_result:
                pos = artist_position.get(illust.user_id, 0)
                multiplier = (1.0 - self.diversity_floor) * (self.diversity_decay ** pos) + self.diversity_floor
                rank_score_map[illust.id] = _scale_positive_only(score, multiplier)
                artist_position[illust.user_id] = pos + 1
            
            scored_result = [(ill, rank_score_map[ill.id]) for ill, _ in scored_result]
            scored_result.sort(key=lambda x: x[1], reverse=True)

        # 随机打散：放在 AuthorDiversity 之后，避免次优作品被噪声抖到 pos=0 逃逸衰减
        if self.shuffle_factor > 0:
            scored_result = [
                (ill, score + random.uniform(-self.shuffle_factor, self.shuffle_factor))
                for ill, score in scored_result
            ]
            scored_result.sort(key=lambda x: x[1], reverse=True)

        sorted_illusts = [item[0] for item in scored_result]
        
        # 硬性限制每个画师的作品数，并将纯内容匹配度 display_match 赋给 illust.match_score
        artist_count: dict[int, int] = {}
        diverse_result: list[Illust] = []
        for illust in sorted_illusts:
            count = artist_count.get(illust.user_id, 0)
            if count < self.max_per_artist:
                illust.match_score = display_match_map.get(illust.id, 0.0)
                diverse_result.append(illust)
                artist_count[illust.user_id] = count + 1
        
        # 8. 探索比例与每日上限
        if self.exploration_ratio > 0 and len(diverse_result) > self.daily_limit:
            explore_count = int(self.daily_limit * self.exploration_ratio)
            main_count = self.daily_limit - explore_count
            
            main_result = diverse_result[:main_count]
            candidate_pool = diverse_result[main_count:main_count * 3]
            if len(candidate_pool) >= explore_count:
                explore_picks = random.sample(candidate_pool, explore_count)
            else:
                explore_picks = candidate_pool
            
            final_result = main_result + explore_picks
            random.shuffle(final_result)
            logger.info(f"探索推荐: 混入 {len(explore_picks)} 个潜力作品")
        else:
            final_result = diverse_result[:self.daily_limit]
        
        # 记录匹配度日志
        if xp_profile and scored_result:
            top_3 = scored_result[:3]
            log_items = [
                f"{i[0].title[:10]}(match={display_match_map.get(i[0].id, 0.0):.2f}, rank={i[1]:.2f})"
                for i in top_3
            ]
            logger.info(f"排序 Top3: {', '.join(log_items)}")
        
        logger.info(f"过滤后剩余 {len(final_result)} 个作品 (涉及 {len(artist_count)} 个画师)")
        return final_result
    
    def check_illust(
        self,
        illust: Illust,
        ai_cache: Optional[dict[str, str | None]] = None
    ) -> bool:
        """检查单个作品是否满足基本过滤条件 (Blocked Artist, Blacklist, AI, R18, Time)"""
        if not illust.id:
            return False

        if illust.user_id in self.blocked_artists:
            return False
        
        if self.min_create_days > 0:
            time_threshold = datetime.now(illust.create_date.tzinfo) - timedelta(days=self.min_create_days)
            if illust.create_date < time_threshold:
                return False

        if self._has_blacklisted_tag(illust, ai_cache=ai_cache):
            return False
            
        if self.exclude_ai and illust.ai_type == 2:
            return False
            
        mode_str = str(self.r18_mode).lower()
        if mode_str in ("true", "r18_only", "pure"):
            if not illust.is_r18:
                return False
        elif mode_str in ("safe", "18-", "clean"):
            if illust.is_r18:
                return False
            
        return True

    def _has_blacklisted_tag(
        self,
        illust: Illust,
        blacklist: Optional[set[str]] = None,
        ai_cache: Optional[dict[str, str | None]] = None
    ) -> bool:
        """检查是否包含黑名单Tag（同时匹配原始小写、normalize_tag 及 AI 归并结果）"""
        target_blacklist = blacklist if blacklist is not None else self.blacklist_tags
        for tag in illust.tags:
            if not tag:
                continue
            raw_lower = tag.strip().lower()
            if raw_lower in target_blacklist:
                return True
            norm = normalize_tag(tag)
            if norm and norm in target_blacklist:
                return True
            if ai_cache:
                resolved = resolve_tag_with_cache(tag, ai_cache)
                if resolved and resolved in target_blacklist:
                    return True
        return False
    
    async def add_to_blacklist(self, tag: str):
        """动态添加黑名单Tag"""
        self.blacklist_tags.add(tag.strip().lower())
        norm = normalize_tag(tag)
        if norm:
            self.blacklist_tags.add(norm)
        logger.info(f"Tag '{tag}' 已加入黑名单")
