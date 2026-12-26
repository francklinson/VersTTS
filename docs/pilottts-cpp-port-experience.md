# PilotTTS → audio.cpp (GGML) 移植经验总结

> 项目周期：2026-11；分支：`pilot-tts-port`（仓库位于 `VersTTS/audio.cpp-src/`，2026-11-14 由 `/mnt/test/scripts/VersTTS/audio.cpp-src` 迁入项目内）
> 移交提交：`5e6ab96`（转换器+GGUF）→ `66237b9`/`b3354f0`/`2939009`（四段 C++ runtime）→ `81d1077`（四项修复）→ `3127f46`（tokenizer 目录修正）
> 状态：**全链路已验证**——golden 贪心 codes 与 Python 逐步一致后合理分叉、正常 EOS、端到端 5.5s/24kHz 音频出片

---

## 一、项目概况

### 1.1 模型结构

PilotTTS 是一条五段式语音克隆链路：

```
参考音频(16kHz)
    │
    ├─→ CAM++ 说话人向量 (192d) ──────────────────┐
    │                                              ├─→ conds_full 前缀 (33×1024)
    ├─→ w2v-bert-2.0 hidden-17 → mean/std 归一化   │      │
    │        (1024d×599帧)                         │      │
    │           ↓                                  │      │
    │    Conditioning Conformer (6层,512d) ──→ PerceiverResampler ┘
    │                                              │
    └─→ 原始波形 ──────────────┐                  │
                               ↓                  ↓
                    Fun-CosyVoice3 Flow+HiFT ← Qwen3-0.6B AR 解码器
                               ↓                  ↑
                          24kHz 音频 ←──── speech codes (6563 词表)
```

关键常量：`audio_tokens=6563`（separator=6561, EOS=6562）、融合 embedding 表 **158499 行** = cat([audio_embedding(6563), qwen_embed(151936)])、Qwen3-0.6B 为 28 层 / 16 头 / 8 KV 头 / head_dim **128**（≠hidden/heads）。

### 1.2 移植产物

| 模块 | 文件 | 说明 |
|---|---|---|
| 转换器 | `tools/community_models/convert_pilot_tts.py` | checkpoint → 扁平 safetensors → GGUF |
| Golden 参考 | `algorithms/PilotTTS/golden_dump.py` + `golden_ref/` | 七阶段中间张量 + manifest |
| w2v 前端 | `src/community_models/pilot_tts/w2v_frontend.cpp` | w2v-bert-2.0 + 归一化 |
| 条件栈 | `src/community_models/pilot_tts/conditioning.cpp` | Conformer + Perceiver（手写 ggml 图） |
| AR 解码 | `src/community_models/pilot_tts/ar.cpp` | 基于 CausalDecoderRuntime（复用 Qwen3 runtime） |
| 声码器 | `src/community_models/pilot_tts/vocoder.cpp` | 复用 CosyVoice3 flow+HiFT runtime |
| 会话 | `src/community_models/pilot_tts/session.cpp` | 任务编排、CAM++、音频前端 |

---

## 二、方法论：golden 对比是移植的命脉

### 2.1 分阶段参考体系

```
01 spk_emb → 02 w2v features → 03 w2v normed → 04 conformer
→ 05 perceiver conds → 06 AR codes → 07 vocoder wav
```

Python 端固定 seed=42 + 固定文本 + 固定参考音频，把每个中间张量存成 safetensors + JSON manifest；C++ 端用环境变量（`PILOT_TTS_DUMP_DIR`）门控的临时 dump 逐步对比。**没有这个体系，后面的调试全部无从谈起**——每个阶段的对比结论都能明确排除一整类嫌疑。

### 2.2 分层隔离实验

最有价值的一个实验：把 **C++ 的 conds 喂给 Python AR**（`/tmp/test_cpp_conds.py` 复刻贪心循环）→ 155 codes 正常 EOS。这一个实验直接把 bug 从全链路压缩到 "C++ AR runtime 内部"，证明 conformer/perceiver 功能正确、问题不在条件数值漂移。

### 2.3 二分定位：输入 → hidden → logits

分叉时按此顺序二分，**优先怀疑输入**：

1. dump 完整 prefill 输入（本次在 53 步 vs 69 步上直接抓到 tokenizer 根因）
2. dump 最后一步 post-norm hidden（corr 0.92 → 0.9999 一步锁定范围）
3. 最后才逐层对比 logits

### 2.4 本次最贵的一课

> **"top5 排名一致但数值有系统性偏差" ≠ 计算图 bug。先查输入本身。**

tokenizer 出错时输出不报错、不崩溃——条件被污染后分布仍然“看起来合理”，top5 排名都能对上，只是概率值差 0.15 nats。我沿着 attention/rope/qk-norm/精度排查了整整一轮（切 ManualRepeat 排除 flash attention、对比 f16/f32、Python fp32 对照），最后 dump token 序列一击命中。被污染的输入产生的错误，伪装得最像数值问题。

---

## 三、踩过的坑（按代价排序）

### 坑 1：Tokenizer 特殊 token 解析（根因，最贵）

**现象**：AR codes 在第 2~3 步分叉，313 codes 无 EOS，死循环在低 token 区。

**根因**：`encode(formatted, false)`（parse_special=false）时，CONTROL 属性 token 不做整词匹配。`<|0.00|>`、`<|zh|>`、`<|0.02|>` 这些 wrapper 被碎成字节级 token——69 步 prefill vs Python 正确的 53 步（33 conds + 19 text + 1 separator），AR 文本条件完全错乱。

**修复**：`parse_special=true`。这些 timestamp/language wrapper 在 Qwen tokenizer_config 里是 CONTROL 属性，只有开启特殊 token 解析才整词匹配（`llama_tokenizer` vendor 代码 `tokenizer_st_partition` 的行为）。

**衍生发现**：PilotTTS 自带 tokenizer（`algorithms/PilotTTS/tokenizer/`）与底层 Qwen3-0.6B 的 tokenizer **不完全相同**——前者多 142 个副语言 token（`<|LAUGH|>`、`<|SIGH|>`、`<|CRY_SPAN|>`…到 id 151810），转换器默认取错了一份。已把转换器默认改为 `model_dir/tokenizer`，找不到才回退 Qwen3-0.6B。

**通用规则**：移植任何带 tokenizer 的模型，第一件事核对 tokenizer 文件的身份和版本（md5 对比），并做端到端 token 序列 diff。config 声明和实际运行行为冲突时，以运行时为准。

### 坑 2：ggml 的三个 API 语义陷阱

文档靠不住，全部靠读 ggml.c 源码定案：

**① `ggml_permute` 语义反直觉**

```c
// ggml_permute(ctx, a, p0,p1,p2,p3) 执行 result->ne[pN] = a->ne[N]
// 参数说的是"输入维度 N 落到结果的哪根轴"
// split_heads: [head_dim, heads, 1, rows] → [head_dim, rows, heads, 1]
//   正确参数 (0,2,3,1)   ✗ 错误直觉 (0,3,1,2)
ggml_permute(ctx, split, 0, 2, 3, 1);
```

改错参数在 CPU 上可能"碰巧能跑"，到 CUDA 广播断言才炸。

**② `ggml_mul_mat` 批处理对 ne[0] 求和**

attention 的 `attn @ v` 必须先把 v 转置成 `[T_kv, head_dim, heads]`：

```cpp
ggml_tensor * v_t = ggml_cont(ctx, ggml_transpose(ctx, v));
ggml_tensor * context = ggml_mul_mat(ctx, v_t, attn);  // [head_dim, T_q, heads]
```

否则 ne[0] 维度断言直接崩。

**③ CUDA 后端 op 能力差异**

CUDA 没有 SIGMOID unary，构建图时被 `validate_backend_graph_supported` 拒绝。GLU 的门控用 erf-gelu 恒等式绕过：

```
sigmoid(x) = 2·gelu_erf(2x) / (2x)     （x=0 处由连续性取 0.5）
```

**通用规则**：移植前先过一遍目标后端的 op 支持表；ggml API 语义以源码为准。

### 坑 3：权重语义必须逐项回源验证

**① AR 文本 token 偏移 off-by-two**

Python 源码表达式是 `text_tensor + vocab_size + 2`，其中 `vocab_size = audio_tokens - 2 = 6561`，所以真正的偏移 = 6561 + 2 = **6563 = audio_tokens**。我第一版想当然写成 `audio_tokens + 2`。修掉后 codes 779 → 313（仍非根因，但必要）。

**通用规则**：移植偏移/索引类常量，必须回溯源码里常量的定义链，不能只看表达式字面值。

**② lm_head 是否 tie**

Qwen3 config 声明 `tie_word_embeddings: true`，但 checkpoint 里 lm_head 是**独立训练的** 151936 行权重，且 `load_state_dict` 零 missing key 验证了运行时非 tie。C++ 切前 6563 行做 audio logits 是正确的。

**通用规则**：config 声明与 checkpoint 内容冲突时，以实际加载行为（missing/unexpected keys）为准。

**③ 融合 embedding 表布局**

158499 行 = audio 部分（前 6563 行）在前、qwen 文本部分在后。转换器原样透传但要显式验证行数（`require_metadata shape`），C++ 端 `embedding_rows` 从 GGUF 元数据读取而非硬编码。

### 坑 4：数值漂移要有合理的预期标尺

实测漂移传播链（w2v 输入即有 1.9e-3 级差异，个别帧 outlier 至 0.19）：

```
w2v 1.9e-3 → embed 后 4e-2 → conformer 6 层放大至 0.16 (corr 0.97) → conds 0.087
```

关键判断：**这个量级的 conds 漂移，Python AR 拿去照样正常出 EOS**。所以当 C++ 在类似 conds 上死循环时，唯一结论是"C++ 有真 bug"，而非归咎于漂移。

修复后的达标线：

| 指标 | 修复前 | 修复后（达标） |
|---|---|---|
| prefill top5 vs Python fp32 | 排名同、偏差 0.15 nats | 偏差 **0.003 nats** |
| last hidden corr | 0.92（结构性差异） | **0.999994**（纯 f16 漂移） |
| codes | 313、无 EOS | 138、正常 EOS、与 golden 前 4 步一致 |

贪心序列不可能逐位复刻（条件已漂移），**对齐前几步 + 正常 EOS + 合理长度**就是移植成功的判据。

### 坑 5：权重 shape 校验是转换器的第一道防线

转换器 `_validate_pilot_tts()` 提前核对全部关键张量 shape，C++ 端 `require_tensor_shape` 再验一遍。实际抓到过 `proj_context` 是 `(1024, 512)` 而非想当然的 `(512, 1024)`。双向校验让"转换器映射写错"在**加载期**就炸，而不是推理期输出垃圾。

---

## 四、可复用的流程模板

1. **读 Python 源码建立逐模块语义清单**——重点盯三个高危点：常量定义链、tie/untie、tokenizer 身份
2. **写 golden dump 脚本**——固定 seed + 文本 + 参考音频，逐阶段存张量
3. **写转换器 + shape 双向校验**——加载期拦截映射错误
4. **C++ 逐模块实现，每完成一段就和 golden 对一段**——绝不全部写完再联调
5. **分叉时按"输入 → hidden → logits"二分**——优先怀疑输入（tokenizer/权重映射/偏移常量），其次才是计算图细节
6. **先在 CPU 后端过一遍 op 支持性，再上 CUDA**
7. **调试代码用环境变量门控**（`PILOT_TTS_DUMP_DIR` / `PILOT_TTS_AR_DEBUG`），收尾统一清除后提交

---

## 五、调试时间线复盘（供后来者对照）

| 步骤 | 结论 | 是否收敛 |
|---|---|---|
| f16 vs f32 GGUF dump 对比 | 逐位相同 → 排除量化 | ✓ 排除一类 |
| Python fp32 + C++ conds → EOS 正常 | bug 在 C++ AR runtime | ✓ 大幅压缩范围 |
| prefill top5 对比 | 排名同、数值差 0.15 nats | ✗ 误导性线索（"计算对但有数值差"） |
| 切 ManualRepeat 排除 flash attention | 结果不变 | ✓ 排除一类（但白花一轮） |
| dump last hidden | corr 0.92 → 结构性差异 | ✓ 锁定"进 decoder 之前" |
| **dump 完整 prefill 输入 + token 序列** | **53 步 vs 69 步 → tokenizer 碎片化** | ✓✓ 命中根因 |

如果重来一次，第 3 步就应该警觉："排名一致但数值系统偏差"时直接 dump 输入，能省掉第 4~5 轮。

---

## 六、一句话版本

> 移植 = 语义翻译 + 数值验证。语义翻译要防"想当然"（常量、tie、tokenizer 身份、ggml API 语义），数值验证靠 golden 分阶段对比——而当对比结果"结构对、数值系统偏差"时，**先查输入再查计算**，因为被污染的输入产生的错误，伪装得最像数值问题。

---

## 附：待办与资产位置

- 测试模型：`/tmp/pilot_f16_model/`（f32 GGUF 扁平布局，root 文件 + GGUF 同目录）
- 演示音频：`audiocpp-test/pilot_tts_demo/`（golden 文本 + `<|LAUGH|>` 情感 token 两条）
- golden 参考：`algorithms/PilotTTS/golden_ref/`
- 待办：VersTTS 主服务接入（engine key `pilot_tts`，参照 [[verstts-audiocpp-integration]] 的 audiocpp 28 方案接入模式）→ Vue 前端卡片 → 天梯榜 A/B
