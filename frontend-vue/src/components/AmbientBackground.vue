<script setup lang="ts">
/**
 * 全局科技感环境背景（fixed 全屏，pointer-events: none，z-index: -1）：
 * - CSS 层：极光色球缓慢漂移 + 底部微光
 * - Canvas 层：星点粒子 + 近距连线（星座网络）+ 横向流动双正弦声波
 * 性能约束：粒子数随面积自适应；标签页隐藏时暂停；prefers-reduced-motion 时只绘制一帧静态画面。
 */
import { onMounted, onBeforeUnmount, ref, watch } from 'vue'
import { useThemeStore } from '@/stores/theme'

const canvasRef = ref<HTMLCanvasElement | null>(null)
const theme = useThemeStore()

/** 霓虹调色板（与 main.css --neon-* 一致），暗/亮两套 */
const PALETTES = {
  dark: ['#6366f1', '#a855f7', '#22d3ee', '#f472b6'],
  // 亮色：同色相加深加饱和，白底上保持可见
  light: ['#4f46e5', '#9333ea', '#0891b2', '#db2777'],
} as const
let PALETTE: readonly string[] = PALETTES.dark

interface Particle {
  x: number
  y: number
  vx: number
  vy: number
  r: number
  color: string
  /** 相位，用于呼吸闪烁 */
  phase: number
  twinkleSpeed: number
}

let ctx: CanvasRenderingContext2D | null = null
let particles: Particle[] = []
/** 预渲染的发光粒子贴图（避免每帧 shadowBlur） */
const sprites = new Map<string, HTMLCanvasElement>()
let raf = 0
let running = false
let width = 0
let height = 0
const LINK_DIST = 130

function makeSprite(color: string): HTMLCanvasElement {
  const size = 32
  const c = document.createElement('canvas')
  c.width = size
  c.height = size
  const g = c.getContext('2d')!
  const grad = g.createRadialGradient(size / 2, size / 2, 0, size / 2, size / 2, size / 2)
  grad.addColorStop(0, color)
  grad.addColorStop(0.25, color + 'cc')
  grad.addColorStop(1, color + '00')
  g.fillStyle = grad
  g.fillRect(0, 0, size, size)
  // 中心亮核
  g.fillStyle = '#ffffffee'
  g.beginPath()
  g.arc(size / 2, size / 2, 1.5, 0, Math.PI * 2)
  g.fill()
  return c
}

function spawnParticle(): Particle {
  const color = PALETTE[Math.floor(Math.random() * PALETTE.length)]
  return {
    x: Math.random() * width,
    y: Math.random() * height,
    vx: (Math.random() - 0.5) * 0.18,
    vy: (Math.random() - 0.5) * 0.14,
    r: 4 + Math.random() * 6,
    color,
    phase: Math.random() * Math.PI * 2,
    twinkleSpeed: 0.4 + Math.random() * 1.2,
  }
}

function resize() {
  const canvas = canvasRef.value
  if (!canvas) return
  const dpr = Math.min(window.devicePixelRatio || 1, 2)
  width = window.innerWidth
  height = window.innerHeight
  canvas.width = width * dpr
  canvas.height = height * dpr
  canvas.style.width = `${width}px`
  canvas.style.height = `${height}px`
  ctx?.setTransform(dpr, 0, 0, dpr, 0, 0)

  // 粒子数随面积自适应（约每 18000px² 一个，封顶 110）
  const target = Math.min(110, Math.round((width * height) / 18000))
  particles = Array.from({ length: target }, spawnParticle)
}

/** 流动声波：两条低透明度正弦曲线横贯屏幕（颜色跟随主题） */
function drawWaves(t: number) {
  if (!ctx) return
  const dark = PALETTE === PALETTES.dark
  const waves = [
    { amp: 26, yBase: height * 0.32, color: dark ? '99, 102, 241' : '79, 70, 229', alpha: dark ? 0.10 : 0.08, freq: 0.004, speed: 0.00045 },
    { amp: 34, yBase: height * 0.72, color: dark ? '34, 211, 238' : '8, 145, 178', alpha: dark ? 0.08 : 0.06, freq: 0.003, speed: -0.00035 },
  ]
  for (const w of waves) {
    ctx.beginPath()
    const step = 14
    for (let x = -step; x <= width + step; x += step) {
      const y =
        w.yBase +
        Math.sin(x * w.freq + t * w.speed) * w.amp +
        Math.sin(x * w.freq * 2.7 + t * w.speed * 1.6) * w.amp * 0.3
      if (x === -step) ctx.moveTo(x, y)
      else ctx.lineTo(x, y)
    }
    ctx.strokeStyle = `rgba(${w.color}, ${w.alpha})`
    ctx.lineWidth = 1.5
    ctx.stroke()
  }
}

function frame(t: number) {
  if (!ctx) return
  ctx.clearRect(0, 0, width, height)

  drawWaves(t)

  // 粒子
  for (const p of particles) {
    p.x += p.vx
    p.y += p.vy
    // 环绕
    if (p.x < -20) p.x = width + 20
    else if (p.x > width + 20) p.x = -20
    if (p.y < -20) p.y = height + 20
    else if (p.y > height + 20) p.y = -20

    const tw = 0.55 + 0.45 * Math.sin(t * 0.001 * p.twinkleSpeed + p.phase)
    if (PALETTE === PALETTES.light) {
      // 亮色主题：径向发光贴图在浅底上是一团灰雾，改画实心小圆点
      ctx.globalAlpha = 0.3 * tw
      ctx.fillStyle = p.color
      ctx.beginPath()
      ctx.arc(p.x, p.y, Math.min(p.r * 0.4, 2.2), 0, Math.PI * 2)
      ctx.fill()
      continue
    }
    const sprite = sprites.get(p.color)!
    const size = p.r * 2 * tw
    ctx.globalAlpha = 0.5 * tw + 0.1
    ctx.drawImage(sprite, p.x - size / 2, p.y - size / 2, size, size)
  }
  ctx.globalAlpha = 1

  // 近距连线
  ctx.lineWidth = 0.7
  const LINK_ALPHA = PALETTE === PALETTES.dark ? 0.14 : 0.08
  for (let i = 0; i < particles.length; i++) {
    const a = particles[i]
    for (let j = i + 1; j < particles.length; j++) {
      const b = particles[j]
      const dx = a.x - b.x
      const dy = a.y - b.y
      const d2 = dx * dx + dy * dy
      if (d2 < LINK_DIST * LINK_DIST) {
        const alpha = (1 - Math.sqrt(d2) / LINK_DIST) * LINK_ALPHA
        ctx.strokeStyle = `rgba(${PALETTE === PALETTES.dark ? '139, 160, 255' : '99, 102, 241'}, ${alpha})`
        ctx.beginPath()
        ctx.moveTo(a.x, a.y)
        ctx.lineTo(b.x, b.y)
        ctx.stroke()
      }
    }
  }

  if (running) raf = requestAnimationFrame(frame)
}

function start() {
  if (running) return
  running = true
  raf = requestAnimationFrame(frame)
}

function stop() {
  running = false
  cancelAnimationFrame(raf)
}

let onResize: () => void
let onVisibility: () => void

/** 主题切换：换调色板、重建发光贴图、粒子换色（保留位置运动） */
function applyTheme() {
  PALETTE = theme.theme === 'light' ? PALETTES.light : PALETTES.dark
  sprites.clear()
  for (const c of PALETTE) sprites.set(c, makeSprite(c))
  for (const p of particles) p.color = PALETTE[Math.floor(Math.random() * PALETTE.length)]
  // reduced-motion 下动画已停，手动补一帧
  if (!running) frame(performance.now())
}

watch(() => theme.theme, applyTheme)

onMounted(() => {
  const canvas = canvasRef.value!
  ctx = canvas.getContext('2d')
  applyTheme()
  resize()

  const reduced = window.matchMedia('(prefers-reduced-motion: reduce)').matches
  if (reduced) {
    // 静态一帧即可
    frame(0)
    return
  }

  start()
  onResize = () => resize()
  onVisibility = () => (document.hidden ? stop() : start())
  window.addEventListener('resize', onResize)
  document.addEventListener('visibilitychange', onVisibility)
})

onBeforeUnmount(() => {
  stop()
  if (onResize) window.removeEventListener('resize', onResize)
  if (onVisibility) document.removeEventListener('visibilitychange', onVisibility)
})
</script>

<template>
  <div class="ambient-bg" aria-hidden="true">
    <!-- 极光色球 -->
    <div class="orb orb-a"></div>
    <div class="orb orb-b"></div>
    <div class="orb orb-c"></div>
    <!-- 底部青色微光 -->
    <div class="bottom-glow"></div>
    <canvas ref="canvasRef"></canvas>
  </div>
</template>

<style scoped>
.ambient-bg {
  position: fixed;
  inset: 0;
  z-index: -1;
  overflow: hidden;
  pointer-events: none;
}

.orb {
  position: absolute;
  border-radius: 50%;
  filter: blur(110px);
  opacity: 0.4;
  mix-blend-mode: screen;
  animation: orbDrift 20s ease-in-out infinite alternate;
}
.orb-a {
  width: 560px;
  height: 560px;
  background: radial-gradient(circle, rgba(99, 102, 241, 0.42), transparent 65%);
  top: -200px;
  left: -140px;
}
.orb-b {
  width: 500px;
  height: 500px;
  background: radial-gradient(circle, rgba(168, 85, 247, 0.36), transparent 65%);
  bottom: -180px;
  right: -120px;
  animation-duration: 26s;
  animation-direction: alternate-reverse;
}
.orb-c {
  width: 380px;
  height: 380px;
  background: radial-gradient(circle, rgba(34, 211, 238, 0.26), transparent 65%);
  top: 42%;
  right: 12%;
  animation-duration: 16s;
}

@keyframes orbDrift {
  from {
    transform: translate(0, 0) scale(1);
  }
  to {
    transform: translate(70px, -50px) scale(1.15);
  }
}

.bottom-glow {
  position: absolute;
  left: 0;
  right: 0;
  bottom: 0;
  height: 220px;
  background: linear-gradient(to top, rgba(34, 211, 238, 0.07), transparent);
}

/* 亮色主题：screen 混合在浅底上会失效发灰，改用 multiply 并大幅减弱，避免背景雾蒙蒙 */
:global(html[data-theme='light'] .orb) {
  mix-blend-mode: multiply;
  opacity: 0.06;
}
:global(html[data-theme='light'] .bottom-glow) {
  background: linear-gradient(to top, rgba(8, 145, 178, 0.05), transparent);
}

canvas {
  display: block;
  width: 100%;
  height: 100%;
}

@media (prefers-reduced-motion: reduce) {
  .orb {
    animation: none;
  }
}
</style>
