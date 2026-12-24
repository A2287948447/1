"""记忆检索：判定是否需要记忆 → 关键词命中 → 沿关系展开可追溯路径。"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from pi_agent.agent_core import Model

from ..config import settings
from ..models import ChatSession, MemoryNode
from .graph import (
    all_nodes,
    build_paths,
    channel_from_external_key,
    channel_label,
    content_hash,
    content_overlap_similarity,
    effective_weight,
    format_node_time,
    normalize_channel,
    serialize_node,
    time_decay_factor,
    truncate_text,
)
from .embedding import (
    average_vectors,
    cosine_similarity,
    decode_vector,
    embed_query,
    embedding_config,
)
from .llm import complete_json

TOKEN_RE = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]+")
CJK_RE = re.compile(r"[\u4e00-\u9fff]")
# 明显的“回忆/跨对话”提问特征：即使判定器认为不需要记忆，也强制尝试一次检索
MEMORY_CUE_RE = re.compile(
    r"之前|上次|以前|先前|记得|回忆|历史|聊过|说过|提过|告诉过|"
    r"另一个对话|别的对话|其他对话|其它对话|跨对话|跨会话|记忆|我们讨论"
)

KIND_LABELS = {"raw": "原始对话", "tool": "工具调用", "fact": "事实资料", "summary": "AI 总结", "task": "定时任务"}
# 自动注入只展示结论型记忆；raw / tool 是过程日志，不应占用记忆上下文
RETRIEVABLE_KINDS = ("fact", "summary", "task")
RELATION_LABELS = {"inference": "推理", "support": "支撑", "reference": "引用"}

PLANNER_SYSTEM = """你是记忆检索判定器。判断用户这次提问是否需要查阅长期记忆图谱。
知识图谱记忆在所有对话之间共享，既包含当前会话，也包含其他历史会话的内容。
这些会话可能来自不同的端（网页端、QQ 单聊、QQ 群聊、本地 CLI 等），每个会话都有概括其内容的名字。
凡是提问涉及用户过往偏好、历史信息、既有结论、之前或其他对话里讨论过的内容，
以及“你记得吗”“我们之前聊过什么”“另一个对话里我说过什么”等回忆类请求，都必须判定 need_memory=true。
闲聊、常识问答、纯代码或数学问题不需要检索。
严格只输出 JSON，不要解释：
{"need_memory": true 或 false, "queries": ["用于检索的关键词组", "..."]}
queries 不超过 3 条，每条是简短关键词或短语，尽量用记忆标题/正文中可能出现的实词。"""


def tokenize(text: str) -> set[str]:
    tokens: set[str] = set()
    for match in TOKEN_RE.finditer((text or "").lower()):
        token = match.group(0)
        if CJK_RE.match(token[0]):
            if len(token) == 1:
                tokens.add(token)
            else:
                tokens.update(token[i : i + 2] for i in range(len(token) - 1))
        else:
            tokens.add(token)
    return tokens


def _score(node: MemoryNode, tokens: set[str]) -> float:
    if not tokens:
        return 0.0
    title_tokens = tokenize(node.title)
    content_tokens = tokenize(node.content[:800])
    title_hit = len(tokens & title_tokens)
    content_hit = len(tokens & content_tokens)
    if title_hit == 0 and content_hit == 0:
        return 0.0
    base = title_hit * 3.0 + content_hit * 1.0
    if node.kind == "summary":
        base *= 1.3
    elif node.kind == "fact":
        base *= 1.1
    elif node.kind == "task":
        base *= 1.25
    return base * (0.5 + effective_weight(node))


def _node_field(node: Any, name: str) -> Any:
    if isinstance(node, dict):
        return node.get(name)
    return getattr(node, name, None)


def _same_cluster(a: Any, b: Any, threshold: float = 0.85) -> bool:
    """判断两条记忆是否属于同一主题 cluster（用于注入侧去重）。"""

    if _node_field(a, "id") == _node_field(b, "id"):
        return True
    topic_a = _node_field(a, "topic_key") or ""
    topic_b = _node_field(b, "topic_key") or ""
    if topic_a and topic_b and topic_a == topic_b:
        return True
    hash_a = _node_field(a, "content_hash") or content_hash(str(_node_field(a, "content") or ""))
    hash_b = _node_field(b, "content_hash") or content_hash(str(_node_field(b, "content") or ""))
    if hash_a and hash_b and hash_a == hash_b:
        return True
    content_a = str(_node_field(a, "content") or "")
    content_b = str(_node_field(b, "content") or "")
    if content_overlap_similarity(content_a, content_b) >= threshold:
        return True
    title_a = str(_node_field(a, "title") or "")
    title_b = str(_node_field(b, "title") or "")
    if content_overlap_similarity(f"{title_a}\n{content_a}", f"{title_b}\n{content_b}") >= threshold:
        return True
    # 向量语义去重：措辞不同但语义相近的同主题记忆在注入侧只保留一条
    if _node_embedding_similarity(a, b) >= embedding_config().dedupe_semantic_threshold:
        return True
    return False


def _node_embedding_similarity(a: Any, b: Any) -> float:
    if isinstance(a, dict) or isinstance(b, dict):
        return 0.0
    blob_a = _node_field(a, "embedding")
    blob_b = _node_field(b, "embedding")
    if not blob_a or not blob_b:
        return 0.0
    model_a = _node_field(a, "embedding_model")
    model_b = _node_field(b, "embedding_model")
    if not model_a or model_a != model_b:
        return 0.0
    dim_a = int(_node_field(a, "embedding_dim") or 0)
    dim_b = int(_node_field(b, "embedding_dim") or 0)
    if not dim_a or (dim_b and dim_a != dim_b):
        return 0.0
    vec_a = decode_vector(blob_a)
    vec_b = decode_vector(blob_b)
    if not vec_a or len(vec_a) != len(vec_b):
        return 0.0
    return cosine_similarity(vec_a, vec_b)


def dedupe_ranked_nodes(nodes: list[MemoryNode]) -> list[MemoryNode]:
    """注入 / 检索前去重：同一 topic/cluster 只保留权重最高的一条。"""

    clusters: list[dict[str, Any]] = []
    for index, node in enumerate(nodes):
        placed = False
        for cluster in clusters:
            if any(_same_cluster(node, member) for member in cluster["members"]):
                cluster["members"].append(node)
                if float(node.weight or 0) > float(cluster["rep"].weight or 0):
                    cluster["rep"] = node
                placed = True
                break
        if not placed:
            clusters.append({"members": [node], "rep": node, "order": index})
    clusters.sort(key=lambda cluster: cluster["order"])
    return [cluster["rep"] for cluster in clusters]


def _dedupe_paths(paths: list[dict[str, Any]]) -> list[dict[str, Any]]:
    kept: list[dict[str, Any]] = []
    seen_leaves: list[dict[str, Any]] = []
    for path in paths:
        nodes = path.get("nodes") or []
        if not nodes:
            continue
        leaf = nodes[-1]
        if any(_same_cluster(leaf, existing) for existing in seen_leaves):
            continue
        seen_leaves.append(leaf)
        kept.append(path)
    return kept


def _decay_rank_factor(node: MemoryNode) -> float:
    # 陈旧节点排序降权（范围 0.7 ~ 1.0），但阈值判定仍用原始语义相似度
    return 0.6 + 0.4 * time_decay_factor(node)


def _inject_allowed(
    node: Any,
    session_id: str | None,
    *,
    respect_privacy: bool = True,
) -> bool:
    """判断一条记忆是否允许自动注入到当前会话上下文。

    - raw / tool 过程日志不自动注入；
    - sensitive 不自动注入；
    - private 仅在来源会话内注入；public 可跨会话注入；定时任务节点始终可注入。
    """

    kind = str(_node_field(node, "kind") or "")
    if kind not in RETRIEVABLE_KINDS:
        return False
    if not respect_privacy or kind == "task":
        return True
    privacy = str(_node_field(node, "privacy") or "public").strip().lower()
    if privacy == "sensitive":
        return False
    if privacy == "private":
        node_session = str(_node_field(node, "session_id") or "")
        return bool(session_id and node_session and node_session == session_id)
    return True


def _path_injectable(path: dict[str, Any], session_id: str | None) -> bool:
    nodes = path.get("nodes") or []
    if not nodes:
        return False
    if not _inject_allowed(nodes[-1], session_id, respect_privacy=True):
        return False
    # 路径上的中间证据也不得跨会话泄漏 private / sensitive 内容
    for node in nodes:
        privacy = str(_node_field(node, "privacy") or "public").strip().lower()
        kind = str(_node_field(node, "kind") or "")
        if privacy == "sensitive":
            return False
        if privacy == "private" and kind != "task":
            node_session = str(_node_field(node, "session_id") or "")
            if not (session_id and node_session and node_session == session_id):
                return False
    return True


def _mark_recalled(db: Session, nodes: list[MemoryNode]) -> None:
    """记录召回时间与次数，供后续时间表减判断记忆是否仍活跃。"""

    if not nodes:
        return
    now = datetime.now(timezone.utc)
    for node in nodes:
        node.last_recalled_at = now
        node.last_accessed_at = now
        node.recall_count = int(node.recall_count or 0) + 1
    try:
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()


def search_nodes(
    db: Session,
    queries: list[str],
    limit: int = 8,
    *,
    kinds: list[str] | None = None,
    session_id: str | None = None,
    respect_privacy: bool = False,
) -> list[MemoryNode]:
    """关键词检索（同步，保留作为无向量时的兼容路径）。"""

    tokens: set[str] = set()
    for query in queries:
        tokens |= tokenize(query)
    if not tokens:
        return []

    selected_kinds = kinds or list(RETRIEVABLE_KINDS)
    scored: list[tuple[float, MemoryNode]] = []
    for node in all_nodes(
        db, selected_kinds, limit=2000, only_enabled=True, exclude_superseded=True
    ):
        if respect_privacy and not _inject_allowed(
            node, session_id, respect_privacy=respect_privacy
        ):
            continue
        score = _score(node, tokens)
        if score > 0:
            scored.append((score, node))
    scored.sort(key=lambda item: item[0], reverse=True)
    ranked = dedupe_ranked_nodes([node for _, node in scored])
    return ranked[:limit]


def _node_vector(node: MemoryNode, model_id: str, dim: int) -> list[float]:
    if not model_id or not node.embedding or node.embedding_model != model_id:
        return []
    if dim and node.embedding_dim and node.embedding_dim != dim:
        return []
    return decode_vector(node.embedding)


async def search_nodes_hybrid(
    db: Session,
    queries: list[str],
    limit: int = 8,
    *,
    kinds: list[str] | None = None,
    session_id: str | None = None,
    respect_privacy: bool = False,
) -> list[MemoryNode]:
    """混合检索：关键词得分 + 本地 embedding 语义相似度（RAG 召回）。"""

    tokens: set[str] = set()
    for query in queries:
        tokens |= tokenize(query)

    cfg = embedding_config()
    model_id = ""
    query_vector: list[float] = []
    if cfg.enabled:
        try:
            model_id, vectors = await embed_query(queries or [""])
            query_vector = average_vectors(vectors)
        except Exception:  # noqa: BLE001
            model_id, query_vector = "", []

    if not tokens and not query_vector:
        return []

    selected_kinds = kinds or list(RETRIEVABLE_KINDS)
    nodes = [
        node
        for node in all_nodes(
            db, selected_kinds, limit=2000, only_enabled=True, exclude_superseded=True
        )
        if not respect_privacy
        or _inject_allowed(node, session_id, respect_privacy=respect_privacy)
    ]
    kw_scores: dict[str, float] = {}
    max_kw = 0.0
    if tokens:
        for node in nodes:
            score = _score(node, tokens)
            if score > 0:
                kw_scores[node.id] = score
                max_kw = max(max_kw, score)

    vector_weight = cfg.vector_weight if query_vector else 0.0
    threshold = cfg.semantic_threshold
    dim = len(query_vector)
    scored: list[tuple[float, MemoryNode]] = []
    for node in nodes:
        kw = kw_scores.get(node.id, 0.0)
        kw_norm = kw / max_kw if max_kw > 0 and kw > 0 else 0.0
        sim = 0.0
        if query_vector:
            node_vector = _node_vector(node, model_id, dim)
            if node_vector:
                sim = cosine_similarity(query_vector, node_vector)
        if kw <= 0 and sim < threshold:
            continue
        if kw <= 0 and sim <= 0:
            continue
        total = (1.0 - vector_weight) * kw_norm + vector_weight * max(0.0, sim)
        if total > 0:
            scored.append((total * _decay_rank_factor(node), node))
    scored.sort(key=lambda item: item[0], reverse=True)
    ranked = dedupe_ranked_nodes([node for _, node in scored])
    return ranked[:limit]


async def semantic_search(
    db: Session,
    question: str,
    limit: int = 8,
    *,
    threshold: float | None = None,
    kinds: list[str] | None = None,
    session_id: str | None = None,
    respect_privacy: bool = False,
) -> list[MemoryNode]:
    """纯语义检索：相似度达到阈值的节点（用于判定器漏判时的 RAG 兼底）。"""

    cfg = embedding_config()
    if not cfg.enabled or not (question or "").strip():
        return []
    try:
        model_id, vectors = await embed_query([question[:2000]])
    except Exception:  # noqa: BLE001
        return []
    if not vectors or not vectors[0]:
        return []
    query_vector = vectors[0]
    min_sim = cfg.semantic_threshold if threshold is None else threshold
    selected_kinds = kinds or list(RETRIEVABLE_KINDS)
    scored: list[tuple[float, MemoryNode]] = []
    for node in all_nodes(
        db, selected_kinds, limit=2000, only_enabled=True, exclude_superseded=True
    ):
        if respect_privacy and not _inject_allowed(
            node, session_id, respect_privacy=respect_privacy
        ):
            continue
        node_vector = _node_vector(node, model_id, len(query_vector))
        if not node_vector:
            continue
        sim = cosine_similarity(query_vector, node_vector)
        if sim >= min_sim:
            scored.append((sim * _decay_rank_factor(node), node))
    scored.sort(key=lambda item: item[0], reverse=True)
    ranked = dedupe_ranked_nodes([node for _, node in scored])
    return ranked[:limit]


async def plan_retrieval(
    *,
    model: Model,
    api_key: str,
    question: str,
) -> list[str]:
    payload = await complete_json(
        model=model,
        api_key=api_key,
        system_prompt=PLANNER_SYSTEM,
        user_prompt=f"用户提问：\n{question[:1200]}",
        timeout=45.0,
    )
    if not payload or not payload.get("need_memory"):
        return []
    queries = [
        str(item).strip()
        for item in (payload.get("queries") or [])
        if str(item).strip()
    ]
    return queries[:3] or [question[:60]]


def format_path(path: dict[str, Any]) -> str:
    nodes = path["nodes"]
    edges = path["edges"]
    pieces = [nodes[0]["title"]]
    for index, edge in enumerate(edges):
        relation = RELATION_LABELS.get(edge["relation"], edge["relation"])
        reason = edge.get("reason") or "未说明原因"
        pieces.append(f" --{relation}（{reason}）--> {nodes[index + 1]['title']}")
    return "".join(pieces)


def session_meta_map(db: Session, session_ids: set[str]) -> dict[str, dict[str, str]]:
    """从会话表取会话名字与来源端，用于标注记忆出处。"""

    ids = [session_id for session_id in session_ids if session_id]
    if not ids:
        return {}
    result: dict[str, dict[str, str]] = {}
    for session in db.scalars(select(ChatSession).where(ChatSession.id.in_(ids))).all():
        channel = normalize_channel(
            session.channel or channel_from_external_key(session.external_key)
        )
        result[session.id] = {
            "title": (session.title or "").strip() or (session.summary or "").strip()[:60],
            "summary": (session.summary or "").strip(),
            "channel": channel,
            "channel_label": channel_label(channel),
        }
    return result


def _format_iso_time(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        return format_node_time(datetime.fromisoformat(text)) or text
    except ValueError:
        return text


def format_context(
    paths: list[dict[str, Any]],
    current_session_id: str | None = None,
    session_meta: dict[str, dict[str, str]] | None = None,
) -> str:
    if not paths:
        return ""

    blocks: list[str] = []
    for index, path in enumerate(paths, start=1):
        nodes = path["nodes"]
        leaf = nodes[-1]
        kind = KIND_LABELS.get(leaf["kind"], leaf["kind"])
        content = truncate_text(leaf.get("content") or "", 300)

        sid = str(leaf.get("session_id") or "")
        meta = (session_meta or {}).get(sid, {})
        session_title = str(leaf.get("session_title") or meta.get("title") or "").strip()
        channel = str(leaf.get("session_channel") or meta.get("channel") or "").strip()
        channel_text = channel_label(channel) if channel else ""

        source_parts: list[str] = []
        if current_session_id and sid:
            source_parts.append("来源=本对话" if sid == current_session_id else "来源=其他对话")
        elif current_session_id:
            source_parts.append("来源=其他对话")
        if channel_text:
            source_parts.append(f"来源端={channel_text}")
        if session_title:
            source_parts.append(f"会话名称=「{session_title[:40]}」")
        if sid:
            source_parts.append(f"会话id={sid[:8]}")
        source = (" " + " ".join(source_parts)) if source_parts else ""

        time_parts: list[str] = []
        created_text = _format_iso_time(leaf.get("created_at"))
        updated_text = _format_iso_time(leaf.get("updated_at"))
        if created_text:
            time_parts.append(f"记录时间={created_text}")
        if updated_text and updated_text != created_text:
            time_parts.append(f"更新时间={updated_text}")

        block = [
            f"[记忆 {index}] 类型={kind} 权重={leaf['weight']} 隐私={leaf['privacy']}{source}",
            f"标题：{leaf['title']}",
        ]
        if time_parts:
            block.append("时间：" + "；".join(time_parts))
        if content:
            block.append(f"内容：{content}")
        if path["edges"]:
            block.append(f"路径：{format_path(path)}")
        blocks.append("\n".join(block))

    body = "\n\n".join(blocks)[:4000]
    return (
        "\n\n## 长期记忆（跨对话共享的知识图谱，可追溯）\n"
        "以下记忆来自全量知识图谱，可能出自本对话，也可能出自其他历史对话（跨对话共享）。\n"
        "每条记忆都标注了来源：是本次对话（来源=本对话）还是其他对话（来源=其他对话）、\n"
        "来自哪个端（来源端，如网页端 / QQ 单聊 / QQ 群聊 / 本地 CLI）、以及该会话的名字（会话名称）。\n"
        "回答涉及信息出处时，请用会话名称与来源端向用户说明该信息来自哪个对话/哪个端，\n"
        "不要把其他端或其他会话的信息当作本次对话的内容。\n"
        "如果这些记忆与当前问题相关，请直接参考并作答，可以说明信息来自之前的对话；"
        "不要说系统无法跨对话读取记忆。只有当下方确实没有相关条目时，才如实说明没有找到相关记录。\n"
        "隐私字段语义：public 可跨会话注入；private 仅在来源会话内注入；sensitive 不自动注入（需要时可用 search_memory 主动检索）。\n"
        "每条记忆都带有「记录时间 / 更新时间」（北京时间与相对时间）。请据此判断信息的新旧：\n"
        "时间较早的记录属于已经发生的历史信息或已完成事项，不要把它当作尚未执行的待办或当前计划；\n"
        "同一主题有新旧多条记录时，优先采用时间更近的一条。\n"
        "回答时不要照抄路径描述；如与本次对话冲突，以用户最新说法为准。\n\n"
        f"{body}\n"
    )


async def prepare_context(
    db: Session,
    *,
    model: Model,
    api_key: str,
    question: str,
    session_id: str | None = None,
) -> dict[str, Any]:
    """返回 {used, queries, nodes, paths, context}；任何异常都由调用方兜底。"""

    queries = await plan_retrieval(model=model, api_key=api_key, question=question)
    if not queries:
        # 判定器可能漏判回忆类提问：出现明显线索时仍用原问题兜底检索
        if MEMORY_CUE_RE.search(question):
            queries = [question[:60]]
        else:
            # 没有关键词线索时，用本地 embedding 语义相似度再做一次 RAG 兜底
            semantic_seeds = await semantic_search(
                db,
                question,
                limit=settings.memory_max_context_nodes,
                session_id=session_id,
                respect_privacy=True,
            )
            if not semantic_seeds:
                return {"used": False, "queries": [], "nodes": [], "paths": [], "context": ""}
            paths = _dedupe_paths(
                [
                    path
                    for path in build_paths(
                        db,
                        [node.id for node in semantic_seeds],
                        max_hops=2,
                        max_paths=6,
                        only_enabled=True,
                        exclude_superseded=True,
                    )
                    if _path_injectable(path, session_id)
                ]
            )
            _mark_recalled(db, semantic_seeds)
            session_ids = {node.session_id for node in semantic_seeds if node.session_id}
            for path in paths:
                for node in path.get("nodes") or []:
                    sid = str(node.get("session_id") or "")
                    if sid:
                        session_ids.add(sid)
            payload = {
                "used": True,
                "queries": [question[:60]],
                "nodes": [serialize_node(node) for node in semantic_seeds],
                "paths": paths,
                "context": format_context(
                    paths,
                    current_session_id=session_id,
                    session_meta=session_meta_map(db, session_ids),
                ),
            }
            return payload

    seeds = await search_nodes_hybrid(
        db,
        queries,
        limit=settings.memory_max_context_nodes,
        session_id=session_id,
        respect_privacy=True,
    )
    if not seeds:
        # 关键词没命中时，用完整问题再检索一次，提高跨对话记忆的召回率
        fallback = [question[:200]]
        if fallback != queries:
            seeds = await search_nodes_hybrid(
                db,
                fallback,
                limit=settings.memory_max_context_nodes,
                session_id=session_id,
                respect_privacy=True,
            )
            if seeds:
                queries = fallback
    if not seeds:
        return {"used": False, "queries": queries, "nodes": [], "paths": [], "context": ""}

    paths = _dedupe_paths(
        [
            path
            for path in build_paths(
                db,
                [node.id for node in seeds],
                max_hops=2,
                max_paths=6,
                only_enabled=True,
                exclude_superseded=True,
            )
            if _path_injectable(path, session_id)
        ]
    )
    _mark_recalled(db, seeds)
    session_ids: set[str] = {node.session_id for node in seeds if node.session_id}
    for path in paths:
        for node in path.get("nodes") or []:
            sid = str(node.get("session_id") or "")
            if sid:
                session_ids.add(sid)
    meta = session_meta_map(db, session_ids)
    payload = {
        "used": True,
        "queries": queries,
        "nodes": [serialize_node(node) for node in seeds],
        "paths": paths,
        "context": format_context(
            paths,
            current_session_id=session_id,
            session_meta=meta,
        ),
    }
    return payload
