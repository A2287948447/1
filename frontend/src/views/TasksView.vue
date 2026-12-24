<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import { tasksApi } from '../api/client'
import type { ScheduledTask, ScheduledTaskPayload, TaskScheduleType } from '../types'

const WEEKDAYS = ['周一', '周二', '周三', '周四', '周五', '周六', '周日']

const tasks = ref<ScheduledTask[]>([])
const loading = ref(false)
const saving = ref(false)
const error = ref('')
const message = ref('')

const editingId = ref('')
const title = ref('')
const prompt = ref('')
const scheduleType = ref<TaskScheduleType>('daily')
const runAt = ref('')
const timeOfDay = ref('09:00')
const weekday = ref(0)

const runningId = ref('')
const togglingId = ref('')

const formTitle = computed(() => (editingId.value ? '编辑定时任务' : '新建定时任务'))
const submitLabel = computed(() => {
  if (saving.value) return '保存中…'
  return editingId.value ? '保存修改' : '创建任务'
})

/** 把服务端 UTC 时间转成北京时间 datetime-local 输入值。 */
function toBeijingInput(value: string): string {
  if (!value) return ''
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return ''
  const beijing = new Date(date.getTime() + 8 * 60 * 60 * 1000)
  const pad = (num: number) => String(num).padStart(2, '0')
  return `${beijing.getUTCFullYear()}-${pad(beijing.getUTCMonth() + 1)}-${pad(
    beijing.getUTCDate(),
  )}T${pad(beijing.getUTCHours())}:${pad(beijing.getUTCMinutes())}`
}

function statusLabel(status: string): string {
  if (status === 'success') return '成功'
  if (status === 'error') return '失败'
  if (status === 'running') return '执行中'
  return '未执行'
}

function resetForm() {
  editingId.value = ''
  title.value = ''
  prompt.value = ''
  scheduleType.value = 'daily'
  runAt.value = ''
  timeOfDay.value = '09:00'
  weekday.value = 0
}

function startEdit(task: ScheduledTask) {
  editingId.value = task.id
  title.value = task.title
  prompt.value = task.prompt
  scheduleType.value = task.schedule_type
  runAt.value = task.run_at ? toBeijingInput(task.run_at) : ''
  timeOfDay.value = task.time_of_day || '09:00'
  weekday.value = task.weekday ?? 0
  message.value = ''
  error.value = ''
  window.scrollTo({ top: 0, behavior: 'smooth' })
}

async function loadTasks() {
  loading.value = true
  try {
    tasks.value = await tasksApi.list()
  } catch (err) {
    error.value = (err as Error).message
  } finally {
    loading.value = false
  }
}

async function submit() {
  error.value = ''
  message.value = ''
  const promptText = prompt.value.trim()
  if (!promptText) {
    error.value = '请填写要执行的 prompt'
    return
  }
  const payload: ScheduledTaskPayload = {
    title: title.value.trim(),
    prompt: promptText,
    schedule_type: scheduleType.value,
  }
  if (scheduleType.value === 'once') {
    if (!runAt.value) {
      error.value = '请选择一次性任务的执行时间'
      return
    }
    payload.run_at = runAt.value.replace('T', ' ')
  } else {
    if (!timeOfDay.value) {
      error.value = '请选择执行时刻'
      return
    }
    payload.time = timeOfDay.value
    if (scheduleType.value === 'weekly') payload.weekday = WEEKDAYS[weekday.value]
  }

  saving.value = true
  try {
    if (editingId.value) {
      await tasksApi.update(editingId.value, {
        title: payload.title,
        prompt: payload.prompt,
        schedule_type: payload.schedule_type,
        run_at: payload.run_at,
        time: payload.time,
        weekday: payload.weekday,
      })
      message.value = '定时任务已更新'
    } else {
      await tasksApi.create(payload)
      message.value = '定时任务已创建，并作为「定时任务」节点写入知识图谱'
    }
    resetForm()
    await loadTasks()
  } catch (err) {
    error.value = (err as Error).message
  } finally {
    saving.value = false
  }
}

async function toggleTask(task: ScheduledTask) {
  error.value = ''
  togglingId.value = task.id
  try {
    await tasksApi.update(task.id, { enabled: !task.enabled })
    await loadTasks()
  } catch (err) {
    error.value = (err as Error).message
  } finally {
    togglingId.value = ''
  }
}

async function runTask(task: ScheduledTask) {
  error.value = ''
  message.value = ''
  runningId.value = task.id
  try {
    const result = await tasksApi.run(task.id)
    if (result.status === 'success') {
      const reply = (result.reply || '').trim()
      message.value = `「${task.title}」执行完成${reply ? `：${reply.slice(0, 300)}` : ''}`
    } else {
      error.value = `「${task.title}」执行失败：${result.message || '未知错误'}`
    }
    await loadTasks()
  } catch (err) {
    error.value = (err as Error).message
  } finally {
    runningId.value = ''
  }
}

async function removeTask(task: ScheduledTask) {
  if (!window.confirm(`确定删除定时任务「${task.title}」吗？对应的图谱节点也会一并移除。`)) return
  error.value = ''
  try {
    await tasksApi.remove(task.id)
    if (editingId.value === task.id) resetForm()
    message.value = `已删除定时任务「${task.title}」`
    await loadTasks()
  } catch (err) {
    error.value = (err as Error).message
  }
}

onMounted(async () => {
  await loadTasks()
})
</script>

<template>
  <div class="tasks-page">
    <header class="tasks-header">
      <div>
        <h1>定时任务</h1>
        <p class="muted">
          到点自动执行指定 prompt，每次执行都会写入对话与知识图谱记忆，并生成一个「定时任务」节点。
          也可以直接在对话里让 Agent 创建或读取任务（例如「每天早上 9 点帮我收集 XX 股票信息」）。时间均按北京时间（UTC+8）。
        </p>
      </div>
      <button class="btn btn-sm" type="button" :disabled="loading" @click="loadTasks">
        {{ loading ? '刷新中…' : '刷新' }}
      </button>
    </header>

    <div v-if="error" class="banner error">{{ error }}</div>
    <div v-if="message" class="banner">{{ message }}</div>

    <section class="card task-form-card">
      <h2 class="task-section-title">{{ formTitle }}</h2>
      <div class="form-grid">
        <div class="field">
          <label>任务名称（可选）</label>
          <input v-model="title" maxlength="120" placeholder="例如：每日股票信息收集" />
        </div>
        <div class="field">
          <label>执行计划</label>
          <select v-model="scheduleType">
            <option value="once">一次性</option>
            <option value="daily">每天</option>
            <option value="weekly">每周</option>
          </select>
        </div>
        <div v-if="scheduleType === 'once'" class="field">
          <label>执行时间（北京时间）</label>
          <input v-model="runAt" type="datetime-local" />
          <span class="hint">到该时间后执行一次</span>
        </div>
        <template v-else>
          <div class="field">
            <label>执行时刻（北京时间）</label>
            <input v-model="timeOfDay" type="time" step="60" />
          </div>
          <div v-if="scheduleType === 'weekly'" class="field">
            <label>星期</label>
            <select v-model.number="weekday">
              <option v-for="(label, index) in WEEKDAYS" :key="label" :value="index">
                {{ label }}
              </option>
            </select>
          </div>
        </template>
        <div class="field full">
          <label>Prompt</label>
          <textarea
            v-model="prompt"
            rows="4"
            placeholder="到点后要执行的完整指令，例如：收集宁德时代（300750）今日的行情、重要公告与相关新闻，并给出简要总结。"
          />
          <span class="hint">写成独立可执行的完整指令，不要依赖创建时的对话上下文。</span>
        </div>
        <div class="form-actions">
          <button v-if="editingId" class="btn" type="button" @click="resetForm">取消编辑</button>
          <button class="btn btn-primary" type="button" :disabled="saving" @click="submit">
            {{ submitLabel }}
          </button>
        </div>
      </div>
    </section>

    <section class="task-list">
      <div v-if="!tasks.length && !loading" class="empty-state">
        <h2>还没有定时任务</h2>
        <p>在上方创建一个，或者在对话里让 Agent 帮你创建。</p>
      </div>

      <article v-for="task in tasks" :key="task.id" class="card task-item">
        <div class="task-item-head">
          <div class="task-item-title">
            <span class="kind-dot" />
            <strong>{{ task.title }}</strong>
            <span class="badge" :class="{ active: task.enabled }">
              {{ task.enabled ? '启用' : '停用' }}
            </span>
            <span v-if="task.last_status" class="badge" :class="task.last_status">
              {{ statusLabel(task.last_status) }}
            </span>
          </div>
          <div class="task-actions">
            <button
              class="btn btn-sm btn-primary"
              type="button"
              :disabled="runningId === task.id"
              @click="runTask(task)"
            >
              {{ runningId === task.id ? '执行中…' : '立即执行' }}
            </button>
            <button
              class="btn btn-sm"
              type="button"
              :disabled="togglingId === task.id"
              @click="toggleTask(task)"
            >
              {{ task.enabled ? '暂停' : '启用' }}
            </button>
            <button class="btn btn-sm" type="button" @click="startEdit(task)">编辑</button>
            <button class="btn btn-sm btn-danger" type="button" @click="removeTask(task)">
              删除
            </button>
          </div>
        </div>

        <dl class="task-meta">
          <dt>执行计划</dt>
          <dd>{{ task.schedule_text }}</dd>
          <dt>下次执行</dt>
          <dd>{{ task.next_run_text || '—' }}</dd>
          <dt>上次执行</dt>
          <dd>
            {{ task.last_run_text || '—' }}
            <span v-if="task.run_count"> · 累计 {{ task.run_count }} 次</span>
          </dd>
          <dt>任务节点</dt>
          <dd class="mono">{{ task.node_id }}</dd>
        </dl>

        <div class="task-prompt">
          <span class="task-label">Prompt</span>
          <p>{{ task.prompt }}</p>
        </div>

        <details v-if="task.last_result" class="task-result-wrap">
          <summary>最近一次执行结果</summary>
          <pre class="task-result">{{ task.last_result }}</pre>
        </details>
      </article>
    </section>
  </div>
</template>
