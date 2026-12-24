export interface ApiSource {
  id: string
  name: string
  api_type: 'openai-completions' | 'openai-responses'
  base_url: string
  default_model: string
  api_key_preview: string
  is_active: boolean
  created_at: string
  updated_at: string
}

export interface ApiSourcePayload {
  name: string
  api_type: 'openai-completions' | 'openai-responses'
  base_url: string
  default_model: string
  api_key?: string
  is_active?: boolean
}

export interface ChatSession {
  id: string
  title: string
  api_source_id: string | null
  model: string | null
  system_prompt: string | null
  external_key?: string | null
  channel?: string | null
  summary?: string | null
  created_at: string
  updated_at: string
}

export interface ChatMessage {
  id: number
  role: 'user' | 'assistant'
  content: string
  memory_path?: string
  created_at: string
}

export interface SessionDetail extends ChatSession {
  messages: ChatMessage[]
}

// ---------------------------------------------------------------------------
// 记忆图谱
// ---------------------------------------------------------------------------

export type MemoryKind = 'raw' | 'tool' | 'fact' | 'summary' | 'task'
export type MemoryRelation = 'inference' | 'support' | 'reference'

export interface MemoryNode {
  id: string
  kind: MemoryKind
  title: string
  content: string
  weight: number
  privacy: string
  enabled?: boolean
  topic_key?: string
  content_hash?: string
  supersedes?: string
  superseded_by?: string
  is_superseded?: boolean
  write_path?: string
  source_message_ids?: number[]
  recall_count?: number
  last_recalled_at?: string
  last_accessed_at?: string
  device: string
  session_id?: string | null
  session_title?: string | null
  session_channel?: string | null
  session_channel_label?: string | null
  message_id?: number | null
  has_embedding?: boolean
  embedding_model?: string
  embedding_dim?: number
  embedded_at?: string
  created_at?: string
  updated_at?: string
}

export interface MemoryEdge {
  id?: string
  source_id?: string
  target_id?: string
  source?: string
  target?: string
  relation: MemoryRelation
  reason: string
  weight: number
  privacy?: string
}

export interface MemoryPath {
  nodes: MemoryNode[]
  edges: MemoryEdge[]
}

export interface MemoryTrace {
  used: boolean
  queries: string[]
  nodes: MemoryNode[]
  paths: MemoryPath[]
}

export interface MemoryEmbeddingStats {
  enabled: boolean
  backend: string
  model: string
  configured_model: string
  dim: number
  loaded: boolean
  load_error?: string
  total_nodes: number
  embedded_nodes: number
  up_to_date_nodes: number
  pending_nodes: number
  vector_weight: number
  semantic_threshold: number
  auto_backfill: boolean
  cache_dir: string
  model_dir: string
}

export interface MemoryGraphPayload {
  nodes: MemoryNode[]
  edges: MemoryEdge[]
  stats: {
    nodes: number
    edges: number
    by_kind: Record<string, number>
    embeddings?: MemoryEmbeddingStats
  }
}

export interface MemorySettings {
  enabled: boolean
  daily_time: string
  last_run_date: string
  device: string
  model: string | null
}

export interface MemoryJob {
  id: string
  kind: string
  status: string
  note: string
  scanned: number
  created_nodes: number
  created_edges: number
  started_at: string
  finished_at: string | null
}

export interface MemoryNodeDetail {
  node: MemoryNode
  relations: Array<{
    edge_id: string
    relation: MemoryRelation
    reason: string
    weight: number
    direction: 'in' | 'out'
    node: MemoryNode
  }>
  paths: MemoryPath[]
  created_at: string
  updated_at: string
  session_id: string | null
  message_id: number | null
}

export interface StreamEvent {
  type:
    | 'start'
    | 'delta'
    | 'done'
    | 'error'
    | 'memory'
    | 'memory_written'
    | 'session_updated'
    | 'tool_start'
    | 'tool_end'
  text?: string
  content?: string
  message?: string
  model?: string
  tool?: string
  args?: {
    query?: string
    max_results?: number
    path?: string
    content?: string
    command?: string
    cwd?: string
    recursive?: boolean
  }
  ok?: boolean
  preview?: string
  memory?: MemoryTrace
  queries?: string[]
  paths?: MemoryPath[]
  nodes?: MemoryNode[]
  created_nodes?: number
  created_edges?: number
  title?: string
  summary?: string
  channel?: string
  channel_label?: string
  updated_nodes?: number
}

/** 前台展示用：在消息上附加记忆痕迹与工具调用 */
export interface UiToolCall {
  tool: string
  query: string
  status: 'running' | 'done' | 'error'
  preview?: string
}

export interface UiMessage extends ChatMessage {
  memory?: MemoryTrace
  memoryWritten?: { nodes: number; edges: number }
  tools?: UiToolCall[]
}


// ---------------------------------------------------------------------------
// 工作区
// ---------------------------------------------------------------------------

export interface WorkspaceEntry {
  name: string
  path: string
  type: 'file' | 'dir'
  size: number
  modified_at?: string | null
  children?: WorkspaceEntry[]
}

export interface WorkspaceTree {
  workspace_id: string
  entries: WorkspaceEntry[]
  truncated: boolean
}

export interface WorkspaceFile {
  path: string
  name: string
  size: number
  modified_at?: string | null
  binary: boolean
  too_large: boolean
  content: string
  mime: string
}

export interface WorkspaceExecResult {
  command: string
  cwd: string
  stdout: string
  stderr: string
  exit_code: number | null
  timed_out: boolean
  truncated: boolean
  duration_ms: number
}

export interface AuthStatus {
  enabled: boolean
  authenticated: boolean
  username: string
  configPath?: string | null
  configSource?: string | null
  configError?: string | null
  configCandidates?: { path: string; exists: boolean }[]
}


// ---------------------------------------------------------------------------
// 定时任务
// ---------------------------------------------------------------------------

export type TaskScheduleType = 'once' | 'daily' | 'weekly'

export interface ScheduledTask {
  id: string
  node_id: string
  title: string
  prompt: string
  schedule_type: TaskScheduleType
  run_at: string
  time_of_day: string
  weekday: number | null
  weekday_label: string
  schedule_text: string
  enabled: boolean
  next_run_at: string
  next_run_text: string
  last_run_at: string
  last_run_text: string
  last_status: string
  last_result: string
  run_count: number
  session_id: string
  source_session_id: string
  source_channel: string
  created_at: string
  updated_at: string
}

export interface ScheduledTaskPayload {
  title?: string
  prompt: string
  schedule_type?: TaskScheduleType
  run_at?: string
  time?: string
  weekday?: string | number
  session_id?: string
}

export interface ScheduledTaskUpdatePayload {
  title?: string
  prompt?: string
  schedule_type?: TaskScheduleType
  run_at?: string
  time?: string
  weekday?: string | number
  enabled?: boolean
}

export interface ScheduledTaskRunResult {
  status: string
  task_id: string
  title?: string
  reply?: string
  message?: string
  session_id?: string
}
