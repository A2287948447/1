<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'

import { renderMarkdown } from '../utils/markdown'

const props = defineProps<{
  source: string
  resolveImageUrl?: (url: string) => string
  resolveLinkUrl?: (url: string) => string
}>()

const rootRef = ref<HTMLDivElement | null>(null)

const html = computed(() =>
  renderMarkdown(props.source ?? '', {
    resolveImageUrl: props.resolveImageUrl,
    resolveLinkUrl: props.resolveLinkUrl,
  }),
)

function handleImageError(event: Event) {
  const target = event.target
  if (!(target instanceof HTMLImageElement)) return
  if (!target.classList.contains('md-image')) return
  target.classList.add('md-image-broken')
  if (!target.alt) target.alt = '图片加载失败'
}

onMounted(() => {
  rootRef.value?.addEventListener('error', handleImageError, true)
})

onBeforeUnmount(() => {
  rootRef.value?.removeEventListener('error', handleImageError, true)
})
</script>

<template>
  <div ref="rootRef" class="markdown-body" v-html="html" />
</template>
