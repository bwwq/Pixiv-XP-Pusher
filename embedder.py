"""
AI Embedding 模块

使用第三方 API 计算文本向量，支持语义匹配。
借鉴 X 算法 Two-Tower Model 的理念。

支持的 Provider:
- openai: OpenAI / DeepSeek / 兼容 API
- local: 本地 sentence-transformers 模型 (需要额外安装)
"""
import logging
import asyncio
import json
import numpy as np
from typing import Optional
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# 尝试导入 OpenAI 客户端
try:
    from openai import AsyncOpenAI
    HAS_OPENAI = True
except ImportError:
    HAS_OPENAI = False
    logger.warning("openai 未安装，Embedding 功能将不可用")

# 尝试导入本地模型
try:
    from sentence_transformers import SentenceTransformer
    HAS_LOCAL_MODEL = True
except ImportError:
    HAS_LOCAL_MODEL = False


@dataclass
class EmbeddingConfig:
    """Embedding 配置"""
    enabled: bool = False
    provider: str = "openai"  # openai | local
    model: str = "text-embedding-3-small"  # OpenAI 模型或本地模型名
    api_key: str = ""
    base_url: str = ""
    dimensions: int = 256  # 向量维度 (OpenAI 支持 256/512/1024/1536)
    cache_ttl_days: int = 30  # 缓存天数
    semantic_weight: float = 0.3  # 语义匹配在最终分数中的权重


class Embedder:
    """
    Embedding 计算器
    
    支持:
    1. 用户画像 Embedding (基于 Top XP Tags)
    2. 作品 Embedding (基于作品 Tags)
    3. 相似度计算 (余弦相似度)
    """
    
    def __init__(self, config: dict):
        """
        初始化 Embedder
        
        Args:
            config: ai.embedding 配置块
        """
        self.enabled = config.get("enabled", False)
        self.provider = config.get("provider", "openai")
        self.model = config.get("model", "text-embedding-3-small")
        self.dimensions = config.get("dimensions", 256)
        self.semantic_weight = config.get("semantic_weight", 0.3)
        self.cache_ttl_days = config.get("cache_ttl_days", 30)
        
        self._client = None
        self._local_model = None
        
        if not self.enabled:
            return
        
        if self.provider == "openai":
            if not HAS_OPENAI:
                logger.error("openai 库未安装，无法使用 OpenAI Embedding")
                self.enabled = False
                return
            
            api_key = config.get("api_key", "")
            base_url = config.get("base_url", "")
            
            if not api_key:
                logger.warning("未配置 Embedding API Key，功能已禁用")
                self.enabled = False
                return
            
            self._client = AsyncOpenAI(
                api_key=api_key,
                base_url=base_url or None
            )
            logger.info(f"Embedder 已初始化 (provider={self.provider}, model={self.model})")
            
        elif self.provider == "local":
            if not HAS_LOCAL_MODEL:
                logger.error("sentence-transformers 未安装，无法使用本地模型")
                self.enabled = False
                return
            
            try:
                self._local_model = SentenceTransformer(self.model)
                logger.info(f"本地 Embedding 模型已加载: {self.model}")
            except Exception as e:
                logger.error(f"加载本地模型失败: {e}")
                self.enabled = False
        else:
            logger.error(f"不支持的 Embedding Provider: {self.provider}")
            self.enabled = False
    
    async def _openai_embed_request(self, input_payload):
        """调用 OpenAI 兼容 Embeddings 接口，若模型/中转不支持 dimensions 参数则自动降级重试"""
        kwargs = {
            "model": self.model,
            "input": input_payload,
        }
        if self.dimensions and getattr(self, "_send_dimensions", True):
            kwargs["dimensions"] = self.dimensions
        try:
            return await self._client.embeddings.create(**kwargs)
        except Exception as e:
            if "dimensions" in kwargs and ("400" in str(e) or "dimensions" in str(e).lower()):
                logger.warning(f"Embedding 模型 {self.model} 不支持 dimensions 参数，自动降级重试")
                self._send_dimensions = False
                kwargs.pop("dimensions", None)
                return await self._client.embeddings.create(**kwargs)
            raise

    async def embed_text(self, text: str) -> Optional[list[float]]:
        """
        计算单个文本的 Embedding
        
        Args:
            text: 输入文本
            
        Returns:
            向量列表，失败返回 None
        """
        if not self.enabled or not text:
            return None
        
        try:
            if self.provider == "openai":
                response = await self._openai_embed_request(text)
                return response.data[0].embedding
                
            elif self.provider == "local":
                # sentence-transformers 是同步的，用 run_in_executor 包装
                loop = asyncio.get_running_loop()
                embedding = await loop.run_in_executor(
                    None, 
                    lambda: self._local_model.encode(text, normalize_embeddings=True).tolist()
                )
                return embedding
                
        except Exception as e:
            logger.error(f"Embedding 计算失败: {e}")
            return None
    
    async def embed_tags(self, tags: list[str], weights: Optional[list[float]] = None) -> Optional[list[float]]:
        """
        将标签列表转换为 Embedding。
        - 提供 weights 时（用户 XP 画像）：对 Top-15 标签分别编码后按权重加权平均并 L2 归一化，
          避免单字符串逗号拼接导致的语义坍缩，同时保持 1D 向量 100% 兼容表结构。
        - 未提供 weights 时（作品标签）：直接拼接编码。
        """
        if not tags:
            return None
        
        if weights and len(weights) == len(tags):
            paired = [(t, float(w)) for t, w in zip(tags, weights) if t and float(w) > 0]
            if not paired:
                return None
            paired.sort(key=lambda x: x[1], reverse=True)
            top_paired = paired[:15]
            top_tag_texts = [t for t, _ in top_paired]
            top_weights = [w for _, w in top_paired]

            vectors = await self.embed_batch(top_tag_texts)
            weighted_sum = None
            total_w = 0.0
            for vec, w in zip(vectors, top_weights):
                if not vec:
                    continue
                arr = np.asarray(vec, dtype=np.float64)
                if weighted_sum is None:
                    weighted_sum = arr * w
                elif weighted_sum.shape == arr.shape:
                    weighted_sum += arr * w
                else:
                    continue
                total_w += w

            if weighted_sum is None or total_w <= 0:
                return None

            avg_vec = weighted_sum / total_w
            norm = np.linalg.norm(avg_vec)
            if norm > 0:
                avg_vec = avg_vec / norm
            return avg_vec.tolist()

        # 普通标签：直接拼接 (取前 10 个)
        text = ", ".join(tags[:10])
        return await self.embed_text(text)
    
    async def embed_batch(self, texts: list[str], chunk_size: int = 64) -> list[Optional[list[float]]]:
        """
        批量计算 Embedding（自动分片，默认每批最多 64 条）
        
        Args:
            texts: 文本列表
            chunk_size: 单次请求最大条数
            
        Returns:
            Embedding 列表 (失败的位置为 None)
        """
        if not self.enabled or not texts:
            return [None] * len(texts)
        
        results: list[Optional[list[float]]] = []
        step = max(1, chunk_size)

        for start in range(0, len(texts), step):
            chunk = texts[start:start + step]
            try:
                if self.provider == "openai":
                    response = await self._openai_embed_request(chunk)
                    sorted_data = sorted(response.data, key=lambda x: x.index)
                    chunk_embs: list[Optional[list[float]]] = [item.embedding for item in sorted_data]
                    if len(chunk_embs) < len(chunk):
                        chunk_embs.extend([None] * (len(chunk) - len(chunk_embs)))
                    results.extend(chunk_embs[:len(chunk)])
                    
                elif self.provider == "local":
                    loop = asyncio.get_running_loop()
                    embeddings = await loop.run_in_executor(
                        None,
                        lambda c=chunk: self._local_model.encode(c, normalize_embeddings=True).tolist()
                    )
                    results.extend(embeddings)
                    
            except Exception as e:
                logger.error(f"批量 Embedding 分片 ({start}:{start + len(chunk)}) 失败: {e}")
                results.extend([None] * len(chunk))

        return results
    
    @staticmethod
    def cosine_similarity(vec1: list[float], vec2: list[float]) -> float:
        """
        计算两个向量的余弦相似度
        
        Args:
            vec1, vec2: 两个向量
            
        Returns:
            相似度 (-1 到 1)
        """
        if not vec1 or not vec2:
            return 0.0
        
        a = np.asarray(vec1, dtype=np.float64)
        b = np.asarray(vec2, dtype=np.float64)

        if a.shape != b.shape:
            logger.warning(f"Embedding 维度不匹配: {a.shape} vs {b.shape}，返回 0.0")
            return 0.0
        
        # 余弦相似度
        dot_product = np.dot(a, b)
        norm_a = np.linalg.norm(a)
        norm_b = np.linalg.norm(b)
        
        if norm_a == 0 or norm_b == 0:
            return 0.0
        
        return float(dot_product / (norm_a * norm_b))
    
    def normalize_similarity(self, similarity: float) -> float:
        """
        将余弦相似度通过绝对锚点线性拉伸归一化到 0-1 范围。
        主流文本 Embedding 同域余弦大多分布在 0.2 ~ 0.8，拉伸后既拉大区分度又不会扭曲整批低相关候选。
        """
        return max(0.0, min(1.0, (similarity - 0.2) / 0.6))
