<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'

export interface TimelineEvent {
  id: string
  title: string
  kind: string
  color: string
  timeText: string
}

const props = defineProps<{
  events: TimelineEvent[]
  cursor: number
  playing: boolean
}>()

const emit = defineEmits<{
  (e: 'update:cursor', value: number): void
  (e: 'toggle-play'): void
  (e: 'exit'): void
}>()

/** 相邻时间轴条目的垂直间距（px）。 */
const GAP = 46
/** 距离中心多少个条目后完全淡出。 */
const FADE_RANGE = 5

const trackRef = ref<HTMLDivElement | null>(null)
const trackHeight = ref(320)

const total = computed(() => props.events.length)
const currentIndex = computed(() => Math.round(props.cursor))

const visibleItems = computed(() => {
  const half = trackHeight.value / 2
  const limit = Math.ceil(half / GAP) + 2
  const center = Math.round(props.cursor)
  const start = Math.max(0, center - limit)
  const end = Math.min(total.value - 1, center + limit)
  const items: Array<{
    index: number
    event: TimelineEvent
    offset: number
    scale: number
    opacity: number
    active: boolean
  }> = []
  for (let i = start; i <= end; i += 1) {
    const event = props.events[i]
    if (!event) continue
    const delta = i - props.cursor
    const dist = Math.abs(delta)
    const offset = delta * GAP
    // 索引距离与像素距离取较大者，保证两端既淡出也缩小
    const pixelRatio = half > 0 ? Math.abs(offset) / half : 0
    const t = Math.min(1, Math.max(dist / FADE_RANGE, pixelRatio * 0.9))
    items.push({
      index: i,
      event,
      offset,
      scale: 1 - 0.5 * t,
      opacity: Math.max(0, 1 - 1.02 * t),
      active: i === currentIndex.value,
    })
  }
  return items
})

// ---------- 上下拖拽 ----------

let dragPointerId: number | null = null
let dragStartY = 0
let dragStartCursor = 0
let dragMoved = 0
let clickIndex: number | null = null

function clampCursor(value: number): number {
  const max = Math.max(0, total.value - 1)
  return Math.min(max, Math.max(0, value))
}

function emitCursor(value: number) {
  emit('update:cursor', clampCursor(value))
}

function onPointerDown(event: PointerEvent) {
  if (event.button !== 0 && event.pointerType === 'mouse') return
  if (!trackRef.value) return
  dragPointerId = event.pointerId
  dragStartY = event.clientY
  dragStartCursor = props.cursor
  dragMoved = 0
  const target = event.target as HTMLElement | null
  const itemEl = target?.closest<HTMLElement>('[data-timeline-index]')
  clickIndex = itemEl ? Number(itemEl.dataset.timelineIndex) : null
  emit('scrub')
  try {
    trackRef.value.setPointerCapture(event.pointerId)
  } catch {
    // ignore
  }
  event.preventDefault()
  event.stopPropagation()
}

function onPointerMove(event: PointerEvent) {
  if (dragPointerId !== event.pointerId) return
  const dy = event.clientY - dragStartY
  dragMoved = Math.max(dragMoved, Math.abs(dy))
  // 向下拖拽内容时，时间轴回到更早的节点（内容跟随手指）
  emitCursor(dragStartCursor - dy / GAP)
  event.stopPropagation()
}

function endDrag(event: PointerEvent) {
  if (dragPointerId !== event.pointerId) return
  dragPointerId = null
  try {
    trackRef.value?.releasePointerCapture(event.pointerId)
  } catch {
    // ignore
  }
  if (dragMoved < 4 && clickIndex !== null && Number.isFinite(clickIndex)) {
    emitCursor(clickIndex)
  }
  clickIndex = null
  event.stopPropagation()
}

function onWheel(event: WheelEvent) {
  event.preventDefault()
  event.stopPropagation()
  emit('scrub')
  emitCursor(props.cursor + event.deltaY / GAP)
}

// ---------- 尺寸 ----------

let resizeObserver: ResizeObserver | null = null

onMounted(() => {
  if (!trackRef.value) return
  resizeObserver = new ResizeObserver(() => {
    trackHeight.value = Math.max(trackRef.value?.clientHeight ?? 0, 1)
  })
  resizeObserver.observe(trackRef.value)
  trackHeight.value = Math.max(trackRef.value.clientHeight, 1)
})

onBeforeUnmount(() => {
  resizeObserver?.disconnect()
})
</script>

<template>
  <aside class="graph-timeline" @pointerdown.stop @wheel.stop @contextmenu.prevent>
    <div class="timeline-head">
      <button
        class="timeline-play"
        type="button"
        :title="playing ? '暂停回放' : '开始回放'"
        @click="emit('toggle-play')"
      >
        <svg v-if="playing" viewBox="0 0 16 16" aria-hidden="true">
          <rect x="4" y="3" width="3" height="10" rx="0.8" />
          <rect x="9" y="3" width="3" height="10" rx="0.8" />
        </svg>
        <svg v-else viewBox="0 0 16 16" aria-hidden="true">
          <path d="M5 3.2v9.6a.6.6 0 0 0 .92.5l7.4-4.8a.6.6 0 0 0 0-1L5.92 2.7A.6.6 0 0 0 5 3.2Z" />
        </svg>
      </button>
      <div class="timeline-meta">
        <span class="timeline-count">{{ currentIndex + 1 }} / {{ total }}</span>
        <span class="timeline-time">{{ events[currentIndex]?.timeText || '—' }}</span>
      </div>
      <button class="timeline-exit" type="button" title="退出回放" @click="emit('exit')">退出</button>
    </div>

    <div
      ref="trackRef"
      class="timeline-track"
      @pointerdown="onPointerDown"
      @pointermove="onPointerMove"
      @pointerup="endDrag"
      @pointercancel="endDrag"
      @wheel="onWheel"
    >
      <div class="timeline-spine" />
      <div class="timeline-cursor" />

      <div
        v-for="item in visibleItems"
        :key="item.event.id"
        class="timeline-item"
        :class="[{ active: item.active }, `kind-${item.event.kind}`]"
        :data-timeline-index="item.index"
        :style="{
          transform: `translateY(calc(-50% + ${item.offset}px)) scale(${item.scale.toFixed(3)})`,
          opacity: item.opacity.toFixed(3),
        }"
      >
        <span class="timeline-dot" :style="{ background: item.event.color }" />
        <span class="timeline-text">
          <span class="timeline-title">{{ item.event.title || '（无标题）' }}</span>
          <span class="timeline-sub">{{ item.event.timeText }}</span>
        </span>
      </div>
    </div>

    <p class="timeline-hint">上下拖动或滚轮调整时间</p>
  </aside>
</template>
