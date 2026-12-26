# GPT-SoVITS V5 集成计划

## 背景

- 本地 `algorithms/GPT-SoVITS` 是上游 RVC-Boss/GPT-SoVITS commit `445d18cc`（2026-04-18）的**原样检出**（无本地私改，仅 CRLF 差异）。
- 上游已于 2026-10-05/06 合入 V5（commit `3b95794` 等），含 v5dev/v5turbo 两个子版本、新 vocoder、CUDA Graph/Flash Attention 加速。
- 服务层 `gptsovits_service.py` 通过 `TTS_infer_pack.TTS` 直驱，version 参数全链路透传（前端 → /tasks → handler → 子服务），扩展点集中在子服务 `VERSION_MODEL_MAP`。

## 改动一：同步上游代码（algorithms/GPT-SoVITS）

以下文件从上游 main 原样覆盖/新增（本地与基线一致，覆盖安全）：

| 文件 | 操作 | 说明 |
|---|---|---|
| `GPT_SoVITS/module/models_v5.py` | 新增 | V5 CFM 滚动分块推理 |
| `GPT_SoVITS/module/models.py` | 覆盖 | CFM static cache + V5 cfm 分支 |
| `GPT_SoVITS/f5_tts/model/backbones/dit.py` | 覆盖 | use_step_embedding/prepare_static_cache |
| `GPT_SoVITS/process_ckpt.py` | 覆盖 | v5dev/v5turbo 权重头字节 b"07"/b"08" + 预训练 hash 表 |
| `GPT_SoVITS/TTS_infer_pack/TTS.py` | 覆盖 | V5 合成分支 + 加速框架接入 |
| `tools/acceleration.py` | 新增 | 加速后端选择（失败自动回退普通推理） |
| `tools/portable_runtime.py` | 新增 | Windows runtime 适配 + flash-attn 准备（Linux 基本空转） |
| `GPT_SoVITS/Accel/` 目录 | 新增 | CUDA Graph/Flash Attention 推理引擎（不含 vendor cuda bin dll） |

**必要的本地补丁（1 处）**：`tools/portable_runtime.py` 的 `FFMPEG_EXE = RUNTIME_DIR/"ffmpeg.exe"` 在 Linux 不存在，改为存在性判断、缺失时回退 `"ffmpeg"`（PATH 中的 ffmpeg）。上游 TTS.py 变速处理会把它传给 `cmd=`。

**不动**：`f5_tts/model/modules.py`、`BigVGAN/bigvgan.py`、`feature_extractor/cnhubert.py`（上游仅删死代码/加 Windows 适配，本地基线版本兼容）；训练脚本（本次只做推理）。

**依赖**：主 TTS.py 新增 `resampy` 硬依赖（参考音频 GPU 重采样路径，所有版本共用）。`.venv` 已有 numba 0.65.1/scipy，仅需 `pip install resampy`（Aliyun 镜像可下，已验证）。flash_attn 2.8.3 已装。

## 改动二：模型权重下载（~1.6GB，hf-mirror）

下载到 `models/GPT-SoVITS/gsv-v5-pretrained/`：
- `s2Gv5dev.pth`（766MB）
- `s2Gv5turbo.pth`（766MB）
- `vocoder.pth`（58MB）

## 改动三：子服务 gptsovits_service.py

1. `VERSION_MODEL_MAP` 新增：
   - `v5dev`: t2s=`s1v3.ckpt`（复用），vits=`gsv-v5-pretrained/s2Gv5dev.pth`
   - `v5turbo`: 同上，vits=`s2Gv5turbo.pth`
2. `load_model()`：仿 v4 vocoder 模式，加载 v5 时把 `models/GPT-SoVITS/gsv-v5-pretrained/` 拷贝到运行时 `pretrained_models/gsv-v5-pretrained/`（上游按该相对路径加载 vocoder.pth）。
3. `/tts` 新增可选参数 `sample_steps`/`cfg_rate`（`Optional`，透传进 req；不传时上游按版本自动取默认：v5turbo=4步/cfg0，v5dev=32步/cfg1.30）。
4. SV 模型分支保持不变（V5 推理不需要 SV）。

## 改动四：前端 frontend/pages/gptsovits.html

1. 版本下拉新增「V5 Dev（推荐·高相似度）」「V5 Turbo（极速）」，默认值保持 v2 不变。
2. `VERSION_INFO` 补两条说明（48kHz、新 vocoder、v5turbo 4步极速 / v5dev 32步高保真）。

## 不需要改动的环节

- `backend/task_handlers.py`：version 已从 params 透传（单条 + 批量）。
- `backend/routers/batch.py`：`_batch_generate_gptsovits` 已带 version 参数。
- 心跳/驱逐/OOM 重试机制：按版本切换卸载重载逻辑天然兼容。

## 验收

1. 模块导入冒烟：venv 中 import TTS 无报错。
2. 启动子服务，`/versions` 显示 v5dev/v5turbo `available: true`。
3. 用现有说话人各生成一条 v5dev、v5turbo 音频：48kHz、能播放、日志确认加速后端是否启用（cuda graph/flash attn 或回退）。
4. 回归：v2 生成一条确认老版本不受影响。
5. 内容校验 verify_and_cleanup 正常通过（走既有任务队列链路）。

## 收尾

- 提交到当前分支 `fix/review-20260824`，按仓库惯例同步 `codes_to_commit/<时间戳>/`。
- 更新记忆文件（V5 集成要点）。
