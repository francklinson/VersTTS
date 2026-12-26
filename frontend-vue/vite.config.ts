import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import { fileURLToPath, URL } from 'node:url'

// 后端路由前缀清单（backend/routers/* + 静态挂载），开发期全部代理到主服务。
// 主服务是 HTTPS + 自签名证书，secure:false 跳过校验。
const API_PREFIXES = [
  '/health', '/auth', '/tasks', '/batch', '/speakers', '/audio',
  '/leaderboard', '/leaderboard-audio', '/services', '/system',
  '/reference-voices', '/recording-scripts', '/concurrency', '/events',
]

export default defineConfig({
  // 生产构建挂在主服务 /app/ 前缀下（backend/main.py 的 vue-app 挂载点）
  base: '/app/',
  plugins: [vue()],
  resolve: {
    alias: {
      '@': fileURLToPath(new URL('./src', import.meta.url)),
    },
  },
  server: {
    port: 5173,
    proxy: API_PREFIXES.reduce((acc, prefix) => {
      acc[prefix] = {
        target: 'https://localhost:8006',
        changeOrigin: true,
        secure: false, // 自签名证书
      }
      return acc
    }, {} as Record<string, object>),
  },
})
