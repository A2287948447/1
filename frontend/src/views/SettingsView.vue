<script setup lang="ts">
import { onMounted, ref } from 'vue'

import ApiSourceForm from '../components/ApiSourceForm.vue'
import { useApiSourcesStore } from '../stores/apiSources'
import type { ApiSourcePayload } from '../types'

const store = useApiSourcesStore()

const creating = ref(false)
const editingId = ref<string | null>(null)
const busy = ref(false)
const error = ref('')

async function run(action: () => Promise<void>) {
  busy.value = true
  error.value = ''
  try {
    await action()
  } catch (err) {
    error.value = (err as Error).message
  } finally {
    busy.value = false
  }
}

async function handleCreate(payload: ApiSourcePayload) {
  await run(async () => {
    await store.create(payload)
    creating.value = false
  })
}

async function handleUpdate(payload: ApiSourcePayload) {
  const id = editingId.value
  if (!id) return
  await run(async () => {
    await store.update(id, payload)
    editingId.value = null
  })
}

async function handleActivate(id: string) {
  await run(() => store.activate(id))
}

async function handleRemove(id: string, name: string) {
  if (!window.confirm(`删除 API 源「${name}」？`)) return
  await run(() => store.remove(id))
}

onMounted(() => {
  if (store.items.length === 0) void store.load()
})
</script>

<template>
  <div class="settings-page">
    <div class="settings-inner">
      <div class="settings-head">
        <div>
          <h1>API 源</h1>
          <p>
            在这里管理可调用的模型接口。所有对话都会使用当前启用的 API 源，切换后立即生效。
          </p>
        </div>
        <button
          v-if="!creating"
          class="btn btn-primary"
          type="button"
          @click="creating = true; editingId = null"
        >
          + 新增 API 源
        </button>
      </div>

      <div v-if="error" class="banner error">{{ error }}</div>

      <div v-if="creating" class="card">
        <ApiSourceForm :busy="busy" @submit="handleCreate" @cancel="creating = false" />
      </div>

      <div v-if="store.items.length === 0 && !creating" class="card">
        <p class="muted" style="margin: 0">
          还没有配置任何 API 源。点击右上角「新增 API 源」填写接口地址、密钥和模型即可开始对话。
        </p>
      </div>

      <div v-for="source in store.items" :key="source.id" class="card source-card">
        <template v-if="editingId !== source.id">
          <div class="source-top">
            <span class="source-name">{{ source.name }}</span>
            <span v-if="source.is_active" class="badge active">已启用</span>
            <span v-else class="badge">未启用</span>
            <span class="badge">{{ source.api_type }}</span>

            <div class="source-actions">
              <button
                v-if="!source.is_active"
                class="btn btn-sm"
                type="button"
                :disabled="busy"
                @click="handleActivate(source.id)"
              >
                启用
              </button>
              <button class="btn btn-sm" type="button" @click="editingId = source.id; creating = false">
                编辑
              </button>
              <button
                class="btn btn-danger btn-sm"
                type="button"
                :disabled="busy"
                @click="handleRemove(source.id, source.name)"
              >
                删除
              </button>
            </div>
          </div>

          <dl class="source-meta">
            <dt>Base URL</dt>
            <dd>{{ source.base_url }}</dd>
            <dt>默认模型</dt>
            <dd>{{ source.default_model }}</dd>
            <dt>API Key</dt>
            <dd>{{ source.api_key_preview || '未设置' }}</dd>
          </dl>
        </template>

        <ApiSourceForm
          v-else
          :source="source"
          :busy="busy"
          @submit="handleUpdate"
          @cancel="editingId = null"
        />
      </div>
    </div>
  </div>
</template>
