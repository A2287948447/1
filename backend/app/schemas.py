from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

ApiType = Literal["openai-completions", "openai-responses"]


def mask_key(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 8:
        return "****"
    return f"{key[:4]}****{key[-4:]}"


class ApiSourceBase(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    api_type: ApiType = "openai-completions"
    base_url: str = Field(min_length=1, max_length=500)
    default_model: str = Field(min_length=1, max_length=120)


class ApiSourceCreate(ApiSourceBase):
    api_key: str = ""
    is_active: bool = False


class ApiSourceUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    api_type: ApiType | None = None
    base_url: str | None = Field(default=None, min_length=1, max_length=500)
    default_model: str | None = Field(default=None, min_length=1, max_length=120)
    api_key: str | None = None
    is_active: bool | None = None


class ApiSourceRead(ApiSourceBase):
    model_config = ConfigDict(from_attributes=True)

    id: str
    api_key_preview: str
    is_active: bool
    created_at: datetime
    updated_at: datetime


class SessionCreate(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    api_source_id: str | None = None
    model: str | None = Field(default=None, max_length=120)
    system_prompt: str | None = None
    # 会话来源端：web / cli / api / qq_c2c / qq_group
    channel: str | None = Field(default=None, max_length=32)


class SessionUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    api_source_id: str | None = None
    model: str | None = Field(default=None, max_length=120)
    system_prompt: str | None = None


class MessageRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    role: str
    content: str
    memory_path: str = ""
    created_at: datetime


class SessionRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    title: str
    api_source_id: str | None
    model: str | None
    system_prompt: str | None
    external_key: str | None = None
    channel: str = "web"
    summary: str = ""
    created_at: datetime
    updated_at: datetime


class SessionDetail(SessionRead):
    messages: list[MessageRead] = Field(default_factory=list)


class ChatRequest(BaseModel):
    content: str = Field(min_length=1)


# ---------------------------------------------------------------------------
# 知识图谱记忆
# ---------------------------------------------------------------------------


class MemoryNodeRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    kind: str
    title: str
    content: str
    weight: float
    privacy: str
    enabled: bool = True
    topic_key: str = ""
    content_hash: str = ""
    supersedes: str = ""
    superseded_by: str = ""
    is_superseded: bool = False
    write_path: str = "extract"
    source_message_ids: list[int] = Field(default_factory=list)
    recall_count: int = 0
    last_recalled_at: str = ""
    last_accessed_at: str = ""
    device: str
    session_id: str | None = None
    session_title: str | None = None
    session_channel: str | None = None
    message_id: int | None = None
    has_embedding: bool = False
    embedding_model: str = ""
    embedding_dim: int = 0
    embedded_at: datetime | None = None
    created_at: datetime
    updated_at: datetime

    @field_validator("embedded_at", mode="before")
    @classmethod
    def _empty_embedded_at(cls, value):
        return None if value in ("", None) else value


class MemoryEdgeRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    source_id: str
    target_id: str
    relation: str
    reason: str
    weight: float
    privacy: str


class MemoryGraphRead(BaseModel):
    nodes: list[MemoryNodeRead]
    edges: list[MemoryEdgeRead]
    stats: dict[str, object]


class MemorySettingsRead(BaseModel):
    enabled: bool
    daily_time: str
    last_run_date: str
    device: str
    model: str | None = None


class MemorySettingsUpdate(BaseModel):
    enabled: bool | None = None
    daily_time: str | None = Field(
        default=None, pattern=r"^([01]\d|2[0-3]):[0-5]\d$"
    )


class MemoryJobRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    kind: str
    status: str
    note: str
    scanned: int
    created_nodes: int
    created_edges: int
    started_at: datetime
    finished_at: datetime | None = None


# ---------------------------------------------------------------------------
# 本地 CLI 同步
# ---------------------------------------------------------------------------


class ModelConfig(BaseModel):
    """本地 CLI 传上来的模型配置，用于服务端记忆检索/抽取。"""

    api_type: str = "openai-completions"
    base_url: str = Field(min_length=1)
    model: str = Field(min_length=1)
    api_key: str = ""


class MessageSyncRequest(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1)
    memory_path: str = ""


class MemoryRetrieveRequest(BaseModel):
    question: str = Field(min_length=1)
    session_id: str | None = None
    llm: ModelConfig | None = None


class MemoryRetrieveResponse(BaseModel):
    used: bool = False
    queries: list[str] = Field(default_factory=list)
    nodes: list[dict] = Field(default_factory=list)
    paths: list[dict] = Field(default_factory=list)
    context: str = ""


class MemoryBatchDeleteRequest(BaseModel):
    ids: list[str] = Field(default_factory=list)


class MemoryIngestRequest(BaseModel):
    session_id: str | None = None
    user_text: str
    assistant_text: str
    tool_notes: list[str] = Field(default_factory=list)
    referenced_node_ids: list[str] = Field(default_factory=list)
    llm: ModelConfig | None = None


# ---------------------------------------------------------------------------
# 工作区
# ---------------------------------------------------------------------------


class WorkspaceEntry(BaseModel):
    name: str
    path: str
    type: Literal["file", "dir"]
    size: int = 0
    modified_at: str | None = None
    children: list["WorkspaceEntry"] = Field(default_factory=list)


WorkspaceEntry.model_rebuild()


class WorkspaceTreeRead(BaseModel):
    workspace_id: str
    entries: list[WorkspaceEntry] = Field(default_factory=list)
    truncated: bool = False


class WorkspaceFileRead(BaseModel):
    path: str
    name: str
    size: int
    modified_at: str | None = None
    binary: bool = False
    too_large: bool = False
    content: str = ""
    mime: str = "application/octet-stream"


class WorkspaceFileWrite(BaseModel):
    path: str = Field(min_length=1)
    content: str = ""


class WorkspacePathRequest(BaseModel):
    path: str = Field(min_length=1)


class WorkspaceRenameRequest(BaseModel):
    path: str = Field(min_length=1)
    new_path: str = Field(min_length=1)


class WorkspaceExecRequest(BaseModel):
    command: str = Field(min_length=1)
    cwd: str = "."
    timeout: float | None = Field(default=None, ge=1, le=120)


class WorkspaceExecResult(BaseModel):
    command: str
    cwd: str
    stdout: str = ""
    stderr: str = ""
    exit_code: int | None = None
    timed_out: bool = False
    truncated: bool = False
    duration_ms: int = 0


# ---------------------------------------------------------------------------
# 定时任务
# ---------------------------------------------------------------------------


class ScheduledTaskCreate(BaseModel):
    title: str = ""
    prompt: str = Field(min_length=1)
    schedule_type: Literal["once", "daily", "weekly"] | None = None
    run_at: str | None = None
    time: str | None = None
    weekday: str | int | None = None
    session_id: str | None = None


class ScheduledTaskUpdate(BaseModel):
    title: str | None = None
    prompt: str | None = None
    schedule_type: Literal["once", "daily", "weekly"] | None = None
    run_at: str | None = None
    time: str | None = None
    weekday: str | int | None = None
    enabled: bool | None = None


class ScheduledTaskRead(BaseModel):
    id: str
    node_id: str
    title: str
    prompt: str
    schedule_type: str
    run_at: str = ""
    time_of_day: str = ""
    weekday: int | None = None
    weekday_label: str = ""
    schedule_text: str = ""
    enabled: bool = True
    next_run_at: str = ""
    next_run_text: str = ""
    last_run_at: str = ""
    last_run_text: str = ""
    last_status: str = ""
    last_result: str = ""
    run_count: int = 0
    session_id: str = ""
    source_session_id: str = ""
    source_channel: str = ""
    created_at: str = ""
    updated_at: str = ""


class ScheduledTaskRunResult(BaseModel):
    status: str
    task_id: str
    title: str = ""
    reply: str = ""
    message: str = ""
    session_id: str = ""
