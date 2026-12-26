# 当我们把 10 种开源 TTS 塞进一个平台：语音合成技术演进与 VersTTS 各方案全解析

> 本文先讲清楚「TTS 是什么、技术如何演进、当下分哪些技术流派」，再带你逐一看过 VersTTS 平台前端实际开放的 **10 种** TTS 方案——每种都给出技术架构图示、核心特点（结合项目源码与论文/技术报告）、能力与局限性，最后用多张表格横向对比，给出选型建议。
>
> 阅读建议：想快速选型可直接跳到最后的【横向对比与选型建议】；想理解每个方案为什么这么做，按顺序读即可。

> **⚠️ 架构快照声明（2026-11-21）**：本文写作时微服务占用 80xx 端口段、主进程内嵌部分模型。
> 此后架构已演进：① 全部微服务迁移到 supervisor + worker 两层子进程隔离（83xx supervisor 段，
> worker 静态表占 84xx 段，空闲自动卸载释放整卡）；② VoxCPM / dots.tts / Qwen3-TTS / IndexTTS
> 已拆出主进程成为独立子服务；③ 前端迁移到 Vue 3（`frontend-vue/`），旧静态页已下线；
> ④ 引擎数量已增至 23+（含 audio.cpp C++ 推理族）。文中端口以 `backend/config.py`
> 与 README 的当前端口表为准。

---

## 目录

- [一、TTS 是什么：一个老问题的新解法](#一tts-是什么一个老问题的新解法)
- [二、现代 TTS 的技术演进与流派](#二现代-tts-的技术演进与流派)
- [三、VersTTS 平台概览](#三verstts-平台概览)
- [四、10 种前端可用方案详解](#四10-种前端可用方案详解)
- [五、横向对比与选型建议](#五横向对比与选型建议)
- [六、结语](#六结语)

---

## 一、TTS 是什么：一个老问题的新解法

Text-to-Speech（TTS，文本转语音）的目标很简单：**让机器把文字读成人话**。它是个有几十年历史的老问题，技术路线换了几茬：

| 阶段 | 代表技术 | 特点 |
|------|----------|------|
| 规则合成 | 共振峰合成 | 用物理规则堆出人声，机械感重 |
| 拼接/参数合成 | HMM 参数合成、单元挑选 | 从录音库切音素拼接，自然但僵硬、需大量人工调参 |
| 神经网络两段式 | Tacotron → FastSpeech → HiFi-GAN | 神经网络先预测 mel 频谱，再用声码器还原波形。质量飞跃，但仍是「流水线」，每段丢信息、累积误差 |
| 端到端 / 扩散流匹配 | VITS、NaturalSpeech、F5-TTS、CosyVoice | 用 VAE、扩散或 Flow Matching 直接建模「文本→波形」，减少中间环节 |
| 大语言模型范式 | VALL-E、Qwen3-TTS、VoxCPM、Fish-Speech | 把语音离散化成 token，用 LLM 自回归地「写」语音，带来零样本克隆与自然语言指令控制 |

今天评判一个 TTS 系统，通常看这几个维度：

- **音色克隆（Zero-shot Cloning）**：给几秒参考音频能否复刻音色
- **预设音色**：是否内置可用的人声库
- **指令控制**：能否用自然语言描述情感、语速、方言
- **流式延迟**：首包延迟多低，能否边生成边播放
- **多语言/方言**：语种与中文方言覆盖广度
- **可控性**：长文本稳不稳、能否精确控制时长

**关键事实：没有任何一个方案在所有维度上都最优。** 流式最好的，克隆未必最好；方言最全的，指令控制未必灵活；克隆专用的，又往往没有预设音色。这正是 VersTTS 的出发点——**把它们统一到一个平台，按需切换**。

---

## 二、现代 TTS 的技术演进与流派

### 2.1 从「流水线」到「端到端」再到「LLM 写语音」

传统两段式架构的痛点是**级联误差**：文本前端 → 声学模型 → 声码器，每一环都会丢信息。下图对比三种范式：

```mermaid
flowchart LR
    subgraph 两段式["【两段式】级联累积误差"]
        A1[文本] --> A2["文本前端<br/>(归一化/音素)"]
        A2 --> A3["声学模型<br/>(mel 频谱)"]
        A3 -.信息瓶颈.-> A4["声码器"]
        A4 --> A5[波形]
    end
    subgraph 端到端["【端到端】扩散 / 流匹配"]
        B1[文本<br/>条件] ==> B2["扩散 / Flow Matching<br/>(直接建模 文本→波形)"]
        B2 ==> B3[波形]
    end
    subgraph LLM范式["【LLM 范式】把语音当语言"]
        C1["文本 + 参考音频"] --> C2["Tokenizer<br/>(语音→离散 token)"]
        C2 --> C3["LLM 自回归预测 token<br/>(用写文章的方式写语音)"]
        C3 --> C4[解码器]
        C4 --> C5[波形]
    end
```

> 三种范式的核心区别：两段式有信息瓶颈和级联误差；端到端扩散直接建模文本→波形；LLM 范式把语音离散成 token，用「写文章」的方式「写语音」。

LLM 范式的革命性在于：**语音被当作一种语言**。一旦语音变成 token 序列，TTS 就变成了「翻译」——把文本翻译成语音 token。这让零样本克隆（给参考音频，LM 学会这个"口音"）和指令控制（用自然语言描述想要的声音）成为可能。

### 2.2 五大技术流派

VersTTS 集成的 10 种方案，可归入五个技术流派：

```mermaid
mindmap
  root((现代 TTS))
    ① 离散多码本 LM
      Qwen3-TTS
    ② LLM + Flow Matching
      CosyVoice
      dots.tts
      PilotTTS
    ③ 自回归 LM 克隆型
      GPT-SoVITS
      IndexTTS
      Fish-Speech
    ④ 无 Tokenizer 扩散AR
      VoxCPM
    ⑤ 扩散语言模型
      OmniVoice
    ⑥ 统一生成与编辑
      FireRedTTS3
```

| 流派 | 核心思想 | 优势 | 代表 |
|------|----------|------|------|
| ① 离散多码本 LM | 多码本离散化语音，端到端自回归 | 延迟极低、原生流式、保留副语言 | Qwen3-TTS |
| ② LLM + Flow Matching | LM 预测语义 token，流匹配转声学 | 质量高、指令控制强、方言好 | CosyVoice、dots.tts、PilotTTS |
| ③ 自回归 LM 克隆型 | GPT 风格 LM + 声码器，主打克隆 | 克隆相似度高 | GPT-SoVITS、IndexTTS、Fish-Speech |
| ④ 无 Tokenizer 扩散AR | 连续表示上扩散自回归 | 信息无损、内置超分 | VoxCPM |
| ⑤ 扩散语言模型 | 扩散语言模型，主打广覆盖 | 语言覆盖最广、速度快 | OmniVoice |

下面逐一详解。

---

## 三、VersTTS 平台概览

VersTTS 是一个集成多种开源 TTS 算法的统一平台，提供统一后端 RESTful API 与 Web 前端，支持音色克隆、预设音色、语音设计、批量处理等能力。

### 3.1 工程架构

```mermaid
flowchart TB
    FE["前端 Web (frontend/)<br/>10 个算法页面 + 任务中心"]
    MAIN["主服务 (backend.main via start_server.sh)<br/>FastAPI :8006"]
    TQ["统一任务队列<br/>/tasks/submit + 轮询/SSE<br/>14 个处理器已注册"]
    GUARD["GPU 资源锁 + OOM 驱逐<br/>(按 LRU 卸载同卡模型)"]

    FE -- "HTTPS · JWT 鉴权" --> MAIN
    MAIN --- TQ
    MAIN --- GUARD

    subgraph 独立微服务["独立微服务 (依赖隔离)"]
        OMNI["OmniVoice :8007<br/>(扩散LM)"]
        COSY["CosyVoice :8008"]
        PILOT["PilotTTS :8009"]
        FR3["FireRedTTS3 :8013<br/>(transformers5.6.2)"]
        GPT["GPT-SoVITS :8010<br/>(克隆型)"]
        FISH["Fish-Speech :8011"]
    end
    subgraph 主进程内嵌["主进程内嵌"]
        VOX["VoxCPM"]
        DOTS["dots.tts"]
        QWEN["Qwen3-TTS"]
        IDX["IndexTTS"]
    end

    MAIN --> 独立微服务
    MAIN --> 主进程内嵌
```

工程上有几个值得注意的设计：

- **独立微服务架构**：不同 TTS 项目依赖冲突严重（torch / transformers 版本互相打架），采用「主服务 + 独立微服务」架构隔离依赖。例如 FireRedTTS3 需 transformers 5.6.2（全局锁 <5.0），独立成 8013 端口微服务，启动时 `sys.path.insert` 注入 `lib/transformers5`。
- **多卡 GPU 调度**：8 卡机器跑多个子服务，靠 GPU 资源锁 + 速率限制 + 任务队列调度，配合 OOM 驱逐（按 LRU 卸载同卡模型）避免显存挤爆。
- **统一说话人管理**：参考人声做成标签库（`speakers/`），多算法共享同一套音色。
- **统一任务队列**：所有单条生成走 `/tasks/submit` + 轮询/SSE，14 个处理器已注册，按钮不进 loading，字段用 `speaker_id`。
- **模型本地化**：模型文件按项目放到 `models/` 对应目录，不走 `.cache`，配合 `HF_HUB_OFFLINE=1` 离线运行。

### 3.2 前端开放的 10 种方案

经核实 `frontend/index.html` 的模型卡片（被 HTML 注释屏蔽的是 ChatTTS / F5-TTS / OpenVoice / FireRedTTS2，因许可证或体验原因），实际开放 10 种：

| # | 方案 | 技术流派 | 服务端口 | 一句话定位 |
|---|------|----------|:--------:|-----------|
| 1 | Qwen3-TTS | 离散多码本 LM | 主进程 | 97ms 流式低延迟 |
| 2 | CosyVoice | LLM + Flow Matching | :8008 | 18+ 中文方言最全 |
| 3 | GPT-SoVITS | 自回归 LM 克隆型 | :8010 | 少样本「中文克隆之王」 |
| 4 | VoxCPM | 无 Tokenizer 扩散AR | 主进程 | 30 语言 + 最佳克隆 |
| 5 | OmniVoice | 扩散语言模型 | :8007 | 600+ 语言覆盖最广 |
| 6 | PilotTTS | LLM 端到端 | :8009 | 11 情感 + 副语言 + 14 方言 |
| 7 | dots.tts | 连续 AR + Flow | 主进程 | 高质量中文克隆（双流式） |
| 8 | Fish-Speech | Dual-AR 自回归 | :8011 | 多语言高自然度 |
| 9 | IndexTTS | 自回归零样本 | 主进程 | 精确时长 + 情感解耦 |
| 10 | FireRedTTS3 | 统一生成与编辑 | :8013 | 四模式：克隆/设计/语义编辑/声学编辑 |

下面逐一详解。

---

## 四、10 种前端可用方案详解

### 1. Qwen3-TTS —— 端到端低延迟流式

阿里通义千问团队，**离散多码本语言模型**架构。论文路线：用自研语音分词器把语音编码为离散 token，Transformer 自回归预测，解码器还原波形，**完全绕过传统 LM+DiT 的级联瓶颈**。

```mermaid
flowchart LR
    TXT[文本] --> TK["Tokenizer-12Hz<br/>16 码本 × 2048 词表 · 12.5 FPS"]
    TK --> LM["自回归 LM (1.7B)<br/>预测语音 token"]
    LM --> DEC["轻量非 DiT 解码器"]
    DEC --> WAV[波形]
    DT(("Dual-Track 混合流式<br/>首包 97ms")) -.驱动.-> LM
    subgraph 端到端 ["端到端 · 无 LM+DiT 级联"]
        TK
        LM
        DEC
    end
```

**技术特点（源码/文档核实）**
- 自研 **Tokenizer-12Hz**：16 个码本，码本大小 2048，采样率 12.5 FPS，高效声学压缩 + 高维语义建模，完整保留副语言与声学环境特征
- 轻量非 DiT 解码器实现高速高保真重建
- **Dual-Track 混合流式**：单模型同时支持流式/非流式，输入单个字符即可出首包，端到端延迟 **97ms**

**模型系列**

| 模型 | 参数 | 功能 | 流式 | 指令 |
|------|:----:|------|:----:|:----:|
| VoiceDesign | 1.7B | 音色设计 | ✅ | ✅ |
| CustomVoice | 1.7B | 9 种预设音色 + 风格控制 | ✅ | ✅ |
| Base | 1.7B | 3 秒快速克隆，可微调 | ✅ | — |
| CustomVoice | 0.6B | 轻量版预设音色 | ✅ | — |
| Base | 0.6B | 轻量版克隆 | ✅ | — |

支持语言：中、英、日、韩、德、法、俄、葡、西、意。9 种预设音色涵盖 Vivian/Serena（中文女）、Uncle Fu/Dylan（中文男，含北京/四川方言）、Ryan/Aiden（英文男）、Ono_Anna（日文女）、Sohee（韩文女）。

**能力**：克隆 ✅（3s）· 预设 9 种 ✅ · 指令 ✅ · 流式 ✅（97ms）· 方言（北京/四川）

**局限性**
- 1.7B 显存需求大（建议 16GB+）
- 预设仅 9 种，无法自定义新音色
- 仅支持中文北京方言、四川方言
- 跨语言克隆效果可能有差异

**何时选**：实时对话、直播字幕配音等**流式低延迟**场景。

---

### 2. CosyVoice —— 中文方言最全

阿里达摩院，**LLM + Flow Matching + HiFi-GAN** 混合架构。

```mermaid
flowchart TB
    TXT[文本] --> TN[文本归一化]
    TN --> TK["Tokenizer (语义 token)"]
    TK --> LLM["LLM 自回归预测语义 token"]
    LLM --> FM["Flow Matching<br/>(语义 → 声学特征)"]
    FM --> HIFI[HiFi-GAN 声码器]
    HIFI --> WAV[波形]
    INS["[指令控制 / 方言选择]"] -.注入.-> LLM
    REF["[参考音频 (克隆)]"] -.注入.-> LLM
    BS(("Bi-Streaming<br/>延迟 ~150ms")) -.驱动.-> LLM
```

**技术特点**
- 支持 9 种语言 + **18+ 种中文方言**（粤语、闽南语、四川话、东北话、陕西话、上海话、天津话、山东话……方言覆盖最全）
- **双路流式架构（Bi-Streaming）**：文本流式输入 + 音频流式输出，端到端延迟约 **150ms**
- 指令控制语言/方言/情感/语速/音量；支持拼音和 CMU 音素发音修复
- 内置文本归一化，无需传统前端模块即可读数字、符号

**模型系列**

| 模型 | 大小 | 特点 | 流式 | 指令 |
|------|:----:|------|:----:|:----:|
| Fun-CosyVoice3-0.5B | 0.5B | 最新，最佳质量，18 方言 | ✅ | ✅ |
| CosyVoice2-0.5B | 0.5B | 流式优化 | ✅ | ✅ |
| CosyVoice-300M | 300M | 基础 | ✅ | ❌ |
| CosyVoice-300M-SFT | 300M | 监督微调预设音色 | ✅ | ❌ |
| CosyVoice-300M-Instruct | 300M | 指令控制 | ✅ | ✅ |

**能力**：克隆 ✅ · 18+ 方言预设 ✅ · 指令 ✅ · 流式 ✅（150ms）

**局限性**
- 预设音色数量不如 Qwen3-TTS 丰富
- 不支持自然语言描述设计新音色
- 指令控制精度有限，不如参数化精确
- 参考音频需清晰无噪音

**何时选**：**方言需求**最强烈时首选；需强指令控制 + 文本归一化。

---

### 3. GPT-SoVITS —— 少样本「中文克隆之王」

RVC-Boss 出品，**GPT 风格 LM（Text2Semantic）+ SoVITS 声码器**双模块架构。源码中 `AR/models/t2s_model.py` 定义了 `Text2SemanticDecoder`（T2S Transformer）负责文本→语义 token，再由 SoVITS 解码出波形。

```mermaid
flowchart LR
    TXT[文本] --> T2S
    REF["参考音频<br/>(少样本: 1 分钟甚至几秒)"] --> T2S["T2S Transformer<br/>(Text2SemanticDecoder)<br/>GPT 风格自回归 LM"]
    T2S --> SEM[语义 token]
    SEM --> SOVITS[SoVITS 声码器]
    SOVITS --> WAV[波形]
```

**技术特点**
- **少样本/零样本声音克隆**：极少参考音频即可高度还原音色，社区誉为「中文克隆之王」
- T2S（文本→语义）+ SoVITS（语义→波形）双阶段，各自可独立训练/微调
- 支持 LoRA 微调（`s2_train_v3_lora.py`）、ONNX 导出、vLLM 加速
- 提供 WebUI / CLI / API 多种推理入口

**能力**：克隆 ✅（优秀）· 预设 ❌ · 指令 ❌ · 流式 ❌

**局限性**
- 无预设音色，纯克隆专用
- 无指令控制能力
- 强依赖参考音频质量

**何时选**：「就是要复刻某个特定声音」的克隆专用场景。

---

### 4. VoxCPM —— 无 Tokenizer 扩散自回归

OpenBMB 开源，基于 **MiniCPM-4（2B）主干 + AudioVAE V2**，扩散自回归 + 流匹配。

```mermaid
flowchart TB
    TXT[文本] --> NOTK["[无离散 Tokenizer]<br/>不做离散化"]
    NOTK --> DAR["扩散自回归 + Flow Matching<br/>(直接在连续表示上生成)"]
    DAR --> VAE["AudioVAE V2<br/>非对称: 16kHz 输入 → 48kHz 输出"]
    VAE --> SR[内置超分辨率]
    SR --> WAV["48kHz 波形"]
```

**技术特点**
- **无 Tokenizer 设计**：直接生成连续表示，避免离散化带来的信息损失
- AudioVAE V2 非对称编解码：16kHz 输入 / 48kHz 输出
- **内置超分辨率**：无需外部上采样器即可输出 48kHz
- 30 种语言自动识别（无需语言标签）+ 9 种中文方言（四川话、粤语、吴语、东北话、河南话、陕西话、山东话、天津话、闽南话）
- 声音设计：自然语言描述创建全新音色

**性能指标**

| 指标 | 数值 |
|------|------|
| RTF（RTX 4090） | ~0.3（vLLM 加速 ~0.13） |
| 输出采样率 | 48kHz |
| 输入参考音频 | 16kHz |

**克隆模式**

| 模式 | 参考音频 | 参考文本 | 特点 |
|------|:--------:|:--------:|------|
| 基础 TTS | ❌ | ❌ | 默认/设计音色 |
| 声音设计 | ❌ | ❌ | 描述创建音色 |
| 可控克隆 | ✅ | ❌ | 克隆 + 风格控制 |
| 极致克隆 | ✅ | ✅ | 最高相似度 |

**能力**：克隆 ✅ · 预设 9 种 ✅ · 指令 ✅ · 流式 ❌

**局限性**
- 2B 模型显存大（建议 16GB+）
- 推理相比轻量模型较慢（但支持流式）
- 低资源语言效果可能不如高资源语言
- 超长文本需分段，情感控制不如参数化精确

**何时选**：追求**最佳克隆效果**，或需要多语言、声音设计。

---

### 5. OmniVoice —— 600+ 语言覆盖最广

k2-fsa（Next-gen Kaldi）出品，扩散语言模型架构，主打超广语言支持。技术报告：arxiv.org/abs/2604.00688。

```mermaid
flowchart TB
    IN["文本 + 参考 / 属性"]
    IN --> CLONE["声音克隆<br/>(3-10s 参考 + Whisper ASR 自动转录)"]
    IN --> DESIGN["声音设计<br/>(性别/年龄/音调/方言 属性描述)"]
    IN --> AUTO["随机音色"]
    CLONE --> DLM
    DESIGN --> DLM
    AUTO --> DLM
    DLM["扩散语言模型<br/>(16 步快速 / 32 步高质量)"]
    DLM --> FAST["高速推理<br/>RTF 0.025 · 40× 实时"]
    FAST --> WAV["24kHz 波形"]
```

**技术特点**
- **600+ 种语言**：零样本 TTS 中覆盖最广，含众多低资源语言
- 三种生成模式：声音克隆 / 声音设计 / 随机音色
- 声音设计支持属性：性别、年龄、音调、风格（耳语）、英语口音、中文方言（12 种：四川话、东北话、河南话、陕西话、贵州话、云南话、桂林话、济南话、石家庄话、甘肃话、宁夏话、青岛话）
- 高速推理：RTF 低至 **0.025**（40× 实时），支持 16 步快速 / 32 步高质量
- 精细控制：speed 语速、duration 时长、非语言符号 `[laughter]`/`[sigh]`、拼音/CMU 发音校正

**局限性**
- 跨语言克隆会带上参考音频的口音
- 建议参考音频 3-10 秒

**何时选**：**方言覆盖**或低资源语言，需要按属性「捏」一个音色。

---

### 6. PilotTTS —— 全开源 LLM-TTS，情感+副语言

AmapVoice 出品，基于 LLM 的全开源模块化 TTS，靠严谨的数据工程达到竞争力。论文：arxiv.org/abs/2605.27258。

```mermaid
flowchart LR
    IN["文本 + (情感/副语言/方言 指令)"]
    IN --> LLM["LLM-TTS<br/>(全开源模块化管线)"]
    LLM --> WAV[波形]
    IN -. "11 情感 · 4 副语言 · 14 方言 · 跨方言合成" .-> LLM
    PIPE["全开源数据管线<br/>质量评估增强 → 标注 → 质量过滤<br/>(全公开工具 · 低成本)"] -.训练支撑.-> LLM
```

**技术特点**
- **全开源数据处理管线**：多阶段（质量评估增强 → 标注 → 质量过滤），全用公开工具，低成本造高质量训练数据
- 在 Seed-TTS 测试集上达到 **SOTA 说话人相似度 0.862**、高竞争力内容准确度 **CER 0.87%**
- **11 种情感控制**：Happy / Sad / Fear / Angry / Contempt / Serious / Surprise / Blue / Concern / Disgust / Psychology
- **4 种副语言**：LAUGH / BREATH / CRY / COUGH（笑/呼吸/哭/咳嗽）—— 让语音「带情绪地哭笑」
- **14 种中文方言**，支持普通话→目标方言的跨方言合成
- 零样本声音克隆

**何时选**：需要**细粒度情感 + 副语言**（让语音带笑、带哭），或跨方言合成。

---

### 7. dots.tts —— 连续 AR + Flow 匹配（双流式）

dots.tts（模型 `dots.tts-soar`），**连续自回归 + Flow 匹配解码**架构。源码 `runtime.py` 中通过 `generation_schedule` 调度文本/音频交错生成，并暴露 `generate_audio_stream` 做流式输出（另有 `runtime_double_streaming.py` 双流式变体）。

```mermaid
flowchart LR
    IN["文本 + 参考音频<br/>(prompt_audio + prompt_text · 零样本克隆)"]
    IN --> AR["连续自回归 (AR)"]
    SCH[["generation_schedule<br/>调度文本/音频交错生成"]]
    AR -- 调度 --> SCH
    AR --> FM["Flow 匹配解码"]
    FM --> WAV[波形]
    FM -. "generate_audio_stream<br/>(流式分块输出)" .-> STR["流式音频块"]
```

**技术特点**
- 连续 AR 架构 + Flow 匹配解码，文本/音频按 schedule 交错生成
- 主打零样本声音克隆（`prompt_audio_path` + `prompt_text`）
- 支持 `generate_audio_stream` 分块流式输出（双流式变体 `runtime_double_streaming.py`）
- 多种运行模板：`tts` / `instruction_tts` / `text_to_audio` / `tts_interleave`

**能力与边界（项目实测结论）**
- 克隆效果良好；instruct 模式经指令拼入修复后短文本效果良好
- `instruction_tts` 模板对长正文支持弱（实测同一长正文：tts 模板 ASR 相似度 0.94，instruction_tts 即使无指令也仅 0.19）——属模型本身能力限制
- 采用中文逗号 `，` 分隔指令与正文（实测 ASR 相似度 1.00，优于无分隔/换行）

**何时选**：高质量中文零样本克隆；指令模式建议用于短文本。

---

### 8. Fish-Speech —— Dual-AR 多语言

Fish-Speech（OpenAudio 系列），**Dual-AR（双自回归）** 架构多语言 TTS。源码 `models/dac/rvq.py` 用 `DownsampleResidualVectorQuantize` 把语音分成「语义量化器」+「残差量化器」两层，`text2semantic_finetune_dual_ar` 配置确认双 AR 语义建模。

```mermaid
flowchart LR
    TXT[文本] --> TK["FishTokenizer (tiktoken)"]
    TK --> DAR["Dual-AR 自回归 LM<br/>(语义层 + 声学层并行建模)"]
    DAR --> DAC["DAC 解码器<br/>语义量化器 + 残差量化器 RVQ"]
    DAC --> WAV[波形]
```

**技术特点**
- **Dual-AR 架构**：双路自回归，语义层与声学层并行建模
- DAC（Descript Audio Codec）：`semantic_quantizer` + 残差 `quantizer`（RVQ）分层量化
- FishTokenizer 基于 tiktoken，文本→token
- 多语言支持、零样本声音克隆、高自然度
- 支持 LoRA 微调、bf16 训练

**何时选**：多语言、高自然度的克隆场景。

---

### 9. IndexTTS —— 精确时长控制 + 情感解耦

Bilibili 开源，**自回归零样本 TTS**，专注情感表达与时长控制。

```mermaid
flowchart TB
    IN["文本 + 参考音频"]
    IN --> CTRL["可控模式<br/>显式指定 token 数量<br/>(精确时长 · 适合配音对轨)"]
    IN --> FREE["自由模式<br/>自回归复现参考韵律<br/>(自然时长)"]
    CTRL --> DEC
    FREE --> DEC["情感-音色解耦"]
    SOFT["软指令<br/>(文本描述控制情感 · 无需参数)"] -.注入.-> DEC
    DEC --> GPT["GPT 潜在表示增强<br/>(提升高情感表达下清晰度)"]
    GPT --> WAV["22050Hz 波形"]
```

**技术特点**
- **首个支持精确时长控制的自回归零样本 TTS**：可控模式显式指定 token 数量，自由模式复现参考韵律
- **情感-音色解耦**：情感特征与说话人特征独立控制
- GPT 潜在表示增强高情感表达下的语音清晰度
- 软指令机制：基于文本描述的情感控制，用户友好
- 三阶段训练范式提升稳定性

**模型版本**

| 版本 | 特点 | 推荐场景 |
|------|------|----------|
| IndexTTS-2 | 情感控制 + 时长控制 | 生产环境 |
| IndexTTS-1.5 | 提升英文性能与稳定性 | 英文场景 |
| IndexTTS-1.0 | 基础版本 | 基础应用 |

**克隆模式**

| 模式 | 参考音频 | 参考文本 | 特点 |
|------|:--------:|:--------:|------|
| 零样本克隆 | ✅ | ❌ | 短音频克隆音色 |
| 情感控制克隆 | ✅ | ❌ | 克隆 + 指定情感 |
| 时长控制克隆 | ✅ | ❌ | 克隆 + 精确时长 |

**能力**：克隆 ✅ · 预设 ❌ · 指令 ✅（软指令）· 流式 ❌ · 输出 22050Hz

**局限性**
- 自回归生成相对较慢
- 显存需求较大
- 当前版本不支持流式生成
- 情感描述依赖软指令，可能需尝试不同描述

**何时选**：需要**精确控制语音时长**（视频配音对轨），或情感独立控制。

---

### 10. FireRedTTS3 —— 统一语音生成与编辑

FireRedTeam 出品，**统一语音生成与编辑**系统，独立微服务（8013 端口，因需 transformers 5.6.2）。技术报告：arxiv.org/abs/2509.02020（FireRedTTS-2 系列）。

```mermaid
flowchart TB
    IN["文本 / 指令 / 音频"]
    IN --> CLONE["clone<br/>speaker_id → ref_audio + ref_text"]
    IN --> VD["voice_design<br/>voice_design_prompt"]
    IN --> SE["semantic_edit<br/>edit_audio + edit_instruction"]
    IN --> AE["acoustic_edit<br/>edit_audio + edit_instruction"]

    CLONE --> BASE["Base 模型<br/>(克隆)"]
    VD --> INSTRUCT["Instruct 模型<br/>(设计 / 编辑)"]
    SE --> INSTRUCT
    AE --> INSTRUCT

    BASE --> O1[(audio)]
    VD --> O2[(audio, gen_text)]
    SE --> O3[(audio, gen_text)]
    AE --> O4[(audio)]

    BASE <-- "按需互斥懒加载 · 各 ~10GB<br/>use_wetext=True / use_llm_tn=False / use_fasttext=False" --> INSTRUCT
```

**技术特点**
- **四模式统一**：声音克隆 / 音色设计 / 语义编辑 / 声学编辑——前两者生成，后两者编辑
- **24 语种 + 21 中文方言**，语种标签严格匹配源码（`text_tokenizer.py`：`MULTI_LANG_TAGS` 24 个 + `MULTI_DIALECT_TAGS` 21 个，`base.generate` 会 assert）
  - 语种：中、英、粤、日、韩、西、法、俄、阿拉伯、土耳其、印尼、葡、意、荷、越、德、乌克兰、泰、波兰、罗马尼亚、希腊、捷克、芬兰、印地
  - 方言：安徽、福建、甘肃、贵州、河北、河南、湖北、湖南、江西、辽宁、闽南、宁夏、陕西、山东、上海、山西、四川、天津、温州、吴、云南
- 自然语言音色设计：描述即可生成全新音色，返回 CoT `gen_text`（说明设计思路）
- 语义编辑 / 声学编辑：给定编辑音频 + 编辑指令，修改语音内容或声学特征
- Base 与 Instruct 两模型按需互斥懒加载（同卡互斥，各约 10GB）

**能力**：克隆 ✅ · 设计音色 ✅ · 指令 ✅ · 流式 ❌ · 方言 21 种

**局限性**
- Base / Instruct 不共享权重，切换需卸载另一个（同卡互斥）
- 编辑类模式不支持批量，仅 clone / voice_design 可批量
- `fasttext` 语言检测依赖未下载时回退到 CJK/假名/英文启发式判断

**何时选**：需要**语音编辑**（改内容、改声学），或统一的「生成+编辑」一站式能力。

---

## 五、横向对比与选型建议

### 5.1 全维度对比表

| 方案 | 技术流派 | 克隆 | 预设音色 | 指令控制 | 流式 | 首包延迟 | 中文方言 | 输出采样率 | RTF | 定位 |
|------|----------|:----:|:--------:|:--------:|:----:|:--------:|:--------:|:----------:|:---:|------|
| **Qwen3-TTS** | 离散多码本 LM | ✅ 3s | 9 种 | ✅ | ✅ | **97ms** | 2 | — | — | 流式低延迟 |
| **CosyVoice** | LLM+Flow | ✅ | 18+ | ✅ | ✅ | 150ms | **18+** | — | — | 方言最全 |
| **GPT-SoVITS** | AR 克隆型 | ✅★ | ❌ | ❌ | ❌ | — | — | — | — | 中文克隆之王 |
| **VoxCPM** | 无Tokenizer扩散AR | ✅ | 9 种 | ✅ | ❌ | — | 9 | **48kHz** | 0.3 | 最佳克隆/多语言 |
| **OmniVoice** | 扩散语言模型 | ✅ | 12 方言 | ✅属性 | ❌ | — | 12 | 24kHz | **0.025** | 600+语言覆盖 |
| **PilotTTS** | LLM 端到端 | ✅ | ❌ | ✅ | ❌ | — | 14 | — | — | 情感+副语言 |
| **dots.tts** | 连续AR+Flow | ✅ | ❌ | ✅短文本 | ✅ | — | — | — | — | 高质量中文克隆 |
| **Fish-Speech** | Dual-AR | ✅ | ❌ | ❌ | ❌ | — | — | — | — | 多语言高自然度 |
| **IndexTTS** | AR 零样本 | ✅ | ❌ | ✅软指令 | ❌ | — | — | 22050Hz | — | 精确时长/情感解耦 |
| **FireRedTTS3** | 统一生成编辑 | ✅ | ✅设计 | ✅ | ❌ | — | **21** | — | — | 生成+编辑一体 |

> ★ = 社区公认强项；延迟/RTF/采样率数据来自各算法 readme 与源码标注。「预设音色」中方言预设本质是方言能力而非固定说话人；FireRedTTS3「设计」指可用指令生成音色。

### 5.2 能力雷达对比

各方案在六个维度的相对强弱（`■■■■` 强 / `■■■□` 中 / `■□□□` 弱 / `□□□□` 无）。下表把方块换算成 0/1/2/3 分，便于横向比较：

| 方案 | 流式 | 克隆 | 方言 | 指令 | 速度 | 编辑 | 合计 |
|------|:----:|:----:|:----:|:----:|:----:|:----:|:----:|
| Qwen3-TTS | ■■■■ | ■■■□ | ■□□□ | ■■■■ | ■■■■ | □□□□ | **15** |
| CosyVoice | ■■■□ | ■■■□ | ■■■■ | ■■■□ | ■■■□ | □□□□ | **13** |
| GPT-SoVITS | □□□□ | ■■■■ | □□□□ | □□□□ | ■■□□ | □□□□ | **6** |
| VoxCPM | □□□□ | ■■■■ | ■■□□ | ■■■□ | ■■□□ | □□□□ | **9** |
| OmniVoice | □□□□ | ■■■□ | ■■■□ | ■■■□ | ■■■■ | □□□□ | **12** |
| PilotTTS | □□□□ | ■■■□ | ■■■□ | ■■■■ | ■■□□ | □□□□ | **11** |
| dots.tts | ■■□□ | ■■■□ | □□□□ | ■■□□ | ■■□□ | □□□□ | **8** |
| Fish-Speech | □□□□ | ■■■□ | □□□□ | □□□□ | ■■□□ | □□□□ | **5** |
| IndexTTS | □□□□ | ■■■□ | □□□□ | ■■■□ | ■■□□ | □□□□ | **8** |
| FireRedTTS3 | □□□□ | ■■■□ | ■■■■ | ■■■□ | ■■□□ | ■■■■ | **13** |

合计分柱状对比：

```mermaid
xychart-beta
    title "各方案六维能力合计分"
    x-axis ["Qwen3-TTS","CosyVoice","OmniVoice","PilotTTS","VoxCPM","dots.tts","IndexTTS","GPT-SoVITS","Fish-Speech","FireRedTTS3"]
    y-axis "合计分 (满分18)" 0 --> 18
    bar [15, 13, 12, 11, 9, 8, 8, 6, 5, 13]
```

### 5.3 按需求选型

| 需求场景 | 首选 | 次选 | 理由 |
|----------|------|------|------|
| 流式低延迟（实时对话） | **Qwen3-TTS** | CosyVoice / dots.tts | 97ms 首包，Dual-Track 原生流式 |
| 最佳克隆效果 | **VoxCPM** | GPT-SoVITS / dots.tts | 无 Tokenizer 信息无损，48kHz |
| 中文方言最全 | **CosyVoice** | FireRedTTS3 / PilotTTS | 18+ 方言领先 |
| 低资源/非中文语言 | **OmniVoice** | VoxCPM | 600+ 语言覆盖最广 |
| 按属性「捏」音色 | **OmniVoice** | FireRedTTS3 | 属性描述生成新音色 |
| 复刻特定声音（少样本） | **GPT-SoVITS** | F5-TTS* | 极少参考音频高相似度 |
| 细粒度情感 + 副语言 | **PilotTTS** | IndexTTS | 11 情感 + 笑/哭/咳嗽 |
| 精确时长控制（配音对轨） | **IndexTTS** | — | 首个支持精确时长的 AR 零样本 |
| 语音编辑（改内容/声学） | **FireRedTTS3** | — | 唯一支持语义/声学编辑 |
| 长对话/多说话人播客 | **FireRedTTS2*** | ChatTTS* | 3 分钟长对话，多说话人切换 |

带 `*` 的为后端 API 可用、前端已隐藏的方案。

### 5.4 按技术流派选型

| 你更看重… | 选这个流派 | 平台内对应方案 |
|-----------|-----------|----------------|
| 极致低延迟、原生流式 | 离散多码本 LM | Qwen3-TTS |
| 质量 + 指令控制 + 方言 | LLM + Flow Matching | CosyVoice、dots.tts、PilotTTS |
| 克隆相似度 | 自回归 LM 克隆型 | GPT-SoVITS、IndexTTS、Fish-Speech |
| 克隆信息无损 | 无 Tokenizer 扩散自回归 | VoxCPM |
| 语言覆盖广度 | 扩散语言模型 | OmniVoice |
| 生成 + 编辑一体化 | 统一生成编辑 | FireRedTTS3 |

---

## 六、结语

TTS 已从「能听懂」进化到「听得舒服、还能按需定制」。但开源生态的现实是：**每个模型都在某个维度做到 SOTA，却没人能通吃。** 流式延迟、克隆相似度、方言覆盖、情感控制、时长精度、编辑能力——这些维度常常互相牵制。

下表把 10 个方案的「最强项」浓缩成一屏，作为本文的收束：

| 最强项 | 冠军 |
|--------|------|
| 流式最低延迟 | Qwen3-TTS (97ms) |
| 克隆最佳效果 | VoxCPM (无 Tokenizer / 48kHz) |
| 中文方言最全 | CosyVoice (18+) |
| 语言覆盖最广 | OmniVoice (600+) |
| 推理速度最快 | OmniVoice (RTF 0.025) |
| 情感 + 副语言最细 | PilotTTS (11 情感 + 4 副语言) |
| 时长控制最精确 | IndexTTS (首个 AR 精确时长) |
| 唯一支持语音编辑 | FireRedTTS3 (四模式) |
| 少样本克隆社区王者 | GPT-SoVITS |
| 双流式高质量中文 | dots.tts |

与其苦等一个「终极模型」，不如把它们装进同一个平台，让用户按场景挑工具——这正是 VersTTS 的价值。10 种方案覆盖了从实时对话到方言播报、从声音复刻到语音编辑的绝大多数需求，剩下的只是「按需切换」。

如果你对某个方案的实现细节、API 调用方式或部署过程感兴趣，可以在项目的 `algorithms/<方案名>/readme.md` 里找到每个算法的核心思路、用法与局限性分析，以及在 `records/` 下的工作记录中看到真实的调试过程。
