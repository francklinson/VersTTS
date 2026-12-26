/**
 * 引擎注册表契约测试：
 * 配置驱动架构下，配置错误 = 页面渲染坏/提交字段缺失，这里是第一道防线。
 */
import { describe, it, expect } from 'vitest'
import { engines, getEngine, specialViews, getSpecialView, CATEGORY_META } from '@/engines'
import type { EngineConfig, EngineField } from '@/engines'

const FIELD_TYPES: EngineField['type'][] = [
  'textarea', 'text', 'number', 'select', 'slider', 'speakers', 'tagChips', 'attrChips',
]

describe('engines 注册表', () => {
  it('引擎数量不少于 12（配置驱动的标准引擎页）', () => {
    expect(engines.length).toBeGreaterThanOrEqual(12)
  })

  it('key 唯一（重复会导致路由 /engine/:key 歧义）', () => {
    const keys = engines.map((e) => e.key)
    expect(new Set(keys).size).toBe(keys.length)
  })

  it('key 与 specialViews.key 不冲突（首页两套卡片共用 slug 空间）', () => {
    const specialKeys = new Set(specialViews.map((v) => v.key))
    for (const e of engines) {
      expect(specialKeys.has(e.key), `引擎 ${e.key} 与特殊视图撞 slug`).toBe(false)
    }
  })

  it('getEngine 正确查表且对未知 key 返回 undefined', () => {
    expect(getEngine('voxcpm')?.key).toBe('voxcpm')
    expect(getEngine('nonexistent')).toBeUndefined()
    expect(getSpecialView('nonexistent')).toBeUndefined()
  })
})

describe.each(engines.map((e) => [e.key, e] as const))('引擎 %s 配置', (_key, engine) => {
  validateEngine(engine)
})

function validateEngine(engine: EngineConfig) {
  it('基础字段齐全（name/description/emoji/gradient/modes）', () => {
    expect(engine.name.trim()).toBeTruthy()
    expect(engine.description.trim()).toBeTruthy()
    expect(engine.emoji.trim()).toBeTruthy()
    expect(engine.gradient.trim()).toBeTruthy()
    expect(engine.modes.length).toBeGreaterThan(0)
  })

  it('模式 value 唯一且字段 name 不重复（FormData 字典会静默覆盖）', () => {
    const values = engine.modes.map((m) => m.value)
    expect(new Set(values).size).toBe(values.length)
    for (const mode of engine.modes) {
      const names = mode.fields.map((f) => f.name)
      expect(new Set(names).size, `${engine.key}/${mode.value} 字段重名`).toBe(names.length)
    }
  })

  it('所有字段类型合法且 label 非空', () => {
    for (const mode of engine.modes) {
      for (const f of mode.fields) {
        expect(FIELD_TYPES, `${engine.key}/${mode.value}/${f.name} 非法类型 ${f.type}`).toContain(f.type)
        expect(f.label.trim(), `${engine.key}/${mode.value}/${f.name} 缺 label`).toBeTruthy()
      }
    }
  })

  it('select 字段必须有 options；slider/number 有 min/max', () => {
    for (const mode of engine.modes) {
      for (const f of mode.fields) {
        if (f.type === 'select') expect(f.options?.length, `${f.name} select 缺 options`).toBeGreaterThan(0)
        if (f.type === 'slider' || f.type === 'number') {
          expect(f.min).toBeDefined()
          expect(f.max).toBeDefined()
          if (f.min !== undefined && f.max !== undefined) {
            expect(f.min, `${f.name} min>max`).toBeLessThanOrEqual(f.max)
          }
        }
      }
    }
  })

  it('speakers/attrChips/tagChips 控件配置完整', () => {
    for (const mode of engine.modes) {
      for (const f of mode.fields) {
        if (f.type === 'speakers') expect(f.name).toBeTruthy()
        if (f.type === 'attrChips') {
          expect(f.groups?.length, `${f.name} attrChips 缺 groups`).toBeGreaterThan(0)
          expect(f.target, `${f.name} attrChips 缺 target`).toBeTruthy()
        }
        if (f.type === 'tagChips') {
          expect(f.tags?.length, `${f.name} tagChips 缺 tags`).toBeGreaterThan(0)
        }
      }
    }
  })

  it('batchModes 里的模式必须真实存在于 modes（否则批量页找不到表单字段）', () => {
    const values = new Set(engine.modes.map((m) => m.value))
    for (const bm of engine.batchModes || []) {
      expect(values.has(bm), `${engine.key} batchModes 引用了不存在的模式 ${bm}`).toBe(true)
    }
  })
}

describe('specialViews', () => {
  it('每项有 key/name/emoji 与合法分类', () => {
    for (const v of specialViews) {
      expect(v.key.trim()).toBeTruthy()
      expect(v.name.trim()).toBeTruthy()
      expect(v.emoji.trim()).toBeTruthy()
      expect(Object.keys(CATEGORY_META)).toContain(v.category)
    }
  })

  it('key 唯一', () => {
    const keys = specialViews.map((v) => v.key)
    expect(new Set(keys).size).toBe(keys.length)
  })
})
