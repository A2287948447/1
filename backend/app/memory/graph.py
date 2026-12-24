"""图谱存储层：节点/关系的写入、去重、检索与设置读写。"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict, deque
from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..models import AppSetting, MemoryEdge, MemoryNode, new_id, utcnow

NODE_KINDS = ("raw", "tool", "fact", "summary", "task")
RELATIONS = ("inference", "support", "reference")
PRIVACY_LEVELS = ("public", "private", "sensitive")
WRITE_PATHS = ("extract", "explicit", "system")
# 内容相似度超过该阈值视为同一主题的重复结论，写入时走合并
DEDUPE_SIMILARITY_THRESHOLD = 0.92
# 被取代的旧结论权重压到该上限以下，默认不再被自动注入
SUPERSEDED_WEIGHT_CAP = 0.3
# 时间衰减：超过 N 天未再次命中，每超过一个周期权重乘 DECAY_FACTOR
DECAY_AFTER_DAYS = 7.0
DECAY_PERIOD_DAYS = 7.0
DECAY_FACTOR = 0.8
DECAY_MIN_FACTOR = 0.25

# 会话来源端：不同端（网页、QQ 单聊/群聊、CLI、外部 API）上的会话需要能被 Agent 区分
CHANNEL_LABELS = {
    "web": "网页端",
    "qq_c2c": "QQ 单聊",
    "qq_group": "QQ 群聊",
    "cli": "本地 CLI",
    "api": "外部 API",
    "task": "定时任务",
}


def normalize_channel(value: Any) -> str:
    text = str(value or "").strip().lower().replace(":", "_").replace("-", "_")
    return text or "web"


def channel_label(value: Any) -> str:
    channel = normalize_channel(value)
    return CHANNEL_LABELS.get(channel, channel)


# 数据库中的时间以 UTC 存储（SQLite 读回为 naive），展示给模型时统一转成北京时间
DISPLAY_TZ = timezone(timedelta(hours=8))


def to_display_tz(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(DISPLAY_TZ)


def relative_time_text(value: datetime | None, *, now: datetime | None = None) -> str:
    """把时间转成“3 天前 / 刚刚”这类相对描述，便于模型判断记忆新旧。"""

    if value is None:
        return ""
    aware = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    seconds = (current - aware).total_seconds()
    if seconds < 0:
        return "刚刚"
    if seconds < 60:
        return "刚刚"
    if seconds < 3600:
        return f"{int(seconds // 60)} 分钟前"
    if seconds < 86400:
        return f"{int(seconds // 3600)} 小时前"
    days = int(seconds // 86400)
    if days < 30:
        return f"{days} 天前"
    if days < 365:
        return f"{days // 30} 个月前"
    return f"{days // 365} 年前"


def format_node_time(value: datetime | None, *, now: datetime | None = None) -> str:
    """格式化为“2025-06-01 20:23（北京时间，3 天前）”。"""

    if value is None:
        return ""
    local = to_display_tz(value)
    if local is None:
        return ""
    stamp = local.strftime("%Y-%m-%d %H:%M")
    relative = relative_time_text(value, now=now)
    return f"{stamp}（北京时间，{relative}）" if relative else f"{stamp}（北京时间）"


def node_time_text(node: MemoryNode, *, now: datetime | None = None) -> str:
    """节点时间说明：优先给出写入时间，若之后被更新过则附加更新时间。"""

    created = format_node_time(node.created_at, now=now)
    if not created:
        return ""
    updated = node.updated_at
    if updated is not None and node.created_at is not None:
        try:
            if abs((updated - node.created_at).total_seconds()) > 60:
                return f"{created}，更新于 {format_node_time(updated, now=now)}"
        except TypeError:
            updated = None
    return created


def channel_from_external_key(external_key: str | None) -> str:
    key = str(external_key or "").strip().lower()
    if key.startswith("qq:c2c:") or key.startswith("qq_single"):
        return "qq_c2c"
    if key.startswith("qq:group:") or key.startswith("qq_group"):
        return "qq_group"
    if key.startswith("qq:"):
        return "qq_c2c"
    if key.startswith("cli"):
        return "cli"
    if key.startswith("api"):
        return "api"
    return "web"

SETTING_ENABLED = "memory_enabled"
SETTING_DAILY_TIME = "memory_daily_time"
SETTING_LAST_RUN_DATE = "memory_last_run_date"


def normalize_key(text: str) -> str:
    cleaned = re.sub(r"\s+", "", (text or "").strip().lower())
    return hashlib.sha1(cleaned.encode("utf-8")).hexdigest()[:32]


def normalize_content(text: str) -> str:
    """正文规范化：去掉空白、标点、emoji/颜文字等非字母数字字符。"""

    return "".join(ch for ch in (text or "").lower() if ch.isalnum())


def content_hash(text: str) -> str:
    normalized = normalize_content(text)
    if not normalized:
        return ""
    return hashlib.sha1(normalized.encode("utf-8")).hexdigest()[:32]


def _bigrams(text: str) -> set[str]:
    normalized = normalize_content(text)
    if not normalized:
        return set()
    if len(normalized) == 1:
        return {normalized}
    return {normalized[i : i + 2] for i in range(len(normalized) - 1)}


def content_similarity(a: str, b: str) -> float:
    """规范化正文的字符二元组 Dice 相似度（0-1），用于无 topic_key 时的去重兜底。"""

    norm_a = normalize_content(a)
    norm_b = normalize_content(b)
    if not norm_a or not norm_b:
        return 0.0
    if norm_a == norm_b:
        return 1.0
    grams_a, grams_b = _bigrams(a), _bigrams(b)
    if not grams_a or not grams_b:
        return 0.0
    overlap = len(grams_a & grams_b)
    return 2.0 * overlap / (len(grams_a) + len(grams_b))


def content_containment(a: str, b: str) -> float:
    """较短正文被较长正文覆盖的比例（0-1），用于识别“原文 + 少量补充”的近重复。"""

    norm_a = normalize_content(a)
    norm_b = normalize_content(b)
    if not norm_a or not norm_b:
        return 0.0
    if norm_a == norm_b:
        return 1.0
    shorter, longer = (norm_a, norm_b) if len(norm_a) <= len(norm_b) else (norm_b, norm_a)
    if len(shorter) * 2 < len(longer):
        # 长度差距超过一倍时容易误判（短句包含于长文），不做包含度合并
        return 0.0
    if shorter in longer:
        return 1.0
    grams_a, grams_b = _bigrams(a), _bigrams(b)
    if not grams_a or not grams_b:
        return 0.0
    small, large = (grams_a, grams_b) if len(grams_a) <= len(grams_b) else (grams_b, grams_a)
    if not small:
        return 0.0
    return len(small & large) / len(small)


def content_overlap_similarity(a: str, b: str) -> float:
    """综合 Dice 与包含度的相似度：近重复（补充/删减少量句子）也能被识别。"""

    return max(content_similarity(a, b), content_containment(a, b))


def normalize_topic_key(value: Any) -> str | None:
    text = str(value or "").strip().lower()
    text = re.sub(r"\s+", "_", text)
    text = re.sub(r"[^\w\-:./\u4e00-\u9fff]+", "", text)
    return text[:120] or None


def normalize_write_path(value: Any) -> str:
    text = str(value or "").strip().lower()
    return text if text in WRITE_PATHS else "extract"


def _parse_message_ids(raw: Any) -> list[int]:
    if not raw:
        return []
    if isinstance(raw, (list, tuple, set)):
        source = raw
    else:
        try:
            parsed = json.loads(str(raw))
            source = parsed if isinstance(parsed, list) else []
        except (TypeError, ValueError):
            return []
    ids: list[int] = []
    for item in source:
        try:
            number = int(item)
        except (TypeError, ValueError):
            continue
        if number not in ids:
            ids.append(number)
    return ids


def _dump_message_ids(ids: Sequence[int]) -> str | None:
    clean = sorted({int(item) for item in ids})
    return json.dumps(clean) if clean else None


def truncate_text(text: str, limit: int = 300) -> str:
    """按句子边界截断文本并加省略号，避免在句中硬切。"""

    clean = re.sub(r"\s+", " ", (text or "").strip())
    if len(clean) <= limit:
        return clean
    head = clean[:limit]
    best = -1
    for mark in "。！？!?；;.":
        best = max(best, head.rfind(mark))
    if best >= int(limit * 0.45):
        return head[: best + 1].rstrip() + "…"
    for mark in "，,、":
        cut = head.rfind(mark)
        if cut >= int(limit * 0.6):
            return head[: cut + 1].rstrip() + "…"
    space = head.rfind(" ")
    if space >= int(limit * 0.6):
        return head[:space].rstrip() + "…"
    return head[: limit - 1].rstrip() + "…"


def _node_reference_time(node: MemoryNode) -> datetime | None:
    # 只按内容更新时间与创建时间计算衰减；检索/召回时间（last_recalled_at / last_accessed_at）
    # 不参与，避免越常检索越“新”、时间衰减形同虚设。
    candidates = [
        value
        for value in (node.updated_at, node.created_at)
        if value is not None
    ]
    if not candidates:
        return None
    latest = max(candidates)
    if latest.tzinfo is None:
        latest = latest.replace(tzinfo=timezone.utc)
    return latest


def time_decay_factor(node: MemoryNode, *, now: datetime | None = None) -> float:
    """陈旧记忆衰减系数：超过 DECAY_AFTER_DAYS 天未更新且未再次命中则逐步乘 0.8。"""

    reference = _node_reference_time(node)
    if reference is None:
        return 1.0
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    days = (current - reference).total_seconds() / 86400.0
    if days <= DECAY_AFTER_DAYS:
        return 1.0
    periods = (days - DECAY_AFTER_DAYS) / DECAY_PERIOD_DAYS
    return max(DECAY_MIN_FACTOR, DECAY_FACTOR ** periods)


def effective_weight(node: MemoryNode, *, now: datetime | None = None) -> float:
    return clamp_weight(node.weight) * time_decay_factor(node, now=now)


def clamp_weight(value: Any, default: float = 0.5) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return max(0.0, min(1.0, number))


def normalize_privacy(value: Any) -> str:
    text = str(value or "").strip().lower()
    return text if text in PRIVACY_LEVELS else "public"


def normalize_enabled(value: Any, default: bool = True) -> bool:
    """解析启用标记：支持 bool、0/1、true/false、是/否 等写法。"""

    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "y", "on", "enabled", "启用", "是"}:
        return True
    if text in {"0", "false", "no", "n", "off", "disabled", "停用", "禁用", "否"}:
        return False
    return default


def normalize_kind(value: Any) -> str:
    text = str(value or "").strip().lower()
    return text if text in NODE_KINDS else "summary"


def normalize_relation(value: Any) -> str:
    text = str(value or "").strip().lower()
    return text if text in RELATIONS else "inference"


# ---------------------------------------------------------------------------
# 设置
# ---------------------------------------------------------------------------


def get_setting(db: Session, key: str, default: str = "") -> str:
    row = db.get(AppSetting, key)
    if row is None or row.value == "":
        return default
    return row.value


def set_setting(db: Session, key: str, value: str) -> None:
    row = db.get(AppSetting, key)
    if row is None:
        db.add(AppSetting(key=key, value=value))
    else:
        row.value = value
        row.updated_at = utcnow()
    db.commit()


def memory_config(db: Session) -> dict[str, Any]:
    enabled_default = "1" if settings.memory_enabled else "0"
    return {
        "enabled": get_setting(db, SETTING_ENABLED, enabled_default) in {"1", "true", "True"},
        "daily_time": get_setting(db, SETTING_DAILY_TIME, settings.memory_daily_time),
        "last_run_date": get_setting(db, SETTING_LAST_RUN_DATE, ""),
    }


# ---------------------------------------------------------------------------
# 写入
# ---------------------------------------------------------------------------


def _is_similar_candidate(
    node: MemoryNode, title: str, content: str, threshold: float
) -> bool:
    if not (content or "").strip():
        return False
    if content_overlap_similarity(node.content or "", content) >= threshold:
        return True
    combined_a = f"{node.title}\n{node.content or ''}"
    combined_b = f"{title}\n{content}"
    return content_overlap_similarity(combined_a, combined_b) >= threshold


def _pick_merge_candidate(items: list[MemoryNode]) -> MemoryNode:
    # 显式写入优先于自动抽取；同来源取权重更高、更新更近的节点
    return max(
        items,
        key=lambda item: (
            1 if normalize_write_path(item.write_path) == "explicit" else 0,
            clamp_weight(item.weight),
        ),
    )


def _find_merge_target(
    db: Session,
    *,
    kind: str,
    title: str,
    content: str,
    topic_key: str | None,
    norm_key: str,
    threshold: float,
    write_path: str = "extract",
    supersedes: str | None = None,
    prefer_node_id: str | None = None,
) -> tuple[MemoryNode | None, list[MemoryNode]]:
    """查找应合并 / 应被新结论取代的已有节点。

    返回 (合并目标, 需要标记为被取代的旧节点列表)。
    优先级：完全同名 → 同 topic_key（内容相近则合并，不一致则新建并取代）→ 正文相似度兜底。
    """

    # 同名节点（包含已停用 / 已被取代的）直接复用，避免 (kind, norm_key) 唯一约束冲突
    exact = db.scalar(
        select(MemoryNode).where(MemoryNode.kind == kind, MemoryNode.norm_key == norm_key)
    )
    if exact is not None:
        return exact, []

    candidates = list(
        db.scalars(
            select(MemoryNode)
            .where(MemoryNode.kind == kind, MemoryNode.superseded_by.is_(None))
            .order_by(MemoryNode.updated_at.desc())
            .limit(2000)
        ).all()
    )
    if not candidates:
        return None, []

    # 向量语义去重命中的节点：即使标题、topic_key 措辞不同也合并（明确指定取代旧节点时除外）
    # 注意绕过 candidates 的 800 条上限，直接按 id 取回，避免语义命中旧节点却被忽略。
    if prefer_node_id and prefer_node_id != supersedes:
        preferred = next((n for n in candidates if n.id == prefer_node_id), None)
        if preferred is None:
            preferred = db.get(MemoryNode, prefer_node_id)
        if preferred is not None and not preferred.superseded_by:
            return preferred, []

    if topic_key:
        topic_matches = [node for node in candidates if node.topic_key == topic_key]
        if topic_matches:
            similar = [
                node
                for node in topic_matches
                if _is_similar_candidate(node, title, content, threshold)
            ]
            if similar:
                return _pick_merge_candidate(similar), []
            # 同一个 topic_key 视为同一主题：未显式指定 supersedes 时一律合并到已有节点
            # （仅当明确要取代旧结论时才新建版本并替代旧节点）。
            if not supersedes:
                return _pick_merge_candidate(topic_matches), []
            return None, topic_matches

    if (content or "").strip():
        similar = [
            node
            for node in candidates
            if _is_similar_candidate(node, title, content, threshold)
        ]
        if similar:
            return _pick_merge_candidate(similar), []
        digest = content_hash(content)
        if digest:
            hash_matches = [
                node
                for node in candidates
                if node.content_hash == digest or content_hash(node.content) == digest
            ]
            if hash_matches:
                return _pick_merge_candidate(hash_matches), []

    return None, []


def _should_replace_content(
    node: MemoryNode, incoming_content: str, incoming_path: str
) -> bool:
    if not incoming_content:
        return False
    existing = (node.content or "").strip()
    if not existing:
        return True
    if normalize_content(existing) == normalize_content(incoming_content):
        return False
    node_path = normalize_write_path(node.write_path)
    if incoming_path == "explicit":
        # 显式写入是模型对用户要求的直接复述，优先于自动抽取，且允许缩短 / 修正内容
        return node_path != "explicit" or incoming_content != existing
    if node_path == "explicit":
        # 自动抽取不能覆盖显式记忆的内容
        return False
    return len(incoming_content) > len(existing)


def _apply_supersede(
    db: Session,
    old_node: MemoryNode | None,
    new_node: MemoryNode | None,
    reason: str = "",
) -> bool:
    """标记 new_node 取代 old_node：旧节点降权并记录 superseded_by，同时建立引用边。"""

    if old_node is None or new_node is None or old_node.id == new_node.id:
        return False
    if old_node.superseded_by == new_node.id:
        return False
    old_node.superseded_by = new_node.id
    old_node.weight = min(clamp_weight(old_node.weight, 0.5), SUPERSEDED_WEIGHT_CAP)
    # superseded_by 属于版本关系元数据，不改写旧节点的内容更新时间 updated_at
    if not new_node.supersedes:
        new_node.supersedes = old_node.id
    ensure_edge(
        db,
        source=old_node,
        target=new_node,
        relation="reference",
        reason=(reason or "新记忆取代旧记忆")[:200],
        weight=0.6,
        privacy=old_node.privacy,
    )
    db.flush()
    return True


def supersede_node(
    db: Session, old_id: str | None, new_node: MemoryNode | None, reason: str = ""
) -> bool:
    old = db.get(MemoryNode, str(old_id or "").strip()) if old_id else None
    return _apply_supersede(db, old, new_node, reason)


def upsert_node(
    db: Session,
    *,
    kind: str,
    title: str,
    content: str = "",
    privacy: str = "public",
    weight: float = 0.5,
    enabled: bool | None = None,
    device: str | None = None,
    session_id: str | None = None,
    session_title: str | None = None,
    session_channel: str | None = None,
    message_id: int | None = None,
    dedupe: bool = True,
    topic_key: str | None = None,
    supersedes: str | None = None,
    write_path: str = "extract",
    source_message_ids: Sequence[int] | None = None,
    dedupe_similarity: float = DEDUPE_SIMILARITY_THRESHOLD,
    prefer_node_id: str | None = None,
) -> tuple[MemoryNode, bool]:
    """写入记忆节点并自动去重，返回 (节点, 是否新建)。

    去重维度：同名（kind + 归一化标题）→ topic_key → 规范化正文相似度 / content_hash。
    同 topic_key 但结论不一致时新建节点并让新节点取代旧节点（superseded_by）。
    写入优先级：explicit（记忆工具）> extract（自动抽取）。
    dedupe=False 时每次都新建（用于原始对话、工具调用等节点）。
    """

    clean_title = (title or "").strip()[:300]
    if not clean_title:
        clean_title = (content or "").strip()[:60] or "未命名记忆"
    clean_content = (content or "").strip()
    clean_topic_key = normalize_topic_key(topic_key)
    clean_path = normalize_write_path(write_path)
    msg_ids = _parse_message_ids(source_message_ids)
    if message_id is not None and int(message_id) not in msg_ids:
        msg_ids.append(int(message_id))

    key = normalize_key(clean_title)
    if not dedupe:
        key = normalize_key(f"{clean_title}:{new_id()}")

    node: MemoryNode | None = None
    superseded_candidates: list[MemoryNode] = []
    if dedupe:
        node, superseded_candidates = _find_merge_target(
            db,
            kind=kind,
            title=clean_title,
            content=clean_content,
            topic_key=clean_topic_key,
            norm_key=key,
            threshold=dedupe_similarity,
            write_path=clean_path,
            supersedes=supersedes,
            prefer_node_id=prefer_node_id,
        )

    if node is None:
        node = MemoryNode(
            kind=kind,
            title=clean_title,
            content=clean_content,
            norm_key=key,
            topic_key=clean_topic_key,
            content_hash=content_hash(clean_content) or None,
            write_path=clean_path,
            source_message_ids=_dump_message_ids(msg_ids),
            weight=clamp_weight(weight),
            privacy=normalize_privacy(privacy),
            enabled=normalize_enabled(enabled, True),
            device=device or settings.device_name,
            session_id=session_id,
            session_title=(session_title or "").strip()[:200] or None,
            session_channel=normalize_channel(session_channel) if session_channel else None,
            message_id=message_id,
        )
        db.add(node)
        db.flush()
        for old in superseded_candidates:
            _apply_supersede(db, old, node, "同主题的新结论取代旧记忆")
        if supersedes:
            supersede_node(db, supersedes, node, "写入时指定取代旧记忆")
        return node, True

    # ---- 合并到已有节点 ----
    was_superseded = bool(node.superseded_by) and node.superseded_by != node.id
    if was_superseded:
        # 复用与旧结论同名的节点时重新激活
        node.superseded_by = None

    if _should_replace_content(node, clean_content, clean_path):
        node.content = clean_content
        node.content_hash = content_hash(clean_content) or None
        # 内容变更后原向量已失效，等待重新生成
        node.embedding = None
        node.embedding_text_hash = None
        node.embedded_at = None

    node_path = normalize_write_path(node.write_path)
    if clean_path == "explicit" and node_path != "explicit":
        node.write_path = "explicit"
    elif not node.write_path:
        node.write_path = clean_path

    if clean_topic_key and (
        not node.topic_key
        or (clean_path == "explicit" and node.topic_key != clean_topic_key)
    ):
        node.topic_key = clean_topic_key

    # 显式写入允许修正旧标题（旧标题可能已与更新后的内容不符）
    if (
        clean_path == "explicit"
        and clean_title
        and clean_title != node.title
        and normalize_key(clean_title) != node.norm_key
    ):
        new_key = normalize_key(clean_title)
        conflict = db.scalar(
            select(MemoryNode).where(
                MemoryNode.kind == kind,
                MemoryNode.norm_key == new_key,
                MemoryNode.id != node.id,
            )
        )
        if conflict is None:
            node.title = clean_title
            node.norm_key = new_key

    if session_id and not node.session_id:
        node.session_id = session_id
    if session_title and (not node.session_title or node.session_id == session_id):
        node.session_title = session_title.strip()[:200] or node.session_title
    if session_channel and not node.session_channel:
        node.session_channel = normalize_channel(session_channel)
    if message_id is not None and node.message_id is None:
        node.message_id = message_id
    if msg_ids:
        merged_ids = _parse_message_ids(node.source_message_ids)
        for item in msg_ids:
            if item not in merged_ids:
                merged_ids.append(item)
        node.source_message_ids = _dump_message_ids(merged_ids)

    node.weight = clamp_weight(max(node.weight, clamp_weight(weight)))
    if clean_path == "explicit" or node_path != "explicit":
        node.privacy = normalize_privacy(privacy)
    if enabled is not None:
        node.enabled = normalize_enabled(enabled, node.enabled)
    node.updated_at = utcnow()
    db.flush()
    for old in superseded_candidates:
        _apply_supersede(db, old, node, "同主题的新结论取代旧记忆")
    if supersedes:
        supersede_node(db, supersedes, node, "写入时指定取代旧记忆")
    return node, False


def update_node(
    db: Session,
    node_id: str,
    *,
    title: str | None = None,
    content: str | None = None,
    kind: str | None = None,
    weight: float | None = None,
    privacy: str | None = None,
    enabled: bool | None = None,
    topic_key: str | None = None,
    supersedes: str | None = None,
) -> tuple[MemoryNode | None, list[str]]:
    """按 id 直接修改记忆节点，只更新传入的字段，返回 (节点, 实际修改的字段列表)。

    找不到节点时返回 (None, [])；修改标题或类型后与已有节点冲突时抛出 ValueError。
    """

    node = db.get(MemoryNode, node_id)
    if node is None:
        return None, []

    changed: list[str] = []

    if kind is not None:
        clean_kind = normalize_kind(kind)
        if clean_kind != node.kind:
            node.kind = clean_kind
            changed.append("kind")

    if title is not None:
        clean_title = title.strip()[:300]
        if clean_title and clean_title != node.title:
            node.title = clean_title
            changed.append("title")

    if "title" in changed or "kind" in changed:
        new_key = normalize_key(node.title)
        conflict = db.scalar(
            select(MemoryNode).where(
                MemoryNode.kind == node.kind,
                MemoryNode.norm_key == new_key,
                MemoryNode.id != node.id,
            )
        )
        if conflict is not None:
            raise ValueError(
                f"已存在同类型同标题的记忆节点（id={conflict.id}），请改用 save_memory 合并或换一个标题"
            )
        node.norm_key = new_key

    if content is not None:
        clean_content = content.strip()
        if clean_content != (node.content or ""):
            node.content = clean_content
            node.content_hash = content_hash(clean_content) or None
            changed.append("content")
            # 内容变更后原向量已失效，等待重新生成
            node.embedding = None
            node.embedding_text_hash = None
            node.embedded_at = None

    if topic_key is not None:
        clean_topic = normalize_topic_key(topic_key)
        if clean_topic != (node.topic_key or None):
            node.topic_key = clean_topic
            changed.append("topic_key")

    if supersedes is not None:
        old_id = str(supersedes or "").strip()
        if old_id:
            old_node = db.get(MemoryNode, old_id)
            if old_node is None:
                raise ValueError(f"找不到要被取代的记忆节点：{old_id}")
            if old_node.id == node.id:
                raise ValueError("不能把自己设置为取代节点")
            if _apply_supersede(db, old_node, node, "修改记忆时指定取代旧记忆"):
                changed.append("supersedes")
        elif node.supersedes:
            node.supersedes = None
            changed.append("supersedes")

    if weight is not None:
        clean_weight = round(clamp_weight(weight), 4)
        if abs(clean_weight - node.weight) > 1e-6:
            node.weight = clean_weight
            changed.append("weight")

    if privacy is not None:
        clean_privacy = normalize_privacy(privacy)
        if clean_privacy != node.privacy:
            node.privacy = clean_privacy
            changed.append("privacy")

    if enabled is not None:
        clean_enabled = normalize_enabled(enabled, bool(node.enabled))
        if clean_enabled != bool(node.enabled):
            node.enabled = clean_enabled
            changed.append("enabled")

    if changed:
        node.updated_at = utcnow()
    db.flush()
    return node, changed


def ensure_edge(
    db: Session,
    *,
    source: MemoryNode | None,
    target: MemoryNode | None,
    relation: str,
    reason: str,
    weight: float = 0.5,
    privacy: str = "private",
    device: str | None = None,
) -> tuple[MemoryEdge | None, bool]:
    if source is None or target is None or source.id == target.id:
        return None, False

    relation = normalize_relation(relation)
    edge = db.scalar(
        select(MemoryEdge).where(
            MemoryEdge.source_id == source.id,
            MemoryEdge.target_id == target.id,
            MemoryEdge.relation == relation,
        )
    )
    if edge is not None:
        if reason:
            edge.reason = reason
        edge.weight = clamp_weight(max(edge.weight, clamp_weight(weight)))
        return edge, False

    edge = MemoryEdge(
        source_id=source.id,
        target_id=target.id,
        relation=relation,
        reason=(reason or "").strip(),
        weight=clamp_weight(weight),
        privacy=normalize_privacy(privacy),
        device=device or settings.device_name,
    )
    db.add(edge)
    db.flush()
    return edge, True


# ---------------------------------------------------------------------------
# 读取与检索
# ---------------------------------------------------------------------------


def all_nodes(
    db: Session,
    kinds: Sequence[str] | None = None,
    limit: int = 2000,
    session_id: str | None = None,
    only_enabled: bool = False,
    exclude_superseded: bool = False,
) -> list[MemoryNode]:
    stmt = select(MemoryNode).order_by(MemoryNode.created_at.desc()).limit(limit)
    if kinds:
        stmt = stmt.where(MemoryNode.kind.in_(list(kinds)))
    if session_id:
        stmt = stmt.where(MemoryNode.session_id == session_id)
    if only_enabled:
        stmt = stmt.where(MemoryNode.enabled.is_(True))
    if exclude_superseded:
        stmt = stmt.where(MemoryNode.superseded_by.is_(None))
    return list(db.scalars(stmt).all())


def graph_payload(
    db: Session,
    kinds: Sequence[str] | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    nodes = all_nodes(db, kinds, session_id=session_id)
    node_ids = {node.id for node in nodes}
    edges = [
        edge
        for edge in db.scalars(select(MemoryEdge)).all()
        if edge.source_id in node_ids and edge.target_id in node_ids
    ]
    return {"nodes": nodes, "edges": edges}


def adjacency(
    db: Session,
    *,
    only_enabled: bool = False,
    exclude_superseded: bool = False,
) -> tuple[dict[str, MemoryNode], dict[str, list[tuple[MemoryEdge, str]]]]:
    stmt = select(MemoryNode)
    if only_enabled:
        stmt = stmt.where(MemoryNode.enabled.is_(True))
    if exclude_superseded:
        stmt = stmt.where(MemoryNode.superseded_by.is_(None))
    nodes = {node.id: node for node in db.scalars(stmt).all()}
    adj: dict[str, list[tuple[MemoryEdge, str]]] = defaultdict(list)
    for edge in db.scalars(select(MemoryEdge)).all():
        if edge.source_id in nodes and edge.target_id in nodes:
            adj[edge.source_id].append((edge, edge.target_id))
            adj[edge.target_id].append((edge, edge.source_id))
    return nodes, adj


def serialize_node(node: MemoryNode) -> dict[str, Any]:
    return {
        "id": node.id,
        "kind": node.kind,
        "title": node.title,
        "content": node.content,
        "weight": round(node.weight, 3),
        "privacy": node.privacy,
        "enabled": bool(node.enabled),
        "topic_key": node.topic_key or "",
        "content_hash": node.content_hash or "",
        "supersedes": node.supersedes or "",
        "superseded_by": node.superseded_by or "",
        "is_superseded": bool(node.superseded_by),
        "write_path": normalize_write_path(node.write_path) if node.write_path else "extract",
        "source_message_ids": _parse_message_ids(node.source_message_ids),
        "recall_count": int(node.recall_count or 0),
        "last_recalled_at": node.last_recalled_at.isoformat() if node.last_recalled_at else "",
        "last_accessed_at": node.last_accessed_at.isoformat() if node.last_accessed_at else "",
        "device": node.device,
        "session_id": node.session_id,
        "session_title": node.session_title or "",
        "session_channel": node.session_channel or "",
        "session_channel_label": channel_label(node.session_channel) if node.session_channel else "",
        "message_id": node.message_id,
        # 向量元数据（不返回原始向量，避免接口体积过大；可视化另走 /api/memory/embeddings）
        "has_embedding": node.embedding is not None and bool(node.embedding_dim),
        "embedding_model": node.embedding_model or "",
        "embedding_dim": node.embedding_dim or 0,
        "embedded_at": node.embedded_at.isoformat() if node.embedded_at else "",
        "created_at": node.created_at.isoformat() if node.created_at else "",
        "updated_at": node.updated_at.isoformat() if node.updated_at else "",
    }


def build_paths(
    db: Session,
    seed_ids: Iterable[str],
    *,
    max_hops: int = 2,
    max_paths: int = 8,
    only_enabled: bool = False,
    exclude_superseded: bool = False,
) -> list[dict[str, Any]]:
    """从命中的节点出发，沿关系扩展出可追溯的记忆路径。"""

    nodes, adj = adjacency(db, only_enabled=only_enabled, exclude_superseded=exclude_superseded)
    paths: list[dict[str, Any]] = []
    seen: set[tuple[str, ...]] = set()

    def push(node_ids: list[str], edges: list[MemoryEdge]) -> None:
        key = tuple(node_ids)
        if key in seen:
            return
        seen.add(key)
        paths.append(
            {
                "nodes": [serialize_node(nodes[node_id]) for node_id in node_ids],
                "edges": [
                    {
                        "source": edge.source_id,
                        "target": edge.target_id,
                        "relation": edge.relation,
                        "reason": edge.reason,
                        "weight": round(edge.weight, 3),
                    }
                    for edge in edges
                ],
            }
        )

    for seed_id in seed_ids:
        if seed_id not in nodes:
            continue
        push([seed_id], [])
        queue: deque[tuple[str, list[str], list[MemoryEdge]]] = deque([(seed_id, [seed_id], [])])
        while queue and len(paths) < max_paths * 6:
            current, node_path, edge_path = queue.popleft()
            if len(edge_path) >= max_hops:
                continue
            for edge, other in adj[current]:
                if other in node_path:
                    continue
                next_nodes = [*node_path, other]
                next_edges = [*edge_path, edge]
                push(next_nodes, next_edges)
                queue.append((other, next_nodes, next_edges))

    paths.sort(key=lambda item: (len(item["nodes"]), -item["nodes"][-1]["weight"]))
    return paths[:max_paths]


def node_detail(db: Session, node_id: str) -> dict[str, Any] | None:
    node = db.get(MemoryNode, node_id)
    if node is None:
        return None

    nodes, adj = adjacency(db)
    relations = []
    for edge, other_id in adj.get(node_id, []):
        other = nodes.get(other_id)
        if other is None:
            continue
        relations.append(
            {
                "edge_id": edge.id,
                "relation": edge.relation,
                "reason": edge.reason,
                "weight": round(edge.weight, 3),
                "direction": "out" if edge.source_id == node_id else "in",
                "node": serialize_node(other),
            }
        )

    return {
        "node": serialize_node(node),
        "relations": relations,
        "paths": build_paths(db, [node_id], max_hops=2, max_paths=10),
        "created_at": node.created_at.isoformat() if node.created_at else "",
        "updated_at": node.updated_at.isoformat() if node.updated_at else "",
        "session_id": node.session_id,
        "message_id": node.message_id,
    }


def find_node_references(db: Session, node_id: str) -> list[MemoryNode]:
    """找出正文引用了某节点 id、或通过 supersedes/superseded_by 指向它的其他节点。"""

    target = str(node_id or "").strip()
    if not target:
        return []
    refs: list[MemoryNode] = []
    for other in db.scalars(select(MemoryNode)).all():
        if other.id == target:
            continue
        if (
            target in (other.content or "")
            or other.supersedes == target
            or other.superseded_by == target
        ):
            refs.append(other)
    return refs


def _annotate_deleted_references(db: Session, node_id: str) -> None:
    marker = f"[注] 文中引用的节点 {node_id} 已删除"
    for ref in find_node_references(db, node_id):
        changed = False
        if node_id in (ref.content or "") and marker not in (ref.content or ""):
            ref.content = (ref.content or "").rstrip() + "\n" + marker
            ref.content_hash = content_hash(ref.content) or None
            changed = True
        if ref.supersedes == node_id:
            ref.supersedes = None
            changed = True
        if ref.superseded_by == node_id:
            ref.superseded_by = None
            changed = True
        if changed:
            ref.updated_at = utcnow()


def delete_node(db: Session, node_id: str) -> bool:
    node = db.get(MemoryNode, node_id)
    if node is None:
        return False
    _annotate_deleted_references(db, node_id)
    db.delete(node)
    db.commit()
    return True


def delete_nodes(db: Session, node_ids: Sequence[str]) -> int:
    """批量删除节点及其关联关系，返回实际删除的节点数。"""

    ids = [node_id for node_id in dict.fromkeys(node_ids) if node_id]
    if not ids:
        return 0
    nodes = list(db.scalars(select(MemoryNode).where(MemoryNode.id.in_(ids))).all())
    if not nodes:
        return 0
    for target_id in ids:
        _annotate_deleted_references(db, target_id)
    edge_stmt = select(MemoryEdge).where(
        MemoryEdge.source_id.in_(ids) | MemoryEdge.target_id.in_(ids)
    )
    for edge in db.scalars(edge_stmt).all():
        db.delete(edge)
    for node in nodes:
        db.delete(node)
    db.commit()
    return len(nodes)


def find_similar_nodes(
    db: Session,
    *,
    title: str = "",
    content: str = "",
    topic_key: str | None = None,
    kind: str | None = None,
    exclude_id: str | None = None,
    limit: int = 5,
) -> list[MemoryNode]:
    """查找与待写入内容相似的已有记忆（供 save_memory 返回 similar_existing 提示）。"""

    clean_topic = normalize_topic_key(topic_key)
    norm_title = normalize_key(title) if title else ""
    digest = content_hash(content) if content else ""
    kinds = [kind] if kind else ["fact", "summary"]
    candidates = all_nodes(
        db, kinds, limit=800, only_enabled=False, exclude_superseded=True
    )
    scored: list[tuple[float, MemoryNode]] = []
    for node in candidates:
        if exclude_id and node.id == exclude_id:
            continue
        score = 0.0
        if clean_topic and node.topic_key == clean_topic:
            score = max(score, 0.99)
        if norm_title and node.norm_key == norm_title:
            score = max(score, 1.0)
        if digest and (node.content_hash == digest or content_hash(node.content) == digest):
            score = max(score, 0.98)
        if content and node.content:
            score = max(score, content_overlap_similarity(node.content, content))
            score = max(
                score,
                content_overlap_similarity(f"{node.title}\n{node.content}", f"{title}\n{content}"),
            )
        if score >= 0.75:
            scored.append((score, node))
    scored.sort(key=lambda item: (item[0], item[1].weight), reverse=True)
    return [node for _, node in scored[:limit]]


def merge_nodes(
    db: Session,
    node_ids: Sequence[str],
    *,
    target_id: str | None = None,
    title: str | None = None,
    content: str | None = None,
) -> tuple[MemoryNode | None, list[str], list[str]]:
    """把多条记忆合并到目标节点：合并正文、权重、隐私与来源，其余节点标记为被取代。

    返回 (目标节点, 被合并的节点 id 列表, 失败/跳过说明列表)。
    """

    ids = [item for item in dict.fromkeys(str(x or "").strip() for x in node_ids) if item]
    if not ids:
        raise ValueError("node_ids 不能为空")
    target_key = str(target_id or "").strip() or ids[0]
    if target_key not in ids:
        ids.insert(0, target_key)
    nodes: list[MemoryNode] = []
    warnings: list[str] = []
    for node_id in ids:
        node = db.get(MemoryNode, node_id)
        if node is None:
            warnings.append(f"未找到节点 {node_id}")
            continue
        if node.kind not in {"fact", "summary"}:
            warnings.append(f"节点 {node_id} 类型为 {node.kind}，不参与合并")
            continue
        nodes.append(node)
    target = next((node for node in nodes if node.id == target_key), None)
    if target is None:
        return None, [], warnings
    others = [node for node in nodes if node.id != target.id]
    if not others and content is None and title is None:
        return target, [], warnings

    # 合并正文：保留目标节点内容在前，补充其他节点中不重复的内容
    pieces: list[tuple[str, str]] = [(target.title, target.content or "")]
    for other in others:
        pieces.append((other.title, other.content or ""))
    if content is not None:
        pieces = [(title or target.title, content)] + pieces[1:]
    merged_parts: list[str] = []
    for _, text in pieces:
        clean = (text or "").strip()
        if not clean:
            continue
        duplicate = any(
            content_similarity(clean, existing) >= DEDUPE_SIMILARITY_THRESHOLD
            for existing in merged_parts
        )
        if not duplicate:
            merged_parts.append(clean)
    new_content = "\n\n".join(merged_parts)
    if new_content != (target.content or ""):
        target.content = new_content
        target.content_hash = content_hash(new_content) or None
        target.embedding = None
        target.embedding_text_hash = None
        target.embedded_at = None
    if title and title.strip() and title.strip() != target.title:
        new_title = title.strip()[:300]
        new_key = normalize_key(new_title)
        conflict = db.scalar(
            select(MemoryNode).where(
                MemoryNode.kind == target.kind,
                MemoryNode.norm_key == new_key,
                MemoryNode.id != target.id,
            )
        )
        if conflict is None:
            target.title = new_title
            target.norm_key = new_key
        else:
            warnings.append(f"目标标题与节点 {conflict.id} 冲突，已保留原标题")

    target.weight = max(
        [clamp_weight(target.weight)] + [clamp_weight(node.weight) for node in others]
    )
    target.write_path = "explicit"
    if target.superseded_by:
        target.superseded_by = None
    topic_options = [target.topic_key] + [node.topic_key for node in others]
    target.topic_key = next((key for key in topic_options if key), target.topic_key)
    merged_ids = _parse_message_ids(target.source_message_ids)
    for node in others:
        for item in _parse_message_ids(node.source_message_ids):
            if item not in merged_ids:
                merged_ids.append(item)
    target.source_message_ids = _dump_message_ids(merged_ids)
    privacy_rank = {"public": 0, "private": 1, "sensitive": 2}
    for node in others:
        if privacy_rank.get(node.privacy, 1) > privacy_rank.get(target.privacy, 1):
            target.privacy = node.privacy
    target.enabled = bool(target.enabled or any(bool(node.enabled) for node in others))
    target.updated_at = utcnow()
    db.flush()
    for other in others:
        _apply_supersede(
            db, other, target, f"合并记忆：并入「{target.title[:40]}」（节点 {target.id}）"
        )
    db.flush()
    return target, [node.id for node in others], warnings


LEGACY_EXPIRED_MARKERS = ("[已过期]", "【已过期】", "[过期]", "【过期】", "(已过期)", "（已过期）")


def backfill_legacy_superseded(db: Session) -> int:
    """把历史上靠标题/正文手标「[已过期]」的旧节点回填成真正的 superseded_by 关系。

    启动时执行一次（幂等）：为每条已过期旧记忆寻找同类型、更新且同主题的当前节点，
    建立 reference 边并把旧节点权重压到阈值以下；找不到替代节点时仅压低权重，仍保留可追溯。
    """

    nodes = list(
        db.scalars(
            select(MemoryNode).where(
                MemoryNode.superseded_by.is_(None),
                MemoryNode.kind.in_(("fact", "summary")),
            )
        ).all()
    )
    if not nodes:
        return 0

    def _is_legacy(node: MemoryNode) -> bool:
        text = f"{node.title or ''}\n{(node.content or '')[:120]}"
        return any(marker in text for marker in LEGACY_EXPIRED_MARKERS)

    legacy_nodes = [node for node in nodes if _is_legacy(node)]
    if not legacy_nodes:
        return 0
    legacy_ids = {node.id for node in legacy_nodes}
    candidates = [
        node
        for node in nodes
        if node.id not in legacy_ids and bool(node.enabled)
    ]

    def _timestamp(node: MemoryNode) -> datetime:
        # 以创建时间判断新旧更可靠：历史节点的 updated_at 可能曾被检索召回刷新过
        value = node.created_at or node.updated_at
        if value is None:
            return datetime.min.replace(tzinfo=timezone.utc)
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value

    updated = 0
    for old in legacy_nodes:
        old_time = _timestamp(old)
        best: MemoryNode | None = None
        best_score = 0.0
        for cand in candidates:
            if cand.kind != old.kind or cand.id == old.id:
                continue
            if _timestamp(cand) < old_time:
                continue
            score = 0.0
            old_topic = normalize_topic_key(old.topic_key)
            cand_topic = normalize_topic_key(cand.topic_key)
            if old_topic and cand_topic and old_topic == cand_topic:
                score = 1.0
            title_score = content_overlap_similarity(old.title or "", cand.title or "")
            content_score = content_overlap_similarity(old.content or "", cand.content or "")
            score = max(score, title_score * 0.9, content_score)
            if score >= 0.45 and score > best_score:
                best = cand
                best_score = score
        if best is not None:
            _apply_supersede(db, old, best, "历史 [已过期] 记忆回填为被新结论取代")
            updated += 1
        else:
            capped = min(clamp_weight(old.weight, 0.5), SUPERSEDED_WEIGHT_CAP)
            if capped < old.weight:
                old.weight = capped
                updated += 1
    if updated:
        db.commit()
    return updated


def stats(db: Session) -> dict[str, Any]:
    nodes = all_nodes(db, limit=5000)
    by_kind: dict[str, int] = {kind: 0 for kind in NODE_KINDS}
    for node in nodes:
        by_kind[node.kind] = by_kind.get(node.kind, 0) + 1
    edge_count = len(db.scalars(select(MemoryEdge.id)).all())
    return {"nodes": len(nodes), "edges": edge_count, "by_kind": by_kind}
