"""对话结束后：判断是否入库，抽取总结/事实节点与关系。"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from pi_agent.agent_core import Model

from ..config import settings
from ..models import ChatSession, MemoryNode, Message, utcnow
from .graph import (
    DEDUPE_SIMILARITY_THRESHOLD,
    channel_from_external_key,
    channel_label,
    clamp_weight,
    content_hash,
    content_overlap_similarity,
    ensure_edge,
    node_time_text,
    normalize_channel,
    normalize_kind,
    normalize_key,
    normalize_privacy,
    normalize_topic_key,
    normalize_write_path,
    serialize_node,
    supersede_node,
    upsert_node,
)
from .llm import complete_json
from .embedding import embed_nodes, semantic_dedupe_target
from .retriever import search_nodes_hybrid

logger = logging.getLogger(__name__)

# create_scheduled_task 工具的返回文本中包含「任务节点 id：<id>」，用于把任务节点挂到创建它的对话上
_TASK_NODE_ID_RE = re.compile(r"任务节点\s*id\s*[：:]\s*([0-9a-zA-Z_-]{6,})")
# save_memory 工具的返回文本中包含「记忆节点 id：<id>」，用于把新记忆挂到本轮对话上
_MEMORY_NODE_ID_RE = re.compile(r"记忆节点\s*id\s*[：:]\s*([0-9a-zA-Z_-]{6,})")

EXTRACT_SYSTEM = """你是知识图谱记忆整理器。输入是一轮对话（用户提问 + 助手回答），判断是否值得写入长期记忆并抽取节点与关系。
知识图谱在所有对话之间共享：下面给出的“已有记忆”可能来自本会话，也可能来自其他历史会话，可以合并到其中。

写入规则：
- 只记录有长期价值的信息：用户偏好、长期目标、稳定事实、已确认的结论、重要背景；
- 寒暄、一次性操作、临时细节不要写入（should_store=false）；
- 原始对话节点 raw 与工具调用节点 tool 都由系统自动保存，你不需要输出；
- 定时任务节点 task 由定时任务系统（create_scheduled_task 等工具）自动维护，你不需要输出或修改；
- Agent 用 save_memory / update_memory 主动写入的记忆节点已由系统保存（写入路径为 explicit，保真度高于自动抽取）；
  如果它出现在“已有记忆”“本轮参考的已有记忆”或“本轮已通过工具写入的长期记忆”中，
  直接通过 merge_into 合并更新，不要重复创建；
- 去重与主题键：每个抽取节点请填写稳定、简短的 topic_key（例如 pref:reply_style、env:container_font），
  同一主题（包括不同会话/不同端的同一事项）必须复用相同的 topic_key；系统会按 topic_key 与正文相似度自动合并，
  无需为措辞差异另建节点；
- 版本替代：如果本轮的结论推翻了某条已有记忆（旧结论已过时/已被修正），把旧节点 id 填进 supersedes；
  如果只是同一结论的补充，则沿用 merge_into / topic_key 合并而不是新建；
- 过程稿（探索、尝试、排查中间步骤）不要写入；只记录最终可复用的结论；
- should_store 只控制是否额外抽取 fact / summary 节点；
- 工具调用节点已自动挂在 raw 上，若需要可以把它作为证据（source 填其 id）去支撑你抽取的结论；
- 节点分两类：fact（需要外部资料或工具才能得到的事实信息，如具体数据、出处）；
  summary（从对话中总结出的可复用结论，标题要短）；
- 若给出了“工具结果”（如联网搜索），把其中值得长期保留的事实抽成 fact 节点，
  并用 support 关系指向它支撑的 summary 结论；
- 关系两类：inference（由证据推理出结论，source 是证据，target 是结论）；
  support（外部资料支撑结论，source 是资料，target 是被支撑的结论）；
- 系统会自动把“本轮参考的已有记忆”用 reference 关系连到本轮 raw 上，你不需要输出；
- 每条关系必须写 reason，说明为什么成立，不超过 60 字；
- privacy 取 public / private / sensitive：public 可跨会话注入（默认，适合普通偏好/结论），
  private 仅来源会话可见，sensitive 不自动注入；
- 避免与“已有记忆 / 本轮已写入记忆 / 当天已有记忆”重复：能合并就填 merge_into，不要另建相似节点；
- weight 为 0-1，越重要越接近 1；
- 若能与“已有记忆”中的某条合并，把该条 id 填进 merge_into（只能合并语义相同的内容；不同会话/不同端的相同话题不要强行合并）；
- “已有记忆”与参考记忆都带有记录时间：时间较早的条目是历史信息（可能已完成），不要据此把旧事项重新描述成待办或新任务。

严格只输出 JSON，不要输出解释：
{"should_store": true, "nodes": [{"ref": "s1", "kind": "summary", "title": "...", "content": "...", "privacy": "public", "weight": 0.7, "topic_key": "pref:reply_style", "merge_into": "", "supersedes": ""}], "edges": [{"source": "raw", "target": "s1", "relation": "inference", "reason": "..."}]}"""


TOOL_LABELS = {
    "web_search": "联网搜索",
    "list_files": "浏览目录",
    "read_file": "读取文件",
    "write_file": "写入文件",
    "run_command": "执行命令",
    "get_file_links": "生成文件链接",
    "create_scheduled_task": "创建定时任务",
    "list_scheduled_tasks": "查看定时任务",
    "get_scheduled_task": "读取定时任务",
    "update_scheduled_task": "修改定时任务",
    "delete_scheduled_task": "删除定时任务",
    "save_memory": "写入记忆",
    "update_memory": "修改记忆",
    "search_memory": "检索记忆",
    "list_memories": "查看记忆",
    "delete_memory": "删除记忆",
    "merge_memory": "合并记忆",
}

SESSION_SUMMARY_SYSTEM = """你是会话命名器。根据本次会话的对话内容，给出一个能概括会话主题的短名字和一句内容概括。
要求：
- title：不超过 20 个字，直接体现本次对话的核心话题或目的，不要加引号或标点结尾；
- summary：不超过 100 字，概括会话讨论的主要内容与结论；
- 严格按照用户的主题命名，不要用“新会话”“对话”等泛称。

严格只输出 JSON：
{"title": "...", "summary": "..."}"""


def session_meta(db: Session, session_id: str | None) -> tuple[str | None, str | None]:
    """返回会话元数据（会话名称、来源端），供写入 / 检索记忆时标注。"""

    if not session_id:
        return None, None
    session = db.get(ChatSession, session_id)
    if session is None:
        return None, None
    channel = normalize_channel(session.channel or channel_from_external_key(session.external_key))
    title = (session.title or "").strip()
    if not title or title == "新会话":
        title = (session.summary or "").strip()[:60] or "未命名会话"
    return title[:200], channel


async def refresh_session_summary(
    db: Session,
    *,
    model: Model,
    api_key: str,
    session_id: str,
) -> dict[str, Any] | None:
    """每轮对话后生成会话名字与内容概括，并同步到该会话已有记忆节点的元数据。

    失败只记录日志，不影响对话。
    """

    session = db.get(ChatSession, session_id)
    if session is None:
        return None

    channel = normalize_channel(session.channel or channel_from_external_key(session.external_key))
    if session.channel != channel:
        session.channel = channel

    rows = list(
        db.scalars(
            select(Message)
            .where(Message.session_id == session_id)
            .order_by(Message.id.desc())
            .limit(12)
        ).all()
    )
    rows.reverse()
    transcript_lines = [
        f"{'用户' if row.role == 'user' else '助手'}：{(row.content or '').strip()[:600]}"
        for row in rows
        if (row.content or "").strip()
    ]
    if not transcript_lines:
        db.commit()
        return {
            "title": session.title,
            "summary": session.summary,
            "channel": channel,
            "channel_label": channel_label(channel),
            "updated_nodes": 0,
        }

    title = ""
    summary = ""
    try:
        payload = await complete_json(
            model=model,
            api_key=api_key,
            system_prompt=SESSION_SUMMARY_SYSTEM,
            user_prompt=(
                f"当前名称：{session.title}\n"
                f"来源端：{channel_label(channel)}\n\n"
                "对话内容：\n" + "\n".join(transcript_lines)[:4000]
            ),
            timeout=45.0,
        )
        if isinstance(payload, dict):
            title = str(payload.get("title") or "").strip().strip("「」\"'")
            summary = str(payload.get("summary") or "").strip()
    except Exception:  # noqa: BLE001
        logger.exception("会话 %s 命名失败，使用现有标题", session_id)

    if not title:
        fallback = transcript_lines[0].split("：", 1)[-1].strip()
        title = fallback.splitlines()[0][:20] if fallback else session.title
    if len(title) > 40:
        title = title[:40]
    if summary:
        session.summary = summary[:400]
    if title and (session.auto_title or not (session.title or "").strip() or session.title == "新会话"):
        session.title = title
    db.flush()

    nodes = list(
        db.scalars(select(MemoryNode).where(MemoryNode.session_id == session_id)).all()
    )
    for node in nodes:
        node.session_title = (session.title or "").strip()[:200] or None
        node.session_channel = channel
    db.commit()
    logger.info(
        "会话 %s 已命名：%s（%s，同步 %s 个记忆节点）",
        session_id,
        session.title,
        channel_label(channel),
        len(nodes),
    )
    return {
        "title": session.title,
        "summary": session.summary,
        "channel": channel,
        "channel_label": channel_label(channel),
        "updated_nodes": len(nodes),
    }


def _tool_args_text(args: Any) -> str:
    if args is None or args == "":
        return ""
    if isinstance(args, str):
        return args.strip()[:1000]
    try:
        return json.dumps(args, ensure_ascii=False, sort_keys=True)[:1000]
    except (TypeError, ValueError):
        return str(args)[:1000]


async def _embed_nodes_safe(db: Session, nodes: list[MemoryNode | None]) -> None:
    """为节点补全向量；失败不影响对话与写入。"""

    try:
        await embed_nodes(db, nodes)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        logger.exception("生成记忆向量失败")


def record_tool_call(
    db: Session,
    *,
    tool: str,
    args: Any = None,
    content: str = "",
    ok: bool = True,
    session_id: str | None = None,
    session_title: str | None = None,
    session_channel: str | None = None,
    message_id: int | None = None,
) -> MemoryNode:
    """把一次工具调用作为 tool 节点写入图谱（不去重，每次调用都留一条记录）。"""

    if session_id and (not session_title or not session_channel):
        derived_title, derived_channel = session_meta(db, session_id)
        session_title = session_title or derived_title
        session_channel = session_channel or derived_channel
    name = (tool or "tool").strip() or "tool"
    label = TOOL_LABELS.get(name, name)
    args_text = _tool_args_text(args)

    query = ""
    if isinstance(args, dict):
        raw_query = (
            args.get("query")
            or args.get("path")
            or args.get("command")
            or args.get("title")
            or args.get("node_id")
            or ""
        )
        query = str(raw_query).strip()
    title_body = f"{label}：{query}" if query else label
    title = title_body[:80]

    lines = [
        f"工具：{name}（{label}）",
        f"状态：{'成功' if ok else '失败'}",
    ]
    if args_text:
        lines.append(f"参数：{args_text}")
    result_text = (content or "").strip()
    if result_text:
        lines.append(f"结果：\n{result_text[:4000]}")

    node, _ = upsert_node(
        db,
        kind="tool",
        title=title,
        content="\n".join(lines),
        privacy="private",
        weight=0.4,
        session_id=session_id,
        session_title=session_title,
        session_channel=session_channel,
        message_id=message_id,
        dedupe=False,
        write_path="system",
    )
    return node


def _resolve_ref(db: Session, ref_map: dict[str, MemoryNode], value: Any) -> MemoryNode | None:
    ref = str(value or "").strip()
    if not ref:
        return None
    if ref in ref_map:
        return ref_map[ref]
    return db.get(MemoryNode, ref)


def _priority_match(
    nodes: list[MemoryNode],
    *,
    kind: str,
    title: str,
    content: str,
    topic_key: str | None,
) -> MemoryNode | None:
    """查找与本轮显式写入记忆同主题的节点（显式写入优先级高于自动抽取）。"""

    if not nodes:
        return None
    norm_title = normalize_key(title)
    for node in nodes:
        if node.kind != kind:
            continue
        if node.norm_key == norm_title:
            return node
        if topic_key and node.topic_key == topic_key:
            return node
    for node in nodes:
        if node.kind != kind:
            continue
        if content and node.content:
            if content_overlap_similarity(node.content, content) >= DEDUPE_SIMILARITY_THRESHOLD:
                return node
            combined_a = f"{node.title}\n{node.content}"
            combined_b = f"{title}\n{content}"
            if content_overlap_similarity(combined_a, combined_b) >= DEDUPE_SIMILARITY_THRESHOLD:
                return node
    return None


async def annotate_semantic_merges(db: Session, payload: dict[str, Any]) -> int:
    """为载荷中的 fact/summary 节点补充向量语义去重结果（写入 merge_into）。

    标题 / topic_key / 字面相似度都没命中、但语义相近时，直接指定合并目标，
    避免同一结论因措辞不同被拆成多个节点。
    """

    merged = 0
    for item in payload.get("nodes") or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("merge_into") or "").strip():
            continue
        # 明确声明要取代旧结论时不强制合并，由版本替代逻辑处理
        if str(item.get("supersedes") or "").strip():
            continue
        kind = normalize_kind(item.get("kind"))
        if kind not in {"fact", "summary"}:
            continue
        title = str(item.get("title") or "").strip()
        content = str(item.get("content") or "").strip()
        if not title and not content:
            continue
        try:
            # 不限制同 kind：summary / fact 之间语义相同也应合并，避免同一结论换类型再建一条
            target = await semantic_dedupe_target(
                db, kind=None, title=title, content=content
            )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("语义去重查询失败，继续按字面规则写入")
            continue
        if target is not None:
            item["merge_into"] = target.id
            logger.info(
                "语义去重命中：%s「%s」合并到已有节点 %s「%s」",
                kind,
                title[:40],
                target.id,
                target.title[:40],
            )
            merged += 1
    return merged


def apply_payload(
    db: Session,
    payload: dict[str, Any],
    *,
    raw_node: MemoryNode | None = None,
    session_id: str | None = None,
    session_title: str | None = None,
    session_channel: str | None = None,
    priority_node_ids: list[str] | None = None,
    write_path: str = "extract",
) -> dict[str, Any]:
    """把模型返回的节点/关系写入图谱，做去重与合并。"""

    ref_map: dict[str, MemoryNode] = {}
    if raw_node is not None:
        ref_map["raw"] = raw_node
    incoming_path = normalize_write_path(write_path)
    priority_nodes = [
        node
        for node_id in (priority_node_ids or [])
        if (node := db.get(MemoryNode, node_id)) is not None
    ]
    priority_ids = {node.id for node in priority_nodes}

    created_nodes = 0
    touched: list[dict[str, Any]] = []

    # 边缘证据节点 id -> 新节点 ref：每日整理 / 抽取未显式给会话元数据时，
    # 从证据节点（raw / fact 等）继承 session_id / 会话名称 / 来源端，保证溯源不断。
    evidence_refs: dict[str, list[str]] = {}
    for edge_item in payload.get("edges") or []:
        if not isinstance(edge_item, dict):
            continue
        target_ref = str(edge_item.get("target") or "").strip()
        source_ref = str(edge_item.get("source") or "").strip()
        if target_ref and source_ref:
            evidence_refs.setdefault(target_ref, []).append(source_ref)

    def _inherit_source(item_ref: str) -> tuple[str | None, str | None, str | None]:
        for source_ref in evidence_refs.get(item_ref, [])[:6]:
            evidence = _resolve_ref(db, ref_map, source_ref)
            if evidence is None:
                continue
            if evidence.session_id or evidence.session_title or evidence.session_channel:
                return (
                    evidence.session_id,
                    evidence.session_title,
                    evidence.session_channel,
                )
        return None, None, None

    for item in payload.get("nodes") or []:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        if not title:
            continue

        kind = normalize_kind(item.get("kind"))
        merge_into = str(item.get("merge_into") or "").strip()
        merged_node = db.get(MemoryNode, merge_into) if merge_into else None
        content = str(item.get("content") or "").strip()
        weight = clamp_weight(item.get("weight"), 0.5)
        topic_key = normalize_topic_key(item.get("topic_key"))
        raw_supersedes = str(item.get("supersedes") or "").strip()
        supersedes_node = _resolve_ref(db, ref_map, raw_supersedes) if raw_supersedes else None
        supersedes_id = supersedes_node.id if supersedes_node is not None else raw_supersedes or None

        item_ref = str(item.get("ref") or "").strip()
        item_session_id, item_session_title, item_session_channel = session_id, session_title, session_channel
        if not (item_session_id and item_session_title and item_session_channel):
            inherited_id, inherited_title, inherited_channel = _inherit_source(item_ref)
            item_session_id = item_session_id or inherited_id
            item_session_title = item_session_title or inherited_title
            item_session_channel = item_session_channel or inherited_channel

        if merged_node is None and priority_nodes:
            merged_node = _priority_match(
                priority_nodes,
                kind=kind,
                title=title,
                content=content,
                topic_key=topic_key,
            )

        if merged_node is not None:
            is_priority = merged_node.id in priority_ids or (
                normalize_write_path(merged_node.write_path) == "explicit"
                and incoming_path != "explicit"
            )
            changed = False
            if content and (not merged_node.content or (
                not is_priority and len(content) > len(merged_node.content)
            )):
                merged_node.content = content
                merged_node.content_hash = content_hash(content) or None
                merged_node.embedding = None
                merged_node.embedding_text_hash = None
                merged_node.embedded_at = None
                changed = True
            if topic_key and not merged_node.topic_key:
                merged_node.topic_key = topic_key
                changed = True
            if item_session_id and not merged_node.session_id:
                merged_node.session_id = item_session_id
                changed = True
            if item_session_channel and not merged_node.session_channel:
                merged_node.session_channel = normalize_channel(item_session_channel)
                changed = True
            if item_session_title and not merged_node.session_title:
                merged_node.session_title = item_session_title.strip()[:200] or None
                changed = True
            new_weight = clamp_weight(max(merged_node.weight, weight))
            if abs(new_weight - merged_node.weight) > 1e-6:
                merged_node.weight = new_weight
                changed = True
            if supersedes_id and supersedes_id != merged_node.id:
                if supersede_node(db, supersedes_id, merged_node, "自动抽取发现旧结论已被取代"):
                    changed = True
            if changed:
                merged_node.updated_at = utcnow()
            db.flush()
            node, created = merged_node, False
        else:
            node, created = upsert_node(
                db,
                kind=kind,
                title=title,
                content=content,
                privacy=normalize_privacy(item.get("privacy")),
                weight=weight,
                session_id=item_session_id,
                session_title=item_session_title,
                session_channel=item_session_channel,
                topic_key=topic_key,
                supersedes=supersedes_id,
                write_path=incoming_path,
            )
        if created:
            created_nodes += 1

        ref = str(item.get("ref") or "").strip()
        if ref:
            ref_map[ref] = node
        if node.id not in priority_ids:
            priority_nodes.append(node)
            priority_ids.add(node.id)
        touched.append(serialize_node(node))

    created_edges = 0
    for item in payload.get("edges") or []:
        if not isinstance(item, dict):
            continue
        source = _resolve_ref(db, ref_map, item.get("source"))
        target = _resolve_ref(db, ref_map, item.get("target"))
        edge, created = ensure_edge(
            db,
            source=source,
            target=target,
            relation=str(item.get("relation") or "inference"),
            reason=str(item.get("reason") or "").strip(),
            weight=clamp_weight(item.get("weight"), 0.5),
            privacy=normalize_privacy(item.get("privacy")),
        )
        if edge is not None and created:
            created_edges += 1

    db.commit()
    return {"created_nodes": created_nodes, "created_edges": created_edges, "nodes": touched}


async def ingest_turn(
    db: Session,
    *,
    model: Model,
    api_key: str,
    session_id: str,
    user_text: str,
    assistant_text: str,
    message_id: int | None = None,
    tool_notes: list[str] | None = None,
    tool_calls: list[dict[str, Any]] | None = None,
    referenced_nodes: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """一轮对话结束后调用；失败只记录日志，不影响对话。"""

    sess_title, sess_channel = session_meta(db, session_id)

    # 每一轮原始对话都先落库为 raw 节点，不依赖模型判断或抽取是否成功。
    raw_title = (user_text.strip().splitlines()[0] if user_text.strip() else "对话")[:60]
    raw_lines: list[str] = []
    if user_text.strip():
        raw_lines.append(f"用户：{user_text.strip()}")
    if assistant_text.strip():
        raw_lines.append(f"助手：{assistant_text.strip()}")
    raw_node, _ = upsert_node(
        db,
        kind="raw",
        title=raw_title,
        content="\n\n".join(raw_lines),
        privacy="private",
        weight=0.3,
        session_id=session_id,
        session_title=sess_title,
        session_channel=sess_channel,
        message_id=message_id,
        dedupe=False,
        write_path="system",
    )
    db.commit()
    turn_nodes: list[MemoryNode | None] = [raw_node]

    # 每次工具调用都要有一个 tool 节点，并与本轮 raw 节点建立 support 关系。
    tool_block_lines: list[str] = []
    entries: list[dict[str, Any]] = []
    for entry in tool_calls or []:
        if isinstance(entry, dict):
            entries.append(entry)
    for note in tool_notes or []:
        if str(note or "").strip():
            entries.append({"note": str(note)})

    task_link_edges = 0
    explicit_memory_ids: list[str] = []
    for entry in entries:
        node: MemoryNode | None = None
        node_id = str(entry.get("node_id") or "").strip()
        if node_id:
            node = db.get(MemoryNode, node_id)
        tool_name = str(entry.get("tool") or "").strip()
        tool_content = str(entry.get("content") or "")
        if node is None:
            note = str(entry.get("note") or "").strip()
            if note:
                if note.startswith("["):
                    head, _, rest = note.partition("]")
                    tool_name = tool_name or head.lstrip("[").strip()
                    tool_content = tool_content or rest.strip()
                else:
                    tool_content = tool_content or note
            node = record_tool_call(
                db,
                tool=tool_name or "tool",
                args=entry.get("args"),
                content=tool_content,
                ok=bool(entry.get("ok", True)),
                session_id=session_id,
                session_title=sess_title,
                session_channel=sess_channel,
                message_id=message_id,
            )
        turn_nodes.append(node)
        ensure_edge(
            db,
            source=node,
            target=raw_node,
            relation="support",
            reason=f"工具 {node.title} 的调用结果支撑本轮回答",
            weight=0.5,
            privacy="private",
        )
        # 本轮对话创建了定时任务时，把本轮 raw 与对应的 task 节点连起来，
        # 这样在图谱里可以从“发起创建的对话”直接追溯到定时任务。
        if tool_name == "create_scheduled_task" and bool(entry.get("ok", True)):
            match = _TASK_NODE_ID_RE.search(tool_content or "")
            task_node = db.get(MemoryNode, match.group(1)) if match else None
            if task_node is not None and task_node.kind == "task":
                edge, created = ensure_edge(
                    db,
                    source=raw_node,
                    target=task_node,
                    relation="reference",
                    reason=f"本轮对话创建了定时任务「{task_node.title[:40]}」",
                    weight=0.6,
                    privacy="private",
                )
                if edge is not None and created:
                    task_link_edges += 1
        # 本轮对话通过 save_memory / update_memory 主动读写记忆时，把本轮 raw 与该记忆节点连起来，
        # 便于从对话追溯到它写入或修改的记忆。
        if tool_name in {"save_memory", "update_memory"} and bool(entry.get("ok", True)):
            match = _MEMORY_NODE_ID_RE.search(tool_content or "")
            mem_node = db.get(MemoryNode, match.group(1)) if match else None
            if mem_node is not None and mem_node.kind in {"fact", "summary"}:
                action = "写入" if tool_name == "save_memory" else "修改"
                edge, created = ensure_edge(
                    db,
                    source=raw_node,
                    target=mem_node,
                    relation="reference",
                    reason=f"本轮对话通过 {tool_name} {action}记忆「{mem_node.title[:40]}」",
                    weight=0.6,
                    privacy="private",
                )
                if edge is not None and created:
                    task_link_edges += 1
                if mem_node is not None and mem_node.kind in {"fact", "summary"}:
                    if mem_node.id not in explicit_memory_ids:
                        explicit_memory_ids.append(mem_node.id)
        tool_block_lines.append(
            f"- id={node.id} [{node.kind}] {node.title}"
            f"（记录于 {node_time_text(node)}）\n  {node.content[:1500]}"
        )
    db.commit()

    # 本轮回答参考过的已有记忆节点：在它们和本轮 raw 之间建立 reference 关联，
    # 这样“参考了 N 条记忆”也能在图谱里追溯到对应的旧节点。
    referenced_lines: list[str] = []
    reference_edges = 0
    seen_refs: set[str] = set()
    for item in referenced_nodes or []:
        if isinstance(item, str):
            item = {"id": item}
        if not isinstance(item, dict):
            continue
        ref_id = str(item.get("id") or "").strip()
        if not ref_id or ref_id in seen_refs or ref_id == raw_node.id:
            continue
        seen_refs.add(ref_id)
        ref_node = db.get(MemoryNode, ref_id)
        if ref_node is None:
            continue
        edge, created = ensure_edge(
            db,
            source=ref_node,
            target=raw_node,
            relation="reference",
            reason=(
                f"本轮回答检索并参考了该记忆（{ref_node.title[:40]}"
                + (
                    f" · 来自{channel_label(ref_node.session_channel)}会话"
                    f"「{ref_node.session_title[:20]}」"
                    if ref_node.session_channel or ref_node.session_title
                    else ""
                )
                + "）"
            ),
            weight=0.5,
            privacy="private",
        )
        if edge is not None and created:
            reference_edges += 1
        referenced_lines.append(
            f"- id={ref_node.id} [{ref_node.kind}] {ref_node.title}"
            + (
                f"（来自{channel_label(ref_node.session_channel)}会话「{ref_node.session_title}」）"
                if ref_node.session_channel or ref_node.session_title
                else ""
            )
            + f"（记录于 {node_time_text(ref_node)}）"
        )
    if seen_refs:
        db.commit()
    # 先给本轮原始对话与工具调用节点生成向量，后续即使抽取失败也已入库
    await _embed_nodes_safe(db, turn_nodes)

    candidates = await search_nodes_hybrid(db, [user_text[:200]], limit=5)
    candidate_hint = "\n".join(
        f"- id={node.id} [{node.kind}] {node.title}"
        + (
            f"（来自{channel_label(node.session_channel)}会话「{node.session_title}」）"
            if node.session_channel or node.session_title
            else ""
        )
        + f"（记录于 {node_time_text(node)}）"
        for node in candidates
    ) or "（暂无）"

    tool_block = ""
    if tool_block_lines:
        tool_block = (
            "\n\n工具调用节点（系统已保存并挂到 raw 上，可抽取 fact 或以 support 关系引用）：\n"
            + "\n".join(tool_block_lines)[:4000]
        )

    explicit_block = ""
    if explicit_memory_ids:
        explicit_lines: list[str] = []
        for mem_id in explicit_memory_ids:
            mem_node = db.get(MemoryNode, mem_id)
            if mem_node is None:
                continue
            explicit_lines.append(
                f"- id={mem_node.id} [{mem_node.kind}] {mem_node.title}（写入路径=explicit）\n"
                f"  内容：{(mem_node.content or '')[:1200]}"
            )
        if explicit_lines:
            explicit_block = (
                "\n\n本轮已通过工具写入的长期记忆（写入路径 explicit，优先级高于自动抽取；"
                "相同内容必须合并到这些节点，禁止重复新建）：\n"
                + "\n".join(explicit_lines)[:3000]
            )

    referenced_block = ""
    if referenced_lines:
        referenced_block = (
            "\n\n本轮回答参考的已有记忆（系统已用 reference 关系连到本轮 raw 上，"
            "如需复用直接合并，不要重复创建相同节点）：\n"
            + "\n".join(referenced_lines)[:2000]
        )

    user_prompt = (
        f"用户提问：\n{user_text[:2000]}\n\n"
        f"助手回答：\n{assistant_text[:3000]}\n\n"
        f"已有记忆（可合并）：\n{candidate_hint}"
        f"{tool_block}"
        f"{referenced_block}"
        f"{explicit_block}"
    )

    payload = await complete_json(
        model=model,
        api_key=api_key,
        system_prompt=EXTRACT_SYSTEM,
        user_prompt=user_prompt,
        timeout=60.0,
    )
    if not payload or not payload.get("should_store"):
        return {
            "stored": False,
            "created_nodes": 0,
            "created_edges": reference_edges + task_link_edges,
            "nodes": [serialize_node(raw_node)],
            "raw_node_id": raw_node.id,
            "device": settings.device_name,
        }

    await annotate_semantic_merges(db, payload)
    result = apply_payload(
        db,
        payload,
        raw_node=raw_node,
        session_id=session_id,
        session_title=sess_title,
        session_channel=sess_channel,
        priority_node_ids=explicit_memory_ids,
        write_path="extract",
    )
    extracted_nodes = [
        db.get(MemoryNode, str(item.get("id") or ""))
        for item in result.get("nodes") or []
        if isinstance(item, dict)
    ]
    await _embed_nodes_safe(db, extracted_nodes)
    result["created_edges"] = result["created_edges"] + reference_edges + task_link_edges
    logger.info(
        "会话 %s 写入记忆：节点 +%s，关系 +%s",
        session_id,
        result["created_nodes"],
        result["created_edges"],
    )
    return {"stored": True, **result, "raw_node_id": raw_node.id, "device": settings.device_name}
