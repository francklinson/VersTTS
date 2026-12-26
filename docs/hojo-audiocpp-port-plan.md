# Hojo-TTS-Light V2 → audio.cpp 移植方案

> 起草：2026-12-16。前置调研：`docs/hojo-audiocpp-port-survey.md`（若未写，见本文末附录）。
> 目标：把 Hojo V2 从 Python/ONNX（8328 + envs/hojo-tts 1.7GB venv）迁到 audio.cpp ggml CPU 实例，
> 砍掉独立 venv，统一进 audiocpp 运维体系。**保持纯 CPU**（用户决策）。

## 0. 结论与总体判断

**可行，估 3-5 个工作日（P0 一天内出可行性裁决）。**

四类组件全部有 audio.cpp 先例；唯一无先例的是**闭环连续隐变量回馈**
（LM hidden → DiT → 连续 latent → 回馈 LM），这是移植的核心风险点与核心工作量。
VoXtream 移植的方法论（golden dump 逐层对拍）完全适用，且本次有一个独特优势：
**当前 8328 Python 服务还活着，是现成的参考实现**——每一步都能拿它做端到端 golden。

## 1. 模型拆解（全部组件 + 参数量 + GGUF 转换）

权重在 `models/Hojo-TTS-Light-V2/cuda/` 分包，共 4 个转换器：

| # | 组件 | 参数量 | 源文件 | 转换器 | 量化策略 |
|---|---|---|---|---|---|
| 1 | 剪枝 Qwen3 LM（7 层，hidden 1024，GQA 16/4） | 86.5M | `cuda/llm/model.safetensors`（qwen_backbone.*） | `convert_hojo_lm_gguf.py` | F16 基线 + q8_0 对拍；q4 不做（小模型量化损失风险大收益小） |
| 2 | Flow Matching DiT 头（4 层 LocalTransformer） | 70.5M | `cuda/dit/model.safetensors`（head.*） | `convert_hojo_dit_gguf.py` | F16 基线 + q8_0 对拍 |
| 3 | AudioVAE（因果 BigVGAN 风格编解码器） | ~90M | `cuda/audio_vae/model.safetensors` | `convert_hojo_vae_gguf.py` | F16（解码器直接出波形，保守） |
| 4 | ECAPA 说话人编码器 | ~20M | `cuda/speaker_encoder/model.safetensors` | `convert_hojo_speaker_gguf.py` | F32（小且对精度敏感） |

辅助权重（并入 LM 转换器输出）：
- `lm_speaker_linear`（256→1024）、`stop_predictor`（1024→2）、`speech_scaling_factor`/`speech_bias_factor`（标量）
- 来自 `cuda/locenc/model.safetensors`：`locenc.*`（2 层 transformer，patch_size=2）+ `locenc_to_lm_proj.*`

总 F16 体积 ~630MB；全部 q8_0 约 ~330MB。

**注意**：`cuda/llm/online_adapters.safetensors`（vae_to_lm/vae_input_norm）属 raw 训练路径，
公共模型不走——**不转**（Python 侧同结论）。

## 2. 推理链路（移植目标）

克隆模式全流程（12.5 Hz 帧率，一帧 = 80ms 音频）：

```
参考音频(24k) ──► [ECAPA] ──► 256d speaker embedding ──┐
参考音频 ──► [AudioVAE.enc] ──► mu [T_ref, 64] ──► [scale] ──► [locenc+proj] ──► audio embeds ──┐
                                                                                                │
prompt 模板 token ids ──► [embed_tokens] ──► 按 mask 拼接（text/speaker/audio/embed）◄──────────┘
                                                                                                │
            ┌─────────────────────────── 闭环 AR（每帧迭代）◄──────────────────────────────────┘
            │
            │  [Qwen3 LM prefill(prefix)] → hidden[t]
            │      │
            │      ├─► [stop_predictor(hidden)] → argmax==1 ? 停
            │      │
            │      └─► [DiT 单帧]: x=noise[64], z=hidden[1024], cond=prev_scaled_latent[64],
            │           speaker=spk_emb, t=0, dt=1.0, cfg_emb=2.0（1 步蒸馏，全部 embedding 融合）
            │           → velocity → x = x + v*1.0
            │           → [unscale] → latent[64]
            │           → [VAE.dec 增量] → 80ms PCM chunk
            │           → [scale] → [locenc+proj] → 下一帧的 audio embed → [LM decode step]
            └──────────┘ 直到 stop 或帧预算（文本长度估算，2 帧/字）
```

关键数值细节（全部来自源码实证，移植时逐条对拍）：

1. **latent 缩放**：`(mu + bias) * scale`，标量来自 ckpt 的 `speech_scaling_factor`/`speech_bias_factor`。
   训练 zero-pad 首帧 prev（scaled 空间），生成时初始 `prev_scaled = 0`。
2. **DiT 融合**（`_predict`）：`x_hidden = in_proj(x)`；`cond_hidden = cond_proj(cond)`；
   `t_emb = time_mlp(SinusoidalPosEmb(t))`（t=0）；蒸馏版 `dt_emb` 用 **dt=0**（legacy 分支）+
   `step_size_embedding(dt=1.0)` 残差；`cfg_emb = cfg_strength_embedding(2.0)`（zero-init 末层，
   是纯残差）；AdaLN-Zero(speaker) 调制 decoder 层。1 步 Euler：`x = x + velocity * 1.0`。
   **无 CFG 双分支**（蒸馏折入）。patch_size=2 → 单帧 x/cond 都是 [1, 2, 64] reshape。
3. **prompt 模板**（`_VOICE_CLONE_PREFIX`，硬编码英文模板 + special token）：
   ```
   Transform the text into speech output, utilizing the distinct voice of the provided
   speech sample.\nvoice reference:\n<|im_start|> [speaker slot] <|im_end|>\n<|im_start|>
   audio\n [ref mu embeds] <|im_end|>\ntext input:\n {text}\n<|endofprompt|>
   ```
   speaker slot 位置放 `lm_speaker_linear(spk_emb)` 的投影，audio 段放 locenc 投影后的 embeds。
4. **分词**：sentencepiece（`tokenizer/tokenizer.model`），extended vocab 16385（16384 + `<|endofprompt|>`）。
   特殊 token 从 `tokenizer/added_tokens.json` 读。embed_tokens 矩阵已 resize 到 16385。
5. **VAE**：因果卷积（左 pad），encoder_rates [3,5,8,16]（合计 1920 hop = 24k/12.5Hz）、
   decoder_rates [16,8,5,3]；Snake1d + weight_norm + depthwise（groups=d_model//2）。
   解码侧支持 chunk 增量（Python 侧 `audio_vae_decode_chunk.onnx` 就是逐 chunk 的）。
6. **文本帧预算**：`_estimate_max_frames` ≈ `字数 * 2 + 8`（12.5Hz 下 2 帧/字），
   stop head 用 argmax（阈值语义即 argmax==1）。

## 3. 风险清单（按优先级）

| 风险 | 等级 | 缓解 |
|---|---|---|
| 闭环回馈数值路径：q8 下 stop head 判停偏移 → 提前停/复读 | **高** | stop head 保持 F32；golden 对拍帧数+stop_prob 逐帧比对；阈值容忍度用 Python 侧扫参确定余量 |
| DiT 融合细节错（dt=0 legacy + step residual + cfg residual 三路叠加）| 高 | 单帧 golden 对拍（corr≥0.9999）；三路分别消融验证 |
| locenc patch 拼接（patch_size=2，两帧一组进 LM）| 中 | prefix 全量对拍 hidden；eow 对齐无 G2P 干扰（模板固定） |
| VAE 因果卷积 pad 语义 | 中 | encoder/decoder 分别 golden；参照 VoXtream SEANet corr=1.0 的做法 |
| sentencepiece 分词差异（中英混排、数字）| 低 | token 序列 golden 直接比对（确定性，无随机性） |
| q8_0 整体质量 | 中 | F16 全绿后再上 q8；A/B 听感 + CER 对拍不过就留 F16（630MB 可接受） |

**明确不做**：
- teacher 10 步模式（只用 1 步蒸馏版）
- ONNX 导出（直接 PyTorch 权重→GGUF）
- GPU 路径（保持 CPU 是本次移植前提；ggml 后续切换成本为零）

## 4. 分阶段计划

### P0 转换器 + golden 对拍（1 天）——可行性裁决点

**产出**：
1. `tools/models/convert_hojo_{lm,dit,vae,speaker}_gguf.py` ×4（照抄 `convert_acemusic_*.py` 骨架：读 safetensors → 命名映射 → 量 type 映射 → 写 GGUF）
2. `tools/community_models/hojo_dump_golden.py`：调 8328 服务（或直接加载 Python 模型）dump：
   - speaker embedding [256]（固定 3s 参考切片）
   - VAE mu [T_ref, 64]、VAE 解码首 chunk PCM
   - LM prefix 的 token ids + inputs_embeds + prefill 最后一帧 hidden [1024]
   - 闭环前 32 帧：每帧 hidden / stop_prob / latent[64] / PCM chunk
   - 固定 seed=42，torch.manual_seed 后 noise 序列也 dump（对拍用同噪声）
3. `tools/community_models/hojo_{lm,dit,vae,speaker}_compare.cpp` ×4 单层对拍器（照抄 acemusic_compare 模式）

**裁决标准**：四个组件 golden 全 corr≥0.999 → 进 P1；任何组件对不上 → 停下排障（VoXtream 经验：通常是维度/转置/pad 语义错，不是模型问题）。

### P1 C++ session 落地（1.5-2 天）

新增 `src/community_models/hojo/` + `include/engine/community_models/hojo/`：

```
hojo/
├── assets.cpp        # 4 GGUF 加载（照抄 acemusic/assets.cpp）
├── speaker_encoder.cpp  # ECAPA；先评估能否直接复用 voxtream/speaker_encoder.cpp
│                      #   （同为 FbankECAPA，若权重布局一致则 import 复用）
├── vae_runtime.cpp   # 因果 BigVGAN enc/dec；优先评估框架 bigvgan_vocoder 模块
│                      #   （snake_logscale + weight_norm 已有），差异点：因果 pad + depthwise
├── lm_runtime.cpp    # Qwen3 decoder 复用 framework causal_decoder/grouped_query_attention
│                      #   + locenc（2 层小 transformer）+ 拼接逻辑 + stop head
├── dit_runtime.cpp   # LocalTransformer ×4 + 三路 embedding 融合 + 单帧 Euler
│                      #   （无 ACE DiT 的 linear-attention 复杂度，是标准 SDPA 小 transformer）
└── session.cpp       # 闭环 AR 主循环（全移植核心）：prefill → 逐帧 {stop, DiT, unscale,
                       #   VAE chunk decode, scale, locenc, LM step}；帧预算/早停；
                       #   长文本分段（复用 Python 侧 _split_text 同款切分，50 字/段）
```

`model_specs/hojo.json`（tasks: ["tts"], capabilities: clone；options: seed / cfg_strength 只读默认）。

对拍工具 `hojo_gen_compare.cpp`：端到端跑 C++ 闭环 vs golden 全帧序列。

### P2 CPU 实例 + 平台切换（1 天）

1. **CPU 实例**：`audiocpp-test/` 新增 `server_hojo.json`（`backend: "cpu"`, port **8391**, lazy_load）；
   `start_server.sh` 增 `start-audiocpp-cpu` 四连（与 8390 并存，互不影响显存轮换池）
2. **后端 handler**：`task_handlers.py` 增 `audiocpp_hojo` 注册（照抄现有 audiocpp 19 方案的分发模式，
   走 tasks/run 链路）；8328 的 `handle_hojo_task` 改为转发 8391 或直接删除
3. **前端**：engines/index.ts 引擎配置 key 换 `audiocpp_hojo`（emoji/description 沿用），批量模式沿用
4. **验收**：冒烟（克隆短句/长句/批量 10 条/英语）+ 与 Python 版 A/B 同 seed 听感对比 + CER 抽查
5. **下线 Python 栈**：`stop-hojo` → 删 `envs/hojo-tts`（1.7GB）+ 8328 配置；
   `hojo_service.py`/`backend/routers/tts/hojo.py` 删除或归档；部署文档更新终态

### P3 收尾（0.5 天）

- 性能报告：ggml CPU vs Python/ORT 的 RTF 对比（预期至少打平 0.48，大概率更好）
- 文档：部署指南改写（audio.cpp 体系，不再是独立微服务）；本方案文档标记完成态
- 提交拆分：converters / cpp 模块 / 平台接入 / 下线清理 四个 commit

## 5. 回滚

P2 验收不过 → 8328 Python 服务原样还在（不删），前端 key 切回 `hojo`，一次 `restart-main` 恢复。
只有 P2 验收通过后才执行 Python 栈下线——顺序不可颠倒。

## 6. 开放问题

1. ECAPA 是否与 voxtream 的实现同构 → P1 第一步验证，若同构省一天里的半天
2. q8_0 的 stop head 行为 → P0 golden 里直接加 stop_prob 逐帧序列对拍
3. ggml CPU 实例的线程配置 → 128 核机器，`--threads` 扫参（16/32/64）写进 server_hojo.json
4. 8390 GPU 实例将来是否顺带也能跑 hojo（同一 GGUF 双实例）→ 不在本次范围，但架构上零成本

---

## 附录：现状快照（2026-12-16）

- **Python 侧（本次要替换的）**：8328 常驻，ONNX 链路 RTF 0.48~0.56（缓存命中），注册缓存 + 批量 seed 递增已优化，单模式克隆（speaker 可选默认男声1）
- **audio.cpp 侧**：45 个 community_models；相关先例 = acemusic（LM/DiT/decoder 三件套 + golden 方法论）、voxtream（连续隐变量 + 全流式 + ECAPA + G2P）、zipvoice/sopro（flow matching）、fish_drama3（Qwen backbone）
- **部署树**：`/mnt/test/scripts/VersTYS/audiocpp-test`（8390，cuda, device 6）；源码树 `VersTTS/audio.cpp-src`（上游 v0.9.7 同步 + 本地补丁）
- **权重**：`models/Hojo-TTS-Light-V2/`（cuda/ 分包 + onnx/ + tokenizer/，共 916MB + onnx 1.4GB 可删）
