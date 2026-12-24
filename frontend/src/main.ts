import { createApp } from 'vue'

import './style.css'
import App from './App.vue'
import { router } from './router'
import { pinia } from './stores/pinia'
import { initTheme } from './stores/theme'

initTheme()

createApp(App).use(pinia).use(router).mount('#app')
