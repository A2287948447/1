<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'

import type { ApiSource, ApiSourcePayload } from '../types'

const props = defineProps<{
  source?: ApiSource | null
  busy?: boolean
}>()

const emit = defineEmits<{
  submit: [payload: ApiSourcePayload]
  cancel: []
}>()

const form = reactive({
  name: '',
  api_type: 'openai-completions' as ApiSourcePayload['api_type'],
  base_url: 'https://api.openai.com/v1',
  api_key: '',
  default_model: 'gpt-4o-mini',
})

const error = ref('')
const isEdit = computed(() => Boolean(props.source))

watch(
  () => props.source,
  (source) => {
    error.value = ''
    if (!source) {
      form.name = ''
      form.api_type = 'openai-completions'
      form.base_url = 'https://api.openai.com/v1'
      form.api_key = ''
      form.default_model = 'gpt-4o-mini'
      return
    }
    form.name = source.name
    form.api_type = source.api_type
    form.base_url = source.base_url
    form.api_key = ''
    form.default_model = source.default_model
  },
  { immediate: true },
)

function handleSubmit() {
  if (!form.name.trim() || !form.base_url.trim() || !form.default_model.trim()) {
    error.value = '名称、接口地址、默认模型都不能为空'
    return
  }
  if (!isEdit.value && !form.api_key.trim()) {
    error.value = '请填写 API Key'
    return
  }

  error.value = ''
  const payload: ApiSourcePayload = {
    name: form.name.trim(),
    api_type: form.api_type,
    base_url: form.base_url.trim(),
    default_model: form.default_model.trim(),
  }
  if (form.api_key.trim()) payload.api_key = form.api_key.trim()
  emit('submit', payload)
}
</script>

<template>
  <form class="form-grid" @submit.prevent="handleSubmit">
    <div class="field">
      <label>名称</label>
      <input v-model="form.name" placeholder="例如：公司代理 / 本地 Ollama" />
    </div>

    <div class="field">
      <label>接口类型</label>
      <select v-model="form.api_type">
        <option value="openai-completions">OpenAI 兼容（chat/completions）</option>
        <option value="openai-responses">OpenAI Responses（/v1/responses）</option>
      </select>
    </div>

    <div class="field full">
      <label>接口地址（Base URL）</label>
      <input v-model="form.base_url" placeholder="https://api.openai.com/v1" />
      <span class="hint">兼容任何 OpenAI 协议的网关，例如 https://api.deepseek.com/v1</span>
    </div>

    <div class="field">
      <label>默认模型</label>
      <input v-model="form.default_model" placeholder="gpt-4o-mini" />
    </div>

    <div class="field">
      <label>API Key{{ isEdit ? '（留空表示不修改）' : '' }}</label>
      <input v-model="form.api_key" type="password" autocomplete="off" placeholder="sk-..." />
      <span v-if="isEdit" class="hint">当前：{{ source?.api_key_preview || '未设置' }}</span>
    </div>

    <div v-if="error" class="banner error full">{{ error }}</div>

    <div class="form-actions">
      <button class="btn btn-ghost" type="button" @click="emit('cancel')">取消</button>
      <button class="btn btn-primary" type="submit" :disabled="busy">
        {{ busy ? '保存中…' : isEdit ? '保存修改' : '添加 API 源' }}
      </button>
    </div>
  </form>
</template>
