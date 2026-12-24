import { createRouter, createWebHistory } from 'vue-router'

import ChatView from '../views/ChatView.vue'
import GraphView from '../views/GraphView.vue'
import LoginView from '../views/LoginView.vue'
import SettingsView from '../views/SettingsView.vue'
import TasksView from '../views/TasksView.vue'
import WorkspaceView from '../views/WorkspaceView.vue'
import { useAuthStore } from '../stores/auth'
import { pinia } from '../stores/pinia'

export const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/login', name: 'login', component: LoginView, meta: { public: true } },
    { path: '/', name: 'chat', component: ChatView },
    { path: '/workspace', name: 'workspace', component: WorkspaceView },
    { path: '/tasks', name: 'tasks', component: TasksView },
    { path: '/graph', name: 'graph', component: GraphView },
    { path: '/settings', name: 'settings', component: SettingsView },
  ],
})

router.beforeEach(async (to) => {
  const auth = useAuthStore(pinia)
  if (!auth.loaded) await auth.refresh()
  if (!auth.enabled) return true
  if (!auth.authenticated && to.name !== 'login') {
    return { name: 'login', query: to.fullPath === '/' ? {} : { redirect: to.fullPath } }
  }
  if (auth.authenticated && to.name === 'login') return { path: '/' }
  return true
})
