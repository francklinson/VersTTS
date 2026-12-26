import { createRouter, createWebHistory } from 'vue-router'
import { useAuthStore } from '@/stores/auth'

const router = createRouter({
  // base 对齐 vite.config.ts 的 base: '/app/'——SPA 挂在主服务 /app/ 前缀下，
  // 不传 base 时路由生成 /login 这类根路径，与主服务 401 中间件相撞
  history: createWebHistory('/app/'),
  routes: [
    {
      path: '/',
      name: 'home',
      component: () => import('@/views/HomeView.vue'),
    },
    {
      path: '/login',
      name: 'login',
      component: () => import('@/views/LoginView.vue'),
    },
    {
      // 通用引擎页：配置驱动，覆盖全部标准 TTS 引擎
      path: '/engine/:key',
      name: 'engine',
      component: () => import('@/views/EngineView.vue'),
    },
    {
      // 特殊视图：URL slug 与 engines/index.ts 的 specialViews.key 对应
      path: '/yue',
      name: 'yue',
      component: () => import('@/views/YueView.vue'),
    },
    {
      path: '/acemusic',
      name: 'acemusic',
      component: () => import('@/views/AcemusicView.vue'),
    },
    {
      path: '/dasheng',
      name: 'dasheng',
      component: () => import('@/views/DashengView.vue'),
    },
    {
      // meanvc / vevo / seedvc 共用声音转换视图（内部按路由参数区分）
      path: '/vc/:key',
      name: 'voice-convert',
      component: () => import('@/views/VoiceConvertView.vue'),
    },
    {
      path: '/sovits',
      name: 'sovits',
      component: () => import('@/views/SovitsView.vue'),
    },
    {
      path: '/auk',
      name: 'auk',
      component: () => import('@/views/AukView.vue'),
    },
    {
      path: '/fireredtts3-edit',
      name: 'fireredtts3-edit',
      component: () => import('@/views/Fireredtts3EditView.vue'),
    },
    {
      path: '/tasks',
      name: 'tasks',
      component: () => import('@/views/TasksView.vue'),
    },
    {
      path: '/speakers',
      name: 'speakers',
      component: () => import('@/views/SpeakersView.vue'),
    },
    {
      path: '/leaderboard',
      name: 'leaderboard',
      component: () => import('@/views/LeaderboardView.vue'),
    },
    {
      // 设备管理（仅管理员）：路由层拦截非管理员，页面内接口再校验一次
      path: '/device',
      name: 'device',
      component: () => import('@/views/DeviceView.vue'),
      meta: { requiresAdmin: true },
    },
  ],
})

// 登录门禁：无 token 踢回登录页；登录后回跳原地址
router.beforeEach((to) => {
  const auth = useAuthStore()
  if (to.name !== 'login' && !auth.token) {
    return { name: 'login', query: { redirect: to.fullPath } }
  }
  // 管理员专属页：fetchMe 已缓存 is_admin，未就绪时先放行由页面接口兜底 403
  if (to.meta.requiresAdmin && auth.user && !auth.isAdmin) {
    return { name: 'home' }
  }
})

export default router
