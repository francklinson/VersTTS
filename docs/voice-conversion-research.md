# Voice Conversion 技术调研与落地方向

> 更新时间：2026-09-06
> 目的：为"摄像头场景 short audio clips 音声转换"做技术选型与落地准备。
> 配套文档：《VC 模型与代码清单.md》《VC 交接清单与待办.md》

---

## 一、VC 是什么：输入 / 输出定义

Voice Conversion（语音转换，VC）是**音频 → 音频**的变换：

| 输入 | 说明 |
|---|---|
| **内容音频** src.wav | 要保留的"话"（字序列、韵律、语气），谁说的都行 |
| **目标音色参考** ref.wav | 目标说话人的一小段录音（几秒~十几秒），模型据此提取 **speaker embedding（音色特征）** |

| 输出 | 说明 |
|---|---|
| **转换后音频** out.wav | 内容与 src 完全一致（说同样的话），音色 = ref 说话人 |

**内部流程（用户无感，仅用于理解）：**

```
src.wav ──► 内容特征提取(SSL/语音单元) ──┐
                                          ├─► 扩散/自回归解码 ─► 声码器(vocoder) ─► out.wav
ref.wav ─► 说话人特征(spk embedding) ────┘
```

**关键区分（直接影响选型 ⚠️）：VC 只做音色迁移，不做身份识别、不做说话人判决。**

- VC 的输入没有身份标签、输出没有"这是谁"的结论。
- 实现"这是谁"的是 **speaker verification / identification**（输入单段音频 → 输出身份向量或判决），典型方案 Wespeaker、CAM++（campplus）、WavLM-ECAPA——Seed-VC 依赖的 `campplus_cn_common.bin` 正是这一类提取器。

若要达成"摄像头视频里短音频的说话人识别/比对"，正确管线是：

```
视频 → 抽音频 → [可选：VC 做音色统一/数据增广] → 说话人嵌入(Wespeaker/CAM++) → 比对/判决
```

VC 在整个链路里的角色是**可选的信号前置处理**，不是核心识别器。

---

## 二、领域格局与经典方案（GitHub 调研，2026-09）

VC 方向 GitHub 上有 **2223 个**含 "voice conversion" 的仓库、**361 个**带 `voice-conversion` topic 的仓库。三大流派：

| 流派 | 代表 | 思路 | 现状 |
|---|---|---|---|
| **检索/内容解耦流**（Speech Unit 时代） | RVC、SO-VITS、FreeVC | SSL 特征(content) 与说话人(spk) 解耦，再拼接换音色 | 最火、工程化最好 |
| **零样本/生成式** | Seed-VC、YourTTS、MeanVC、Diffusion 系 | 生成模型直接 zero-shot 换音色 | 2024 后增长最快 |
| **经典信号处理 + 早期 GAN** | GMM/World、CycleGAN-VC、StarGAN-VC | 频谱搬移 / 非并行 GAN | 基本被取代，历史地位 |

### 里程碑方案时间线

| 年份 | 方案 | 要点 |
|---|---|---|
| 2017 | **SPROCKET**（k2kobayashi） | GMM-based VC + World vocoder，学术 baseline 工具箱 |
| 2017 | **Deep Voice Conversion**（andabi, 3.9K★） | 纯 TensorFlow 实现，入门第一站 |
| 2018 | **CycleGAN-VC / VC2** | **非并行**转换经典，cycle-consistency 做无配对迁移 |
| 2019 | **StarGAN-VC / StarGANv2-VC** | 单 GAN 做 many-to-many |
| 2019 | **AutoVC**（1.1K★） | **One-shot / zero-shot 无文本转换开山之作**，只靠自编码器 loss 解耦说话人（`arxiv 1905.05879`） |
| 2022 | **VQMIVC** | 向量量化 + 信息瓶颈，one-shot any-to-any |
| 2022 | **YourTTS**（1K★） | TTS 框架顺带 zero-shot VC，Coqui 出品 |
| — | **Soft-VC / kNN-VC**（bshall 系列） | SSL 语音单元（Soft/HuBERT units）最近邻检索转换，**零训练、学术 baseline 之王** |

### GitHub 顶流仓库（按 star）

| 仓库 | Star | 定位 | 备注 |
|---|---|---|---|
| **RVC**（RVC-Project/Retrieval-Based-Voice-Conversion-WebUI） | 38K | 检索式变声/翻唱事实标准 | MIT，≤10min 数据可训，"变声界"生态最全（Applio、obs-rvc 等衍生） |
| **SO-VITS SVC**（svc-develop-team + voicepaw/fork） | 28K+9K | 歌唱转换（SVC）霸主 | 原仓库 2023-11 后停更，维护转 `voicepaw/so-vits-svc-fork` |
| **Seed-VC**（Plachtaa/seed-vc） | 3.9K | **零样本 VC 天花板之一**，DiT 架构 | 支持实时 + 歌唱（SVC），增长极快 |
| **MeanVC / MeanVC2**（ASLP-lab） | 307+141 | **流式/低延迟 zero-shot**（Mean Flow） | 2026 仍活跃更新 |

### 2024–2026 新趋势

| 方向 | 代表 | 亮点 |
|---|---|---|
| 流式/实时 zero-shot | MeanVC、MeanVC2 | Mean Flow + 流式解码，**适配摄像头实时场景** |
| Codec 域零样本 | X-VC、EZ-VC（EMNLP 2025 Findings） | 直接在音频 codec 空间转换 |
| 扩散/一致性模型 | DDDM-VC、Diff-HierVC（ICASSP 2024）、CoMoSVC | 质量更高但算力要求大 |
| 通用音频大模型一体 | AutoArk/GPA（3.1K★） | ASR+TTS+VC 一个模型 |
| C++ 纯推理引擎 | 0xShug0/audio.cpp（2.3K★, ggml） | 嵌入式/离线推理 |
| 学术选型导航 | JeffC0628/awesome-voice-conversion（267★） | VC 论文/项目清单 |

### 选型建议（通用场景）

- 实时变声/娱乐向最快出效果 → **RVC**
- 零样本、高自然度、对口论文 → **Seed-VC** / **kNN-VC**
- 流式低延迟生产级 → **MeanVC / MeanVC2**
- 跨语言/强泛化对比 → **FreeVC + YourTTS**
- 纯理论演进 → CycleGAN-VC → StarGAN-VC → AutoVC → VQMIVC → Soft-VC/kNN-VC → Seed-VC

---

## 三、本机选定的三个方案（已下载评估）

基于"ModelScope 可下载 + 摄像头 short clips 场景 + 中文支持"筛选出三个方案，并实测了下载链路（~2.8MB/s 稳定）。

| 方案 | 权重大小 | 内容编码器 | 说话人提取 | 中文支持 | 推理形态 |
|---|---|---|---|---|---|
| **Seed-VC v1**（主推） | ~250M | XLS-R 300M（多语种） | CAM++（中文特训，192d） | ✅ 原生 | 零样本、非流式、高质量 |
| **MeanVC / MeanVC2** | ~240M | fastu2++（ASR-ish 内容特征） | WavLM-Large（语言无关） | ✅ | **流式低延迟**，适配实时 |
| **SpeechT5-VC** | 620M+50M | Transformer encoder | 需要 **512d x-vector**（外部预计算） | ⚠️ 官方权重英文训练（CMU ARCTIC） | 非流式，作对照验证 |

### ⚠️ 中文支持结论（重要）

| 方案 | 中文内容重建 | 中文音色区分 | 结论 |
|---|---|---|---|
| **Seed-VC** | ✅ 好（XLS-R 原生多语）| ✅ 好（CAM++ 中文特训）| **首选** |
| **MeanVC** | ✅ 好（WavLM 语言无关）| ✅ 好 | 流式备选 |
| **SpeechT5-VC** | ⚠️ 差（英文 ARCTIC 训练，可能有英文口音）| 中性 | 对照验证用 |

### Seed-VC 为上的技术理由

- **自带全推理链路**：CAM++ 说话人提取（现场从任意参考音频算 192d vector）+ DiT 主模型 + HiFiGAN 声码器全部本地齐备，**零训练、任意说话人参照即可换音色**——完全匹配"摄像头 short clips 任意说话人转换"。
- SpeechT5-VC 有先天短板：speaker embedding 需要 **512d x-vector**（官方用 CMU ARCTIC 预计算），本机无现成 512d 提取器，CAM++（192d）维数对不上；虽可用映射/预计算 x-vector 做对照。
- MeanVC 的说话人模型（`wavlm_large_finetune.pth`）在 Google Drive，**下载受限**（见《VC 交接清单与待办.md》）。

---

## 四、网络环境约束（本次调研的真实前提）

这台机器（`/mnt/test/scripts/VersTTS`）网络访问状况，直接决定了"能下的模型"：

| 目标 | 状态 |
|---|---|
| HuggingFace（huggingface.co） | ❌ 被墙（Connection reset） |
| ModelScope（modelscope.cn / SDK 内部通道） | ✅ 可用，实测下载 ~2.8MB/s |
| GitHub API（api.github.com，JSON） | ✅ 可用，但未认证限 60 次/小时 |
| GitHub git clone / codeload / raw | ❌ 不稳定（慢 / 断 / SSL 失败） |
| PyPI / pip | ✅ 可用 |
| Google Drive | ❌ 不可达（影响 MeanVC 的 WavLM 权重） |

**推论**：
1. 模型权重一律走 **ModelScope SDK**（`modelscope.snapshot_download`）获取，HF 上的仓库先在 ModelScope 找官方/社区镜像。
2. GitHub 源码由用户侧（本地网络正常的机器）下载后拷贝过来（本次已如此操作）。