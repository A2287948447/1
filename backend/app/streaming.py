"""把 agent 事件翻译成 SSE，并在前后接入知识图谱记忆。"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from typing import Any

from pi_agent.agent_core import Model

from .agent_runtime import stream_reply
from .config import settings
from .db import SessionLocal
from .memory.graph import memory_config
from .memory.embedding import embed_nodes
from .memory.retriever import prepare_context
from .memory.writer import ingest_turn, record_tool_call, refresh_session_summary
from .models import ChatSession, Message, utcnow
from .workspace import ensure_workspace

logger = logging.getLogger(__name__)


TOOL_GUIDANCE = (
    "\n\n## 工具\n"
    "遇到实时信息、外部事实或你不确定的内容时，先调用 web_search 检索，"
    "再基于检索结果回答，并在回答中标注来源链接。\n"
    "- web_search 的 query 用 2-5 个核心关键词（如「高铁 延误 退票」），不要直接粘贴整句提问。\n"
    "- 搜国外的产品、项目、工具、论文时直接用它的原名（如「Paperscape」「Nomic Atlas」），不要加中文翻译词。\n"
    "- 如果搜索结果与问题无关，换一组更具体的关键词重新搜索，最多重试一到两次。\n"
    "- 只使用搜索结果中出现的事实，结果里没有的信息要明确说明没有查到，不要编造。"
)

MEMORY_GUIDANCE = (
    "\n\n## 记忆\n"
    "知识图谱记忆在所有对话之间共享：系统会自动检索本对话和其他历史对话中的相关记忆，"
    "并注入到下面的「长期记忆」上下文中。\n"
    "你可以使用长期记忆工具主动读写知识图谱：\n"
    "- save_memory：把信息写入长期记忆图谱（类型 summary / fact），之后所有对话都能检索到；"
    "写入时请尽量提供稳定的 topic_key（如 pref:reply_style），同一主题会自动合并去重而不会重复新建；"
    "privacy 默认 public（可跨会话注入）；私有内容用 private（仅本会话可自动注入），敏感内容用 sensitive（不自动注入）；\n"
    "返回值中的 similar_existing 是相似已有记忆（没有时也会明确返回空列表），若相同则下次直接用 update_memory 修改它；\n"
    "- update_memory：按 node_id 精确修改已有记忆的标题、内容、类型、权重（weight）、隐私级别（privacy）"
    "、主题键（topic_key）和启用状态（enabled），也可用 supersedes 指定本节点取代的旧记忆；"
    "enabled=false 后该记忆不再被检索到（节点仍保留），enabled=true 可重新启用；\n"
    "- search_memory：按关键词检索记忆节点（自动注入的上下文不够时可主动调用）；\n"
    "- list_memories：列出最近的记忆节点（默认不含已被取代的旧版本，可传 include_superseded=true）；\n"
    "- merge_memory：把多条重复/同主题记忆合并到目标节点，其余节点标记为已被取代；\n"
    "- delete_memory：删除指定记忆节点（用户明确要求忘掉时）。\n"
    "当用户说「记住」「以后都…」「把我的偏好记下来」时，必须立即调用 save_memory 写入完整内容，"
    "并告诉用户已写入记忆；不要声称自己没有写入记忆的工具或系统无法写入记忆。\n"
    "写入新结论前先确认是否已有同主题记忆：能补充就 update_memory，旧结论已被推翻就传 supersedes，"
    "避免自己制造重复条目；发现多条重复记忆时可用 merge_memory 合并。\n"
    "隐私字段语义：public 可跨会话注入；private 仅在来源会话内自动注入；sensitive 不自动注入（需要时可用 search_memory 主动检索）。"
    "注入上下文只包含结论型记忆（fact / summary / task），不包含原始对话与工具调用日志。\n"
    "时间字段说明：记录时间=创建时间，更新时间=内容最近修改时间；检索召回不会刷新更新时间。\n"
    "不同会话可能来自不同的端（网页端、QQ 单聊、QQ 群聊、本地 CLI 等），每个会话都有概括内容的名字；"
    "注入的记忆会标注来源（来源=本对话/其他对话、来源端、会话名称）。\n"
    "- 用户询问过去聊过的内容、历史偏好或其他对话里的信息时，直接依据注入的记忆回答；"
    "注入的上下文里没有时，再调用 search_memory 检索。\n"
    "- 回答涉及信息出处时，用会话名称与来源端说清楚该信息来自哪个对话/哪个端。\n"
    "- 注入的记忆带有记录时间与更新时间；较早的记录是历史信息，不要当作待办或新任务；"
    "同一主题有新旧记录时以较新的为准。\n"
    "- 若上下文中确实没有相关记忆，可以如实说明没有找到相关记录，"
    "但不要说系统不支持跨对话读取记忆。"
)

WORKSPACE_GUIDANCE = (
    "\n\n## 工作区\n"
    "你拥有当前会话专属的工作区目录，可以通过 list_files / read_file / write_file / run_command "
    "查看、创建和修改其中的文件，或执行命令。\n"
    "- 所有文件路径都使用相对于工作区根目录的相对路径（例如 src/main.py）。\n"
    "- 修改文件前先用 read_file 确认现有内容；需要验证时用 run_command 执行测试或构建。\n"
    "- 用户可在前台「工作区」页面直接查看、编辑和预览你生成的文件。"
    "- 生成或修改文件后，若需要让用户直接打开或下载，请调用 get_file_links 获取预览/下载链接，"
    "并用 Markdown 链接（如 [打开预览](链接)）写在回复里；HTML / H5 页面用其直接打开链接。\n"
    "- 图片文件（png/jpg/gif/webp/svg 等）请用 Markdown 图片语法 ![](链接) 写在回复里，"
    "这样网页端会直接显示图片、QQ 端会作为图片消息发送。"
)


def task_guidance() -> str:
    """定时任务工具使用说明，附带当前北京时间，便于 Agent 解析相对时间。"""

    from datetime import datetime

    from .memory.tasks import TASK_TZ, WEEKDAY_LABELS

    now = datetime.now(TASK_TZ)
    weekday = WEEKDAY_LABELS[now.weekday()]
    return (
        "\n\n## 定时任务\n"
        f"当前时间：{now.strftime('%Y-%m-%d %H:%M')}（{weekday}，北京时间 UTC+8）。\n"
        "用户要求在未来某个时间或按周期自动执行某个任务时（例如「每天早上 9 点帮我收集 XX 股票信息」），"
        "必须调用 create_scheduled_task 创建定时任务，它会生成图谱中的「定时任务」节点并纳入记忆：\n"
        "- 一次性：schedule_type=once，run_at='YYYY-MM-DD HH:MM'（北京时间）；\n"
        "- 每天：schedule_type=daily，time='HH:MM'；\n"
        "- 每周：schedule_type=weekly，time='HH:MM'，weekday='周一'~'周日'。\n"
        "- prompt 要写成到点后独立执行的完整指令（写清股票名称/代码、要收集哪些信息、输出格式），"
        "不要包含「以后每天」之类依赖当前对话的表述；任务执行时系统会自动提供当前时间、工具和记忆。\n"
        "- 用户询问已有定时任务、上次执行结果时，调用 list_scheduled_tasks 或 get_scheduled_task 读取（task_id 即节点 id）；"
        "需要暂停/恢复/修改/删除时调用 update_scheduled_task / delete_scheduled_task。\n"
        "- 创建成功后告诉用户任务名称、执行计划和下次执行时间；相对时间（如「明天早上 9 点」）请先按当前北京时间换算成具体日期时间。"
    )


def _sse(payload: dict[str, object]) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _persist_assistant_message(session_id: str, content: str, memory_path: str = "") -> None:
    if not content.strip():
        return
    with SessionLocal() as db:
        session = db.get(ChatSession, session_id)
        if session is None:
            return
        db.add(
            Message(
                session_id=session_id,
                role="assistant",
                content=content,
                memory_path=memory_path,
            )
        )
        session.updated_at = utcnow()
        db.commit()


async def _retrieve_memory(
    *, model: Model, api_key: str, question: str, session_id: str | None = None
) -> dict[str, Any] | None:
    try:
        with SessionLocal() as db:
            if not memory_config(db)["enabled"]:
                return None
            prepared = await prepare_context(
                db,
                model=model,
                api_key=api_key,
                question=question,
                session_id=session_id,
            )
            return prepared if prepared.get("used") else None
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        logger.exception("记忆检索失败，按无记忆继续")
        return None


async def _remember_tool_call(
    *,
    session_id: str,
    message_id: int | None,
    tool: str,
    args: Any,
    content: str,
    ok: bool,
) -> str | None:
    """每次工具调用立即写入知识图谱（tool 节点），失败不影响对话。"""
    try:
        with SessionLocal() as db:
            if not memory_config(db)["enabled"]:
                return None
            node = record_tool_call(
                db,
                tool=tool,
                args=args,
                content=content,
                ok=ok,
                session_id=session_id,
                message_id=message_id,
            )
            db.commit()
            try:
                await embed_nodes(db, [node])
            except Exception:  # noqa: BLE001
                logger.exception("工具调用节点向量生成失败")
            return node.id
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        logger.exception("工具调用写入知识图谱失败")
        return None


async def _write_memory(
    *,
    model: Model,
    api_key: str,
    session_id: str,
    user_text: str,
    assistant_text: str,
    message_id: int | None,
    tool_notes: list[str] | None = None,
    tool_calls: list[dict[str, Any]] | None = None,
    referenced_nodes: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    try:
        with SessionLocal() as db:
            if not memory_config(db)["enabled"]:
                return None
            return await ingest_turn(
                db,
                model=model,
                api_key=api_key,
                session_id=session_id,
                user_text=user_text,
                assistant_text=assistant_text,
                message_id=message_id,
                tool_notes=tool_notes or [],
                tool_calls=tool_calls or [],
                referenced_nodes=referenced_nodes or [],
            )
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        logger.exception("记忆写入失败")
        return None


async def _refresh_session_summary(
    *, model: Model, api_key: str, session_id: str
) -> dict[str, Any] | None:
    """每轮对话后生成会话名字（内容概括）并同步到记忆元数据；失败不影响对话。"""

    try:
        with SessionLocal() as db:
            return await refresh_session_summary(
                db, model=model, api_key=api_key, session_id=session_id
            )
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        logger.exception("会话命名失败")
        return None


async def stream_session_reply(
    *,
    session_id: str,
    model: Model,
    api_key: str,
    history: list[tuple[str, str]],
    prompt: str,
    system_prompt: str | None,
    user_message_id: int | None = None,
    base_url: str = "",
) -> AsyncIterator[str]:
    collected = ""
    persisted = False
    actual_system_prompt = (
        (system_prompt or settings.default_system_prompt)
        + TOOL_GUIDANCE
        + MEMORY_GUIDANCE
        + WORKSPACE_GUIDANCE
        + task_guidance()
    )
    tool_notes: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    pending_tool_args: dict[str, list[Any]] = {}

    memory_payload: dict[str, Any] | None = None
    memory_trace: dict[str, Any] = {"used": False, "queries": [], "nodes": [], "paths": []}
    # 本轮检索命中的已有记忆节点，写入时会在它们与本轮 raw 之间建立 reference 关联
    referenced_nodes: list[dict[str, Any]] = []

    try:
        memory_payload = await _retrieve_memory(
            model=model,
            api_key=api_key,
            question=prompt,
            session_id=session_id,
        )
        if memory_payload is not None:
            memory_trace = {
                "used": True,
                "queries": memory_payload["queries"],
                "nodes": memory_payload["nodes"],
                "paths": memory_payload["paths"],
            }
            referenced_nodes = list(memory_payload.get("nodes") or [])
            actual_system_prompt += memory_payload["context"]
            yield _sse({"type": "memory", **memory_trace})

        workspace_id = session_id
        ensure_workspace(workspace_id)

        async for event in stream_reply(
            model=model,
            api_key=api_key,
            system_prompt=actual_system_prompt,
            history=history,
            prompt=prompt,
            workspace_id=workspace_id,
            base_url=base_url,
        ):
            event_type = event.get("type")

            if event_type == "delta":
                collected += str(event.get("text", ""))
                yield _sse(event)
                continue

            if event_type == "tool_start":
                tool_name = str(event.get("tool", ""))
                args = event.get("args") or {}
                pending_tool_args.setdefault(tool_name, []).append(args)
                yield _sse(
                    {
                        "type": "tool_start",
                        "tool": tool_name,
                        "args": args,
                    }
                )
                continue

            if event_type == "tool_end":
                tool_name = str(event.get("tool", ""))
                content = str(event.get("content", ""))
                ok = bool(event.get("ok", True))
                queue_args = pending_tool_args.get(tool_name) or []
                args = queue_args.pop(0) if queue_args else {}
                tool_notes.append(f"[{tool_name}]\n{content[:1500]}")
                node_id = await _remember_tool_call(
                    session_id=session_id,
                    message_id=user_message_id,
                    tool=tool_name,
                    args=args,
                    content=content,
                    ok=ok,
                )
                tool_calls.append(
                    {
                        "node_id": node_id or "",
                        "tool": tool_name,
                        "args": args,
                        "content": content[:4000],
                        "ok": ok,
                    }
                )
                yield _sse(
                    {
                        "type": "tool_end",
                        "tool": tool_name,
                        "ok": ok,
                        "preview": str(event.get("preview", ""))[:240],
                    }
                )
                continue

            if event_type == "done":
                content = str(event.get("content") or collected)
                collected = content
                _persist_assistant_message(
                    session_id,
                    content,
                    json.dumps(memory_trace, ensure_ascii=False) if memory_trace["used"] else "",
                )
                persisted = True
                yield _sse({"type": "done", "content": content, "memory": memory_trace})
                break

            if event_type == "error":
                yield _sse({"type": "error", "message": str(event.get("message", "调用失败"))})
                return

            yield _sse(event)

        if collected.strip():
            written = await _write_memory(
                model=model,
                api_key=api_key,
                session_id=session_id,
                user_text=prompt,
                assistant_text=collected,
                message_id=user_message_id,
                tool_notes=tool_notes,
                tool_calls=tool_calls,
                referenced_nodes=referenced_nodes,
            )
            if written and (written.get("stored") or written.get("created_edges")):
                yield _sse(
                    {
                        "type": "memory_written",
                        "created_nodes": written.get("created_nodes", 0),
                        "created_edges": written.get("created_edges", 0),
                        "nodes": written.get("nodes", []),
                    }
                )
            session_update = await _refresh_session_summary(
                model=model,
                api_key=api_key,
                session_id=session_id,
            )
            if session_update:
                yield _sse({"type": "session_updated", **session_update})
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.exception("会话 %s 回复失败", session_id)
        yield _sse({"type": "error", "message": str(exc)})
    finally:
        # 客户端中途断开或出错时，尽量保留已生成的内容
        if not persisted:
            _persist_assistant_message(session_id, collected)
