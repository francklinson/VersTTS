# small_tts（4.6M 参数多语言流式 TTS）调研报告

> 调研时间：2026-12-17。来源：每日音频前沿调研（2026-12-17 报告今日重点关注第 1 项）延伸调研。
> 定位：端侧 TTS 轻量化的新下限标杆，与 `hojo-tts-light-v2-survey.md`（本目录）构成对照——两者共同定义了当前"端侧可用 TTS"的参数区间两端（4.6M vs 157M）。
> 结论先行：**技术上只当论文读，不能当方案用**——非商用许可堵死产品路径（§4）；但其三个训练技巧对将来 VersTTS 自训轻量模型有直接方法论价值（§5）。

---

## 1. 基本信息

| 项 | 内容 |
|---|---|
| 论文 | Small Enough for One Core: Multilingual Streaming TTS with 4.6M Parameters — arXiv:2612.24460（45 页） |
| 作者 | Andrija Petrović 等（塞尔维亚 Factory Group，工业界） |
| 代码 | https://github.com/andrijaster/small_tts（⭐4，2026-11-30 建，12-13 更新） |
| 模型 | GitHub Release 挂三个权重文件（18.5-20MB/个） |
| 许可 | **代码 PolyForm Noncommercial 1.0.0 + 权重非商用**（商用需 Factory Group 书面授权）——对比 Hojo V2 的 Apache 2.0，这是决定性差异 |
| 语言 | 英/法/**中（普通话）**/德/西/俄/阿拉伯/塞尔维亚，共 8 语 |
| 训练数据 | 123 小时全自由许可录音（LibriTTS-R/FLEURS-R/LJSpeech/Thorsten-Voice 等），88 个音色 |

## 2. 性能（论文自报 + 与 Hojo V2 对照）

| | small_tts (4.6M) | Hojo V2 (157M) |
|---|---|---|
| 参数量 | **4.6M（1/34）** | 157M |
| 可懂度 | 八语平均 WER 2.4%（Piper 低 0.9，MMS-TTS 低 6.7；去阿拉伯语 4.4%） | Seed-ZH CER 1.13% |
| CPU 首包延迟 | **13-80 ms** | 105 ms |
| CPU 实时率 | **16-69× 实时（单核）** | RTF 0.71 |
| 流式一致性 | 与整句输出差 -59dB（几乎无损） | 未报 |
| 克隆 | 5.0M 克隆版：WER 低于 XTTS-v2 和 OmniVoice，**音色相似度偏低** | SIM 0.725（自认第二） |
| 许可 | ❌ 非商用 | ✅ Apache 2.0 |
| 训练数据规模 | 123h（可复现） | 未公开 |

**解读**：small_tts 在可懂度和速度上不输甚至超过 34 倍大的 Hojo V2，代价是（a）音色相似度双双偏低（克隆版与 Hojo 都不是克隆强项）；（b）123h 训练量决定的自然度上限存疑——论文自己承认流式模式损失 0.19 自然度 MOS（预估），这个口径下"能用"与"好听"的差距需要试听确认（仓库提供 samples/ 和在线试听页）。

## 3. 三个关键技术设计（方法论价值所在）

1. **声音/语言分离查找表**：voice 和 language 各自独立作为查找表（embedding）输入网络，彼此解耦——任何一个语言的音色无需该语言录音即可读其他七种语言（"声音跨语言"）。**这个结构与 VersTTS 多方言/多语言场景直接相关**：若自训中文+方言模型，该设计允许"单语料音色直接读其他方言"。
2. **流式一致性约束**：attention 和卷积只看"词块+过去"，强制流式输出与整句输出逐样本一致（-59dB）。流式不降质是靠损失函数硬约束出来的，不是推理时的近似。
3. **音高/频谱包络时间展宽匹配损失**：解决小模型的过平滑（ robotic 感）——WER 指标抓不住的低音质问题，用时间展宽维度的分布匹配来治。

## 4. 工程完成度

- CLI 极简：`voca speak / meta / data / train` 四命令覆盖推理和全量训练
- **单卡可自训**：`voca train --data ... --preset paper`，预设即论文配方（60k 步，三词块流式）；支持断点续训、自定义 preset JSON、从已有 run 初始化
- 训练数据流程开放：LJSpeech 布局直接可用，`voca meta` 一条命令接入新语料
- 克隆链路：`--clone speaker.wav`，说话人嵌入取自 microsoft/wavlm-base-plus-sv（注意该权重许可为 CC BY-SA 3.0，独立于本仓库）

## 5. 对 VersTTS 的决策

| 动作 | 判定 | 理由 |
|---|---|---|
| 接入平台 | ❌ | 非商用许可；且平台已有 23 种算法，无必要引入许可受限的轻量版 |
| 商用产品选型 | ❌ | 同上 |
| **自训轻量模型时的方法论参考** | ✅ | §3 的三个设计直接可抄——特别是声音/语言分离查找表，是多方言 TTS（参考 `simulst_multilingual_survey.md` 的方言链路）自训时的关键结构 |
| 跟踪 | 低优先级 | 单作者工业界项目，长期维护风险高 |

## 6. 横向观察：端侧 TTS 一周的演变

| 日期 | 事件 | 参数量 |
|---|---|---|
| 12-13 | Hojo-TTS-Light V2 发布（Apache 2.0，CPU 实时） | 157M |
| 12-15 | Hojo 调研确认其商用可行性 | 157M |
| 12-17 | small_tts 发布（非商用，单核 16-69× 实时） | **4.6M** |

一周内端侧 TTS"可用下限"下探 34 倍。两者定位互补：**Hojo V2 是"能商用的最小方案"，small_tts 是"技术上可能的最小方案"**。若 VersTTS 未来自训端侧模型，small_tts 的训练配方（单卡、123h 数据、preset 可复现）是比 Hojo 更好的起点——许可问题在自训场景下消失（只是不用它的权重，借鉴其方法）。

## 7. 参考

- 论文：http://arxiv.org/abs/2612.24460
- 代码+权重：https://github.com/andrijaster/small_tts（Release v1.0）
- 试听样例：https://andrijaster.github.io/small_tts/samples/
- 上游框架：https://github.com/n4ze3m/tiny-voca（Apache-2.0）
- 对照调研：本目录 `hojo-tts-light-v2-survey.md`
- 关联：本目录 `simulst_multilingual_survey.md`（方言链路的声音/语言分离需求）
