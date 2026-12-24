import { defineStore } from 'pinia'
import { ref, watch } from 'vue'

export type ThemeMode = 'light' | 'dark' | 'contrast-light' | 'contrast-dark'

export const THEME_STORAGE_KEY = 'milo-theme'

export const themeOptions: Array<{ value: ThemeMode; label: string; title: string }> = [
  { value: 'light', label: '浅色', title: '浅色模式' },
  { value: 'dark', label: '深色', title: '深色模式' },
  { value: 'contrast-light', label: '浅高对比', title: '浅色高对比度模式' },
  { value: 'contrast-dark', label: '深高对比', title: '深色高对比度模式' },
]

function isThemeMode(value: unknown): value is ThemeMode {
  return (
    value === 'light' ||
    value === 'dark' ||
    value === 'contrast-light' ||
    value === 'contrast-dark'
  )
}

function normalizeMode(raw: string | null): ThemeMode | null {
  if (isThemeMode(raw)) return raw
  // 兼容旧版本保存的单一高对比度值
  if (raw === 'contrast') return 'contrast-light'
  return null
}

export function readStoredTheme(): ThemeMode {
  try {
    const stored = normalizeMode(window.localStorage.getItem(THEME_STORAGE_KEY))
    if (stored) return stored
  } catch {
    // 隐私模式或禁用存储时忽略
  }
  // 未手动选择过时跟随系统偏好
  try {
    if (window.matchMedia?.('(prefers-color-scheme: dark)').matches) return 'dark'
  } catch {
    // ignore
  }
  return 'light'
}

export function applyTheme(mode: ThemeMode) {
  const root = document.documentElement
  root.dataset.theme = mode
  root.style.colorScheme = mode === 'dark' || mode === 'contrast-dark' ? 'dark' : 'light'
}

/** 在应用挂载前同步一次主题，避免首屏闪烁。 */
export function initTheme() {
  const mode = readStoredTheme()
  applyTheme(mode)
  return mode
}

export const useThemeStore = defineStore('theme', () => {
  const mode = ref<ThemeMode>(initTheme())

  function setMode(next: ThemeMode) {
    mode.value = next
  }

  function cycle() {
    const index = themeOptions.findIndex((option) => option.value === mode.value)
    const next = themeOptions[(index + 1) % themeOptions.length]
    mode.value = next.value
  }

  watch(
    mode,
    (value) => {
      if (typeof document !== 'undefined') applyTheme(value)
      try {
        window.localStorage.setItem(THEME_STORAGE_KEY, value)
      } catch {
        // ignore
      }
    },
    { immediate: true },
  )

  return { mode, setMode, cycle }
})
