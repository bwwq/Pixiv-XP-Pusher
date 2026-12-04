"""
XP 画像构建模块
分析收藏Tag，构建用户XP权重
"""
import logging
import math
import itertools
import json
import asyncio
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from typing import Optional

try:
    from openai import AsyncOpenAI
    HAS_OPENAI = True
except ImportError:
    HAS_OPENAI = False

from pixiv_client import Illust, PixivClient
import database as db
from utils import (
    retry_async,
    normalize_tag,
    resolve_tag_with_cache,
    normalize_feedback_action,
    expand_search_query,
    TAG_ALIASES,
)


logger = logging.getLogger(__name__)


class AITagProcessor:
    """AI Tag 处理器 - 过滤无意义tag和归类同义tag"""
    
    def __init__(self, config: dict):
        self.enabled = config.get("enabled", False) and HAS_OPENAI
        self.filter_meaningless = config.get("filter_meaningless", True)
        self.merge_synonyms = config.get("merge_synonyms", True)
        self.model = config.get("model", "gpt-4o-mini")
        self.batch_size = config.get("batch_size", 50)
        self.concurrency = config.get("concurrency", 3)  # 并发数
        self.pattern_users = re.compile(r"^(.*?)\d+users入り$") # 预编译正则
        
        if self.enabled:
            self.client = AsyncOpenAI(
                api_key=config.get("api_key", ""),
                base_url=config.get("base_url") or None
            )
        else:
            self.client = None
        
        # 缓存处理结果 (Tag -> CleanedTag/None)
        self._cache: dict[str, str | None] = {}
        self._cache_initialized = False
        # 记录发生的错误
        self.occurred_errors: list[int] = []
    
    def _preprocess_tags(self, tags: list[str]) -> list[str]:
        """正则预处理：去除 users入り 后缀等"""
        processed = []
        for tag in tags:
            # 1. 去除 users入り
            match = self.pattern_users.match(tag)
            if match:
                prefix = match.group(1)
                # 如果前缀非空，则使用前缀（例如 "鸣潮"）；否则保留原样
                processed.append(prefix if prefix else tag)
            else:
                processed.append(tag)
        return processed

    async def process_tags(self, tags: list[str]) -> tuple[list[str], dict[str, str]]:
        if not self.enabled or not tags:
            return tags, {}
            
        # 0. 正则预处理
        effective_tags = self._preprocess_tags(tags)
        
        # 1. 首次运行时加载 DB 缓存
        if not self._cache_initialized:
            try:
                db_cache = await db.get_ai_cache_map()
                self._cache.update(db_cache)
                self._cache_initialized = True
                logger.info(f"已加载 {len(db_cache)} 条 AI 标签缓存")
            except Exception as e:
                logger.error(f"加载 AI 缓存失败: {e}")
        
        # 2. 检查缺失 (使用预处理后的标签)
        uncached = [t for t in effective_tags if t not in self._cache]
        
        if uncached:
            # 去重
            uncached = list(set(uncached))
            logger.info(f"发现 {len(uncached)} 个新 Tag，开始 AI 处理 ({self.batch_size}/批)...")
            await self._batch_process(uncached)
        
        # 3. 应用结果
        valid_tags = []
        synonym_map = {}
        
        for i, original_tag in enumerate(tags):
            effective_tag = effective_tags[i]
            
            # 安全获取结果
            result = self._cache.get(effective_tag, effective_tag)
            
            if result is None:
                continue # meaningless
            
            # 只要结果与原始标签不同，就记录映射
            if result != original_tag:
                synonym_map[original_tag] = result
            
            valid_tags.append(result)
        
        # 去重保持顺序
        valid_tags = list(dict.fromkeys(valid_tags))
        
        return valid_tags, synonym_map

    @retry_async(max_retries=3, delay=2.0)
    async def _call_api(self, prompt: str) -> str:
        """调用AI API（流式，防止超时）"""
        response = await self.client.chat.completions.create(
            model=self.model,
            messages=[
                {"role": "system", "content": "你是一个Pixiv插画标签数据处理专家，只输出标准JSON。"},
                {"role": "user", "content": prompt}
            ],
            temperature=0.1,
            response_format={"type": "json_object"},
            stream=True  # 启用流式
        )
        
        collected_content = []
        async for chunk in response:
            if chunk.choices and chunk.choices[0].delta.content:
                collected_content.append(chunk.choices[0].delta.content)
                
        return "".join(collected_content)

    async def _batch_process(self, tags: list[str]):
        """并发批量处理Tag"""
        if not tags:
            return
        
        batches = []
        for i in range(0, len(tags), self.batch_size):
            batches.append(tags[i:i + self.batch_size])
            
        logger.info(f"队列共 {len(batches)} 个批次，并发数: {self.concurrency}")
        
        semaphore = asyncio.Semaphore(self.concurrency)
        
        async def _bounded_Process(batch):
            async with semaphore:
                await self._process_single_batch(batch)
                
        tasks = [_bounded_Process(b) for b in batches]
        await asyncio.gather(*tasks)

    async def _process_single_batch(self, tags: list[str]):
        """处理单批次并持久化"""
        prompt = self._build_prompt(tags)
        
        last_error = None
        max_logic_retries = 5
        
        for attempt in range(max_logic_retries):
            try:
                logger.info(f"🤖 正在请求 AI清洗 (尝试 {attempt+1}/{max_logic_retries})...")
                content = await self._call_api(prompt)
                
                # 清洗 Markdown
                content = content.strip()
                if content.startswith("```json"): content = content[7:]
                if content.startswith("```"): content = content[3:]
                if content.endswith("```"): content = content[:-3]
                
                # 直接解析，失败则触发外层重试
                result = json.loads(content)
    
                meaningless = set(result.get("meaningless", []))
                synonyms = result.get("synonyms", {})
                
                # 构造更新映射
                cache_update = {}
                mapping_update = {} 
                
                for tag in tags:
                    if tag in meaningless:
                        cache_update[tag] = None
                    elif tag in synonyms:
                        cleaned = synonyms[tag]
                        cache_update[tag] = cleaned
                        mapping_update[tag] = cleaned
                    else:
                        cache_update[tag] = tag
                
                # 更新内存缓存
                self._cache.update(cache_update)
                
                # 持久化到 DB
                await db.update_ai_cache(cache_update) 
                if mapping_update:
                    await db.update_tag_mapping_stats(mapping_update)
                    
                # 美化日志输出
                logger.info(f"✨ AI Batch 完成 (本批 {len(tags)} 个)")
                
                if meaningless:
                    logger.info(f"   🗑️ 过滤 {len(meaningless)} 个标签")
                if synonyms:
                    logger.info(f"   🔄 归类 {len(synonyms)} 个标签")
                
                # 成功则直接返回
                return

            except Exception as e:
                last_error = e
                # 简化报错日志
                error_msg = str(e)
                if "524" in error_msg:
                    logger.warning(f"AI API超时 (524)")
                else:
                    logger.warning(f"AI处理批次失败 (尝试 {attempt+1}): {e}")
                
                # 如果不是最后一次尝试，等待后重试
                if attempt < max_logic_retries - 1:
                    await asyncio.sleep(2)
                    continue

        # 如果所有重试都失败，执行最终的错误处理
        if last_error:
            logger.error(f"❌ AI Batch 最终失败: {last_error}")
            
            # 记录错误到数据库 (仅非超时错误)
            if "524" not in str(last_error):
                try:
                    err_id = await db.add_ai_error(tags, str(last_error))
                    self.occurred_errors.append(err_id)
                except Exception as db_e:
                    logger.error(f"记录错误日志失败: {db_e}")
            
            # 失败时保留所有tags (Fallback)
            for tag in tags:
                self._cache[tag] = tag
    
from utils import TAG_TRANSLATIONS


def _build_ai_prompt(tags: list[str]) -> str:
    """构建优化后的 AI 提示词"""
    
    # 构建完整的标准词库（供 AI 参考）
    canonical_dict = {}
    for canonical, query_str in TAG_TRANSLATIONS.items():
        aliases = [p.strip().replace("(", "").replace(")", "") for p in query_str.split(" OR ")]
        for alias in aliases:
            if alias != canonical:
                canonical_dict[alias] = canonical
    
    # 格式化词库为紧凑字符串
    dict_entries = [f"{k} → {v}" for k, v in canonical_dict.items()]
    dict_text = " | ".join(dict_entries)

    return f"""# Pixiv Tag 清洗任务

## 目标
将原始 Pixiv 标签清洗为适合用户画像分析的标准化标签。

## 已有标准词库（必须优先使用）
以下是系统已定义的标准映射，如果输入包含这些标签，**必须**使用对应的标准形式：
{dict_text}

## 规则

### 1. 过滤（放入 meaningless）
删除以下类型的标签：
- **平台/统计类**: original, pixiv, users入り, bookmark, 収藏, 仕事絵
- **创作过程类**: 落書き, 練習, WIP, sketch, doodle
- **宣传/请求类**: お仕事募集中, commission, request, follow me
- **年份/日期类**: 2024, 2023, 新年, クリスマス
- **纯数字或无意义字符** (⚠️注意：如果数字代表角色名如"37"或作品名如"1999"等，请**保留**，不要过滤)

### 2. 归一化（放入 synonyms）
将同义词映射到 **Danbooru 风格** 标准标签：
- 格式: 全小写 + 下划线 (snake_case)
- **多语言合并**: 必须将中文/日文的作品名、角色名合并为统一的英文/罗马音标签
- **优先使用上方词库中的标准形式**，如果词库中没有，再自行判断

### 3. 保留（不出现在输出中）
仅保留无法归类或无需标准化的描述性标签（且不属于同义词）：
- 独特的风格描述
- 具体的场景细节
- **注意**：如果一个标签可以被归一化（如作品名），必须归一化，**不要**保留原样！

## 输入
```json
{json.dumps(tags, ensure_ascii=False)}
```

## 输出要求
严格 JSON，无 Markdown 包裹：
```json
{{
  "meaningless": ["tag1", "tag2"],
  "synonyms": {{"原tag": "标准tag"}}
}}
```
如果某类别为空，使用空数组/对象。"""


# 将 _build_prompt 方法绑定到 AITagProcessor 类
AITagProcessor._build_prompt = lambda self, tags: _build_ai_prompt(tags)


def compute_tag_dislike_tolerance(
    base_threshold: int = 3,
    bookmark_count: int = 0,
    push_count: int = 0,
    like_count: int = 0,
    weight_ratio: float = 0.0,
) -> tuple[int, float]:
    """
    根据标签的历史出现频次（收藏 + 推送）与正向亲和度计算自适应容忍度：
    - 罕见/低频小众标签（出现次数极少）：保持严格基线阈值（默认 3 次），负向归因系数 = 1.0；
    - 高频大类/常用标签（如 genshin_impact、arknights）：按对数频次 + 点赞数动态抬高容忍阈值，
      并按 `base_threshold / effective_threshold` 缩放写入 negative_profile 的权重，避免大类因少数不喜欢作品躺枪。

    Returns:
        (effective_threshold, negative_scale)
    """
    base = max(1, int(base_threshold))
    exposure = max(0, int(bookmark_count)) + max(0, int(push_count))
    likes = max(0, int(like_count))
    wr = max(0.0, min(1.0, float(weight_ratio or 0.0)))

    freq_bonus = int(round(2.5 * math.log2(1.0 + exposure / 10.0))) if exposure > 0 else 0
    xp_bonus = int(round(wr * 6.0))
    like_bonus = min(6, likes)
    effective_threshold = base + max(freq_bonus, xp_bonus) + like_bonus
    negative_scale = base / float(effective_threshold)
    return effective_threshold, negative_scale


def compress_feedback_delta(raw_delta: float, scale: float = 2.5) -> float:
    """
    将线性累计的用户反馈增量平滑压缩到与 log1p(weighted_tf) 对齐的有界区间 (-scale, +scale)：
    - 在 0 附近导数为 1（小额赞/踩灵敏度与原始 like_boost/dislike_penalty 基本一致）；
    - 连续大量点赞平滑饱和在 +2.5，彻底消除单标签线性膨胀至 15+ 拽高 W_ref 的马太效应；
    - 实时反馈写入与 build_profile 重建共享同一函数，彻底消除重建时的锯齿跳变。
    """
    s = max(0.5, float(scale))
    return s * math.tanh(float(raw_delta or 0.0) / s)


async def process_feedback_in_db(
    illust_id: int,
    action: str | int,
    tags: Optional[list[str]] = None,
    user_id: int = 0,
    user_name: str = "",
    config: Optional[dict] = None,
    stop_words: Optional[set[str]] = None,
    update_mab: bool = False,
) -> dict:
    """
    共享的数据层反馈处理器（供 Bot 端 XPProfiler.apply_feedback 与 Web 端 /api/feedback 统一调用）。

    特性：
    1. 统一规范化动作（'1'/'like' -> 'like'，'2'/'dislike' -> 'dislike'，未知忽略）；
    2. 写入 feedback 表前做幂等检查，相同 (illust_id, action) 不重复加减权重/画师分/MAB；
    3. 写入 tag_feedback_deltas 持久化表，避免 build_profile 重建画像时清空历史反馈；
    4. 支持改主意（like <-> dislike），画师分补差值 ±2.0 避免单向漂移；
    5. 点赞自动衰减 negative_profile 与 dislike_count（回血）；点踩按出现频次自适应容忍度差异化归因，
       高频大类容忍度更高，优先对最具特异性的低频雷点标签触发推荐屏蔽。

    Returns:
        {
            "applied": bool,
            "action": str | None,
            "prev_action": str | None,
            "suggested_block_tag": str | None,
            "suggested_block_count": int | None,
            "suggested_block_threshold": int | None,
        }
    """
    normalized_action = normalize_feedback_action(action)
    if normalized_action is None:
        logger.warning(f"忽略未知反馈动作: illust_id={illust_id}, action={action}")
        return {
            "applied": False,
            "action": None,
            "prev_action": None,
            "suggested_block_tag": None,
            "suggested_block_count": None,
            "suggested_block_threshold": None,
        }

    # 1. 写入前检查幂等性
    prev_action = await db.get_feedback_action(illust_id)
    if prev_action == normalized_action:
        logger.debug(f"重复反馈已幂等忽略: illust_id={illust_id}, action={normalized_action}")
        return {
            "applied": False,
            "action": normalized_action,
            "prev_action": prev_action,
            "suggested_block_tag": None,
            "suggested_block_count": None,
            "suggested_block_threshold": None,
        }

    feedback_cfg = config or {}
    like_boost = float(feedback_cfg.get("like_boost", 0.5))
    dislike_penalty = float(feedback_cfg.get("dislike_penalty", 0.3))
    dislike_threshold = int(feedback_cfg.get("dislike_threshold", 3))

    # 若调用方未传入 tags/user_id，尝试从 illust_cache 补充
    cached = None
    if tags is None or user_id == 0:
        cached = await db.get_cached_illust(illust_id)
        if cached:
            if tags is None:
                tags = cached.get("tags", [])
            if user_id == 0:
                user_id = cached.get("user_id", 0)
            if not user_name:
                user_name = cached.get("user_name", "")

    tags = tags or []

    # 构建有效停用词集合（基础停用词 + 数据库最新手动屏蔽标签）
    effective_stop_words: set[str] = set(stop_words or ())
    try:
        for bt in await db.get_blocked_tags():
            norm_bt = normalize_tag(bt)
            if norm_bt:
                effective_stop_words.add(norm_bt)
            effective_stop_words.add(bt.lower().strip())
    except Exception as e:
        logger.warning(f"加载屏蔽标签失败: {e}")

    ai_cache = await db.get_ai_cache_map()
    profile = await db.get_xp_profile()
    max_weight = max(profile.values()) if profile else 1.0
    existing_deltas = await db.get_tag_feedback_deltas()

    # 去重映射后的有效标签，避免同一作品多个同义词重复计分
    resolved_tags: list[str] = []
    seen_tags: set[str] = set()
    for tag in tags:
        resolved = resolve_tag_with_cache(tag, ai_cache)
        if not resolved or resolved in effective_stop_words or resolved in seen_tags:
            continue
        seen_tags.add(resolved)
        resolved_tags.append(resolved)

    exposure_map: dict[str, dict[str, int]] = {}
    if normalized_action == "dislike" and resolved_tags:
        try:
            exposure_map = await db.get_tag_exposure_counts(resolved_tags, ai_cache=ai_cache)
        except Exception as e:
            logger.warning(f"获取标签曝光频次失败，退回基线容忍度: {e}")

    block_candidates: list[tuple[int, float, str, int, int]] = []

    for normalized in resolved_tags:
        if normalized_action == "like":
            old_raw = existing_deltas.get(normalized, 0.0)
            new_raw = old_raw + like_boost
            effective_step = compress_feedback_delta(new_raw) - compress_feedback_delta(old_raw)
            existing_deltas[normalized] = new_raw

            await db.adjust_tag_feedback_delta(normalized, like_boost)
            await db.adjust_tag_weight(normalized, effective_step)
            # 点赞回血：衰减已有负向画像权重并递减 dislike_count，避免高频大类长期单向累加误伤
            decay_amt = dislike_penalty if prev_action == "dislike" else like_boost * 0.5
            await db.decay_negative_weight(normalized, decay_amt)
            await db.decrement_tag_dislike(normalized, step=1)
            logger.debug(f"Tag '{normalized}' 权重 {effective_step:+.3f} (累计原始增量={new_raw:+.2f}，已回血负向记录)")

        elif normalized_action == "dislike":
            current_weight = profile.get(normalized, 0.0)
            weight_ratio = current_weight / max_weight if max_weight > 0 else 0.0
            exp_info = exposure_map.get(normalized, {})
            bm_cnt = exp_info.get("bookmarks", 0)
            push_cnt = exp_info.get("pushes", 0)
            like_cnt = exp_info.get("likes", 0)

            effective_threshold, negative_scale = compute_tag_dislike_tolerance(
                base_threshold=dislike_threshold,
                bookmark_count=bm_cnt,
                push_count=push_cnt,
                like_count=like_cnt,
                weight_ratio=weight_ratio,
            )

            adjusted_penalty = dislike_penalty * (1.0 - weight_ratio * 0.5)
            neg_penalty = adjusted_penalty * negative_scale

            old_raw = existing_deltas.get(normalized, 0.0)
            new_raw = old_raw - adjusted_penalty
            effective_step = compress_feedback_delta(new_raw) - compress_feedback_delta(old_raw)
            existing_deltas[normalized] = new_raw

            await db.adjust_tag_feedback_delta(normalized, -adjusted_penalty)
            await db.adjust_tag_weight(normalized, effective_step)
            await db.adjust_negative_weight(normalized, neg_penalty)

            count = await db.increment_tag_dislike(normalized)
            if count == effective_threshold:
                logger.info(
                    f"Tag '{normalized}' 累计否认 {count} 次，达到动态容忍阈值 {effective_threshold} "
                    f"(收藏={bm_cnt}, 推送={push_cnt}, 赞={like_cnt})，列入建议屏蔽候选"
                )
                block_candidates.append(
                    (bm_cnt + push_cnt, current_weight, normalized, count, effective_threshold)
                )
            elif count > effective_threshold:
                logger.debug(
                    f"Tag '{normalized}' 累计否认 {count} 次 (> 容忍阈值 {effective_threshold}，已提示过)"
                )
            else:
                logger.debug(
                    f"Tag '{normalized}' 权重 {effective_step:+.3f}, 负向 +{neg_penalty:.2f} "
                    f"(否认 {count}/{effective_threshold})"
                )

    suggested_block_tag = None
    suggested_block_count = None
    suggested_block_threshold = None
    if block_candidates:
        # 优先推荐曝光更低、正向权重更低（最具特异性）的标签，避免误推大类
        block_candidates.sort(key=lambda item: (item[0], item[1]))
        _exp, _w, suggested_block_tag, suggested_block_count, suggested_block_threshold = block_candidates[0]

    # 画师权重关联 (改主意时补差值 ±2.0，避免单向漂移)
    if user_id:
        try:
            if prev_action == "dislike" and normalized_action == "like":
                artist_delta = 2.0
            elif prev_action == "like" and normalized_action == "dislike":
                artist_delta = -2.0
            else:
                artist_delta = 1.0 if normalized_action == "like" else -1.0
            await db.update_artist_score(user_id, artist_delta)
            logger.debug(f"画师 {user_id} ({user_name}) 权重 {artist_delta:+.1f}")
        except Exception as e:
            logger.error(f"更新画师权重失败: {e}")

    # 可选：更新 MAB 策略正反馈（排除连锁推送 chain_related 与未知来源）
    if update_mab and normalized_action == "like" and prev_action != "like":
        try:
            source = await db.get_push_source(illust_id)
            if source and source not in ("chain_related", "unknown"):
                await db.update_strategy_stats(source, is_success=True)
                logger.info(f"MAB策略 '{source}' 获得正反馈")
        except Exception as e:
            logger.error(f"更新 MAB 策略正反馈失败: {e}")

    # 最后写入 feedback 表
    await db.record_feedback(illust_id, normalized_action)

    return {
        "applied": True,
        "action": normalized_action,
        "prev_action": prev_action,
        "suggested_block_tag": suggested_block_tag,
        "suggested_block_count": suggested_block_count,
        "suggested_block_threshold": suggested_block_threshold,
    }


class XPProfiler:
    """XP画像构建器"""
    
    def __init__(
        self,
        client: PixivClient,
        stop_words: Optional[list[str]] = None,
        discovery_rate: float = 0.1,
        time_decay_days: int = 180,
        ai_config: Optional[dict] = None,
        saturation_threshold: float = 0.5
    ):
        self.client = client
        self.discovery_rate = discovery_rate
        self.time_decay_days = time_decay_days
        self.ai_processor = AITagProcessor(ai_config or {})
        self.saturation_threshold = saturation_threshold  # 高频 Tag 软抑制阈值
        self._blocked_artist_ids: set[int] = set()  # 初始化，由 load_blacklist 填充
        
        # 添加默认停用词（归一化为小写）
        # Pixiv 常见无意义标签
        default_stop_words = [
            # 通用描述
            "original", "オリジナル", "manga", "漫画", "pixiv",
            "illustration", "イラスト", "練習", "practice",
            "落書き", "doodle", "sketch", "スケッチ",
            "drawing", "art", "artwork", "fanart", "ファンアート",
            "digital", "デジタル", "アナログ", "analog",
            
            # 分级标签
            "R-18", "R-18G", "R18", "NSFW", "SFW", "safe",
            
            # 数字/编号类
            "1000users入り", "500users入り", "100users入り", "50users入り",
            "5000users入り", "10000users入り", "users入り",
            "1000bookmarks", "500bookmarks", "100bookmarks",
            
            # 活动/比赛标签
            "コンテスト", "contest", "企画", "project",
            "お題", "リクエスト", "request", "commission",
            "落書き集", "まとめ", "詰め合わせ", "log",
            
            # 平台标签
            "twitter", "fanbox", "patreon", "skeb",
            "pixivfanbox", "fantia",
            
            # 通用形容词
            "cute", "kawaii", "かわいい", "可愛い",
            "beautiful", "綺麗", "pretty", "sexy",
            "cool", "かっこいい", "カッコイイ",
            
            # 其他无意义
            "girls", "girl", "boy", "boys", "woman", "man",
            "女の子", "男の子",
            "同人", "なにこれかわいい", "aiイラスト",
            "female", "male", "solo", "1girl", "1boy",
            "2girls", "2boys", "multiple_girls", "multiple_boys",
            "背景", "background", "風景", "landscape",
            "創作", "オリキャラ", "original_character", "oc",
            "うちの子", "看板娘", "版権", "二次創作",
            "仕事絵", "お仕事", "work",
        ]
        base_set: set[str] = set()
        for word in (stop_words or []):
            norm = normalize_tag(word)
            if norm:
                base_set.add(norm)
            base_set.add(word.lower().strip().replace(" ", "_"))
        for word in default_stop_words:
            norm = normalize_tag(word)
            if norm:
                base_set.add(norm)
            base_set.add(word.lower().replace(" ", "_"))

        # 不可变基础停用词，每次 load_blacklist 基于它重建 self.stop_words（支持 /unblock 即时生效）
        self._base_stop_words: frozenset[str] = frozenset(base_set)
        self.stop_words: set[str] = set(self._base_stop_words)
            
    async def load_blacklist(self):
        """从数据库重建黑名单 (仅包括用户手动屏蔽的，避免内存残留导致 /unblock 失效)"""
        self.stop_words = set(self._base_stop_words)
        try:
            blocked_tags = await db.get_blocked_tags()
            for tag in blocked_tags:
                norm = normalize_tag(tag)
                if norm:
                    self.stop_words.add(norm)
                self.stop_words.add(tag.lower().strip())
            
            blocked_artists = await db.get_blocked_artists()
            self._blocked_artist_ids = {artist_id for artist_id, _ in blocked_artists}
            
            logger.info(f"已加载黑名单: {len(blocked_tags)} 个手动屏蔽Tag + {len(blocked_artists)} 个屏蔽画师")
        except Exception as e:
            logger.error(f"加载黑名单失败: {e}")
            self._blocked_artist_ids = set()
    
    async def build_profile(
        self,
        user_id: int,
        scan_limit: int = 500,
        include_private: bool = False
    ) -> dict[str, float]:
        """
        扫描收藏，构建XP权重字典
        
        Args:
            user_id: 目标用户ID
            scan_limit: 扫描收藏数量
            include_private: 包含私密收藏
        
        Returns:
            {tag: weight} 权重字典
        """
        await self.load_blacklist()  # 确保加载最新黑名单
        
        # 1. 加载本地缓存 ID 与 bookmark_order 边界
        cached_rows = await db.get_xp_bookmarks(user_id)
        cached_ids = {row['illust_id'] for row in cached_rows}
        min_order, _ = await db.get_bookmark_order_bounds(user_id)
        # 全局单调顺序不变量：数值越大 = 收藏越新；向下拉取从 min_order - 1 严格递减
        tail_order_cursor = [min_order if min_order is not None else 0]
        
        # 兼容旧版单一完成标记
        legacy_sync_completed = await db.get_state(f"sync_completed_{user_id}") == "true"
        
        def get_cursor_key(is_private: bool) -> str:
            suffix = "private" if is_private else "public"
            return f"resume_cursor_{user_id}_{suffix}"

        def get_sync_key(is_private: bool) -> str:
            suffix = "private" if is_private else "public"
            return f"sync_completed_{user_id}_{suffix}"

        # 通用获取逻辑封装（公开 / 私密独立维护同步状态与断点续传游标）
        async def fetch_segment(is_private: bool):
            cursor_key = get_cursor_key(is_private)
            sync_key = get_sync_key(is_private)
            saved_cursor = await db.get_state(cursor_key)
            segment_completed = (await db.get_state(sync_key) == "true") or (
                not is_private and legacy_sync_completed
            )
            
            if segment_completed:
                mode = "update" # 增量更新
                stop_ids = cached_ids
                skip_ids = None
                do_tail_resume = False
            elif saved_cursor:
                mode = "jump"   # 高效跳转
                stop_ids = cached_ids
                skip_ids = None
                do_tail_resume = True
            else:
                mode = "slow"   # 首次扫描或丢失游标
                stop_ids = None
                skip_ids = cached_ids
                do_tail_resume = False
                
            desc = "私密" if is_private else "公开"
            logger.info(f"[{desc}] 模式: {mode}, 缓存: {len(cached_ids)}")

            # 向下拉取（slow / jump tail）的回调：逐条递减写入 bookmark_order
            def make_tail_callback(update_cursor_key: Optional[str]):
                async def _cb(items, next_url):
                    if items:
                        orders = []
                        for _ in items:
                            tail_order_cursor[0] -= 1
                            orders.append(tail_order_cursor[0])
                        await db.save_xp_bookmarks(user_id, items, bookmark_orders=orders)
                    if update_cursor_key and next_url:
                        await db.set_state(update_cursor_key, next_url)
                return _cb

            # 头部增量拉取（update / jump head）的回调：先安全落盘，结束后统一回填保序
            async def _head_cb(items, next_url):
                if items:
                    await db.save_xp_bookmarks(user_id, items)

            fetched = []
            
            # 1. 头部扫描
            logger.info(f"[{desc}] 正在扫描头部...")
            head_items = await self.client.get_bookmarks(
                user_id,
                limit=scan_limit,
                private=is_private,
                stop_ids=stop_ids,
                skip_ids=skip_ids,
                start_url=None,
                on_batch=make_tail_callback(cursor_key) if mode == "slow" else _head_cb
            )
            fetched.extend(head_items)
            head_reached_eof = bool(getattr(self.client, "last_bookmarks_reached_eof", False))

            # 头部增量（update / jump head）结束后，按 API 返回顺序（最新->最旧）统一从 MAX+len 递减赋值
            if mode != "slow" and head_items:
                _, cur_max = await db.get_bookmark_order_bounds(user_id)
                base_max = cur_max if cur_max is not None else 0
                total_new = len(head_items)
                id_orders = [
                    (item.id, base_max + total_new - idx)
                    for idx, item in enumerate(head_items)
                ]
                await db.update_bookmark_orders(user_id, id_orders)

            if mode == "slow" and head_reached_eof:
                await db.set_state(sync_key, "true")
                logger.info(f"✅ [{desc}] 全量同步到达末尾，标记为 [已完成]")
            
            # 2. 尾部跳转 (仅 Jump 模式)
            if do_tail_resume:
                logger.info(f"[{desc}] ⚡ 触发高效断点续传，直接跳转到: {saved_cursor[:60]}...")
                tail_items = await self.client.get_bookmarks(
                    user_id,
                    limit=scan_limit,
                    private=is_private,
                    start_url=saved_cursor,
                    stop_ids=cached_ids,
                    on_batch=make_tail_callback(cursor_key)
                )
                fetched.extend(tail_items)
                if getattr(self.client, "last_bookmarks_reached_eof", False):
                    await db.set_state(sync_key, "true")
                    logger.info(f"✅ [{desc}] 断点续传到达末尾，标记为 [已完成]")
                
            return fetched

        # 4. 执行获取
        await fetch_segment(False)
        if include_private and self.client._logged_in:
            await fetch_segment(True)
        
        # 5. 重新构建全量列表（已按 bookmark_order DESC 排序）
        cached_rows = await db.get_xp_bookmarks(user_id)
        
        analyzed_records = []
        raw_tags_by_illust: dict[int, list[str]] = {}
        users_suffix_re = re.compile(r"^(.*?)\d+users入り$", re.IGNORECASE)
        for row in cached_rows:
            cdate = row['illust_create_date']
            if isinstance(cdate, str):
                try:
                    cdate = datetime.fromisoformat(cdate)
                except Exception:
                    cdate = datetime.now()
            
            raw_tags = json.loads(row['tags'])
            raw_tags_by_illust[row['illust_id']] = raw_tags
            cleaned_tags = [normalize_tag(t) for t in raw_tags]
            cleaned_tags = list(dict.fromkeys(t for t in cleaned_tags if t))
            
            illust_obj = Illust(
                id=row['illust_id'],
                title="Cached",
                user_id=user_id,
                user_name="",
                tags=cleaned_tags,
                bookmark_count=0,
                view_count=0,
                page_count=1,
                image_urls=[],
                is_r18=False,
                ai_type=0,
                create_date=cdate
            )
            analyzed_records.append((illust_obj, row.get('bookmark_order')))
            
        logger.info(f"XP分析数据源: {len(analyzed_records)} 个收藏作品 (含本地历史)")
        
        # 6. 计算每个作品的衰减因子（有序收藏用收藏位次温和衰减，存量无序收藏用带 0.4 地板的时间衰减）
        ordered_total = sum(1 for _, order_val in analyzed_records if order_val is not None)
        now_naive = datetime.now()
        illust_decays: dict[int, float] = {}
        ordered_idx = 0

        for illust, order_val in analyzed_records:
            if order_val is not None:
                rank_ratio = ordered_idx / max(1, ordered_total - 1)
                ordered_idx += 1
                decay = 0.35 + 0.65 * math.exp(-rank_ratio)
            else:
                ref_now = datetime.now(illust.create_date.tzinfo) if illust.create_date.tzinfo else now_naive
                days_ago = max(0, (ref_now - illust.create_date).days)
                raw_decay = math.exp(-days_ago / max(1, self.time_decay_days))
                decay = 0.4 + 0.6 * raw_decay
            illust_decays[illust.id] = decay

        # 7. 统计原始归一化 Tag 出现（所有收藏统一按 1.0x 计入基础画像，不再对 liked_ids 误折减）
        raw_unique_tags: set[str] = set()
        for illust, _ in analyzed_records:
            for tag in illust.tags:
                if tag and tag not in self.stop_words:
                    raw_unique_tags.add(tag)

        # AI 处理：过滤无意义 tag 和归类同义 tag
        synonym_map: dict[str, str] = {}
        valid_tag_set: Optional[set[str]] = None
        if self.ai_processor.enabled and raw_unique_tags:
            valid_tags_list, synonym_map = await self.ai_processor.process_tags(list(raw_unique_tags))
            valid_tag_set = set(valid_tags_list)

        # 加载 AI 缓存用于后续反馈增量重映射
        ai_cache = await db.get_ai_cache_map()

        # 统一生成每个作品最终映射后的有效标签列表（供权重统计与 PMI 共现共用，彻底消除错位）
        mapped_illust_tags: list[tuple[Illust, list[str]]] = []
        tag_weighted_tf: dict[str, float] = defaultdict(float)
        tag_df: dict[str, int] = defaultdict(int)
        mapping_doc_counts: dict[tuple[str, str], int] = defaultdict(int)

        def _resolve_norm_tag(norm_tag: str) -> Optional[str]:
            if not norm_tag or norm_tag in self.stop_words:
                return None
            if self.ai_processor.enabled and valid_tag_set is not None:
                if norm_tag in synonym_map:
                    final_tag = normalize_tag(synonym_map[norm_tag])
                elif norm_tag in valid_tag_set:
                    final_tag = norm_tag
                else:
                    return None  # AI 过滤的无意义标签
                # 追踪最多 2 跳传递映射（如 エンドフィールド -> endfield -> arknights_endfield）
                visited_hops = {norm_tag}
                for _ in range(2):
                    if not final_tag:
                        return None
                    nxt = None
                    if final_tag in synonym_map:
                        nxt = normalize_tag(synonym_map[final_tag])
                    elif ai_cache and final_tag in ai_cache:
                        mapped_c = ai_cache[final_tag]
                        if not mapped_c or mapped_c == "__NOISE__":
                            return None
                        nxt = normalize_tag(mapped_c)
                    if not nxt or nxt == final_tag or nxt in visited_hops:
                        break
                    visited_hops.add(final_tag)
                    final_tag = nxt
            else:
                final_tag = norm_tag
            if not final_tag or final_tag in self.stop_words:
                return None
            return final_tag

        # 先收集初步解析后的全量标签集合，识别无歧义的「裸名 <-> 裸名_(作品)」分裂对
        prelim_doc_tags: list[tuple[Illust, list[str]]] = []
        all_prelim_tags: set[str] = set()
        for illust, _ in analyzed_records:
            mapped_set: list[str] = []
            seen_in_doc: set[str] = set()
            for tag in illust.tags:
                final_tag = _resolve_norm_tag(tag)
                if not final_tag or final_tag in seen_in_doc:
                    continue
                seen_in_doc.add(final_tag)
                mapped_set.append(final_tag)
                all_prelim_tags.add(final_tag)
            if mapped_set:
                prelim_doc_tags.append((illust, mapped_set))

        franchise_by_base: dict[str, set[str]] = defaultdict(set)
        for t in all_prelim_tags:
            if "_(" in t and t.endswith(")"):
                base = t.split("_(", 1)[0]
                if len(base) >= 3:
                    franchise_by_base[base].add(t)

        # 仅当某裸名在用户收藏中唯一对应 1 个带作品括号的标签时自动归并（避免同名跨作品角色误并）
        canonical_merge: dict[str, str] = {}
        for base, qualified_set in franchise_by_base.items():
            if len(qualified_set) == 1 and base in all_prelim_tags:
                canonical_merge[base] = next(iter(qualified_set))
        if canonical_merge:
            logger.info(f"🔀 自动归并 {len(canonical_merge)} 组无歧义裸名/带作品名分裂标签")

        for illust, prelim_tags in prelim_doc_tags:
            merged_set: list[str] = []
            seen_merged: set[str] = set()
            for ft in prelim_tags:
                canon = canonical_merge.get(ft, ft)
                if canon not in seen_merged:
                    seen_merged.add(canon)
                    merged_set.append(canon)

            # 统计真实收藏文档级原始标签映射频次（用于搜索词扩展，剔除单次拼写错误噪音）
            seen_raw_pairs: set[tuple[str, str]] = set()
            for raw_t in raw_tags_by_illust.get(illust.id, []):
                if not raw_t or not isinstance(raw_t, str):
                    continue
                display_raw = raw_t.strip()
                m_users = users_suffix_re.match(display_raw)
                if m_users and m_users.group(1):
                    display_raw = m_users.group(1).strip()
                if not display_raw:
                    continue
                norm_t = normalize_tag(display_raw)
                final_tag = _resolve_norm_tag(norm_t)
                if final_tag:
                    final_tag = canonical_merge.get(final_tag, final_tag)
                if final_tag and display_raw.lower() != final_tag.lower():
                    pair = (final_tag, display_raw)
                    if pair not in seen_raw_pairs:
                        seen_raw_pairs.add(pair)
                        mapping_doc_counts[pair] += 1

            if merged_set:
                mapped_illust_tags.append((illust, merged_set))
                doc_decay = illust_decays[illust.id]
                for ft in merged_set:
                    tag_weighted_tf[ft] += doc_decay
                    tag_df[ft] += 1

        if mapping_doc_counts:
            await db.rebuild_tag_mapping_stats(mapping_doc_counts)

        if self.ai_processor.enabled:
            logger.info(f"AI处理后剩余 {len(tag_weighted_tf)} 个有效Tag")
        
        # 8. 计算基础权重（平滑对数 TF + 温和软抑制，消除个人收藏夹 IDF 倒挂与 50% 硬杀本命 XP）
        total_docs = len(analyzed_records)
        profile: dict[str, float] = {}
        soft_damped: list[tuple[str, float]] = []

        for tag, wtf in tag_weighted_tf.items():
            df = tag_df[tag]
            weight = self._calculate_weight(
                weighted_tf=wtf,
                document_frequency=df,
                total_documents=total_docs
            )
            if total_docs > 0 and self.saturation_threshold > 0 and (df / total_docs) > self.saturation_threshold:
                soft_damped.append((tag, df / total_docs))
            if weight > 0:
                profile[tag] = weight

        if soft_damped:
            logger.info(f"🎯 饱和度软抑制：{len(soft_damped)} 个超高频 Tag 已应用温和折减（保留核心偏好）")
            for tag, sat in soft_damped[:5]:
                logger.info(f"   - {tag}: {sat:.1%}")

        # 9. 叠加持久化的用户实时反馈增量 (tag_feedback_deltas)，防止重建画像时丢失
        feedback_deltas = await db.get_tag_feedback_deltas()
        if feedback_deltas:
            merged_deltas: dict[str, float] = defaultdict(float)
            for raw_tag, delta_val in feedback_deltas.items():
                resolved = resolve_tag_with_cache(raw_tag, ai_cache)
                if not resolved or resolved in self.stop_words:
                    continue
                resolved = canonical_merge.get(resolved, resolved)
                merged_deltas[resolved] += delta_val

            for tag, delta_sum in merged_deltas.items():
                effective_delta = compress_feedback_delta(delta_sum)
                new_weight = max(0.0, profile.get(tag, 0.0) + effective_delta)
                if new_weight > 0:
                    profile[tag] = new_weight
                elif tag in profile:
                    profile.pop(tag, None)

        # 10. 计算 Tag 组合权重 (Co-occurrence + PMI * log1p(count)) — 使用同一份 AI 映射后标签
        pair_counts: Counter = Counter()
        for _, mapped_tags in mapped_illust_tags:
            if len(mapped_tags) >= 2:
                sorted_tags = sorted(mapped_tags)
                for t1, t2 in itertools.combinations(sorted_tags, 2):
                    pair_counts[(t1, t2)] += 1
        
        neg_profile = await db.get_negative_profile()
        min_pair_count = 3 if total_docs >= 20 else 2
        max_cond_limit = 0.55 if total_docs >= 20 else 1.01
        pairs_to_save = []
        for (t1, t2), count in pair_counts.most_common(2000):
            if count < min_pair_count or total_docs <= 0:
                continue
            if self._is_redundant_tag_pair(t1, t2):
                continue
            df1 = tag_df.get(t1, 0)
            df2 = tag_df.get(t2, 0)
            if df1 <= 0 or df2 <= 0:
                continue
            # 过滤强蕴含/近义共现对（如 角色->IP 或 裸足<->足裏，避免近义堆叠霸占组合搜索）
            if max(count / df1, count / df2) >= max_cond_limit:
                continue
            p_t1 = df1 / total_docs
            p_t2 = df2 / total_docs
            p_joint = count / total_docs
            
            pmi = math.log(p_joint / (p_t1 * p_t2 + 1e-10) + 1e-10)
            if pmi > 0:
                neg_damp = 1.0 / (1.0 + max(0.0, neg_profile.get(t1, 0.0)) + max(0.0, neg_profile.get(t2, 0.0)))
                pair_weight = pmi * math.log1p(count) * (profile.get(t1, 0.0) + profile.get(t2, 0.0)) * neg_damp
                if pair_weight > 0:
                    pairs_to_save.append((t1, t2, pair_weight))
        
        pairs_to_save = sorted(pairs_to_save, key=lambda x: x[2], reverse=True)[:50]
        await db.update_xp_tag_pairs(pairs_to_save)
        
        if len(analyzed_records) < 50:
            logger.info(f"🧊 冷启动场景 (收藏: {len(analyzed_records)} < 50)，将依赖已有收藏标签 + 榜单/订阅策略自然冷启动")
        
        # 保存到数据库
        await db.update_xp_profile(profile)
        
        logger.info(f"构建XP画像完成，共 {len(profile)} 个Tag，{len(pairs_to_save)} 个热门组合")
        return profile
    
    def _normalize_tag(self, tag: str) -> str:
        """Tag归一化（统一复用 utils.normalize_tag）"""
        return normalize_tag(tag)

    @staticmethod
    def _is_redundant_tag_pair(t1: str, t2: str) -> bool:
        """判断两个标签在搜索/语义上是否高度冗余（避免如 suzuran + suzuran_(arknights) 或同义词对占满 PMI 组合表）"""
        if not t1 or not t2 or t1 == t2 or normalize_tag(t1) == normalize_tag(t2):
            return True

        # 1. 搜索词扩展等价或包含相同 OR 词项（如 white_hair 与 白髪）
        q1 = expand_search_query(t1).lower()
        q2 = expand_search_query(t2).lower()
        if q1 == q2:
            return True

        def _query_terms(q: str) -> set[str]:
            cleaned = q.strip("() ")
            return {p.strip() for p in re.split(r"\s+or\s+", cleaned) if p.strip()}

        terms1 = _query_terms(q1)
        terms2 = _query_terms(q2)
        if terms1 & terms2:
            return True

        # 2. 分词子集包含（如 suzuran ⊂ suzuran_(arknights)、arknights_endfield ⊂ rossi_(arknights:_endfield)）
        tokens1 = {tok for tok in re.split(r"[_()（）\s/:]+", t1.lower()) if tok}
        tokens2 = {tok for tok in re.split(r"[_()（）\s/:]+", t2.lower()) if tok}
        if tokens1 and tokens2 and (tokens1 <= tokens2 or tokens2 <= tokens1):
            return True

        # 3. 去符号英文骨架包含（如 kal'tsit_(arknights) 与 kaltsit、golden_glow 与 goldenglow）
        sk1 = re.sub(r"[^a-z0-9]", "", t1.lower())
        sk2 = re.sub(r"[^a-z0-9]", "", t2.lower())
        if sk1 and sk2:
            short_sk, long_sk = (sk1, sk2) if len(sk1) <= len(sk2) else (sk2, sk1)
            if len(short_sk) >= 5 and short_sk in long_sk:
                return True

        # 4. CJK 长串包含（避免纯英文短词如 ai 误杀 maid）
        s1, s2 = t1.lower(), t2.lower()
        shorter, longer = (s1, s2) if len(s1) <= len(s2) else (s2, s1)
        if len(shorter) >= 2 and any(ord(ch) > 127 for ch in shorter) and shorter in longer:
            return True

        return False
    
    def _calculate_weight(
        self,
        term_frequency: int = 0,
        document_frequency: int = 0,
        total_documents: int = 0,
        occurrence_dates: Optional[list[datetime]] = None,
        weight_multipliers: Optional[list[float]] = None,
        weighted_tf: Optional[float] = None
    ) -> float:
        """
        权重计算（平滑对数 TF + 温和饱和度软抑制，不再使用个人收藏夹 IDF 倒挂惩罚核心 XP）
        """
        if weighted_tf is None:
            now = datetime.now(occurrence_dates[0].tzinfo if occurrence_dates else None)
            weighted_tf = 0.0
            dates = occurrence_dates or []
            mults = weight_multipliers or [1.0] * len(dates)
            for i, date in enumerate(dates):
                days_ago = max(0, (now - date).days)
                raw_decay = math.exp(-days_ago / max(1, self.time_decay_days))
                decay = 0.4 + 0.6 * raw_decay
                weighted_tf += decay * mults[i]

        if weighted_tf <= 0:
            return 0.0

        weight = math.log1p(weighted_tf)

        # 温和饱和度软抑制：超高占比标签仅轻微折减，绝不归零杀掉本命 XP
        if total_documents > 0 and self.saturation_threshold > 0:
            df_ratio = document_frequency / total_documents
            if df_ratio > self.saturation_threshold:
                damp = 0.7 + 0.3 * (self.saturation_threshold / df_ratio)
                weight *= damp

        return weight
    
    async def get_top_tags(self, n: int = 20) -> list[tuple[str, float]]:
        """获取权重最高的N个Tag"""
        profile = await db.get_xp_profile()
        sorted_tags = sorted(profile.items(), key=lambda x: x[1], reverse=True)
        return sorted_tags[:n]
    
    async def apply_feedback(
        self,
        illust: Illust,
        action: str,
        config: dict,
        update_mab: bool = False
    ) -> dict:
        """
        应用用户反馈调整权重（委托给共享幂等处理器 process_feedback_in_db）
        
        Returns:
            {"applied": bool, "action": str|None, "prev_action": str|None, "suggested_block_tag": str|None}
        """
        return await process_feedback_in_db(
            illust_id=illust.id,
            action=action,
            tags=illust.tags,
            user_id=illust.user_id,
            user_name=illust.user_name,
            config=config,
            stop_words=self.stop_words,
            update_mab=update_mab,
        )
