# 多方言同声传译方案调研

> 调研时间：2026-12-16。来源：Babelfish 调研的延伸问题（"想做方言可行吗？有没有支持多方言的同传方案？"）。
> 结论先行：**"支持多方言的端侧同传"目前没有现成单一模型**，但级联拼图已齐（Fun-ASR-Nano + 小型 MT + Hojo V2），全开源、可端侧、预计一周可验证；追求低时延原生方言同传则需 StreamSpeech 框架自训，成本高一个数量级。

---

## 1. 问题定义

需求拆解为两个约束的交集：
- **方言输入**：粤语/吴语/闽南语等中文方言（需明确目标方言，资源丰度差异极大——粤语最多，吴语/客家话基本靠自采）
- **同传**：流式、低时延（对标人译员 2-3s）

Babelfish（见 `babelfish_simulst_survey.md`，本目录）仅覆盖普通话+英语，方言对它是彻底的域外输入——而 d1-Omni 的教训（域外输出全坍缩）告诉我们这类输入下行为不可预测，**现成模型路线直接排除**。

## 2. 候选方案横向对比

| 方案 | 规模/显存 | 方言能力 | 形态 | 开源程度 | 判断 |
|---|---|---|---|---|---|
| **Babelfish** | 30B-A3B / 最低 17GB(Q4) | ❌ 仅普通话+英 | 语音→文本 | 权重+推理 Apache 2.0，训练不开源 | 质量天花板但无方言 |
| **Hibiki-Zero**（Kyutai） | **3B / 8GB** | ❌ 法/西/葡/德→英 | 语音→语音+文本+音色迁移 | 全开源 | **3B 可用同传的存在性证明** |
| **StreamSpeech**（ICT 中科院） | 中等 | ❌ 欧洲语向 | All-in-One：流式 ASR+同传 S2TT+S2ST+实时 TTS | **训练+推理全开源** | **自训方言同传的首选框架** |
| **NoLanguageLeftWaiting** | — | 部分（200 语种长尾） | 流式翻译 | 开源 | 长尾语种兜底，主语向质量不及上述 |
| **Fun-ASR-Nano**（达摩院） | **800M / GGUF+CPU 路径** | ✅ **中文方言群+地方口音** | 流式 ASR（含时间戳） | 开源 | **方言链路的关键拼图** |
| SenseVoice（达摩院） | 小 | ✅ 粤语+英日韩+情感+语种识别 | 非流式 ASR | 开源（⭐9,933） | 辅助：语种识别前端 |

## 3. 推荐路线

### 路线 A：级联式（最快验证，推荐起步）

```
方言音频 → Fun-ASR-Nano（800M 方言流式 ASR）
         → 流式文本翻译（首选 Confucius4-T3PO；轻量备选 Qwen 小尺寸 LLM / MADLAD-400-3B）
         → Hojo-TTS-Light V2（157M，CPU 实时中英合成）
```

- **优势**：每环节都是该规模端侧最优解，全 Apache 2.0，总显存可在 8GB 内（甚至纯 CPU 跑通 demo）；方言识别有达摩院专门优化
- **代价**：级联时延 ~3-4s（比 Babelfish 原生 1.7s 差一倍）；错误传播（ASR 错→翻译必错）
- **验证顺序**：先只测 Fun-ASR-Nano 对目标方言的识别准确率——它是整条链路的上限，ASR 不行后面都不用做。预计 1-2 天可出结论
- **翻译层更新（2026-12-24）**：网易有道开源 Confucius4-T3PO（arXiv:2612.36232，Qwen2.5-14B 文本同传，COMET 86.95@ACL 60/60 英中），Apache 2.0 + 权重全放，级联架构的现成高质量翻译层。两点适配性：① 方言问题被隔离在 ASR 层单独解决，翻译层不动；② T3PO 保住了 Qwen 底座的指令跟随能力，可注入术语表——对讲场景的专有名词（小区名、设备名）适配有抓手。部署门槛：BF16 约 28GB（4090 单卡放不下，需双卡或用 GGUF 量化版）。方法论上其 FAT-GRPO/SPA（帕累托感知 RL，优化质量-时延冲突目标）对任何"质量 vs 时延/功耗"权衡问题通用

### 路线 B：StreamSpeech 自训原生同传（低时延目标）

- 训练代码全开源（区别于 Babelfish），All-in-One 架构天然支持流式 ASR 中间结果输出
- 流程：构造方言→英语离线 ST 数据（可借鉴 Hibiki-Zero 的合成对齐法：MT 词级对齐 + 对齐感知 TTS 造目标语音）→ 训练 → 流式推理
- 硬门槛：方言语料规模（粤语有 Common Voice 等开源资源；吴语/闽南语需自采，成本陡增）+ GPU 训练资源
- 适合路线 A 验证通过且时延确不达标时再启动

### 路线 C：等 Babelfish 开源训练代码

- 仅记录论文，不投入。时空壶有耳机业务积累的方言数据可能性，若其后续扩展语向/开源训练流程，优先级重新评估

## 4. 决策建议

1. **先明确目标方言**（这是所有后续判断的前提——粤语和吴语的可行性差一个数量级）
2. 路线 A 的 Fun-ASR-Nano 方言识别实测作为第一动作（成本极低）
3. 级联方案时延 3-4s 对"对讲翻译"类场景通常可接受（对标手持翻译机），对"会议同传"不可接受——按具体产品形态定路线

## 5. 通用教训（顺带沉淀）

- **Hibiki-Zero 证明同传不需要 30B**：3B 模型 + 合理架构（Moshi 多流）即可实时——端侧同传的瓶颈是语料不是算力
- **训练代码开源与否决定自训可行性**：Babelfish 质量最高但流程封闭；StreamSpeech 质量次之但完全开放——技术选型时"可复现性"权重应高于"榜单分数"

## 6. 参考

- Babelfish（本目录 `babelfish_simulst_survey.md`）
- Hibiki-Zero：https://github.com/kyutai-labs/hibiki-zero（3B，8GB VRAM）· 论文 arXiv:2602.11072
- StreamSpeech：https://github.com/ictnlp/StreamSpeech（ACL 2024，训练全开源）
- NoLanguageLeftWaiting：https://github.com/QuentinFuxa/NoLanguageLeftWaiting
- Fun-ASR-Nano：https://github.com/modelscope/FunASR（800M，zh/en/ja+中文方言群，GGUF+CPU）
- SenseVoice：https://github.com/FunAudioLLM/SenseVoice
- Hojo-TTS-Light V2：VersTTS 平台 `docs/hojo-tts-light-v2-survey.md`
