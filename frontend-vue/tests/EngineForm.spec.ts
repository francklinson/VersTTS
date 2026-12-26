/**
 * EngineForm 组件测试：配置渲染 + attrChips 芯片交互（同组互斥/取消/单选映射）。
 */
import { describe, it, expect, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import EngineForm from '@/components/EngineForm.vue'
import type { EngineField } from '@/engines'
import { speakers } from '@/api/speakers'
import { jsonResponse } from './setup'

function mountForm(fields: EngineField[], model: Record<string, string> = {}) {
  return mount(EngineForm, { props: { fields, modelValue: model, 'onUpdate:modelValue': (v: any) => Object.assign(model, v) } })
}

describe('EngineForm 渲染', () => {
  it('按配置渲染各类型控件并回填 defaultValue', () => {
    const fields: EngineField[] = [
      { name: 'text', label: '文本', type: 'textarea', required: true },
      { name: 'speed', label: '语速', type: 'number', defaultValue: 1.0, min: 0.5, max: 2 },
      { name: 'lang', label: '语言', type: 'select', options: [{ value: 'zh', label: '中文' }] },
    ]
    const wrapper = mountForm(fields, {})
    expect(wrapper.find('textarea#f-text').exists()).toBe(true)
    expect((wrapper.find('input#f-speed').element as HTMLInputElement).value).toBe('1')
    expect(wrapper.find('select#f-lang').exists()).toBe(true)
  })

  it('required 字段为空时显示"此项必填"提示，输入后消失', async () => {
    const wrapper = mountForm([{ name: 'text', label: '文本', type: 'textarea', required: true }], {})
    expect(wrapper.text()).toContain('此项必填')
    await wrapper.find('textarea').setValue('你好')
    expect(wrapper.text()).not.toContain('此项必填')
  })

  it('speakers 下拉懒加载并渲染列表', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse({
      success: true,
      speakers: [
        { id: 's1', name: '张三', has_reference_text: true },
        { id: 's2', name: '李四', has_reference_text: false },
      ],
    })))
    const wrapper = mountForm([{ name: 'speaker_id', label: '说话人', type: 'speakers' }], {})
    await vi.waitFor(() => expect(speakers.value.length).toBe(2))
    await wrapper.vm.$nextTick()
    expect(wrapper.text()).toContain('张三')
    expect(wrapper.text()).toContain('李四（缺参考文本）')
    // 选中缺参考文本的说话人显示警告
    await wrapper.find('select').setValue('s2')
    expect(wrapper.text()).toContain('缺少参考文字稿')
  })
})

describe('EngineForm attrChips 交互', () => {
  const chipsField = (chipMode?: 'append' | 'single'): EngineField[] => [
    { name: '__chips_desc', label: '属性', type: 'attrChips', target: 'desc', chipMode, full: true, groups: [
      { label: '性别', options: ['男声', '女声'] },
      { label: '年龄', options: ['青年', '老年'] },
    ]},
    { name: 'desc', label: '描述', type: 'textarea' },
  ]

  it('append 模式：点击追加，同组互斥替换，逗号连接', async () => {
    const model: Record<string, string> = { desc: '' }
    const wrapper = mountForm(chipsField(), model)
    const chip = (text: string) => wrapper.findAll('button').find((b) => b.text() === text)!

    await chip('男声').trigger('click')
    expect(model.desc).toBe('男声')
    await chip('青年').trigger('click')
    expect(model.desc).toBe('男声，青年')
    // 同组互斥：男声 → 女声（替换后追加到末尾，对齐旧版行为）
    await chip('女声').trigger('click')
    expect(model.desc).toBe('青年，女声')
    // 再点已选中的取消
    await chip('女声').trigger('click')
    expect(model.desc).toBe('青年')
    // 选中态样式同步
    expect(chip('青年').classes()).toContain('selected')
  })

  it('single 模式：值直接写入目标字段，再点取消清空', async () => {
    const model: Record<string, string> = { desc: '' }
    const wrapper = mountForm(chipsField('single'), model)
    const chip = (text: string) => wrapper.findAll('button').find((b) => b.text() === text)!

    await chip('男声').trigger('click')
    expect(model.desc).toBe('男声')
    await chip('男声').trigger('click')
    expect(model.desc).toBe('')
  })

  it('single 模式带映射：显示文本转提交 tag（PilotTTS 情感）', async () => {
    const model: Record<string, string> = { desc: '' }
    const wrapper = mountForm([
      { name: '__chips_desc', label: '情感', type: 'attrChips', target: 'desc', chipMode: 'single', full: true, groups: [
        { label: '', options: ['😊 开心', '😢 悲伤'] },
      ]},
      { name: 'desc', label: '情感', type: 'text' },
    ], model)
    await wrapper.findAll('button').find((b) => b.text() === '😊 开心')!.trigger('click')
    expect(model.desc).toBe('happy')
  })

  it('tagChips：点击插入标签到目标输入框', async () => {
    const model: Record<string, string> = { text: '前' }
    const wrapper = mountForm([
      { name: '__tags_text', label: '事件', type: 'tagChips', target: 'text', full: true, tags: [
        { tag: '[笑]', label: '😊 笑' },
      ]},
      { name: 'text', label: '文本', type: 'textarea' },
    ], model)
    await wrapper.find('button.tag-chip').trigger('click')
    // jsdom 无光标信息，回退追加到末尾
    expect(model.text).toBe('前[笑]')
  })
})
