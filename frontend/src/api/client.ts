import type {
  ApiSource,
  ApiSourcePayload,
  AuthStatus,
  ChatSession,
  MemoryGraphPayload,
  MemoryJob,
  MemoryNodeDetail,
  MemorySettings,
  ScheduledTask,
  ScheduledTaskPayload,
  ScheduledTaskRunResult,
  ScheduledTaskUpdatePayload,
  SessionDetail,
  StreamEvent,
  WorkspaceExecResult,
  WorkspaceFile,
  WorkspaceTree,
} from '../types'

const BASE = '/api'

function notifyUnauthorized() {
  window.dispatchEvent(new CustomEvent('milo:unauthorized'))
}

export const authApi = {
  status: () => request<AuthStatus>('/auth/status'),
  login: (username: string, password: string) =>
    request<AuthStatus>('/auth/login', {
      method: 'POST',
      body: JSON.stringify({ username, password }),
    }),
  logout: () => request<{ ok: boolean }>('/auth/logout', { method: 'POST' }),
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(`${BASE}${path}`, {
    headers: { 'Content-Type': 'application/json' },
    ...init,
  })

  if (!response.ok) {
    if (response.status === 401) notifyUnauthorized()
    let detail = `请求失败（${response.status}）`
    try {
      const body = await response.json()
      if (typeof body?.detail === 'string') detail = body.detail
    } catch {
      /* 忽略非 JSON 响应 */
    }
    throw new Error(detail)
  }

  if (response.status === 204) return undefined as T
  return (await response.json()) as T
}

export const apiSourcesApi = {
  list: () => request<ApiSource[]>('/api-sources'),
  create: (payload: ApiSourcePayload) =>
    request<ApiSource>('/api-sources', { method: 'POST', body: JSON.stringify(payload) }),
  update: (id: string, payload: Partial<ApiSourcePayload>) =>
    request<ApiSource>(`/api-sources/${id}`, { method: 'PATCH', body: JSON.stringify(payload) }),
  activate: (id: string) => request<ApiSource>(`/api-sources/${id}/activate`, { method: 'POST' }),
  remove: (id: string) => request<void>(`/api-sources/${id}`, { method: 'DELETE' }),
}

export const sessionsApi = {
  list: () => request<ChatSession[]>('/sessions'),
  create: (payload: { title?: string } = {}) =>
    request<ChatSession>('/sessions', { method: 'POST', body: JSON.stringify(payload) }),
  detail: (id: string) => request<SessionDetail>(`/sessions/${id}`),
  update: (id: string, payload: Partial<Pick<ChatSession, 'title' | 'api_source_id' | 'model' | 'system_prompt'>>) =>
    request<ChatSession>(`/sessions/${id}`, { method: 'PATCH', body: JSON.stringify(payload) }),
  remove: (id: string) => request<void>(`/sessions/${id}`, { method: 'DELETE' }),
}

export const workspaceApi = {
  tree: (workspaceId: string) =>
    request<WorkspaceTree>(`/workspaces/${encodeURIComponent(workspaceId)}/tree`),
  file: (workspaceId: string, path: string) =>
    request<WorkspaceFile>(
      `/workspaces/${encodeURIComponent(workspaceId)}/file?path=${encodeURIComponent(path)}`,
    ),
  writeFile: (workspaceId: string, path: string, content: string) =>
    request<WorkspaceFile>(`/workspaces/${encodeURIComponent(workspaceId)}/file`, {
      method: 'PUT',
      body: JSON.stringify({ path, content }),
    }),
  makeDir: (workspaceId: string, path: string) =>
    request<{ path: string }>(`/workspaces/${encodeURIComponent(workspaceId)}/dir`, {
      method: 'POST',
      body: JSON.stringify({ path }),
    }),
  rename: (workspaceId: string, path: string, newPath: string) =>
    request<{ path: string }>(`/workspaces/${encodeURIComponent(workspaceId)}/rename`, {
      method: 'POST',
      body: JSON.stringify({ path, new_path: newPath }),
    }),
  removeEntry: (workspaceId: string, path: string) =>
    request<void>(
      `/workspaces/${encodeURIComponent(workspaceId)}/entry?path=${encodeURIComponent(path)}`,
      { method: 'DELETE' },
    ),
  exec: (
    workspaceId: string,
    payload: { command: string; cwd?: string; timeout?: number },
  ) =>
    request<WorkspaceExecResult>(`/workspaces/${encodeURIComponent(workspaceId)}/exec`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  rawUrl: (workspaceId: string, path: string, download = false, version = '') => {
    const base = `/api/workspaces/${encodeURIComponent(workspaceId)}/raw?path=${encodeURIComponent(path)}`
    const params = [download ? 'download=1' : '', version ? `v=${encodeURIComponent(version)}` : '']
      .filter(Boolean)
      .join('&')
    return params ? `${base}&${params}` : base
  },
  /** 直接提供工作区内的 HTML/H5 页面及其相对路径子资源，可用于 iframe / 新窗口打开。 */
  siteUrl: (workspaceId: string, path: string, version = '') => {
    const encodedPath = path
      .replace(/\\/g, '/')
      .split('/')
      .filter((segment) => segment && segment !== '.')
      .map((segment) => encodeURIComponent(segment))
      .join('/')
    const base = `/api/workspaces/${encodeURIComponent(workspaceId)}/site/${encodedPath}`
    return version ? `${base}?v=${encodeURIComponent(version)}` : base
  },
  /** 前端工作区页面的预览链接，直接定位到某个文件。 */
  previewPageUrl: (workspaceId: string, path: string) => {
    const params = [`ws=${encodeURIComponent(workspaceId)}`, `file=${encodeURIComponent(path)}`, 'mode=preview']
    return `/workspace?${params.join('&')}`
  },
}

export const tasksApi = {
  list: () => request<ScheduledTask[]>('/tasks'),
  create: (payload: ScheduledTaskPayload) =>
    request<ScheduledTask>('/tasks', { method: 'POST', body: JSON.stringify(payload) }),
  update: (id: string, payload: ScheduledTaskUpdatePayload) =>
    request<ScheduledTask>(`/tasks/${encodeURIComponent(id)}`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),
  remove: (id: string) =>
    request<void>(`/tasks/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  run: (id: string) =>
    request<ScheduledTaskRunResult>(`/tasks/${encodeURIComponent(id)}/run`, {
      method: 'POST',
    }),
}

export const memoryApi = {
  graph: (kinds?: string[]) => {
    const query = kinds && kinds.length > 0 ? `?kinds=${kinds.join(',')}` : ''
    return request<MemoryGraphPayload>(`/memory/graph${query}`)
  },
  node: (id: string) => request<MemoryNodeDetail>(`/memory/nodes/${id}`),
  removeNode: (id: string) => request<void>(`/memory/nodes/${id}`, { method: 'DELETE' }),
  removeNodes: (ids: string[]) =>
    request<{ deleted: number }>('/memory/nodes/batch-delete', {
      method: 'POST',
      body: JSON.stringify({ ids }),
    }),
  settings: () => request<MemorySettings>('/memory/settings'),
  updateSettings: (payload: { enabled?: boolean; daily_time?: string }) =>
    request<MemorySettings>('/memory/settings', {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),
  jobs: () => request<MemoryJob[]>('/memory/jobs'),
  runDaily: (day?: string) =>
    request<Record<string, unknown>>(`/memory/jobs/run${day ? `?day=${day}` : ''}`, {
      method: 'POST',
    }),
  backfillEmbeddings: (force = false, limit = 500) =>
    request<Record<string, unknown>>(
      `/memory/embeddings/backfill?force=${force ? 'true' : 'false'}&limit=${limit}`,
      { method: 'POST' },
    ),
}

/** 以 SSE 方式发送消息，逐个回调解析后的事件。 */
export async function streamMessage(
  sessionId: string,
  content: string,
  onEvent: (event: StreamEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  const response = await fetch(`${BASE}/sessions/${sessionId}/messages`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ content }),
    signal,
  })

  if (!response.ok || !response.body) {
    if (response.status === 401) notifyUnauthorized()
    let detail = `请求失败（${response.status}）`
    try {
      const body = await response.json()
      if (typeof body?.detail === 'string') detail = body.detail
    } catch {
      /* 忽略非 JSON 响应 */
    }
    throw new Error(detail)
  }

  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''

  while (true) {
    const { done, value } = await reader.read()
    if (done) break

    buffer += decoder.decode(value, { stream: true })
    const chunks = buffer.split('\n\n')
    buffer = chunks.pop() ?? ''

    for (const chunk of chunks) {
      const data = chunk
        .split('\n')
        .filter((line) => line.startsWith('data:'))
        .map((line) => line.slice(5).trimStart())
        .join('\n')
      if (!data) continue

      try {
        onEvent(JSON.parse(data) as StreamEvent)
      } catch {
        /* 忽略无法解析的数据块 */
      }
    }
  }
}
