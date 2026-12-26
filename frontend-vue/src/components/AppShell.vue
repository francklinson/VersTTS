<script setup lang="ts">
import { ref, onMounted, onBeforeUnmount, computed } from 'vue'
import { useRouter } from 'vue-router'
import { useAuthStore } from '@/stores/auth'
import { useThemeStore } from '@/stores/theme'

const router = useRouter()
const auth = useAuthStore()
const theme = useThemeStore()

const healthy = ref<boolean | null>(null)
let healthTimer: ReturnType<typeof setInterval> | null = null

async function checkHealth() {
  try {
    const resp = await fetch('/health')
    const data = await resp.json()
    healthy.value = data.status === 'healthy'
  } catch (e) {
    healthy.value = false
    console.warn('[health] 服务健康检查失败:', e instanceof Error ? e.message : e)
  }
}

onMounted(() => {
  checkHealth()
  healthTimer = setInterval(checkHealth, 30000)
})

onBeforeUnmount(() => {
  if (healthTimer) clearInterval(healthTimer)
})

const isAdmin = computed(() => auth.isAdmin)

function logout() {
  auth.logout()
  router.push({ name: 'login' })
}
</script>

<template>
  <div class="shell">
    <header class="topbar">
      <router-link :to="{ name: 'home' }" class="brand">
        <span class="logo">
          <span class="logo-bar" v-for="i in 4" :key="i" :style="{ animationDelay: `${i * 0.15}s` }"></span>
        </span>
        <span class="brand-text">Vers<span class="brand-accent">TTS</span></span>
      </router-link>

      <nav class="nav">
        <router-link :to="{ name: 'home' }">首页</router-link>
        <router-link :to="{ name: 'tasks' }">任务列表</router-link>
        <router-link :to="{ name: 'speakers' }">说话人</router-link>
        <router-link :to="{ name: 'leaderboard' }">天梯榜</router-link>
        <router-link v-if="isAdmin" :to="{ name: 'device' }">设备管理</router-link>
      </nav>

      <div class="right">
        <span class="health" :class="healthy === true ? 'online' : 'offline'">
          <span class="dot"></span>
          {{ healthy === true ? '在线' : healthy === false ? '离线' : '检测中…' }}
        </span>
        <span v-if="auth.user" class="username">{{ auth.user.username }}</span>
        <span v-if="isAdmin" class="admin-badge">管理员</span>
        <button
          class="btn-theme"
          :title="theme.theme === 'dark' ? '切换到亮色主题' : '切换到暗色主题'"
          @click="theme.toggle()"
        >
          {{ theme.theme === 'dark' ? '☀️' : '🌙' }}
        </button>
        <button class="btn-logout" @click="logout">退出</button>
      </div>
    </header>

    <main class="content">
      <slot />
    </main>
  </div>
</template>

<!-- 顶栏底边霓虹流动描边：全局非 scoped，挂在 .topbar 上 -->
<style>
.topbar::after {
  content: '';
  position: absolute;
  left: 0;
  right: 0;
  bottom: -1px;
  height: 1px;
  background: var(--accent-gradient);
  background-size: 200% 100%;
  opacity: 0.55;
  animation: topbarFlow 6s linear infinite;
  pointer-events: none;
}

@keyframes topbarFlow {
  from {
    background-position: 0% 0;
  }
  to {
    background-position: 200% 0;
  }
}
</style>

<style scoped>
.shell {
  min-height: 100vh;
}

.topbar {
  position: sticky;
  top: 0;
  z-index: 100;
  display: flex;
  align-items: center;
  gap: 24px;
  padding: 0 24px;
  height: 58px;
  background: var(--topbar-bg);
  backdrop-filter: blur(10px);
  -webkit-backdrop-filter: blur(10px);
  border-bottom: 1px solid var(--border-dim);
  box-shadow: 0 4px 30px rgba(0, 0, 0, 0.35);
}

/* Logo：迷你声波动画 */
.brand {
  display: flex;
  align-items: center;
  gap: 10px;
  text-decoration: none;
}

.logo {
  display: flex;
  align-items: center;
  gap: 3px;
  height: 26px;
}

.logo-bar {
  width: 4px;
  border-radius: 2px;
  background: var(--accent-gradient);
  animation: logoWave 1.2s ease-in-out infinite;
}
.logo-bar:nth-child(1) { height: 40%; }
.logo-bar:nth-child(2) { height: 90%; }
.logo-bar:nth-child(3) { height: 65%; }
.logo-bar:nth-child(4) { height: 100%; }

@keyframes logoWave {
  0%, 100% { transform: scaleY(0.55); opacity: 0.7; }
  50% { transform: scaleY(1.05); opacity: 1; }
}

.brand-text {
  font-size: 1.18rem;
  font-weight: 800;
  letter-spacing: 0.02em;
  color: var(--text-1);
}

.brand-accent {
  background: var(--accent-gradient);
  -webkit-background-clip: text;
  background-clip: text;
  -webkit-text-fill-color: transparent;
}

.nav {
  display: flex;
  gap: 4px;
  flex: 1;
}

.nav a {
  padding: 7px 16px;
  border-radius: 9px;
  color: var(--text-2);
  text-decoration: none;
  font-size: 0.92rem;
  transition: all 0.2s;
  border: 1px solid transparent;
}

.nav a:hover {
  background: rgba(99, 102, 241, 0.12);
  color: var(--text-1);
}

.nav a.router-link-active {
  background: rgba(99, 102, 241, 0.18);
  border-color: rgba(99, 102, 241, 0.4);
  color: var(--indigo-text);
  box-shadow: inset 0 0 12px rgba(99, 102, 241, 0.12);
}

.right {
  display: flex;
  align-items: center;
  gap: 12px;
}

.health {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 0.85rem;
  color: var(--text-2);
}

.dot {
  width: 9px;
  height: 9px;
  border-radius: 50%;
}

.health.online .dot {
  background: var(--ok);
  animation: pulseGlow 2s ease-in-out infinite;
}

/* unknown（healthy === null）：灰点，不闪烁不报错 */
.health.offline .dot {
  background: var(--err);
}

.health:not(.online):not(.offline) .dot {
  background: rgba(var(--overlay-rgb), 0.3);
}

.username {
  font-size: 0.88rem;
  color: var(--text-2);
}

.admin-badge {
  font-size: 0.72rem;
  padding: 2px 9px;
  border-radius: 10px;
  background: rgba(251, 191, 36, 0.12);
  color: var(--warn);
  border: 1px solid rgba(251, 191, 36, 0.35);
}

.btn-theme {
  border: 1px solid var(--border-mid);
  background: rgba(var(--overlay-rgb), 0.04);
  font-size: 1rem;
  line-height: 1;
  cursor: pointer;
  padding: 5px 9px;
  border-radius: 8px;
  transition: all 0.2s;
}
.btn-theme:hover {
  border-color: rgba(99, 102, 241, 0.5);
  transform: rotate(12deg);
}

.btn-logout {
  border: 1px solid var(--border-mid);
  background: rgba(var(--overlay-rgb), 0.04);
  color: var(--text-2);
  font-size: 0.85rem;
  cursor: pointer;
  padding: 6px 12px;
  border-radius: 8px;
  transition: all 0.2s;
}

.btn-logout:hover {
  color: var(--err);
  border-color: rgba(248, 113, 113, 0.5);
  background: rgba(248, 113, 113, 0.08);
}

.content {
  max-width: 1200px;
  margin: 0 auto;
  padding: 26px 24px 60px;
}
</style>
