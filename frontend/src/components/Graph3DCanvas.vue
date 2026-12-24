<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import ForceGraph3D from '3d-force-graph'
import type { ForceGraph3DInstance, LinkObject, NodeObject } from '3d-force-graph'
import { CSS2DObject, CSS2DRenderer } from 'three/examples/jsm/renderers/CSS2DRenderer.js'
import { MOUSE } from 'three'
import { forceCollide } from 'd3-force-3d'

import type { MemoryEdge, MemoryKind, MemoryNode } from '../types'

const props = defineProps<{
  nodes: MemoryNode[]
  edges: MemoryEdge[]
  selectedId: string | null
  matchedIds: Set<string>
  selectedIds: Set<string>
  focusKind?: MemoryKind | null
  /** 时间轴回放模式：复用已缓存的三维坐标，不再重跑物理布局。 */
  previewActive?: boolean
}>()

const emit = defineEmits<{
  (e: 'select', id: string | null): void
  (e: 'update:selectedIds', value: Set<string>): void
}>()

type GraphNode = MemoryNode &
  NodeObject & {
    degree?: number
  }

type GraphLink = LinkObject<GraphNode> & {
  id: string
  source: string | GraphNode
  target: string | GraphNode
  relation: string
  reason: string
  weight: number
}

const wrapRef = ref<HTMLDivElement | null>(null)
const hostRef = ref<HTMLDivElement | null>(null)
const marquee = ref<{ x: number; y: number; w: number; h: number } | null>(null)
const hoveredId = ref<string | null>(null)

const KIND_COLORS: Record<string, { light: string; dark: string }> = {
  raw: { light: '#94a3b8', dark: '#94a3b8' },
  tool: { light: '#d97706', dark: '#fbbf24' },
  fact: { light: '#0284c7', dark: '#38bdf8' },
  summary: { light: '#4f46e5', dark: '#8b8dfb' },
  task: { light: '#db2777', dark: '#f472b6' },
}
const FALLBACK_KIND_COLOR = { light: '#94a3b8', dark: '#94a3b8' }

const FIT_PADDING = 48
const LABEL_DENSE_THRESHOLD = 40

/** 各关系连线的静止长度（世界坐标）。 */
const LINK_DISTANCE: Record<string, number> = {
  inference: 48,
  support: 60,
  reference: 74,
}

function isDarkTheme(): boolean {
  return (document.documentElement.getAttribute('data-theme') ?? '').includes('dark')
}

function kindColor(kind: string): string {
  const entry = KIND_COLORS[kind] ?? FALLBACK_KIND_COLOR
  return isDarkTheme() ? entry.dark : entry.light
}

function cssVar(name: string, fallback: string): string {
  const value = getComputedStyle(document.documentElement).getPropertyValue(name).trim()
  return value || fallback
}

function edgeEnds(edge: MemoryEdge): [string, string] {
  return [edge.source_id ?? (typeof edge.source === 'string' ? edge.source : ''), edge.target_id ?? (typeof edge.target === 'string' ? edge.target : '')]
}

const degreeById = computed(() => {
  const ids = new Set(props.nodes.map((node) => node.id))
  const map = new Map<string, number>()
  for (const edge of props.edges) {
    const [source, target] = edgeEnds(edge)
    if (!source || !target || !ids.has(source) || !ids.has(target)) continue
    map.set(source, (map.get(source) ?? 0) + 1)
    map.set(target, (map.get(target) ?? 0) + 1)
  }
  return map
})

/** 当前被选中的节点（单个点击选中 + Shift 多选）。 */
const focusSelectionIds = computed(() => {
  const ids = new Set<string>()
  if (props.selectedId) ids.add(props.selectedId)
  for (const id of props.selectedIds) ids.add(id)
  return ids
})

/**
 * 选中节点后需要保持高亮的节点集合：选中的节点 + 与它直接相连的节点。
 * 没有选中任何节点时为 null，表示全部正常显示。
 */
const relatedIds = computed<Set<string> | null>(() => {
  const focusIds = focusSelectionIds.value
  if (focusIds.size === 0) return null
  const ids = new Set<string>(focusIds)
  for (const edge of props.edges) {
    const [source, target] = edgeEnds(edge)
    if (!source || !target) continue
    if (focusIds.has(source)) ids.add(target)
    if (focusIds.has(target)) ids.add(source)
  }
  return ids
})

const denseMode = computed(() => props.nodes.length > LABEL_DENSE_THRESHOLD)
const hubIds = computed(() => {
  if (!denseMode.value) return new Set<string>()
  return new Set(
    [...props.nodes]
      .filter((node) => node.kind !== 'tool')
      .sort((a, b) => {
        const da = degreeById.value.get(a.id) ?? 0
        const db = degreeById.value.get(b.id) ?? 0
        return db - da || b.weight - a.weight
      })
      .slice(0, 10)
      .map((node) => node.id),
  )
})

// ---------- 节点 DOM（CSS2DObject） ----------

/** 节点内容元素（圆点 + 标签）。 */
const nodeEls = new Map<string, HTMLDivElement>()
/** CSS2DObject 实际绑定的包装层，清理时先清空它，避免渲染循环把旧内容追加回来。 */
const nodeWraps = new Map<string, HTMLDivElement>()
/** 已经失效、等待场景真正移除后回收的包装层。 */
const staleWraps = new Set<HTMLDivElement>()
let staleTimer = 0
let currentNodes: GraphNode[] = []

/** 节点三维坐标缓存：回放时按时间逐渐显示节点，但保持最终布局位置不乱跳。 */
const posCache = new Map<string, { x: number; y: number; z: number }>()

function rememberPositions() {
  for (const node of currentNodes) {
    if (typeof node.x === 'number' && typeof node.y === 'number' && typeof node.z === 'number') {
      posCache.set(node.id, { x: node.x, y: node.y, z: node.z })
    }
  }
}

/** 为还没缓存坐标的节点生成一个确定性的球面初始位置。 */
function seedPosition(id: string): { x: number; y: number; z: number } {
  let hash = 2166136261
  for (let i = 0; i < id.length; i += 1) {
    hash ^= id.charCodeAt(i)
    hash = Math.imul(hash, 16777619)
  }
  const a = ((hash >>> 0) % 3600) / 3600
  const b = (((hash >>> 8) & 0xffff) % 3600) / 3600
  const theta = a * Math.PI * 2
  const phi = Math.acos(2 * b - 1)
  const radius = 70 + (((hash >>> 16) & 0xff) / 255) * 70
  return {
    x: radius * Math.sin(phi) * Math.cos(theta),
    y: radius * Math.cos(phi),
    z: radius * Math.sin(phi) * Math.sin(theta),
  }
}

function dotSize(node: GraphNode): number {
  const base =
    node.kind === 'tool' ? 6 : node.kind === 'raw' ? 8 : node.kind === 'fact' ? 9 : node.kind === 'task' ? 11 : 10
  const weight = Number.isFinite(node.weight) ? node.weight : 0
  return base + Math.min(4, Math.max(0, weight) * 3)
}

function hitRadius(node: GraphNode): number {
  return (node.kind === 'tool' ? 8 : 11) + Math.min(3, Math.max(0, node.weight) * 1.5)
}

function ensureNodeElement(node: GraphNode): HTMLDivElement {
  const existing = nodeEls.get(node.id)
  if (existing) {
    existing.style.setProperty('--dot-size', `${dotSize(node).toFixed(1)}px`)
    const label = existing.querySelector<HTMLSpanElement>('.graph3d-label')
    if (label) {
      const text = node.title || ''
      if (label.textContent !== text) label.textContent = text
    }
    applyNodeVisual(node)
    return existing
  }
  const el = document.createElement('div')
  el.className = 'graph3d-node'
  el.dataset.nodeId = node.id
  el.style.setProperty('--dot-size', `${dotSize(node).toFixed(1)}px`)
  el.style.setProperty('--node-color', kindColor(node.kind))

  const dot = document.createElement('span')
  dot.className = 'graph3d-dot'
  const label = document.createElement('span')
  label.className = 'graph3d-label'
  label.textContent = node.title || ''
  el.appendChild(dot)
  el.appendChild(label)

  nodeEls.set(node.id, el)
  applyNodeVisual(node)
  return el
}

/**
 * 取得节点用于 CSS2DObject 的包装层。
 *
 * 不把节点元素直接交给 CSS2DObject：three-forcegraph 的 graphData 更新是异步
 * （kapsule debounce）执行的，而且节点对象按引用匹配，每次 graphData 都会重建全部
 * 节点对象。若直接绑定节点元素，清理后到场景真正移除旧对象之间的一帧里，
 * CSS2DRenderer 会把已经移出容器的旧元素重新追加回标签层，导致旧节点残留。
 * 绑定由我们控制、可清空和回收的包装层即可彻底避免。
 */
function ensureNodeWrap(node: GraphNode): HTMLDivElement {
  const el = ensureNodeElement(node)
  const existing = nodeWraps.get(node.id)
  if (existing) {
    if (existing.firstChild !== el) {
      existing.replaceChildren(el)
    }
    return existing
  }
  const wrap = document.createElement('div')
  wrap.className = 'graph3d-node-wrap'
  wrap.appendChild(el)
  nodeWraps.set(node.id, wrap)
  return wrap
}

function flushStaleWraps() {
  staleTimer = 0
  for (const wrap of staleWraps) wrap.remove()
  staleWraps.clear()
}

function scheduleStaleCleanup() {
  if (!staleWraps.size || staleTimer) return
  // 延后到 kapsule 的 debounce digest 把旧对象从场景中移除之后再回收
  staleTimer = window.setTimeout(flushStaleWraps, 120)
}

/**
 * 清理已经不在当前数据集中的节点 DOM。
 *
 * 节点开启 nodeThreeObjectExtend 后，CSS2DObject 是默认球体的子对象，
 * three-forcegraph 移除节点时只会把球体从场景移除，不会触发子对象的 removed 事件，
 * 因此 CSS2DObject 不会自动删除它引用的 DOM 元素，必须由这里显式清理。
 */
function pruneNodeElements(keepIds: Set<string>) {
  for (const [id, wrap] of [...nodeWraps]) {
    if (keepIds.has(id)) continue
    const el = nodeEls.get(id)
    el?.remove()
    // 先清空并隐藏包装层：即使渲染循环暂时把它追加回标签层，也看不到任何残留内容
    wrap.replaceChildren()
    wrap.classList.add('is-stale')
    wrap.remove()
    staleWraps.add(wrap)
    nodeEls.delete(id)
    nodeWraps.delete(id)
  }
  scheduleStaleCleanup()
}

const MUTED_NODE_COLOR = '#9ca3af'

function isKindMuted(node: GraphNode): boolean {
  const focus = props.focusKind ?? null
  return focus !== null && node.kind !== focus
}

function applyNodeVisual(node: GraphNode) {
  const el = nodeEls.get(node.id)
  if (!el) return
  const kindMuted = isKindMuted(node)
  el.style.setProperty('--node-color', kindMuted ? MUTED_NODE_COLOR : kindColor(node.kind))
  const hasSearch = props.matchedIds.size > 0
  const dense = denseMode.value
  const multi = props.selectedIds.has(node.id)
  const single = node.id === props.selectedId
  const matched = props.matchedIds.has(node.id)
  const hovered = node.id === hoveredId.value
  const related = relatedIds.value
  // 点击某个节点后，与它没有直接连线的节点灰掉
  const unrelated = related !== null && !related.has(node.id)
  const dimmed = hasSearch && !matched && !single && !multi
  const showLabel =
    (!kindMuted &&
      (related !== null
        ? related.has(node.id) || single || multi
        : !dense || hubIds.value.has(node.id))) ||
    hovered ||
    single ||
    multi ||
    matched
  el.classList.toggle('is-unrelated', unrelated)
  el.classList.toggle('is-kind-muted', kindMuted)
  el.classList.toggle('is-selected', single)
  el.classList.toggle('is-multi', multi)
  el.classList.toggle('is-matched', matched)
  el.classList.toggle('is-hovered', hovered)
  el.classList.toggle('is-dimmed', dimmed)
  el.classList.toggle('show-label', showLabel)
}

function updateNodeVisuals() {
  for (const node of currentNodes) applyNodeVisual(node)
}

// ---------- 连线颜色（取主题 CSS 变量，随主题刷新） ----------

let linkColors = {
  inference: 'rgba(146, 155, 247, 0.95)',
  support: 'rgba(116, 207, 170, 0.95)',
  reference: 'rgba(223, 176, 106, 0.95)',
}

function refreshLinkColors() {
  linkColors = {
    inference: cssVar('--link-inference', 'rgba(146, 155, 247, 0.95)'),
    support: cssVar('--link-support', 'rgba(116, 207, 170, 0.95)'),
    reference: cssVar('--link-reference', 'rgba(223, 176, 106, 0.95)'),
  }
}

const MUTED_LINK_COLOR = 'rgba(148, 163, 184, 0.18)'

function linkColor(link: GraphLink): string {
  const source = typeof link.source === 'string' ? link.source : link.source?.id
  const target = typeof link.target === 'string' ? link.target : link.target?.id
  const related = relatedIds.value
  // 只保留选中节点与它直接相邻节点之间的连线，其余连线淡出
  if (related && !(source && target && related.has(source) && related.has(target))) {
    return MUTED_LINK_COLOR
  }
  const focus = props.focusKind ?? null
  if (focus) {
    const sourceNode = currentNodes.find((node) => node.id === source)
    const targetNode = currentNodes.find((node) => node.id === target)
    if (sourceNode?.kind !== focus && targetNode?.kind !== focus) return MUTED_LINK_COLOR
  }
  if (link.relation === 'support') return linkColors.support
  if (link.relation === 'reference') return linkColors.reference
  return linkColors.inference
}

// ---------- 画布与物理引擎 ----------

let graph: ForceGraph3DInstance<GraphNode, GraphLink> | null = null
const labelRenderer = new CSS2DRenderer()
let width = 1
let height = 1
let hasFitted = false
let engineRunning = false
let dragging = false
let navigating = false
let paused = false
let idleTimer = 0
let fitRaf = 0

function measure() {
  const host = wrapRef.value
  if (!host) return
  width = Math.max(host.clientWidth, 1)
  height = Math.max(host.clientHeight, 1)
  host.classList.toggle('is-dense', denseMode.value)
}

function schedulePause(delay = 3500) {
  window.clearTimeout(idleTimer)
  idleTimer = window.setTimeout(() => {
    if (!graph || paused) return
    if (engineRunning || dragging || navigating || marquee.value) {
      schedulePause(1200)
      return
    }
    graph.pauseAnimation()
    paused = true
  }, delay)
}

/** 有交互或数据变化时唤醒渲染循环，并在空闲后自动暂停。 */
function wake(delay = 3500) {
  if (!graph) return
  if (paused) {
    graph.resumeAnimation()
    paused = false
  }
  schedulePause(delay)
}

function fitView() {
  if (!graph) return
  measure()
  graph.width(width).height(height)
  if (!currentNodes.length) return
  wake(4000)
  graph.zoomToFit(420, FIT_PADDING)
}

/** 等布局对象与渲染位置更新后再适配视窗，避免包围盒还是 0。 */
function scheduleFit() {
  if (fitRaf) cancelAnimationFrame(fitRaf)
  fitRaf = requestAnimationFrame(() => {
    fitRaf = requestAnimationFrame(() => {
      fitRaf = 0
      updateNodeVisuals()
      fitView()
    })
  })
}

function buildGraphData(): { nodes: GraphNode[]; links: GraphLink[] } {
  const ids = new Set(props.nodes.map((node) => node.id))
  const degree = new Map<string, number>()
  const links: GraphLink[] = []
  for (const edge of props.edges) {
    const [source, target] = edgeEnds(edge)
    if (!source || !target || source === target) continue
    if (!ids.has(source) || !ids.has(target)) continue
    links.push({
      id: edge.id ?? `${source}-${target}-${edge.relation}`,
      source,
      target,
      relation: edge.relation,
      reason: edge.reason,
      weight: edge.weight,
    })
    degree.set(source, (degree.get(source) ?? 0) + 1)
    degree.set(target, (degree.get(target) ?? 0) + 1)
  }
  const preview = props.previewActive === true
  const nodes: GraphNode[] = props.nodes.map((node) => {
    const graphNode: GraphNode = {
      ...node,
      degree: degree.get(node.id) ?? 0,
    }
    if (preview) {
      const cached = posCache.get(node.id) ?? seedPosition(node.id)
      graphNode.x = cached.x
      graphNode.y = cached.y
      graphNode.z = cached.z
    }
    return graphNode
  })
  return { nodes, links }
}

function syncGraph() {
  if (!graph) return
  measure()
  rememberPositions()
  const { nodes, links } = buildGraphData()
  const keepIds = new Set(nodes.map((node) => node.id))
  pruneNodeElements(keepIds)
  if (hoveredId.value && !keepIds.has(hoveredId.value)) hoveredId.value = null
  currentNodes = nodes
  engineRunning = true
  const preview = props.previewActive === true
  if (preview) {
    // 回放时只做静态展示：节点坐标来自缓存，不跑预热和冷却，避免卡顿和乱跳
    graph.warmupTicks(0).cooldownTicks(0)
  } else {
    graph.warmupTicks(nodes.length > 220 ? 80 : 120).cooldownTicks(160)
  }
  graph.graphData({ nodes, links })
  updateNodeVisuals()
  wake(6000)
  if (!preview) scheduleFit()
}

function refreshLinkStyles() {
  if (!graph) return
  // 只更新连线颜色，不调用 graph.refresh()：
  // refresh() 会重建全部节点对象，而 CSS2DObject 被移除时会自动删除它引用的 DOM 元素，
  // 我们复用了同一批 DOM 元素，会导致节点圆点从页面上消失。
  graph.linkColor(linkColor).linkOpacity(1)
}

function refreshTheme() {
  refreshLinkColors()
  updateNodeVisuals()
  if (!graph) return
  refreshLinkStyles()
  wake(2500)
}

// ---------- 右键框选与键盘修饰键多选 ----------

let marqueeActive = false
let marqueeStart = { x: 0, y: 0 }
let marqueeMoved = 0

function onPointerDownCapture(event: PointerEvent) {
  wake(4000)
  if (event.button !== 2) return
  const host = wrapRef.value
  if (!host || !graph) return
  event.preventDefault()
  event.stopPropagation()
  const rect = host.getBoundingClientRect()
  marqueeStart = { x: event.clientX - rect.left, y: event.clientY - rect.top }
  marqueeMoved = 0
  marqueeActive = true
  marquee.value = { ...marqueeStart, w: 0, h: 0 }
  graph.enableNavigationControls(false)
  try {
    host.setPointerCapture(event.pointerId)
  } catch {
    // ignore
  }
}

function onPointerMove(event: PointerEvent) {
  wake(3500)
  if (!marqueeActive || !graph) return
  const host = wrapRef.value
  if (!host) return
  const rect = host.getBoundingClientRect()
  const cx = event.clientX - rect.left
  const cy = event.clientY - rect.top
  marqueeMoved = Math.max(
    marqueeMoved,
    Math.abs(cx - marqueeStart.x) + Math.abs(cy - marqueeStart.y),
  )
  const x = Math.min(marqueeStart.x, cx)
  const y = Math.min(marqueeStart.y, cy)
  const w = Math.abs(cx - marqueeStart.x)
  const h = Math.abs(cy - marqueeStart.y)
  marquee.value = { x, y, w, h }

  const next = new Set<string>()
  for (const node of currentNodes) {
    if (typeof node.x !== 'number' || typeof node.y !== 'number' || typeof node.z !== 'number') {
      continue
    }
    const screen = graph.graph2ScreenCoords(node.x, node.y, node.z)
    if (screen.x >= x && screen.x <= x + w && screen.y >= y && screen.y <= y + h) {
      next.add(node.id)
    }
  }
  emit('update:selectedIds', next)
}

function endMarquee(event?: PointerEvent) {
  if (!marqueeActive) return
  marqueeActive = false
  marquee.value = null
  if (event) {
    try {
      wrapRef.value?.releasePointerCapture(event.pointerId)
    } catch {
      // ignore
    }
  }
  graph?.enableNavigationControls(true)
  // 右键单击空白区域时清空批量选择
  if (marqueeMoved < 4 && props.selectedIds.size > 0) {
    emit('update:selectedIds', new Set())
  }
  wake(3000)
}

function onPointerUp(event: PointerEvent) {
  if (!marqueeActive) return
  event.stopPropagation()
  endMarquee(event)
}

function onWheel() {
  wake(3500)
}

// ---------- 生命周期 ----------

let resizeObserver: ResizeObserver | null = null
let themeObserver: MutationObserver | null = null

function createGraph() {
  const host = hostRef.value
  if (!host) return
  measure()
  refreshLinkColors()

  const g = new ForceGraph3D(host, {
    controlType: 'orbit',
    extraRenderers: [labelRenderer],
    rendererConfig: { antialias: true, alpha: true },
  }) as unknown as ForceGraph3DInstance<GraphNode, GraphLink>
  graph = g

  g
    .width(width)
    .height(height)
    .backgroundColor('rgba(0,0,0,0)')
    .showNavInfo(false)
    .numDimensions(3)
    .nodeRelSize(1)
    .nodeVal((node) => Math.pow(hitRadius(node), 3))
    .nodeOpacity(0)
    .nodeThreeObjectExtend(true)
    .nodeThreeObject((node) => new CSS2DObject(ensureNodeWrap(node)))
    .nodeLabel('')
    .linkWidth(0)
    .linkOpacity(1)
    .linkColor(linkColor)
    .linkResolution(1)
    .warmupTicks(100)
    .cooldownTicks(160)
    .cooldownTime(5000)
    .d3AlphaDecay(0.02)
    .d3VelocityDecay(0.32)
    .enableNodeDrag(true)
    .onNodeClick((node, event) => {
      wake(3000)
      const mouse = event as MouseEvent | undefined
      if (mouse?.shiftKey || mouse?.metaKey || mouse?.ctrlKey) {
        const next = new Set(props.selectedIds)
        if (next.has(node.id)) next.delete(node.id)
        else next.add(node.id)
        emit('update:selectedIds', next)
      } else {
        emit('select', node.id)
      }
    })
    .onNodeHover((node) => {
      const id = node?.id ?? null
      if (id === hoveredId.value) return
      hoveredId.value = id
      updateNodeVisuals()
    })
    .onNodeDrag(() => {
      dragging = true
      engineRunning = true
      wake(6000)
    })
    .onNodeDragEnd(() => {
      dragging = false
      wake(6000)
    })
    .onBackgroundClick(() => {
      // 点击空白处恢复：清空多选与单选，所有节点和连线回到正常状态
      if (props.selectedIds.size > 0) emit('update:selectedIds', new Set())
      if (props.selectedId) emit('select', null)
      wake(2500)
    })
    .onEngineTick(() => {
      engineRunning = true
    })
    .onEngineStop(() => {
      engineRunning = false
      schedulePause(2500)
    })

  // 节点较多时使用较小斥力距离，避免整张图被撑开
  const charge = g.d3Force('charge') as
    | { strength?: (value: unknown) => unknown; distanceMax?: (value: number) => unknown }
    | undefined
  charge?.strength?.((node: GraphNode) => -55 - Math.min(node.degree ?? 0, 8) * 14)
  charge?.distanceMax?.(360)

  const linkForce = g.d3Force('link') as
    | {
        distance?: (value: unknown) => unknown
        strength?: (value: unknown) => unknown
      }
    | undefined
  linkForce?.distance?.((link: GraphLink) => LINK_DISTANCE[link.relation] ?? 56)
  linkForce?.strength?.((link: GraphLink) => (link.relation === 'reference' ? 0.16 : 0.3))

  g.d3Force(
    'collide',
    forceCollide((node: GraphNode) => hitRadius(node) + 8)
      .strength(0.9)
      .iterations(2) as unknown as Parameters<typeof g.d3Force>[1],
  )

  const controls = g.controls() as
    | {
        mouseButtons?: Record<string, number>
        addEventListener?: (name: string, fn: () => void) => void
      }
    | undefined
  if (controls) {
    controls.mouseButtons = {
      LEFT: MOUSE.ROTATE,
      MIDDLE: MOUSE.PAN,
      RIGHT: MOUSE.PAN,
    }
    controls.addEventListener?.('start', () => {
      navigating = true
      wake(6000)
    })
    controls.addEventListener?.('end', () => {
      navigating = false
      schedulePause(2500)
    })
  }
}

watch(
  () => [props.nodes, props.edges] as const,
  () => {
    syncGraph()
    const visibleIds = new Set(props.nodes.map((node) => node.id))
    const kept = [...props.selectedIds].filter((id) => visibleIds.has(id))
    if (kept.length !== props.selectedIds.size) {
      emit('update:selectedIds', new Set(kept))
    }
  },
)

watch(
  [() => props.selectedId, () => props.matchedIds, () => props.selectedIds],
  () => {
    updateNodeVisuals()
    refreshLinkStyles()
    wake(2000)
  },
)

watch(
  () => props.focusKind,
  () => {
    updateNodeVisuals()
    refreshLinkStyles()
    wake(2500)
  },
)

watch(denseMode, () => {
  measure()
  updateNodeVisuals()
  wake(1500)
})

watch(
  () => props.previewActive,
  (active) => {
    if (!graph) return
    // 进入回放时数据变化会触发 syncGraph（此时改为静态展示）；
    // 退出回放后节点会恢复为全量，重新适配视窗即可。
    if (!active) scheduleFit()
    else wake(4000)
  },
)

onMounted(() => {
  measure()
  createGraph()
  syncGraph()
  hasFitted = true

  if (wrapRef.value) {
    resizeObserver = new ResizeObserver(() => {
      measure()
      if (graph) {
        graph.width(width).height(height)
      }
      wake(2000)
      if (!hasFitted) {
        hasFitted = true
        fitView()
      }
    })
    resizeObserver.observe(wrapRef.value)
  }

  themeObserver = new MutationObserver(() => refreshTheme())
  themeObserver.observe(document.documentElement, {
    attributes: true,
    attributeFilter: ['data-theme'],
  })
})

onBeforeUnmount(() => {
  window.clearTimeout(idleTimer)
  window.clearTimeout(staleTimer)
  staleTimer = 0
  if (fitRaf) cancelAnimationFrame(fitRaf)
  resizeObserver?.disconnect()
  themeObserver?.disconnect()
  if (graph) {
    graph.pauseAnimation()
    graph._destructor()
    graph = null
  }
  pruneNodeElements(new Set())
  flushStaleWraps()
  currentNodes = []
  marqueeActive = false
})

defineExpose({ fitView })
</script>

<template>
  <div
    ref="wrapRef"
    class="graph-canvas-stage graph-canvas-3d"
    @contextmenu.prevent
    @pointerdown.capture="onPointerDownCapture"
    @pointermove="onPointerMove"
    @pointerup="onPointerUp"
    @pointercancel="onPointerUp"
    @wheel="onWheel"
  >
    <div ref="hostRef" class="graph3d-host" />
    <div
      v-if="marquee"
      class="marquee-box"
      :style="{
        left: `${marquee.x}px`,
        top: `${marquee.y}px`,
        width: `${marquee.w}px`,
        height: `${marquee.h}px`,
      }"
    />
  </div>
</template>
