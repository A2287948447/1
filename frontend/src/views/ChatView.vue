<script setup lang="ts">
import { computed, nextTick, onMounted, ref, watch } from 'vue'
import { RouterLink } from 'vue-router'

import { workspaceApi } from '../api/client'
import MarkdownContent from '../components/MarkdownContent.vue'
import { useApiSourcesStore } from '../stores/apiSources'
import { useChatStore } from '../stores/chat'
import type { MemoryNode, MemoryPath, UiToolCall } from '../types'

const chat = useChatStore()
const apiSources = useApiSourcesStore()

const draft = ref('')
const bodyRef = ref<HTMLDivElement | null>(null)

const hasSource = computed(() => Boolean(apiSources.activeSource))
const canSend = computed(() => draft.value.trim().length > 0 && !chat.streaming && hasSource.value)

function formatTime(value: string): string {
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return ''
  const now = new Date()
  const sameDay = date.toDateString() === now.toDateString()
  return sameDay
    ? date.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' })
    : date.toLocaleDateString('zh-CN', { month: '2-digit', day: '2-digit' })
}

const channelLabels: Record<string, string> = {
  qq_c2c: 'QQ',
  qq_group: 'QQ群',
  cli: 'CLI',
  api: 'API',
}

function sessionChannel(session: { channel?: string | null; external_key?: string | null }): string {
  const channel = (session.channel ?? '').trim()
  if (channel) return channel
  const key = session.external_key ?? ''
  if (key.startsWith('qq:c2c:')) return 'qq_c2c'
  if (key.startsWith('qq:group:')) return 'qq_group'
  return 'web'
}

function channelBadge(session: { channel?: string | null; external_key?: string | null }): string {
  const channel = sessionChannel(session)
  return channelLabels[channel] ?? ''
}

function channelTitle(session: { channel?: string | null; external_key?: string | null }): string {
  const channel = sessionChannel(session)
  if (channel === 'qq_c2c') return '来自 QQ 机器人单聊'
  if (channel === 'qq_group') return '来自 QQ 机器人群聊'
  if (channel === 'cli') return '来自本地 CLI'
  if (channel === 'api') return '来自外部 API'
  return '来自网页端'
}

const toolNames: Record<string, string> = {
  web_search: '联网搜索',
  list_files: '浏览目录',
  read_file: '读取文件',
  write_file: '写入文件',
  run_command: '执行命令',
  get_file_links: '生成文件链接',
}

function toolLabel(call: UiToolCall): string {
  const name = toolNames[call.tool] ?? call.tool
  if (call.status === 'running') return `正在${name}`
  if (call.status === 'error') return `${name}失败`
  if (call.tool === 'web_search') return '已联网搜索'
  return `${name}完成`
}

function normalizeRelativePath(path: string): string {
  const parts: string[] = []
  for (const segment of path.replace(/\\/g, '/').split('/')) {
    if (!segment || segment === '.') continue
    if (segment === '..') {
      parts.pop()
      continue
    }
    parts.push(segment)
  }
  return parts.join('/')
}

function resolveChatImageUrl(rawUrl: string): string {
  const url = rawUrl.trim()
  if (!url) return ''
  if (/^(?:[a-z][a-z0-9+.-]*:|\/\/)/i.test(url)) return url
  if (url.startsWith('/')) return url
  const sessionId = chat.currentId
  if (!sessionId) return url

  const withoutSuffix = url.split(/[?#]/)[0]
  let decoded = withoutSuffix
  try {
    decoded = decodeURIComponent(withoutSuffix)
  } catch {
    decoded = withoutSuffix
  }
  const path = normalizeRelativePath(decoded)
  if (!path) return url
  return workspaceApi.rawUrl(sessionId, path)
}

function resolveChatLinkUrl(rawUrl: string): string {
  const url = rawUrl.trim()
  if (!url) return ''
  if (/^(?:[a-z][a-z0-9+.-]*:|\/\/|#)/i.test(url)) return url
  if (url.startsWith('/')) return url
  const sessionId = chat.currentId
  if (!sessionId) return url
  const withoutSuffix = url.split(/[?#]/)[0]
  let decoded = withoutSuffix
  try {
    decoded = decodeURIComponent(withoutSuffix)
  } catch {
    decoded = withoutSuffix
  }
  const path = normalizeRelativePath(decoded)
  if (!path) return url
  return workspaceApi.previewPageUrl(sessionId, path)
}

function nodeSource(node: MemoryNode): string {
  const parts = [
    node.session_title ? `「${node.session_title}」` : '',
    node.session_channel_label || '',
  ].filter(Boolean)
  return parts.length ? `〔${parts.join(' · ')}〕` : ''
}

function pathText(path: MemoryPath): string {
  const last = path.nodes.length - 1
  return path.nodes
    .map((node, index) => {
      const suffix = index === last ? nodeSource(node) : ''
      if (index === 0) return `${node.title}${suffix}`
      const edge = path.edges[index - 1]
      const relation =
        edge?.relation === 'support'
          ? '支撑'
          : edge?.relation === 'reference'
            ? '引用'
            : '推理'
      return ` --${relation}（${edge?.reason || '未说明'}）--> ${node.title}${suffix}`
    })
    .join('')
}

async function scrollToBottom() {
  await nextTick()
  const body = bodyRef.value
  if (body) body.scrollTop = body.scrollHeight
}

async function handleSend() {
  if (!canSend.value) return
  const content = draft.value.trim()
  draft.value = ''
  await chat.send(content)
  await scrollToBottom()
}

function handleKeydown(event: KeyboardEvent) {
  if (event.key === 'Enter' && !event.shiftKey) {
    event.preventDefault()
    void handleSend()
  }
}

async function handleCreate() {
  await chat.createSession()
  draft.value = ''
}

async function handleSelect(id: string) {
  if (id === chat.currentId) return
  await chat.selectSession(id)
  await scrollToBottom()
}

async function handleRemove(id: string) {
  if (!window.confirm('删除这个会话？此操作不可撤销。')) return
  await chat.removeSession(id)
}

watch(
  () => chat.messages.length,
  () => void scrollToBottom(),
)

watch(
  () => chat.messages.at(-1)?.content,
  () => void scrollToBottom(),
)

onMounted(async () => {
  await chat.loadSessions()
  if (!chat.currentId && chat.sessions.length > 0) {
    await chat.selectSession(chat.sessions[0].id)
  }
  await scrollToBottom()
})
</script>

<template>
  <div class="chat-layout">
    <aside class="chat-sidebar">
      <div class="sidebar-top">
        <span class="sidebar-title">会话</span>
        <button class="btn btn-sm" type="button" @click="handleCreate">+ 新建</button>
      </div>

      <div class="session-list">
        <button
          v-for="session in chat.sessions"
          :key="session.id"
          type="button"
          class="session-item"
          :class="{ active: session.id === chat.currentId }"
          @click="handleSelect(session.id)"
        >
          <span class="session-item-title" :title="session.summary || session.title">
            {{ session.title }}
          </span>
          <span
            v-if="channelBadge(session)"
            class="session-source-badge"
            :title="channelTitle(session)"
          >
            {{ channelBadge(session) }}
          </span>
          <span class="session-item-time">{{ formatTime(session.updated_at) }}</span>
          <span
            class="icon-btn"
            role="button"
            title="删除会话"
            @click.stop="handleRemove(session.id)"
          >
            ✕
          </span>
        </button>

        <p v-if="chat.sessions.length === 0" class="muted" style="padding: 8px 4px">
          还没有会话，点击「新建」开始。
        </p>
      </div>
    </aside>

    <section class="chat-panel">
      <div v-if="!chat.currentId" class="empty-state">
        <h2>开始一个新的对话</h2>
        <p>先创建会话，然后在下方输入内容即可。所有调用都通过你配置的 API 源完成。</p>
        <button class="btn btn-primary" type="button" @click="handleCreate">新建会话</button>
      </div>

      <template v-else>
        <div class="chat-header">
          <div class="chat-title-wrap">
            <h1 class="chat-title">{{ chat.currentSession?.title ?? '会话' }}</h1>
            <p
              v-if="chat.currentSession?.summary"
              class="chat-summary"
              :title="chat.currentSession?.summary ?? ''"
            >
              {{ chat.currentSession?.summary }}
            </p>
          </div>
          <div class="chat-meta">
            <span v-if="apiSources.activeSource" class="chip">
              {{ apiSources.activeSource.name }} · {{ apiSources.activeSource.default_model }}
            </span>
            <span v-else class="chip">未配置 API 源</span>
            <RouterLink
              class="btn btn-sm"
              :to="{ path: '/workspace', query: { ws: chat.currentId ?? 'common' } }"
            >
              工作区
            </RouterLink>
          </div>
        </div>

        <div ref="bodyRef" class="chat-body">
          <div class="chat-alerts">
            <div v-if="!hasSource" class="banner">
              还没有可用的 API 源，请先到
              <RouterLink to="/settings">「API 源」</RouterLink>
              页面添加并启用一个。
            </div>
            <div v-if="chat.error" class="banner error">{{ chat.error }}</div>
          </div>

          <div v-if="chat.messages.length === 0 && !chat.loadingDetail" class="empty-state">
            <h2>有什么可以帮你？</h2>
            <p>输入问题后按 Enter 发送，Shift + Enter 换行。</p>
          </div>

          <div class="message-list">
            <div
              v-for="message in chat.messages"
              :key="message.id"
              class="message"
              :class="message.role"
            >
              <span class="avatar">{{ message.role === 'user' ? '你' : 'AI' }}</span>
              <div class="message-column">
                <div
                  v-if="message.content"
                  class="bubble"
                  :class="{ 'bubble-markdown': message.role === 'assistant' }"
                >
                  <MarkdownContent
                    v-if="message.role === 'assistant'"
                    :source="message.content"
                    :resolve-image-url="resolveChatImageUrl"
                    :resolve-link-url="resolveChatLinkUrl"
                  />
                  <template v-else>{{ message.content }}</template>
                </div>
                <div v-else class="bubble pending">
                  <span class="typing-dots" />
                </div>

                <div v-if="message.tools?.length" class="tool-chips">
                  <span
                    v-for="(call, index) in message.tools"
                    :key="index"
                    class="tool-chip"
                    :class="call.status"
                  >
                    <span v-if="call.status === 'running'" class="tool-spinner" />
                    <span class="tool-label">
                      {{ toolLabel(call) }}<span v-if="call.query">：{{ call.query }}</span>
                    </span>
                  </span>
                </div>

                <details
                  v-if="message.role === 'assistant' && message.memory?.used"
                  class="memory-trace"
                >
                  <summary>
                    参考了 {{ message.memory.nodes.length }} 条记忆
                    <span v-if="message.memory.queries.length" class="memory-query">
                      （{{ message.memory.queries.join(' / ') }}）
                    </span>
                  </summary>
                  <ul>
                    <li v-for="(path, index) in message.memory.paths" :key="index">
                      {{ pathText(path) }}
                    </li>
                  </ul>
                </details>

                <span
                  v-if="
                    message.memoryWritten &&
                    (message.memoryWritten.nodes > 0 || message.memoryWritten.edges > 0)
                  "
                  class="memory-written"
                >
                  已更新记忆：节点 +{{ message.memoryWritten.nodes }} · 关系
                  +{{ message.memoryWritten.edges }}
                </span>
              </div>
            </div>
          </div>
        </div>

        <div class="composer">
          <div class="composer-inner">
            <textarea
              v-model="draft"
              rows="1"
              placeholder="输入消息，Enter 发送，Shift + Enter 换行"
              @keydown="handleKeydown"
            />
            <button
              v-if="chat.streaming"
              class="btn"
              type="button"
              @click="chat.abort()"
            >
              停止
            </button>
            <button v-else class="btn btn-primary" type="button" :disabled="!canSend" @click="handleSend">
              发送
            </button>
          </div>
        </div>
      </template>
    </section>
  </div>
</template>
