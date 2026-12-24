import { defineStore } from 'pinia'
import { ref } from 'vue'

import { authApi } from '../api/client'

export const useAuthStore = defineStore('auth', () => {
  const enabled = ref(false)
  const authenticated = ref(true)
  const username = ref('')
  const loaded = ref(false)
  const configPath = ref('')
  const configError = ref('')
  const configCandidates = ref<{ path: string; exists: boolean }[]>([]) 

  async function refresh() {
    try {
      const status = await authApi.status()
      enabled.value = status.enabled
      authenticated.value = status.authenticated
      username.value = status.username || ''
      configPath.value = status.configPath || ''
      configError.value = status.configError || ''
      configCandidates.value = status.configCandidates || []
    } catch {
      // 状态接口不可用时按未启用鉴权处理，避免整站无法访问
      enabled.value = false
      authenticated.value = true
    } finally {
      loaded.value = true
    }
  }

  async function login(name: string, password: string) {
    const status = await authApi.login(name.trim(), password)
    enabled.value = status.enabled
    authenticated.value = status.authenticated
    username.value = status.username || ''
    loaded.value = true
  }

  async function logout() {
    try {
      await authApi.logout()
    } finally {
      authenticated.value = false
      username.value = ''
    }
  }

  return {
    enabled,
    authenticated,
    username,
    loaded,
    configPath,
    configError,
    configCandidates,
    refresh,
    login,
    logout,
  }
})
