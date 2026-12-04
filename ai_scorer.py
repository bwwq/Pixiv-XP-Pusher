"""
AI 行为预测评分器 (LLM 精排)

借鉴 X 算法 Phoenix Scorer 的理念，使用 LLM 预测用户对作品的喜好程度。
仅在候选数量较少时启用（默认 < 50），作为粗排后的精排步骤。

Prompt 设计参考:
- 提供用户的 Top XP Tags
- 提供近期反馈历史（喜欢/不喜欢的标签）
- 让 LLM 输出喜爱概率分数
"""
import logging
import json
import asyncio
from typing import Optional
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# 尝试导入 OpenAI 客户端
try:
    from openai import AsyncOpenAI
    HAS_OPENAI = True
except ImportError:
    HAS_OPENAI = False


@dataclass
class AIScoreConfig:
    """AI 评分配置"""
    enabled: bool = False
    provider: str = "openai"
    model: str = "gpt-4o-mini"
    api_key: str = ""
    base_url: str = ""
    max_candidates: int = 50  # 超过此数量时跳过 AI 评分
    score_weight: float = 0.3  # AI 分数在最终排序中的权重


class AIScorer:
    """
    AI 行为预测评分器
    
    使用 LLM 对候选作品进行二次精排，预测用户喜好。
    """
    
    PROMPT_TEMPLATE = """你是推荐系统评分器。根据用户偏好，给每个作品打"喜爱概率"分（0.0-1.0）。

用户偏好:
- 最爱 Tag: {top_tags}
- 最近喜欢的作品标签: {recent_likes}
- 最近不喜欢的作品标签: {recent_dislikes}

候选作品:
{candidates}

严格返回 JSON 对象，格式: {{"scores": [{{"id": 123, "score": 0.85}}]}}
只返回 JSON，不要解释。根据标签与用户偏好的匹配程度评分。"""

    def __init__(self, config: dict):
        """
        初始化 AI 评分器
        
        Args:
            config: ai.scorer 配置块
        """
        self.enabled = config.get("enabled", False)
        self.provider = config.get("provider", "openai")
        self.model = config.get("model", "gpt-4o-mini")
        self.max_candidates = config.get("max_candidates", 50)
        self.score_weight = config.get("score_weight", 0.3)
        self.batch_size = config.get("batch_size", 20)
        
        self._client = None
        
        if not self.enabled:
            return
        
        if not HAS_OPENAI:
            logger.error("openai 库未安装，AI 评分功能将不可用")
            self.enabled = False
            return
        
        api_key = config.get("api_key", "")
        base_url = config.get("base_url", "")
        
        if not api_key:
            logger.warning("未配置 AI Scorer API Key，功能已禁用")
            self.enabled = False
            return
        
        self._client = AsyncOpenAI(
            api_key=api_key,
            base_url=base_url or None
        )
        logger.info(f"AI Scorer 已初始化 (model={self.model})")

    async def _request_llm(self, prompt: str) -> str:
        """调用 LLM，优先使用 json_object 模式，若第三方中转不支持则自动降级重试"""
        common_kwargs = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": "你是推荐系统评分器，只输出合法 JSON。"},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.3,
            "max_tokens": 2000,
        }
        if getattr(self, "_use_json_mode", True):
            try:
                response = await self._client.chat.completions.create(
                    **common_kwargs,
                    response_format={"type": "json_object"},
                )
                return (response.choices[0].message.content or "").strip()
            except Exception as e:
                err_lower = str(e).lower()
                if "response_format" in err_lower or "json_object" in err_lower or "400" in err_lower:
                    logger.warning(f"AI Scorer 模型 {self.model} 不支持 json_object，降级普通模式重试")
                    self._use_json_mode = False
                else:
                    raise

        response = await self._client.chat.completions.create(**common_kwargs)
        return (response.choices[0].message.content or "").strip()

    @staticmethod
    def _parse_scores(content: str) -> dict[int, float]:
        """兼容 {'scores': [...]} 对象和 [...] 数组格式，强制将 id 转为 int"""
        cleaned = content.strip()
        if "```" in cleaned:
            parts = cleaned.split("```")
            if len(parts) >= 2:
                cleaned = parts[1]
                if cleaned.startswith("json"):
                    cleaned = cleaned[4:]
                cleaned = cleaned.strip()

        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            items = parsed.get("scores") or parsed.get("results") or []
        elif isinstance(parsed, list):
            items = parsed
        else:
            items = []

        result: dict[int, float] = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            raw_id = item.get("id")
            if raw_id is None:
                continue
            try:
                illust_id = int(raw_id)
                score = float(item.get("score", 0.5))
            except (TypeError, ValueError):
                continue
            result[illust_id] = max(0.0, min(1.0, score))
        return result
    
    async def score_candidates(
        self,
        candidates: list,
        xp_profile: dict[str, float],
        recent_likes: list[str] = None,
        recent_dislikes: list[str] = None
    ) -> dict[int, float]:
        """
        对候选作品进行分批 AI 评分
        
        Args:
            candidates: 候选作品列表 (Illust)
            xp_profile: 用户 XP 画像 {tag: weight}
            recent_likes: 近期喜欢的作品标签
            recent_dislikes: 近期不喜欢的作品标签
            
        Returns:
            {illust_id: ai_score} 映射
        """
        if not self.enabled or not candidates:
            return {}
        
        # 超过阈值时跳过
        if len(candidates) > self.max_candidates:
            logger.debug(f"候选数量 {len(candidates)} 超过阈值 {self.max_candidates}，跳过 AI 评分")
            return {}
        
        top_tags = [t for t, _ in sorted(xp_profile.items(), key=lambda x: x[1], reverse=True)[:10]]
        result: dict[int, float] = {}
        step = max(1, int(self.batch_size or 20))

        for start in range(0, len(candidates), step):
            batch = candidates[start:start + step]
            try:
                candidate_lines = []
                for illust in batch:
                    tags_str = ", ".join(illust.tags[:8])
                    candidate_lines.append(f"- ID: {illust.id}, Tags: [{tags_str}]")
                
                prompt = self.PROMPT_TEMPLATE.format(
                    top_tags=", ".join(top_tags),
                    recent_likes=", ".join(recent_likes[:5]) if recent_likes else "无",
                    recent_dislikes=", ".join(recent_dislikes[:5]) if recent_dislikes else "无",
                    candidates="\n".join(candidate_lines)
                )
                
                content = await self._request_llm(prompt)
                batch_scores = self._parse_scores(content)
                result.update(batch_scores)
            except Exception as e:
                logger.error(f"AI 评分批次 ({start}:{start + len(batch)}) 失败: {e}")

        logger.info(f"AI 评分完成: {len(result)}/{len(candidates)} 个作品")
        return result
    
    def blend_scores(
        self,
        base_scores: dict[int, float],
        ai_scores: dict[int, float]
    ) -> dict[int, float]:
        """
        组内归一化后混合基础分数和 AI 分数，避免 base_score 与 ai_score 跨度/方差不一致导致实际权重失真。
        
        公式: final = (1 - weight) * norm_base + weight * norm_ai
        """
        if not base_scores:
            return {}

        base_vals = [float(v) for v in base_scores.values()]
        min_b, max_b = min(base_vals), max(base_vals)
        span_b = max_b - min_b

        matched_ai = [float(ai_scores[iid]) for iid in base_scores if iid in ai_scores and ai_scores[iid] is not None]
        if matched_ai:
            min_a, max_a = min(matched_ai), max(matched_ai)
            span_a = max_a - min_a
        else:
            min_a = max_a = span_a = 0.0

        w = max(0.0, min(1.0, float(self.score_weight)))
        result: dict[int, float] = {}
        for illust_id, raw_base in base_scores.items():
            norm_b = (float(raw_base) - min_b) / span_b if span_b > 1e-12 else 0.5
            ai_val = ai_scores.get(illust_id)
            if ai_val is not None:
                norm_a = (float(ai_val) - min_a) / span_a if span_a > 1e-12 else 0.5
                result[illust_id] = (1.0 - w) * norm_b + w * norm_a
            else:
                result[illust_id] = norm_b
        return result
