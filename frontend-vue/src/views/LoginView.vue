<script setup lang="ts">
import { ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { apiJson } from '@/api/client'
import { useAuthStore } from '@/stores/auth'
import { useThemeStore } from '@/stores/theme'

const route = useRoute()
const router = useRouter()
const auth = useAuthStore()
const theme = useThemeStore()

const username = ref('')
const password = ref('')
const loading = ref(false)
const error = ref('')

async function login() {
  if (!username.value || !password.value || loading.value) return
  loading.value = true
  error.value = ''
  try {
    // 后端是 OAuth2PasswordRequestForm：必须用表单编码而非 JSON
    const body = new URLSearchParams({ username: username.value, password: password.value })
    const data = await apiJson<{ access_token: string }>('/auth/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
      body,
    })
    auth.setToken(data.access_token)
    router.push((route.query.redirect as string) || '/')
  } catch (e) {
    error.value = e instanceof Error ? e.message : '登录失败'
  } finally {
    loading.value = false
  }
}
</script>

<template>
  <div class="login-page">
    <button
      class="btn-theme"
      :title="theme.theme === 'dark' ? '切换到亮色主题' : '切换到暗色主题'"
      @click="theme.toggle()"
    >
      {{ theme.theme === 'dark' ? '☀️' : '🌙' }}
    </button>

    <!-- 动态背景层：渐变环光 + 网格 + 声波粒子 -->
    <div class="bg-grid"></div>
    <div class="orb orb-a"></div>
    <div class="orb orb-b"></div>
    <div class="orb orb-c"></div>
    <div class="particles">
      <span
        v-for="i in 18"
        :key="i"
        class="particle"
        :style="{
          left: `${(i * 53) % 100}%`,
          animationDelay: `${(i % 9) * 0.8}s`,
          animationDuration: `${6 + (i % 5)}s`,
          '--p-hue': `${200 + (i * 17) % 120}`,
        }"
      ></span>
    </div>

    <form class="login-card" @submit.prevent="login">
      <div class="card-border-glow"></div>
      <div class="login-logo">
        <span class="logo-bar" v-for="i in 4" :key="i" :style="{ animationDelay: `${i * 0.15}s` }"></span>
      </div>
      <h1>Vers<span class="gradient-text">TTS</span></h1>
      <p class="sub">多模型语音合成平台</p>

      <label>用户名</label>
      <input v-model="username" type="text" autocomplete="username" placeholder="请输入用户名" />

      <label>密码</label>
      <input v-model="password" type="password" autocomplete="current-password" placeholder="请输入密码" />

      <p v-if="error" class="error">{{ error }}</p>

      <button type="submit" :disabled="loading || !username || !password">
        <span v-if="loading" class="spinner"></span>
        {{ loading ? '登录中...' : '登 录' }}
      </button>
    </form>
  </div>
</template>

<style scoped>
.login-page {
  position: relative;
  min-height: 100vh;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 20px;
  overflow: hidden;
  background: var(--bg-0);
}

/* 右上角主题切换 */
.btn-theme {
  position: absolute;
  top: 18px;
  right: 18px;
  z-index: 2;
  border: 1px solid var(--border-mid);
  background: rgba(var(--overlay-rgb), 0.06);
  font-size: 1.1rem;
  line-height: 1;
  cursor: pointer;
  padding: 7px 11px;
  border-radius: 10px;
  transition: all 0.2s;
}
.btn-theme:hover {
  border-color: rgba(99, 102, 241, 0.5);
  transform: rotate(12deg);
}

/* ===== 动态背景 ===== */

/* 透视网格地面（向远处滚动） */
.bg-grid {
  position: absolute;
  inset: 60% -50% -20% -50%;
  background-image:
    linear-gradient(rgba(99, 102, 241, 0.22) 1px, transparent 1px),
    linear-gradient(90deg, rgba(99, 102, 241, 0.22) 1px, transparent 1px);
  background-size: 46px 46px;
  transform: perspective(500px) rotateX(58deg);
  transform-origin: top center;
  animation: gridScroll 3.2s linear infinite;
  mask-image: linear-gradient(to bottom, transparent, #000 18%, #000 75%, transparent);
  -webkit-mask-image: linear-gradient(to bottom, transparent, #000 18%, #000 75%, transparent);
  pointer-events: none;
}

@keyframes gridScroll {
  from { background-position-y: 0; }
  to { background-position-y: 46px; }
}

/* 亮色主题：大模糊光球在浅底上会整屏发糊，直接隐藏；
   网格线也大幅调淡，只留极浅的科技感 */
:global(html[data-theme='light'] .orb) {
  display: none;
}
:global(html[data-theme='light'] .bg-grid) {
  background-image:
    linear-gradient(rgba(79, 70, 229, 0.08) 1px, transparent 1px),
    linear-gradient(90deg, rgba(79, 70, 229, 0.08) 1px, transparent 1px);
}

/* 呼吸渐变光球 */
.orb {
  position: absolute;
  border-radius: 50%;
  filter: blur(90px);
  pointer-events: none;
  opacity: 0.55;
  mix-blend-mode: screen;
}
.orb-a {
  width: 480px;
  height: 480px;
  background: radial-gradient(circle, rgba(99, 102, 241, 0.5), transparent 65%);
  top: -160px;
  left: -120px;
  animation: orbDrift 14s ease-in-out infinite alternate;
}
.orb-b {
  width: 420px;
  height: 420px;
  background: radial-gradient(circle, rgba(168, 85, 247, 0.42), transparent 65%);
  bottom: -140px;
  right: -100px;
  animation: orbDrift 18s ease-in-out infinite alternate-reverse;
}
.orb-c {
  width: 300px;
  height: 300px;
  background: radial-gradient(circle, rgba(34, 211, 238, 0.3), transparent 65%);
  top: 40%;
  right: 15%;
  animation: orbDrift 11s ease-in-out infinite alternate;
}

@keyframes orbDrift {
  from { transform: translate(0, 0) scale(1); }
  to { transform: translate(60px, -40px) scale(1.12); }
}

/* 漂浮声波粒子（短竖线，模拟声波频谱） */
.particles {
  position: absolute;
  inset: 0;
  pointer-events: none;
}
.particle {
  position: absolute;
  bottom: -30px;
  width: 3px;
  height: 10px;
  border-radius: 2px;
  background: hsl(var(--p-hue, 230) 90% 68%);
  box-shadow: 0 0 8px hsl(var(--p-hue, 230) 90% 68% / 0.8);
  opacity: 0;
  animation: floatUp 7s ease-in infinite;
}

@keyframes floatUp {
  0% { transform: translateY(0) scaleY(0.6); opacity: 0; }
  12% { opacity: 0.85; }
  55% { transform: translateY(-46vh) scaleY(1.6); opacity: 0.55; }
  100% { transform: translateY(-92vh) scaleY(0.8); opacity: 0; }
}

/* ===== 登录卡片 ===== */

.login-card {
  position: relative;
  z-index: 1;
  width: 100%;
  max-width: 390px;
  padding: 40px 34px;
  background: var(--glass);
  backdrop-filter: blur(var(--glass-blur));
  -webkit-backdrop-filter: blur(var(--glass-blur));
  border: 1px solid var(--border-mid);
  border-radius: 20px;
  box-shadow:
    0 20px 60px rgba(0, 0, 0, 0.35),
    0 0 40px rgba(99, 102, 241, 0.12),
    inset 0 1px 0 rgba(var(--overlay-rgb), 0.06);
  display: flex;
  flex-direction: column;
  animation: cardIn 0.65s cubic-bezier(0.22, 1, 0.36, 1) both;
}
/* 亮色下深黑投影会像一圈灰雾 */
:global(html[data-theme='light'] .login-card) {
  box-shadow:
    0 12px 40px rgba(26, 32, 51, 0.14),
    0 0 40px rgba(79, 70, 229, 0.06),
    inset 0 1px 0 rgba(255, 255, 255, 0.7);
}

@keyframes cardIn {
  from { opacity: 0; transform: translateY(28px) scale(0.96); }
  to { opacity: 1; transform: translateY(0) scale(1); }
}

/* 顶边流动霓虹描边 */
.card-border-glow {
  position: absolute;
  top: -1px;
  left: 10%;
  right: 10%;
  height: 2px;
  border-radius: 2px;
  background: var(--accent-gradient);
  background-size: 200% 100%;
  animation: borderFlow 3s linear infinite;
  box-shadow: 0 0 14px rgba(99, 102, 241, 0.75);
}

@keyframes borderFlow {
  from { background-position: 0% 0; }
  to { background-position: 200% 0; }
}

/* 声波 logo */
.login-logo {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 4px;
  height: 34px;
  margin-bottom: 14px;
}

.logo-bar {
  width: 5px;
  border-radius: 3px;
  background: var(--accent-gradient);
  animation: logoWave 1.2s ease-in-out infinite;
}
.logo-bar:nth-child(1) { height: 40%; }
.logo-bar:nth-child(2) { height: 95%; }
.logo-bar:nth-child(3) { height: 65%; }
.logo-bar:nth-child(4) { height: 100%; }

@keyframes logoWave {
  0%, 100% { transform: scaleY(0.55); opacity: 0.7; }
  50% { transform: scaleY(1.05); opacity: 1; }
}

h1 {
  text-align: center;
  font-size: 1.75rem;
  font-weight: 800;
  color: var(--text-1);
}

.sub {
  text-align: center;
  color: var(--text-2);
  font-size: 0.9rem;
  margin: 6px 0 26px;
}

label {
  font-size: 0.88rem;
  font-weight: 600;
  color: var(--text-2);
  margin: 12px 0 6px;
}

.error {
  margin-top: 12px;
  padding: 9px 12px;
  background: rgba(248, 113, 113, 0.1);
  color: var(--err);
  border: 1px solid rgba(248, 113, 113, 0.3);
  border-radius: 8px;
  font-size: 0.85rem;
  animation: shake 0.35s ease;
}

@keyframes shake {
  0%, 100% { transform: translateX(0); }
  25% { transform: translateX(-5px); }
  75% { transform: translateX(5px); }
}

button {
  margin-top: 22px;
  padding: 13px;
  border: none;
  border-radius: 11px;
  background: var(--accent-gradient);
  background-size: 200% 200%;
  color: white;
  font-size: 1rem;
  font-weight: 700;
  letter-spacing: 0.15em;
  cursor: pointer;
  transition: all 0.25s;
  box-shadow: 0 6px 22px rgba(99, 102, 241, 0.4);
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
}

button:hover:not(:disabled) {
  background-position: 100% 0;
  box-shadow: 0 8px 30px rgba(168, 85, 247, 0.5);
  transform: translateY(-1px);
}

button:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}
</style>
