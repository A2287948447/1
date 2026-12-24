<script setup lang="ts">
import { onBeforeUnmount, onMounted, watch } from 'vue'
import { RouterLink, RouterView, useRoute, useRouter } from 'vue-router'

import ThemeSwitch from './components/ThemeSwitch.vue'
import { useApiSourcesStore } from './stores/apiSources'
import { useAuthStore } from './stores/auth'

const route = useRoute()
const router = useRouter()
const apiSources = useApiSourcesStore()
const auth = useAuthStore()

function loadSources() {
  if (auth.authenticated) void apiSources.load()
}

async function handleLogout() {
  await auth.logout()
  apiSources.$reset?.()
  await router.replace({ name: 'login' })
}

async function handleUnauthorized() {
  if (!auth.loaded) return
  await auth.refresh()
  if (auth.enabled && !auth.authenticated && route.name !== 'login') {
    await router.replace({ name: 'login', query: { redirect: route.fullPath } })
  }
}

watch(
  () => auth.authenticated,
  (value) => {
    if (value) loadSources()
  },
)

onMounted(() => {
  window.addEventListener('milo:unauthorized', handleUnauthorized)
  loadSources()
})

onBeforeUnmount(() => {
  window.removeEventListener('milo:unauthorized', handleUnauthorized)
})
</script>

<template>
  <div class="app-shell" :class="{ 'is-login': route.name === 'login' }">
    <header v-if="route.name !== 'login'" class="app-header">
      <div class="brand">
        <span class="brand-mark">M</span>
        <span>Milo Graph</span>
      </div>

      <nav class="app-nav">
        <RouterLink to="/" class="nav-link" :class="{ active: route.name === 'chat' }">
          对话
        </RouterLink>
        <RouterLink
          to="/workspace"
          class="nav-link"
          :class="{ active: route.name === 'workspace' }"
        >
          工作区
        </RouterLink>
        <RouterLink to="/tasks" class="nav-link" :class="{ active: route.name === 'tasks' }">
          定时任务
        </RouterLink>
        <RouterLink to="/graph" class="nav-link" :class="{ active: route.name === 'graph' }">
          知识图谱
        </RouterLink>
        <RouterLink to="/settings" class="nav-link" :class="{ active: route.name === 'settings' }">
          API 源
        </RouterLink>
      </nav>

      <div class="header-status">
        <ThemeSwitch />
        <span class="header-source">
          <template v-if="apiSources.activeSource">
            当前启用：<strong>{{ apiSources.activeSource.name }}</strong>
            · {{ apiSources.activeSource.default_model }}
          </template>
          <template v-else>尚未配置 API 源</template>
        </span>
        <span v-if="auth.enabled && auth.username" class="header-user">
          {{ auth.username }}
          <button type="button" class="link-btn" @click="handleLogout">退出登录</button>
        </span>
      </div>
    </header>

    <div
      v-if="auth.loaded && !auth.enabled && route.name !== 'login'"
      class="auth-notice"
    >
      <template v-if="auth.configError">
        登录鉴权未启用：解析
        <code>{{ auth.configPath || 'config.json' }}</code>
        失败（{{ auth.configError }}）
      </template>
      <template v-else>
        登录鉴权未启用：未找到 <code>config.json</code>。已查找：
        <code
          v-for="item in auth.configCandidates"
          :key="item.path"
          :class="{ 'auth-notice-hit': item.exists }"
        >
          {{ item.path }}
        </code>
        ；请将其挂载到 <code>/app/config.json</code> 或 <code>/config.json</code>，或设置环境变量
        <code>AUTH_USERNAME</code> / <code>AUTH_PASSWORD</code>。
      </template>
    </div>

    <main class="app-main">
      <RouterView />
    </main>
  </div>
</template>
