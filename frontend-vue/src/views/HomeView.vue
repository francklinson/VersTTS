<script setup lang="ts">
import { computed } from 'vue'
import AppShell from '@/components/AppShell.vue'
import { engines, specialViews, CATEGORY_META, type EngineCategory } from '@/engines'

interface Card {
  key: string
  name: string
  description: string
  emoji: string
  gradient: string
  to: { name: string; params?: Record<string, string> }
  /** 非空时卡片是外链（独立系统），点击整页跳转不走 router */
  externalUrl?: string
}

/** 统一的首页卡片项：标准引擎 + 特殊视图 */
function toCard(e: {
  key: string
  name: string
  description: string
  emoji: string
  gradient: string
  batchModes?: string[]
}): Card {
  const special = specialViews.find((s) => s.key === e.key)
  return {
    key: e.key,
    name: e.name,
    description: e.description,
    emoji: e.emoji,
    gradient: e.gradient,
    to:
      special && special.view === 'VoiceConvertView'
        ? { name: 'voice-convert', params: { key: special.key } }
        : special
          ? { name: special.key }
          : { name: 'engine', params: { key: e.key } },
    // 外链入口（独立系统反代）：模板层用 <a> 跳转
    externalUrl: special?.external ? special.externalUrl : undefined,
  }
}

const allCards = [...engines.filter((e) => !e.hidden).map(toCard), ...specialViews.filter((e) => !e.hidden).map(toCard)]

/** 组内排序：全部按卡片名称首字母 localeCompare 升序（忽略大小写，中文按拼音） */
function sortGroup(cards: Card[]): Card[] {
  return [...cards].sort((a, b) => a.name.localeCompare(b.name, 'zh-Hans-CN', { sensitivity: 'base' }))
}

/** 按功能分组（首页布局），组内按名称首字母排序 */
const groups = computed(() => {
  const byCat = new Map<EngineCategory, Card[]>()
  for (const e of [...engines, ...specialViews]) {
    if ('hidden' in e && e.hidden) continue
    const cat = e.category ?? 'tts'
    if (!byCat.has(cat)) byCat.set(cat, [])
    byCat.get(cat)!.push(toCard(e))
  }
  for (const cards of byCat.values()) {
    const sorted = sortGroup(cards)
    cards.length = 0
    cards.push(...sorted)
  }
  // 只展示有内容的分组
  return (Object.keys(CATEGORY_META) as EngineCategory[])
    .filter((c) => byCat.has(c))
    .map((c) => ({ cat: c, ...CATEGORY_META[c], cards: byCat.get(c)! }))
})
</script>

<template>
  <AppShell>
    <div class="home fade-slide-up">
      <div class="hero">
        <div class="hero-glow"></div>
        <h1>多模型<span class="gradient-text neon-underline">语音合成</span>平台</h1>
        <div class="hero-eq" aria-hidden="true">
          <span
            v-for="i in 21"
            :key="i"
            class="eq-bar"
            :style="{
              animationDelay: `${(i % 7) * 0.13}s`,
              animationDuration: `${0.9 + (i % 4) * 0.22}s`,
            }"
          ></span>
        </div>
        <p class="hero-sub">
          聚合 <strong>{{ allCards.length }}</strong> 种 TTS / SVC / 歌曲生成 / 音频编辑引擎 · 统一任务队列调度 · SSE 实时进度
        </p>
        <div class="hero-actions">
          <router-link :to="{ name: 'speakers' }" class="btn-neon">🎙️ 管理说话人</router-link>
          <router-link :to="{ name: 'leaderboard' }" class="btn-ghost">🏆 查看天梯榜</router-link>
        </div>
      </div>

      <section v-for="g in groups" :key="g.cat" class="group">
        <div class="group-head">
          <h2 class="group-title">{{ g.label }}</h2>
          <span class="group-desc">{{ g.description }}</span>
          <span class="group-count">{{ g.cards.length }}</span>
        </div>
        <div class="grid">
          <component
            :is="c.externalUrl ? 'a' : 'router-link'"
            v-for="(c, ci) in g.cards"
            :key="c.key"
            v-bind="c.externalUrl ? { href: c.externalUrl } : { to: c.to }"
            class="card"
            :style="{
              '--card-gradient': c.gradient,
              animationDelay: `${Math.min(ci * 0.045, 0.5)}s`,
            }"
          >
            <div class="card-sheen"></div>
            <div class="emoji">{{ c.emoji }}</div>
            <div class="info">
              <h3>{{ c.name }}</h3>
              <p>{{ c.description }}</p>
            </div>
            <div class="card-arrow">→</div>
          </component>
        </div>
      </section>
    </div>
  </AppShell>
</template>

<style scoped>
.hero {
  position: relative;
  text-align: center;
  padding: 52px 0 36px;
}

.hero-glow {
  position: absolute;
  top: -30px;
  left: 50%;
  transform: translateX(-50%);
  width: 600px;
  height: 200px;
  background: radial-gradient(ellipse at center, rgba(99, 102, 241, 0.22) 0%, transparent 70%);
  filter: blur(30px);
  pointer-events: none;
}

.hero h1 {
  font-size: 2.3rem;
  font-weight: 800;
  letter-spacing: 0.01em;
  margin-bottom: 10px;
}

.hero-sub {
  font-size: 1rem;
  color: var(--text-2);
}

/* 标题下装饰性迷你均衡器 */
.hero-eq {
  display: flex;
  justify-content: center;
  align-items: flex-end;
  gap: 4px;
  height: 26px;
  margin: 18px 0 14px;
}

.eq-bar {
  width: 4px;
  height: 100%;
  border-radius: 2px;
  background: var(--accent-gradient);
  transform-origin: bottom;
  animation: eqBounce 1.1s ease-in-out infinite alternate;
}

@keyframes eqBounce {
  from {
    transform: scaleY(0.18);
    opacity: 0.45;
  }
  to {
    transform: scaleY(1);
    opacity: 0.9;
  }
}

.hero-sub strong {
  color: var(--neon-3);
}

.hero-actions {
  margin-top: 22px;
  display: flex;
  justify-content: center;
  gap: 14px;
}

.hero-actions .btn-neon,
.hero-actions .btn-ghost {
  text-decoration: none;
  display: inline-block;
}

/* ============ 功能分组 ============ */
.group {
  margin-bottom: 34px;
}

.group-head {
  display: flex;
  align-items: baseline;
  gap: 12px;
  margin-bottom: 14px;
  padding-left: 12px;
  border-left: 3px solid;
  border-image: var(--accent-gradient) 1;
}

.group-title {
  font-size: 1.12rem;
  font-weight: 700;
  color: var(--text-1);
  white-space: nowrap;
}

.group-desc {
  font-size: 0.82rem;
  color: var(--text-3);
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.group-count {
  flex-shrink: 0;
  font-size: 0.76rem;
  padding: 1px 9px;
  border-radius: 10px;
  background: rgba(99, 102, 241, 0.16);
  color: var(--indigo-text);
  font-variant-numeric: tabular-nums;
}

.grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(290px, 1fr));
  gap: 18px;
}

.card {
  position: relative;
  display: flex;
  gap: 14px;
  align-items: center;
  padding: 22px;
  background: var(--glass);
  backdrop-filter: blur(var(--glass-blur));
  -webkit-backdrop-filter: blur(var(--glass-blur));
  border: 1px solid var(--border-dim);
  border-radius: var(--radius-card);
  text-decoration: none;
  box-shadow: var(--shadow-card);
  transition: all 0.28s cubic-bezier(0.25, 0.8, 0.35, 1);
  overflow: hidden;
  /* 交错入场（依赖 .fade-slide-up 的 keyframes） */
  animation: fadeSlideUp 0.45s ease both;
}

/* hover 流光扫过 */
.card-sheen {
  position: absolute;
  inset: 0;
  background: linear-gradient(
    105deg,
    transparent 40%,
    rgba(var(--overlay-rgb), 0.06) 50%,
    transparent 60%
  );
  background-size: 220% 100%;
  opacity: 0;
  transition: opacity 0.3s;
  pointer-events: none;
}

.card:hover {
  transform: translateY(-4px);
  border-color: rgba(99, 102, 241, 0.45);
  box-shadow: 0 12px 36px rgba(0, 0, 0, 0.5), 0 0 24px rgba(99, 102, 241, 0.18);
}

.card:hover .card-sheen {
  opacity: 1;
  animation: sheen 0.9s ease;
}

.emoji {
  font-size: 1.9rem;
  width: 56px;
  height: 56px;
  display: flex;
  align-items: center;
  justify-content: center;
  background: var(--card-gradient);
  border-radius: 14px;
  flex-shrink: 0;
  box-shadow: 0 4px 14px rgba(0, 0, 0, 0.3);
}

.info {
  flex: 1;
  min-width: 0;
}

.info h3 {
  color: var(--text-1);
  font-size: 1.05rem;
  margin-bottom: 4px;
  display: flex;
  align-items: center;
  gap: 8px;
}

.info p {
  color: var(--text-2);
  font-size: 0.85rem;
  line-height: 1.45;
  overflow: hidden;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
}

.card-arrow {
  color: var(--text-3);
  font-size: 1.1rem;
  transition: all 0.25s;
  flex-shrink: 0;
}

.card:hover .card-arrow {
  color: var(--neon-3);
  transform: translateX(4px);
}

@media (max-width: 720px) {
  .group-desc {
    display: none;
  }
}
</style>
