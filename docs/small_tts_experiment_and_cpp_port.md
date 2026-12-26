# small_tts 本地实验记录与 audio.cpp 移植方案

> 日期：2026-12-17。前置调研见 `small-tts-4.6m-survey.md`（结论：非商用许可，仅本地试验，不入平台）。
> 本文第一部分是本地实验的完整记录（环境、权重结构、8 语冒烟结果）；第二部分是 audio.cpp 移植方案设计。
> 参照前例：VoXtream 移植（`verstts-voxtream-cpp-integration`）、Hojo V2 移植（commit 140feb3 前序）。

---

## 一、实验记录

### 1.1 环境与资产

| 项 | 位置 | 说明 |
|---|---|---|
| 权重 | `models/small_tts/small_tts_voices.pt` | SHA256 校验通过；18.5MB（golden dump 依赖） |
| GGUF | `models/small_tts/small_tts.gguf` | 21MB，CPP 运行时权重（P0 转换产物） |
| 中文词典 | `models/small_tts/zh_dict.bin` | v2，2.1MB（CPP zh 前端） |
| 上游代码 | `models/small_tts/small_tts-repo/` | gh-proxy 克隆，commit 见 git log（golden dump 的 REPO 路径依赖） |
| 运行环境 | `envs/small-tts/` | pyenv 3.11.11；torch 2.7.1+cpu **硬链接复用 hojo-tts venv**；golden dump 对拍依赖，保留 |
| 语言包归档 | `models/small_tts/pip-wheels/`（201MB） | 全部 wheel/sdist 备份，环境可依此重建；venv 已坏时可删此目录重建 |
| espeak-ng | `models/small_tts/espeak-ng/` | 1.51 源码编译可执行文件（系统只有库）；Python 侧冒烟用 |
| 德语词典 | `models/small_tts/deps/german_mfa.dict` | MFA（CC BY 4.0），`TINY_VOCA_DEPS` 指向该目录 |

**已清理**（2026-12-17，实验收尾）：clone_plain/clone_pulled 权重（40MB，克隆在范围外）、sr_accent.tsv.gz（5.7MB，塞语未集成）、small_tts-repo/samples（7.7MB）、outputs/small_tts_debug（116K，P1 调试残骸）、/tmp 试听 wav。golden 集 `outputs/small_tts_golden/`（26MB）保留——它是回归门禁，任何 runtime 改动都要跑 `small_tts_compare`。

**坑**（详见记忆 `verstts-small-tts-local-trial`）：
- cp311 torch 扩展在 pyenv 3.12 venv 下 `_C` 加载失败——复用 hojo torch 必须 3.11；
- gruut 无 wheel 只有 sdist，且传递依赖一长串（babel/dateparser/pycrfsuite/jsonlines/attrs/tqdm），无 pip venv 下手动解包装入；
- catt-tashkeel 的 `eo_model` ONNX 首次运行时从 GitHub 下载，被墙——手动 gh-proxy 下载解压到 `catt_tashkeel/onnx_models/eo_model/`；
- 发布模型英语前端是 dizione v4（`built/` 数据仓库不带，自建需 1.5h），回退 espeak：`TINY_VOCA_FRONTEND=espeak PATH=.../espeak-ng/usr/bin:$PATH` + `--allow-frontend-mismatch`。

### 1.2 冒烟结果（全部通过）

| 验证项 | 结果 |
|---|---|
| 普通话 4 音色 | ✅ 24kHz，峰值 0.79-0.97，能量分布正常 |
| 8 语言各一句 | ✅ en/fr/zh/de/es/ru/ar/sr 全部出音频 |
| 流式 vs 整句一致性 | ✅ **-82.0 dB**（论文自报 -59dB），样本数完全一致 |
| 跨语言音色 | ✅ 德语音色 `thorsten_zh` 组合直接读中文 |
| CPU 速度 | RTF 0.059（17× 实时），单条峰值内存 319MB（含 torch 运行时） |
| 克隆链路 | 未试（需 wavlm-base-plus-sv，独立许可 CC BY-SA 3.0） |

运行模板：

```bash
PY=envs/small-tts/bin/python
CKPT=models/small_tts/small_tts_voices.pt
$PY -m tiny_voca.infer --checkpoint $CKPT --voice fleurs_zh_f01 --lang zh \
    --text "..." --output out.wav
# 英语另需: TINY_VOCA_FRONTEND=espeak + PATH 注入 + --allow-frontend-mismatch
# 德语另需: TINY_VOCA_DEPS=models/small_tts/deps
# 塞语另需: TINY_VOCA_SR_ACCENTS（词典已删，如需塞语从上游重新下载）
```

注意：CLI 参数是 `--checkpoint`（`--run` 需要 pip 安装的 `voca` 入口，我们没装）。

---

## 二、CPP 移植方案

### 2.1 为什么值得移植 / 难度定位

- **目标**：脱离 torch/Python 运行时，按 audio.cpp 社区模型格式（GGUF 权重 + `src/community_models/small_tts/` runtime），复刻 VoXtream/Hojo 的移植路径。
- **体量对比**：VoXtream 全链 7.5k 行（其中 AR 声学头对拍最难）；small_tts 预估 **2-3k 行**，因为：
  1. 声码器**不是神经网络**——解析式 source-filter，无 AR 解码、无 KV cache、无 GAN；
  2. 官方自带 ONNX 导出层 `export.py`，作者已把所有 ONNX 不友好算子改写完毕（等价于替我们做了一轮"算子可行性证明"）；
  3. 上游 `scripts/check_onnx.py` 即对拍基线工具。
- **不利因素**：三段 Stack 都带 causal chunk mask（`bounded_conv` 的 `end` 掩码），流式口径与整句不同——移植分两期，先整句后流式。

### 2.2 发布权重实测结构（转换器的依据）

checkpoint 顶层：`format_version=4, step=346000, config(dict), frontend, annotation, model(state_dict)`。

**实际 Config 与代码默认值有出入**（转换器以 checkpoint 内 config 为准）：

| 字段 | 发布值 | 代码默认 | 备注 |
|---|---|---|---|
| vocab_size | 151 | 151 | 76 上游 + 12sr + 9fr + **26zh** + 6de + 14ru + 8ar |
| stress_levels | **13** | 8 | 重音 + 普通话声调等 |
| cep_causal | **200** | 80 | `vocoder.harmonic.weight: (218,192)`：200+16+2(hop 子帧增益) |
| pitch_filter | **7** | 0 | 预测音高做三角加权平滑 |
| chunk_words | **3** | 0 | 流式模型（整句推理也必须按 3 词块算 `end` 掩码） |
| shared_voice | True | False | voices(88×192) 与 languages(8×192) 分离查找表 |
| voice_dim | 0（voices 版）| — | 克隆版 512，voice_hidden=176，多 3 组投影 MLP |
| speakers | **704** | 4 | 88 音色 × 8 语言全交叉条目，`<voice>_<lang>` 命名 |

总参数 **4,611,331**，state_dict 185 个张量。权重全部为常规线性/conv1d/embedding，无 quantization、无复杂 buffer（lifter/window 等 `register_buffer(..., persistent=False)` 需在 CPP 端按公式重建，不进 GGUF）。

**克隆版权重**（plain/pulled 同构）：4,984,531 参数，多 `voice_projection` / `frame_voice_projection` / `acoustic_voice_projection` 三组 `Linear(512→176)→SiLU→Linear(176→192)`，输入是 wavlm-base-plus-sv 的 512 维 x-vector。P2 阶段再考虑（需先移植 WavLM 前端，或服务侧保留 Python 算 embedding 传入）。

### 2.3 计算图（整句推理，B=1）

```
tokens[N] int, stress[N] int, voice_idx int, speed, pitch_shift, pitch_range
  │
  ├─ embed: tokens(151) + stress(13) + voices(88)[voice_index] + languages(8)[lang]   ← token_condition
  ├─ encoder = Stack×4（rotary attention + depthwise conv7 + GELU MLP，全程带
  │              chunk_end 掩码：每 token 只看本 3 词块及之前 ← bounded_conv）
  ├─ duration = Predictor（conv3×2, 128ch）→ 2 输出:
  │     log(1+frames)（clamp[0,ln401], round, /speed, min1） + presence logit
  │     phone token 强制 present；非 phone 且 logit≤0 → 时长 0
  ├─ expand: 按 duration 重复 token hidden + frame_position(Linear(3→192))
  │     + frame_voices(88)[voice_index]     ← 帧 3 特征: (rel, 1-rel, log1p(owned)/4)
  ├─ prosody_stack = Stack×2 → prosody_head → 3 输出: logF0 / voiced logit / logRMS
  │     其中 logF0 过 pitch_filter=7 三角平滑（backwards-only，无未来依赖）
  │     元音 token 的帧 voiced 强制为 True（clamp_min(2.0)）
  │     widen_pitch: 围绕 voiced 均值缩放 pitch_range 倍
  ├─ hard_prosody → clamp: F0∈[-2,1.5], voiced∈{0,1}, RMS∈[-4.5,3.0]
  ├─ acoustic_stack = Stack×5 ← prosody_hidden + prosody_projection(3→192)
  │
  └─ SourceFilter 声码器（无神经网络权重之外的部分）:
       harmonic head: Linear(192→218): cep_causal 200 + cep_anti 16 + 2 子帧增益
       noise head:    Linear(192→36):  noise_cep 32 + 4 子帧增益
       谐波支: 帧间倒谱线性插值 → lifter 加权 → 加 gain → rfft 矩阵(200+16 列)
               → exp(clamp(-14,6))·e^{jθ} 复数响应 [frames, 257]
       噪声支: 同构，rfft 矩阵 32 列 [frames, 129]
       脉冲源: pulse_train——log 域帧间 F0 插值，带限谐波闭式和，
               相位用 24bit 定点分数圈累加（export.py 的 f32 等价实现，照抄）
       噪声源: seed 控制的 randn（每行独立 Generator，CPP 端可用任意 PRNG，
               但对拍阶段必须复刻 torch.Generator 或把 noise 作为输入注入）
       STFT 域时变滤波: analysis conv(定核) → 复乘 → synthesis conv_transpose
               → 除以 window² overlap 包络 → 两支相加 → 24kHz 波形
```

**关键实现细节（对拍陷阱清单）**：
1. `rotary_table` 用 fp32 计算 cos/sin，`rotate` 是 interleave 偶奇对（`x[...,0::2]`），不是常见的分半式；
2. `bounded_conv` 的掩码方向：kernel tap 位置 ≥ `end[b,t]` 读零——整句模式下 `end=None` 可整体跳过，但本模型 `chunk_words=3`，**整句推理也必须算 `chunk_ends`**（这是与"关掉流式"最易混淆的点）；
3. `chunk_ends` 计算：词首 = phone token 且前一个不是 phone；每第 `(word-1)%3==0` 的词首开块；块边界取"该位置之后最近的边界"，`cummin(flip)` 实现；
4. `expand` 的 `searchsorted(right=True)` → CPP 端等价于对每个 frame 二分找 owner token；
5. `pulse_train` 官方有两版：训练版 f64 全局 cumsum，export 版 f32 帧内 cumsum + 24bit 整数跨帧相位。**移植采用 export 版**（web runtime 同款，已验证 ONNX 可表达）；对拍时与 Python `synthesize` 的差异主要来自相位精度，预期仍能到 -60dB 以下；
6. noise 采样：`torch.Generator().manual_seed(seed+row)` 每行独立——golden 对拍时用 `--external_noise` 把 noise 作为输入注入（export.py 原生支持），CPP 端同样接受外部 noise 输入，彻底绕开 PRNG 差异；
7. lifter 公式：`1/(1+arange(first, first+size)/4)`，系数 0 处取 2.0；
8. `cepstrum_response` 的 clamp(-14, 6) 在 **exp 之前**；anti 倒谱放 buffer 尾部（`fft-1-i` 位置）flip 写入。

### 2.4 分阶段计划

**P0 — 转换器 + golden dump（已完成 2026-12-17）**
- ✅ `tools/community_models/convert_small_tts.py`：读 .pt → 写 GGUF。
  - 张量命名直接沿用 state_dict 键（185 个权重 + **12 个 const.\* 常量缓冲** = 197 张量，21.6MB，全部 F32）；
  - **设计变更**：原计划 STFT 核/lifter 按公式在 CPP 端重建，实际改为直接写入 GGUF（`const.synth_analysis_real/imaginary`、`const.*_synthesis`、`const.*_envelope`、`const.harmonic_real/imaginary`、`const.noise_real/imaginary`）——这些常量经 f64 FFT 推导，两端公式稍有出入就会引入对拍噪声，落盘最稳；lifter/rotary 仍按公式（简单无歧义）；
  - metadata：`small_tts.config`（config 全量 + speakers 704 + voice_index/language_index/phone_flags/vowel_flags/pitch_offset）、`small_tts.frontend`（符号表 151 + 语言表 + G2P 版本 + 指纹）；
  - 校验：185 张量逐位比对 ALL EXACT + 参数数 4,611,331。
- ✅ `tools/community_models/small_tts_dump_golden.py`：4 组固定输入导出到 `outputs/small_tts_golden/`（22MB，raw .f32/.i32 + meta.json，与 hojo/voxtream 惯例一致）：
  - `zh_short`（单块）/`en_short`（3 块）/`zh_long`（2 块，113 tokens）/`de_cross`（德语音色）——覆盖单块与多块 chunk 掩码两种情形；
  - 每用例分 `semantic/`（synthesize 口径带 chunk_ends：hidden/durations/expanded/prosody/prosody_hard/acoustic/f0/audio_synthesize/noise）和 `vocoder/`（Exportable 算术：harmonic_response/noise_response/pulses/audio）两套；
  - **关键实证**：两口径最终波形 corr≈0.99999997、rms≈1e-5、峰值差 <0.4%——24bit 定点相位方案在 f32 下几乎无损，C++ 移植采用 export 算术成立；
  - **新发现**：官方 `Exportable.forward`（ONNX 导出）语义段不传 `end`（丢掉了 chunk 掩码），与 `synthesize` 产品口径不一致——C++ 移植以 synthesize 口径为准（语义段带 chunk_ends），vocoder 段用 export 算术，golden 已按此分套存放；
  - 工程坑：torch 2.7 收紧 `Tensor.minimum(int)` 报错，export.py 里有两处裸 int 调用——golden 脚本开头打了 `torch.minimum` 兼容 shim（clamp 等价），未改上游文件。

**P1 — 模型 runtime 对拍（已完成 2026-12-17）**
- ✅ `src/community_models/small_tts/runtime.cpp`（~1200 行，纯 host FP32 标量实现——4.6M 参数/192 通道下 ggml 图无收益，参照 hojo `VaeRuntime` 先例）；
  - 全部算子手写：interleave 式 rotary attention（[TRAP 1]）、带 chunk 掩码的 bounded_conv（[TRAP 2/3]）、LayerNorm/GELU/conv1d、duration predictor、expand（二分 owner）、pitch_filter 三角平滑、vowel 强制浊音、24bit 定点相位 pulse train（[TRAP 5]）、外部噪声注入（[TRAP 6]）、lifter/clamp 顺序（[TRAP 7/8]）、子帧粒度倒谱响应、STFT analysis/复乘/synthesis/包络除法（核来自 GGUF const.\*）；
  - 对拍结果（`tools/community_models/small_tts_compare.cpp`，4 用例全 PASS）：hidden/durations/expanded/prosody_hard/acoustic/f0 全部 corr=1.00000000、durations 逐元素零差异；audio corr≥0.99999906（含跨块 en_short 3 块、zh_long 2 块 speed=1.2、de_cross 跨语言音色）；
  - **实现 bug 教训**：depthwise conv 加载时 `in_channels` 传 1 而非 C，导致 `per_group_in=in/groups=0`、卷积退化为纯 bias——对拍第一轮即暴露（convout corr 0.39），逐层 dump 定位；
  - **排查方法沉淀**：`debug_dump` 接口把每个中间张量写到 `<golden>/cpp/`，配合 Python 复刻脚本（`outputs/small_tts_debug/{attn,conv,block0}_parity.py`）二分定位——attention 与 conv 的 numpy 复刻都 corr=1.0，反而把嫌疑收敛到加载参数，教训是"复刻正确≠翻译正确，先查参数装配"；
  - 性能现状：朴素标量实现 RTF≈1.6（15.6s/9.6s 音频），主要热点是 rotary 的 `pow(10000,...)` 在最内层循环重复计算与 qkv 逐 head 重复投影；P3 前优化（预计算 inv 表 + 合并循环），目标 RTF<0.1。

**P2 — 文本前端（前端对拍已完成 2026-12-17；session/assets 接入待做）**
- ✅ `src/community_models/small_tts/frontend.cpp`（~900 行）+ `frontend.h`：
  - 中文：**不移植 pypinyin 的声韵母切分规则**，而是在转换器里直接跑 pypinyin 的 `to_initials/to_finals_tone3(strict=True)` 生成 "initial|final" 词典（`convert_small_tts_zh_dict.py` → `models/small_typinyin_dict`，v2 格式，2.1MB，41923 单字 + 47111 词组）。零声母（yu→v）等省写规则由 pypinyin 自己处理，C++ 端零逻辑；轻声显式标 5（对齐 `neutral_tone_with_five=True`）；
  - C++ 端实现：mmseg 正向最大匹配分词（no_non_phrases 严格模式）+ 单字回退 + tone_sandhi（三声连读/不/一，直接操作 final 声调数字）+ `chinese_syllable` 声韵母→IPA 映射 + `tokenize()`（BOS/EOS/SP/UNK）；
  - 英文：动态加载 `libespeak-ng.so`（框架 `EspeakPhonemizer`），phonememode = `0x03|('_'<<8)` 对齐 CLI `--ipa --sep=_`；stress 解析：**ˈ = CB 88、ˌ = CB 8C**（espeak 输出的 IPA 变体，不是教科书 C2 88）；`canonical()` 回退映射全表；
  - 对拍结果（`small_tts_frontend_compare`）：zh_short/zh_long（113 token 含三声连读变调）/en_short 全部 **tokens+stress 零差异**；
  - **四个真 bug 的教训**：① 手写 UTF-8 字面量错误率高（dʑ 写成 dɑ、ʈʂ 写成 ɖʂ）——最终改为**从上游 SYMBOLS 程序化生成** C++ 表（151 个精确匹配），zh_initials 表手写字节码也踩了 ʈ 的码点坑（U+0288=CA 88）；② `symbol_to_id[emplace_back()] = size()-1` 的求值顺序陷阱导致全部 id 偏 1——改为两行写法；③ 词典 v1 直接 dump 原始拼音（带变音符），C++ 切分失败——v2 用 pypinyin 的 strict 切分预处理；④ espeak 的 phonememode 分隔符在 bits 8-23；
  - **P2 后半 session 接入（完成 2026-12-17）**：`session.h/.cpp`（spec-backed loader + offline TTS session，参照 kitten_tts 模板）+ `model_specs/small_tts.json`；
    - assets 用 `ResourceBundle`（`sources[0].tensors.weights` 用**字符串引用** `"weights:"`——对象形式带 prefix 会按命名空间剥前缀，我们的 GGUF 逻辑名无前缀）；spec 的 `download.kind` 合法值是 `unsupported`（须带 `reason`），UI tags 白名单外会拒；packages 必须有非空 `files`；
    - 端到端验收（`audiocpp_cli --task tts --family small_tts`）：中文 1.72s/41216 样本**与 golden 逐样本数一致**（corr 0.953 的差全部来自噪声种子——golden 用 torch 噪声流，e2e 用 mt19937，谐波支相同）；英文自动语言检测走 en 默认音色 3.63s；`speed=1.3 pitch_shift=0.058` 变体正常；RTF 0.57（未优化）；
    - 请求选项：`voice`（704 speaker 名）、`speed`(0.25-4)、`pitch_shift`、`pitch_range`(0-3)、`seed`；会话选项：`small_tts.zh_dictionary_path`（默认 `<model_root>/zh_dict.bin`）、`small_tts.espeak_library_path/espeak_data_path`；
    - 剩余：其余 6 语前端（按需）、试听验收。

**P3 — 性能优化（完成 2026-12-17）**
- **RTF 0.57 → 0.099（长句 17.2s 音频），达标 <0.1**；四项优化全部保持位级一致（golden 4 用例 corr/maxdiff 数值不变）：
  1. **rotary hoisting**（4.5×）：`pow/cos/sin` 从每个 (q,k,i) 对（O(T²·d) 次超越函数）提到每块预计算 per-row cos/sin 表，Q/K 各旋转一次；allowed-key 预列表替代掩码三连循环。这是最大头：prosody+acoustic 占 96%。
  2. **OpenMP 并行 attention**（~2×）：`collapse(2)` 并行 (h, q_row)，scores 用 `firstprivate` 线程私有 buffer（首版共享索引算错 segfault——每 (q,h) 需 t_len 个 float 而非每行一个）。
  3. **value 累加循环交换**：key-outer 累加让 V 读取连续访存，浮点累加顺序不变（每输出 index 内 key 序不变）。
  4. **Linear/depthwise-conv 帧级并行**：`#pragma omp parallel for` 在 rows>1 时。
- 插桩定位法：perf 被 `perf_event_paranoid` 挡（不动系统配置），改用 stage 级 `steady_clock` fprintf——enc/dur/pros/aco/voc 五段，902 帧 zh_long 得 pros 5.0s + aco 12.3s = 96%，一轮定位根因。
- 剩余瓶颈是 vocoder 的 `response_from_cepstrum`（O(rows·split) 的逐行 rfft 矩阵乘）与 `pulses_24bit` 的逐样本超越函数，各 ~0.5s/900 帧，对 RTF 贡献 <0.02，不再压。
- 端到端验收：8 语各一句与 Python 输出对比（corr + 试听）；性能基准（CPU RTF 目标 <0.1，应显著好于 torch 的 0.059 之外还有加载/启动开销优势）；
- 流式（可选）：`Stack.step` 的增量推理 + `HOLD` 帧延迟。若 simulst 链路未来要用（低延迟端侧 TTS 与流式翻译拼接），这是卖点；否则可无限期推迟——同一权重两种口径，P1 做完整句后流式只是工程增量。

### 2.5 风险与决策点

| 风险 | 缓解 |
|---|---|
| `chunk_ends` 掩码实现错 → 整句输出与 Python 不符且无报错 | golden dump 里专门放一个跨块边界的长句用例；`bounded_conv` 的 `end=None` 快路径先单独对拍 |
| pulse 相位精度 → 谐波支 corr 上不去 | 已选 export 版 24bit 定点相位（作者已验证 ONNX/web 可行）；必要时 harmonic 支单独提高到 f64 累加 |
| 前端中文 sandhi 缺失 → 变调听感差异 | v0 不做 sandhi，验收时试听三声连读case 再决定；pypinyin 规则可移植（纯查表+规则） |
| espeak 版本差异（1.51 vs 训练时的口径） | `--allow-frontend-mismatch` 的存在说明作者自己也接受此差异；试听为准 |
| 克隆版移植范围膨胀 | 明确排除在 P0-P3 外；若要做，服务侧 Python 算 wavlm embedding 传入 CPP（复用 voxtream speaker_encoder 经验） |

### 2.6 许可备忘

代码 PolyForm Noncommercial + 权重非商用：**移植产物仅限本地实验，不入平台服务、不分发 GGUF**。GGUF 转换脚本与 runtime 代码本身是原创实现（方法不受版权保护），但权重转换物仍受 MODEL_LICENSE 约束。
