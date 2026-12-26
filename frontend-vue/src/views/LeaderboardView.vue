<script setup lang="ts">
/**
 * TTS 天梯榜：移植旧 leaderboard.html。
 * - /leaderboard/summary 双赛道排名（random / clone）
 * - /leaderboard/records 明细缓存 + 按引擎展开试听
 */
import { ref, computed, onMounted } from 'vue'
import AppShell from '@/components/AppShell.vue'
import AudioPlayer from '@/components/AudioPlayer.vue'
import { apiJson } from '@/api/client'

interface MetricRow {
  engine: string
  name: string
  rank: number
  metrics: Record<string, number | null>
  elapsed_s: number | null
  rtf: number | null
  ok: number
  failed: number
}

interface Summary {
  generated_at?: string
  tracks: Record<'random' | 'clone', MetricRow[]>
  texts?: string[]
  sample_total?: number
  notes?: string[]
}

interface RecordItem {
  engine: string
  track: string
  text?: string
  status: string
  audio_url?: string
  mos?: { tcf?: number; utmos?: number; OVRL?: number; wer?: number }
}

const summary = ref<Summary | null>(null)
const records = ref<RecordItem[]>([])
const currentTrack = ref<'random' | 'clone'>('random')
const expandedEngine = ref<string | null>(null)
const loadError = ref('')

const metricCols = computed(() =>
  currentTrack.value === 'clone'
    ? ['TCF', 'UTMOS', 'DNSMOS-OVRL', 'NISQA', 'WER']
    : ['UTMOS', 'DNSMOS-OVRL', 'NISQA', 'WER']
)

const rows = computed(() => summary.value?.tracks?.[currentTrack.value] || [])

const METRIC_DIR: Record<string, 'up' | 'down'> = {
  UTMOS: 'up',
  'DNSMOS-OVRL': 'up',
  NISQA: 'up',
  TCF: 'up',
  WER: 'down',
}

function metricClass(v: number | null | undefined, key: string) {
  if (v === null || v === undefined) return 'na'
  const dir = METRIC_DIR[key] || 'up'
  if (dir === 'up') return v >= 2 ? 'good' : v < 1 ? 'bad' : ''
  return v <= 0.05 ? 'good' : v > 0.3 ? 'bad' : ''
}

function fmt(v: number | null | undefined, nd: number) {
  if (v === null || v === undefined) return '—'
  return v.toFixed(nd)
}

/** 展开引擎时按文本去重取样本 */
const detailCache = ref<Record<string, RecordItem[]>>({})
const details = computed(() => {
  if (!expandedEngine.value) return []
  const eng = expandedEngine.value
  if (detailCache.value[eng]) return detailCache.value[eng]
  const sub = records.value.filter(
    (r) => r.engine === eng && r.track === currentTrack.value && r.status === 'completed'
  )
  const seen = new Set<string>()
  const items = sub.filter((r) => {
    if (!r.text || seen.has(r.text)) return false
    seen.add(r.text)
    return true
  })
  detailCache.value[eng] = items
  return items
})

function toggleDetail(engine: string) {
  expandedEngine.value = expandedEngine.value === engine ? null : engine
  detailCache.value = {}
}

function switchTrack(track: 'random' | 'clone') {
  currentTrack.value = track
  expandedEngine.value = null
  detailCache.value = {}
}

onMounted(async () => {
  try {
    const [s, r] = await Promise.all([
      apiJson<Summary>('/leaderboard/summary'),
      apiJson<{ records: RecordItem[] }>('/leaderboard/records').catch(() => ({ records: [] })),
    ])
    summary.value = s
    records.value = r.records || []
  } catch (e) {
    loadError.value = e instanceof Error ? e.message : String(e)
  }
})
</script>

<template>
  <AppShell>
    <div class="lb-page fade-slide-up">
      <header class="page-header">
        <h1>🏆 <span class="gradient-text">TTS 天梯榜</span></h1>
        <p>随机生成看音质 · 克隆看相似度 + 音质</p>
      </header>

      <div v-if="loadError" class="glass-card error-box">加载失败：{{ loadError }}</div>

      <template v-if="summary">
        <div v-if="summary.notes?.length" class="glass-card notes-box">
          <strong>指标说明</strong>
          <p v-for="n in summary.notes" :key="n">• {{ n }}</p>
        </div>

        <div class="meta-line">
          <template v-if="summary.generated_at">评测时间：{{ summary.generated_at }}</template>
          <template v-if="summary.texts?.length">｜测试文本：{{ summary.texts.length }} 条纯中文</template>
          <template v-if="summary.sample_total">｜样本总数：{{ summary.sample_total }}</template>
        </div>

        <div class="track-tabs">
          <button
            class="track-tab"
            :class="{ active: currentTrack === 'random' }"
            @click="switchTrack('random')"
          >
            🎧 赛道 A：随机生成（音质）
          </button>
          <button
            class="track-tab"
            :class="{ active: currentTrack === 'clone' }"
            @click="switchTrack('clone')"
          >
            🎭 赛道 B：克隆（相似度 + 音质）
          </button>
        </div>

        <section class="glass-card board">
          <div v-if="!rows.length" class="board-empty">该赛道暂无数据</div>
          <table v-else class="rank-table">
            <thead>
              <tr>
                <th>排名</th>
                <th>引擎</th>
                <th v-for="c in metricCols" :key="c">{{ c }} {{ c === 'WER' ? '↓' : '↑' }}</th>
                <th>耗时(s)</th>
                <th>RTF</th>
                <th>成功</th>
              </tr>
            </thead>
            <tbody>
              <template v-for="r in rows" :key="r.engine">
                <tr class="rank-row" :class="{ top: r.rank <= 3 }">
                  <td>
                    <span class="rank-badge" :class="r.rank <= 3 ? `rank-${r.rank}` : 'rank-n'">
                      {{ r.rank === 1 ? '🥇' : r.rank === 2 ? '🥈' : r.rank === 3 ? '🥉' : r.rank }}
                    </span>
                  </td>
                  <td>
                    <span class="engine-cell">
                      <button class="expand-btn" @click="toggleDetail(r.engine)">
                        {{ expandedEngine === r.engine ? '▾ 收起' : '▸ 试听' }}
                      </button>
                      {{ r.name }}
                    </span>
                  </td>
                  <td
                    v-for="c in metricCols"
                    :key="c"
                    class="metric-cell"
                    :class="metricClass(r.metrics?.[c], c)"
                  >
                    {{ fmt(r.metrics?.[c], c === 'WER' ? 4 : 2) }}
                  </td>
                  <td class="metric-cell dim">{{ r.elapsed_s ?? '—' }}</td>
                  <td class="metric-cell dim">{{ r.rtf ?? '—' }}</td>
                  <td>
                    <span class="ok-badge" :class="r.failed > 0 ? 'part' : 'full'">
                      {{ r.ok }}/{{ r.ok + r.failed }}
                    </span>
                  </td>
                </tr>
                <tr v-if="expandedEngine === r.engine" class="detail-rows">
                  <td :colspan="metricCols.length + 5">
                    <div v-if="!details.length" class="detail-empty">暂无可用示例</div>
                    <div v-else class="detail-list">
                      <div v-for="(d, i) in details" :key="i" class="detail-item">
                        <div class="d-text">{{ d.text }}</div>
                        <div class="d-metrics">
                          <template v-if="currentTrack === 'clone' && d.mos?.tcf != null">
                            TCF {{ (+d.mos.tcf!).toFixed(3) }}
                          </template>
                          <template v-if="d.mos?.utmos">UTMOS {{ (+d.mos.utmos!).toFixed(2) }}</template>
                          <template v-if="d.mos?.OVRL">OVRL {{ (+d.mos.OVRL!).toFixed(2) }}</template>
                          <template v-if="d.mos?.wer != null">WER {{ (+d.mos.wer!).toFixed(3) }}</template>
                        </div>
                        <AudioPlayer
                          v-if="d.audio_url"
                          compact
                          :src="d.audio_url"
                          class="d-audio"
                        />
                      </div>
                    </div>
                  </td>
                </tr>
              </template>
            </tbody>
          </table>
        </section>
      </template>
      <div v-else-if="!loadError" class="loading">
        <span class="spinner"></span> 加载中…
      </div>
    </div>
  </AppShell>
</template>

<style scoped>
.page-header h1 {
  font-size: 1.55rem;
  margin-bottom: 4px;
}

.page-header p {
  color: var(--text-2);
  font-size: 0.92rem;
  margin-bottom: 20px;
}

.notes-box {
  padding: 16px 20px;
  margin-bottom: 16px;
  border-left: 3px solid var(--neon-2);
  font-size: 0.85rem;
  color: var(--text-2);
  line-height: 1.8;
}
.notes-box strong {
  color: var(--text-1);
}

.meta-line {
  font-size: 0.84rem;
  color: var(--text-3);
  margin-bottom: 16px;
}

.track-tabs {
  display: flex;
  gap: 10px;
  margin-bottom: 18px;
  flex-wrap: wrap;
}

.track-tab {
  padding: 10px 22px;
  border: 1px solid var(--border-mid);
  border-radius: 22px;
  cursor: pointer;
  font-size: 0.92rem;
  color: var(--text-2);
  background: rgba(var(--overlay-rgb), 0.03);
  transition: all 0.2s;
}

.track-tab:hover {
  border-color: rgba(168, 85, 247, 0.5);
  color: var(--text-1);
}

.track-tab.active {
  background: linear-gradient(135deg, #7c3aed 0%, #a855f7 60%, #22d3ee 130%);
  color: white;
  border-color: transparent;
  font-weight: 600;
  box-shadow: 0 4px 16px rgba(168, 85, 247, 0.4);
}

.board {
  padding: 10px 20px 20px;
  overflow-x: auto;
}

.board-empty {
  text-align: center;
  color: var(--text-3);
  padding: 40px 0;
}

.rank-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 0.9rem;
}

.rank-table th {
  padding: 13px 10px;
  text-align: left;
  font-weight: 600;
  white-space: nowrap;
  color: var(--neon-3);
  border-bottom: 1px solid var(--border-mid);
  font-size: 0.82rem;
  letter-spacing: 0.03em;
  text-transform: uppercase;
}

.rank-table td {
  padding: 12px 10px;
  border-bottom: 1px solid var(--border-dim);
  vertical-align: middle;
}

.rank-row:hover td {
  background: rgba(99, 102, 241, 0.05);
}

.rank-row.top td {
  background: rgba(251, 191, 36, 0.03);
}

.rank-badge {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 34px;
  height: 34px;
  border-radius: 50%;
  font-weight: 700;
}

.rank-1 {
  background: linear-gradient(135deg, #f59e0b, #fbbf24);
  box-shadow: 0 0 14px rgba(251, 191, 36, 0.5);
}
.rank-2 {
  background: linear-gradient(135deg, #94a3b8, #cbd5e1);
  box-shadow: 0 0 12px rgba(148, 163, 184, 0.4);
}
.rank-3 {
  background: linear-gradient(135deg, #b45309, #f97316);
  box-shadow: 0 0 12px rgba(249, 115, 22, 0.4);
}
.rank-n {
  background: var(--bg-3);
  color: var(--text-2);
  border: 1px solid var(--border-dim);
}

.engine-cell {
  display: flex;
  align-items: center;
  gap: 10px;
  font-weight: 600;
}

.expand-btn {
  background: none;
  border: 1px solid rgba(168, 85, 247, 0.35);
  color: var(--indigo-text);
  cursor: pointer;
  font-size: 0.78rem;
  padding: 3px 10px;
  border-radius: 6px;
  white-space: nowrap;
  transition: all 0.2s;
}
.expand-btn:hover {
  background: rgba(168, 85, 247, 0.15);
  border-color: var(--neon-2);
}

.metric-cell {
  font-variant-numeric: tabular-nums;
}
.metric-cell.good { color: var(--ok); font-weight: 600; }
.metric-cell.bad { color: var(--err); font-weight: 600; }
.metric-cell.na,
.metric-cell.dim { color: var(--text-3); }

.ok-badge {
  display: inline-block;
  padding: 3px 10px;
  border-radius: 12px;
  font-size: 0.78rem;
  font-weight: 600;
  white-space: nowrap;
}
.ok-badge.full {
  background: rgba(52, 211, 153, 0.1);
  color: var(--ok);
  border: 1px solid rgba(52, 211, 153, 0.3);
}
.ok-badge.part {
  background: rgba(251, 191, 36, 0.1);
  color: var(--warn);
  border: 1px solid rgba(251, 191, 36, 0.3);
}

.detail-rows td {
  background: rgba(99, 102, 241, 0.04);
}

.detail-empty {
  color: var(--text-3);
  padding: 14px 0;
  font-style: italic;
}

.detail-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 8px 0;
}

.detail-item {
  display: flex;
  align-items: center;
  gap: 14px;
  padding: 10px 12px;
  background: var(--bg-3);
  border: 1px solid var(--border-dim);
  border-radius: 9px;
}

.d-text {
  flex: 1;
  font-size: 0.84rem;
  color: var(--text-2);
  line-height: 1.5;
}

.d-metrics {
  font-size: 0.76rem;
  color: var(--neon-3);
  white-space: nowrap;
  font-variant-numeric: tabular-nums;
}

.d-audio {
  width: 220px;
  height: 32px;
}

.error-box {
  padding: 24px;
  color: var(--err);
}

.loading {
  text-align: center;
  color: var(--text-2);
  padding: 70px 0;
  font-size: 1.05rem;
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 10px;
}

@media (max-width: 900px) {
  .detail-item {
    flex-direction: column;
    align-items: stretch;
  }
  .d-audio {
    width: 100%;
  }
}
</style>
