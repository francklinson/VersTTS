# Babelfish 同声传译模型调研

> 调研时间：2026-12-16。来源：每日音频前沿调研延伸（用户要求详细了解）。
> 结论先行：**当前开源中英同传质量天花板**（11 个基准 10 个第一），工程完成度罕见地高，但仅支持普通话↔英语、训练代码不开源；端侧部署已有 NPU 移植路径但仅适合短句场景。

---

## 1. 基本信息

| 项 | 内容 |
|---|---|
| 论文 | Babelfish: Balancing Quality and Latency in SimulST — arXiv:2611.37088（2026-11-27） |
| 出品方 | 时空壶 Timekettle（翻译耳机厂商，有真实产品业务和数据积累） |
| 底座 | Qwen3-Omni-30B-A3B-Instruct（MoE，**每 token 仅激活 3B**） |
| 语向 | 英→中、中→英双向，语音进文本出 |
| 许可 | **Apache 2.0**（权重+推理代码） |
| 训练代码 | **未开源**（P2P 数据构造和联合训练流程仅有论文描述） |
| 资源 | 权重（FP16/FP8/GGUF）、推理部署代码、Web 页、WebSocket/SSE API、CLI、离线批处理、HF 在线 Demo |

## 2. 核心方法：从离线模型蒸馏流式监督

同传的本质难题：源语音未说完就要译，且已输出文本不可撤回。Babelfish 的解法**不需要流式标注数据、不需要外置对齐工具**：

1. 用底座 Qwen3-Omni（离线模型）对**逐渐加长的音频前缀**给教师译文打分
2. 分数变化的时刻 = 目标内容"已被观察到的语音所支撑"的时刻
3. 以此构造**前缀到前缀（P2P）训练数据**——译文和发射时机都是伪标签，联合训练进模型

推理架构极简：**320ms 音频 chunk 流入，模型每 chunk 后决定"吐 token"或"继续等"**。没有 VAD、没有外置读写策略模块。有界音频窗+文本上下文支持无限长流。

**方法论价值（超出同传本身）**：把"离线能力流式化"的监督信号从离线模型自身蒸馏出来，适用于任何流式化改造任务（如离线音频诊断 → 流式听诊）。

## 3. 实测战绩

对比对象：开源 Hy-SimulMT-30B + 四个商业服务（Qwen3.8-LiveTranslate、Seed LiveInterpret 2.0、GPT-Realtime、Gemini 3.5 Live）。

| 指标 | 英→中 | 中→英 |
|---|---|---|
| COMET 平均 | **85.5**（次优 Qwen 84.3） | **80.9** |
| 11 测试集最高 COMET | 10/11 | 10/11 |
| LAAL 平均时延 | **1.74 s** | **2.08 s** |

读表注意事项（模型卡自述，坦率度高）：

- **时延口径不对等**：Babelfish 的 1.74s 是离线模拟音频时间轴、不含计算时间；商业服务是真实墙钟含网络往返，仅供参考
- **BLEU 非第一**（Seed LiveInterpret 更高）：COMET 第一 + BLEU 落后 → 译文偏"意译流畅"而非逐字对齐
- Demo 端到端首字延迟 1.52s（英→中）；首音频 4.51s 中约 3s 是外挂 TTS 等整句所致，非模型本身的锅

## 4. 部署矩阵

| 版本 | 显存/存储 | 质量 | 适用 |
|---|---|---|---|
| FP16 | 58 GiB | 基准（beam=2） | 80GB×1 或 48GB×2 |
| **FP8** | 30 GiB | 平均 COMET 低 0.09（可忽略） | **48GB 单卡**（H100/H20/L40S） |
| GGUF Q8_0 | 30.3 GiB | 音频补丁后与 vLLM 持平 | llama.cpp |
| GGUF Q4_K_M | **17.3 GiB** | 未详报 | llama.cpp |

- 一条命令部署：`bash scripts/deploy.sh --install --model timekettle/Babelfish-SimulST/Babelfish-30B-A3B`
- **llama.cpp 音频补丁坑**（通用教训）：llama.cpp 会把音频末尾不足 1 秒部分补零编码，模型"以为听到了更多"而过早输出——不补丁 COMET 低 1.4、输出早 0.65s。**流式音频 padding 影响时序决策的坑对任何流式音频模型都存在**（VersTTS 的流式合成链路同样适用）
- llama.cpp 版步进跟不上 320ms 节奏（A800 上 24s 窗口一步 0.5s），长流会落后 → **GGUF 版只适合离线/短句**
- 4090 24GB 只能跑 Q4 llama.cpp 离线模式

## 5. 端侧部署路径（AXERA 移植版分析）

社区已有 AXERA-TECH/Babelfish-30B-A3B-AX8860-llama.cpp（爱芯元戎边缘 NPU 芯片）：

1. **NVFP4 量化**（4-bit 浮点）：30B 权重压到 ~17GB 内
2. **MoE 稀疏激活是核心前提**：算力需求是"3B 模型"级，NPU 吃得下；存储吃全部 30B
3. 专用 AI-NPU 芯片（带宽/存储为大模型量化设计）

**局限**：受 llama.cpp 路径步进限制，端侧版仅适合短句/离线——真·实时同传目前仍需云端。

## 6. 局限汇总

1. 仅普通话+英语，无方言、无其他语种；无口音鲁棒性评测
2. 训练代码不开源，方法无法直接复现到自己的语向
3. 最低实用门槛：48GB 单卡（FP8 云端）或 17GB（Q4 离线）
4. 评测集以朗读/会议演讲为主，实地嘈杂对讲场景无数据

## 7. 对我们的行动建议

- **不部署**（当前无跨语言对讲需求），但两件事值得记录：
  1. P2P 蒸馏方法论收入技术雷达（离线→流式改造的通用路径）
  2. llama.cpp 音频 padding 坑记入流式处理注意事项
- 若未来产品有跨语言需求，Babelfish 是中英方向的开源首选起点

## 8. 参考

- 论文：http://arxiv.org/abs/2611.37088
- 仓库：https://github.com/timekettle/Babelfish-SimulST
- 权重：https://huggingface.co/timekettle/Babelfish-SimulST（hf-mirror 可下）
- AXERA 端侧版：https://huggingface.co/AXERA-TECH/Babelfish-30B-A3B-AX8860-llama.cpp
