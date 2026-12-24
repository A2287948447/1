<script setup lang="ts">
import { themeOptions, useThemeStore } from '../stores/theme'

const theme = useThemeStore()
</script>

<template>
  <div class="theme-switch" role="group" aria-label="界面主题">
    <button
      v-for="option in themeOptions"
      :key="option.value"
      type="button"
      class="theme-btn"
      :class="{ active: theme.mode === option.value }"
      :title="option.title"
      :aria-pressed="theme.mode === option.value"
      @click="theme.setMode(option.value)"
    >
      {{ option.label }}
    </button>
  </div>
</template>
