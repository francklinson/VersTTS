/**
 * 引擎注册表 —— 配置驱动的核心。
 * 新增一个引擎页 = 加一份配置，无需写任何新组件/页面。
 * 字段命名与 /tasks/submit 的 FormData 字段一一对应（task_queue.py 收集未知字段透传给 task_handlers）。
 * 契约提取自旧 frontend/pages/*.html 的 buildRequestFormData / collectParams（2026-10-08 全面迁移时核对）。
 */

export type EngineFieldType =
  | 'textarea'
  | 'text'
  | 'number'
  | 'select'
  | 'slider'
  | 'speakers' // 说话人下拉（/speakers 动态加载）
  | 'speakersMulti' // 多说话人下拉（对话类引擎：vibevoice ≤4 / mossttsd 恒 2），值按顺序合并逗号分隔
  | 'tagChips' // 点击插入标签到目标输入框光标处
  | 'attrChips' // 属性分组芯片：点击追加/单选写入目标字段

/** tagChips 的单个标签 */
export interface TagChip {
  /** 插入的标签原文（如 <|LAUGH|>） */
  tag: string
  /** 按钮显示文本（如 😂 笑声 LAUGH） */
  label: string
}

/** attrChips 的属性分组 */
export interface AttrChipGroup {
  /** 分组标题（如 性别 / 年龄） */
  label: string
  /** 组内可选项文本 */
  options: string[]
}

export interface EngineField {
  /** FormData 字段名 */
  name: string
  label: string
  type: EngineFieldType
  placeholder?: string
  /** number/slider 用 */
  min?: number
  max?: number
  step?: number
  /** select 用 */
  options?: { value: string; label: string }[]
  defaultValue?: string | number
  help?: string
  /** 表单栅格里独占一行 */
  full?: boolean
  /** 必填（text 为空时前端拦截） */
  required?: boolean
  /** 「填入示例」按钮一键填入的示例值（缺省回退 placeholder） */
  example?: string

  // ===== speakersMulti 用 =====
  /** 下拉数量（说话人数），默认 2 */
  slots?: number
  /** 各下拉的占位标签，如 ['Speaker 1 音色', 'Speaker 2 音色'] */
  slotLabels?: string[]

  // ===== 芯片类控件（tagChips / attrChips）=====
  /** tagChips：可插入的标签列表 */
  tags?: TagChip[]
  /** attrChips：属性分组 */
  groups?: AttrChipGroup[]
  /** 芯片操作的目标字段名（tagChips 默认 'text'） */
  target?: string
  /**
   * attrChips 行为：
   * - append（默认）：点击把选项追加到目标字段（逗号连接），同组互斥替换，再点取消
   * - single：单选，选中值直接写入目标字段（如情感选择），空值为清空
   */
  chipMode?: 'append' | 'single'
}

export interface EngineMode {
  /** FormData mode 字段值 */
  value: string
  label: string
  description?: string
  fields: EngineField[]
}

export interface EngineConfig {
  /** URL slug & /tasks/submit 的 model 字段 */
  key: string
  name: string
  description: string
  emoji: string
  /** 卡片渐变色（首页用） */
  gradient: string
  /** 功能分类（首页分组展示用），默认 tts */
  category?: EngineCategory
  /**
   * 使用指南（引擎页顶部"怎么用"面板的步骤/提示）。
   * 不配置则回退到 TTS 通用流程。
   */
  usage?: EngineUsage
  /**
   * 算法档案（引擎页"关于本引擎"面板）：设计思想 / 来源 / 特点 / 已知问题。
   * 不配置则不显示该面板。
   */
  profile?: EngineProfile
  modes: EngineMode[]
  /**
   * 支持批量抽卡的模式（backend/routers/batch.py 各 _batch_generate_* 核实）。
   * 未列出的引擎/模式不显示批量入口。
   */
  batchModes?: string[]
  /**
   * 临时下架：true 时首页/引擎列表不渲染该卡片（引擎页直链也隐藏）。
   * 用于上游缺陷或维护期下架，恢复时删掉该字段即可。
   */
  hidden?: boolean
}

/** 引擎页使用指南：steps 为主线流程，tips 是补充提示 */
export interface EngineUsage {
  /** 步骤列表，每步一句话 */
  steps: string[]
  /** 补充提示（可选），如适用场景、注意事项 */
  tips?: string[]
}

/** 算法档案：设计思想 / 来源 / 特点 / 已知问题（内容核实自 docs/blog-tts-overview.md 与各算法 readme） */
export interface EngineProfile {
  /** 设计思想：架构与核心思路，一两句讲清"它为什么这么做" */
  idea: string
  /** 来源：研发方 + 论文/官方仓库链接 */
  source: string
  /** 链接地址（论文/仓库），可点击 */
  sourceUrl?: string
  /** 特点：相对其他引擎的差异化能力 */
  features: string[]
  /** 已知问题：局限性、坑、实测结论 */
  issues?: string[]
}

/** TTS 引擎的通用流程（未单独配置 usage 的引擎回退到它） */
export const TTS_USAGE: EngineUsage = {
  steps: [
    '在「说话人」页录制或上传一段 10 秒以上的清晰人声，保存为音色预设',
    '回到本页选择模式，选择刚才保存的说话人',
    '输入要合成的文本，点击生成，完成后页面会自动显示音频并支持试听下载',
  ],
  tips: [
    '参考音频越干净（无噪音、无背景音乐）、文本标注越准，克隆相似度越高',
    '生成结果也在「任务列表」页可查，失败的任务可以一键重试',
  ],
}

/** 首页功能分组（引擎与特殊视图共用）。2026-11-15 起 audiocpp 并入 tts 组（用户要求合在一起展示） */
export type EngineCategory = 'tts' | 'voice' | 'music' | 'edit'

/** 共享字段构造器：各引擎配置里复用，减少重复 */
const textField = (placeholder = '请输入要转换为语音的文本...'): EngineField => ({
  name: 'text',
  label: '输入文本',
  type: 'textarea',
  placeholder,
  required: true,
})

const speakerField = (help?: string): EngineField => ({
  name: 'speaker_id',
  label: '说话人',
  type: 'speakers',
  help: help || '从说话人管理中选择的预设音色',
})

const speedField = (def = 1.0): EngineField => ({
  name: 'speed',
  label: '语速',
  type: 'number',
  defaultValue: def,
  min: 0.5,
  max: 2.0,
  step: 0.1,
})

// ==================== 共享芯片数据（提取自旧 frontend/pages/*.html，2026-10-09 核对） ====================

/** 音色设计属性芯片：性别/年龄/方言/风格/语速/语气（VoxCPM 全量） */
const VOICE_ATTR_CHIPS = [
  { label: '性别', options: ['男声', '女声'] },
  { label: '年龄', options: ['儿童', '少年', '青年', '中年', '老年'] },
  {
    label: '方言/语言',
    options: ['四川话', '粤语', '东北话', '河南话', '陕西话', '台湾话', '上海话', '闽南语', '英语'],
  },
  { label: '音色/风格', options: ['温柔的', '成熟的', '活泼的', '稳重的', '甜美的', '磁性的', '清亮的', '低沉的'] },
  { label: '语速', options: ['缓慢的', '适中的', '快速的'] },
  { label: '语气/情绪', options: ['平静地', '开心地', '严肃地', '温柔地', '激动地', '悲伤地'] },
]

/** Qwen3-TTS 音色设计芯片（无方言类，多清脆的） */
const QWEN_ATTR_CHIPS = [
  { label: '性别', options: ['男声', '女声'] },
  { label: '年龄', options: ['儿童', '少年', '青年', '中年', '老年'] },
  { label: '音色/风格', options: ['温柔的', '成熟的', '活泼的', '稳重的', '甜美的', '磁性的', '清亮的', '低沉的', '清脆的'] },
  { label: '语速', options: ['缓慢的', '适中的', '快速的'] },
  { label: '语气/情绪', options: ['平静地', '开心地', '严肃地', '温柔地', '激动地', '悲伤地'] },
]

/** CosyVoice 指令芯片（性别/年龄/风格补齐，方言为主，旧页语气值带"地"后缀） */
const COSY_ATTR_CHIPS = [
  { label: '性别', options: ['男声', '女声'] },
  { label: '年龄', options: ['儿童', '少年', '青年', '中年', '老年'] },
  { label: '音色/风格', options: ['温柔的', '成熟的', '活泼的', '稳重的', '甜美的', '磁性的', '清亮的', '低沉的'] },
  {
    label: '方言',
    options: ['粤语', '闽南语', '四川话', '东北话', '河南话', '陕西话', '山东话', '上海话', '天津话', '山西话', '宁夏话', '甘肃话', '客家话', '湖南话', '湖北话', '河北话', '安徽话', '江苏话'],
  },
  { label: '语气', options: ['开心地', '平静地', '激动地', '温柔地', '严肃地', '悲伤地'] },
  { label: '语速', options: ['缓慢地', '正常地', '快速地'] },
  { label: '音量', options: ['小声地', '大声地', '耳语地'] },
]

/**
 * CosyVoice3（CPP 版 audiocpp_cosyvoice3）instruct 指令芯片。
 * 方言/语速/音量/语气值与上游训练分布逐字对齐
 * （Fun-CosyVoice3-0.5B cosyvoice/utils/common.py instruct_list，
 *   "You are a helpful assistant." 前缀与 <|endofprompt|> 边界由服务端自动补齐）。
 * 训练列表共 17 种方言 —— 含 贵州/云南/江西话（旧 COSY_ATTR_CHIPS 没有），
 * 不含 客家/河北/安徽/江苏话；语速措辞是"尽可能慢地语速"（"地"非"的"）。
 */
const COSY3_INSTRUCT_CHIPS = [
  { label: '性别', options: ['男声', '女声'] },
  { label: '年龄', options: ['儿童', '少年', '青年', '中年', '老年'] },
  { label: '方言', options: ['请用广东话表达', '请用四川话表达', '请用上海话表达', '请用东北话表达', '请用河南话表达', '请用陕西话表达', '请用山东话表达', '请用天津话表达', '请用山西话表达', '请用湖南话表达', '请用湖北话表达', '请用闽南话表达', '请用宁夏话表达', '请用甘肃话表达', '请用贵州话表达', '请用云南话表达', '请用江西话表达'] },
  { label: '语气', options: ['请非常开心地说一句话', '请非常伤心地说一句话', '请非常生气地说一句话'] },
  { label: '语速', options: ['请用尽可能慢地语速说一句话', '请用尽可能快地语速说一句话'] },
  { label: '音量', options: ['Please say a sentence as loudly as possible', 'Please say a sentence in a very soft voice'] },
  { label: '风格', options: ['我想体验一下小猪佩奇风格，可以吗？', '你可以尝试用机器人的方式解答吗？'] },
]

/** OmniVoice 音色设计芯片（性别无"声"字、方言不同、有音调） */
const OMNI_ATTR_CHIPS = [
  { label: '性别', options: ['男', '女'] },
  { label: '年龄', options: ['儿童', '少年', '青年', '中年', '老年'] },
  { label: '音调', options: ['极低音调', '低音调', '中音调', '高音调', '极高音调', '耳语'] },
  { label: '方言', options: ['四川话', '东北话', '河南话', '陕西话', '云南话', '贵州话', '桂林话', '甘肃话', '宁夏话', '济南话', '青岛话', '石家庄话'] },
]

/** attrChips 字段构造器：目标字段的芯片组 */
const attrChipsField = (
  target: string,
  groups: { label: string; options: string[] }[],
  help?: string
): EngineField => ({
  name: `__chips_${target}`,
  label: '常用属性（点击添加）',
  type: 'attrChips',
  target,
  groups,
  full: true,
  help: help || '同类别只能选择一个，会自动替换；点击已选中的可取消',
})

/** Breeze 内联声音事件标签（中文方括号格式，插入到文本光标处） */
const breezeEventChips = (): EngineField => ({
  name: '__tags_text',
  label: '声音事件（点击插入）',
  type: 'tagChips',
  target: 'text',
  full: true,
  tags: [
    { tag: '[笑]', label: '😊 笑' },
    { tag: '[咳嗽]', label: '🤧 咳嗽' },
    { tag: '[清嗓子]', label: '💨 清嗓子' },
    { tag: '[叹气]', label: '😮‍💨 叹气' },
  ],
})

/** Ming-3.0-tts 副语言标签（英文方括号格式，14 种官方标签） */
const mingParalingChips = (): EngineField => ({
  name: '__tags_text',
  label: '副语言标签（点击插入到光标处）',
  type: 'tagChips',
  target: 'text',
  full: true,
  tags: [
    { tag: '[Laughter]', label: '😄 笑声' },
    { tag: '[Cough]', label: '🤧 咳嗽' },
    { tag: '[Sigh]', label: '😮‍💨 叹气' },
    { tag: '[Breathing]', label: '💨 呼吸' },
    { tag: '[Uhm]', label: '🗣️ 嗯…' },
    { tag: '[Surprise-ah]', label: '😲 惊讶啊' },
    { tag: '[Surprise-oh]', label: '😲 惊讶哦' },
    { tag: '[Confirmation-en]', label: '👍 应答嗯' },
    { tag: '[Question-ei]', label: '❓ 疑问诶' },
    { tag: '[Dissatisfaction-hnn]', label: '😠 不满哼' },
  ],
})


// 注：chattts / f5tts / openvoice 在正式项目中未实现（无模型权重），故不注册。
export const engines: EngineConfig[] = [
  // ==================== Breeze TTS 2 ====================
  {
    key: 'breeze',
    // 2026-11-15 下架：A/B 实测 CPP 版克隆 TCF 0.60→0.63 持平且 5.6× 提速（audiocpp_breeze）。
    // 回滚：恢复 models/Breeze-TTS 权重 + start-breeze + 去掉本 hidden，
    // 见 records/deployment_guides/retired_python_engines_20261115.md
    hidden: true,
    name: 'Breeze TTS 2',
    description: '四模式 TTS：纯文本 / 音色设计 / 克隆 / 克隆+指令（内联声音事件）',
    emoji: '🌬️',
    gradient: 'linear-gradient(135deg, #4facfe 0%, #30cfd0 100%)',
    profile: {
      idea: '1B llama backbone + 16 codebook 音频头 + mimi codec（24kHz/12.5Hz）：单模型统一承载克隆、无参考音色设计与指令控制三条链路，主打实时流式交互',
      source: 'BreezeBlue 开源（Artificial Analysis TTS 榜开源权重第一）',
      sourceUrl: 'https://github.com/breezeblue-ai/breeze-tts',
      features: [
        '音色设计：自然语言描述凭空创造音色，无需参考音频',
        'Voice Direction：克隆音色同时用指令控制语气、情绪、语速',
        '内联声音事件：中文 [笑][咳嗽][清嗓子][叹气]、英文 (laugh)(sigh) 等',
        '流式生成延迟低（官方 H100 TTFA<40ms），音质榜单第一（UTMOS 2.21）',
      ],
      issues: [
        '音色还原中等：天梯榜实测 TCF 0.600（12 引擎第 10），低于 IndexTTS（0.818）',
        '采样种子方差大，同一输入多次生成音色相似度波动明显，建议固定 seed 复现',
        '短句克隆时音色易向模型先验漂移，长句表现更稳',
        '权重为研究/非商业许可，不可用于生产商用',
      ],
    },
    usage: {
      steps: [
        '纯文本：直接输入文本生成（不选参考与描述）',
        '音色设计：用属性芯片或手写描述创造全新音色（描述语言与文本语言一致）',
        '声音克隆：选择说话人 → 输入文本 → 生成',
        '克隆+指令：选择说话人后，再用一句指令微调语气语速（如"缓慢而严肃地说"）',
      ],
      tips: [
        '中文声音事件用方括号 [笑][叹气]，英文用圆括号 (laugh)(sigh)',
        '音色设计与指令模式的 CFG 强度默认 4（官方推荐），克隆/纯文本固定为 1',
        '留空 Seed 随机生成；想复现或抽卡，固定同一 Seed',
      ],
    },
    modes: [
      {
        value: 'tts_plain',
        label: '纯文本合成',
        fields: [
          textField(),
          breezeEventChips(),
          { name: 'seed', label: 'Seed', type: 'text', placeholder: '留空随机，填写可复现' },
        ],
      },
      {
        value: 'voice_design',
        label: '音色设计',
        description: '自然语言描述凭空创造音色，无需参考音频',
        fields: [
          textField(),
          breezeEventChips(),
          attrChipsField('voice_design_prompt', VOICE_ATTR_CHIPS),
          { name: 'voice_design_prompt', label: '音色描述', type: 'textarea', placeholder: '如：一位温柔自信的年轻女性，声音清晰，语气亲切', full: true, required: true },
          { name: 'cfg_scale', label: 'CFG 强度', type: 'number', defaultValue: 4, min: 1, max: 10, step: 1, help: '指令跟随强度，官方推荐 4' },
          { name: 'seed', label: 'Seed', type: 'text', placeholder: '留空随机，填写可复现' },
        ],
      },
      {
        value: 'voice_clone',
        label: '声音克隆',
        fields: [
          textField(),
          breezeEventChips(),
          speakerField('克隆说话人（需带精确参考文字稿）'),
          { name: 'seed', label: 'Seed', type: 'text', placeholder: '留空随机，填写可复现' },
        ],
      },
      {
        value: 'voice_direction',
        label: '克隆+指令',
        description: '保留参考音色，用指令控制语气、情绪、语速',
        fields: [
          textField(),
          breezeEventChips(),
          speakerField('克隆说话人（需带精确参考文字稿）'),
          attrChipsField('control_prompt', VOICE_ATTR_CHIPS, '追加语气/情绪/语速芯片到指令'),
          { name: 'control_prompt', label: '语气指令', type: 'textarea', placeholder: '如：用克制、严肃的语气，缓慢地说', full: true, required: true },
          { name: 'cfg_scale', label: 'CFG 强度', type: 'number', defaultValue: 4, min: 1, max: 10, step: 1, help: '指令跟随强度，官方推荐 4' },
          { name: 'seed', label: 'Seed', type: 'text', placeholder: '留空随机，填写可复现' },
        ],
      },
    ],
    batchModes: ['tts_plain', 'voice_design', 'voice_clone', 'voice_direction'],
  },

  // ==================== Faster CosyVoice ====================
  {
    key: 'fcosyvoice',
    // 2026-12-12 下架：只有零样本克隆一种模式，功能被 audiocpp_cosyvoice3 完全覆盖
    // （后者新增方言/指令芯片与 instruct 模板，质量第一梯队 RTF 0.12）；
    // 且 17GB 显存门槛导致天梯榜长期缺席。回滚：start-fcosyvoice + 去掉本 hidden，
    // 见 records/deployment_guides/retired_python_engines_20261212.md
    hidden: true,
    name: 'Faster CosyVoice',
    description: 'vLLM 加速 CosyVoice3 零样本克隆（投机解码，实时率 8-17 倍）',
    emoji: '🚀',
    gradient: 'linear-gradient(135deg, #fa709a 0%, #fee140 100%)',
    profile: {
      idea: 'CosyVoice3 的 LLM 部分跑在 vLLM 上（作者 fork 的 vLLM + DSpark 小模型投机解码），DiT/声码器用 FlashInfer 加速并 packed batching：把自回归 TTS 当 LLM 推理服务来做，换取高吞吐低延迟流式输出',
      source: 'yuekai（阿里 CosyVoice 团队成员）开源 faster-cosyvoice',
      sourceUrl: 'https://github.com/yuekai/faster-cosyvoice',
      features: [
        '零样本克隆：3-30 秒参考音频 + 精确文字稿即可复刻音色',
        '实时率极高：本机实测 RTFx 8-17（生成比音频时长快一个数量级）',
        '高并发：vLLM continuous batching，4 并发流式 TTFB ~320ms',
        '24kHz 输出，支持固定 seed 复现与批量抽卡',
      ],
      issues: [
        '只有零样本克隆一种模式：无 instruct 指令控制、无 cross_lingual（这些用原生 CosyVoice 页）',
        '懒加载：空闲 15 分钟自动卸载释放整卡显存，长时间未用后的第一次请求需等 ~60-150s 冷启动',
        '声音注册表（/v1/audio/voices）是内存缓存，服务重启即失，本平台每次请求内联传参考音频',
        '输出固定 24kHz 单声道 WAV',
      ],
    },
    usage: {
      steps: [
        '在「说话人」页录制或上传一段 10 秒以上的清晰人声，并填写精确的参考文字稿',
        '回到本页选择说话人，输入要合成的文本',
        '点击生成；留空 Seed 随机，固定 Seed 可复现',
      ],
      tips: [
        '参考文字稿与音频内容必须逐字一致（含标点），不一致会明显劣化克隆相似度',
        '长文本生成速度优势更明显（RTFx 8+），适合批量配音场景',
        '与原生 CosyVoice 的区别：本页是 vLLM 加速版，只做克隆；需要指令控制/方言请用 CosyVoice 页',
      ],
    },
    modes: [
      {
        value: 'voice_clone',
        label: '零样本克隆',
        fields: [
          textField(),
          speakerField('克隆说话人（需带精确参考文字稿）'),
          { name: 'seed', label: 'Seed', type: 'text', placeholder: '留空随机，填写可复现' },
        ],
      },
    ],
    batchModes: ['voice_clone'],
  },

  // ==================== Ming-3.0-tts ====================
  {
    key: 'mingtts',
    // 2026-11-15 下架：A/B 实测 CPP 版随机赛道 UTMOS 2.33→2.79 提升且 6.1× 提速（audiocpp_ming3）；
    // Python 版克隆赛道 TCF 更优（0.71 vs 0.59），若克隆需求回滚此引擎。
    // 回滚：恢复 models/Ming-3.0-tts-0.5B 权重 + start-mingtts + 去掉本 hidden，
    // 见 records/deployment_guides/retired_python_engines_20261115.md
    hidden: true,
    name: 'Ming-3.0-TTS',
    description: '蚂蚁 0.5B 七模式 TTS：克隆/音色设计/指令/情感/方言/内置音色（44.1kHz）',
    emoji: '🔊',
    gradient: 'linear-gradient(135deg, #667eea 0%, #764ba2 100%)',
    profile: {
      idea: 'Qwen2.5-0.5B 主干 + DiT 音频头（ditar）+ AudioVAE 音频 tokenizer（44.1kHz）+ CAM++ 说话人编码器：单模型统一承载克隆、无参考音色设计、自然语言指令与结构化属性控制',
      source: '蚂蚁百玲 inclusionAI 开源（MIT 许可）',
      sourceUrl: 'https://github.com/inclusionAI/Ming-3.0-tts',
      features: [
        '14 种副语言内联标签：[Laughter][Cough][Sigh][Breathing][Uhm] 等，在文本任意位置触发笑声、叹气等副语言事件',
        '川渝方言 / 粤语两种方言模式（结构化控制，非指令猜测）',
        '内置付费级音色：灵小柔、灵小安、US_Emma、UK_George 等官方调优音色',
        '情感控制：高兴/悲伤/愤怒/恐惧/厌恶/惊讶/中性；基础属性：语速/音调/音量',
        'MIT 许可，可商用（本仓库引擎里最宽松的许可之一）',
      ],
      issues: [
        '懒加载：首次请求需等 ~60s 模型加载（峰值 ~5.5GB 显存），空闲 15 分钟自动卸载',
        '生成速度中等：约 10-12 token/s，长文本耗时可观（自动分句）',
        '克隆需精确文字稿（与参考音频逐字一致）；文字稿缺失的说话人不可用',
        '方言仅川渝、粤语两种；副语言标签建议少用（每句 1-2 个效果最佳）',
      ],
    },
    usage: {
      steps: [
        '克隆：选择说话人（需带精确参考文字稿）→ 输入文本 → 生成',
        '音色设计：用属性芯片或手写描述凭空创造音色（无需参考音频）',
        '内置音色：下拉选择官方调优音色（灵小柔/US_Emma 等），即选即用',
        '文本中可点击插入 [Laughter] 等副语言标签，在对应位置产生笑声、叹气',
      ],
      tips: [
        '副语言标签是英文方括号格式 [Laughter]，写在文本里想要触发事件的位置',
        '情感/方言/基础属性为结构化下拉选择，不需要写成自然语言',
        '留空 Seed 随机生成；想复现或抽卡，固定同一 Seed',
      ],
    },
    modes: [
      {
        value: 'tts',
        label: '声音克隆',
        fields: [
          textField(),
          mingParalingChips(),
          speakerField('克隆说话人（需带精确参考文字稿）'),
          { name: 'seed', label: 'Seed', type: 'text', placeholder: '留空随机，填写可复现' },
        ],
      },
      {
        value: 'voice_design',
        label: '音色设计',
        description: '自然语言描述凭空创造音色，无需参考音频',
        fields: [
          textField(),
          mingParalingChips(),
          attrChipsField('voice_design_prompt', VOICE_ATTR_CHIPS),
          { name: 'voice_design_prompt', label: '音色描述', type: 'textarea', placeholder: '如：一位温柔自信的年轻女性，声音清晰，语气亲切', full: true, required: true },
          { name: 'seed', label: 'Seed', type: 'text', placeholder: '留空随机，填写可复现' },
        ],
      },
      {
        value: 'freeform',
        label: '自然语言指令',
        description: '用一句自然语言控制语气、情绪、语速等',
        fields: [
          textField(),
          mingParalingChips(),
          attrChipsField('control_prompt', VOICE_ATTR_CHIPS, '追加语气/情绪/语速芯片到指令'),
          { name: 'control_prompt', label: '指令', type: 'textarea', placeholder: '如：用兴奋的语气快速地说，像在宣布一个好消息', full: true, required: true },
          { name: 'seed', label: 'Seed', type: 'text', placeholder: '留空随机，填写可复现' },
        ],
      },
      {
        value: 'ip',
        label: '内置音色',
        description: '官方调优的付费级音色，即选即用',
        fields: [
          textField(),
          mingParalingChips(),
          {
            name: 'ip', label: '内置音色', type: 'select',
            options: [
              { value: '灵小柔', label: '灵小柔 · 女声客服（清亮甜美）' },
              { value: '灵小安', label: '灵小安 · 少女助手（萌系活力）' },
              { value: '灵语汐', label: '灵语汐 · 调皮妹妹（清脆明亮）' },
              { value: '灵小萌', label: '灵小萌 · 有声书旁白（干练元气）' },
              { value: '灵小雅', label: '灵小雅 · 新闻播报（甜美清晰）' },
              { value: '花小呗', label: '花小呗 · 客服童声（幼态活泼）' },
              { value: '灵小月', label: '灵小月 · 邻家女孩（元气感染）' },
              { value: '灵朵儿', label: '灵朵儿 · 情感电台（温润治愈）' },
              { value: '灵小锋', label: '灵小锋 · 温暖男友（磁性笃定）' },
              { value: '灵小川', label: '灵小川 · 电台主播（醇厚深情）' },
              { value: '灵小甄', label: '灵小甄 · 带货主播（快节奏推荐感）' },
              { value: '灵小知', label: '灵小知 · 广告配音（铿锵说服）' },
              { value: 'US_Emma', label: 'US_Emma · 英语女声' },
              { value: 'UK_George', label: 'UK_George · 英语男声' },
              { value: 'UK_Charlotte', label: 'UK_Charlotte · 英语女声' },
            ],
            defaultValue: '灵小柔', full: true,
          },
          { name: 'seed', label: 'Seed', type: 'text', placeholder: '留空随机，填写可复现' },
        ],
      },
      {
        value: 'emotion',
        label: '情感控制',
        fields: [
          textField(),
          mingParalingChips(),
          {
            name: 'emotion', label: '情感', type: 'select',
            options: [
              { value: '中性', label: '😐 中性' },
              { value: '高兴', label: '😊 高兴' },
              { value: '悲伤', label: '😢 悲伤' },
              { value: '愤怒', label: '😠 愤怒' },
              { value: '恐惧', label: '😱 恐惧' },
              { value: '厌恶', label: '🤢 厌恶' },
              { value: '惊讶', label: '😲 惊讶' },
            ],
            defaultValue: '中性',
          },
          { name: 'seed', label: 'Seed', type: 'text', placeholder: '留空随机，填写可复现' },
        ],
      },
      {
        value: 'dialect',
        label: '方言',
        description: '川渝方言 / 粤语（结构化控制，非指令猜测）',
        fields: [
          textField(),
          mingParalingChips(),
          {
            name: 'dialect', label: '方言', type: 'select',
            options: [
              { value: 'cantonese', label: '🇭🇰 粤语' },
              { value: 'chuanyu', label: '🌶️ 川渝方言' },
            ],
            defaultValue: 'cantonese',
          },
          { name: 'seed', label: 'Seed', type: 'text', placeholder: '留空随机，填写可复现' },
        ],
      },
      {
        value: 'basic',
        label: '基础属性',
        description: '语速 / 音调 / 音量结构化控制',
        fields: [
          textField(),
          mingParalingChips(),
          {
            name: 'speed_attribute', label: '语速', type: 'select',
            options: [
              { value: '中速', label: '中速' },
              { value: '慢速', label: '慢速' },
              { value: '快速', label: '快速' },
            ],
            defaultValue: '中速',
          },
          {
            name: 'pitch', label: '音调', type: 'select',
            options: [
              { value: '中', label: '中' },
              { value: '低', label: '低' },
              { value: '高', label: '高' },
            ],
            defaultValue: '中',
          },
          {
            name: 'volume', label: '音量', type: 'select',
            options: [
              { value: '中', label: '中' },
              { value: '低', label: '低' },
              { value: '高', label: '高' },
            ],
            defaultValue: '中',
          },
          { name: 'seed', label: 'Seed', type: 'text', placeholder: '留空随机，填写可复现' },
        ],
      },
    ],
    batchModes: ['tts', 'voice_design', 'freeform', 'emotion', 'dialect', 'ip', 'basic'],
  },

  // ==================== Drama 3 ====================
  {
    key: 'drama3',
    // 2026-12-05 下架：天梯榜从未成功参赛（双卡门槛全失败），由 audiocpp_drama3 替代。
    // 回滚：恢复 models/hf_cache/hub/models--fishaudio--drama-3-int4 + start-drama3 + 去掉本 hidden
    hidden: true,
    name: 'Drama 3',
    description: 'Fish Audio 35B MoE 多角色 TTS（80+ 语言，零样本克隆）',
    emoji: '🐟',
    gradient: 'linear-gradient(135deg, #43e97b 0%, #38f9d7 100%)',
    profile: {
      idea: '35B MoE 文本骨干（3B active，混合全注意力+线性注意力）+ Codebook-MTP 因果音频解码器（10 codebooks）：面向长篇多角色内容设计的旗舰 TTS，int4 量化后 20.8GB 显存可跑',
      source: 'Fish Audio 开源（Fish Audio Community License，非商用）',
      sourceUrl: 'https://huggingface.co/fishaudio/drama-3-int4',
      features: [
        '80+ 语言高质量合成，长文本自动分块',
        '零样本克隆：一段参考音频+精确文字稿即可复刻音色',
        '支持 [sighs] [laughs] 等点标签控制情绪事件（写入文本对应位置）',
        'SGLang-Omni 服务化：continuous batching，支持高并发流式',
      ],
      issues: [
        '懒加载：需要两张空闲卡（engine ~21GB + 辅助 ~9GB），空闲 15 分钟自动卸载；长时间未用后的第一次请求需等 3-8 分钟冷启动',
        '参考音频上限 60 秒，超时服务端直接 400 拒绝',
        '服务端当前仅支持 speaker 0：多说话人对话编排（<|speaker:N|> 标签）暂不可用',
        '权重为 Fish Audio Community License，仅限非商用',
      ],
    },
    usage: {
      steps: [
        '纯文本：直接输入文本生成（内置音色）',
        '声音克隆：选择说话人（需带精确参考文字稿）→ 输入文本 → 生成',
        '文本中可插入 [laughs] [sighs] 等点标签，在对应位置产生情绪事件',
      ],
      tips: [
        '克隆音色时参考文字稿与音频内容必须逐字一致（含标点）',
        '首次请求冷启动慢（3-8 分钟），期间任务显示"生成中"属正常',
        '留空 Seed 随机生成；固定 Seed 可复现或批量抽卡',
      ],
    },
    modes: [
      {
        value: 'tts_plain',
        label: '纯文本合成',
        fields: [
          textField(),
          { name: 'temperature', label: 'Temperature', type: 'number', defaultValue: 1.0, min: 0.1, max: 2.0, step: 0.1, help: '采样温度（官方默认 1.0）' },
          { name: 'seed', label: 'Seed', type: 'text', placeholder: '留空随机，填写可复现' },
        ],
      },
      {
        value: 'voice_clone',
        label: '声音克隆',
        fields: [
          textField(),
          speakerField('克隆说话人（需带精确参考文字稿）'),
          { name: 'temperature', label: 'Temperature', type: 'number', defaultValue: 1.0, min: 0.1, max: 2.0, step: 0.1, help: '采样温度（官方默认 1.0）' },
          { name: 'seed', label: 'Seed', type: 'text', placeholder: '留空随机，填写可复现' },
        ],
      },
    ],
    batchModes: ['tts_plain', 'voice_clone'],
  },

  // ==================== Higgs TTS 3 ====================
  {
    key: 'higgs',
    // 2026-12-05 下架：从未参赛（Boson 非商用许可），由 audiocpp_higgs 替代。
    // 回滚：恢复 models/Higgs-TTS-3 + start-higgs + 去掉本 hidden（需先重建 envs/sglang-omni venv）
    hidden: true,
    name: 'Higgs TTS 3',
    description: 'Boson AI 4B 多语言 TTS（102 语言，行内情绪/风格/音效控制）',
    emoji: '🌊',
    gradient: 'linear-gradient(135deg, #667eea 0%, #764ba2 100%)',
    profile: {
      idea: '4B Qwen3 自回归 backbone + Higgs Tokenizer v2（8 codebook @25fps，delay pattern）：主打高保真多语言与细粒度行内控制，CEkura TTS 榜读准率 100% 并列第一、自然度 4.54 全场最高',
      source: 'Boson AI 开源（Research and Non-Commercial License，非商用）',
      sourceUrl: 'https://huggingface.co/bosonai/Higgs-TTS-3-4B',
      features: [
        '102 语言高质量合成（中文在第一档 WER/CER<5），24kHz 输出',
        '行内控制 token：<|emotion:elation|> 等 21 种情绪可插句中任意位置',
        '风格与音效：<|style:singing|> 3 种风格、<|sfx:cough|> 9 种音效（需紧跟拟声词）',
        '韵律控制：speed/pitch/pause/expressive 各档位 token',
        '零样本克隆：一段参考音频即可（提供转写进一步提升保真度，转写可选不强制）',
      ],
      issues: [
        '懒加载：需要一张 ≥21GB 空闲卡；首次冷启动 ~13 分钟（triton autotune + CUDA graph capture），缓存就位后 ~2 分钟；空闲 15 分钟自动卸载',
        '克隆参考音频建议 ≤10 秒，超长截断',
        '权重为 Boson Research and Non-Commercial License，仅限研究与非商用',
      ],
    },
    usage: {
      steps: [
        '纯文本：直接输入文本生成（随机音色）',
        '情绪控制：在文本中插入 <|emotion:elation|> 等控制 token，或用控制模式选预设情绪',
        '声音克隆：选择说话人 → 输入文本 → 生成',
      ],
      tips: [
        '控制 token 语法 <|category:value|>，可插在句中任意位置影响后续音频',
        '音效 token 后需紧跟拟声词文本，如 <|sfx:cough|>咳咳',
        '首次请求冷启动慢（首次 ~13 分钟），期间任务显示"生成中"属正常',
        '留空 Seed 随机生成；固定 Seed 可复现或批量抽卡',
      ],
    },
    modes: [
      {
        value: 'tts_plain',
        label: '纯文本合成',
        fields: [
          textField(),
          { name: 'temperature', label: 'Temperature', type: 'number', defaultValue: 0.7, min: 0.1, max: 2.0, step: 0.1, help: '采样温度（官方默认 0.7）' },
          { name: 'top_p', label: 'Top-P', type: 'number', defaultValue: 0.95, min: 0.1, max: 1.0, step: 0.05, help: '核采样（官方默认 0.95）' },
          { name: 'seed', label: 'Seed', type: 'text', placeholder: '留空随机，填写可复现' },
        ],
      },
      {
        value: 'control',
        label: '情绪控制',
        description: '行内控制 token（自动拼入文本）',
        fields: [
          textField('请输入要合成的文本，下方选择的情绪将作为前缀控制 token 拼入...'),
          {
            name: 'emotion', label: '情绪', type: 'select',
            options: [
              { value: '', label: '无（不插控制 token）' },
              { value: '<|emotion:elation|>', label: '😊 欢欣鼓舞 elation' },
              { value: '<|emotion:joy|>', label: '😄 快乐 joy' },
              { value: '<|emotion:amusement|>', label: '🤣 有趣 amusement' },
              { value: '<|emotion:affection|>', label: '🥰 深情 affection' },
              { value: '<|emotion:serenity|>', label: '🙂 宁静 serenity' },
              { value: '<|emotion:surprise|>', label: '😲 惊讶 surprise' },
              { value: '<|emotion:confusion|>', label: '🤔 困惑 confusion' },
              { value: '<|emotion:anger|>', label: '😠 愤怒 anger' },
              { value: '<|emotion:disgust|>', label: '🤢 厌恶 disgust' },
              { value: '<|emotion:fear|>', label: '😱 恐惧 fear' },
              { value: '<|emotion:sadness|>', label: '😢 悲伤 sadness' },
              { value: '<|emotion:remorse|>', label: '😔 懊悔 remorse' },
              { value: '<|emotion:fatigue|>', label: '😩 疲惫 fatigue' },
              { value: '<|emotion:whispering_emotion|>', label: '🤫 悄声 whispering' },
            ],
            defaultValue: '',
            help: '作为前缀拼在文本开头（<|category:value|> 语法，也可手动写在文本任意位置）',
          },
          {
            name: 'style', label: '风格', type: 'select',
            options: [
              { value: '', label: '无' },
              { value: '<|style:singing|>', label: '🎤 唱歌 singing' },
              { value: '<|style:shouting|>', label: '📢 喊叫 shouting' },
              { value: '<|style:whispering|>', label: '🤫 耳语 whispering' },
            ],
            defaultValue: '',
          },
          {
            name: 'prosody', label: '韵律', type: 'select',
            options: [
              { value: '', label: '无' },
              { value: '<|prosody:speed_slow|>', label: '🐢 语速慢 speed_slow' },
              { value: '<|prosody:speed_very_slow|>', label: '🐌 语速很慢 speed_very_slow' },
              { value: '<|prosody:speed_fast|>', label: '🐇 语速快 speed_fast' },
              { value: '<|prosody:speed_very_fast|>', label: '⚡ 语速很快 speed_very_fast' },
              { value: '<|prosody:pitch_low|>', label: '⬇️ 音调低 pitch_low' },
              { value: '<|prosody:pitch_high|>', label: '⬆️ 音调高 pitch_high' },
              { value: '<|prosody:pause|>', label: '⏸️ 停顿 pause' },
              { value: '<|prosody:long_pause|>', label: '⏸️⏸️ 长停顿 long_pause' },
              { value: '<|prosody:expressive_high|>', label: '🎭 表现力强 expressive_high' },
              { value: '<|prosody:expressive_low|>', label: '🗿 表现力弱 expressive_low' },
            ],
            defaultValue: '',
          },
          { name: 'token_text', label: '补充控制 token', type: 'text', placeholder: '可选：手动追加的行内 token，如 <|sfx:cough|>（将拼在所选情绪/风格之后）', full: true },
          { name: 'temperature', label: 'Temperature', type: 'number', defaultValue: 0.7, min: 0.1, max: 2.0, step: 0.1 },
          { name: 'seed', label: 'Seed', type: 'text', placeholder: '留空随机，填写可复现' },
        ],
      },
      {
        value: 'voice_clone',
        label: '声音克隆',
        fields: [
          textField(),
          speakerField('克隆说话人（带参考音频；参考文字稿可选，提供则提升保真度）'),
          { name: 'temperature', label: 'Temperature', type: 'number', defaultValue: 0.7, min: 0.1, max: 2.0, step: 0.1 },
          { name: 'top_p', label: 'Top-P', type: 'number', defaultValue: 0.95, min: 0.1, max: 1.0, step: 0.05 },
          { name: 'seed', label: 'Seed', type: 'text', placeholder: '留空随机，填写可复现' },
        ],
      },
    ],
    batchModes: ['tts_plain', 'voice_clone'],
  },

  // ==================== Hojo-TTS-Light V2 ====================
  {
    key: 'hojo',
    // 2026-12-21 下架：实测效果一般般（克隆 SIM 0.725 低于主力引擎）。
    // 回滚：恢复 models/Hojo-TTS-Light-V2 权重 + envs/hojo-tts venv + services/hojo_service.py
    // + 去掉本 hidden，见 records/deployment_guides/hojo-tts-light-v2-deployment.md
    hidden: true,
    name: 'Hojo V2',
    description: '157M 轻量克隆 · 纯 CPU 近实时（不占 GPU）',
    emoji: '🪶',
    gradient: 'linear-gradient(135deg, #a8edea 0%, #fed6e3 100%)',
    profile: {
      idea: '157M 剪枝 Qwen3 LM（86.5M）+ Flow Matching DiT 头（70.5M），连续 VAE 帧级自回归 + 1 步蒸馏 CFG 融合：唯一在纯 CPU 上接近实时的中文零样本 TTS（Xeon RTF 0.71），Seed-ZH CER 1.13%',
      source: 'OPPO + 复旦开源（Apache 2.0，可商用）',
      sourceUrl: 'https://huggingface.co/HojoAI/Hojo-TTS-Light-V2',
      features: [
        '纯 CPU 推理不占 GPU 显存——平台唯一无 GPU 部署位 TTS，与其他 23 种 GPU 引擎互补',
        '零样本克隆：3 秒级参考音频即可，无需参考文字稿',
        '1 步蒸馏版中文可懂度 CER 1.13%（优于教师 10 步版 1.19%），长句收尾稳定（Stop-Aware RL 后训练）',
        '普通话 + 英语，24kHz 输出',
      ],
      issues: [
        '克隆相似度 SIM 0.725，低于 GPU 主力克隆引擎（可懂度优先、音色次之的端侧取舍）',
        '仅普通话 + 英语，无方言/情感/指令控制维度',
        'CPU 推理 RTF~0.7：生成 10 秒音频约需 7 秒，慢于 GPU 引擎但快于实时',
      ],
    },
    usage: {
      steps: [
        '声音克隆：输入文本 → 生成（不选说话人则用平台默认音色男声1）',
      ],
      tips: [
        '本引擎跑在 CPU 上，不与其他 GPU 引擎抢显存；生成中任务显示"生成中"属正常',
        '首条任务含 ~10-30 秒模型加载，之后常驻内存',
        '留空 Seed 随机生成；固定 Seed 可复现',
      ],
    },
    modes: [
      {
        value: 'voice_clone',
        label: '声音克隆',
        fields: [
          textField(),
          speakerField('克隆说话人（可选，不选则用平台默认音色男声1）'),
          { name: 'cfg_strength', label: 'CFG 强度', type: 'number', defaultValue: 2.0, min: 0, max: 5, step: 0.5, help: '蒸馏版内置引导强度（官方默认 2.0）' },
          { name: 'seed', label: 'Seed', type: 'text', placeholder: '留空随机，填写可复现' },
        ],
      },
    ],
    batchModes: ['voice_clone'],
  },

  // ==================== dots.tts ====================
  {
    key: 'dotstts',
    name: 'dots.tts',
    description: '零样本克隆 + 指令控制（[laughter] 等内联标签）',
    emoji: '✨',
    gradient: 'linear-gradient(135deg, #f093fb 0%, #f5576c 100%)',
    profile: {
      idea: '连续自回归 + Flow Matching 流匹配解码：文本与音频按调度交错生成，兼顾生成质量与流式能力',
      source: 'dots.（红点小组）开源，模型 dots.tts-soar',
      sourceUrl: 'https://github.com/dotslashai/dots.tts',
      features: [
        '零样本声音克隆，主打高质量中文合成',
        '支持流式分块输出（双流式变体），适合实时场景',
        '指令模式可用一句话定制语气风格',
      ],
      issues: [
        '指令（instruct）模式对长正文支持弱，实测长文本相似度骤降——指令模式建议只用于短文本',
        '指令与正文需用中文逗号分隔，平台已自动处理',
      ],
    },
    usage: {
      steps: [
        '声音克隆：选择说话人音色 → 输入文本 → 生成',
        '指令控制：输入文本 + 一句指令（如"用温柔的语气说"），无需参考音频即可定制风格',
      ],
      tips: ['文本中可直接写入 [laughter]、[breath] 等内联标签控制笑声、呼吸等细节'],
    },
    modes: [
      {
        value: 'voice_clone',
        label: '声音克隆',
        fields: [textField(), speakerField()],
      },
      {
        value: 'instruct',
        label: '指令控制',
        description: '指令文本由 instruction_tts 模板前缀承载，与 VoxCPM 同构',
        fields: [
          textField(),
          attrChipsField('instruct_text', VOICE_ATTR_CHIPS),
          { name: 'instruct_text', label: '指令文本', type: 'textarea', placeholder: '如：用温柔的语气说', full: true },
        ],
      },
    ],
    batchModes: ['voice_clone', 'instruct'],
  },

  // ==================== FishSpeech ====================
  {
    key: 'fishspeech',
    name: 'FishSpeech',
    description: '零样本语音克隆，随机音色模式，支持情感标签内联',
    emoji: '🐟',
    gradient: 'linear-gradient(135deg, #4facfe 0%, #00f2fe 100%)',
    profile: {
      idea: 'Dual-AR 双自回归架构：语义层与声学层并行建模，配合 DAC 分层量化解码，多语言下保持高自然度',
      source: 'Fish Audio（OpenAudio 系列）开源',
      sourceUrl: 'https://github.com/fishaudio/fish-speech',
      features: [
        '多语言支持、零样本声音克隆',
        '随机音色模式无需参考音频，适合批量生成后挑选',
        '支持情感标签内联控制语气起伏',
      ],
    },
    usage: {
      steps: [
        '声音克隆：选择说话人音色 → 输入文本 → 生成',
        '随机音色：不选任何参考，模型随机抽取一个音色，适合批量生成后从中挑选',
      ],
      tips: ['情感标签可内联在文本中控制语气起伏'],
    },
    modes: [
      {
        value: 'voice_clone',
        label: '声音克隆',
        fields: [textField(), speakerField()],
      },
      {
        value: 'voice_design',
        label: '随机音色',
        description: '无需描述参数，由模型随机生成音色',
        fields: [textField()],
      },
    ],
    batchModes: ['voice_clone'],
  },
  // 注：FishSpeech 采样参数 temperature/top_p/repetition_penalty 后端端点未声明，由后端默认值生效（旧前端控件仅为展示），此处不配置以免误导用户

  // ==================== IndexTTS ====================
  {
    key: 'indextts',
    name: 'IndexTTS',
    description: '情感可控的语音克隆',
    emoji: '🎯',
    gradient: 'linear-gradient(135deg, #43e97b 0%, #38f9d7 100%)',
    profile: {
      idea: '自回归零样本 TTS，核心是"精确时长控制 + 情感-音色解耦"：可控模式显式指定 token 数实现秒级时长对齐，情感特征与说话人特征独立控制',
      source: 'Bilibili 开源，IndexTTS-2（论文 arXiv:2506.21619）',
      sourceUrl: 'https://github.com/index-tts/index-tts',
      features: [
        '首个支持精确时长控制的自回归零样本 TTS，适合视频配音对轨',
        '情感与音色解耦，换情感不换嗓音',
        '软指令机制：用文本描述（如"开心地"）控制情感，无需调参数',
      ],
      issues: [
        '自回归生成相对较慢，显存需求较大',
        '不支持流式生成',
        '情感描述依赖软指令，效果因描述而异，可能需多次尝试',
      ],
    },
    usage: {
      steps: [
        '自由合成：选择说话人 → 输入文本 → 生成（默认参数即可直接使用）',
        '情感控制：额外填写情感描述（如"开心地"），并用情感强度滑块控制表现幅度',
      ],
      tips: [
        '情感强度 1.0 为自然档，调高会更夸张，调低更平',
        'Temperature / Top P / Top K 为采样参数，不确定时保持默认',
      ],
    },
    modes: [
      {
        value: 'free',
        label: '自由合成',
        fields: [
          textField(),
          speakerField(),
          { name: 'temperature', label: 'Temperature', type: 'number', defaultValue: 0.8, min: 0.1, max: 2.0, step: 0.1 },
          { name: 'top_p', label: 'Top P', type: 'number', defaultValue: 0.85, min: 0.1, max: 1.0, step: 0.05 },
          { name: 'top_k', label: 'Top K', type: 'number', defaultValue: 50, min: 1, max: 200, step: 1 },
          { name: 'emo_alpha', label: '情感强度', type: 'number', defaultValue: 1.0, min: 0, max: 2.0, step: 0.1 },
        ],
      },
      {
        value: 'controlled',
        label: '情感控制',
        fields: [
          textField(),
          speakerField(),
          { name: 'emotion_text', label: '情感描述', type: 'text', placeholder: '如：开心地、激动地', full: true },
          { name: 'temperature', label: 'Temperature', type: 'number', defaultValue: 0.8, min: 0.1, max: 2.0, step: 0.1 },
          { name: 'top_p', label: 'Top P', type: 'number', defaultValue: 0.85, min: 0.1, max: 1.0, step: 0.05 },
          { name: 'top_k', label: 'Top K', type: 'number', defaultValue: 50, min: 1, max: 200, step: 1 },
          { name: 'emo_alpha', label: '情感强度', type: 'number', defaultValue: 1.0, min: 0, max: 2.0, step: 0.1 },
        ],
      },
    ],
    batchModes: ['free', 'controlled'],
  },

  // ==================== CosyVoice ====================
  {
    key: 'cosyvoice',
    // 2026-11-15 下架：A/B 实测 CPP 版（CosyVoice3）克隆 TCF 0.58→0.82 大幅提升且 9.7× 提速
    // （audiocpp_cosyvoice3）。回滚：恢复 models/CosyVoice 权重 + start-cosyvoice + 去掉本 hidden，
    // 见 records/deployment_guides/retired_python_engines_20261115.md
    hidden: true,
    name: 'CosyVoice',
    description: '阿里开源 TTS，克隆与指令双模式',
    emoji: '🍂',
    gradient: 'linear-gradient(135deg, #fa709a 0%, #fee140 100%)',
    profile: {
      idea: 'LLM 自回归预测语义 token + Flow Matching 映射声学特征 + HiFi-GAN 声码器的三段混合架构，文本流式输入 + 音频流式输出（Bi-Streaming，端到端约 150ms）',
      source: '阿里达摩院 FunAudioLLM 开源',
      sourceUrl: 'https://github.com/FunAudioLLM/CosyVoice',
      features: [
        '中文方言覆盖最全（18+ 种：粤语、闽南语、四川话、东北话、上海话等）',
        '指令控制语言/方言/情感/语速/音量',
        '内置文本归一化，无需传统前端即可读数字、符号',
        '支持拼音和 CMU 音素发音修复',
      ],
      issues: [
        '不支持用自然语言凭空描述设计新音色',
        '指令控制精度有限，不如参数化精确',
        '克隆效果强依赖参考音频质量（需清晰无噪音）',
      ],
    },
    usage: {
      steps: [
        '零样本克隆：选择克隆说话人 → 输入文本 → 生成',
        '指令控制：选一个基础说话人，再用属性芯片或手写指令描述想要的音色（方言、语气、语速等）',
      ],
      tips: ['指令模式下属性芯片会自动组装成自然句式，同类别只能选一个'],
    },
    modes: [
      {
        value: 'zero_shot',
        label: '零样本克隆',
        fields: [
          textField(),
          { name: 'clone_speaker_id', label: '克隆说话人', type: 'speakers', required: true },
        ],
      },
      {
        value: 'instruct',
        label: '指令控制',
        description: '指令文本拼接为自然句式控制音色（属性词重组）',
        fields: [
          textField(),
          { name: 'clone_speaker_id', label: '基础说话人', type: 'speakers', required: true },
          attrChipsField('instruct_text', COSY_ATTR_CHIPS),
          { name: 'instruct_text', label: '指令文本', type: 'textarea', placeholder: '如：一个温柔的中年女声，语速适中', full: true, required: true },
        ],
      },
    ],
    batchModes: ['zero_shot', 'instruct'],
  },

  // ==================== VoxCPM ====================
  {
    key: 'voxcpm',
    name: 'VoxCPM',
    description: '零样本语音克隆，支持指令控制（[laughter]、[breath]）',
    emoji: '🎤',
    gradient: 'linear-gradient(135deg, #a18cd1 0%, #fbc2eb 100%)',
    profile: {
      idea: '"无 Tokenizer"的扩散自回归：不做语音离散化，直接在连续表示上用流匹配生成，避免离散化信息损失；AudioVAE V2 非对称编解码（16kHz 入 / 48kHz 出）内置超分辨率',
      source: 'OpenBMB 开源，基于 MiniCPM-4（2B）主干',
      sourceUrl: 'https://github.com/OpenBMB/VoxCPM',
      features: [
        '48kHz 高采样率输出，音质领先',
        '30 种语言自动识别（无需语言标签）+ 9 种中文方言',
        '四种克隆档位：基础合成 / 声音设计 / 可控克隆 / 极致克隆（参考文本加持，相似度最高）',
      ],
      issues: [
        '2B 模型显存需求大（建议 16GB+），推理偏慢（RTX 4090 上 RTF 约 0.3）',
        '超长文本需分段，情感控制不如参数化精确',
      ],
    },
    usage: {
      steps: [
        '基础合成 / 克隆：输入文本（克隆需选择说话人）→ 生成',
        '极致克隆：与声音克隆相同操作，采样更精细、还原度更高，耗时也更长',
        '音色设计：不选说话人，用属性芯片或手写描述凭空创造音色',
      ],
      tips: ['文本中可写入 [laughter]、[breath] 等内联标签'],
    },
    modes: [
      {
        value: 'base',
        label: '基础合成',
        fields: [textField()],
      },
      {
        value: 'clone',
        label: '声音克隆',
        fields: [textField(), { name: 'clone_speaker_id', label: '克隆说话人', type: 'speakers' }],
      },
      {
        value: 'ultimate_clone',
        label: '极致克隆',
        description: '更高还原度的克隆模式',
        fields: [textField(), { name: 'clone_speaker_id', label: '克隆说话人', type: 'speakers' }],
      },
      {
        value: 'voice_design',
        label: '音色设计',
        fields: [
          textField(),
          attrChipsField('voice_design_prompt', VOICE_ATTR_CHIPS),
          { name: 'voice_design_prompt', label: '音色描述', type: 'textarea', placeholder: '描述想要的音色...', full: true },
        ],
      },
    ],
    batchModes: ['base', 'clone', 'ultimate_clone', 'voice_design'],
  },

  // ==================== Qwen3-TTS ====================
  {
    key: 'qwen3tts',
    // 2026-11-15 下架：A/B 实测 CPP 版随机赛道 UTMOS 2.28→2.60 提升且 22.8× 提速（audiocpp_qwen3）。
    // 回滚：恢复 models/Qwen3-TTS 权重 + start-qwen3tts + 去掉本 hidden，
    // 见 records/deployment_guides/retired_python_engines_20261115.md
    hidden: true,
    name: 'Qwen3-TTS',
    description: '通义千问 TTS，克隆/预设/音色设计三模式',
    emoji: '🧠',
    gradient: 'linear-gradient(135deg, #667eea 0%, #f093fb 100%)',
    profile: {
      idea: '端到端离散多码本语言模型：自研 Tokenizer-12Hz 把语音编码为离散 token，Transformer 自回归预测后由轻量非 DiT 解码器还原波形，绕过传统 LM+DiT 级联瓶颈，首包延迟低至 97ms',
      source: '阿里通义千问团队（技术报告 arXiv:2601.15621）',
      sourceUrl: 'https://arxiv.org/abs/2601.15621',
      features: [
        'Dual-Track 混合流式：单模型同时支持流式/非流式，输入单个字符即可出首包',
        '9 种预设音色（含北京/四川方言男声）',
        '支持中、英、日、韩、德、法、俄、葡、西、意 10 种语言',
      ],
      issues: [
        '1.7B 版本显存需求大（建议 16GB+）',
        '预设仅 9 种，无法自定义新预设音色',
        '方言仅覆盖北京话、四川话',
        '跨语言克隆效果可能有差异',
      ],
    },
    usage: {
      steps: [
        '声音克隆：选择克隆说话人 → 输入文本 → 生成',
        '预设音色：填写预设音色名（如 Cherry、Ethan），可选填指令微调风格',
        '音色设计：用属性芯片或手写描述凭空创造音色',
      ],
    },
    modes: [
      {
        value: 'voice_clone',
        label: '声音克隆',
        fields: [textField(), { name: 'speaker_id', label: '克隆说话人', type: 'speakers', required: true }],
      },
      {
        value: 'custom_voice',
        label: '预设音色',
        fields: [
          textField(),
          {
            name: 'speaker',
            label: '预设音色',
            type: 'select',
            required: true,
            help: '9 种官方预设音色，含方言音色',
            options: [
              { value: 'vivian', label: 'Vivian（温柔女声）' },
              { value: 'serena', label: 'Serena（活泼女声）' },
              { value: 'ono_anna', label: 'Ono Anna（甜美女声）' },
              { value: 'sohee', label: 'Sohee（韩语女声）' },
              { value: 'uncle_fu', label: 'Uncle Fu（稳重男声）' },
              { value: 'dylan', label: 'Dylan（阳光男声）' },
              { value: 'eric', label: 'Eric（成熟男声）' },
              { value: 'ryan', label: 'Ryan（年轻男声）' },
              { value: 'aiden', label: 'Aiden（磁性男声）' },
            ],
          },
          { name: 'instruct_text', label: '指令文本', type: 'textarea', placeholder: '可选：用指令微调说话风格', full: true },
        ],
      },
      {
        value: 'voice_design',
        label: '音色设计',
        description: '属性词自动重组为自然句式提升控制稳定性',
        fields: [
          textField(),
          attrChipsField('voice_design_prompt', QWEN_ATTR_CHIPS),
          { name: 'voice_design_prompt', label: '音色描述', type: 'textarea', placeholder: '描述想要的音色...', full: true },
        ],
      },
    ],
    batchModes: ['voice_clone', 'custom_voice', 'voice_design'],
  },

  // ==================== OmniVoice ====================
  {
    key: 'omnivoice',
    name: 'OmniVoice',
    description: '多风格语音合成',
    emoji: '🌈',
    gradient: 'linear-gradient(135deg, #ff9a9e 0%, #fad0c4 100%)',
    profile: {
      idea: '扩散语言模型架构，主打超广语言覆盖与高速推理：16 步快速 / 32 步高质量两档，RTF 低至 0.025（40 倍实时）',
      source: 'k2-fsa（Next-gen Kaldi）出品（论文 arXiv:2604.00688）',
      sourceUrl: 'https://github.com/k2-fsa/OmniVoice',
      features: [
        '600+ 种语言覆盖，零样本 TTS 中最广，含众多低资源语言',
        '声音设计支持性别/年龄/音调/风格属性组合（含耳语、12 种中文方言）',
        '精细控制：语速、时长、非语言符号（[laughter]/[sigh]）、发音校正',
      ],
      issues: [
        '跨语言克隆会带上参考音频的口音',
        '参考音频建议 3-10 秒',
      ],
    },
    usage: {
      steps: [
        '自动音色：无需说话人，直接输入文本生成',
        '声音克隆：选择克隆说话人 → 输入文本 → 生成',
        '音色设计：用属性芯片或手写描述凭空创造音色',
      ],
      tips: ['推理步数越多质量越好但越慢，默认 25 即可；语速 1.0 为原速'],
    },
    modes: [
      {
        value: 'auto_voice',
        label: '自动音色',
        fields: [
          textField(),
          { name: 'num_steps', label: '推理步数', type: 'number', defaultValue: 25, min: 5, max: 100, step: 1 },
          speedField(),
        ],
      },
      {
        value: 'voice_clone',
        label: '声音克隆',
        fields: [
          textField(),
          { name: 'clone_speaker_id', label: '克隆说话人', type: 'speakers', required: true },
          { name: 'num_steps', label: '推理步数', type: 'number', defaultValue: 25, min: 5, max: 100, step: 1 },
          speedField(),
        ],
      },
      {
        value: 'voice_design',
        label: '音色设计',
        fields: [
          textField(),
          attrChipsField('voice_design_prompt', OMNI_ATTR_CHIPS),
          { name: 'voice_design_prompt', label: '音色描述', type: 'textarea', placeholder: '描述想要的音色...', full: true },
          { name: 'num_steps', label: '推理步数', type: 'number', defaultValue: 25, min: 5, max: 100, step: 1 },
          speedField(),
        ],
      },
    ],
    batchModes: ['auto_voice', 'voice_clone', 'voice_design'],
  },

  // 注：FireRedTTS（v2）本地未实现（无模型权重），不注册；只保留已实现的 FireRedTTS3

  // ==================== FireRedTTS3 ====================
  {
    key: 'fireredtts3',
    // 2026-11-15 下架：A/B 实测 CPP 版随机 UTMOS +0.02 / 克隆 TCF 0.77→0.75 均持平，
    // 6-8× 提速（audioccpp_firered + audiocpp_firered3 四模式全覆盖）。
    // 回滚：恢复 models/fireredtts 权重 + start-fireredtts3 + 去掉本 hidden，
    // 见 records/deployment_guides/retired_python_engines_20261115.md
    hidden: true,
    name: 'FireRedTTS3',
    description: '四模式：克隆 / 音色设计 / 语义编辑 / 声学编辑',
    emoji: '🌋',
    gradient: 'linear-gradient(135deg, #ff512f 0%, #dd2476 100%)',
    profile: {
      idea: '统一"语音生成 + 语音编辑"系统：Base 模型负责 24 语种 + 21 中文方言的零样本克隆，Instruct 模型负责音色设计与语义/声学编辑，两模型按需互斥懒加载',
      source: '小红书 FireRedTeam 开源',
      sourceUrl: 'https://github.com/FireRedTeam/FireRedTTS3',
      features: [
        '四模式一体：声音克隆 / 音色设计 / 语义编辑（改内容）/ 声学编辑（改音色语速）',
        '音色设计返回 CoT gen_text，说明模型的设计思路',
        '语种覆盖广：24 语种 + 21 中文方言（含吴语、温州话等少见方言）',
      ],
      issues: [
        'Base 与 Instruct 不共享权重，切换模式时需卸载另一个（同卡互斥，各约 10GB）',
        '编辑类模式不支持批量，仅克隆/音色设计可批量',
        '本平台编辑模式在独立的「FireRedTTS3 编辑」页面',
      ],
    },
    usage: {
      steps: [
        '声音克隆：选择说话人 → 输入文本 → 生成（语言默认自动检测）',
        '音色设计：用一句自然语言描述音色（如"低沉的青年男声"），无需参考音频',
        '语义/声学编辑：到首页「FireRedTTS3 编辑」上传一段已有音频，用指令修改它的内容或音色',
      ],
      tips: ['填写相同 Seed 可复现同一结果，留空则每次随机'],
    },
    modes: [
      {
        value: 'clone',
        label: '声音克隆',
        fields: [
          textField(),
          speakerField(),
          {
            name: 'language',
            label: '语言',
            type: 'select',
            options: [
              { value: '', label: '自动检测' },
              { value: 'zh', label: '中文' },
              { value: 'en', label: '英文' },
            ],
          },
          { name: 'seed', label: 'Seed', type: 'text', placeholder: '留空随机' },
          { name: 'n_timesteps', label: '推理步数', type: 'number', defaultValue: 64, min: 16, max: 256, step: 8 },
          { name: 'stop_threshold', label: '停止阈值', type: 'number', defaultValue: 0.4, min: 0.1, max: 1.0, step: 0.05 },
        ],
      },
      {
        value: 'voice_design',
        label: '音色设计',
        fields: [
          textField(),
          { name: 'voice_design_prompt', label: '音色描述', type: 'textarea', placeholder: '描述想要的音色...', full: true },
          { name: 'seed', label: 'Seed', type: 'text', placeholder: '留空随机' },
          { name: 'inference_cfg', label: 'CFG', type: 'number', defaultValue: 2.0, min: 1.0, max: 5.0, step: 0.1 },
          { name: 'n_timesteps', label: '推理步数', type: 'number', defaultValue: 64, min: 16, max: 256, step: 8 },
          { name: 'stop_threshold', label: '停止阈值', type: 'number', defaultValue: 0.4, min: 0.1, max: 1.0, step: 0.05 },
        ],
      },
      // semantic_edit / acoustic_edit 需要先上传音频再提交，走独立视图 Fireredtts3View，此处不配置
    ],
    batchModes: ['clone', 'voice_design'],
  },

  // ==================== GPT-SoVITS ====================
  {
    key: 'gptsovits',
    name: 'GPT-SoVITS',
    description: '少样本克隆，多版本模型（V2~V5）',
    emoji: '🎭',
    gradient: 'linear-gradient(135deg, #30cfd0 0%, #330867 100%)',
    profile: {
      idea: 'GPT 风格 T2S Transformer（文本→语义 token）+ SoVITS 声码器（语义→波形）双模块架构，两阶段各自可独立训练/微调，极少参考音频即可高度还原音色',
      source: 'RVC-Boss 开源',
      sourceUrl: 'https://github.com/RVC-Boss/GPT-SoVITS',
      features: [
        '少样本克隆标杆：社区公认的中文克隆之王，几秒参考音频即可高相似度复刻',
        '支持 LoRA 微调、ONNX 导出、vLLM 加速',
        '多版本模型可选：V1/V2/V2 Pro/V3/V4/V5 Dev（高相似度）/V5 Turbo（极速）',
      ],
      issues: [
        '无预设音色、无指令控制，纯克隆专用',
        '强依赖参考音频质量',
        '长文本建议开启按标点切分，避免一次生成过长导致质量下降',
      ],
    },
    usage: {
      steps: [
        '选择说话人 → 输入文本 → 生成（默认 V2 版本即可）',
        '追求更高相似度选 V5 Dev，追求速度选 V5 Turbo',
      ],
      tips: ['长文本建议开启"按标点切分"，避免一次生成过长导致质量下降'],
    },
    modes: [
      {
        value: 'clone',
        label: '声音克隆',
        fields: [
          textField(),
          { name: 'speaker_id', label: '说话人', type: 'speakers', required: true },
          {
            name: 'version',
            label: '模型版本',
            type: 'select',
            defaultValue: 'v2',
            options: [
              { value: 'v2', label: 'V2（推荐）' },
              { value: 'v1', label: 'V1' },
              { value: 'v2Pro', label: 'V2 Pro' },
              { value: 'v2ProPlus', label: 'V2 Pro+' },
              { value: 'v3', label: 'V3' },
              { value: 'v4', label: 'V4' },
              { value: 'v5dev', label: 'V5 Dev（高相似度）' },
              { value: 'v5turbo', label: 'V5 Turbo（极速）' },
            ],
          },
          {
            name: 'text_split_method',
            label: '文本切分',
            type: 'select',
            defaultValue: 'cut0',
            options: [
              { value: 'cut0', label: '不切分' },
              { value: 'cut1', label: '按标点切分' },
            ],
          },
          speedField(),
          { name: 'top_k', label: 'Top K', type: 'number', defaultValue: 15, min: 1, max: 100, step: 1 },
          { name: 'top_p', label: 'Top P', type: 'number', defaultValue: 1.0, min: 0.1, max: 1.0, step: 0.05 },
          { name: 'temperature', label: 'Temperature', type: 'number', defaultValue: 1.0, min: 0.1, max: 2.0, step: 0.1 },
        ],
      },
    ],
    batchModes: ['clone'],
  },

  // ==================== PilotTTS ====================
  {
    key: 'pilottts',
    name: 'PilotTTS',
    description: '方言与情感副语言合成',
    emoji: '🛩️',
    gradient: 'linear-gradient(135deg, #84fab0 0%, #8fd3f4 100%)',
    profile: {
      idea: '基于 LLM 的全开源模块化 TTS，靠严谨的数据工程（质量评估增强 → 标注 → 质量过滤，全公开工具低成本）达到竞争力：Seed-TTS 测试集说话人相似度 0.862（SOTA）、CER 0.87%',
      source: '高德 AmapVoice 开源（论文 arXiv:2605.27258）',
      sourceUrl: 'https://arxiv.org/abs/2605.27258',
      features: [
        '11 种情感精细控制（开心/悲伤/愤怒/恐惧/轻蔑/忧郁等）',
        '4 种副语言标签（笑声/呼吸/哭声/咳嗽）可插入文本任意位置，让语音"带情绪地哭笑"',
        '14 种中文方言，支持普通话→目标方言的跨方言合成',
        '零样本声音克隆',
      ],
    },
    usage: {
      steps: [
        '声音克隆：选择说话人 → 输入文本 → 生成',
        '情感合成：选择一种情感（如 😊 开心）→ 输入文本 → 生成',
        '不选情感则为副语言模式：点击 💬 标签把笑声、哭声等插入文本中，可与情感叠加',
      ],
    },
    modes: [
      {
        value: 'voice_clone',
        label: '声音克隆',
        fields: [textField(), speakerField()],
      },
      {
        value: 'combined',
        label: '情感合成',
        description: '有情感→emotion 模式，无情感→副语言模式；副语言标签可插入文本中同时使用',
        fields: [
          textField(),
          speakerField(),
          {
            name: 'emotion',
            label: '🎭 选择情感（可选，不选则为纯副语言模式）',
            type: 'attrChips',
            chipMode: 'single',
            /** 缺 target 时 attrChipClick 写入 model['']，情感模式判断（EngineView combined 重映射）永远落空 */
            target: 'emotion',
            groups: [
              {
                label: '',
                options: [
                  '😊 开心', '😢 悲伤', '😠 愤怒', '😲 惊讶', '😨 恐惧',
                  '🤢 厌恶', '😐 严肃', '🤔 关切', '😔 忧郁', '😏 轻蔑',
                  '😶 中性', '🧠 心理',
                ],
              },
            ],
            /** 芯片显示带 emoji，提交用纯 tag —— 由 EngineForm 做映射 */
            help: '选中后再次点击可清除；选择后提交为 emotion 模式',
          },
          {
            name: '__paralang_tags',
            label: '💬 副语言标签（点击插入到文本光标处，可与情感同时使用）',
            type: 'tagChips',
            target: 'text',
            tags: [
              { tag: '<|LAUGH|>', label: '😂 笑声 LAUGH' },
              { tag: '<|CRY|>', label: '😢 哭声 CRY' },
              { tag: '<|BREATH|>', label: '💨 呼吸 BREATH' },
              { tag: '<|COUGH|>', label: '🤧 咳嗽 COUGH' },
            ],
          },
        ],
      },
    ],
    batchModes: ['voice_clone', 'combined'],
  },

  // ==================== audio.cpp 极速引擎（GGUF 量化，单服务 8390 显存轮换） ====================
  // 冒烟实测 19/19 通过（2026-11-11）；RTF 数据来自 smoke_results_zh.json

  {
    key: 'audiocpp_audio8',
    name: 'Audio8 TTS',
    description: '0.6B 多语言自动识别 · 多参考克隆（44.1kHz）',
    emoji: '🎯',
    gradient: 'linear-gradient(135deg, #43cea2 0%, #185a9d 100%)',
    category: 'tts',
    profile: {
      idea: 'DualAR 双自回归架构：语义-声学双层 token 并行生成，自动语言识别（yue/zh/nl/en/fr/de/it/ja/ko/pl/es）',
      source: 'TensorVision Audio8 TTS Preview',
      sourceUrl: 'https://huggingface.co/js-byte/Audio8',
      features: [
        '语言自动识别，无需手动指定',
        '多参考条件对（multi_reference_cond）提升克隆相似度',
        'RTF 0.75，44.1kHz 高采样率',
      ],
      issues: ['预览版模型，长文本偶有截断'],
    },
    usage: {
      steps: [
        '自动音色：直接输入文本生成（模型自选音色）',
        '声音克隆：选择说话人 → 输入文本 → 生成',
      ],
    },
    modes: [
      {
        value: 'auto_voice',
        label: '自动音色',
        fields: [textField()],
      },
      {
        value: 'voice_clone',
        label: '声音克隆',
        fields: [textField(), speakerField()],
      },
    ],
    batchModes: ['auto_voice', 'voice_clone'],
  },

  {
    key: 'audiocpp_confucius4',
    name: 'Confucius4-TTS',
    description: '8B 全精度双阶段 · 长文本 cross-fade 无缝拼接',
    emoji: '📜',
    gradient: 'linear-gradient(135deg, #d4fc79 0%, #96e6a1 100%)',
    category: 'tts',
    profile: {
      idea: 'T2S 文本转语义（beam search）+ S2A flow-matching 语义转声学两阶段；长文本分段生成后 cross-fade 平滑拼接',
      source: 'NetEase Youdao Confucius4-TTS（BF16 原精度，未量化）',
      features: [
        '唯一未量化的方案（8.2GB BF16 全精度）',
        '长文本自动分段 + cross_fade/edge_fade/edge_pad 三组拼接参数可调',
        '14 语言（zh/en/ja/ko/de/fr/es/id/it/th/pt/ru/ms/vi）',
      ],
      issues: ['RTF 2.31 较慢（全精度代价）'],
    },
    usage: {
      steps: ['声音克隆：选择说话人 → 输入长文本 → 生成（分段拼接自动完成）'],
      tips: ['克隆只需参考音频，不需要文字稿（自动编码参考）'],
    },
    modes: [
      {
        value: 'voice_clone',
        label: '声音克隆',
        fields: [textField(), speakerField()],
      },
    ],
    batchModes: ['voice_clone'],
  },

  {
    key: 'audiocpp_firered',
    name: 'FireRedAudio',
    description: '五模式：克隆/音色设计/语义编辑/声学编辑（24kHz）',
    emoji: '🌋',
    gradient: 'linear-gradient(135deg, #ff512f 0%, #f09819 100%)',
    category: 'tts',
    profile: {
      idea: 'FireRedTTS3 同源的 DiT flow-matching 统一模型，六模板（tts_clone/voice_design/semantic_edit/acoustic_edit/asr/understand）覆盖生成与编辑全链路',
      source: 'FireRedTeam FireRedAudio',
      features: [
        '语义编辑：改内容保音色（换词重录）',
        '声学编辑：改音色保内容（同一句话换人读）',
        '指令控制生成风格',
      ],
      issues: ['与 FireRedTTS3 功能重叠，胜在轻量（14GB 单文件）'],
    },
    usage: {
      steps: [
        '克隆：选择说话人 → 输入文本（template 自动 tts_clone）',
        '音色设计：输入音色描述 instruct + 要说的文本',
        '语义编辑：上传原音频 + 原文 → 输入新文本',
        '声学编辑：上传原音频 → 输入期望的音色描述',
      ],
    },
    modes: [
      {
        value: 'voice_clone',
        label: '声音克隆',
        fields: [textField(), speakerField()],
      },
      {
        value: 'voice_design',
        label: '音色设计',
        fields: [
          textField(),
          { name: 'instruct', label: '音色/风格描述', type: 'textarea', placeholder: '如：温柔的女声，语速平缓', full: true },
        ],
      },
      {
        value: 'semantic_edit',
        label: '语义编辑',
        description: '改内容保音色：上传原音频，说出新内容',
        fields: [
          { name: 'text', label: '新内容', type: 'textarea', required: true },
          speakerField('原音频对应说话人（提供原音频）'),
          { name: 'reference_text', label: '原音频的文字稿', type: 'textarea', full: true, placeholder: '原音频里说的内容（逐字转录，语义编辑必需）', required: true },
        ],
      },
      {
        value: 'acoustic_edit',
        label: '声学编辑',
        description: '改音色保内容：同一句话换个声音读',
        fields: [
          { name: 'text', label: '原句内容', type: 'textarea', required: true },
          speakerField('原音频对应说话人（提供原音频）'),
          { name: 'instruct', label: '目标音色描述（可选）', type: 'textarea', placeholder: '如：换成温柔女声，语速稍慢', full: true },
        ],
      },
    ],
    batchModes: ['voice_clone', 'voice_design'],
  },

  {
    key: 'audiocpp_drama3',
    name: 'Drama 3 (audio.cpp)',
    description: '16 角色对话续写 · 多参考克隆 · 长文本（44.1kHz）',
    emoji: '🎭',
    gradient: 'linear-gradient(135deg, #667eea 0%, #764ba2 100%)',
    category: 'tts',
    profile: {
      idea: '与主服务 Drama 3 同模型（Fish Audio 骨干 8bit experts Q4_K_S，24.6GB），audio.cpp 版免 Python 环境直跑 GGUF；对话历史续写（previous_takes）支持多轮广播剧',
      source: 'Fish Audio Drama-3',
      features: [
        '16 个说话人标签（0..15），多参考多角色',
        '续写模式：带上之前的 take 继续生成',
        'disk_experts 显存卸载（默认开）',
      ],
      issues: ['24.6GB 权重，与其他引擎互斥（自动驱逐）'],
    },
    usage: {
      steps: [
        '单人克隆：选说话人 → 输入文本',
        '对话模式：文本里写 <spk:0> <spk:1> 标签区分角色，说话人提供参考',
      ],
    },
    modes: [
      {
        value: 'voice_clone',
        label: '声音克隆',
        fields: [textField(), speakerField()],
      },
      {
        value: 'auto_voice',
        label: '自动音色',
        fields: [textField('可用 <spk:0> <spk:1> 标签组织多角色对话...')],
      },
    ],
    batchModes: ['voice_clone', 'auto_voice'],
  },

  {
    key: 'audiocpp_glm',
    name: 'GLM-TTS',
    description: '零样本克隆（严格逐字转录）（24kHz）',
    emoji: '🧠',
    gradient: 'linear-gradient(135deg, #00c6ff 0%, #0072ff 100%)',
    category: 'tts',
    profile: {
      idea: 'GLM 流式语音合成：Flow Euler 求解器 + HiFT 声码器，10 步少步数生成',
      source: 'THUDM GLM-TTS（mirek190 社区 GGUF）',
      features: ['RTF 0.88 快速', 'flow_guidance_scale 可调引导强度'],
      issues: [
        '克隆必须带逐字匹配的参考文字稿（server 强校验）',
        '无参考合成不支持',
      ],
    },
    usage: {
      steps: ['声音克隆：选择带精确文字稿的说话人 → 输入文本 → 生成'],
      tips: ['说话人管理里没有文字稿的预设无法使用本引擎'],
    },
    modes: [
      {
        value: 'voice_clone',
        label: '声音克隆',
        fields: [textField(), speakerField('需带精确参考文字稿')],
      },
    ],
    batchModes: ['voice_clone'],
  },

  {
    key: 'audiocpp_higgs',
    name: 'Higgs Audio v3',
    description: '4B 多语言自回归 · 流式（24kHz）',
    emoji: '⚛️',
    gradient: 'linear-gradient(135deg, #f6d365 0%, #fda085 100%)',
    category: 'tts',
    profile: {
      idea: 'BochaAI Higgs Audio v3：统一语音理解+生成模型，TTS 任务支持 100+ 语言',
      source: 'BochaAI Higgs Audio v3 TTS 4B',
      features: ['100+ 语言', '流式输出参数可调', '坏例自动重试兼容'],
      issues: ['RTF 1.95 中等'],
    },
    usage: {
      steps: ['自动音色：直接输入文本', '声音克隆：选说话人（推荐带文字稿）'],
    },
    modes: [
      { value: 'auto_voice', label: '自动音色', fields: [textField()] },
      { value: 'voice_clone', label: '声音克隆', fields: [textField(), speakerField()] },
    ],
    batchModes: ['auto_voice', 'voice_clone'],
  },

  {
    key: 'audiocpp_indextts2',
    name: 'IndexTTS2_CPP',
    description: '情感-音色解耦克隆 · 八维情感向量（与主服务版本选择）',
    emoji: '🎚️',
    gradient: 'linear-gradient(135deg, #30cfd0 0%, #330867 100%)',
    category: 'tts',
    profile: {
      idea: 'B 站 IndexTTS2：情感与音色解耦控制——可以换情感不换音色；audio.cpp 版含 2.0 与 2.5（多语言 tiktoken）两个变体',
      source: 'Bilibili IndexTTS-2 / IndexTTS-2.5',
      features: [
        '八维情感向量精细控制（逗号分隔强度）',
        '情感三选一：文本描述 / 向量 / 随机',
        '时长控制 duration_scale',
      ],
      issues: ['克隆只需参考音频（无文字稿要求），2.5 版增加 ja/es/ar'],
    },
    usage: {
      steps: [
        '克隆：选说话人 → 输入文本 → 可选情感控制',
        '情感描述：如"激动地说"（use_emotion_text）',
      ],
    },
    modes: [
      {
        value: 'voice_clone',
        label: '声音克隆',
        fields: [
          textField(),
          speakerField(),
          { name: 'version', label: '版本', type: 'select', options: [
            { value: 'audiocpp_indextts2', label: 'IndexTTS 2.0（zh/en）' },
            { value: 'audiocpp_indextts25', label: 'IndexTTS 2.5（+ja/es/ar）' },
          ], defaultValue: 'audiocpp_indextts2' },
          {
            name: '__emotion_chips', label: '情感快捷选择', type: 'attrChips', target: 'emotion_text', chipMode: 'single', full: true,
            groups: [
              { label: '情感基调', options: ['开心愉悦', '温柔亲切', '严肃正式', '悲伤低落', '激动兴奋', '平静中性'] },
            ],
          },
          { name: 'emotion_alpha', label: '情感强度', type: 'slider', min: 0, max: 2, step: 0.1, defaultValue: 1.0 },
          { name: 'emotion_text', label: '情感描述（可选）', type: 'text', placeholder: '如：温柔而略带忧伤；清空 = 中性' },
          { name: 'emotion_vector', label: '八维情感向量（可选）', type: 'text', full: true, placeholder: '8 个 0~1 数值逗号分隔，如：0.2,0.9,0.1,0.5,0.3,0.1,0.2,0.4（优先级高于情感描述）' },
          { name: 'use_random_emotion', label: '随机情感', type: 'select', options: [
            { value: '', label: '关闭' },
            { value: 'true', label: '开启（每次随机，覆盖上面两项）' },
          ] },
        ],
      },
    ],
    batchModes: ['voice_clone'],
  },

  {
    key: 'audiocpp_kitten2',
    name: 'KittenTTS2',
    description: '129 内置角色音色 · 中文带货/仙侠/新闻（22kHz→24kHz）',
    emoji: '🐱',
    gradient: 'linear-gradient(135deg, #ffecd2 0%, #fcb69f 100%)',
    category: 'tts',
    profile: {
      idea: 'KittenAI KittenTTS2（2026-10-21）：轻量模型 + 大规模预制音色库——129 个角色音色即选即用，含大量中文场景角色',
      source: 'KittenAI KittenTTS2',
      features: [
        '129 内置音色：ChineseLivestreamSeller（中文带货）、ChineseNewsCctv（新闻联播腔）、ChineseXianxiaMaster（仙侠大师）、GrandmaBedtimeStory（奶奶睡前故事）等',
        '克隆模式需 1-30 秒参考 + 逐字转录',
        'RTF 1.24',
      ],
      issues: ['英文音色读中文会乱读（实测 Aria 音色读中文 ASR 相似度 0）——请选中文向音色'],
    },
    usage: {
      steps: [
        '内置音色：下拉选角色 → 输入文本 → 生成（无需说话人）',
        '声音克隆：选带精确文字稿的说话人',
      ],
      tips: ['中文文本务必选 Chinese 开头的音色，否则按英文发音规则读中文'],
    },
    modes: [
      {
        value: 'builtin_voice',
        label: '内置音色',
        fields: [
          textField(),
          {
            name: 'voice_id', label: '角色音色', type: 'select', full: true,
            options: [
              { value: 'ChineseKidSpringFestival', label: '🧒 ChineseKidSpringFestival · 过年小朋友' },
              { value: 'ChineseLivestreamSeller', label: '📢 ChineseLivestreamSeller · 中文带货主播' },
              { value: 'ChineseNewsCctv', label: '📺 ChineseNewsCctv · 新闻联播腔' },
              { value: 'ChineseXianxiaMaster', label: '🀄 ChineseXianxiaMaster · 仙侠大师' },
              { value: 'GrandmaBedtimeStory', label: '👵 GrandmaBedtimeStory · 奶奶睡前故事' },
              { value: 'NewsAnchorFemale', label: '👩‍💼 NewsAnchorFemale · 女新闻主播' },
              { value: 'Aria', label: '🇺🇸 Aria · 英语女声（英文文本用）' },
              { value: 'Bruno', label: '🇺🇸 Bruno · 英语男声（英文文本用）' },
            ],
            defaultValue: 'ChineseLivestreamSeller',
            help: '完整 129 个音色列表见 KittenTTS2 官方文档',
          },
        ],
      },
      {
        value: 'voice_clone',
        label: '声音克隆',
        fields: [textField(), speakerField('需带精确参考文字稿（1-30 秒参考）')],
      },
    ],
    batchModes: ['builtin_voice', 'voice_clone'],
  },

  {
    key: 'audiocpp_magpie',
    name: 'MagpieTTS',
    description: '357M 极速多语言 · 5 内置音色（RTF 1.28）',
    emoji: '🐦',
    gradient: 'linear-gradient(135deg, #a8edea 0%, #fed6e3 100%)',
    category: 'tts',
    profile: {
      idea: '357M 超轻量多语言模型：13 语言，5 个打包音色，速度优先场景',
      source: 'MagpieAI MagpieTTS Multilingual',
      features: ['357M 极小体积', '13 语言（zh/ar-AE/de/en/es/fr/hi/it/ko/pt-BR/vi 等）'],
      issues: ['不支持克隆（仅内置音色）', '英文音色读中文乱（选音色注意语言匹配）'],
    },
    usage: {
      steps: ['选择音色 → 输入文本 → 生成'],
      tips: ['中文文本请配合中文语境音色使用'],
    },
    modes: [
      {
        value: 'builtin_voice',
        label: '内置音色',
        fields: [
          textField(),
          {
            name: 'voice_id', label: '音色', type: 'select',
            options: [
              { value: 'Aria', label: 'Aria' },
              { value: 'Jason', label: 'Jason' },
              { value: 'John', label: 'John' },
              { value: 'Leo', label: 'Leo' },
              { value: 'Sofia', label: 'Sofia' },
            ],
            defaultValue: 'Aria',
          },
        ],
      },
    ],
    batchModes: ['builtin_voice'],
  },

  {
    key: 'audiocpp_mosslocal',
    name: 'MOSS-TTS-Local',
    description: '7B 高保真中文克隆（48kHz）',
    emoji: '🍃',
    gradient: 'linear-gradient(135deg, #84fab0 0%, #8fd3f4 100%)',
    category: 'tts',
    profile: {
      idea: '复旦 MOSS-TTS-Local v1.5：中文优化大模型，48kHz 高采样率输出',
      source: 'Fudan OpenMOSS MOSS-TTS-Local',
      features: ['48kHz 最高采样率档', '中文优先优化'],
      issues: ['RTF 7.61 全场最慢（质量优先场景用）'],
    },
    usage: { steps: ['自动音色：直接输入文本', '声音克隆：选说话人'] },
    modes: [
      { value: 'auto_voice', label: '自动音色', fields: [textField()] },
      { value: 'voice_clone', label: '声音克隆', fields: [textField(), speakerField()] },
    ],
    batchModes: ['auto_voice', 'voice_clone'],
  },

  {
    key: 'audiocpp_mossnano',
    name: 'MOSS-TTS-Nano',
    description: '100M 极速 · RTF 0.31 全场最快（48kHz）',
    emoji: '⚡',
    gradient: 'linear-gradient(135deg, #fddb92 0%, #d1fdff 100%)',
    category: 'tts',
    profile: {
      idea: '复旦 MOSS-TTS-Nano 100M：用体积极限换速度——RTF 0.31，延迟敏感场景首选',
      source: 'Fudan OpenMOSS MOSS-TTS-Nano',
      features: ['100M 极小', 'RTF 0.31 最快', '48kHz 输出'],
      issues: ['音质/自然度不如 7B Local 版'],
    },
    usage: { steps: ['自动音色：直接输入文本', '声音克隆：选说话人'] },
    modes: [
      { value: 'auto_voice', label: '自动音色', fields: [textField()] },
      { value: 'voice_clone', label: '声音克隆', fields: [textField(), speakerField()] },
    ],
    batchModes: ['auto_voice', 'voice_clone'],
  },

  {
    key: 'audiocpp_mossttsd',
    name: 'MOSS-TTSD',
    description: '双人对白 · delivery 指令 · 声音克隆（24kHz）',
    emoji: '🗣️',
    gradient: 'linear-gradient(135deg, #5ee7df 0%, #b490ca 100%)',
    category: 'tts',
    profile: {
      idea: '复旦 MOSS-TTSD（Dialogue）：原生双说话人对白模型，[S1]/[S2] 标签切换角色，instruct 控制演绎方式',
      source: 'Fudan OpenMOSS MOSS-TTSD',
      features: [
        '双说话人原生支持（对话模型非单人多音色）',
        'instruct 自由文本控制语气演绎',
        '参考可留空让该角色随机起音色',
      ],
      issues: ['仅双人对话（多角色用 Drama 3 / VibeVoice）'],
    },
    usage: {
      steps: [
        '单人克隆：选说话人 → 输入文本',
        '双人对白：文本里用 [S1] [S2] 标签标记角色台词',
      ],
      tips: ['标签写法：[S1] 你好啊 [S2] 嗨，好久不见'],
    },
    modes: [
      {
        value: 'voice_clone',
        label: '单人克隆',
        fields: [textField(), speakerField()],
      },
      {
        value: 'dialogue',
        label: '双人对白',
        fields: [
          {
            name: '__tags_text',
            label: '角色标签（点击插入到光标处）',
            type: 'tagChips',
            target: 'text',
            full: true,
            tags: [
              { tag: '[S1]', label: '🗣️ S1 说' },
              { tag: '[S2]', label: '💬 S2 说' },
            ],
          },
          textField('如：[S1] 今天天气真不错。 [S2] 是啊，一起去散步吧！'),
          speakerField('共享音色倾向（可选）——当前版本所有角色共用一个参考音色；留空则各角色随机起音色'),
          { name: 'instruct', label: '演绎指令（可选）', type: 'textarea', placeholder: '如：轻松愉快地闲聊，像老朋友重逢', full: true },
        ],
      },
    ],
    batchModes: ['voice_clone'],
  },

  {
    key: 'audiocpp_mossvgen',
    name: 'MOSS-VoiceGen',
    description: '音色铸造厂：描述→新音色样本（24kHz）',
    emoji: '🧪',
    gradient: 'linear-gradient(135deg, #d299c2 0%, #fef9d7 100%)',
    category: 'tts',
    profile: {
      idea: '复旦 MOSS-VoiceGenerator：纯音色设计模型——输入音色描述+一句话，产出一个全新音色读这句话的样本；设计满意后可保存为说话人预设，供其他引擎克隆使用',
      source: 'Fudan OpenMOSS VoiceGenerator',
      features: ['凭空创造新音色（无需任何参考）', '与说话人管理联动：铸造→保存→复用'],
      issues: ['只做音色设计，不支持克隆/纯文本随机合成'],
    },
    usage: {
      steps: [
        '输入音色描述（性别/年龄/音色/语速/情感）',
        '输入一句话作为新音色的念白样本',
        '生成满意后，在结果页点「保存为说话人」',
      ],
      tips: ['描述越具体越好，如"一位 40 岁的北方男性，声音低沉浑厚，语速慢，带点疲惫"'],
    },
    modes: [
      {
        value: 'voice_design',
        label: '音色设计',
        fields: [
          { name: 'text', label: '念白文本', type: 'textarea', placeholder: '新音色要说的一句话，如：欢迎收听今天的节目。', required: true },
          { name: 'instruct', label: '音色描述', type: 'textarea', placeholder: '如：温柔的年轻女性，声音清亮，语速适中', full: true, required: true },
        ],
      },
    ],
    batchModes: ['voice_design'],
  },

  {
    key: 'audiocpp_omnivoice',
    name: 'OmniVoice_CPP',
    description: '600+ 语言 · 音色设计 · 时长控制（24kHz）',
    emoji: '🌈',
    gradient: 'linear-gradient(135deg, #ff9a9e 0%, #fad0c4 100%)',
    category: 'tts',
    profile: {
      idea: '与主服务 OmniVoice（k2-fsa Python 版）同模型不同实现——audio.cpp GGUF 版免 Python 环境；扩散架构，16/32 步两档',
      source: 'k2-fsa OmniVoice',
      features: [
        '600+ 语言覆盖（低资源语言可用）',
        '音色设计 instruct + 语速/目标时长精细控制',
        'RTF 0.57 快于 Python 版',
      ],
      issues: ['克隆需带参考文字稿', '与主服务 OmniVoice 页面并存，本页为 GGUF 极速版'],
    },
    usage: {
      steps: [
        '自动音色：直接输入文本',
        '声音克隆：选带文字稿的说话人',
        '音色设计：输入音色描述',
      ],
    },
    modes: [
      { value: 'auto_voice', label: '自动音色', fields: [textField(), speedField()] },
      {
        value: 'voice_clone', label: '声音克隆',
        fields: [textField(), speakerField('克隆需带参考文字稿'), speedField()],
      },
      {
        value: 'voice_design', label: '音色设计',
        fields: [
          textField(),
          { name: 'instruct', label: '音色描述', type: 'textarea', placeholder: '描述想要的音色...', full: true },
          speedField(),
        ],
      },
    ],
    batchModes: ['auto_voice', 'voice_clone', 'voice_design'],
  },

  {
    key: 'audiocpp_outetts',
    name: 'OuteTTS',
    description: '1B 23 语言克隆（22kHz）',
    emoji: '🎛️',
    gradient: 'linear-gradient(135deg, #c2e9fb 0%, #a1c4fd 100%)',
    category: 'tts',
    profile: {
      idea: 'OuteTTS 1.0：Llama 骨干 + WavTokenizer 声码器，纯语言建模方式做 TTS（无独立声学模块）',
      source: 'OuteAI OuteTTS-1.0-1B',
      features: ['23 语言', 'reference_language 显式指定参考音频语言'],
      issues: ['克隆必须带逐字参考文字稿', 'RTF 2.73 偏慢'],
    },
    usage: {
      steps: ['自动音色：直接输入文本', '声音克隆：选带精确文字稿的说话人'],
    },
    modes: [
      { value: 'auto_voice', label: '自动音色', fields: [textField()] },
      { value: 'voice_clone', label: '声音克隆', fields: [textField(), speakerField('需带精确参考文字稿')] },
    ],
    batchModes: ['auto_voice', 'voice_clone'],
  },

  {
    key: 'audiocpp_vibevoice',
    name: 'VibeVoice',
    description: '多说话人播客 · 90 分钟长文本 · ≤4 说话人（24kHz）',
    emoji: '🎙️',
    gradient: 'linear-gradient(135deg, #4facfe 0%, #00f2fe 100%)',
    category: 'tts',
    profile: {
      idea: '微软 VibeVoice 1.5B：长篇幅多说话人播客生成——文本按行分配说话人（Speaker N: 台词），最多 4 人、最长 90 分钟',
      source: 'Microsoft VibeVoice',
      features: [
        '多说话人播客一次成稿',
        '90 分钟超长文本（全书朗读级）',
        '每说话人可独立给参考音色（留空则随机起音色）',
      ],
      issues: [
        '文本格式强校验：每行必须 Speaker 1: 开头，无匹配直接报错',
        'RTF 0.6 + 扩散步数可调（默认较快）',
      ],
    },
    usage: {
      steps: [
        '按行写脚本，每行 Speaker N: 台词（N 为 1-4）',
        '需要特定音色时选择对应说话人作为参考；全部留空则随机',
        '生成整段播客音频',
      ],
      tips: ['脚本示例：\nSpeaker 1: 欢迎收听我们的节目。\nSpeaker 2: 今天聊聊语音合成。'],
    },
    modes: [
      {
        value: 'podcast',
        label: '多人播客',
        fields: [
          {
            name: 'text', label: '播客脚本', type: 'textarea', required: true, full: true,
            placeholder: 'Speaker 1: 欢迎收听本期节目。\nSpeaker 2: 今天我们聊聊语音合成技术。\nSpeaker 1: 好啊，先从最新的实时模型说起……',
            help: '每行一个说话人，格式：Speaker 1: 台词（最多 4 个说话人，支持 90 分钟长文）',
          },
          speakerField('共享音色倾向（可选）——当前版本所有说话人共用一个参考音色；留空则各自随机起音色'),
          { name: 'num_inference_steps', label: '扩散步数', type: 'number', defaultValue: 4, min: 1, max: 50, step: 1, help: '步数越多质量越好越慢' },
        ],
      },
    ],
  },

  {
    key: 'audiocpp_voxcpm1',
    name: 'VoxCPM 1_CPP',
    description: '0.5B prompt 续写克隆 · 极速（22kHz）',
    emoji: '🔄',
    gradient: 'linear-gradient(135deg, #e0c3fc 0%, #8ec5fc 100%)',
    category: 'tts',
    profile: {
      idea: '与主服务 VoxCPM 同家族的 0.5B 初代版本（audio.cpp 独有 GGUF）——prompt-continuation 克隆：参考音频+其文本作为前缀续写',
      source: 'OpenSpeechVoxCPM 0.5B',
      features: ['RTF 0.69 极速', 'prompt 续写式克隆（参考即前缀）', '坏例自动重试'],
      issues: ['音质不如主服务的 VoxCPM2'],
    },
    usage: {
      steps: ['自动音色：直接输入文本', '声音克隆：选说话人'],
    },
    modes: [
      { value: 'auto_voice', label: '自动音色', fields: [textField()] },
      { value: 'voice_clone', label: '声音克隆', fields: [textField(), speakerField()] },
    ],
    batchModes: ['auto_voice', 'voice_clone'],
  },

  {
    key: 'audiocpp_xtts2',
    name: 'XTTS v2',
    // 2026-11-14 下架：XTTS v2 在 audio.cpp 上游（官方 0.9.4 release 与我们构建均实测）
    // 输出内容乱码——中文/英文均只出音色相似的无义语音，ASR 相似度 0。属上游缺陷
    //（GGUF 权重或引擎推理链路），非本地集成问题。克隆需求请用 PilotTTS（CPP 版质量更优）。
    hidden: true,
    description: '跨语言克隆经典款（需指定 language）（24kHz）',
    emoji: '🌐',
    gradient: 'linear-gradient(135deg, #43e97b 0%, #38f9d7 100%)',
    category: 'tts',
    profile: {
      idea: 'Coqui XTTS v2：开源社区最广泛使用的跨语言克隆模型（GPT-2 mel-code + HiFi-GAN），17 语言',
      source: 'Coqui XTTS v2',
      features: ['17 语言跨语言克隆（中文/英语/日语/韩语等）', '克隆只需 6 秒参考音频'],
      issues: [
        'language 默认 en——中文必须显式选 zh-cn，否则按英文发音规则读中文',
        '不支持无参考合成（纯克隆模型）',
      ],
    },
    usage: {
      steps: ['选择说话人 → 选择文本语言 → 输入文本 → 生成'],
      tips: ['中文文本务必选「中文 zh-cn」，这是最常见的翻车点'],
    },
    modes: [
      {
        value: 'voice_clone',
        label: '声音克隆',
        fields: [
          textField(),
          speakerField(),
          {
            name: 'language', label: '文本语言', type: 'select',
            options: [
              { value: 'zh-cn', label: '中文（必选此项合成中文）' },
              { value: 'en', label: '英语' },
              { value: 'ja', label: '日语' },
              { value: 'ko', label: '韩语' },
              { value: 'es', label: '西班牙语' },
              { value: 'fr', label: '法语' },
              { value: 'de', label: '德语' },
              { value: 'it', label: '意大利语' },
              { value: 'pt', label: '葡萄牙语' },
              { value: 'ru', label: '俄语' },
              { value: 'ar', label: '阿拉伯语' },
              { value: 'hi', label: '印地语' },
            ],
            defaultValue: 'zh-cn',
          },
        ],
      },
    ],
    batchModes: ['voice_clone'],
  },

  // ==================== v0.9.7 新增原生 TTS（2026-12-04） ====================
  {
    key: 'audiocpp_voxmel',
    name: 'VoxMel',
    description: '0.6B 中英克隆 · 小波分解连续 AR（24kHz）',
    emoji: '🌊',
    gradient: 'linear-gradient(135deg, #667eea 0%, #764ba2 100%)',
    category: 'tts',
    profile: {
      idea: 'VoxMel 0.6B：小波因子分解的连续自回归 TTS，Qwen2 骨干 + Vocos 声码器，中英双语合成与克隆',
      source: 'audio.cpp VoxMel（v0.9.6 新增）',
      features: ['中英双语（zh/en）', '克隆需逐字匹配的参考文字稿', '长文本框架级分块'],
      issues: ['克隆要求参考稿与参考音频逐字对应，缺失时 server 500'],
    },
    usage: {
      steps: [
        '文本合成：输入文本 → 生成',
        '声音克隆：选带精确参考文字稿的说话人 → 输入文本 → 生成',
      ],
    },
    modes: [
      { value: 'tts', label: '文本合成', fields: [textField()] },
      { value: 'voice_clone', label: '声音克隆', fields: [textField(), speakerField('需带逐字匹配的参考文字稿')] },
    ],
    batchModes: ['tts', 'voice_clone'],
  },

  {
    key: 'audiocpp_m5',
    name: 'M5-TTS',
    description: '50M 多语克隆 · 粤语/川话支持（Qwen3 codec）',
    emoji: '🎯',
    gradient: 'linear-gradient(135deg, #f093fb 0%, #f5577c 100%)',
    category: 'tts',
    profile: {
      idea: 'M5-TTS 50M VoiceClone：Llama 时序骨干 + Qwen3 12.5Hz 语音 codec，含粤语、四川话八语言',
      source: 'audio.cpp M5-TTS（v0.9.6 新增）',
      features: ['zh/yue/zh-Sichuan/en/de/fr/ja/ko', '克隆需参考音频 + 准确转录', '支持流式模式'],
      issues: ['中文前端归一化不完全等价上游 WeText（其他语言请输入已归一化文本）'],
    },
    usage: {
      steps: [
        '克隆：选带精确参考文字稿的说话人 → 选语言 → 输入文本 → 生成',
      ],
    },
    modes: [
      {
        value: 'voice_clone',
        label: '声音克隆',
        fields: [
          textField(),
          speakerField('需带准确参考文字稿'),
          {
            name: 'language', label: '文本语言', type: 'select',
            options: [
              { value: 'zh', label: '中文' },
              { value: 'yue', label: '粤语' },
              { value: 'zh-Sichuan', label: '四川话' },
              { value: 'en', label: '英语' },
              { value: 'de', label: '德语' },
              { value: 'fr', label: '法语' },
              { value: 'ja', label: '日语' },
              { value: 'ko', label: '韩语' },
            ],
            defaultValue: 'zh',
          },
        ],
      },
    ],
    batchModes: ['voice_clone'],
  },

  {
    key: 'audiocpp_tinyvoca',
    name: 'TinyVoca',
    description: '4.5M 超轻量英文 TTS · 双音色（CPU 可跑）',
    emoji: '🐜',
    gradient: 'linear-gradient(135deg, #30cfd0 0%, #330867 100%)',
    category: 'tts',
    profile: {
      idea: 'tiny-voca：4.5M 参数英文 TTS，自带 dizione 音素化器全内嵌 GGUF，为 CPU 设计',
      source: 'audio.cpp tiny-voca（v0.9.6 新增）',
      features: ['仅 24MB 权重', 'M2/F2 双内置音色', '语速/音高可控'],
      issues: ['仅英文（其他语言拒绝推理）'],
    },
    usage: {
      steps: ['选音色 → 输入英文文本 → 生成'],
    },
    modes: [
      {
        value: 'builtin_voice',
        label: '内置音色',
        fields: [
          textField('Hello! This is tiny voca...'),
          {
            name: 'voice_id', label: '音色', type: 'select',
            options: [
              { value: 'M2', label: 'M2 · 男声' },
              { value: 'F2', label: 'F2 · 女声' },
            ],
            defaultValue: 'M2',
          },
          speedField(1.0),
        ],
      },
    ],
    batchModes: ['builtin_voice'],
  },

  {
    key: 'audiocpp_kitten2mini',
    name: 'KittenTTS2 Mini',
    description: 'Kitten TTS 2 Mini 变体 · 内置音色版',
    emoji: '🐈',
    gradient: 'linear-gradient(135deg, #a8edea 0%, #fed6e3 100%)',
    category: 'tts',
    profile: {
      idea: 'Kitten TTS 2 Mini：KittenTTS2 的轻量 Mini 变体包（Q8），内置预制音色即选即用',
      source: 'audio.cpp KittenTTS 2 Mini（v0.9.7 新增）',
      features: ['内置预制音色', '与 KittenTTS2 同源架构、更小权重'],
      issues: [],
    },
    usage: {
      steps: ['选音色 → 输入文本 → 生成'],
    },
    modes: [
      {
        value: 'builtin_voice',
        label: '内置音色',
        fields: [
          textField(),
          {
            name: 'voice_id', label: '音色', type: 'select',
            options: [
              { value: 'Bella', label: 'Bella' },
              { value: 'Jasper', label: 'Jasper' },
              { value: 'Luna', label: 'Luna' },
              { value: 'Bruno', label: 'Bruno' },
              { value: 'Rosie', label: 'Rosie' },
              { value: 'Hugo', label: 'Hugo' },
              { value: 'Kiki', label: 'Kiki' },
              { value: 'Leo', label: 'Leo' },
            ],
            defaultValue: 'Luna',
          },
        ],
      },
    ],
    batchModes: ['builtin_voice'],
  },

  // ==================== small_tts 4.6M 轻量多语言 TTS（audio.cpp 社区模型移植，本地实验） ====================
  {
    key: 'audiocpp_smalltts',
    name: 'small_tts_CPP',
    description: '4.6M 参数微型多语言 TTS · 中/英前端 · CPU 实时（RTF 0.1，arXiv:2612.24460）',
    emoji: '🐜',
    gradient: 'linear-gradient(135deg, #a8edea 0%, #fed6e3 100%)',
    category: 'tts',
    profile: {
      idea: 'tiny-voca：4 层 phoneme encoder + duration predictor + 解析式 source-filter 声码器，704 个内置音色（88 voices × 8 语言），4.6M 参数 21MB GGUF 全 CPU 实时',
      source: 'andrijaster/small_tts（audio.cpp 社区模型移植，PolyForm Noncommercial——仅限本地实验）',
      features: [
        '中文（pypinyin 词典 G2P + 三声连读变调）与英文（espeak-ng）前端',
        '704 内置音色跨语言组合（任意 voice × 任意语言，如德语音色读中文）',
        '语速 / 音高偏移 / 音域范围 / 种子四参数可控',
        'RTF 0.1 全 CPU 实时，21MB 显存零占用——端侧部署参考基线',
      ],
      issues: [
        '音质为轻量模型水平，适合端侧/嵌入式场景对比评测，不宜替代大模型',
        '权重非商用许可：仅限本地实验评测，不入正式服务分发',
      ],
    },
    usage: {
      steps: [
        '选语言（中文/英文，前端自动判定也可） → 选音色（88 voices，f=女 m=男） → 输入文本 → 生成',
        '语速 >1 加快；音高偏移 0.058≈半音；音域 <1 压抑语调 >1 夸张语调',
      ],
    },
    modes: [
      {
        value: 'tts',
        label: '语音合成',
        fields: [
          textField(),
          {
            name: 'voice', label: '音色', type: 'select',
            options: [
              { value: 'fleurs_zh_f01_zh', label: 'zh-f01 女声' },
              { value: 'fleurs_zh_f02_zh', label: 'zh-f02 女声' },
              { value: 'fleurs_zh_m01_zh', label: 'zh-m01 男声' },
              { value: 'fleurs_zh_m02_zh', label: 'zh-m02 男声' },
              { value: 'fleurs_zh_m03_zh', label: 'zh-m03 男声' },
              { value: 'clartts_m1_zh', label: 'clartts-m1 男声' },
              { value: 'fleurs_en_f01_en', label: 'en-f01 女声' },
              { value: 'fleurs_en_f02_en', label: 'en-f02 女声' },
              { value: 'fleurs_en_f03_en', label: 'en-f03 女声' },
              { value: 'fleurs_en_m01_en', label: 'en-m01 男声' },
              { value: 'fleurs_en_m02_en', label: 'en-m02 男声' },
              { value: 'ljspeech_f1_en', label: 'ljspeech 女声' },
            ],
            defaultValue: 'fleurs_zh_f01_zh',
            help: '88 音色 × 8 语言共 704 组合，此处列常用项；完整名单见模型文档',
          },
          {
            name: 'speed', label: '语速', type: 'number',
            defaultValue: 1.0, min: 0.25, max: 4, step: 0.05,
          },
          {
            name: 'pitch_shift', label: '音高偏移（0.058≈半音）', type: 'number',
            defaultValue: 0, min: -1, max: 1, step: 0.01,
          },
          {
            name: 'pitch_range', label: '音域范围（<1 抑郁 / >1 夸张）', type: 'number',
            defaultValue: 1, min: 0, max: 3, step: 0.05,
          },
          { name: 'seed', label: '随机种子（留空随机）', type: 'number' },
        ],
      },
    ],
    batchModes: ['tts'],
  },

  // ==================== 同源 CPP 版（audio.cpp 实现的、Python 侧也有微服务的方案） ====================
  {
    key: 'audiocpp_cosyvoice3',
    name: 'CosyVoice 3_CPP',
    description: '克隆质量全场第一梯队 + 最快速度（RTF 0.12，9.7× 快于 Python 版）',
    emoji: '🍂',
    gradient: 'linear-gradient(135deg, #f6d365 0%, #fda085 100%)',
    category: 'tts',
    profile: {
      idea: '阿里 CosyVoice 第三代：流匹配解码 + 语义 token AR，q8 量化下克隆相似度反而高于 Python 版 CosyVoice v1',
      source: '阿里 CosyVoice 3',
      features: [
        '克隆 TCF 0.82 追平全场第一 IndexTTS',
        '17 种方言指令（广东/四川/上海/东北/贵州/云南/江西话等），芯片点击即用',
        'zero_shot / instruct 双模板，语气/语速/音量可控',
        'RTF 0.12，实时交互可用',
      ],
      issues: ['与 Python 版 CosyVoice v1 是两代模型，升级换代关系而非量化关系'],
    },
    usage: {
      steps: [
        '克隆：选说话人 → 输入文本',
        '方言：切到「指令控制」→ 点击方言芯片（自动按训练句式写入指令）→ 输入文本',
        '指令：也可手写自然语言描述音色（如"温柔的年轻女声，请非常开心地说一句话"）',
      ],
    },
    modes: [
      {
        value: 'voice_clone',
        label: '零样本克隆',
        fields: [
          textField(),
          speakerField('参考音色（克隆源）'),
          { name: 'seed', label: 'Seed', type: 'text', placeholder: '留空随机' },
        ],
      },
      {
        value: 'instruct',
        label: '指令控制',
        // CPP 版 instruct 模板服务端必校验参考音频（与上游 Python 版不同——上游 instruct2 可无参考）
        description: '自然语言描述音色或点击芯片快速拼指令；参考音频决定底层音色，指令叠加方言/语气等风格',
        fields: [
          textField(),
          speakerField('基础音色（必选，指令在此音色上叠加风格）'),
          attrChipsField('instruct', COSY3_INSTRUCT_CHIPS,
            '方言/语气/语速/音量芯片来自上游训练指令表，点击即按训练句式写入；可再手动补充（如性别年龄）'),
          { name: 'instruct', label: '音色指令', type: 'textarea', placeholder: '如：请用广东话表达，或：一个温柔的中年女声，请非常开心地说一句话', full: true, required: true },
          { name: 'seed', label: 'Seed', type: 'text', placeholder: '留空随机' },
        ],
      },
    ],
    batchModes: ['voice_clone', 'instruct'],
  },

  {
    key: 'audiocpp_breeze',
    name: 'Breeze TTS 2_CPP',
    description: '克隆相似度略高于 Python 版 + 5.6× 提速',
    emoji: '🌬️',
    gradient: 'linear-gradient(135deg, #4facfe 0%, #30cfd0 100%)',
    category: 'tts',
    profile: {
      idea: '1B llama backbone + 16 codebook 音频头 + mimi codec，q8 克隆 TCF 0.63 vs Python 0.60',
      source: 'BreezeBlue 开源',
      features: ['克隆无损反超', '指令控制', '流式低延迟'],
      issues: ['随机赛道无 Python 版数据可比', '权重研究/非商业许可'],
    },
    usage: {
      steps: ['克隆：选说话人 → 输入文本', '音色设计：描述音色 → 输入文本'],
    },
    modes: [
      {
        value: 'voice_clone',
        label: '声音克隆',
        fields: [textField(), speakerField()],
      },
      {
        value: 'tts_plain',
        label: '纯文本合成',
        fields: [textField()],
      },
      {
        value: 'voice_design',
        label: '音色设计',
        fields: [
          textField(),
          { name: 'instruct', label: '音色描述', type: 'textarea', placeholder: '如：一位温柔自信的年轻女性，声音清晰，语气亲切', full: true, required: true },
        ],
      },
    ],
    batchModes: ['voice_clone', 'tts_plain'],
  },

  {
    key: 'audiocpp_firered3',
    name: 'FireRedTTS3_CPP',
    description: '四模式与 Python 版同构 + 7.8× 提速，克隆基本无损',
    emoji: '🔥',
    gradient: 'linear-gradient(135deg, #ff512f 0%, #f09819 100%)',
    category: 'tts',
    profile: {
      idea: '小红书 FireRedTTS3 Instruct：DiT flow-matching 统一生成/设计/编辑，q8 克隆 TCF 0.75 vs Python 0.77',
      source: 'FireRedTeam FireRedTTS3',
      features: ['克隆 / 音色设计 / 语义编辑 / 声学编辑四模式', '7.8× 提速'],
      issues: ['编辑模式操作语义与 audiocpp_firered（FireRedAudio）相同：voice_ref 为待编辑原音频'],
    },
    usage: {
      steps: [
        '克隆：选说话人 → 输入文本',
        '音色设计：描述音色 + 输入文本',
        '语义编辑：选"原音频对应说话人" + 填原文稿 → 输入新内容',
        '声学编辑：选"原音频对应说话人" + 输入原句 → 描述目标音色',
      ],
    },
    modes: [
      {
        value: 'voice_clone',
        label: '声音克隆',
        fields: [textField(), speakerField()],
      },
      {
        value: 'voice_design',
        label: '音色设计',
        fields: [
          textField(),
          { name: 'instruct', label: '音色/风格描述', type: 'textarea', placeholder: '如：温柔的女声，语速平缓', full: true, required: true },
        ],
      },
      {
        value: 'semantic_edit',
        label: '语义编辑',
        description: '改内容保音色：voice_ref 为待编辑的原音频',
        fields: [
          { name: 'text', label: '新内容', type: 'textarea', required: true },
          speakerField('原音频对应说话人（提供原音频）'),
          { name: 'reference_text', label: '原音频的文字稿', type: 'textarea', full: true, placeholder: '原音频里说的内容（逐字转录）', required: true },
        ],
      },
      {
        value: 'acoustic_edit',
        label: '声学编辑',
        description: '改音色保内容：同一句话换个声音读',
        fields: [
          { name: 'text', label: '原句内容', type: 'textarea', required: true },
          speakerField('原音频对应说话人（提供原音频）'),
          { name: 'instruct', label: '目标音色描述（可选）', type: 'textarea', placeholder: '如：换成温柔女声，语速稍慢', full: true },
        ],
      },
    ],
    batchModes: ['voice_clone', 'voice_design'],
  },

  {
    key: 'audiocpp_dots',
    name: 'dots.tts_CPP',
    description: '克隆无损 + WER 大幅优于 Python 版（0.09 vs 0.61）',
    emoji: '✨',
    gradient: 'linear-gradient(135deg, #a18cd1 0%, #fbc2eb 100%)',
    category: 'tts',
    profile: {
      idea: 'dots.tts SOAR 流匹配 + 芯片组 codec，q8 克隆 TCF 0.73 vs Python 0.74，清晰度远超 Python 版',
      source: 'rednote-hilab dots.tts',
      features: ['克隆清晰度第一梯队（WER 0.09）', '指令控制模式'],
      issues: ['随机赛道音质退化明显（UTMOS 1.22 vs 1.75），随机生成请用 Python 版'],
    },
    usage: {
      steps: ['克隆：选说话人 → 输入文本', '指令控制：描述语气 → 输入文本'],
    },
    modes: [
      {
        value: 'voice_clone',
        label: '声音克隆',
        fields: [
          textField(),
          speakerField(),
          { name: 'speaker_scale', label: '音色贴合强度', type: 'slider', min: 0.5, max: 2.0, step: 0.1, defaultValue: 1.0 },
          { name: 'seed', label: 'Seed', type: 'text', placeholder: '留空随机' },
        ],
      },
      {
        value: 'instruct',
        label: '指令控制',
        fields: [
          textField(),
          { name: 'instruct', label: '指令', type: 'textarea', placeholder: '如：用温柔的语气说', full: true, required: true },
          { name: 'seed', label: 'Seed', type: 'text', placeholder: '留空随机' },
        ],
      },
    ],
    batchModes: ['voice_clone', 'instruct'],
  },

  {
    key: 'audiocpp_ming3',
    name: 'Ming-3.0_CPP',
    description: '七模式与 Python 版同构（注意已知空音频 bug）',
    emoji: '🔊',
    gradient: 'linear-gradient(135deg, #667eea 0%, #764ba2 100%)',
    category: 'tts',
    profile: {
      idea: '蚂蚁 Ming-3.0-TTS 0.5B：模板化条件（情感/方言/基础属性/音色设计/freeform）与 Python 版七模式一一对应',
      source: '蚂蚁 Ming-3.0-TTS',
      features: ['情感标签 / 方言（川渝、粤语）/ 内置音色', 'speed/pitch/volume 三档属性'],
      issues: [
        '已知 bug：男声读日期/长数字文本可能输出空音频（天梯榜实测），生成失败请重试',
        '克隆相似度低于 Python 版（TCF 0.59 vs 0.71），优先克隆请用 Python 版',
        '不支持 48kHz 参考音频',
      ],
    },
    usage: {
      steps: [
        '克隆：选说话人（需精确参考文字稿）→ 输入文本',
        '情感模式：输入情感标签（如"开心"）+ 文本',
        '方言：选川渝/粤语 + 文本',
        '内置音色：选灵小柔等付费级音色 + 文本',
      ],
    },
    modes: [
      {
        value: 'voice_clone',
        label: '声音克隆',
        fields: [textField(), speakerField('克隆说话人（需带精确参考文字稿）')],
      },
      {
        value: 'emotion',
        label: '情感合成',
        fields: [
          textField(),
          { name: 'emotion', label: '情感标签', type: 'text', placeholder: '如：开心、悲伤、愤怒', required: true },
        ],
      },
      {
        value: 'dialect',
        label: '方言合成',
        fields: [
          textField(),
          {
            name: 'dialect', label: '方言', type: 'select', required: true,
            options: [
              { value: 'chuanyu dialect', label: '川渝方言' },
              { value: 'cantonese', label: '粤语' },
            ],
          },
        ],
      },
      {
        value: 'voice_design',
        label: '音色设计',
        fields: [
          textField(),
          { name: 'instruct', label: '音色描述', type: 'textarea', placeholder: '如：一位温柔自信的年轻女性', full: true, required: true },
        ],
      },
      {
        value: 'freeform',
        label: '自然语言指令',
        fields: [
          textField(),
          { name: 'instruct', label: '指令', type: 'textarea', placeholder: '如：用兴奋的语气快速地说', full: true, required: true },
        ],
      },
      {
        value: 'basic',
        label: '基础属性',
        fields: [
          textField(),
          { name: 'speed', label: '语速', type: 'select', options: [{ value: '', label: '默认' }, { value: '慢速', label: '慢速' }, { value: '中速', label: '中速' }, { value: '快速', label: '快速' }] },
          { name: 'pitch', label: '音调', type: 'select', options: [{ value: '', label: '默认' }, { value: '低', label: '低' }, { value: '中', label: '中' }, { value: '高', label: '高' }] },
          { name: 'volume', label: '音量', type: 'select', options: [{ value: '', label: '默认' }, { value: '低', label: '低' }, { value: '中', label: '中' }, { value: '高', label: '高' }] },
        ],
      },
      {
        value: 'ip',
        label: '内置英文音色',
        fields: [
          textField(),
          {
            name: 'voice_id', label: '英文音色', type: 'select', required: true,
            options: [
              { value: 'US_Emma', label: 'US Emma（美式女声）' },
              { value: 'US_James', label: 'US James（美式男声）' },
              { value: 'UK_George', label: 'UK George（英式男声）' },
              { value: 'UK_Charlotte', label: 'UK Charlotte（英式女声）' },
            ],
          },
        ],
      },
    ],
    batchModes: ['voice_clone', 'voice_design', 'emotion'],
  },

  {
    key: 'audiocpp_qwen3',
    name: 'Qwen3-TTS_CPP',
    description: 'VoiceDesign 变体：描述音色 + 22.8× 提速',
    emoji: '🧠',
    gradient: 'linear-gradient(135deg, #00c6ff 0%, #0072ff 100%)',
    category: 'tts',
    profile: {
      idea: '通义 Qwen3-TTS 1.7B 12Hz VoiceDesign 变体（GGUF），随机赛道 UTMOS 2.60 vs Python 2.28',
      source: '阿里 Qwen3-TTS',
      features: ['音色描述生成', '随机音质反超 Python 版'],
      issues: ['此变体为 voicedesign 特化，克隆能力弱于 Python 版主模型', '内置预设音色名与 Python 版 CustomVoice 不完全一致'],
    },
    usage: {
      steps: ['音色设计：描述音色 + 输入文本', '纯文本：直接输入文本（自动随机音色）'],
    },
    modes: [
      {
        value: 'voice_design',
        label: '音色设计',
        fields: [
          textField(),
          { name: 'instruct', label: '音色描述', type: 'textarea', placeholder: '如：温柔亲切的女性声音', full: true, required: true },
          { name: 'seed', label: 'Seed', type: 'text', placeholder: '留空随机' },
        ],
      },
      {
        value: 'tts_plain',
        label: '纯文本合成',
        fields: [textField(), { name: 'seed', label: 'Seed', type: 'text', placeholder: '留空随机' }],
      },
    ],
    batchModes: ['tts_plain', 'voice_design'],
  },

  {
    key: 'audiocpp_voxcpm2',
    name: 'VoxCPM 2_CPP',
    description: 'ultimate_clone 续写式克隆（量化版音色保真有损）',
    emoji: '🎙️',
    gradient: 'linear-gradient(135deg, #30cfd0 0%, #330867 100%)',
    category: 'tts',
    profile: {
      idea: 'VoxCPM 第二代：ultimate_clone 把参考音频本身作为续写 prompt 实现极高相似度（Python 版同款模式）',
      source: 'OpenVox/VoxCPM 2',
      features: ['ultimate_clone 高保真克隆', '设计模式'],
      issues: ['q8 量化损伤音色保真：克隆 TCF 0.59 vs Python 0.72——追求相似度请用 Python 版'],
    },
    usage: {
      steps: ['克隆：选说话人 → 输入文本', '音色设计：描述音色 → 输入文本'],
    },
    modes: [
      {
        value: 'voice_clone',
        label: '声音克隆',
        fields: [
          textField(),
          speakerField(),
          { name: 'ultimate_clone', label: '极致克隆模式', type: 'select', options: [{ value: 'true', label: '开启（参考音频作为续写 prompt，相似度最高）' }, { value: '', label: '标准克隆' }], defaultValue: 'true' },
          { name: 'seed', label: 'Seed', type: 'text', placeholder: '留空随机' },
        ],
      },
      {
        value: 'voice_design',
        label: '音色设计',
        fields: [
          textField(),
          { name: 'instruct', label: '音色描述', type: 'textarea', placeholder: '如：低沉磁性的男声', full: true, required: true },
        ],
      },
    ],
    batchModes: ['voice_clone'],
  },

  {
    key: 'audiocpp_fish',
    name: 'Fish Audio_CPP',
    description: 'Fish Audio S2-Pro 量化版（与 Python 版 FishSpeech 不同代）',
    emoji: '🐟',
    gradient: 'linear-gradient(135deg, #43e97b 0%, #38f9d7 100%)',
    category: 'tts',
    profile: {
      idea: 'Fish Audio S2-Pro GGUF：语义 token AR + 多参考条件（multi_reference_cond）',
      source: 'Fish Audio',
      features: ['多参考音频提升相似度', '长文本分块'],
      issues: [
        '与 Python 版 FishSpeech 不是同一代模型（S2-Pro vs 开源 Fish-Speech），A/B 分差不代表量化损失',
        '克隆需要 reference_text（后端自动从说话人资料注入）',
      ],
    },
    usage: {
      steps: ['选说话人 → 输入文本（克隆需逐字参考稿，自动注入）'],
    },
    modes: [
      {
        value: 'voice_clone',
        label: '声音克隆',
        fields: [
          textField(),
          speakerField('参考音色（后端自动注入其参考文字稿）'),
          { name: 'temperature', label: '温度', type: 'slider', min: 0.1, max: 1.5, step: 0.05, defaultValue: 0.8 },
          { name: 'top_p', label: 'Top-P', type: 'slider', min: 0.1, max: 1.0, step: 0.05, defaultValue: 0.8 },
          { name: 'seed', label: 'Seed', type: 'text', placeholder: '留空随机' },
        ],
      },
    ],
    batchModes: ['voice_clone'],
  },

  {
    key: 'audiocpp_auk',
    name: 'AuK_CPP',
    description: 'AuK 量化版：23.3× 提速（裸文本会被当转写指令，后端已自动拼模板）',
    emoji: '🐦',
    gradient: 'linear-gradient(135deg, #f093fb 0%, #f5576c 100%)',
    category: 'tts',
    profile: {
      idea: 'AuK-Base/Flash 双档：Euler 采样 + sway 采样系数，q8 随机赛道 UTMOS 1.95 vs Python 1.71',
      source: 'AuK',
      features: ['随机音质反超 Python 版', '速度快 23×'],
      issues: [
        '克隆相似度低于 Python 版（TCF 0.67 vs 0.75）',
        'text 必须是完整上游指令模板——后端已自动拼接 `Say the following with the same voice: "..."`，用户无感',
      ],
    },
    usage: {
      steps: ['克隆：选说话人 → 输入文本（模板自动拼接）'],
    },
    modes: [
      {
        value: 'voice_clone',
        label: '声音克隆',
        fields: [
          textField(),
          speakerField(),
          { name: 'duration_sec', label: '目标时长（秒，可选）', type: 'number', min: 1, max: 120, step: 1, placeholder: '留空自动' },
          { name: 'guidance_scale', label: '引导强度', type: 'slider', min: 0.1, max: 4.0, step: 0.1, defaultValue: 2.0 },
          { name: 'seed', label: 'Seed', type: 'text', placeholder: '留空随机' },
        ],
      },
    ],
    batchModes: ['voice_clone'],
  },

  // ==================== audio.cpp 音乐/音效生成（GGUF，/v1/tasks/run 端点） ====================
  // 与 TTS 引擎差异：走任务型端点（JSON 进 JSON 出），输出不做 ASR 内容校验。
  // VC 人声转换因需音频上传走 specialViews（VoiceConvertView），不在此注册。

  {
    key: 'audiocpp_heartmula',
    name: 'HeartMuLa_CPP',
    description: '音乐生成：tags/歌词 → 完整歌曲（支持中文）',
    emoji: '❤️‍🔥',
    gradient: 'linear-gradient(135deg, #ee0979 0%, #ff6a00 100%)',
    category: 'music',
    profile: {
      idea: '音乐语言模型：tags（风格标签）+ lyrics（歌词）双通道条件，默认 120 秒',
      source: 'audio.cpp HeartMuLa',
      features: ['tags 风格标签控制曲风', '支持中文歌词', '可调时长/温度/引导强度'],
      issues: ['生成 120s 歌曲需数分钟，请耐心等待'],
    },
    usage: {
      steps: ['输入风格标签（如：pop, ballad, female vocal）→ 可选填歌词 → 生成'],
    },
    modes: [
      {
        value: 'music',
        label: '音乐生成',
        fields: [
          { ...textField(), label: '风格标签（tags，逗号分隔）', placeholder: 'pop, ballad, chinese, female vocal', example: 'pop, ballad, chinese, female vocal, emotional' },
          { name: 'lyrics', label: '歌词（可选，留空纯音乐）', type: 'textarea', full: true, placeholder: '[verse]\n夜色温柔...\n[chorus]\n...', example: '[verse]\n夜色温柔 路灯把影子拉长\n你的笑还留在昨天\n[chorus]\n如果时光能够倒转\n我想再陪你走一遍' },
          { name: 'duration_sec', label: '时长（秒）', type: 'slider', min: 10, max: 300, step: 10, defaultValue: 120 },
          { name: 'guidance_scale', label: '引导强度', type: 'slider', min: 0.5, max: 4.0, step: 0.1, defaultValue: 1.5 },
          { name: 'seed', label: 'Seed', type: 'text', placeholder: '留空随机' },
        ],
      },
    ],
    batchModes: ['music'],
  },

  {
    key: 'audiocpp_midashenglm',
    name: 'MiDashengLM_CPP',
    description: '音乐生成：文本描述 → 歌曲（中文优化）',
    emoji: '🎼',
    gradient: 'linear-gradient(135deg, #2af598 0%, #009efd 100%)',
    category: 'music',
    profile: {
      idea: '小米 Dasheng 音乐生成模型 GGUF 版，中文描述直出歌曲',
      source: 'audio.cpp MiDashengLM-Gen',
      features: ['中文自然语言描述生成音乐', '可调时长与引导强度'],
      issues: [],
    },
    usage: {
      steps: ['用自然语言描述想要的音乐 → 生成'],
    },
    modes: [
      {
        value: 'music',
        label: '音乐生成',
        fields: [
          { ...textField(), label: '音乐描述', placeholder: '一首轻快的中文流行歌曲，女声，节奏明快', example: '一首轻快的中文流行歌曲，女声，节奏明快，副歌有明亮的吉他扫弦和和声', full: true },
          { name: 'duration_sec', label: '时长（秒）', type: 'slider', min: 10, max: 300, step: 10, defaultValue: 60 },
          { name: 'guidance_scale', label: '引导强度', type: 'slider', min: 0.5, max: 4.0, step: 0.1, defaultValue: 1.0 },
          { name: 'seed', label: 'Seed', type: 'text', placeholder: '留空随机' },
        ],
      },
    ],
    batchModes: ['music'],
  },

  {
    key: 'audiocpp_acestep',
    name: 'ACE-Step_CPP',
    description: '音乐生成 50+ 语言：tags + 歌词 → 歌曲（turbo 8 步）',
    emoji: '🚀',
    gradient: 'linear-gradient(135deg, #30cfd0 0%, #330867 100%)',
    category: 'music',
    profile: {
      idea: 'ACE-Step v1.5 turbo：8 步扩散采样，50+ 语言歌词，BPM/调号/拍号可控',
      source: 'audio.cpp ACE-Step1.5 turbo',
      features: ['8 步极速采样', 'BPM/调号/拍号精细控制', '负向提示词'],
      issues: ['enable_thinking 开启时首字延迟增加'],
    },
    usage: {
      steps: ['风格标签 + 歌词 → 生成（可设 BPM/调号/拍号）'],
    },
    modes: [
      {
        value: 'music',
        label: '音乐生成',
        fields: [
          { ...textField(), label: '风格标签（tags）', placeholder: 'pop, rock, chinese, male vocal', example: 'pop, rock, chinese, male vocal, energetic, electric guitar' },
          { name: 'lyrics', label: '歌词（可选）', type: 'textarea', full: true, placeholder: '[verse]\n...', example: '[verse]\n穿过城市的霓虹\n引擎轰鸣像心跳\n[chorus]\n把音量调到最大\n让全世界都听到' },
          { name: 'language', label: '歌词语言', type: 'select', options: [
            { value: '', label: '自动' }, { value: 'zh', label: '中文' }, { value: 'en', label: '英文' },
            { value: 'ja', label: '日文' }, { value: 'ko', label: '韩文' },
          ] },
          { name: 'duration_sec', label: '时长（秒）', type: 'slider', min: 10, max: 300, step: 10, defaultValue: 60 },
          { name: 'bpm', label: 'BPM（可选）', type: 'number', min: 40, max: 240, placeholder: '留空自动' },
          { name: 'negative_prompt', label: '负向提示（可选）', type: 'text', placeholder: '如: noisy, distorted' },
          { name: 'seed', label: 'Seed', type: 'text', placeholder: '留空随机' },
        ],
      },
    ],
    batchModes: ['music'],
  },

  {
    key: 'audiocpp_acemusic',
    name: 'ACE-Music_CPP',
    description: '整曲音乐生成：caption + 歌词 → 完整歌曲（48kHz 立体声）',
    emoji: '🎼',
    gradient: 'linear-gradient(135deg, #ff6ec4 0%, #7873f5 100%)',
    category: 'music',
    profile: {
      idea: 'ACE-Music V1 Flash：looped Qwen3.5 规划器 + 2B flow-matching DiT + 卷积解码器三段链路',
      source: 'audio.cpp ACE-Music V1 Flash（本地 GGUF 移植）',
      features: ['CoT 规划（BPM/调号/拍号自动决策）', '48kHz 立体声整曲输出', 'euler/ab3 采样器可切换'],
      issues: ['三模型共约 15GB 显存，首次懒加载较慢', '歌曲时长上限 600 秒'],
    },
    usage: {
      steps: ['风格 caption（必填）+ 歌词（可选，留空则纯音乐）→ 生成'],
    },
    modes: [
      {
        value: 'music',
        label: '音乐生成',
        fields: [
          { ...textField(), label: '风格描述（caption）', placeholder: '一首充满能量的电子舞曲，强劲的鼓点，明亮的合成器', example: 'Genre: funk\nMood: groovy, upbeat\nInstruments: slap bass, brass stabs, rhythmic clavinet, tight drums\nVocals: none (instrumental)\nTempo feel: mid-uptempo danceable', full: true },
          { name: 'lyrics', label: '歌词（可选）', type: 'textarea', full: true, placeholder: '[verse]\n...\n留空或纯段落标签 = 纯音乐', example: '[Intro]\n[Verse]\n夜色温柔 灯光闪烁\n脚步跟着节奏摇摆\n[Chorus]\n就趁今夜 把烦恼放开\n让音乐带着我们飞翔' },
          { name: 'duration', label: '时长（秒）', type: 'slider', min: 30, max: 600, step: 10, defaultValue: 120 },
          { name: 'steps', label: 'DiT 步数', type: 'slider', min: 8, max: 50, step: 2, defaultValue: 16 },
          { name: 'sampler', label: '采样器', type: 'select', options: [
            { value: 'euler', label: 'euler' }, { value: 'ab3', label: 'ab3' },
          ] },
          { name: 'seed', label: 'Seed', type: 'text', placeholder: '留空随机' },
        ],
      },
    ],
    batchModes: ['music'],
  },

  {
    key: 'audiocpp_controlfoley',
    name: 'ControlFoley_CPP',
    description: '音效生成：文字描述 → 高保真音效（可选视频驱动）',
    emoji: '🎬',
    gradient: 'linear-gradient(135deg, #f7971e 0%, #ffd200 100%)',
    category: 'music',
    profile: {
      idea: 'Foley 音效生成：文字描述（或视频驱动）生成拟音，44kHz 高保真',
      source: 'audio.cpp ControlFoley large',
      features: ['文字描述生成音效', '负向提示词控制', '44kHz 高采样率'],
      issues: ['权重 12.6GB，首次懒加载约 1-2 分钟'],
    },
    usage: {
      steps: ['描述想要的音效（如：雨滴打在铁皮屋顶）→ 生成'],
    },
    modes: [
      {
        value: 'sfx',
        label: '音效生成',
        fields: [
          { ...textField(), label: '音效描述', placeholder: '雨滴打在铁皮屋顶，密集，远处有雷声', example: '雨滴打在铁皮屋顶，密集，远处有雷声，偶尔有风声', full: true },
          { name: 'duration_sec', label: '时长（秒）', type: 'slider', min: 1, max: 30, step: 1, defaultValue: 8 },
          { name: 'num_inference_steps', label: '推理步数', type: 'slider', min: 10, max: 50, step: 5, defaultValue: 25 },
          { name: 'guidance_scale', label: '引导强度', type: 'slider', min: 1.0, max: 10.0, step: 0.5, defaultValue: 4.5 },
          { name: 'negative_prompt', label: '负向提示（可选）', type: 'text', placeholder: '如: speech, music' },
          { name: 'seed', label: 'Seed', type: 'text', placeholder: '留空随机' },
        ],
      },
    ],
    batchModes: ['sfx'],
  },
]

/** 需要独立 Vue 视图的非标准引擎（上传/训练/多步流程），路由层用 */
export interface SpecialViewMeta {
  key: string
  name: string
  description: string
  emoji: string
  gradient: string
  /** 与 EngineConfig.hidden 同义：首页/导航隐藏但路由保留可回滚 */
  hidden?: boolean
  /** 功能分类（首页分组展示用），默认 tts */
  category?: EngineCategory
  /** 视图组件文件名（src/views/ 下）；external 入口可省略 */
  view?: string
  /** 外链入口：不注册 Vue 视图，卡片直接跳转（用于挂载独立系统） */
  external?: boolean
  externalUrl?: string
}

/** 首页分组定义：顺序即展示顺序 */
export const CATEGORY_META: Record<EngineCategory, { label: string; description: string }> = {
  tts: { label: '🗣️ 语音合成 TTS', description: '文本转语音 · 声音克隆 · 音色设计（含 audio.cpp 极速版）' },
  voice: { label: '🎭 声音转换 SVC', description: '保留内容/歌声，替换为其他音色' },
  music: { label: '🎵 歌曲与音效', description: '歌词成曲 · 文字生成音效' },
  edit: { label: '🎛️ 音频编辑', description: '对已有音频做编辑与再创作' },
}

/**
 * 首页组内排序表（数字越小越靠前，未列出的保持注册顺序垫底）。
 * ⚠️ 2026-11-15 起首页改为按卡片名称首字母排序（用户要求），本表不再被
 * HomeView 消费，仅作为天梯榜名次的存档保留（leaderboard 名次含义见下）。
 * 排序依据：
 * - records/leaderboard/leaderboard.md（2026-11-04）两赛道综合名次
 *   （克隆 TCF 为主、随机音质为辅；Fish-Speech 音质第一但 RTF 7.2 过慢降权）；
 */
export const HOME_RANK: Record<string, number> = {
  // ===== tts 组：天梯榜综合名次 =====
  fireredtts3: 1, // A4 / B3，两榜均前列
  indextts: 2, // B1 克隆相似度第一
  pilottts: 3, // B2
  mingtts: 4, // A2 / B9
  qwen3tts: 5, // A3 / B11
  voxcpm: 6, // A6 / B7
  omnivoice: 7, // A5 / B8
  fishspeech: 8, // A1 但 RTF 7.2 过慢
  dotstts: 9, // B6（A 赛道 WER 0.61 拖累）
  gptsovits: 10, // B4（老版 WER 0.35 偏高）
  breeze: 11, // B13
  cosyvoice: 12, // B14
  fcosyvoice: 13, // 未参赛（17GB 显存门槛）
  drama3: 14, // 未参赛（双卡门槛）
  higgs: 15, // 未参赛（Boson 非商用许可；CEkura 外部榜读准率 100% 并列第一、自然度 4.54 最高）

  // ===== audio.cpp 同源 CPP 版（已并入 tts 组）：排在存活 Python 版之后、独有方案之前 =====
  audiocpp_firered3: 501,
  audiocpp_ming3: 502,
  audiocpp_qwen3: 503,
  audiocpp_voxcpm2: 504,
  audiocpp_fish: 505,
  audiocpp_auk: 506,
  audiocpp_dots: 507,
  audiocpp_breeze: 508,
  audiocpp_cosyvoice3: 509,
}

export const specialViews: SpecialViewMeta[] = [
  {
    key: 'simul',
    name: '实时同传',
    description: '语音→目标语种语音（流式，独立系统）',
    emoji: '🎧',
    gradient: 'linear-gradient(135deg, #43e97b 0%, #38f9d7 100%)',
    category: 'voice',
    // 独立系统 Simul-interpreter（8765），不在 Vue 内注册视图——
    // 卡片是外链入口，点击跳转 /simul/（主服务反代，HTTPS 满足麦克风安全上下文）
    external: true,
    externalUrl: '/simul/',
  },
  {
    key: 'yue',
    name: 'YuE',
    description: '歌曲生成（歌词→完整演唱）',
    emoji: '🎵',
    gradient: 'linear-gradient(135deg, #c471f5 0%, #fa71cd 100%)',
    category: 'music',
    view: 'YueView',
  },
  {
    key: 'acemusic',
    name: 'ACE-Music',
    description: '歌曲生成（榜一引擎，结构化模板）',
    emoji: '🎼',
    gradient: 'linear-gradient(135deg, #f6d365 0%, #fda085 100%)',
    category: 'music',
    view: 'AcemusicView',
    // 2026-12-16 下架：与 ACE-Music_CPP 同模型，Python 版（8326）冷启动慢且
    // 显存独占；保留视图与路由供 A/B 对比回滚（hidden 仅隐藏入口）
    hidden: true,
  },
  {
    key: 'dasheng',
    name: 'Dasheng',
    description: '音效生成（文字描述→音效）',
    emoji: '🔔',
    gradient: 'linear-gradient(135deg, #f6d365 0%, #fda085 100%)',
    category: 'music',
    view: 'DashengView',
  },
  {
    key: 'meanvc',
    name: 'MeanVC',
    description: '音声转换（源音频→目标音色）',
    emoji: '🔄',
    gradient: 'linear-gradient(135deg, #89f7fe 0%, #66a6ff 100%)',
    category: 'voice',
    view: 'VoiceConvertView',
  },
  {
    key: 'vevo',
    name: 'Vevo',
    description: '音色转换（Timbre/风格）',
    emoji: '🎭',
    gradient: 'linear-gradient(135deg, #5ee7df 0%, #b490ca 100%)',
    category: 'voice',
    view: 'VoiceConvertView',
  },
  {
    key: 'seedvc',
    name: 'SeedVC',
    description: '零样本音色转换',
    emoji: '🌱',
    gradient: 'linear-gradient(135deg, #43e97b 0%, #38f9d7 100%)',
    category: 'voice',
    view: 'VoiceConvertView',
  },
  {
    key: 'sovits',
    name: 'SoVITS',
    description: '歌声转换 + 模型训练',
    emoji: '🎶',
    gradient: 'linear-gradient(135deg, #fbc2eb 0%, #a6c1ee 100%)',
    category: 'voice',
    view: 'SovitsView',
  },
  // ---- audio.cpp CPP 版 VC（2026-11-14 新增，走 /v1/tasks/run） ----
  {
    key: 'audiocpp-rvc',
    name: 'RVC_CPP',
    description: '经典 RVC 人声转换（CPP 极速版）',
    emoji: '🎤',
    gradient: 'linear-gradient(135deg, #f093fb 0%, #f5576c 100%)',
    category: 'voice',
    view: 'VoiceConvertView',
  },
  {
    key: 'audiocpp-seedvc',
    name: 'SeedVC_CPP',
    description: '零样本音色转换（CPP 极速版）',
    emoji: '🌿',
    gradient: 'linear-gradient(135deg, #4facfe 0%, #00f2fe 100%)',
    category: 'voice',
    view: 'VoiceConvertView',
  },
  {
    key: 'audiocpp-meanvc2',
    name: 'MeanVC2_CPP',
    description: '流式音声转换（CPP 极速版）',
    emoji: '💠',
    gradient: 'linear-gradient(135deg, #a18cd1 0%, #fbc2eb 100%)',
    category: 'voice',
    view: 'VoiceConvertView',
  },
  {
    key: 'audiocpp-tonecolorvc',
    name: 'ToneColorVC_CPP',
    description: '音色色彩转换（CPP 极速版）',
    emoji: '🎨',
    gradient: 'linear-gradient(135deg, #ffecd2 0%, #fcb69f 100%)',
    category: 'voice',
    view: 'VoiceConvertView',
  },
  {
    key: 'audiocpp-vevo2',
    name: 'Vevo2_CPP',
    description: '多路由音色转换/编辑（CPP 极速版）',
    emoji: '🌀',
    gradient: 'linear-gradient(135deg, #667eea 0%, #764ba2 100%)',
    category: 'voice',
    view: 'VoiceConvertView',
  },
  // ---- v0.9.7 新增：SoulX-Singer 歌声转换（2026-12-04，走 /v1/tasks/run task=svc） ----
  {
    key: 'audiocpp-soulxsvc',
    name: 'SoulX-SVC',
    description: '歌声转换：保留旋律歌词，替换为参考音色（中/英/粤）',
    emoji: '🎤',
    gradient: 'linear-gradient(135deg, #fa709a 0%, #fee140 100%)',
    category: 'voice',
    view: 'VoiceConvertView',
  },
  {
    key: 'auk',
    // 2026-11-15 下架：A/B 实测 CPP 版随机赛道 UTMOS 1.71→1.95 提升且 23.3× 提速（audiocpp_auk）；
    // Python 版克隆 TCF 更优（0.75 vs 0.67），若克隆/编辑 19 模式需求回滚此引擎。
    // 回滚：恢复 models/AuK 权重 + start-auk + 去掉本 hidden，
    // 见 records/deployment_guides/retired_python_engines_20261115.md
    hidden: true,
    name: 'AuK',
    description: '19 种音频编辑与生成模式',
    emoji: '🎛️',
    gradient: 'linear-gradient(135deg, #ffecd2 0%, #fcb69f 100%)',
    category: 'edit',
    view: 'AukView',
  },
  {
    key: 'fireredtts3-edit',
    name: 'FireRedTTS3 编辑',
    description: '语义/声学编辑（上传音频+指令）',
    emoji: '✏️',
    gradient: 'linear-gradient(135deg, #ff512f 0%, #dd2476 100%)',
    category: 'edit',
    view: 'Fireredtts3EditView',
  },
]

export function getEngine(key: string): EngineConfig | undefined {
  return engines.find((e) => e.key === key)
}

export function getSpecialView(key: string): SpecialViewMeta | undefined {
  return specialViews.find((e) => e.key === key)
}
