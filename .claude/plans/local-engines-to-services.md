# 四个本地引擎拆独立子服务 + 动态选卡

## 背景与目标

dotstts / voxcpm / qwen3tts / indextts 目前作为本地引擎随主服务进程启动，靠 `ENGINE_GPU_SLOTS` 槽位机制（gpu_allocator）钉卡。问题：
- 主进程要预先圈 4 张卡（MAIN_GPUS），同事的 vLLM 把某张卡占满时该槽位引擎直接 OOM（VoxCPM 已实际发生）
- 主进程混装 4 个引擎 + 20 个 handler，不清爽
- slot 机制与新的 gpu_picker 动态选卡是两套并行体系

目标：4 个引擎全部拆成独立微服务（对齐 cosyvoice_service.py 等 13 个既有子服务模式），接入 gpu_picker 动态选卡，主服务只做 HTTP 转发。**保留** chattts/f5tts/openvoice/fireredtts2 的 slot 机制不动（它们写死 cuda:0、暂不修）。

## 端口分配（已探测，8023-8025/8027 空闲）

| 服务 | 端口 | needed_mb |
|---|---|---|
| voxcpm_service.py | 8023 | 6000（实测常驻 5.8GB） |
| dotstts_service.py | 8024 | 8000 |
| qwen3tts_service.py | 8025 | 3500 |
| indextts_service.py | 8027 | 3000 |

## 一、新建 4 个子服务文件（模式照抄 cosyvoice_service.py）

每个文件结构：
- `lifespan`：读 GPU_ID/GPU_CANDIDATES、注册到主服务 `/services/register`、启动空闲卸载+心跳循环
- `load_model()`：`ensure_gpu_for_load(service, needed_mb, exclude=failed_gpus)` 动态选卡 + OOM 时 `_request_eviction_from_main_service` + 换卡重试（3 次）；成功后 `_gpu_id = str(new_gpu)` 心跳自动跟随
- 推理整体 `run_in_executor`，工作函数开头 `apply_picked_device()`（线程局部设备对齐，上次 cosyvoice 的教训）
- `unload_model()`：先 `apply_pinned_device()` 再释放
- 端点：`/health` `/model/load` `/model/unload` `/model/status` `/tts`（表单 POST，返回 `{success, audio_path, sample_rate}`，写 /tmp 临时文件）

各服务 `/tts` 参数设计（说话人解析仍留在主服务侧，传服务器路径——同机共享文件系统，与 cosyvoice 一致）：

- **voxcpm**：`text, mode, reference_wav_path, prompt_wav_path, prompt_text, control_prompt, voice_design_prompt, cfg_value, inference_timesteps`。服务内部做 VoxCPM2/v1 类型检测（sys.path 插 algorithms/VoxCPM/src）和 `(指令)文本` 包装，逻辑从 task_handlers 的 `_sync_generate` + batch.py `_batch_generate_voxcpm` 平移。采样率 48000。
- **dotstts**：`text, mode, instruct_prompt, num_steps, guidance_scale, speaker_scale, language, prompt_audio_path, prompt_text`。指令「，」拼接规则（`instruction_tts` 模板 + [带指令文本] 前缀）平移进服务。返回 audio 数组写 /tmp。
- **qwen3tts**：`text, mode, speaker, instruct_text, voice_design_prompt, ref_audio_path, ref_text`。服务内部做 model_type 映射（voice_clone→VoiceClone 等）、CustomVoice/VoiceDesign 不支持时回退 Base + 阿里云默认参考音频的逻辑平移。主 venv transformers 5.13 满足 ≥4.57 要求（现状即在主进程跑，无版本问题）。采样率 24000。
- **indextts**：`text, spk_audio_prompt, emotion_text, temperature, top_p, top_k, emo_alpha`。`infer(output_path=/tmp/...)` 后返回路径。

懒加载互斥：服务内 `threading.Lock`（同一进程内多请求并发触发的加载串行化），对齐 fireredtts3 模式。

## 二、start_server.sh

1. 配置块（~L64-190 区域）：`{VOXCPM,DOTSTTS,QWEN3TTS,INDEXTTS}_{GPU,HOST,PORT,PID_FILE,LOG_FILE,STDOUT_FILE,SCRIPT}` + `PRELOAD_{...}` 默认 0
2. `resolve_all_gpus`：4 个新服务 auto → 沿用原槽位亲和作回退提示值（voxcpm→SLOT1, dotstts→SLOT0, qwen3tts→SLOT2, indextts→SLOT3），并各追加 `build_gpu_candidates X_GPU`；由于动态选卡，实际卡由服务加载时自选
3. `do_start_{voxcpm,dotstts,qwen3tts,indextts}`（照抄 do_start_cosyvoice：resolve_gpu + build_gpu_candidates + _ensure_jwt_secret + 导出环境变量 + `CUDA_VISIBLE_DEVICES="$X_GPU_CANDIDATES" GPU_CANDIDATES=... GPU_ID=... nohup python X_service.py`）
4. `do_stop_{...}`（照抄 do_stop_cosyvoice）；`do_stop`/`do_restart` 阶段列表、`do_start` 启动序列各追加 4 项；usage 帮助文本、case 分发（start-/stop-/restart-/status-）各加 4 组
5. **保留** MAIN_GPUS/slot 机制（chattts 等 4 个未实现引擎仍依赖）；但主进程不再加载 4 个真引擎，卡冲突压力自然下降

## 三、backend/config.py

新增 4 组 `{NAME}_HOST/PORT`（默认 127.0.0.1:8023/8024/8025/8027），与子服务默认值一致。

## 四、backend/task_handlers.py — 4 个 handler 改 HTTP 转发

`handle_{voxcpm,qwen3tts,dotstts,indextts}_task` 重写为 cosyvoice 模式：
1. `_check_subservice_health(HOST, PORT, "Xxx", "./start_server.sh start-xxx")`
2. 批量分支仍调 `batch.py` 的 `_batch_generate_*`（该函数内部改 HTTP，签名不变，调用点零改动）
3. 单条分支：`get_speaker_by_id` 解析说话人 → aiohttp FormData POST 子服务 `/tts` → 拿 `audio_path` → `_generate_meaningful_filename` + shutil.copy2 到 OUTPUTS_DIR → `verify_and_cleanup`（dotstts instruct 用宽松阈值，与现状一致）
4. 删除对 `backend.engines.get_*_model` 的 import

## 五、backend/routers/batch.py — 4 个批量函数改 HTTP 循环

`_batch_generate_{voxcpm,qwen3tts,dotstts,indextts}` 从「本地模型逐条循环」改为「逐条 POST 子服务 /tts」（async，每条独立 try/except，保留 cancel_check / progress_callback / 孤儿文件清理 / `_verify_batch_audio` 校验逻辑，保留函数签名）。改成 async 后，task_handlers 批量分支去掉 `run_in_executor` 直接 await（对齐 cosyvoice 批量分支写法）。逐条串行（与现状一致，不引入并发复杂度）。

## 六、backend/routers/tts/{voxcpm,qwen3tts,dotstts,indextts}.py — 直调路由改转发

保留原路由签名和响应结构（前端 voxcpm.html:478、qwen3tts.html:416 仍在调 `/tts/voxcpm`、`/tts/qwen3tts`；dotstts/indextts 前端已走队列但保 API 兼容）：健康检查 + aiohttp POST 子服务 + copy 到 outputs + 原格式返回。删除 `get_*_model` import。

## 七、backend/task_queue.py — GPU 组调整

- `MODEL_GPU_GROUP`：`voxcpm/qwen3tts/dotstts/indextts` 从 `"__slot__"` 改为各自独立组（组名=模型名）
- `DEFAULT_GROUP_CONCURRENCY`：voxcpm=2, qwen3tts=2, dotstts=1, indextts=1（服务端推理在线程池，2 并发安全；保守起见 voxcpm/qwen3tts 给 2）
- `_init_model_config` 的 `__slot__` 遍历逻辑不动（chattts 等仍用）

## 八、backend/core/lifespan.py — 移除 4 引擎注册与预加载

- `_register_all_models()`：删除 indextts/voxcpm/qwen3tts_1.7B_{Base,CustomVoice,VoiceDesign} 的 register（chattts/f5tts/openvoice/fireredtts2 保留）
- lifespan 预加载块：删除 qwen3tts_base/custom/design 与 voxcpm 的预加载分支（子服务有自己的 PRELOAD_X 开关）

## 九、不动 / 后续清理

- `backend/engines/{voxcpm,dotstts,qwen3tts,indextts}_engine.py` 与 gpu_allocator/load_lock：暂留不删（chattts 等仍依赖 gpu_allocator），本次验收后再清理死代码
- 前端页面：零改动
- `transformers_isolation.py`：不动（确认过 activate_* 已无调用方，本就死代码）
- 应急的 `MAIN_GPUS=5,1,0,7` 环境变量：改造后主进程只剩轻量引擎，不再关键

## 十、执行顺序与时机（关键约束）

**同事还在用服务（预计 ~2h），执行期分两段：**

A. **现在就做（不动运行中的服务）**：写全部代码（4 个服务文件、start_server.sh、config/handlers/batch/routes/task_queue/lifespan），`python -m py_compile` 全量语法检查，逐文件 diff 自查。不执行任何 start/stop/restart。

B. **同事用完、用户确认后**：
   1. `./start_server.sh stop`（会停所有子服务）→ `start`
   2. 逐个 `status-voxcpm` 等 4 个新命令确认起来
   3. 直接 curl 4 个子服务 `/tts`（内网无 JWT，可直测）验证生成
   4. 用 .env 里 JWT 密钥铸测试 token，验证主服务 `/tasks/submit`（model=voxcpm 等 4 个）+ 直调路由 `/tts/voxcpm` 转发链路
   5. 观察心跳注册表 gpu_id 是否随动态选卡更新

## 验收标准

- 4 个子服务懒加载时自动避开被 vLLM 占满的卡（日志可见 pick 结果）
- 单条 + 批量任务全链路通（含内容校验、批量进度、取消跳出）
- 主进程 nvidia-smi 无 4 引擎常驻显存；主服务重启不再需要挑 MAIN_GPUS
- 既有 13 个子服务行为无回归（status 全绿）
