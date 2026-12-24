import { computed, ref } from 'vue'
import { defineStore } from 'pinia'

import { sessionsApi, streamMessage } from '../api/client'
import type { ChatMessage, ChatSession, MemoryTrace, UiMessage } from '../types'

let localId = 0

function toSession(detail: ChatSession): ChatSession {
  return {
    id: detail.id,
    title: detail.title,
    api_source_id: detail.api_source_id,
    model: detail.model,
    system_prompt: detail.system_prompt,
    external_key: detail.external_key ?? null,
    channel: detail.channel ?? null,
    summary: detail.summary ?? '',
    created_at: detail.created_at,
    updated_at: detail.updated_at,
  }
}

function parseMemoryTrace(message: ChatMessage): MemoryTrace | undefined {
  if (!message.memory_path) return undefined
  try {
    const trace = JSON.parse(message.memory_path) as MemoryTrace
    return trace?.used ? trace : undefined
  } catch {
    return undefined
  }
}

function toUiMessage(message: ChatMessage): UiMessage {
  return { ...message, memory: parseMemoryTrace(message) }
}

export const useChatStore = defineStore('chat', () => {
  const sessions = ref<ChatSession[]>([])
  const currentId = ref<string | null>(null)
  const messages = ref<UiMessage[]>([])
  const streaming = ref(false)
  const loadingDetail = ref(false)
  const error = ref('')

  let controller: AbortController | null = null

  const currentSession = computed(
    () => sessions.value.find((session) => session.id === currentId.value) ?? null,
  )

  async function loadSessions() {
    try {
      sessions.value = await sessionsApi.list()
    } catch (err) {
      error.value = (err as Error).message
    }
  }

  async function createSession() {
    const session = await sessionsApi.create({})
    sessions.value = [session, ...sessions.value]
    currentId.value = session.id
    messages.value = []
    error.value = ''
    return session
  }

  async function selectSession(id: string) {
    abort()
    currentId.value = id
    messages.value = []
    error.value = ''
    loadingDetail.value = true
    try {
      const detail = await sessionsApi.detail(id)
      if (currentId.value !== id) return
      messages.value = detail.messages.map(toUiMessage)
      const index = sessions.value.findIndex((session) => session.id === id)
      if (index >= 0) sessions.value[index] = toSession(detail)
    } catch (err) {
      error.value = (err as Error).message
    } finally {
      loadingDetail.value = false
    }
  }

  async function removeSession(id: string) {
    await sessionsApi.remove(id)
    sessions.value = sessions.value.filter((session) => session.id !== id)
    if (currentId.value === id) {
      currentId.value = null
      messages.value = []
      if (sessions.value.length > 0) await selectSession(sessions.value[0].id)
    }
  }

  async function send(content: string) {
    const sessionId = currentId.value
    if (!sessionId || streaming.value || !content.trim()) return

    error.value = ''
    messages.value.push({
      id: -++localId,
      role: 'user',
      content,
      created_at: new Date().toISOString(),
    })
    const assistantIndex =
      messages.value.push({
        id: -++localId,
        role: 'assistant',
        content: '',
        created_at: new Date().toISOString(),
      }) - 1

    streaming.value = true
    controller = new AbortController()

    try {
      await streamMessage(
        sessionId,
        content,
        (event) => {
          const bubble = messages.value[assistantIndex]
          if (!bubble) return
          if (event.type === 'delta') {
            bubble.content += event.text ?? ''
          } else if (event.type === 'done') {
            bubble.content = event.content ?? bubble.content
            if (event.memory?.used) bubble.memory = event.memory
          } else if (event.type === 'memory') {
            bubble.memory = {
              used: true,
              queries: event.queries ?? [],
              nodes: event.nodes ?? [],
              paths: event.paths ?? [],
            }
          } else if (event.type === 'memory_written') {
            bubble.memoryWritten = {
              nodes: event.created_nodes ?? 0,
              edges: event.created_edges ?? 0,
            }
          } else if (event.type === 'session_updated') {
            const index = sessions.value.findIndex((item) => item.id === sessionId)
            if (index >= 0) {
              sessions.value[index] = {
                ...sessions.value[index],
                title: event.title ?? sessions.value[index].title,
                summary: event.summary ?? sessions.value[index].summary,
                channel: event.channel ?? sessions.value[index].channel,
              }
            }
          } else if (event.type === 'tool_start') {
            bubble.tools = [
              ...(bubble.tools ?? []),
              {
                tool: event.tool ?? 'tool',
                query:
                  event.args?.query ??
                  event.args?.command ??
                  event.args?.path ??
                  '',
                status: 'running',
              },
            ]
          } else if (event.type === 'tool_end') {
            const calls = bubble.tools ?? []
            const index = calls.findIndex((call) => call.status === 'running')
            if (index >= 0) {
              calls[index] = {
                ...calls[index],
                status: event.ok === false ? 'error' : 'done',
                preview: event.preview ?? '',
              }
            }
          } else if (event.type === 'error') {
            error.value = event.message ?? '调用失败'
          }
        },
        controller.signal,
      )
    } catch (err) {
      const abortError = err as Error
      if (abortError.name !== 'AbortError') error.value = abortError.message
    } finally {
      streaming.value = false
      controller = null
      if (!messages.value[assistantIndex]?.content.trim()) {
        messages.value.splice(assistantIndex, 1)
      }
      await loadSessions()
    }
  }

  function abort() {
    if (controller) {
      controller.abort()
      controller = null
    }
    streaming.value = false
  }

  return {
    sessions,
    currentId,
    currentSession,
    messages,
    streaming,
    loadingDetail,
    error,
    loadSessions,
    createSession,
    selectSession,
    removeSession,
    send,
    abort,
  }
})
