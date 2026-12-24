<script setup lang="ts">
import { ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'

import ThemeSwitch from '../components/ThemeSwitch.vue'
import { useAuthStore } from '../stores/auth'

const route = useRoute()
const router = useRouter()
const auth = useAuthStore()

const username = ref('')
const password = ref('')
const busy = ref(false)
const error = ref('')

async function submit() {
  if (busy.value) return
  error.value = ''
  if (!username.value.trim() || !password.value) {
    error.value = '请输入账号和密码'
    return
  }
  busy.value = true
  try {
    await auth.login(username.value, password.value)
    const redirect = typeof route.query.redirect === 'string' ? route.query.redirect : '/'
    await router.replace(redirect.startsWith('/') ? redirect : '/')
  } catch (err) {
    error.value = (err as Error).message || '登录失败'
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <div class="login-page">
    <div class="login-theme">
      <ThemeSwitch />
    </div>
    <form class="login-form" @submit.prevent="submit">
      <div class="login-brand">
        <span class="brand-mark">M</span>
        <span>Milo Graph</span>
      </div>
      <p class="login-tip">请登录后使用全部功能</p>

      <label class="login-field">
        <span>账号</span>
        <input
          v-model="username"
          type="text"
          autocomplete="username"
          placeholder="登录账号"
          :disabled="busy"
        />
      </label>

      <label class="login-field">
        <span>密码</span>
        <input
          v-model="password"
          type="password"
          autocomplete="current-password"
          placeholder="登录密码"
          :disabled="busy"
        />
      </label>

      <p v-if="error" class="login-error">{{ error }}</p>

      <button type="submit" class="btn primary login-submit" :disabled="busy">
        {{ busy ? '登录中…' : '登录' }}
      </button>
    </form>
  </div>
</template>
