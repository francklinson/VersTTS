# 单条生成改为任务队列（chattts / f5tts / openvoice / indextts）

## 目标
"各个 tts 的用法应该保持一致" —— 单条生成统一走 `/tasks/submit` 提交 + 轮询 `/tasks/{id}/status`，
不再同步阻塞在 `/tts/{model}` 直连路由（首次加载模型 30-60s 无反馈，体验差）。
与已改造的 8 个页面（voxcpm/dotstts/gptsovits/cosyvoice/omnivoice/qwen3tts/pilottts/fishspeech）对齐。

## 范围界定
- **单条生成**：4 个页面全部改为队列+轮询。
- **批量生成**：indextts 已有批量（走 `/tts/batch/generate`，保持不动）；chattts/f5tts/openvoice
  **无批量 UI，本次不加**（用户诉求是单条首次体验，加批量属范围外）。
- 直连路由 `/tts/chattts`、`/tts/f5tts`、`/tts/openvoice`、`/tts/indextts` **保留不删**
  （API 兼容、可能有外部调用），只是前端单条不再调用。
- 不动鉴权：仍是纯 client IP（`get_user_id`）。内网固定 IP，提交与轮询同 IP 不会 403。

---

## 改动一：后端新增 3 个任务处理器（`backend/task_handlers.py`）

indextts 已有 `handle_indextts_task`（支持单条+批量），**无需改动**。
chattts/f5tts/openvoice 无处理器，需新增。三者均为"直接引擎调用"型，参照 `handle_indextts_task`
单条分支（`_sync_generate` + `run_in_executor`）。**只做单条**（这些页面无批量 UI，batch_count 不会 >1）。

新增处理器逻辑（严格对照各自路由 `backend/routers/tts/*.py`，保持行为一致）：

### `handle_chattts_task`（对照 `routers/tts/chattts.py`）
- 读 `params`：`temperature`(默认0.3)、`top_P`(默认0.7)、`top_K`(默认20)。注意大小写 P/K。
- `chat = get_chattts_model()`；`spk_emb = chat.sample_random_speaker()`（随机音色，无 speaker_id）。
- `preprocess_text_for_chattts(task.text)` 预处理；`safe_temperature = max(temperature, 0.1)`。
- `params_infer = chat.InferCodeParams(spk_emb=spk_emb, temperature=safe_temperature, top_P=float(top_P), top_K=int(top_K))`。
- `wavs = chat.infer([text], stream=False, params_infer_code=params_infer)`。
- `audio_data = wavs[0]`；Tensor→cpu().numpy()；squeeze。
- `audio_path = save_temp_audio(audio_data, 24000, prefix="chattts", text=original_text)`（save_temp_audio 内含归一化+verify_and_cleanup，无需再调）。
- cleanup_memory（CUDA 可用时）。
- 返回 `{'audio_file': audio_path, 'audio_url': f"/audio/{os.path.basename(audio_path)}"}`。

### `handle_f5tts_task`（对照 `routers/tts/f5tts.py`）
- 读 `params`：`speaker_id`、`nfe_step`(默认32)、`cfg_strength`(默认2.0)、`speed`(默认1.0)。
- 参考音频：若 `speaker_id` → `get_speaker_by_id` → `ref_path=audio_path`、`ref_text=reference_text`；
  否则按路由默认逻辑（中英文判断）——项目仅中文，但为不漂移仍复刻路由 `has_chinese` 分支，
  用 `DEFAULT_F5TTS_REF_ZH`/`DEFAULT_F5TTS_REF_EN`+`DEFAULT_F5TTS_TEXT_ZH`/`DEFAULT_F5TTS_TEXT_EN`。
- `f5tts = get_f5tts_model()`；`wav, sr, _ = f5tts.infer(ref_file=ref_path, ref_text=ref_text, gen_text=task.text, nfe_step=nfe_step, cfg_strength=cfg_strength, speed=speed)`。
- `audio_path = save_temp_audio(wav, sr, prefix="f5tts", text=task.text)`。
- cleanup_memory。
- 返回 `{'audio_file': audio_path, 'audio_url': f"/audio/{os.path.basename(audio_path)}"}`。

### `handle_openvoice_task`（对照 `routers/tts/openvoice.py`）
- 读 `params`：`speaker_id`、`style`(默认"default")、`speed`(默认1.0)、`tau`(默认0.3)、`speaker`(默认"default")。
- `model_info = get_openvoice_models(use_v2=True)` → tts_model/converter/source_se/device。
- 若 `speaker_id` → `get_speaker_by_id` → `ref_path`；`target_se = converter.extract_se([ref_path])`。
  否则 `target_se = source_se.get("zh", source_se.get("en"))`（默认音色）。
- `src_path = OUTPUTS_DIR/openvoice_tmp_{ts}.wav`；`tts_model.tts(task.text, src_path, speaker=speaker, language='Chinese', speed=speed)`。
- `save_path = OUTPUTS_DIR/openvoice_{ts}.wav`；`converter.convert(audio_src_path=src_path, src_se=source_se.get("zh",source_se.get("en")), tgt_se=target_se, output_path=save_path, message="@MyShell", tau=tau)`。
- 删 `src_path`（临时）。
- `audio_data, sr = sf.read(save_path)`；`audio_path = save_temp_audio(audio_data, sr, prefix="openvoice", text=task.text)`。
- cleanup_memory。
- 返回 `{'audio_file': audio_path, 'audio_url': f"/audio/{os.path.basename(audio_path)}"}`。

### 注册（`register_all_handlers`，~line 1324）
追加 3 行：
```python
task_queue.register_handler("chattts", handle_chattts_task)
task_queue.register_handler("f5tts", handle_f5tts_task)
task_queue.register_handler("openvoice", handle_openvoice_task)
```

**字段名映射要点**：前端原用 `clone_speaker_id`，队列端点 `/tasks/submit` 用 `speaker_id`。
改前端时统一改成 `speaker_id`（进入 `params['speaker_id']`，处理器读 `params.get('speaker_id')`）。

---

## 改动二：前端 4 个页面改为队列+轮询

每个页面统一做 4 处改造（参照 `dotstts.html` 的较简轮询实现）：

### (1) HTML 结果区：补 `resultStatus` 状态条 + 音频/下载默认隐藏
4 个页面现有结果区缺 `resultStatus`，且 audioPlayer/downloadLink 常显。
改为（与 dotstts 一致）：
```html
<div id="resultSection" class="result-section" style="display: none;">
    <h3>🎵 生成结果</h3>
    <div id="resultStatus" style="margin-bottom: 10px; padding: 10px; border-radius: 6px; font-size: 0.9rem;"></div>
    <audio id="audioPlayer" class="audio-player" controls style="display:none; width:100%;"></audio>
    <a id="downloadLink" class="btn-download" href="#" download style="display: none; margin-top: 10px;">...下载音频...</a>
</div>
```
indextts 已有 `batchResultSection`，保留不动。

### (2) 生成按钮：`onclick="generateTTS()"` → `onclick="addToQueue()"`
（indextts 的 `batchGenerateBtn` 保持原 `batchGenerateTTS()` 不变。）

### (3) 脚本：新增变量 + `addToQueue()` + `buildRequestFormData()` + 轮询三函数 + 生命周期绑定
- 顶部加：`let pollingInterval = null; let pollingTaskId = null;`
- `addToQueue()`：校验 → 隐藏旧结果 → 显示"⏳ 任务已提交到队列…"→ `fetch('/tasks/submit', {body: buildRequestFormData()})` → 成功则 `startPollingTask(data.task_id)`。
- `buildRequestFormData()`：append `text`/`model`/`mode` + 各方案专属参数（**保留所有现有参数 append**）。`model` 取页面名；`mode` 取值见下。
- `startPollingTask(taskId)` / `stopPolling()` / `displayTaskResult(taskData)`：从 dotstts.html 复制（setInterval 2s，maxAttempts 180，处理 completed/failed/processing/queued，非2xx 提示并停止）。
- 生命周期：`window.addEventListener('beforeunload', stopPolling)`；可选 `visibilitychange` 暂停/恢复。

各页面 `buildRequestFormData` 内容：

**chattts**（无 speaker，随机音色）：
- `model='chattts'`, `mode='random'`
- `text`, `temperature`, `top_P`, `top_K`（保留原大小写键名，处理器对应读取）

**f5tts**：
- `model='f5tts'`, `mode='clone'`
- `gen_text`→改为 `text`（队列端点用 `text`；处理器用 `task.text`），`speaker_id`（原 `clone_speaker_id` 改名），`nfe_step`, `cfg_strength`, `speed`

**openvoice**：
- `model='openvoice'`, `mode='clone'`
- `text`, `speaker_id`（原 `clone_speaker_id` 改名），`style`, `speed`, `tau`

**indextts**（仅换单条入口，批量不动）：
- `model='indextts'`, `mode=currentMode`（free/controlled）
- `text`, `speaker_id`（原 `clone_speaker_id` 改名），`emotion_text`(controlled 时)，`temperature`, `top_p`, `top_k`, `emo_alpha`
- **注意**：indextts 处理器读 `params.get('speaker_id')`，已与改名后一致。批量 `batchGenerateTTS` 仍用 `speaker_id`（已是 speaker_id，无需改）。

### (4) `displayTaskResult` 下载文件名
沿用 dotstts 风格 `downloadLink.download = f"{model}_{mode}_{Date.now()}.wav"`。

---

## 不做的事（明确排除）
- 不加 chattts/f5tts/openvoice 的批量 UI 与 `_batch_generate_*`。
- 不删直连路由。
- 不改鉴权机制。
- 不做流式（项目明确不需流式）。
- 不做 smoke test（用户已明确"先不要了"）。

## 验证方式
- `python3 -c "import ast; ast.parse(open('backend/task_handlers.py').read())"` 语法检查（root 拥有 __pycache__，不用 py_compile）。
- 改完后告知用户哪几个文件改动，供其重点验证（与此前流程一致）。
