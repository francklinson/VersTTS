# 开源 TTS 方案横评：流派、原理与实测短板

> 我们在一个统一平台上集成了 30 多个开源语音引擎，并在完全相同的条件下跑了一轮横向评测：同样的 10 条中文文本、同样的克隆参考音色、同一套评分链路（UTMOS/DNSMOS/NISQA 无参考音质分 + WER 字错率 + CAM++ 音色相似度 TCF）。本文不讲平台怎么搭，只回答一个问题：**这些 TTS 方案各自是什么原理、强在哪、翻车在哪**。
>
> 文中每个流派都给出论文/技术报告的出处与**论文原版架构图**（下载自 arXiv HTML 版，存于 `blog-assets/papers/`；GPT-SoVITS 无论文与官方图，为本文依据源码绘制），并把**论文自报分数**与我们**平台实测分数**并排放置——两者的落差本身就是本文最有意思的发现。所有实测数字来自 `records/leaderboard/` 两份评测报告（2026-11-04 / 2026-11-11），非论文自述。论文图版权归原作者，本文仅作技术评述引用。

---

## 一、先看懂三代技术范式

TTS（文本转语音）的技术路线换了几茬，理解这个演进，后面的优劣对比才有坐标系：

| 阶段 | 代表 | 核心思路 | 遗留问题 |
|------|------|----------|----------|
| 两段式流水线 | Tacotron → FastSpeech + HiFi-GAN | 文本前端 → 声学模型预测 mel 频谱 → 声码器还原波形 | 每一环都丢信息，级联误差累积 |
| 端到端 | VITS、F5-TTS | VAE / 扩散 / 流匹配直接建模「文本→波形」 | 克隆能力弱，可控性一般 |
| LLM 范式 | VALL-E、Qwen3-TTS、Fish-Speech | 语音离散化成 token，LLM 自回归地「写」语音 | 快慢与质量难以兼得，偶尔"跑偏" |

LLM 范式是革命性的一步：**语音被当作一种语言**。一旦语音变成 token 序列，TTS 就成了「翻译」——把文本翻译成语音 token。零样本克隆（听几秒参考音频就学会这个音色）和自然语言指令控制都由此而来。

但代价也随之而来。评判一个 TTS 系统至少要看四个维度：**克隆相似度、音质、速度、可控性**——它们互相牵制，实测数据会反复证明这一点：**没有任何一个方案在所有维度上都最优**。

而当代所有主流方案，其实都在回答同一个问题：**离散 token 稳但不真，连续表示真但漂移**。

- 离散化必然丢信息——dots.tts 论文的重建对比显示，离散 tokenizer（WavTokenizer）的说话人相似度只有 **0.68**，而连续 VAE latent 达 **0.969**（Table 1）；
- 但纯连续表示做自回归会误差累积——VoxCPM 论文消融实验里，去掉量化瓶颈后中文 CER 恶化到 **24.92%**（Table 7）。

于是各家给出了不同的折衷方案，这正是五大流派分野的由来。

---

## 二、五大流派：原理、架构与实测脾性

### 流派 1：参考音频克隆派 —— IndexTTS

**出处**：*IndexTTS: An Industrial-Level Controllable and Efficient Zero-Shot Text-to-Speech System*（arXiv 2502.05512，Bilibili IndexTeam）。基于 XTTS 与 Tortoise 的工业级改进，万小时级数据训练。

**原理与架构**（论文 Figure 1，图片来源：arXiv 2502.05512）：

![IndexTTS 架构（论文 Figure 1）](blog-assets/papers/index-tts-fig1.png)

*IndexTTS 总览：以参考语音和文本 token 为条件的 TTS 语言模型生成声学 token，BigVGAN2 解码器将 LM 输出潜表示还原为波形。*

三个真正的创新点（区别于 XTTS 的部分）：**字-拼音混合建模**——中文多音字可以直接用带声调的拼音（如 `xuan4`）标注纠音，无需重训；**Conformer + Perceiver 说话人条件编码**——提升训练稳定性与音色相似度；**BigVGAN2 条件声码器**——解码时持续以参考音频为条件，拉高音质上限。

**论文分数 vs 实测分数**：

| 指标 | 论文/官方 README | 我们实测 |
|---|---|---|
| 零样本 MOS | **4.01**（CosyVoice2 3.81、F5-TTS 3.66） | — |
| 说话人相似度 SS | 0.776（CosyVoice2 0.788） | **TCF 0.82，全场第一** |
| 开源测试集平均 WER | 3.7（CosyVoice2 5.9、Fish-Speech 8.3） | 3.74% |

排名基本吻合：克隆赛道冠军实至名归。

**论文没吹的短板**：官方 README 明确**不支持流式生成**；困难文本上 WER（6.83）并不优于 Seed-TTS（6.24）；相似度也没真正超过 CosyVoice2。它是「录音棚选手」：你给素材，它给你近乎完美的复刻；你没素材，它什么都做不了。（情感-音色解耦、精确时长控制是后续 IndexTTS-2 才有的能力，别被宣传稿混淆。）

---

### 流派 2：LLM 自回归派 —— Qwen3-TTS / Fish-Speech / dots.tts / VoxCPM

这是当代最热闹的流派，四家恰好给出四种「稳 vs 真」的折衷答案。

#### Qwen3-TTS：双轨拼接，把延迟打到 97ms

**出处**：*Qwen3-TTS Technical Report*（arXiv 2601.15621，阿里 Qwen 团队）。训练数据超 500 万小时。

**架构**（论文 Figure 2/3，图片来源：arXiv 2601.15621）：核心是 **Dual-Track**——文本 token 与声学 token 沿通道轴拼接成双轨序列，收到一个文本 token 即刻预测对应声学 token，单模型同时支持流式/非流式。12Hz 轨道采用 16 层多码本（12.5 FPS），主干只预测第 0 层语义码本，**MTP 模块并行生成其余 15 层残差码本**，从第一个 codec 帧即开始解码。

![Qwen3-TTS 系统总架构（论文 Figure 3）](blog-assets/papers/qwen3-tts-fig3.png)

*Qwen3-TTS 总览（虚线为可选路径）：文本 token 与声学 token 沿通道轴拼接，LM 主干预测语义码本后由 MTP 模块并行补完残差码本，两条解码分支均可流式出波形。*

**数据对照**：报告 Table 2 给出 12Hz-0.6B 端到端首包延迟 **97ms**（LM 93ms + 解码仅 4ms），Seed-TTS 基准上英文 WER 1.24（Table 5，报告称新 SOTA）。我们实测：字错率 2.2%、音质 UTMOS 2.28，与报告的强项一致；但克隆 TCF 只有 0.67——**流式延迟和克隆相似度在这个家族里就是跷跷板**。

#### Fish-Speech：Dual-AR 分而治之，RL 兜底幻觉

**出处**：初代论文 *Fish-Speech*（arXiv 2411.01156，FishAudio）；S2 技术报告（arXiv 2603.08823）。

**架构**（论文 Figure 1，图片来源：arXiv 2411.01156）：**Dual-AR** 两级串联——慢 Transformer（S2 直接用预训练 Qwen3-4B）沿时间维预测语义 token；快 Transformer 仅 4 层，沿**码本深度维**自回归补完其余 9 层 RVQ，避免序列长度 ×10。最有意思的是 S2 报告 §4.3 直接承认自回归音频生成的三大病灶——「**幻觉、token 跳过、音色漂移**」，并用 GRPO 式 RL 后训练兜底，奖励之一就是 STT 重转写比对原文。

![Fish-Speech 架构（论文 Figure 1）](blog-assets/papers/fish-speech-fig1.png)

*Fish Speech 架构：文本与 GFSQ 语义 token 拼成序列进 Dual-AR 双自回归（慢 Transformer 规划语义、快 Transformer 细化声学码本），离散码经 Firefly-GAN 声码器还原波形。*

**数据对照**：初代论文里 Fish-Speech 转写 WER 6.89%（Table 1，低于 ground truth 的 9.22%），克隆 MOS 4.05。我们实测：音质全场第一（UTMOS 2.35），但 **RTF 7.21 全场倒数第一**——一段 10 秒的语音要等 72 秒。好听是真好听，慢也是真慢。

#### dots.tts：全连续 AR + 语义反馈回路

**出处**：*dots.tts Technical Report*（arXiv 2606.07080，小红书 dots lab）。

**架构**（论文 Figure 1，图片来源：arXiv 2606.07080）：完全抛开离散 token——AudioVAE 把 48kHz 音频压成 128 维、25Hz 连续 latent；2B LLM（BPE 文本 token 与 6.25Hz 音频语义 embedding 共享一条流）每步吐出隐状态，**自回归流匹配头**（AR-FM）据此生成下一个 4 帧 latent patch。关键设计：LLM 的下一步输入不是刚生成的原始 latent，而是经语义编码器压缩回的**语义摘要**——论文原话「这对保持连续 AR rollout 的稳定是必要的」，否则误差滚雪球式累积。

![dots.tts 骨干架构（论文 Figure 1）](blog-assets/papers/dots-tts-fig1.png)

*dots.tts 骨干：BPE 文本 token 与 6.25Hz 音频语义 embedding 共享单条 LLM 流；每个隐状态驱动 AR-FM 头生成下一个四帧 VAE latent patch，再经语义编码器回注 LLM 形成反馈回路（AudioVAE 单独训练后冻结）。*

**数据对照与翻车实录**：论文报 Seed-TTS-Eval 平均 WER 2.95、SIM 81.0（Table 2），开源最优。但我们实测随机生成赛道 **WER 0.61**——每 10 个字错 6 个。为什么落差这么大？dots.tts 的 Limitations 章节自己给了答案：**直接用 BPE 不用音素**，低资源语言、外来词、术语、专有名词存在覆盖上限；且无显式风格控制，模型在弱文本约束下「自由发挥」。论文的评测集是规范朗读文本，我们的基准里恰好有数字、日期这类边角文本——雷区正好踩满。

#### VoxCPM：可微 FSQ 半离散瓶颈

**出处**：*VoxCPM: Tokenizer-Free TTS for Context-Aware Speech Generation and True-to-Life Voice Cloning*（arXiv 2509.24650，OpenBMB，ICLR 2026 接收）。

**架构**（论文 Figure 1，图片来源：arXiv 2509.24650）：`z_i ~ LocDiT(h_i)`，其中 `h_i = FSQ(TSLM(...)) + RALM(...)`——文本语义 LM（BPE + 预训练 LLM 初始化）产出「**稳定骨架**」，经 FSQ 有限标量量化形成半离散瓶颈（可微直通估计），RALM 残差声学 LM 在骨架之上补回被量化衰减的「**残差细节**」（说话人身份、频谱精细结构），最后局部扩散 Transformer 以前一 patch 为条件「外绘」当前 patch。

![VoxCPM 架构（论文 Figure 1）](blog-assets/papers/voxcpm-fig1.png)

*VoxCPM 总览：音频 latent 经 LocEnc 压缩后，TSLM + FSQ 产出半离散「稳定骨架」，RALM 补充残差声学细节，最终由 LocDiT 逐 patch 生成高保真 latent 输出。*

最有说服力的是它的消融（Table 7）：**去掉 FSQ（纯连续、DiTAR 式）后中文 CER 恶化到 24.92%**——这就是「连续表示漂移」的最硬实证，也解释了为什么各家都要在连续管线里人为造一个量化瓶颈。

**数据对照**：论文称零样本开源 SOTA（ZH WER 0.93/SIM 77.2）。我们实测 Python 版 TCF 0.72 中游、RTF 1.01；量化版克隆 TCF 掉到 0.59——后文第三节详述。

---

### 流派 3：流匹配 / 扩散派 —— CosyVoice / FireRedTTS

**出处**：*CosyVoice: A Scalable Multilingual Zero-shot Text-to-synthesizer based on Supervised Semantic Tokens*（arXiv 2407.05407，阿里达摩院 FunAudioLLM）；*FireRedTTS-2*（arXiv 2509.02020，小红书 FireRedTeam）。

**CosyVoice 架构**（论文 Figure 1，图片来源：arXiv 2407.05407）：

![CosyVoice 架构（论文 Figure 1）](blog-assets/papers/cosyvoice-fig1.png)

*CosyVoice 总览：(a) S³ 监督语义分词器（虚线模块仅训练期使用）；(b) 文本到 token 的 LLM + token 到语音的流匹配模型两段式系统（虚线为推理期自回归解码回路）；(c) 流匹配模型放大图，以说话人嵌入与语义 token 为条件。*

![FireRedTTS-2 架构（论文 Figure 1）](blog-assets/papers/fireredtts2-fig1.png)

*FireRedTTS-2 总览：(a) 12.5Hz 帧率、语义增强的流式语音分词器；(b) 文本-语音交错序列上的双 Transformer 架构，支持逐句生成与上下文连贯韵律。*

创新在于 **S³ 监督语义分词器**：在多语言 ASR 编码器中部插入向量量化层，用监督语义信号约束 token。Table 7 显示同等条件下 HuBERT token 换成 S³ token，WER 从 7.41% 降到 5.05%，最终 3.17%/SS 69.49——逼近原始录音（3.01%/69.67），碾压 VALL-E（18.70%/53.19）。

**FireRedTTS-2** 走了另一条极简路线（架构见上图 b）：12.5Hz 流式 RVQ 分词器直接挂 Vocos 声学解码器出波形，**没有独立的 token-to-speech 模块**；双 Transformer（大模型出第一层 token、小模型补剩余 15 层）替代 delay-pattern，首包延迟 <100ms。

**实测表现与论文的自白**：我们实测 CosyVoice 克隆 TCF 仅 **0.58 全场垫底**、FireRedTTS3 0.77 居前列。有趣的是，这个现象不用我们猜原因——FireRedTTS-2 论文第 4.2 节亲口承认：

> "systems such as Seed-TTS inject timbre through dedicated diffusion or flow-matching modules, further boosting similarity."（Seed-TTS 那类系统通过专门的扩散/流匹配模块注入音色，进一步推高相似度）

即：**CosyVoice 代表「两段式 + 独立音色注入」路线，音色保真完全压在流匹配段的说话人嵌入这一个单点上；FireRedTTS-2 为换取低延迟与长对话稳定，主动放弃该路线并承认 SIM 吃亏（0.736 vs Seed-TTS 0.796，Table 2）**。扩散/流匹配的逐步去噪是一次次平均化，参考音频里的音色个性最先被抹平——我们的实测和两篇论文的立场恰好互为印证。

另一个谈资：CosyVoice Table 8 的 SS 81.58 竟然**高于真人录音的 74.15**。FireRedTTS-2 论文还引用前作观点「objective metrics cannot faithfully reflect TTS performance」。客观指标会撒谎，这也是我们做横评时坚持多指标交叉的原因。

---

### 流派 4：少样本微调派 —— GPT-SoVITS

**出处**：**没有正式论文**。本地仓库与上游 GitHub 全文检索均无 arXiv 引用，效果论证靠 demo 与社区实测；理论血统可追溯 VALL-E/SoundStorm（T2S 代码标注 "modified from SoundStorm"）。这个「社区神话无论文背书」的事实本身就值得写进选型考量。

**架构**（依据官方仓库与源码整理，GPT-SoVITS 官方未提供架构图，下图为本文依据源码绘制）：

```mermaid
flowchart LR
    REF["参考音频 3~10s"] --> HUB["Chinese-HuBERT<br/>(contentvec)"] --> VQ["VQ 量化 → 语义 token 25Hz"]
    VQ -- "prompt 前缀" --> T2S["T2S 自回归 Transformer<br/>(VALL-E 式 · vocab 1024)"]
    TXT["文本 → 音素 + BERT 特征"] --> T2S
    T2S --> SO["SoVITS 语义条件声码器<br/>(token×音素×参考频谱×说话人嵌入)"]
    SO --> CFM["V3/V5: CFM + DiT 出 mel<br>(V1/V2: VITS 直出波形)"]
    CFM --> VC["HiFi-GAN / BigVGAN v2"]
    VC --> WAV["波形"]
```

核心设计是把克隆拆成 **T2S（文本→语义 token）+ SoVITS（语义→波形）两个可独立微调的轻量模块**，官方口号「1 分钟数据也能训练一个好 TTS」。V5（2026-10 发布）主打三点：大幅提升**无需 SoVITS 微调**时的零样本相似度、新 vocoder 降高频伪影、CUDA Graph + Flash Attention 加速。

**实测表现**：这是最能说明「赛制决定名次」的例子——零样本赛制下老版 GPT-SoVITS TCF 仅 **0.47**、WER 0.35 全场垫底，V5 零样本已到 0.77。它的真正实力在「给几分钟素材微调」后才发挥，但那已超出零样本考题范围。**训练型选手参加即时克隆比赛，成绩不代表实力。** 局限也来自无论文：V1~V5 七个版本并存、官方自己都说 V4「仍需进一步测试」，选型门槛全靠社区口碑。

---

### 流派 5：声音设计派 —— OmniVoice

**出处**：*OmniVoice: Towards Omnilingual Zero-Shot Text-to-Speech with Diffusion Language Models*（arXiv 2604.00688，小米 + k2-fsa/Next-gen Kaldi 社区，Daniel Povey 挂名）。

**架构**（论文 Figure 1，图片来源：arXiv 2604.00688）：不是自回归，而是**扩散语言模型式的单阶段离散非自回归（NAR）**——把多 codebook 声学 token 矩阵随机掩码（每个时刻独立采样掩码率，平均 50% token 进损失，比逐层掩码多 C 倍有效监督），双向 Transformer（Qwen3-0.6B 初始化——首个吃到 LLM 初始化红利的 NAR TTS）迭代 32 步并行「填空」，Higgs-audio tokenizer 解码回音频。没有 G2P，直接用预训练 LLM 的 subword 分词。

![OmniVoice 架构（论文 Figure 1）](blog-assets/papers/omnivoice-fig1.png)

*OmniVoice 架构：指令与转写 token 组成文本序列，声学 token 矩阵随机掩码后由双向 Transformer 迭代并行补全，单阶段直出多 codebook 声学 token。*

**数据对照**：论文报 58 万小时、600+ 语言——「迄今最广语言覆盖」；FLEURS-102 平均 CER **4.00%，优于 ground truth 的 5.11%**（又一个客观指标超真的例子）；仅 0.8B 参数，H20 上 16 步 RTF **0.0319**。我们实测：RTF 0.49 全场最快（部署条件不同，绝对值不可比，但「最快」的相对结论一致）、克隆 TCF 0.71 中游。定位独特：没有任何参考素材、只需要「一个合适的声音」的场景——有声书、虚拟主播起号。

**论文自述局限**（Appendix E）：纯开源数据训练质量参差、指令跟随受限于指令数据质量、复杂数字/符号未优化、NAR 尚无少步蒸馏方案、仅限学术用途。

### 一张表看清流派

| 流派 | 代表 | 论文出处 | 克隆 TCF | 音质 UTMOS | 速度 RTF | 硬伤 |
|------|------|----------|:---:|:---:|:---:|------|
| 参考克隆派 | IndexTTS | 2502.05512 | **0.82** | 2.09 | 1.66 | 不支持流式、无素材无用武之地 |
| LLM 自回归派 | Qwen3 / Fish / dots / VoxCPM | 2601.15621 等 | 0.60~0.72 | **2.28~2.35** | 0.15~7.21 | 方差极大：跑偏、慢、量化掉相似度 |
| 流匹配/扩散派 | CosyVoice / FireRed3 | 2407.05407 等 | 0.58~0.77 | 2.13~2.21 | 1.16~2.95 | 音色个性被采样平均化（论文自认） |
| 少样本微调派 | GPT-SoVITS | 无论文 | 0.47~0.77 | 1.72~2.07 | 0.85~1.40 | 零样本实力打折、版本乱 |
| 声音设计派 | OmniVoice | 2604.00688 | 0.71 | 1.99 | **0.49** | 克隆非其主业、仅学术许可 |

---

## 三、量化的代价：Python vs C++（GGUF q8）A/B 实测

第二轮评测回答一个工程界关心的问题：把 Python 推理换成 C++ + GGUF q8 量化（audio.cpp 引擎），会损失什么？

| 引擎 | Python TCF | 量化后 TCF | Python RTF | 量化后 RTF | 加速比 |
|---|:---:|:---:|:---:|:---:|:---:|
| CosyVoice → CosyVoice3 | 0.58 | **0.82** | 1.16 | 0.12 | 9.7× |
| FireRedTTS3 | 0.77 | 0.75 | 1.34 | 0.22 | 6.1× |
| dots.tts | 0.74 | 0.73 | 2.44 | 0.35 | 7.0× |
| VoxCPM → VoxCPM2 | 0.72 | 0.59 | 1.01 | 0.17 | 5.9× |
| Qwen3-TTS | 0.67 | — | 3.42 | 0.15 | 22.8× |

三个结论：

1. **速度是压倒性的**：同源引擎 RTF 加速 5.6×~23×，无一例外，生成延迟普遍进入 1~2 秒级，首次达到实时交互可用区间。
2. **音质基本无损**：多数引擎克隆相似度差距 ≤0.03；扩散/流匹配架构对 q8 量化几乎无感，Ming、Qwen3 的随机赛道音质分反而更高。
3. **但量化打伤的主要是音色保真而非音质**：VoxCPM2 克隆 TCF 从 0.72 掉到 0.59（−0.13），听感「清晰但不太像了」。

第 3 点在原理上并不意外——回到 VoxCPM 的架构：音色恰恰存放在 RALM 负责的「残差细节」里，是叠加在量化骨架之上的高维精细信息，**恰是 q8 量化的第一受害者**。而 dots.tts 的语义反馈回路、FireRed 的低帧率分词器对量化就更鲁棒。

（CosyVoice 的跃升含模型代际因素 v1→v3，需辩证看待；但「代际升级 + 量化」叠加后能追平全场克隆第一，本身就是量化路线可行性的有力证据。）

---

## 四、局限性清单：实测翻车实录

论文 demo 和生产可用之间，隔着下面这些坑——全部来自评测日志：

- **空音频 bug**：Ming-3.0-TTS 男声读日期/长数字文本时输出静音，20 条里挂 1 条，把整体字错率拉到 0.07。数值类文本是 TTS 的经典雷区，各引擎强度不一。
- **资源门槛挡住参赛资格**：Faster CosyVoice 需要 17GB 空闲显存、Drama 3 需要 20GB+8GB 双卡，评测当天机器排不开，直接全线弃赛。开源模型的推荐配置往往是"理想实验室条件"。
- **上游假成功**：某些上游服务出错时仍返回 HTTP 200，包装层若不校验音频内容，会把坏结果当成功存下来。我们在队列层加了音频内容校验兜底。
- **自回归跑偏**：dots.tts 的 0.61 字错率（见流派 2）不是玄学——其论文 Limitations 自己承认 BPE 直连方案对外来词、术语、专有名词有覆盖上限。这类问题在论文的规范评测集上暴露不出来，但生产文本里到处都是雷。

另一个横向观察：四份自回归/连续方案的技术报告里，**没有一份在正文正面讨论幻觉问题**——Fish S2 把它放进 RL 后训练动机里一笔带过，dots.tts 和 VoxCPM 把它当设计动机而非遗留缺陷。但我们的实测说明它真实存在，且是这条路线最大的生产风险。

---

## 五、选型速查与结语

| 你的需求 | 首选 | 备选 |
|----------|------|------|
| 克隆要最像（有参考音频） | IndexTTS（TCF 0.82） | PilotTTS、audio.cpp CosyVoice3 |
| 无参考素材，描述生成音色 | OmniVoice（最快最广） | Qwen3-TTS VoiceDesign |
| 音质优先、读音要准 | FireRedTTS3（均衡王） | Fish-Speech（慢但好听） |
| 实时交互 / 流式 | Qwen3-TTS（97ms 首包） | audio.cpp 量化版（RTF<0.5） |
| 中文方言 | CosyVoice 系（18+ 方言） | — |
| 有素材、可训练、追求极致拟真 | GPT-SoVITS 微调 | — |

回到主线：**克隆相似度、音质、速度、可控性四个维度互相牵制，没有全能选手**。克隆派牺牲了灵活性，自回归派赌上了稳定性，扩散派交出了音色个性，微调派放弃了即时性。选型的正确姿势不是寻找"最好的 TTS"，而是确认自己最不能妥协的那个维度——然后接受其余的折衷。

论文自报分数与实测分数的系统性落差还提醒我们另一件事：**技术报告的评测集永远是模型的主场**。数字类文本、弱约束场景、非理想显存条件下的行为，只有自己跑横评才知道。

---

*评测数据快照：主榜 15 引擎（2026-11-04）、audio.cpp A/B 8 引擎（2026-11-11），均为 10 条中文文本 × 2 参考音色的均值。论文出处：IndexTTS 2502.05512 / Qwen3-TTS 2601.15621 / Fish-Speech 2411.01156 / Fish-S2 2603.08823 / dots.tts 2606.07080 / VoxCPM 2509.24650 / CosyVoice 2407.05407 / FireRedTTS-2 2509.02020 / OmniVoice 2604.00688。各引擎深度解析见姊妹篇《当我们把 10 种开源 TTS 塞进一个平台》（docs/blog-tts-overview.md）。*
