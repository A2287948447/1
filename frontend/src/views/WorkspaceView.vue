<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { onBeforeRouteLeave, useRoute, useRouter } from 'vue-router'

import { workspaceApi } from '../api/client'
import MarkdownContent from '../components/MarkdownContent.vue'
import { useChatStore } from '../stores/chat'
import type { WorkspaceEntry, WorkspaceExecResult, WorkspaceFile } from '../types'

const route = useRoute()
const router = useRouter()
const chat = useChatStore()

interface FlatEntry extends WorkspaceEntry {
  depth: number
}

interface TerminalLine {
  type: 'cmd' | 'stdout' | 'stderr' | 'meta'
  text: string
}

type PreviewKind = 'markdown' | 'html' | 'text' | 'image' | 'pdf' | 'audio' | 'video' | 'binary'

const IMAGE_EXT = new Set(['png', 'jpg', 'jpeg', 'gif', 'webp', 'bmp', 'ico', 'avif', 'svg'])
const AUDIO_EXT = new Set(['mp3', 'wav', 'ogg', 'm4a', 'flac', 'aac'])
const VIDEO_EXT = new Set(['mp4', 'webm', 'mov', 'mkv', 'ogg'])
const HTML_EXT = new Set(['html', 'htm', 'xhtml'])

const workspaceKey = computed(() => {
  const value = route.query.ws
  return typeof value === 'string' && value.trim() ? value.trim() : 'common'
})

const tree = ref<WorkspaceEntry[]>([])
const expanded = ref<Set<string>>(new Set())
const loadingTree = ref(false)
const error = ref('')

const currentPath = ref('')
const fileInfo = ref<WorkspaceFile | null>(null)
const editorContent = ref('')
const savedContent = ref('')
const loadingFile = ref(false)
const saving = ref(false)
const mode = ref<'edit' | 'preview'>('edit')
const editorRef = ref<HTMLTextAreaElement | null>(null)

const command = ref('')
const cwd = ref('.')
const runningCmd = ref(false)
const terminalLines = ref<TerminalLine[]>([])
const terminalBodyRef = ref<HTMLDivElement | null>(null)
const commandHistory = ref<string[]>([])
let historyCursor = -1

let loadToken = 0
let alive = true

const dirty = computed(
  () =>
    Boolean(fileInfo.value) &&
    !fileInfo.value?.binary &&
    !fileInfo.value?.too_large &&
    editorContent.value !== savedContent.value,
)

const flatEntries = computed<FlatEntry[]>(() => {
  const out: FlatEntry[] = []
  const walk = (entries: WorkspaceEntry[], depth: number) => {
    for (const entry of entries) {
      out.push({ ...entry, depth })
      if (entry.type === 'dir' && expanded.value.has(entry.path)) {
        walk(entry.children ?? [], depth + 1)
      }
    }
  }
  walk(tree.value, 0)
  return out
})

const allPaths = computed(() => {
  const paths = new Set<string>()
  const walk = (entries: WorkspaceEntry[]) => {
    for (const entry of entries) {
      paths.add(entry.path)
      if (entry.children?.length) walk(entry.children)
    }
  }
  walk(tree.value)
  return paths
})

const previewKind = computed<PreviewKind>(() => {
  const file = fileInfo.value
  if (!file) return 'binary'
  const ext = file.name.toLowerCase().split('.').pop() ?? ''
  const mime = file.mime || ''
  if (IMAGE_EXT.has(ext) || mime.startsWith('image/')) return 'image'
  if (ext === 'pdf' || mime === 'application/pdf') return 'pdf'
  if (HTML_EXT.has(ext) || mime === 'text/html') return 'html'
  if (AUDIO_EXT.has(ext) || mime.startsWith('audio/')) return 'audio'
  if (VIDEO_EXT.has(ext) || mime.startsWith('video/')) return 'video'
  if (file.too_large || file.binary) return 'binary'
  if (ext === 'md' || ext === 'markdown') return 'markdown'
  return 'text'
})

const rawUrl = computed(() => {
  if (!currentPath.value) return ''
  return workspaceApi.rawUrl(
    workspaceKey.value,
    currentPath.value,
    false,
    fileInfo.value?.modified_at ?? '',
  )
})

const downloadUrl = computed(() => {
  if (!currentPath.value) return '#'
  return workspaceApi.rawUrl(workspaceKey.value, currentPath.value, true)
})

// H5 / HTML 页面通过 site 路由打开，页面内的相对路径资源（css / js / 图片）才能正确加载
const siteUrl = computed(() => {
  if (!currentPath.value) return ''
  return workspaceApi.siteUrl(
    workspaceKey.value,
    currentPath.value,
    fileInfo.value?.modified_at ?? '',
  )
})

const iframeUrl = computed(() =>
  previewKind.value === 'html' ? siteUrl.value : rawUrl.value,
)

const currentWorkspaceLabel = computed(() => {
  const session = chat.sessions.find((item) => item.id === workspaceKey.value)
  return session ? `会话 · ${session.title}` : '公共工作区'
})

function formatSize(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes < 0) return ''
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`
}

function normalizeWorkspacePath(path: string): string {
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

function resolveWorkspaceAsset(rawUrl: string): string {
  const url = rawUrl.trim()
  if (!url) return ''
  if (/^(?:[a-z][a-z0-9+.-]*:|\/\/)/i.test(url)) return url
  if (url.startsWith('/api/') || url.startsWith('#')) return url

  const withoutSuffix = url.split(/[?#]/)[0]
  let decoded = withoutSuffix
  try {
    decoded = decodeURIComponent(withoutSuffix)
  } catch {
    decoded = withoutSuffix
  }

  let relative = decoded
  if (relative.startsWith('/')) {
    relative = relative.slice(1)
  } else {
    const baseDir = currentPath.value.includes('/')
      ? currentPath.value.slice(0, currentPath.value.lastIndexOf('/'))
      : ''
    relative = baseDir ? `${baseDir}/${relative}` : relative
  }

  const normalized = normalizeWorkspacePath(relative)
  if (!normalized) return url
  return workspaceApi.rawUrl(
    workspaceKey.value,
    normalized,
    false,
    fileInfo.value?.modified_at ?? '',
  )
}

function resetEditor() {
  currentPath.value = ''
  fileInfo.value = null
  editorContent.value = ''
  savedContent.value = ''
  mode.value = 'edit'
}

function setExpanded(path: string, open: boolean) {
  const next = new Set(expanded.value)
  if (open) next.add(path)
  else next.delete(path)
  expanded.value = next
}

function toggleDir(path: string) {
  setExpanded(path, !expanded.value.has(path))
}

function expandAncestors(path: string) {
  const parts = path.split('/')
  if (parts.length <= 1) return
  const next = new Set(expanded.value)
  for (let index = 1; index < parts.length; index += 1) {
    next.add(parts.slice(0, index).join('/'))
  }
  expanded.value = next
}

async function refreshTree() {
  const key = workspaceKey.value
  loadingTree.value = true
  try {
    const payload = await workspaceApi.tree(key)
    if (workspaceKey.value !== key) return
    tree.value = payload.entries
  } catch (err) {
    error.value = (err as Error).message
    tree.value = []
  } finally {
    loadingTree.value = false
  }
}

async function loadWorkspace() {
  error.value = ''
  resetEditor()
  terminalLines.value = []
  commandHistory.value = []
  cwd.value = '.'
  expanded.value = new Set()
  const token = ++loadToken
  await refreshTree()
  if (token !== loadToken) return
  const queryFile = route.query.file
  if (typeof queryFile === 'string' && queryFile.trim()) {
    await openFile(queryFile.trim())
  }
}

async function openFile(path: string) {
  if (path === currentPath.value) return
  if (dirty.value && !window.confirm('当前文件有未保存的修改，确定放弃并切换？')) return
  const key = workspaceKey.value
  const token = ++loadToken
  loadingFile.value = true
  error.value = ''
  try {
    const file = await workspaceApi.file(key, path)
    if (workspaceKey.value !== key || token !== loadToken) return
    fileInfo.value = file
    currentPath.value = path
    savedContent.value = file.content
    editorContent.value = file.content
    const ext = file.name.toLowerCase().split('.').pop() ?? ''
    const queryFile = route.query.file
    const requestedPreview =
      route.query.mode === 'preview' && typeof queryFile === 'string' && queryFile === path
    const preferPreview =
      requestedPreview || HTML_EXT.has(ext) || file.mime === 'text/html'
    mode.value = file.binary || file.too_large || preferPreview ? 'preview' : 'edit'
    expandAncestors(path)
  } catch (err) {
    if (workspaceKey.value === key) error.value = (err as Error).message
  } finally {
    loadingFile.value = false
  }
}

async function reloadCurrentFile() {
  const path = currentPath.value
  if (!path) return
  const key = workspaceKey.value
  try {
    const file = await workspaceApi.file(key, path)
    if (workspaceKey.value !== key || currentPath.value !== path) return
    if (dirty.value) return
    fileInfo.value = file
    savedContent.value = file.content
    editorContent.value = file.content
  } catch {
    if (workspaceKey.value === key && currentPath.value === path) resetEditor()
  }
}

async function saveFile() {
  if (!fileInfo.value || fileInfo.value.binary || fileInfo.value.too_large || saving.value) return
  const key = workspaceKey.value
  const path = currentPath.value
  saving.value = true
  error.value = ''
  try {
    const updated = await workspaceApi.writeFile(key, path, editorContent.value)
    if (workspaceKey.value !== key || currentPath.value !== path) return
    fileInfo.value = updated
    savedContent.value = editorContent.value
    await refreshTree()
  } catch (err) {
    error.value = (err as Error).message
  } finally {
    saving.value = false
  }
}

async function newFile() {
  const path = window.prompt('新建文件路径（相对工作区根目录，例如 src/main.py）')?.trim()
  if (!path) return
  if (allPaths.value.has(path)) {
    error.value = '同名文件或目录已存在'
    return
  }
  if (dirty.value && !window.confirm('当前文件有未保存的修改，确定继续新建文件？')) return
  try {
    await workspaceApi.writeFile(workspaceKey.value, path, '')
    await refreshTree()
    expandAncestors(path)
    await openFile(path)
  } catch (err) {
    error.value = (err as Error).message
  }
}

async function newFolder() {
  const path = window.prompt('新建文件夹路径（相对工作区根目录，例如 assets）')?.trim()
  if (!path) return
  if (allPaths.value.has(path)) {
    error.value = '同名文件或目录已存在'
    return
  }
  try {
    await workspaceApi.makeDir(workspaceKey.value, path)
    await refreshTree()
    setExpanded(path, true)
  } catch (err) {
    error.value = (err as Error).message
  }
}

async function removeEntry(entry: WorkspaceEntry) {
  const suffix = entry.type === 'dir' ? '文件夹及其全部内容' : '文件'
  if (!window.confirm(`删除${suffix}「${entry.path}」？此操作不可撤销。`)) return
  const key = workspaceKey.value
  try {
    await workspaceApi.removeEntry(key, entry.path)
    if (
      currentPath.value === entry.path ||
      currentPath.value.startsWith(`${entry.path}/`)
    ) {
      resetEditor()
    }
    await refreshTree()
  } catch (err) {
    error.value = (err as Error).message
  }
}

async function switchWorkspace(event: Event) {
  const select = event.target as HTMLSelectElement
  const next = select.value
  if (next === workspaceKey.value) return
  if (dirty.value && !window.confirm('当前文件有未保存的修改，确定切换工作区？')) {
    select.value = workspaceKey.value
    return
  }
  await router.push(next === 'common' ? { path: '/workspace' } : { path: '/workspace', query: { ws: next } })
}

function appendTerminal(type: TerminalLine['type'], text: string) {
  terminalLines.value.push({ type, text })
  void nextTick(() => {
    const body = terminalBodyRef.value
    if (body) body.scrollTop = body.scrollHeight
  })
}

function formatExecOutput(result: WorkspaceExecResult) {
  if (result.stdout) appendTerminal('stdout', result.stdout.replace(/\n$/, ''))
  if (result.stderr) appendTerminal('stderr', result.stderr.replace(/\n$/, ''))
  const status = result.timed_out
    ? '执行超时，进程已终止'
    : `退出码 ${result.exit_code ?? '-'}`
  const truncated = result.truncated ? ' · 输出过长已截断' : ''
  appendTerminal('meta', `[${status} · ${result.duration_ms}ms${truncated}]`)
}

async function runCommand() {
  const text = command.value.trim()
  if (!text || runningCmd.value) return
  const key = workspaceKey.value
  appendTerminal('cmd', `$ ${text}`)
  command.value = ''
  runningCmd.value = true
  if (commandHistory.value.at(-1) !== text) commandHistory.value.push(text)
  historyCursor = -1
  try {
    const result = await workspaceApi.exec(key, { command: text, cwd: cwd.value || '.' })
    if (!alive || workspaceKey.value !== key) return
    formatExecOutput(result)
    await refreshTree()
    await reloadCurrentFile()
  } catch (err) {
    appendTerminal('stderr', (err as Error).message)
  } finally {
    runningCmd.value = false
  }
}

function clearTerminal() {
  terminalLines.value = []
}

function onCommandKeydown(event: KeyboardEvent) {
  if (event.key === 'Enter') {
    event.preventDefault()
    void runCommand()
    return
  }
  if (event.key === 'ArrowUp') {
    if (commandHistory.value.length === 0) return
    event.preventDefault()
    historyCursor = Math.min(historyCursor + 1, commandHistory.value.length - 1)
    command.value = commandHistory.value[commandHistory.value.length - 1 - historyCursor]
    return
  }
  if (event.key === 'ArrowDown') {
    if (historyCursor < 0) return
    event.preventDefault()
    historyCursor -= 1
    command.value =
      historyCursor < 0
        ? ''
        : commandHistory.value[commandHistory.value.length - 1 - historyCursor]
  }
}

function onEditorKeydown(event: KeyboardEvent) {
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 's') {
    event.preventDefault()
    void saveFile()
    return
  }
  if (event.key === 'Tab') {
    event.preventDefault()
    const target = event.target as HTMLTextAreaElement
    const start = target.selectionStart
    const end = target.selectionEnd
    target.setRangeText('\t', start, end, 'end')
    editorContent.value = target.value
  }
}

function beforeUnload(event: BeforeUnloadEvent) {
  if (!dirty.value) return
  event.preventDefault()
  event.returnValue = ''
}

onBeforeRouteLeave(() => {
  if (dirty.value && !window.confirm('当前文件有未保存的修改，确定离开工作区？')) return false
  return true
})

watch(
  workspaceKey,
  () => void loadWorkspace(),
)

watch(
  () => route.query.file,
  (value) => {
    if (typeof value === 'string' && value.trim()) void openFile(value.trim())
  },
)

onMounted(async () => {
  window.addEventListener('beforeunload', beforeUnload)
  if (chat.sessions.length === 0) await chat.loadSessions()
  await loadWorkspace()
})

onBeforeUnmount(() => {
  alive = false
  window.removeEventListener('beforeunload', beforeUnload)
})
</script>

<template>
  <div class="ws-page">
    <header class="ws-header">
      <div>
        <h1>工作区</h1>
        <p class="muted">
          每个对话拥有独立工作区，另有通用公共工作区；文件保存在服务器实体目录，重启后不会丢失。
        </p>
      </div>
      <div class="ws-header-actions">
        <label class="ws-select-label">
          <span class="muted">当前工作区</span>
          <select class="ws-workspace-select" :value="workspaceKey" @change="switchWorkspace">
            <option value="common">公共工作区</option>
            <option v-for="session in chat.sessions" :key="session.id" :value="session.id">
              会话 · {{ session.title }}
            </option>
          </select>
        </label>
        <button class="btn btn-sm" type="button" :disabled="loadingTree" @click="refreshTree">
          刷新
        </button>
      </div>
    </header>

    <div v-if="error" class="banner error ws-error">{{ error }}</div>

    <div class="ws-body">
      <aside class="ws-sidebar">
        <div class="ws-sidebar-top">
          <span class="sidebar-title">文件 · {{ currentWorkspaceLabel }}</span>
          <div class="ws-sidebar-actions">
            <button class="btn btn-sm" type="button" @click="newFile">+ 文件</button>
            <button class="btn btn-sm" type="button" @click="newFolder">+ 文件夹</button>
          </div>
        </div>

        <div class="ws-tree">
          <p v-if="loadingTree && flatEntries.length === 0" class="muted ws-tree-empty">
            加载中…
          </p>
          <p v-else-if="flatEntries.length === 0" class="muted ws-tree-empty">
            工作区为空，点击上方「+ 文件」开始创建。
          </p>
          <div
            v-for="entry in flatEntries"
            :key="entry.path"
            class="ws-entry"
            :class="{ active: entry.path === currentPath, dir: entry.type === 'dir' }"
            :style="{ paddingLeft: `${10 + entry.depth * 14}px` }"
            @click="entry.type === 'dir' ? toggleDir(entry.path) : openFile(entry.path)"
          >
            <span class="ws-entry-caret">
              {{ entry.type === 'dir' ? (expanded.has(entry.path) ? '▾' : '▸') : '' }}
            </span>
            <span class="ws-entry-name">{{ entry.name }}</span>
            <span v-if="entry.type === 'file'" class="ws-entry-size">
              {{ formatSize(entry.size) }}
            </span>
            <span
              class="ws-entry-del"
              role="button"
              title="删除"
              @click.stop="removeEntry(entry)"
            >
              ✕
            </span>
          </div>
        </div>
      </aside>

      <section class="ws-main">
        <div class="ws-file-header">
          <template v-if="currentPath">
            <span class="ws-file-path" :title="currentPath">{{ currentPath }}</span>
            <span v-if="dirty" class="badge ws-dirty">未保存</span>
            <span v-if="fileInfo" class="ws-file-meta">{{ formatSize(fileInfo.size) }}</span>
            <div class="ws-file-actions">
              <div class="ws-tabs">
                <button
                  class="ws-tab"
                  type="button"
                  :class="{ active: mode === 'edit' }"
                  :disabled="fileInfo?.binary || fileInfo?.too_large"
                  @click="mode = 'edit'"
                >
                  编辑
                </button>
                <button
                  class="ws-tab"
                  type="button"
                  :class="{ active: mode === 'preview' }"
                  @click="mode = 'preview'"
                >
                  预览
                </button>
              </div>
              <button
                v-if="!fileInfo?.binary && !fileInfo?.too_large"
                class="btn btn-sm btn-primary"
                type="button"
                :disabled="!dirty || saving"
                @click="saveFile"
              >
                {{ saving ? '保存中…' : '保存' }}
              </button>
              <a
                v-if="previewKind === 'html'"
                class="btn btn-sm"
                :href="siteUrl"
                target="_blank"
                rel="noopener"
              >
                新窗口打开
              </a>
              <a class="btn btn-sm" :href="downloadUrl" target="_blank" rel="noopener">下载</a>
            </div>
          </template>
          <span v-else class="muted">从左侧选择一个文件，或新建文件后开始编辑。</span>
        </div>

        <div class="ws-editor-wrap">
          <div v-if="!currentPath" class="ws-editor-empty muted">
            支持在浏览器内直接编辑文本文件、执行命令，并预览 Markdown / 图片 / PDF / HTML 等文件。
          </div>
          <div v-else-if="loadingFile" class="ws-editor-empty muted">加载中…</div>
          <template v-else-if="fileInfo">
            <template v-if="mode === 'edit'">
              <div v-if="fileInfo.too_large" class="ws-preview-note">
                文件过大（{{ formatSize(fileInfo.size) }}），无法在编辑器打开，请使用「预览」或「下载」。
              </div>
              <div v-else-if="fileInfo.binary" class="ws-preview-note">
                这是二进制文件，请切换到「预览」查看。
              </div>
              <textarea
                v-else
                ref="editorRef"
                v-model="editorContent"
                class="ws-editor"
                spellcheck="false"
                placeholder="在此编辑文件内容，Ctrl / Cmd + S 保存"
                @keydown="onEditorKeydown"
              />
            </template>
            <template v-else>
              <div
                v-if="dirty && previewKind !== 'text' && previewKind !== 'markdown'"
                class="ws-preview-note"
              >
                预览显示的是已保存版本，保存后会自动更新。
              </div>
              <MarkdownContent
                v-if="previewKind === 'markdown'"
                class="ws-preview ws-markdown"
                :source="editorContent"
                :resolve-image-url="resolveWorkspaceAsset"
                :resolve-link-url="resolveWorkspaceAsset"
              />
              <pre v-else-if="previewKind === 'text'" class="ws-preview ws-preview-text">{{
                editorContent
              }}</pre>
              <div v-else-if="previewKind === 'image'" class="ws-preview ws-preview-center">
                <img :src="rawUrl" :alt="fileInfo.name" />
              </div>
              <template v-else-if="previewKind === 'pdf' || previewKind === 'html'">
                <div v-if="previewKind === 'html'" class="ws-preview-note ws-h5-note">
                  H5 页面在隔离的 iframe 中直接运行；若需完整功能（如本地存储、外部跳转）可点击右上角「新窗口打开」。
                </div>
                <iframe
                  class="ws-preview-frame"
                  :src="iframeUrl"
                  :sandbox="
                    previewKind === 'html'
                      ? 'allow-scripts allow-forms allow-modals allow-popups allow-same-origin'
                      : ''
                  "
                  :title="fileInfo.name"
                />
              </template>
              <div v-else-if="previewKind === 'audio'" class="ws-preview ws-preview-center">
                <audio :src="rawUrl" controls />
              </div>
              <div v-else-if="previewKind === 'video'" class="ws-preview ws-preview-center">
                <video :src="rawUrl" controls />
              </div>
              <div v-else class="ws-preview-note">
                该文件类型暂不支持内嵌预览，可点击右上角「下载」查看。
              </div>
            </template>
          </template>
        </div>

        <section class="ws-terminal">
          <div class="ws-terminal-head">
            <span class="sidebar-title">终端</span>
            <label class="ws-cwd">
              目录
              <input v-model="cwd" spellcheck="false" title="相对工作区根目录的目录" />
            </label>
            <button class="btn btn-sm btn-ghost" type="button" @click="clearTerminal">
              清空
            </button>
          </div>
          <div ref="terminalBodyRef" class="ws-terminal-body">
            <div v-if="terminalLines.length === 0" class="muted ws-terminal-empty">
              在工作区目录内执行命令，例如 ls、cat README.md、npm run build。
            </div>
            <div
              v-for="(line, index) in terminalLines"
              :key="index"
              class="ws-term-line"
              :class="line.type"
            >
              {{ line.text }}
            </div>
          </div>
          <div class="ws-terminal-input">
            <span class="ws-prompt">$</span>
            <input
              v-model="command"
              :disabled="runningCmd"
              spellcheck="false"
              placeholder="输入命令后按 Enter 执行"
              @keydown="onCommandKeydown"
            />
            <button
              class="btn btn-sm btn-primary"
              type="button"
              :disabled="runningCmd || !command.trim()"
              @click="runCommand"
            >
              {{ runningCmd ? '执行中…' : '执行' }}
            </button>
          </div>
        </section>
      </section>
    </div>
  </div>
</template>
