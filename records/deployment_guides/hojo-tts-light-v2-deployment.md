# Hojo-TTS-Light V2 部署指南

> **⚠ 已下架（2026-12-21）**：实测效果一般般，用户决定下架。权重 models/Hojo-TTS-Light-V2（3.7G）、venv envs/hojo-tts（1.7G）、上游快照 algorithms/Hojo-TTS-Light-V2、微服务 services/hojo_service.py、后端路由 backend/routers/tts/hojo.py 已全部删除；catalog 标 retired；前端 hidden。**本文转为回滚指南**：恢复时需从 HF 重取权重（`download_model_from_hf.sh`）、重建 venv（CPU torch 2.7.1）、恢复 2026-12-21 下架提交之前的 services/hojo_service.py + backend/routers/tts/hojo.py + 各接入点（task_handlers/task_queue/batch/tts __init__），并去掉前端 hidden。
>
> 部署完成：2026-12-16（当日完成集成→验收→两轮优化→形态简化）。调研报告见 `docs/hojo-tts-light-v2-survey.md`。

## 概述

Hojo-TTS-Light V2（OPPO + 复旦，Apache 2.0 可商用）：157M 剪枝 Qwen3 LM（86.5M）
+ Flow Matching DiT 头（70.5M），连续 VAE 帧级自回归 + 1 步蒸馏 CFG 融合，24kHz。

**平台定位**：唯一不占 GPU 的 TTS，填补"无 GPU 部署位"空白，与其他 GPU 引擎
互补而非竞争。**只保留声音克隆一种能力**（用户决策，2026-12-16）：speaker
可选，不选则用平台默认音色男声1（spk_1778225851495）。
克隆 SIM 0.725 低于 GPU 主力引擎（可懂度优先、音色次之）；
仅普通话 + 英语，无方言/情感/指令控制。
**保持 CPU**（用户决策，2026-12-16）：GPU 路径可提速 10-15 倍（论文 4090
RTF 0.032），但会丢掉"不占卡"的核心价值且与现有 GPU 克隆引擎定位重叠。

## 部署形态（与其他微服务的差异）

- **常驻进程，无 supervisor**：CPU 服务无选卡/卸载语义；服务注册表 `gpu_id=None`
  表示不占卡，不会被 OOM 驱逐链路选中。内存常驻 ~3GB。
- **推理链路用官方 ONNX 路径**（`onnx/cpu/engine.py` 的 `StreamingEngine` +
  ONNX Runtime 加速 Qwen prefill/decode、DiT、VAE 解码）。
  ⚠️ `model/api.py` 的 PyTorch eager 路径实测会**提前误停（1 秒级截断）+ RTF>18**，
  那是 raw 训练代码路径，不可用于服务。
- **独立 venv** `envs/hojo-tts/`（Python 3.11 + CPU 版 torch 2.7.1 + onnxruntime 1.23.2），
  额外依赖：peft/lightning/cattrs/wandb/librosa（上游 import 链硬依赖，推理本身用不到）。
- 并发请求经服务内 `_infer_lock` 串行（StreamingEngine 单流限制），RTF<1 串行够用。
- **说话人注册缓存**：model 级 LRU（8 个参考音频），同参考音频命中免
  VAE+ECAPA 编码（~3.5s/条）。上游两个编码函数返回类型不同：
  `_encode_wav_batch` 返回 list、`_encode_speaker_embeddings` 返回裸 Tensor，
  缓存包装时返回类型不能改（踩过：返回 tuple 导致命中即崩）。

## 文件清单

| 文件 | 作用 |
|---|---|
| `algorithms/Hojo-TTS-Light-V2/` | 上游代码（github 克隆，已去 .git） |
| `models/Hojo-TTS-Light-V2/` | HF 权重（hf-mirror 下载，含 cuda/ + onnx/ + tokenizer/；weights/ 合并布局为本部署生成） |
| `scripts/hojo_merge_weights.py` | HF 分包权重 → runtime 布局合并工具（ONNX 路径不需要，PyTorch 路径用） |
| `services/hojo_service.py` | 微服务本体（8328，纯 CPU 常驻）：ONNX 引擎 + 注册缓存 + 长文本分段 |
| `backend/routers/tts/hojo.py` | 主服务路由 `/tts/hojo/`（单模式克隆，speaker 可选） |
| `backend/task_handlers.py` | `handle_hojo_task`（单条+批量，任务队列；tts_plain 旧值归并） |
| `backend/routers/batch.py` | `_batch_generate_hojo` / `_generate_single_hojo`（seed 递增抽卡） |
| `frontend-vue/src/engines/index.ts` | 引擎配置（key: `hojo`，单模式克隆，通用 EngineView 配置驱动） |
| `start_server.sh` | `start-hojo` / `stop-hojo` / `restart-hojo` / `status-hojo` |

## 关键坑（排查记录）

1. **HF 包布局 ≠ runtime 布局**：HF 下载是 `cuda/llm+dit+locenc+audio_vae+speaker_encoder`
   分包；`model/runtime.py` 期望 `weights/tts/model.safetensors` 单文件（PyTorch 路径用，
   本部署未依赖）；ONNX 路径直接读 `cuda/` 分包，无需合并。
   合并工具在 `scripts/hojo_merge_weights.py`（剔除 raw 路径独有的 vae_to_lm/vae_input_norm 键）。
2. **utils 包遮蔽**（平台同款坑）：`algorithms/GPT-SoVITS/GPT_SoVITS/utils.py` 会抢先注册
   `utils` 模块，遮蔽 Hojo 的 `utils` 包 → `import utils.infer_qwtts_rvq` 报
   "'utils' is not a package"。修法：backend 导入后把 Hojo 仓库根重新插回 sys.path 最前。
3. **requirements.txt 不完整**：peft/cattrs/wandb/librosa 在 import 链上但不在官方清单里。
4. **ONNX KV 1024 帧上限**：单段文本 >60 字报 "Needed Qwen KV length ... exceeds max
   published capacity 1024"（上游只发 256/512/1024 三档容量图）。服务端已做 `_split_text()`
   自动分段（50 字/段，按句末标点→逗号→硬切三级切分，贪心合并），长文本透明拼接，音色一致。
5. **JWT 门禁**：服务导入 `backend.config` 需要 `VERSTTS_JST_SECRET_KEY`，
   `start_server.sh` 已走 `_ensure_jwt_secret` 注入。
6. **模式值约定**：前端引擎配置用平台通用的 `tts_plain`，上游 API 只认 `tts`。
   初版漏映射导致页面提交报"不支持的模式"。现三种旧值（tts_plain/tts/voice_clone）
   全部归并到克隆路径，不存在无效模式。

## 性能实测（128 核 EPYC，16 线程 ORT）

| 指标 | 值 |
|---|---|
| 引擎冷启动（首请求含加载） | ~31s |
| 热请求（注册缓存命中） | **~1.7s/条**（RTF 0.56） |
| 热请求（缓存未命中） | ~6.4s/条（含 3.5s 说话人注册） |
| 官方 CLI 基准（--perf_log） | RTF 0.48，首包 158ms |
| 批量 10 条（同说话人，优化后） | **~17s**（优化前 ~180s：每条重复注册 + 同 seed 重复输出） |
| 长文本（143 字） | 4 段拼接 31s 音频，端到端 RTF 0.89，不随长度劣化 |
| 内存常驻 | ~3.0 GB |
| 显存 | 0（纯 CPU） |

## 运维

```bash
./start_server.sh start-hojo     # 启动（秒级就绪，懒加载）
./start_server.sh status-hojo    # 状态
./start_server.sh stop-hojo      # 停止
tail -f logs/services/hojo.log   # 服务日志
```

前端入口：`/app/engine/hojo`（首页 tts 分组 🪶 Hojo V2）。
主链路：单条/批量统一走 `/tasks/submit`（model=hojo，mode=voice_clone），handler 转发 8328。
speaker_id 可选，不传走默认音色男声1。

## 若未来启用 GPU（当前决策：不做）

官方 HF 包自带 `cuda/` 权重与 CUDA graph 推理路径（`infer.py`），预期 RTF 0.032
（4090）。启用需：CUDA 版 torch 重装 venv、走 `model/engine.py` 路径重新验证收尾行为、
显存注册进平台驱逐链路（157M 模型占卡 ~1GB，比所有现有引擎都轻）。
代价是丢掉"不占卡"定位，与 GPU 克隆引擎重叠。

## 回滚

```bash
./start_server.sh stop-hojo
# 删除即可：services/hojo_service.py、backend/routers/tts/hojo.py、
#   frontend-vue 引擎配置 key:hojo、start_server.sh hojo 四连、backend/task_handlers.py 的 hojo 段
# 权重/代码可保留或删（~2.3GB + 源码树）
```

提交记录：`f612cc2`（集成）→ `fb3de0a`（注册缓存+批量 seed）→ `4ebb7be`（砍纯文本模式）。
