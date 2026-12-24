"""本地向量化：为记忆节点文本生成 embedding，并支持增量补全与相似度检索。

默认使用本地 CPU 运行的中文 embedding 模型 jinaai/jina-embeddings-v2-base-zh
（768 维，fastembed + ONNX Runtime，无需 GPU、不调用任何第三方接口）。模型首次使用时
会下载到本地缓存目录（backend/data/models），也可以把模型目录放到本地后通过
config.json 的 embedding.model_dir 离线加载。在 config.json 的 embedding 段里可以
换成更高维度的模型（例如 intfloat/multilingual-e5-large，1024 维），切换后旧节点的
向量会因 model id 不一致被自动识别为待重建。

如果运行环境还没有安装 fastembed 或模型无法加载，会自动降级到纯 Python 的
本地哈希向量（字符 n-gram hashing，同样不依赖网络和第三方服务），保证系统可用；
降级与真实模型使用不同的 model id 区分，不会混用向量。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import threading
from array import array
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from ..config import DATA_DIR, settings
from ..models import MemoryNode

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "jinaai/jina-embeddings-v2-base-zh"
DEFAULT_HASH_DIM = 512


# ---------------------------------------------------------------------------
# 配置（config.json 的 embedding 段优先，其次环境变量/默认值）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EmbeddingConfig:
    enabled: bool = True
    backend: str = "auto"  # auto | fastembed | hash
    model: str = DEFAULT_MODEL
    model_dir: str = ""
    cache_dir: str = ""
    batch_size: int = 16
    # ONNX Runtime 推理线程数，0 = 自动（默认 min(4, CPU 核心数)）
    threads: int = 0
    # 对话路径等待模型就绪的最长时间（秒），超时就先跳过向量、退化为关键词检索
    load_timeout: float = 5.0
    vector_weight: float = 0.6
    semantic_threshold: float = 0.6
    # 写入去重阈值：正文向量余弦相似度达到该值视为同一主题的重复记忆
    dedupe_semantic_threshold: float = 0.88
    auto_backfill: bool = True
    backfill_limit: int = 500
    hash_dim: int = DEFAULT_HASH_DIM
    # 部分模型（如 multilingual-e5 系列）要求为查询/文档加前缀，留空时按模型名自动推断
    query_prefix: str = ""
    passage_prefix: str = ""


_config_lock = threading.Lock()
_config_cache: tuple[str, float, dict[str, Any]] | None = None


def _raw_config_section() -> dict[str, Any]:
    global _config_cache
    try:
        from ..auth import config_path

        path = config_path()
    except Exception:  # noqa: BLE001
        return {}
    if path is None:
        return {}
    try:
        stamp = path.stat().st_mtime
    except OSError:
        return {}
    with _config_lock:
        if _config_cache and _config_cache[0] == str(path) and _config_cache[1] == stamp:
            return _config_cache[2]
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig") or "{}")
        except Exception:  # noqa: BLE001
            data = {}
        section = data.get("embedding") if isinstance(data, dict) else None
        result = section if isinstance(section, dict) else {}
        _config_cache = (str(path), stamp, result)
        return result


def _pick(section: dict[str, Any], key: str, env_value: Any) -> Any:
    value = section.get(key)
    if value not in (None, ""):
        return value
    return env_value


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value or "").strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default


def _as_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def embedding_config() -> EmbeddingConfig:
    section = _raw_config_section()
    cache_dir = str(
        _pick(section, "cache_dir", settings.embedding_cache_dir)
        or (DATA_DIR / "models")
    )
    backend = str(_pick(section, "backend", settings.embedding_backend) or "auto").strip().lower()
    if backend not in {"auto", "fastembed", "hash"}:
        backend = "auto"
    model_name = str(_pick(section, "model", settings.embedding_model) or DEFAULT_MODEL).strip()
    default_query_prefix, default_passage_prefix = _default_prefixes(model_name)
    return EmbeddingConfig(
        enabled=_as_bool(_pick(section, "enabled", settings.embedding_enabled), True),
        backend=backend,
        model=model_name,
        model_dir=str(section.get("model_dir") or settings.embedding_model_dir or "").strip(),
        cache_dir=cache_dir,
        batch_size=max(1, _as_int(_pick(section, "batch_size", settings.embedding_batch_size), 16)),
        threads=max(0, _as_int(_pick(section, "threads", settings.embedding_threads), 0)),
        load_timeout=max(
            0.0,
            _as_float(
                _pick(section, "load_timeout", settings.embedding_load_timeout), 5.0
            ),
        ),
        vector_weight=max(0.0, min(1.0, _as_float(_pick(section, "vector_weight", settings.embedding_vector_weight), 0.6))),
        semantic_threshold=_as_float(
            _pick(section, "semantic_threshold", settings.embedding_semantic_threshold), 0.6
        ),
        dedupe_semantic_threshold=max(
            0.5,
            min(
                0.99,
                _as_float(
                    _pick(
                        section,
                        "dedupe_semantic_threshold",
                        settings.embedding_dedupe_semantic_threshold,
                    ),
                    0.88,
                ),
            ),
        ),
        auto_backfill=_as_bool(
            _pick(section, "auto_backfill", settings.embedding_auto_backfill), True
        ),
        backfill_limit=max(
            1, _as_int(_pick(section, "backfill_limit", settings.embedding_backfill_limit), 500)
        ),
        hash_dim=max(64, _as_int(_pick(section, "hash_dim", settings.embedding_hash_dim), DEFAULT_HASH_DIM)),
        query_prefix=str(
            section.get("query_prefix")
            if section.get("query_prefix") is not None
            else (settings.embedding_query_prefix or default_query_prefix)
        ),
        passage_prefix=str(
            section.get("passage_prefix")
            if section.get("passage_prefix") is not None
            else (settings.embedding_passage_prefix or default_passage_prefix)
        ),
    )


def _default_prefixes(model_name: str) -> tuple[str, str]:
    """按模型约定推断查询/文档前缀；E5 系列需要 ``query:`` / ``passage:``。"""

    name = (model_name or "").lower()
    if "e5" in name:
        return "query: ", "passage: "
    return "", ""


# ---------------------------------------------------------------------------
# 向量编码 / 计算
# ---------------------------------------------------------------------------


def encode_vector(values: Sequence[float]) -> bytes:
    return array("f", (float(v) for v in values)).tobytes()


def decode_vector(blob: bytes | None) -> list[float]:
    if not blob:
        return []
    arr = array("f")
    try:
        arr.frombytes(blob)
    except Exception:  # noqa: BLE001
        return []
    return list(arr)


def normalize_vector(values: Sequence[float]) -> list[float]:
    norm = math.sqrt(sum(float(v) * float(v) for v in values))
    if norm <= 1e-12:
        return [0.0 for _ in values]
    return [float(v) / norm for v in values]


def dot_product(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    return float(sum(x * y for x, y in zip(a, b)))


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    return dot_product(a, b)


def average_vectors(vectors: list[list[float]]) -> list[float]:
    vectors = [v for v in vectors if v]
    if not vectors:
        return []
    dim = len(vectors[0])
    total = [0.0] * dim
    for vec in vectors:
        if len(vec) != dim:
            continue
        for index, value in enumerate(vec):
            total[index] += value
    return normalize_vector(total)


# ---------------------------------------------------------------------------
# 本地 embedding 后端
# ---------------------------------------------------------------------------


def embedding_text(title: str, content: str) -> str:
    title_text = (title or "").strip()
    body = (content or "").strip()
    text = f"{title_text}\n{body}" if body else title_text
    return text[:4000]


def text_hash(text: str) -> str:
    return hashlib.sha1((text or "").encode("utf-8")).hexdigest()


class HashEmbedder:
    """无依赖降级方案：字符 n-gram 特征哈希 + L2 归一化。"""

    def __init__(self, dim: int = DEFAULT_HASH_DIM) -> None:
        self.dim = dim
        self.backend = "hash"
        self.model_id = f"hash:n-gram-{dim}-v1"

    @staticmethod
    def _features(text: str) -> Counter[str]:
        cleaned = (text or "").strip().lower()
        features: Counter[str] = Counter()
        if not cleaned:
            return features
        compact = "".join(cleaned.split())
        for size in (2, 3):
            for index in range(max(0, len(compact) - size + 1)):
                features[compact[index : index + size]] += 1
        for word in cleaned.split():
            features[f"w:{word}"] += 2
        return features

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        results: list[list[float]] = []
        for text in texts:
            vec = [0.0] * self.dim
            for feature, count in self._features(text).items():
                digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
                index = int.from_bytes(digest[:4], "little") % self.dim
                sign = 1.0 if digest[4] & 1 else -1.0
                vec[index] += sign * (1.0 + math.log(count))
            results.append(normalize_vector(vec))
        return results


class FastEmbedBackend:
    """使用 fastembed（ONNX Runtime，本地 CPU）运行小型 embedding 模型。"""

    def __init__(
        self,
        model_name: str,
        cache_dir: str,
        model_dir: str = "",
        threads: int = 0,
    ) -> None:
        from fastembed import TextEmbedding  # type: ignore

        self.backend = "fastembed"
        self.model_id = f"fastembed:{model_name}"
        if cache_dir:
            Path(cache_dir).mkdir(parents=True, exist_ok=True)

        kwargs: dict[str, Any] = {}
        if cache_dir:
            kwargs["cache_dir"] = cache_dir
        # 限制推理线程数，避免一次性占满所有 CPU 导致页面/接口无响应
        thread_count = threads if threads > 0 else min(4, os.cpu_count() or 1)
        kwargs["threads"] = thread_count

        def _build(**extra: Any) -> Any:
            try:
                return TextEmbedding(**extra)
            except TypeError:
                # 旧版 fastembed 不支持 threads 参数
                extra.pop("threads", None)
                return TextEmbedding(**extra)

        if model_dir and Path(model_dir).is_dir():
            # 优先使用本地模型目录，完全离线运行
            loaded = False
            for attempt in (
                lambda: _build(
                    model_name=model_name,
                    specific_model_path=model_dir,
                    **kwargs,
                ),
                lambda: _build(model_name=model_dir, **kwargs),
            ):
                try:
                    self._model = attempt()
                    loaded = True
                    break
                except Exception:  # noqa: BLE001
                    continue
            if not loaded:
                self._model = _build(model_name=model_name, **kwargs)
        else:
            self._model = _build(model_name=model_name, **kwargs)
        self.dim = 0
        self.threads = thread_count

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        results: list[list[float]] = []
        generator = self._model.embed(list(texts))
        for item in generator:
            vec = [float(v) for v in item]
            if not self.dim:
                self.dim = len(vec)
            results.append(normalize_vector(vec))
        if results and not self.dim:
            self.dim = len(results[0])
        return results


class LocalEmbedder:
    """按配置加载本地模型；加载失败自动降级为哈希向量。"""

    def __init__(self, config: EmbeddingConfig) -> None:
        self.config = config
        self._impl: FastEmbedBackend | HashEmbedder | None = None
        self._load_error = ""
        self._lock = threading.Lock()
        self._ready = threading.Event()
        self._loader_lock = threading.Lock()
        self._loader_started = False

    @property
    def expected_model_id(self) -> str:
        cfg = self.config
        if cfg.backend == "hash":
            return f"hash:n-gram-{cfg.hash_dim}-v1"
        return f"fastembed:{cfg.model}"

    @property
    def loaded(self) -> bool:
        return self._impl is not None

    @property
    def model_id(self) -> str:
        impl = self._ensure_loaded()
        return impl.model_id

    @property
    def backend(self) -> str:
        return self._ensure_loaded().backend

    @property
    def dim(self) -> int:
        return self._ensure_loaded().dim

    @property
    def load_error(self) -> str:
        return self._load_error

    def _ensure_loaded(self) -> FastEmbedBackend | HashEmbedder:
        if self._impl is not None:
            return self._impl
        with self._lock:
            if self._impl is not None:
                return self._impl
            cfg = self.config
            if cfg.backend in {"auto", "fastembed"}:
                try:
                    self._impl = FastEmbedBackend(
                        model_name=cfg.model,
                        cache_dir=cfg.cache_dir,
                        model_dir=cfg.model_dir,
                        threads=cfg.threads,
                    )
                    logger.info(
                        "本地 embedding 模型已加载：%s（backend=fastembed）", cfg.model
                    )
                    self._ready.set()
                    return self._impl
                except Exception as exc:  # noqa: BLE001
                    self._load_error = str(exc)
                    logger.warning(
                        "本地 embedding 模型 %s 加载失败，降级为哈希向量：%s",
                        cfg.model,
                        exc,
                    )
            self._impl = HashEmbedder(cfg.hash_dim)
            self._ready.set()
            return self._impl

    def ensure_loaded(self) -> None:
        self._ensure_loaded()

    def _start_loader_thread(self) -> None:
        """同一时刻只启动一个加载线程，避免多个请求重复触发模型下载。"""

        with self._loader_lock:
            if self._loader_started:
                return
            self._loader_started = True
            threading.Thread(
                target=self._ensure_loaded,
                name="embedding-loader",
                daemon=True,
            ).start()

    async def ensure_loaded_async(self, timeout: float | None = None) -> None:
        """在线程里加载模型，绝不阻塞事件循环（首次下载模型可能很慢）。

        传入 timeout 时只等待指定秒数，超时抛出 ``asyncio.TimeoutError``，
        调用方可以先跳过本次向量计算，稍后由后台补全任务完成。
        """

        if self._impl is not None:
            return
        if self.config.backend == "hash":
            await asyncio.to_thread(self._ensure_loaded)
            return
        self._start_loader_thread()
        loop = asyncio.get_running_loop()
        if timeout and timeout > 0:
            ok = await loop.run_in_executor(None, self._ready.wait, timeout)
            if not ok and self._impl is None:
                raise asyncio.TimeoutError("embedding 模型尚未就绪")
        else:
            await loop.run_in_executor(None, self._ready.wait)
        if self._impl is None:
            raise asyncio.TimeoutError("embedding 模型尚未就绪")

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        impl = self._ensure_loaded()
        return impl.embed(texts)

    async def embed_async(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        return await asyncio.to_thread(self.embed, list(texts))


_embedder_lock = threading.Lock()
_embedder: LocalEmbedder | None = None
_embedder_key: tuple[Any, ...] | None = None


def get_embedder() -> LocalEmbedder:
    global _embedder, _embedder_key
    cfg = embedding_config()
    key = (cfg.backend, cfg.model, cfg.model_dir, cfg.cache_dir, cfg.hash_dim, cfg.threads)
    with _embedder_lock:
        if _embedder is None or _embedder_key != key:
            _embedder = LocalEmbedder(cfg)
            _embedder_key = key
        return _embedder


def expected_model_id() -> str:
    with _embedder_lock:
        if _embedder is not None and _embedder._impl is not None:
            return _embedder.model_id
    cfg = embedding_config()
    if cfg.backend == "hash":
        return f"hash:n-gram-{cfg.hash_dim}-v1"
    return f"fastembed:{cfg.model}"


# ---------------------------------------------------------------------------
# 节点向量写入与补全
# ---------------------------------------------------------------------------


def node_embedding_text(node: MemoryNode) -> str:
    return embedding_text(node.title, node.content)


def _embedded_source_text(node: MemoryNode, passage_prefix: str = "") -> str:
    """真正送入模型的文本（含文档前缀），其哈希用于判断向量是否过期。"""

    return f"{passage_prefix}{node_embedding_text(node)}"


def node_needs_embedding(
    node: MemoryNode,
    model_id: str,
    *,
    force: bool = False,
    passage_prefix: str = "",
) -> bool:
    if force:
        return True
    if not node.embedding or not node.embedding_model or not node.embedding_dim:
        return True
    if node.embedding_model != model_id:
        return True
    return node.embedding_text_hash != text_hash(
        _embedded_source_text(node, passage_prefix)
    )


def stale_nodes(
    db: Session,
    *,
    limit: int = 200,
    force: bool = False,
    model_id: str | None = None,
) -> list[MemoryNode]:
    target_model = model_id or expected_model_id()
    if force:
        stmt = select(MemoryNode).order_by(MemoryNode.created_at.desc()).limit(limit)
    else:
        # 只查真正需要生成的节点，避免“最近的节点都已生成”时旧节点永远轮不到
        stmt = (
            select(MemoryNode)
            .where(
                or_(
                    MemoryNode.embedding.is_(None),
                    MemoryNode.embedding_model.is_(None),
                    MemoryNode.embedding_model != target_model,
                    MemoryNode.embedding_text_hash.is_(None),
                )
            )
            .order_by(MemoryNode.created_at.desc())
            .limit(limit)
        )
    nodes = list(db.scalars(stmt).all())
    passage_prefix = embedding_config().passage_prefix
    return [
        node
        for node in nodes
        if node_needs_embedding(
            node, target_model, force=force, passage_prefix=passage_prefix
        )
    ]


async def embed_nodes(
    db: Session,
    nodes: Sequence[MemoryNode | None],
    *,
    force: bool = False,
) -> int:
    """为给定节点生成 / 更新 embedding，返回实际写入的数量。"""

    cfg = embedding_config()
    if not cfg.enabled:
        return 0
    unique: list[MemoryNode] = []
    seen: set[str] = set()
    for node in nodes:
        if node is None or node.id in seen:
            continue
        seen.add(node.id)
        unique.append(node)
    if not unique:
        return 0

    embedder = get_embedder()
    try:
        # 首次加载模型放在线程池执行，并限制等待时间：未就绪时本轮跳过，
        # 由后台补全任务继续完成，避免对话接口长时间卡住。
        await embedder.ensure_loaded_async(timeout=cfg.load_timeout or None)
    except Exception as exc:  # noqa: BLE001
        logger.warning("本地 embedding 模型尚未就绪，暂时跳过向量生成：%s", exc)
        return 0
    target_model = embedder.model_id
    passage_prefix = cfg.passage_prefix
    pending = [
        node
        for node in unique
        if node_needs_embedding(
            node, target_model, force=force, passage_prefix=passage_prefix
        )
    ]
    if not pending:
        return 0

    now = datetime.now(timezone.utc)
    batch_size = cfg.batch_size
    written = 0
    for start in range(0, len(pending), batch_size):
        batch = pending[start : start + batch_size]
        texts = [_embedded_source_text(node, passage_prefix) for node in batch]
        try:
            vectors = await embedder.embed_async(texts)
        except Exception:  # noqa: BLE001
            logger.exception("生成 embedding 失败，跳过本批节点")
            continue
        for node, text, vector in zip(batch, texts, vectors):
            if not vector:
                continue
            node.embedding = encode_vector(vector)
            node.embedding_model = target_model
            node.embedding_dim = len(vector)
            node.embedding_text_hash = text_hash(text)
            node.embedded_at = now
            written += 1
    if written:
        db.commit()
    return written


async def backfill_embeddings(
    db: Session,
    *,
    limit: int = 500,
    force: bool = False,
) -> dict[str, Any]:
    """补全所有缺失 / 过期的节点向量（幂等，可反复执行）。"""

    cfg = embedding_config()
    if not cfg.enabled:
        return {
            "enabled": False,
            "embedded": 0,
            "remaining": 0,
            "message": "embedding 已禁用",
        }
    embedder = get_embedder()
    # 后台任务可耐心等待模型下载/加载，但同样放在线程里，不阻塞事件循环
    await embedder.ensure_loaded_async()
    model_id = embedder.model_id
    _ = embedder.backend  # 已加载，确保 model_id 为最终使用的后端

    nodes = stale_nodes(db, limit=limit, force=force, model_id=model_id)
    embedded = await embed_nodes(db, nodes, force=force)
    remaining = len(
        stale_nodes(db, limit=100000, force=force, model_id=model_id)
    )
    return {
        "enabled": True,
        "embedded": embedded,
        "scanned": len(nodes),
        "remaining": remaining,
        "model": model_id,
        "backend": embedder.backend,
        "dim": embedder.dim,
        "load_error": embedder.load_error,
    }


def embedding_stats(db: Session, *, check_stale: bool = True) -> dict[str, Any]:
    """返回向量覆盖情况，供接口与前端展示。"""

    cfg = embedding_config()
    model_id = expected_model_id()
    total = 0
    embedded = 0
    current = 0
    passage_prefix = cfg.passage_prefix
    for node in db.scalars(select(MemoryNode)).all():
        total += 1
        if node.embedding and node.embedding_dim:
            embedded += 1
            if not check_stale or not node_needs_embedding(
                node, model_id, passage_prefix=passage_prefix
            ):
                current += 1
    with _embedder_lock:
        loaded = _embedder is not None and _embedder._impl is not None
        backend = _embedder.backend if loaded else ("hash" if cfg.backend == "hash" else "fastembed")
        actual_model = _embedder.model_id if loaded else model_id
        load_error = _embedder.load_error if _embedder is not None else ""
    return {
        "enabled": cfg.enabled,
        "backend": backend,
        "model": actual_model,
        "configured_model": cfg.model if cfg.backend != "hash" else f"hash-{cfg.hash_dim}",
        "dim": _embedder.dim if loaded and _embedder is not None else 0,
        "loaded": loaded,
        "load_error": load_error,
        "total_nodes": total,
        "embedded_nodes": embedded,
        "up_to_date_nodes": current,
        "pending_nodes": max(0, total - current),
        "vector_weight": cfg.vector_weight,
        "semantic_threshold": cfg.semantic_threshold,
        "dedupe_semantic_threshold": cfg.dedupe_semantic_threshold,
        "auto_backfill": cfg.auto_backfill,
        "cache_dir": cfg.cache_dir,
        "model_dir": cfg.model_dir,
    }


async def embed_query(texts: Sequence[str]) -> tuple[str, list[list[float]]]:
    """把查询文本向量化；失败或禁用时返回空结果。"""

    cfg = embedding_config()
    if not cfg.enabled:
        return "", []
    embedder = get_embedder()
    query_prefix = cfg.query_prefix
    prefixed = [f"{query_prefix}{text}" for text in texts]
    try:
        # 模型还在下载/加载时不要卡住对话，先返回空结果（本轮退化为关键词检索）
        await embedder.ensure_loaded_async(timeout=cfg.load_timeout or None)
        vectors = await embedder.embed_async(prefixed)
        return embedder.model_id, vectors
    except asyncio.TimeoutError:
        logger.info("本地 embedding 模型尚未就绪，本轮跳过语义检索")
        return "", []
    except Exception:  # noqa: BLE001
        logger.exception("查询文本向量化失败")
        return "", []


def node_embedding_similarity(a: Any, b: Any) -> float:
    """两条节点向量之间的余弦相似度；任一方缺少同模型向量时返回 0。"""

    if isinstance(a, dict) or isinstance(b, dict):
        return 0.0
    blob_a = getattr(a, "embedding", None)
    blob_b = getattr(b, "embedding", None)
    if not blob_a or not blob_b:
        return 0.0
    model_a = getattr(a, "embedding_model", None)
    model_b = getattr(b, "embedding_model", None)
    if not model_a or model_a != model_b:
        return 0.0
    dim_a = int(getattr(a, "embedding_dim", 0) or 0)
    dim_b = int(getattr(b, "embedding_dim", 0) or 0)
    if not dim_a or (dim_b and dim_a != dim_b):
        return 0.0
    vec_a = decode_vector(blob_a)
    vec_b = decode_vector(blob_b)
    if not vec_a or len(vec_a) != len(vec_b):
        return 0.0
    return cosine_similarity(vec_a, vec_b)


def _lexical_match_score(node: MemoryNode, title: str, content: str) -> float:
    """无真实语义模型时的近似去重/相似度兜底（字符 Dice + 包含度）。"""

    from .graph import content_overlap_similarity

    score = 0.0
    if content:
        if node.content:
            score = max(score, content_overlap_similarity(node.content, content))
        score = max(
            score,
            content_overlap_similarity(
                f"{node.title}\n{node.content or ''}", f"{title}\n{content}"
            ),
        )
    elif title and node.title:
        score = max(score, content_overlap_similarity(node.title, title))
    return score


async def semantic_similar_nodes(
    db: Session,
    *,
    title: str = "",
    content: str = "",
    kind: str | None = None,
    exclude_ids: Sequence[str] | None = None,
    threshold: float | None = None,
    limit: int = 200,
    candidate_limit: int = 2000,
) -> list[tuple[float, MemoryNode]]:
    """查找与待写入内容语义相同的已有记忆（按相似度倒序）。

    注意：``limit`` 是返回结果条数上限，候选扫描范围由 ``candidate_limit`` 控制，
    避免只扫描最近 N 条而漏掉真正重复的旧记忆。
    当真实语义模型不可用（未就绪 / 降级为哈希向量）时自动退回字面相似度兜底，
    保证语义去重与 similar_existing 在任何部署环境下都可用。
    """

    if not (title or "").strip() and not (content or "").strip():
        return []
    cfg = embedding_config()
    min_sim = cfg.dedupe_semantic_threshold if threshold is None else threshold
    excluded = {str(item) for item in (exclude_ids or []) if item}

    stmt = select(MemoryNode).where(
        MemoryNode.superseded_by.is_(None),
        MemoryNode.enabled.is_(True),
    )
    if kind:
        stmt = stmt.where(MemoryNode.kind == kind)
    else:
        stmt = stmt.where(MemoryNode.kind.in_(("fact", "summary")))
    stmt = stmt.order_by(MemoryNode.updated_at.desc()).limit(max(1, int(candidate_limit)))
    candidates = [
        node
        for node in db.scalars(stmt).all()
        if node.id not in excluded and (node.content or node.title)
    ]
    if not candidates:
        return []

    model_id = ""
    query_vector: list[float] = []
    embedder = None
    if cfg.enabled:
        embedder = get_embedder()
        try:
            await embedder.ensure_loaded_async(timeout=cfg.load_timeout or None)
        except Exception:  # noqa: BLE001
            logger.debug("embedding 尚未就绪，使用字面相似度兜底")
            embedder = None

    if embedder is not None and embedder.backend != "hash":
        model_id = embedder.model_id
        passage_prefix = cfg.passage_prefix
        source_text = f"{passage_prefix}{embedding_text(title, content)}"
        try:
            vectors = await embedder.embed_async([source_text])
        except Exception:  # noqa: BLE001
            logger.exception("待写入记忆向量化失败，降级为字面相似度去重")
            vectors = []
        if vectors and vectors[0]:
            query_vector = vectors[0]
        else:
            model_id = ""

    if query_vector:
        dim = len(query_vector)
        passage_prefix = cfg.passage_prefix
        # 补齐缺失 / 过期的节点向量（内部自带失败跳过与限时），避免拿旧向量比较
        try:
            await embed_nodes(db, candidates)
        except Exception:  # noqa: BLE001
            logger.debug("补齐去重候选向量失败，继续使用已有向量")
        scored: list[tuple[float, MemoryNode]] = []
        for node in candidates:
            if node.embedding_model != model_id or not node.embedding:
                continue
            if node.embedding_dim and int(node.embedding_dim) != dim:
                continue
            expected_hash = text_hash(f"{passage_prefix}{node_embedding_text(node)}")
            if node.embedding_text_hash and node.embedding_text_hash != expected_hash:
                continue
            node_vector = decode_vector(node.embedding)
            if not node_vector or len(node_vector) != dim:
                continue
            sim = cosine_similarity(query_vector, node_vector)
            if sim >= min_sim:
                scored.append((sim, node))
        # 向量模型已生效但可能仍有少量节点缺少向量，用字面相似度补查
        if not scored:
            for node in candidates:
                sim = _lexical_match_score(node, title, content)
                if sim >= min_sim:
                    scored.append((sim, node))
    else:
        scored = []
        for node in candidates:
            sim = _lexical_match_score(node, title, content)
            if sim >= min_sim:
                scored.append((sim, node))

    scored.sort(
        key=lambda item: (item[0], float(item[1].weight or 0)), reverse=True
    )
    return scored[: max(1, int(limit))]


async def semantic_dedupe_target(
    db: Session,
    *,
    kind: str | None = None,
    title: str = "",
    content: str = "",
    exclude_ids: Sequence[str] | None = None,
    threshold: float | None = None,
) -> MemoryNode | None:
    """返回语义最相近的已有记忆节点（达到去重阈值时），否则返回 None。"""

    matches = await semantic_similar_nodes(
        db,
        title=title,
        content=content,
        kind=kind,
        exclude_ids=exclude_ids,
        threshold=threshold,
    )
    return matches[0][1] if matches else None


def exported_embeddings(db: Session, limit: int = 500) -> list[dict[str, Any]]:
    """导出节点向量，供后续可视化（如降维投影）使用。"""

    rows = list(
        db.scalars(
            select(MemoryNode)
            .where(MemoryNode.embedding.is_not(None))
            .order_by(MemoryNode.created_at.desc())
            .limit(limit)
        ).all()
    )
    return [
        {
            "id": node.id,
            "kind": node.kind,
            "title": node.title,
            "session_id": node.session_id,
            "model": node.embedding_model or "",
            "dim": node.embedding_dim or 0,
            "embedding": [round(v, 6) for v in decode_vector(node.embedding)],
        }
        for node in rows
    ]


async def embedding_backfill_loop(
    stop_event: asyncio.Event,
    *,
    interval: float = 1800.0,
) -> None:
    """后台任务：启动后补全缺失向量，之后定期检查新增/变更节点。"""

    from ..db import SessionLocal

    if not embedding_config().auto_backfill:
        logger.info("记忆向量自动补全已关闭（embedding.auto_backfill=false）")
        return
    # 启动后稍作等待，避免和首屏请求争抢资源
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=5.0)
    except asyncio.TimeoutError:
        pass
    if stop_event.is_set():
        return

    while not stop_event.is_set():
        try:
            cfg = embedding_config()
            with SessionLocal() as db:
                result = await backfill_embeddings(db, limit=cfg.backfill_limit)
            if result.get("embedded"):
                logger.info(
                    "记忆向量补全：本次 +%s，剩余 %s（模型=%s，backend=%s）",
                    result.get("embedded"),
                    result.get("remaining"),
                    result.get("model"),
                    result.get("backend"),
                )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("记忆向量补全任务异常")
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
        except asyncio.TimeoutError:
            pass
