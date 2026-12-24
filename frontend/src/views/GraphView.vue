<script setup lang="ts">
import { computed, defineAsyncComponent, onBeforeUnmount, onMounted, ref, watch } from 'vue'

import type Graph3DCanvasComponent from '../components/Graph3DCanvas.vue'
import type { TimelineEvent } from '../components/GraphTimeline.vue'

const Graph3DCanvas = defineAsyncComponent(() => import('../components/Graph3DCanvas.vue'))
const GraphTimeline = defineAsyncComponent(() => import('../components/GraphTimeline.vue'))
import { useMemoryStore } from '../stores/memory'
import type { MemoryKind, MemoryPath } from '../types'

const store = useMemoryStore()

const graphCanvasRef = ref<InstanceType<typeof Graph3DCanvasComponent> | null>(null)
const showSettings = ref(false)
const sessionFilter = ref('')
const savingSettings = ref(false)
const dailyTimeDraft = ref('23:30')
const runMessage = ref('')
const embeddingMessage = ref('')
const selectedIds = ref<Set<string>>(new Set())
const batchDeleting = ref(false)
/** 类型聚焦：选中某一类型时只高亮该类型，其余节点/连线变灰；再次点击取消。 */
const focusKind = ref<MemoryKind | null>(null)
/** 默认隐藏没有任何连线的孤立节点，可按需打开显示。 */
const showIsolated = ref(false)

const kindOptions: Array<{ value: MemoryKind; label: string; color: string }> = [
  { value: 'raw', label: '原始对话', color: '#94a3b8' },
  { value: 'tool', label: '工具调用', color: '#f59e0b' },
  { value: 'fact', label: '事实资料', color: '#0ea5e9' },
  { value: 'summary', label: 'AI 总结', color: '#6366f1' },
  { value: 'task', label: '定时任务', color: '#db2777' },
]

const selected = computed(() => store.detail?.node ?? null)
const selectedSessionId = computed(
  () => selected.value?.session_id ?? store.detail?.session_id ?? null,
)
const selectedSessionMeta = computed(() => {
  const node = selected.value
  let title = node?.session_title || ''
  let channel = node?.session_channel_label || ''
  const sessionId = selectedSessionId.value
  if ((!title || !channel) && sessionId) {
    const peer = store.nodes.find(
      (item) =>
        item.session_id === sessionId && (item.session_title || item.session_channel_label),
    )
    title = title || peer?.session_title || ''
    channel = channel || peer?.session_channel_label || ''
  }
  return { title, channel }
})
const updatedAtText = computed(() => {
  const created = store.detail?.created_at
  const updated = store.detail?.updated_at
  if (!updated) return ''
  if (created) {
    const diff = new Date(updated).getTime() - new Date(created).getTime()
    if (!Number.isNaN(diff) && Math.abs(diff) < 60_000) return ''
  }
  return formatTime(updated)
})
const sessionOptions = computed(() => {
  const map = new Map<string, { count: number; title: string; channel: string }>()
  for (const node of store.nodes) {
    const id = node.session_id
    if (!id) continue
    const entry = map.get(id) ?? { count: 0, title: '', channel: '' }
    entry.count += 1
    if (!entry.title) entry.title = node.session_title || ''
    if (!entry.channel) entry.channel = node.session_channel_label || ''
    map.set(id, entry)
  }
  return [...map.entries()]
    .map(([id, info]) => ({ id, ...info }))
    .sort((a, b) => b.count - a.count)
})
/** 按会话筛选后的全部节点（尚未过滤孤立节点）。 */
const scopedNodes = computed(() => {
  if (!sessionFilter.value) return store.nodes
  return store.nodes.filter((node) => node.session_id === sessionFilter.value)
})

function edgeEnds(edge: { source_id?: string; target_id?: string; source?: string; target?: string }): [string, string] {
  return [edge.source_id ?? edge.source ?? '', edge.target_id ?? edge.target ?? '']
}

/** 会话筛选范围内、两端节点都存在的连线。 */
const scopedEdges = computed(() => {
  if (!sessionFilter.value) return store.edges
  const ids = new Set(scopedNodes.value.map((node) => node.id))
  return store.edges.filter((edge) => {
    const [source, target] = edgeEnds(edge)
    return ids.has(source) && ids.has(target)
  })
})

/** 在当前会话范围内至少有一条连线的节点 id。 */
const connectedIds = computed(() => {
  const present = new Set(scopedNodes.value.map((node) => node.id))
  const ids = new Set<string>()
  for (const edge of scopedEdges.value) {
    const [source, target] = edgeEnds(edge)
    if (!source || !target || source === target) continue
    if (!present.has(source) || !present.has(target)) continue
    ids.add(source)
    ids.add(target)
  }
  return ids
})

const isolatedCount = computed(
  () => scopedNodes.value.filter((node) => !connectedIds.value.has(node.id)).length,
)

/** 实际参与展示与时间轴回放的节点：默认剔除孤立节点。 */
const baseNodes = computed(() => {
  if (showIsolated.value) return scopedNodes.value
  return scopedNodes.value.filter((node) => connectedIds.value.has(node.id))
})

function nodeTime(node: { created_at?: string; updated_at?: string }): number {
  const value = node.created_at || node.updated_at || ''
  const time = value ? new Date(value).getTime() : NaN
  return Number.isNaN(time) ? 0 : time
}

/** 时间轴事件：按节点创建时间升序排列。 */
const timelineEvents = computed<TimelineEvent[]>(() => {
  const sorted = [...baseNodes.value].sort((a, b) => {
    return nodeTime(a) - nodeTime(b) || a.id.localeCompare(b.id)
  })
  return sorted.map((node) => ({
    id: node.id,
    title: node.title || '',
    kind: node.kind,
    color: kindColor(node.kind),
    timeText: node.created_at ? formatShortTime(node.created_at) : '',
  }))
})

function formatShortTime(value: string): string {
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return value
  const now = new Date()
  const sameYear = date.getFullYear() === now.getFullYear()
  const pad = (n: number) => String(n).padStart(2, '0')
  const clock = `${pad(date.getHours())}:${pad(date.getMinutes())}`
  if (sameYear) return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${clock}`
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${clock}`
}

// ---------- 时间轴回放 ----------

const timelineActive = ref(false)
const timelinePlaying = ref(false)
/** 时间轴游标（浮点索引），拖动时连续变化。 */
const timelineCursor = ref(0)
/** 已应用到图上的节点数量，只在游标跨过条目时变化，避免每帧重建图谱。 */
const appliedCount = ref(0)

const timelineTotal = computed(() => timelineEvents.value.length)

const visibleNodes = computed(() => {
  if (!timelineActive.value) return baseNodes.value
  const events = timelineEvents.value
  const count = Math.min(events.length, Math.max(1, appliedCount.value))
  const ids = new Set(events.slice(0, count).map((event) => event.id))
  return baseNodes.value.filter((node) => ids.has(node.id))
})
const visibleEdges = computed(() => {
  if (!sessionFilter.value && !timelineActive.value && showIsolated.value) return store.edges
  const ids = new Set(visibleNodes.value.map((node) => node.id))
  return store.edges.filter((edge) => {
    const [source, target] = edgeEnds(edge)
    return ids.has(source) && ids.has(target)
  })
})
const hasGraph = computed(() => visibleNodes.value.length > 0)
const multiSelected = computed(() => selectedIds.value.size > 0)

/** 节点较多时为“拥挤模式”：默认只显示枢纽节点的文字，其余悬停或选中时再显示。 */
const denseMode = computed(() => visibleNodes.value.length > 40)

function kindColor(kind: string): string {
  return kindOptions.find((option) => option.value === kind)?.color ?? '#94a3b8'
}

function kindLabel(kind: string): string {
  return kindOptions.find((option) => option.value === kind)?.label ?? kind
}

const relationLabels: Record<string, string> = {
  inference: '推理',
  support: '支撑',
  reference: '引用',
}

function relationLabel(relation: string): string {
  return relationLabels[relation] ?? '推理'
}

function toggleKind(kind: MemoryKind) {
  focusKind.value = focusKind.value === kind ? null : kind
}

function isKindDimmed(kind: MemoryKind): boolean {
  return focusKind.value !== null && focusKind.value !== kind
}

function formatTime(value: string | null | undefined): string {
  if (!value) return ''
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return value
  return date.toLocaleString('zh-CN', { hour12: false })
}

function pathText(path: MemoryPath): string {
  const titles = path.nodes.map((node) => node.title)
  return titles
    .map((title, index) => {
      if (index === 0) return title
      const edge = path.edges[index - 1]
      return ` --${relationLabel(edge?.relation ?? '')}（${edge?.reason || '未说明'}）--> ${title}`
    })
    .join('')
}

// ---------- 三维画布事件与批量操作 ----------

function onSelectNode(id: string | null) {
  void store.select(id)
}

function onSelectionUpdate(ids: Set<string>) {
  selectedIds.value = ids
}

function clearSelection() {
  if (selectedIds.value.size > 0) selectedIds.value = new Set()
}

async function removeSelected() {
  if (selectedIds.value.size === 0 || batchDeleting.value) return
  const ids = [...selectedIds.value]
  batchDeleting.value = true
  try {
    await store.removeMany(ids)
    selectedIds.value = new Set()
  } catch (err) {
    store.error = (err as Error).message
  } finally {
    batchDeleting.value = false
  }
}

function resetView() {
  graphCanvasRef.value?.fitView()
}

// ---------- 时间轴回放控制 ----------

let playRaf = 0
let playLastTs = 0
let applyRaf = 0

function clampCursor(value: number): number {
  const max = Math.max(0, timelineTotal.value - 1)
  return Math.min(max, Math.max(0, value))
}

function scheduleApply() {
  if (applyRaf) return
  applyRaf = requestAnimationFrame(() => {
    applyRaf = 0
    const count = Math.floor(timelineCursor.value) + 1
    const next = Math.min(timelineTotal.value, Math.max(1, count))
    if (next !== appliedCount.value) appliedCount.value = next
  })
}

function setTimelineCursor(value: number) {
  const next = clampCursor(value)
  if (next === timelineCursor.value) return
  timelineCursor.value = next
  scheduleApply()
}

function stopPlayback() {
  timelinePlaying.value = false
  if (playRaf) cancelAnimationFrame(playRaf)
  playRaf = 0
  playLastTs = 0
}

function startPlayback() {
  if (timelineTotal.value <= 1) {
    timelinePlaying.value = false
    return
  }
  // 播放到末尾时从头开始
  if (timelineCursor.value >= timelineTotal.value - 1) {
    timelineCursor.value = 0
    appliedCount.value = 1
  }
  stopPlayback()
  timelinePlaying.value = true
  playRaf = requestAnimationFrame(tickPlayback)
}

function tickPlayback(ts: number) {
  if (!timelinePlaying.value) return
  const dt = playLastTs ? Math.min(120, ts - playLastTs) : 16
  playLastTs = ts
  // 整段回放约 8～16 秒，节点较多时自动放慢
  const total = Math.max(timelineTotal.value, 2)
  const duration = Math.min(16000, Math.max(7000, total * 90))
  const step = ((total - 1) * dt) / duration
  const next = Math.min(total - 1, timelineCursor.value + step)
  timelineCursor.value = next
  scheduleApply()
  if (next >= total - 1) {
    timelinePlaying.value = false
    playRaf = 0
    playLastTs = 0
    appliedCount.value = total
    return
  }
  playRaf = requestAnimationFrame(tickPlayback)
}

function togglePlayback() {
  if (timelinePlaying.value) stopPlayback()
  else startPlayback()
}

function onScrubStart() {
  if (timelinePlaying.value) stopPlayback()
}

function enterTimeline() {
  if (!timelineTotal.value) return
  timelineActive.value = true
  timelineCursor.value = 0
  appliedCount.value = 1
  scheduleApply()
  startPlayback()
}

function exitTimeline() {
  stopPlayback()
  timelineActive.value = false
  timelineCursor.value = 0
  appliedCount.value = 0
}

function toggleTimeline() {
  if (timelineActive.value) exitTimeline()
  else enterTimeline()
}

// ---------- 设置与任务 ----------

async function saveSettings() {
  savingSettings.value = true
  try {
    await store.updateSettings({ daily_time: dailyTimeDraft.value })
    runMessage.value = '已保存'
  } catch (err) {
    runMessage.value = (err as Error).message
  } finally {
    savingSettings.value = false
  }
}

async function toggleEnabled() {
  if (!store.settings) return
  try {
    await store.updateSettings({ enabled: !store.settings.enabled })
  } catch (err) {
    runMessage.value = (err as Error).message
  }
}

async function runDailyNow() {
  runMessage.value = '整理中…'
  try {
    const result = await store.runDaily()
    const created = Number(result.created_nodes ?? 0)
    const scanned = Number(result.scanned ?? 0)
    runMessage.value = `完成：扫描 ${scanned} 个节点，新增 ${created} 条总结`
  } catch (err) {
    runMessage.value = (err as Error).message
  }
}

async function backfillVectors(force = false) {
  embeddingMessage.value = force ? '重建全部向量中…' : '补全向量中…'
  try {
    const result = await store.backfillEmbeddings(force)
    const embedded = Number(result.embedded ?? 0)
    const remaining = Number(result.remaining ?? 0)
    embeddingMessage.value =
      `完成：本次生成 ${embedded} 条向量，待处理 ${remaining} 条` +
      (result.backend ? `（${result.backend}${result.model ? ' · ' + result.model : ''}）` : '')
  } catch (err) {
    embeddingMessage.value = (err as Error).message
  }
}

watch(
  () => store.settings?.daily_time,
  (value) => {
    if (value) dailyTimeDraft.value = value
  },
)

watch(timelineEvents, (events) => {
  if (!timelineActive.value) return
  const max = Math.max(0, events.length - 1)
  if (timelineCursor.value > max) timelineCursor.value = max
  scheduleApply()
})

watch(sessionFilter, () => {
  if (!timelineActive.value) return
  timelineCursor.value = 0
  appliedCount.value = Math.min(1, timelineTotal.value)
  if (timelinePlaying.value) startPlayback()
})

onBeforeUnmount(() => {
  stopPlayback()
  if (applyRaf) cancelAnimationFrame(applyRaf)
  applyRaf = 0
})

onMounted(async () => {
  await Promise.all([store.loadGraph(), store.loadSettings(), store.loadJobs()])
})
</script>

<template>
  <div class="graph-page">
    <header class="graph-header">
      <div>
        <h1>知识图谱记忆</h1>
        <p class="muted">
          节点 {{ store.stats.nodes }} · 关系 {{ store.stats.edges }} ·
          原始 {{ store.stats.by_kind.raw ?? 0 }} / 工具 {{ store.stats.by_kind.tool ?? 0 }} /
          事实 {{ store.stats.by_kind.fact ?? 0 }} / 总结 {{ store.stats.by_kind.summary ?? 0 }} /
          定时任务 {{ store.stats.by_kind.task ?? 0 }}
          <template v-if="store.stats.embeddings">
            <br />
            向量 {{ store.stats.embeddings.embedded_nodes }} / {{ store.stats.embeddings.total_nodes }}
            <template v-if="store.stats.embeddings.pending_nodes > 0">
              （待补全 {{ store.stats.embeddings.pending_nodes }}）
            </template>
            · 模型 {{ store.stats.embeddings.model }}
            <template v-if="store.stats.embeddings.dim">
              · {{ store.stats.embeddings.dim }} 维
            </template>
            · {{ store.stats.embeddings.backend }}
          </template>
        </p>
      </div>

      <div class="graph-header-actions">
        <input v-model="store.search" class="graph-search" placeholder="搜索记忆标题或内容" />
        <button class="btn btn-sm" type="button" @click="resetView">重置视图</button>
        <button
          class="btn btn-sm"
          :class="{ 'btn-primary': timelineActive }"
          type="button"
          :disabled="!timelineTotal"
          @click="toggleTimeline"
        >
          {{ timelineActive ? '退出回放' : '时间轴回放' }}
        </button>
        <button class="btn btn-sm" type="button" @click="store.loadGraph()">刷新</button>
        <button class="btn btn-sm" type="button" @click="showSettings = !showSettings">
          记忆设置
        </button>
      </div>
    </header>

    <div v-if="store.error" class="banner error">{{ store.error }}</div>

    <section v-if="showSettings" class="card memory-settings">
      <div class="memory-settings-row">
        <label class="switch">
          <input
            type="checkbox"
            :checked="store.settings?.enabled ?? false"
            @change="toggleEnabled"
          />
          <span>启用知识图谱记忆（回答前检索、回答后写入）</span>
        </label>

        <label class="memory-time">
          每日整理时间
          <input v-model="dailyTimeDraft" type="time" step="60" />
        </label>

        <button class="btn btn-sm" type="button" :disabled="savingSettings" @click="saveSettings">
          保存时间
        </button>
        <button class="btn btn-sm btn-primary" type="button" :disabled="store.running" @click="runDailyNow">
          {{ store.running ? '整理中…' : '立即整理今天' }}
        </button>
      </div>

      <p v-if="runMessage" class="muted" style="margin: 8px 0 0">{{ runMessage }}</p>

      <div class="memory-settings-row" style="margin-top: 10px">
        <span class="muted">
          本地向量（RAG 语义检索）：
          {{ store.stats.embeddings?.enabled === false ? '已禁用' : store.stats.embeddings?.model || '未加载' }}
          <template v-if="store.stats.embeddings?.load_error">
            · 模型未就绪，当前降级 {{ store.stats.embeddings.backend }}
          </template>
        </span>
        <button
          class="btn btn-sm"
          type="button"
          :disabled="store.backfilling || !store.stats.embeddings?.enabled"
          @click="backfillVectors()"
        >
          {{ store.backfilling ? '补全中…' : '补全缺失向量' }}
        </button>
        <button
          class="btn btn-sm"
          type="button"
          :disabled="store.backfilling || !store.stats.embeddings?.enabled"
          @click="backfillVectors(true)"
        >
          重建全部向量
        </button>
      </div>
      <p v-if="embeddingMessage" class="muted" style="margin: 8px 0 0">{{ embeddingMessage }}</p>

      <div v-if="store.jobs.length" class="job-list">
        <div v-for="job in store.jobs.slice(0, 5)" :key="job.id" class="job-item">
          <span class="badge" :class="job.status">{{ job.status }}</span>
          <span class="muted">{{ formatTime(job.started_at) }}</span>
          <span class="muted">扫描 {{ job.scanned }} · 总结 +{{ job.created_nodes }} · 关系 +{{ job.created_edges }}</span>
          <span v-if="job.note" class="job-note">{{ job.note }}</span>
        </div>
      </div>
      <p v-else class="muted" style="margin: 8px 0 0">还没有整理记录，每天 {{ store.settings?.daily_time }} 自动执行。</p>
    </section>

    <div class="graph-body">
      <div class="graph-canvas-wrap">
        <div class="graph-toolbar">
          <button
            v-for="option in kindOptions"
            :key="option.value"
            class="kind-chip"
            :class="{
              active: focusKind === option.value,
              off: isKindDimmed(option.value),
            }"
            type="button"
            @click="toggleKind(option.value)"
          >
            <span class="dot" :style="{ background: option.color }" />
            {{ option.label }} {{ store.stats.by_kind[option.value] ?? 0 }}
          </button>
          <select v-model="sessionFilter" class="graph-search graph-session-select">
            <option value="">全部会话</option>
            <option v-for="option in sessionOptions" :key="option.id" :value="option.id">
              {{ option.title || `会话 ${option.id.slice(0, 8)}`
              }}{{ option.channel ? ` · ${option.channel}` : '' }}（{{ option.count }}）
            </option>
          </select>
          <label
            class="graph-isolated-toggle"
            title="孤立节点指在当前范围内没有任何连线的节点"
          >
            <input v-model="showIsolated" type="checkbox" />
            <span>显示孤立节点{{ isolatedCount ? `（${isolatedCount}）` : '' }}</span>
          </label>
          <span class="legend">
            <span class="line inference" />推理
            <span class="line support" />支撑
            <span class="line reference" />引用
            <span class="legend-hint">
              左键拖动旋转 · 滚轮缩放 · 中键拖动平移 · 右键拖动框选 · Shift 点击加选
              <template v-if="denseMode"> · 节点较多时悬停显示名称</template>
            </span>
          </span>
        </div>

        <div class="graph-stage-wrap">
          <Graph3DCanvas
            ref="graphCanvasRef"
            :nodes="visibleNodes"
            :edges="visibleEdges"
            :selected-id="store.selectedId"
            :matched-ids="store.matchedIds"
            :selected-ids="selectedIds"
            :focus-kind="focusKind"
            :preview-active="timelineActive"
            @select="onSelectNode"
            @update:selected-ids="onSelectionUpdate"
          />

          <GraphTimeline
            v-if="timelineActive"
            :events="timelineEvents"
            :cursor="timelineCursor"
            :playing="timelinePlaying"
            @update:cursor="setTimelineCursor"
            @toggle-play="togglePlayback"
            @scrub="onScrubStart"
            @exit="exitTimeline"
          />

          <div v-if="multiSelected" class="batch-bar">
            <span>已选 {{ selectedIds.size }} 个节点</span>
            <button
              class="btn btn-sm btn-danger"
              type="button"
              :disabled="batchDeleting"
              @click="removeSelected"
            >
              {{ batchDeleting ? '删除中…' : '批量删除' }}
            </button>
            <button class="btn btn-sm" type="button" @click="clearSelection">取消选择</button>
          </div>

          <div v-if="!hasGraph" class="empty-state graph-empty">
            <template v-if="scopedNodes.length">
              <h2>当前没有可显示的连线节点</h2>
              <p>
                有 {{ scopedNodes.length }} 个孤立节点被隐藏，勾选“显示孤立节点”即可查看。
              </p>
            </template>
            <template v-else>
              <h2>图谱还是空的</h2>
              <p>先在对话页聊几句，回答结束后会自动写入记忆；也可以点“立即整理今天”生成总结。</p>
            </template>
          </div>
        </div>
      </div>

      <aside class="graph-panel">
        <template v-if="selected">
          <div class="panel-head">
            <span class="badge" :style="{ borderColor: kindColor(selected.kind) }">
              {{ kindLabel(selected.kind) }}
            </span>
            <button class="btn btn-danger btn-sm" type="button" @click="store.remove(selected.id)">
              删除
            </button>
          </div>

          <h2 class="panel-title">{{ selected.title }}</h2>
          <p class="panel-content">{{ selected.content || '（无正文）' }}</p>

          <dl class="source-meta">
            <dt>权重</dt>
            <dd>{{ selected.weight.toFixed(2) }}</dd>
            <dt>隐私</dt>
            <dd>{{ selected.privacy }}</dd>
            <dt>启用</dt>
            <dd>
              <template v-if="selected.enabled === false">已停用（不参与检索）</template>
              <template v-else>已启用</template>
            </dd>
            <template v-if="selected.topic_key">
              <dt>主题键</dt>
              <dd>{{ selected.topic_key }}</dd>
            </template>
            <template v-if="selected.write_path">
              <dt>写入路径</dt>
              <dd>{{ selected.write_path === 'explicit' ? '模型主动写入（explicit）' : selected.write_path === 'system' ? '系统节点（system）' : '自动抽取（extract）' }}</dd>
            </template>
            <template v-if="selected.superseded_by">
              <dt>已被取代</dt>
              <dd>→ {{ selected.superseded_by }}</dd>
            </template>
            <template v-if="selected.supersedes">
              <dt>取代了</dt>
              <dd>{{ selected.supersedes }}</dd>
            </template>
            <dt>设备</dt>
            <dd>{{ selected.device }}</dd>
            <dt>记录时间</dt>
            <dd>{{ formatTime(store.detail?.created_at) }}</dd>
            <template v-if="updatedAtText">
              <dt>更新时间</dt>
              <dd>{{ updatedAtText }}</dd>
            </template>
            <dt>会话</dt>
            <dd :title="selectedSessionId ?? ''">
              {{ selectedSessionMeta.title || selectedSessionId || '—' }}
            </dd>
            <template v-if="selectedSessionMeta.channel">
              <dt>来源端</dt>
              <dd>{{ selectedSessionMeta.channel }}</dd>
            </template>
            <dt>向量</dt>
            <dd>
              <template v-if="selected?.has_embedding">
                已生成 · {{ selected.embedding_dim }} 维 · {{ selected.embedding_model }}
              </template>
              <template v-else>未生成</template>
            </dd>
            <dt v-if="selected?.message_id">消息</dt>
            <dd v-if="selected?.message_id">{{ selected.message_id }}</dd>
          </dl>

          <h3 class="panel-subtitle">关联关系</h3>
          <div v-if="store.detail?.relations.length" class="relation-list">
            <button
              v-for="relation in store.detail.relations"
              :key="relation.edge_id"
              class="relation-item"
              type="button"
              @click="store.select(relation.node.id)"
            >
              <span class="relation-tag" :class="relation.relation">
                {{ relationLabel(relation.relation) }}{{ relation.direction === 'in' ? '（入）' : '（出）' }}
              </span>
              <span class="relation-node">{{ relation.node.title }}</span>
              <span class="relation-reason">{{ relation.reason || '未说明原因' }}</span>
            </button>
          </div>
          <p v-else class="muted">暂无关联关系</p>

          <h3 class="panel-subtitle">可追溯路径</h3>
          <ul class="path-list">
            <li v-for="(path, index) in store.detail?.paths ?? []" :key="index">
              {{ pathText(path) }}
            </li>
          </ul>
        </template>

        <div v-else class="empty-state" style="padding: 40px 16px">
          <h2 style="font-size: 15px">点击节点查看详情</h2>
          <p>每个节点都带时间、会话、设备、隐私与权重元数据，可按会话筛选查看。</p>
        </div>
      </aside>
    </div>
  </div>
</template>
