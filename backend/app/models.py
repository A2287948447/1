import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


def new_id() -> str:
    return uuid.uuid4().hex


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class ApiSource(Base):
    """一个可调用的模型 API 源（OpenAI 兼容接口 / OpenAI Responses 接口）。"""

    __tablename__ = "api_sources"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(120))
    api_type: Mapped[str] = mapped_column(String(40), default="openai-completions")
    base_url: Mapped[str] = mapped_column(String(500))
    api_key: Mapped[str] = mapped_column(Text, default="")
    default_model: Mapped[str] = mapped_column(String(120))
    is_active: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class ChatSession(Base):
    __tablename__ = "chat_sessions"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    title: Mapped[str] = mapped_column(String(200), default="新会话")
    api_source_id: Mapped[str | None] = mapped_column(
        String(32), ForeignKey("api_sources.id", ondelete="SET NULL"), nullable=True
    )
    model: Mapped[str | None] = mapped_column(String(120), nullable=True)
    system_prompt: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 外部聊天通道映射键（如 qq:c2c:<openid> / qq:group:<group_openid>），用于复用同一个会话
    external_key: Mapped[str | None] = mapped_column(
        String(160), nullable=True, unique=True, index=True
    )
    # 会话来源端：web / qq_c2c / qq_group / cli / api（不同端上的会话需要能被区分）
    channel: Mapped[str] = mapped_column(String(32), default="web")
    # 会话内容概括（每轮对话后自动生成），与标题一起作为记忆元数据
    summary: Mapped[str] = mapped_column(Text, default="")
    # 标题是否仍由系统自动生成；用户手动改名后不再自动覆盖
    auto_title: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    messages: Mapped[list["Message"]] = relationship(
        back_populates="session",
        cascade="all, delete-orphan",
        order_by="Message.id",
    )


class Message(Base):
    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("chat_sessions.id", ondelete="CASCADE"), index=True
    )
    role: Mapped[str] = mapped_column(String(20))
    content: Mapped[str] = mapped_column(Text, default="")
    # 助手回复引用的记忆路径（JSON），用于前台追溯
    memory_path: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    session: Mapped[ChatSession] = relationship(back_populates="messages")


class MemoryNode(Base):
    """知识图谱节点：原始数据 / 事实数据 / AI 总结。"""

    __tablename__ = "memory_nodes"
    __table_args__ = (UniqueConstraint("kind", "norm_key", name="uq_memory_node"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    kind: Mapped[str] = mapped_column(String(16), index=True)  # raw | tool | fact | summary | task
    title: Mapped[str] = mapped_column(String(300))
    content: Mapped[str] = mapped_column(Text, default="")
    norm_key: Mapped[str] = mapped_column(String(64), index=True)
    # 主题去重键（如 pref:reply_style）：同一主题的结论共用同一个 key，写入时据此合并或替换
    topic_key: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)
    # 规范化正文的 hash，用于内容级精确去重
    content_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    # 版本替代关系：本节点取代了哪条旧记忆 / 本节点被哪条新记忆取代
    supersedes: Mapped[str | None] = mapped_column(String(32), nullable=True)
    superseded_by: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    # 写入路径：extract（自动抽取）| explicit（模型主动调用记忆工具）| system（raw/tool/task 等系统节点）
    write_path: Mapped[str | None] = mapped_column(String(16), nullable=True, default="extract")
    # 来源消息 id 列表（JSON 数组字符串），便于溯源
    source_message_ids: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 召回统计：用于时间衰减判断「近期是否再次命中」
    recall_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # last_recalled_at 保留历史召回统计；last_accessed_at 单独记录最近一次被检索/读取的时间，
    # 不参与时间衰减与新旧判断，避免“越常被检索就越新”。
    last_recalled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_accessed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    weight: Mapped[float] = mapped_column(Float, default=0.5)
    # 隐私级别：public 可跨会话注入；private 仅来源会话注入；sensitive 不自动注入
    privacy: Mapped[str] = mapped_column(String(16), default="public")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    device: Mapped[str] = mapped_column(String(64), default="local")
    session_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    # 会话元数据：会话名称（内容概括）与来源端，便于 Agent 区分记忆来自哪个会话/哪个端
    session_title: Mapped[str | None] = mapped_column(String(200), nullable=True)
    session_channel: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    message_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # 本地 embedding 向量（float32 小端二进制），用于可视化与 RAG 语义检索
    embedding: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    embedding_model: Mapped[str | None] = mapped_column(String(160), nullable=True)
    embedding_dim: Mapped[int | None] = mapped_column(Integer, nullable=True)
    embedding_text_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    embedded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # 注意：这里不能使用 onupdate，否则召回计数 / 向量补全等后台更新也会刷新“内容更新时间”，
    # 导致时间衰减与新旧判断失真。所有内容/元数据修改处会显式写入 updated_at。
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    @property
    def has_embedding(self) -> bool:
        return self.embedding is not None and bool(self.embedding_dim)


class ScheduledTask(Base):
    """定时任务：按设定时间执行指定 prompt，同时作为 task 记忆节点出现在知识图谱中。

    primary key 与对应的 MemoryNode.id 相同，删除 task 节点会级联删除本记录。
    """

    __tablename__ = "scheduled_tasks"

    id: Mapped[str] = mapped_column(
        String(32), ForeignKey("memory_nodes.id", ondelete="CASCADE"), primary_key=True
    )
    title: Mapped[str] = mapped_column(String(200), default="")
    prompt: Mapped[str] = mapped_column(Text, default="")
    # once（一次性）| daily（每天）| weekly（每周）
    schedule_type: Mapped[str] = mapped_column(String(16), default="once")
    # 一次性任务的执行时间（UTC，naive）
    run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # 周期任务的执行时刻（北京时间 HH:MM）
    time_of_day: Mapped[str] = mapped_column(String(5), default="")
    # 每周任务的星期（0=周一 ... 6=周日）
    weekday: Mapped[int | None] = mapped_column(Integer, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    next_run_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_status: Mapped[str] = mapped_column(String(16), default="")  # success | error | running
    last_result: Mapped[str] = mapped_column(Text, default="")
    run_count: Mapped[int] = mapped_column(Integer, default=0)
    # 任务执行使用的专用会话（保存对话记录与工作区文件）
    session_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    # 创建任务的来源会话 / 来源端 / QQ 推送目标
    source_session_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    source_channel: Mapped[str | None] = mapped_column(String(32), nullable=True)
    notify_external_key: Mapped[str | None] = mapped_column(String(160), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class MemoryEdge(Base):
    """节点之间的关系：推理 / 支撑，均需 reason。"""

    __tablename__ = "memory_edges"
    __table_args__ = (
        UniqueConstraint("source_id", "target_id", "relation", name="uq_memory_edge"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    source_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("memory_nodes.id", ondelete="CASCADE"), index=True
    )
    target_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("memory_nodes.id", ondelete="CASCADE"), index=True
    )
    relation: Mapped[str] = mapped_column(String(16), index=True)  # inference | support
    reason: Mapped[str] = mapped_column(Text, default="")
    weight: Mapped[float] = mapped_column(Float, default=0.5)
    privacy: Mapped[str] = mapped_column(String(16), default="private")
    device: Mapped[str] = mapped_column(String(64), default="local")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AppSetting(Base):
    """简单键值配置（记忆开关、每日总结时间等）。"""

    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class MemoryJobRun(Base):
    """记忆整理任务执行记录。"""

    __tablename__ = "memory_job_runs"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    kind: Mapped[str] = mapped_column(String(32), default="daily")
    status: Mapped[str] = mapped_column(String(16), default="running")  # running | success | error
    note: Mapped[str] = mapped_column(Text, default="")
    scanned: Mapped[int] = mapped_column(Integer, default=0)
    created_nodes: Mapped[int] = mapped_column(Integer, default=0)
    created_edges: Mapped[int] = mapped_column(Integer, default=0)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
