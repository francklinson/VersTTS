# FireRedTTS3 适配方案

## 一、背景与定位

FireRedTTS3 是 FireRed 团队 2026.08 发布的统一语音生成与编辑系统，强于零样本克隆（24 语种 + 21 中文方言，Seed-TTS-eval 平均 WER 3.04 / SIM 78.8，多项 SOTA）与指令驱动编辑。源码已置于 `FireRedTTS3-main.zip`，模型已置于 `models/fireredtts/`。

**关键约束（已核实）：**
- 模型 config 标注 `transformers_version: 5.6.2`，且骨干为 `Qwen3ForCausalLM/Qwen3Model`。项目**全局 transformers 锁定 <5.0**（Qwen3TTS/VoxCPM 等依赖），但已有 `lib/transformers5 == 5.6.2` 供独立服务使用 → **FireRedTTS3 必须作为独立微服务**（同 OmniVoice 模式），不能做进程内引擎。
- 依赖 `flash_attn==2.8.3`（已装）、`wetext`（已装）、`einops/regex/torchaudio`（已装）。全部满足。
- 输出采样率 **24000 Hz**（RedAE.sample_rate）。
- `FireRedTTS3Base/Instruct.__init__` 硬编码 `self.device = torch.device('cuda')`（无索引）。多卡隔离靠**进程级 `CUDA_VISIBLE_DEVICES`**，无需改源码。
- Base 与 Instruct **权重不共享**：Base = RedAE(3.5G) + BaseCore(6.3G) + campp(29M) ≈ 9.8G；Instruct = RedAE(3.5G) + InstructCore(6.3G) ≈ 9.8G。同载 ≈16G。
- 目录约定：`FireRedTTS3Base(dir)` 期望 `dir/{redae, fireredtts3_base, text_tokenizer, campp}`；`FireRedTTS3Instruct(dir)` 期望 `dir/{redae, fireredtts3_instruct, text_tokenizer}`（无 campp）。`models/fireredtts/` 已具备全部子目录。

## 二、架构决策（用户已确认）

| 决策 | 选择 |
|---|---|
| 集成形态 | 独立微服务，端口 **8012**，纳入 `start_server.sh` 编排（与 OmniVoice 完全同构） |
| 功能范围 | 全部四类：Base 克隆 + Instruct 音色设计 + Instruct 语义编辑 + Instruct 声学编辑 |
| 模型加载 | **懒加载 + 按需切换**：默认不加载；请求到达按 `model` 字段加载对应模型，切换时卸载另一个（单卡 ~10G，适配共享 8 卡） |
| 编辑功能 UI | 新做 UI（现有项目无音频编辑入口） |

## 三、引擎键与模式命名

为与现有 `fireredtts`（=FireRedTTS2）键不冲突，新引擎统一用 **`fireredtts3`**：

- 任务队列 model 字段：`fireredtts3`
- 独立服务 service_id：`fireredtts3`
- 前端页面：`pages/fireredtts3.html`，导航卡 `data-model="fireredtts3"`

**mode（任务类型）映射到 core.py 方法：**

| mode | 模型 | 调用方法 | 输入 | 说明 |
|---|---|---|---|---|
| `clone` | Base | `FireRedTTS3.generate(prompt_text, prompt_audio, ...)` | speaker 参考音频 | 24 语种 + 21 方言零样本克隆 |
| `voice_design` | Instruct | `generate_voice_design(instruction, text, ...)` | 自然语言音色描述 | 无需参考音频，返回 CoT gen_text |
| `semantic_edit` | Instruct | `generate_semantic_edit(instruction, audio_in, ...)` | 待编辑音频 + 指令 | 改词/插入/删除 |
| `acoustic_edit` | Instruct | `generate_acoustic_edit(instruction, audio_in, ...)` | 待编辑音频 + 指令 | 语速/音高/音量（模板化指令） |

## 四、后端实现

### 4.1 独立服务 `fireredtts3_service.py`（项目根目录，仿 `omnivoice_service.py`）

**结构：**
- 顶部 `sys.path.insert(0, lib/transformers5)` + `sys.path.insert(0, algorithms/FireRedTTS3)`（解压源码到 `algorithms/FireRedTTS3/`，见 §七）
- 全局：`_models = {"base": None, "instruct": None}`、`_active_kind`、`_infer_lock`、`last_used_time`、`_gpu_id`、`_main_service_url`
- 生命周期：lifespan 注册到主服务 `/services/register`、启动空闲检查心跳循环、退出注销
- 复用 OmniVoice 的全部协作机制：`_register/_unregister/_heartbeat/_request_eviction_from_main_service`、`unload_model`、`_idle_check_loop`（IDLE_TIMEOUT 默认 900s）

**懒加载 + 按需切换核心逻辑 `load_model(kind)`：**
```
kind ∈ {"base","instruct"}
with _infer_lock:
    if _models[kind] is not None: touch; return
    # 切换：卸载另一个模型释放显存（同卡互斥）
    other = "instruct" if kind=="base" else "base"
    if _models[other] is not None:
        _models[other] = None; gc; torch.cuda.empty_cache()
    # OOM 重试：调 _request_eviction_from_main_service
    for attempt in range(3):
        try:
            if kind=="base":
                _models["base"] = FireRedTTS3(MODEL_DIR, use_wetext=True, use_llm_tn=False, use_fasttext=False)
            else:
                _models["instruct"] = FireRedTTS3Instruct(MODEL_DIR, use_wetext=True, use_llm_tn=False, use_fasttext=False)
            _active_kind = kind; touch; return
        except RuntimeError as OOM: 驱逐重试
```
- `use_fasttext=False`：`lid.176.ftz` 未下载，避免初始化报错（detect_language 会回退到正则启发式，足够）。
- `use_llm_tn=False`：无 DeepSeek API key，走 wetext（中英）+ 基础清洗。
- `use_wetext=True`：wetext 已装，中英 TN 可用。

**端点：**
- `GET /health` → `{status, base_loaded, instruct_loaded, active_kind, idle_timeout, gpu_id}`
- `POST /tts` → Form：`text, mode, speaker_ref_audio(路径), speaker_ref_text, voice_design_prompt, edit_instruction, edit_audio(路径), language, n_timesteps, inference_cfg, seed, stop_threshold, cross_fade_ms`
  - 按 mode 分派到对应方法；音频输入（克隆参考/编辑输入）走**文件路径**（主服务已落地到磁盘，与 OmniVoice 一致），服务端用 `torchaudio.load` 读取
  - `clone`：`tts.generate(language, prompt_text, prompt_audio, prompt_audio_sr, text, ...)`
  - `voice_design`：`instruct.generate_voice_design(instruction=voice_design_prompt, text, ...)`
  - `semantic_edit`/`acoustic_edit`：`instruct.generate_*(instruction=edit_instruction, audio_in, audio_in_sr, ...)`
  - 输出写 `/tmp/fireredtts3_{ts}.wav`（24000Hz），返回 `{success, audio_path, sample_rate, gen_text(设计/语义编辑的 CoT)}`
  - 加载+推理整体放 `loop.run_in_executor` + `_infer_lock`，避免阻塞 /health（同 OmniVoice 教训）
- `POST /model/load?kind=base|instruct`、`POST /model/unload`、`GET /model/status`

### 4.2 配置 `backend/config.py`
- 新增 `FIREREDTTS3_HOST/PORT`（默认 127.0.0.1 / 8012）
- `MODEL_PATHS` 加 `'fireredtts3': os.path.join(MODELS_DIR, 'fireredtts')`
- `ALGORITHM_PATHS` 加 `'fireredtts3': os.path.join(ALGORITHMS_DIR, 'FireRedTTS3')`

### 4.3 代理路由 `backend/routers/tts/fireredtts3.py`（仿 `omnivoice.py`）
- `POST /` 同步代理端点：健康检查 → 解析 mode → 落地参考/编辑音频 → `requests.post` 到 8012 `/tts` → 取回 audio_path → 用 `build_meaningful_filename` 写入 `OUTPUTS_DIR` → 清理临时 → 返回 `TTSResponse`
- 复用 `_check_subservice`、speaker 解析、`_fix_voice_design_format`（音色设计描述规范化）
- clone 模式读 speaker.audio_path + reference_text；编辑模式接收上传音频落 uploads/

### 4.4 任务处理器 `backend/task_handlers.py`
新增 `handle_fireredtts3_task(task)`（仿 `handle_omnivoice_task`）：
- `_check_subservice_health(FIREREDTTS3_HOST, FIREREDTTS3_PORT, "FireRedTTS3", "./start_server.sh start-fireredtts3")`
- 批量（batch_count>1）→ `_batch_generate_fireredtts3`（仅对 clone/voice_design 有意义；编辑类不支持批量）
- 单条 → `aiohttp.FormData` 收集 text/mode/speaker_ref_audio/speaker_ref_text/voice_design_prompt/edit_instruction/edit_audio/language/n_timesteps/inference_cfg/seed，POST 到 8012 `/tts`，取回 audio_path，`_generate_meaningful_filename` + `shutil.copy2` 进 outputs，`verify_and_cleanup`（编辑/设计类用 INSTRUCT_THRESHOLD 0.3，克隆用默认 0.5）
- 在 `register_all_handlers()` 注册 `task_queue.register_handler("fireredtts3", handle_fireredtts3_task)`

### 4.5 批量路由 `backend/routers/batch.py`
新增 `_batch_generate_fireredtts3(text, mode, count, speaker_id, voice_design_prompt, ...)`，循环调用 8012 `/tts`，收集 audio_files/urls（仿 `_batch_generate_omnivoice`）。编辑类调用时强制 count=1。

### 4.6 任务队列并发/超时 `backend/task_queue.py`
- `DEFAULT_MODEL_CONCURRENCY["fireredtts3"] = 2`（独立 HTTP 服务，可有限并行，同 omnivoice）
- `_TASK_TIMEOUT_PER_UNIT["fireredtts3"] = 30`（单条含懒加载首响应可能 10-20s + 推理；批量 30s/条）。首版保守用默认 30，实测后调。

### 4.7 路由挂载
- `backend/routers/tts/__init__.py`：`from .fireredtts3 import router as fireredtts3_router` + `include_router(fireredtts3_router, prefix="/fireredtts3")`
- `/tasks/list` 的 model 筛选注释补 `fireredtts3`

## 五、前端实现

静态多页架构（`frontend/pages/*.html` + `index.html` 导航卡）。

### 5.1 导航卡 `index.html`
在 fireredtts2 注释块后新增 FireRedTTS3 卡片：
- `href="pages/fireredtts3.html"`, `data-model="fireredtts3"`
- 卖点：24 语种 + 21 方言零样本克隆 / 自然语言音色设计 / 语义与声学编辑

### 5.2 页面 `frontend/pages/fireredtts3.html`
以 `omnivoice.html` 为骨架（mode-tabs + 共享 speaker 选择 + 任务队列提交 + `VersTTS.displayTaskResult`），四个 mode-tab：

1. **声音克隆（clone）**：speaker 选择器（复用 `VersTTS.loadSpeakers`）+ language 选择（自动/Chinese/English/Japanese/.../ZH_Sichuan 等 21 方言）+ 高级参数（n_timesteps 滑块 5-30 默认 10、inference_cfg 默认 2.0、seed、stop_threshold）
2. **音色设计（voice_design）**：自然语言音色描述输入框（占位："一个年轻女性的温柔嗓音，语速稍慢"）+ 同高级参数（inference_cfg 默认 1.2）+ 展示返回的 gen_text（CoT 音色规划）
3. **语义编辑（semantic_edit）**【新 UI】：上传待编辑音频 + 编辑指令输入（占位："Replace 'cats' with 'dogs'."）+ 编辑后文本回显
4. **声学编辑（acoustic_edit）**【新 UI】：上传待编辑音频 + 三类模板化快捷控件：
   - 语速：滑块 0.5-2.0 步长 0.1 → 生成 `"adjust the speed to {x}x"`
   - 音高：滑块 -6..+6（排除0）→ `"shift the pitch by {n} step(s)"`
   - 音量：滑块 0.3-2.0 步长 0.1 → `"adjust the volume to {x}"`
   - 也允许高级用户直接手填 instruction

**提交逻辑（统一任务队列，与 omnivoice.html 同构）：**
- `submitToTaskQueue()` → `fetch('/tasks/submit', {model:'fireredtts3', mode, text, speaker_id/voice_design_prompt/edit_instruction + 编辑音频先上传, ...extra params})`
- 编辑类需先上传音频：新增 `POST /uploads` 或复用现有上传端点拿到服务端路径放入 params（`edit_audio`）。若现无通用上传端点，在 fireredtts3 路由加一个 `POST /upload-audio` 返回服务端路径。
- 轮询 + `displayTaskResult` 展示音频播放器；voice_design/semantic_edit 额外展示 `gen_text`（任务结果需透传该字段）
- 移除/不实现 `generateTTS()` 死代码路径（遵循记忆：单条统一走队列）

## 六、start_server.sh 编排

仿 OmniVoice 段落新增：
- 配置块：`FIREREDTTS3_HOST/PORT(8012)/GPU(auto)/PID_FILE/LOG_FILE/SCRIPT`
- `resolve_gpu` 调用（最小空闲 ~12GB，因懒加载单模型 ~10G + 余量）
- `start)` 中加 `start_fireredtts3` 分支：预加载可选（`PRELOAD_FIREREDTTS3`，默认 false 因懒加载）→ nohup 启动 → 轮询 `/health` → 打印成功
- `status)`/`stop)` 对称处理
- 导出 `FIREREDTTS3_PORT` 等环境变量给主进程
- `check_transformers_versions`：FireRedTTS3 依赖 `lib/transformers5`，已与 OmniVoice 共用，无需新增检查
- GPU slot：独立服务不进 `ENGINE_GPU_SLOTS`（那是进程内引擎槽位），独立服务靠自身 `CUDA_VISIBLE_DEVICES` + 主服务服务注册表管理

## 七、源码落地

- 解压 `FireRedTTS3-main.zip` → `algorithms/FireRedTTS3/`（包名 `fireredtts3`，与 import 一致）
- 不改动其源码（device 靠 CUDA_VISIBLE_DEVICES 隔离）
- `models/fireredtts/` 已就位，作为 `pretrained_model_dir` 传给构造函数

## 八、实施顺序

1. 解压源码到 `algorithms/FireRedTTS3/`，冒烟验证 `from fireredtts3.core import FireRedTTS3` 可导入（PYTHONPATH=lib/transformers5）
2. 写 `fireredtts3_service.py`，本地启动验证 `/health` + 单条 clone 冒烟
3. `backend/config.py` 加配置
4. `backend/routers/tts/fireredtts3.py` 代理路由 + 挂载
5. `backend/task_handlers.py` 处理器 + 注册；`backend/routers/batch.py` 批量；`backend/task_queue.py` 并发/超时
6. `start_server.sh` 编排
7. 前端 `pages/fireredtts3.html` + `index.html` 导航卡
8. 端到端验证四类模式 + 批量 + 编辑音频上传

## 九、风险与备忘

- **显存**：懒加载切换需 `empty_cache`，首次切换有数秒延迟；OOM 驱逐链路依赖主服务 `/services/evict`（已验证完整）。
- **flash_attn**：RedAE 与骨干强制 `flash_attention_2`，CPU 不可用（autocast 装饰器 `device_type='cuda'`）——服务必须跑在 GPU。
- **seed 全局污染**：`fix_seed` 改全局 CUDA RNG，但独立服务 `_infer_lock` 串行，无并发竞争。
- **编辑音频上传**：现有项目无通用上传端点，需在 fireredtts3 路由补 `POST /upload-audio`（落地 uploads/，返回路径）。
- **gen_text 透传**：voice_design/semantic_edit 返回的 CoT 文本需经任务结果字段回传前端展示，确认 task result schema 可携带额外字段（现有结果 dict 可自由扩展）。
- **方言指令阈值**：编辑/设计类发音风格化，ASR 校验用 `AUDIO_VERIFY_INSTRUCT_THRESHOLD=0.3`，避免误杀。
