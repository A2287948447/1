import { computed, ref } from 'vue'
import { defineStore } from 'pinia'

import { memoryApi } from '../api/client'
import type {
  MemoryEdge,
  MemoryEmbeddingStats,
  MemoryJob,
  MemoryKind,
  MemoryNode,
  MemoryNodeDetail,
  MemorySettings,
} from '../types'

export const useMemoryStore = defineStore('memory', () => {
  const nodes = ref<MemoryNode[]>([])
  const edges = ref<MemoryEdge[]>([])
  const stats = ref<{
    nodes: number
    edges: number
    by_kind: Record<string, number>
    embeddings?: MemoryEmbeddingStats
  }>({
    nodes: 0,
    edges: 0,
    by_kind: {},
  })
  const kinds = ref<MemoryKind[]>(['raw', 'tool', 'fact', 'summary', 'task'])
  const search = ref('')
  const selectedId = ref<string | null>(null)
  const detail = ref<MemoryNodeDetail | null>(null)
  const settings = ref<MemorySettings | null>(null)
  const jobs = ref<MemoryJob[]>([])
  const loading = ref(false)
  const detailLoading = ref(false)
  const running = ref(false)
  const backfilling = ref(false)
  const error = ref('')

  const selectedNode = computed(
    () => nodes.value.find((node) => node.id === selectedId.value) ?? detail.value?.node ?? null,
  )

  const matchedIds = computed(() => {
    const keyword = search.value.trim().toLowerCase()
    if (!keyword) return new Set<string>()
    return new Set(
      nodes.value
        .filter(
          (node) =>
            node.title.toLowerCase().includes(keyword) ||
            node.content.toLowerCase().includes(keyword),
        )
        .map((node) => node.id),
    )
  })

  async function loadGraph() {
    loading.value = true
    error.value = ''
    try {
      const payload = await memoryApi.graph(kinds.value)
      nodes.value = payload.nodes
      edges.value = payload.edges
      stats.value = payload.stats
      if (selectedId.value && !payload.nodes.some((node) => node.id === selectedId.value)) {
        selectedId.value = null
        detail.value = null
      }
    } catch (err) {
      error.value = (err as Error).message
    } finally {
      loading.value = false
    }
  }

  async function loadSettings() {
    try {
      settings.value = await memoryApi.settings()
    } catch (err) {
      error.value = (err as Error).message
    }
  }

  async function loadJobs() {
    try {
      jobs.value = await memoryApi.jobs()
    } catch (err) {
      error.value = (err as Error).message
    }
  }

  async function select(id: string | null) {
    selectedId.value = id
    detail.value = null
    if (!id) return
    detailLoading.value = true
    try {
      detail.value = await memoryApi.node(id)
    } catch (err) {
      error.value = (err as Error).message
    } finally {
      detailLoading.value = false
    }
  }

  async function remove(id: string) {
    await memoryApi.removeNode(id)
    if (selectedId.value === id) {
      selectedId.value = null
      detail.value = null
    }
    await loadGraph()
  }

  async function removeMany(ids: string[]) {
    if (ids.length === 0) return
    await memoryApi.removeNodes(ids)
    if (selectedId.value && ids.includes(selectedId.value)) {
      selectedId.value = null
      detail.value = null
    }
    await loadGraph()
  }

  async function updateSettings(patch: { enabled?: boolean; daily_time?: string }) {
    settings.value = await memoryApi.updateSettings(patch)
  }

  async function runDaily() {
    running.value = true
    error.value = ''
    try {
      const result = (await memoryApi.runDaily()) as Record<string, unknown>
      await Promise.all([loadGraph(), loadJobs(), loadSettings()])
      return result
    } catch (err) {
      error.value = (err as Error).message
      throw err
    } finally {
      running.value = false
    }
  }

  async function backfillEmbeddings(force = false, limit = 500) {
    backfilling.value = true
    error.value = ''
    try {
      const result = await memoryApi.backfillEmbeddings(force, limit)
      await loadGraph()
      return result
    } catch (err) {
      error.value = (err as Error).message
      throw err
    } finally {
      backfilling.value = false
    }
  }

  return {
    nodes,
    edges,
    stats,
    kinds,
    search,
    selectedId,
    selectedNode,
    detail,
    detailLoading,
    settings,
    jobs,
    loading,
    running,
    backfilling,
    error,
    matchedIds,
    loadGraph,
    loadSettings,
    loadJobs,
    select,
    remove,
    removeMany,
    updateSettings,
    runDaily,
    backfillEmbeddings,
  }
})
