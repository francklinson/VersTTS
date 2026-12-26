# Breeze TTS 2 接入计划（微服务 + Vue 前端）

## 架构总览

Breeze TTS 2（已在本地验证跑通，权重 `models/Breeze-TTS/Breeze-TTS-2/`，代码 `models/Breeze-TTS/breeze-tts/`，依赖 `lib/breeze_deps`）按现有微服务模式接入：

```
Vue EngineView(/engine/breeze) → /tasks/submit(model=breeze)
  → task_queue → handle_breeze_task
    → http://127.0.0.1:8317/generate（breeze_service.py，懒加载 ~7.4GB）
      → 四模板：tts_plain / voice_design / voice_clone / voice_direction
```

## 改动清单

### 1. 新建 `breeze_service.py`（微服务，端口 8317）

仿 `dasheng_service.py` + `qwen3tts_service.py` 结构：

- **sys.path 顺序**（关键，防遮蔽）：先 `models/Breeze-TTS/breeze-tts`（其内部包名是 `models`/`breeze_infer`），再 `lib/breeze_deps`（qwen-tts）。breeze-tts 仓库根必须插在 PROJECT_ROOT 之前，否则 `from models.breeze import ...` 会撞上项目权重目录 `models/`
- **懒加载 + 动态选卡**：`ensure_gpu_for_load("breeze", 9000)`（eager 实测峰值 7.4GB，留余量）；OOM 时 `_request_eviction_from_main_service` 后换卡重试 3 次（照抄 qwen3tts 模式）
- **生命周期**：启动即注册 `/services/register`，心跳上报 model_loaded/vram/gpu_id（60s），空闲 15min 自动卸载，`_infer_lock` 串行锁防并发 OOM
- **端点**：
  - `GET /health`：status/model_loaded/gpu_id/idle_timeout
  - `POST /model/load` `POST /model/unload` `GET /model/status`（设备管理页契约）
  - `POST /generate`（Form）：`text`、`mode`（tts_plain|voice_design|voice_clone|voice_direction）、`instruction`、`ref_audio_path`、`ref_text`、`cfg_scale`（默认 1.0，design/direction 建议 4）、`seed`
    - 按模板组装 request dict → `prepare_inputs(...)`（guidance_scale=cfg_scale, guidance_scale_ref/ins=None）→ `FastBreezeStreamingRuntime.iter_audio_chunks` → 写 24kHz WAV 到 `/tmp/breeze_*.wav` → 返回 `{success, audio_path, duration, sample_rate: 24000}`
    - 校验：voice_clone/voice_direction 必须同时有 ref_audio_path+ref_text；voice_design/voice_direction 必须有 instruction

### 2. `backend/config.py`

加 `BREEZE_HOST`（127.0.0.1）/ `BREEZE_PORT`（8317），紧跟 DASHENG 配置之后。

### 3. `backend/task_handlers.py`

`handle_breeze_task` + 注册（仿 qwen3tts handler，约 90 行）：

- `_check_subservice_health(BREEZE_HOST, BREEZE_PORT, "Breeze TTS", "./start_server.sh start-breeze")`
- 模式映射：
  - `voice_clone`：speaker_id 必填 → `get_speaker_id` 解析出 ref_path/ref_text；无 instruction
  - `voice_direction`：speaker_id + `params['control_prompt']` 作 instruction
  - `voice_design`：`params['voice_design_prompt']` 作 instruction，建议前端默认 cfg=4
  - `tts_plain`：纯文本
- 透传 `cfg_scale`/`seed`（/tasks/submit 的额外字段透传机制已就位）
- 产物：`_generate_meaningful_filename("breeze", task.mode, ...)` → copy 到 OUTPUTS_DIR → `verify_and_cleanup(dest_path, task.text, model_tag="Breeze")` → 返回 audio_file/audio_url/duration
- 不做批量分支（batchModes 不声明，前端不显示批量入口）

### 4. `start_server.sh`

照 dasheng 全套复制替换（5 处）：

- 环境变量区（~185 行）：`BREEZE_GPU=auto`、`BREEZE_HOST/PORT/PID_FILE/LOG_FILE/STDOUT_FILE/SCRIPT`
- `start-all` 自动启动块（~2298 行后）：is_breeze_running 检查 + nohup 启动 + curl 等 health
- `is_breeze_running` / `do_start_breeze` / `do_stop_breeze` / `do_status_breeze` 函数（~7056 行区）：模型文件检查（config.json + 两个 safetensors 分片 + audio_tokenizer/）、`resolve_gpu BREEZE_GPU "Breeze" 9000`、`_ensure_jwt_secret`、导出 MAIN_HOST/MAIN_PORT、`build_gpu_candidates BREEZE_GPU`
- dispatch case：`start-breeze|stop-breeze|restart-breeze|status-breeze`
- help 文本两处

### 5. `frontend-vue/src/engines/index.ts`（Vue 前端，纯配置）

新增引擎配置（紧跟 dotstts 风格）：

- `key: 'breeze'`、name `Breeze TTS 2`、emoji `🌬️`、渐变蓝青色、category 默认 tts
- 四模式：
  - `tts_plain`「纯文本合成」：textField + tagChips（`[笑] [咳嗽] [清嗓子] [叹气]` 中文方括号事件标签，target=text）
  - `voice_design`「音色设计」：textField + tagChips + attrChips(VOICE_ATTR_CHIPS 复用) → `voice_design_prompt` textarea
  - `voice_clone`「声音克隆」：textField(required) + speakerField(required) + tagChips
  - `voice_direction`「克隆+指令控制」：textField + speakerField(required) + attrChips → `control_prompt` textarea
  - `cfg_scale` 字段：design/direction 模式给 number 默认 4，clone/plain 不暴露（后端默认 1）
  - `seed` 字段：text「留空随机」
- profile：idea（1B llama backbone + 16 codebook 音频头 + mimi codec，AA 榜开源第一）、source（BreezeBlue，权重非商用）、features（四模式/内联声音事件/低延迟流式）、issues（TCF 天梯榜实测 0.600 中游、种子方差大、短句音色易漂移）
- usage steps + tips（事件标签中英格式区分）
- 无 batchModes
- 路由无需改（`/engine/:key` 通用路由自动覆盖）

### 6. `scripts/tts_leaderboard.py`（可选加分）

ENGINES 注册表加 `breeze` 条目：random 赛道用 voice_design + VOICE_DESC，clone 赛道用 voice_clone —— 之后重跑天梯榜直接走队列。

## 验证步骤

1. `./start_server.sh start-breeze` → `/health` OK、注册到主服务
2. curl 直调 `/generate` 四种模式各一条（含 voice_direction 带 instruction）
3. 主服务 `/tasks/submit`（带 JWT）提交 model=breeze 四模式，轮询到 completed、产出音频、ASR 校验通过
4. `cd frontend-vue && npm run build`（--cache /tmp），确认 dist 产物含 breeze 配置；本地 dev 或部署后打开 /app/engine/breeze 页面四模式切换正常
5. 设备管理页确认 breeze 服务出现在注册表、心跳/显存上报正常

## 已知坑（实现时注意）

- breeze-tts 仓库根的 `models` 包与项目 `models/` 权重目录同名，sys.path 顺序必须把仓库根放最前
- `prepare_inputs` 必须显式传 `guidance_scale_ref=None, guidance_scale_ins=None`
- sox 二进制缺失仅警告不影响 wav；`Residual tail decode` 日志属正常
- torch 2.8.0（.venv）低于官方要求的 2.9.1，eager 推理已验证无问题；不装 --fast-all（CUDA Graph 需 14.4GB）
