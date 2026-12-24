import { computed, ref } from 'vue'
import { defineStore } from 'pinia'

import { apiSourcesApi } from '../api/client'
import type { ApiSource, ApiSourcePayload } from '../types'

export const useApiSourcesStore = defineStore('apiSources', () => {
  const items = ref<ApiSource[]>([])
  const loading = ref(false)
  const error = ref('')

  const activeSource = computed(() => items.value.find((item) => item.is_active) ?? null)

  async function load() {
    loading.value = true
    error.value = ''
    try {
      items.value = await apiSourcesApi.list()
    } catch (err) {
      error.value = (err as Error).message
    } finally {
      loading.value = false
    }
  }

  async function create(payload: ApiSourcePayload) {
    const created = await apiSourcesApi.create(payload)
    await load()
    return created
  }

  async function update(id: string, payload: Partial<ApiSourcePayload>) {
    const updated = await apiSourcesApi.update(id, payload)
    await load()
    return updated
  }

  async function activate(id: string) {
    await apiSourcesApi.activate(id)
    await load()
  }

  async function remove(id: string) {
    await apiSourcesApi.remove(id)
    await load()
  }

  return { items, loading, error, activeSource, load, create, update, activate, remove }
})
