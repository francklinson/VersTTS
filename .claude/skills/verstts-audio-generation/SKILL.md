---
name: verstts-audio-generation
description: 通过 VersTTS 统一语音合成平台对外生成中文（及多语言）音频。覆盖 11 种 TTS 算法的音色克隆、预设音色、音色设计、方言/情感合成、批量生成与任务队列调用。当需要"把文本转成语音""克隆某个人的声音说话""用某方言/情绪生成语音""批量合成音频""调用 VersTTS / 提交 TTS 任务"时使用本 skill。
---

# VersTTS 音频生成能力

## 定位

VersTTS 是一个统一的语音合成（Text-to-Speech）后端平台，集成 11 种开源 TTS 算法，对外通过 RESTful HTTP API 提供音频生成能力。本 skill 指导如何调用这套 API，**而不是**指导如何部署或修改 VersTTS 本身。

它能解决这些事：

- 把一段文本合成为语音音频（预设音色 / 默认音色）
- 用一段参考音频克隆某个人的声音来说话
- 用自然语言描述生成特定音色（音色设计）
- 生成带方言、带情绪、带副语言（笑声/哭声）的语音
- 批量生成多条音频并打包下载
- 通过任务队列异步合成、轮询状态、下载结果

## 使用前提

- VersTTS 服务已启动并可访问（默认主服务 `http://<host>:8000`）。
  - 主服务：Qwen3-TTS / VoxCPM / ChatTTS / F5-TTS / OpenVoice / IndexTTS / FireRedTTS2 / PilotTTS
  - 独立服务（依赖冲突，需单独启动）：OmniVoice（默认 8007）、CosyVoice（默认 8008）、GPT-SoVITS（默认 8010）
  - 启停脚本：项目根目录 `./start_server.sh start-all` / `stop-all` / `restart-all`
- 启动后服务可在 `http://<host>:8000/docs` 查看交互式 API 文档。
- 音色克隆类模式需要先在 **说话人管理** 里注册一个说话人（参考音频 + 可选参考文本），拿到 `speaker_id` 后供各算法复用。
- GPU 环境：合成走 CUDA 推理，单次请求耗时取决于模型；批量或并发场景请走任务队列而非同步阻塞。

## 关键概念

- **mode（模式）**：每个算法支持若干 mode，决定生成方式。常见取值：`base` / `voice_clone` / `custom_voice` / `voice_design` / `instruct` / `cross_lingual` / `emotion` / `dialect` / `paralanguage` / `clone` / `ultimate_clone` 等。**不同算法的 mode 名不同**，不要混用。
- **clone_speaker_id**：音色克隆类 mode 用这个参数指定说话人，替代直接上传参考音频。说话人需先用 `/speakers` 接口注册。
- **speaker**：预设音色名称（如 Qwen3-TTS 的 `vivian`、`dylan`），仅部分算法支持。
- **output_format**：`url`（默认，返回 `/audio/<file>` 可下载链接）或 `base64`（返回音频 base64）。
- **同步接口 vs 任务队列**：
  - `POST /tts/{algorithm}`：同步合成，直接返回音频。适合单条、短文本、即时取结果。
  - `POST /tasks/submit`：异步提交到队列，返回 `task_id`，再轮询 `GET /tasks/{task_id}/status`。适合批量、长文本、避免阻塞。

## 算法与能力速查

| 算法端点 | 算法 | 强项 | 推荐 mode |
|---|---|---|---|
| `/tts/qwen3tts` | Qwen3-TTS (1.7B) | 功能最全、支持流式低延迟 | `custom_voice`(预设)/`voice_clone`/`voice_design` |
| `/tts/voxcpm` | VoxCPM (2B) | 最佳克隆质量、30 语言+9 方言 | `clone`/`ultimate_clone`/`voice_design` |
| `/tts/omnivoice` | OmniVoice | 12 种方言、音色设计 | `voice_clone`/`voice_design` |
| `/tts/cosyvoice` | CosyVoice 3.0 | 18+ 中文方言、Instruct 指令 | `zero_shot`/`instruct`/`cross_lingual` |
| `/tts/pilottts` | PilotTTS | 11 情感 / 14 方言 / 副语言 | `voice_clone`/`emotion`/`dialect`/`paralanguage` |
| `/tts/gptsovits` | GPT-SoVITS | 中文克隆之王 | `clone` |
| `/tts/f5tts` | F5-TTS | 快速克隆 | `clone` |
| `/tts/openvoice` | OpenVoice V2 | 音色风格迁移 | `clone` |
| `/tts/indextts` | IndexTTS | 哔哩哔哩开源、情感控制 | `free`/`controlled` |
| `/tts/fireredtts` | FireRedTTS2 | 长对话优化 | `clone`/`random` |
| `/tts/chattts` | ChatTTS | 对话口语化（仅随机生成） | `base` |

选型建议：要低延迟流式 → Qwen3-TTS；要最佳克隆 → GPT-SoVITS / VoxCPM；要方言 → CosyVoice(最多) / OmniVoice / PilotTTS；要情绪/副语言 → PilotTTS。

## 核心接口

### 1. 同步合成 — `POST /tts/{algorithm}`

请求体为 **`multipart/form-data`**（多数算法用 `Form` 参数，非 JSON）。通用参数：

| 参数 | 必填 | 说明 |
|---|---|---|
| `text` | 是 | 要合成的文本 |
| `mode` | 是 | 生成模式（见各算法） |
| `output_format` | 否 | `url`（默认）或 `base64` |
| `clone_speaker_id` | 视 mode | 克隆类模式的说话人 ID |
| `speaker` | 视 mode | 预设音色名称 |
| `voice_design_prompt` | 视 mode | 音色设计自然语言描述 |
| `instruct_text` / `control_prompt` | 视 mode | 指令/控制文本 |

成功响应：

```json
{
  "success": true,
  "message": "合成成功",
  "audio_url": "/audio/qwen3tts_custom_voice_vivian_..._1700000000.wav",
  "sample_rate": 24000
}
```

音频通过 `http://<host>:8000/audio/<文件名>` 下载（`/audio` 静态挂载到 `outputs/` 目录）。也可设 `output_format=base64` 直接拿 base64。

### 2. 说话人管理 — `/speakers`

音色克隆的前置步骤：注册一个说话人，拿到 `speaker_id`，供所有算法共用。

- `GET /speakers` — 列出所有说话人（含 id / name / 是否有参考文本）
- `POST /speakers/upload` — 上传参考音频（`audio` 文件 + `speaker_name` + 可选 `reference_text`）
- `POST /speakers/save` — 保存说话人（`name` + `audio_path` + 可选 `reference_text`）→ 返回 `speaker.id`
- `GET /speakers/{speaker_id}/audio` — 下载该说话人的参考音频
- `PATCH /speakers/{speaker_id}` — 更新参考文本/名称
- `DELETE /speakers/{speaker_id}` — 删除说话人（同时删音频文件）
- `POST /speakers/asr-upload` — 上传音频自动识别参考文本（辅助填 `reference_text`）

### 3. 任务队列（异步）— `/tasks`

适合批量、长文本、不想阻塞的场景。

- `POST /tasks/submit` — 提交任务，返回 `task_id`（参数同同步接口，但走 `Form`）
- `GET /tasks/{task_id}/status` — 轮询状态（`queued` → `processing` → `completed`/`failed`/`cancelled`），完成后含 `audio_url` 与 `batch_results`
- `GET /tasks/{task_id}/download` — 下载完成的音频
- `POST /tasks/{task_id}/cancel` — 取消任务
- `POST /tasks/{task_id}/retry` — 重试失败/已取消任务
- `DELETE /tasks/{task_id}` — 删除任务
- `GET /tasks/list` — 任务列表（支持 `status` / `model` / `limit` / `offset` 筛选）
- `GET /tasks/queue/status` — 队列状态（各模型忙/闲、并发配置）
- `POST /tasks/batch/submit` — 一次提交多个任务

### 4. 批量生成 — `POST /tts/batch/generate`

提交一个批量任务（一次生成 2~100 条变体），内部走任务队列。返回 `task_id`，到 `/tasks/{task_id}/status` 看 `batch_results`，再用 `POST /tts/batch/download-zip` 打包下载。

- `POST /tts/batch/generate` — 参数含 `text` / `model` / `mode` / `count`(2-100) / `speaker_id` / `voice_design_prompt` / `control_prompt` / `speed` 等
- `POST /tts/batch/download-zip` — 选中的音频打包成 ZIP
- `GET /tts/batch/config` — 查询并发配置与 GPU 显存状态

### 5. 系统/运维 — `/system`、`/concurrency`、`/health`

- `GET /health` — 服务健康（CUDA 是否可用、已加载模型、CPU/内存/GPU）
- `GET /system/gpu-memory` — GPU 显存占用
- `GET /system/models` — 已加载模型缓存
- `POST /system/cleanup` — 释放显存
- `GET /concurrency/status` — 并发/会话/速率限制状态
- `GET /concurrency/config` — 限流配置

## 最小可用流程

### A. 预设音色快速合成（Qwen3-TTS）

```bash
# 1. 查看可用预设音色
curl -s http://localhost:8000/tts/qwen3tts/speakers | jq

# 2. 用 vivian 预设音色合成
curl -s -X POST http://localhost:8000/tts/qwen3tts \
  -F "text=你好，这是 VersTTS 的语音合成测试。" \
  -F "mode=custom_voice" \
  -F "speaker=vivian" \
  -F "output_format=url" | jq

# 3. 下载音频（audio_url 拼到主机即可）
curl -o output.wav http://localhost:8000/audio/<返回的文件名>
```

### B. 音色克隆（注册说话人 → 克隆）

```bash
# 1. 上传参考音频并保存为说话人
curl -s -X POST http://localhost:8000/speakers/upload \
  -F "audio=@my_voice.wav" \
  -F "speaker_name=我的声音" \
  -F "reference_text=这是用来克隆的参考语音。" | jq

# 假设返回 audio_path，再保存（拿到 speaker.id）
curl -s -X POST http://localhost:8000/speakers/save \
  -F "name=我的声音" \
  -F "audio_path=<上一步返回的 audio_path>" \
  -F "reference_text=这是用来克隆的参考语音。" | jq

# 2. 用 speaker_id 克隆（VoxCPM clone 模式）
curl -s -X POST http://localhost:8000/tts/voxcpm \
  -F "text=用我的声音来说这句话。" \
  -F "mode=clone" \
  -F "clone_speaker_id=<上一步返回的 id>" | jq
```

### C. 任务队列异步合成（批量）

```bash
# 1. 提交批量任务（一次生成 5 条变体）
curl -s -X POST http://localhost:8000/tts/batch/generate \
  -F "text=这是一段需要批量生成的文本。" \
  -F "model=qwen3tts" \
  -F "mode=custom_voice" \
  -F "speaker=vivian" \
  -F "count=5" | jq
# -> { "task_id": "..." }

# 2. 轮询状态
curl -s http://localhost:8000/tasks/<task_id>/status | jq
# 完成后 batch_results 含每条音频的 audio_url

# 3. 打包下载选中音频
curl -s -X POST http://localhost:8000/tts/batch/download-zip \
  -H "Content-Type: application/json" \
  -d '{"task_id":"<task_id>","audio_files":["<file1>","<file2>"]}' \
  -o batch.zip
```

## 各算法 mode 与参数要点

> 以下仅列出关键差异；通用参数（`text`/`mode`/`output_format`）省略。请求体均为 `multipart/form-data`。

### Qwen3-TTS — `/tts/qwen3tts`
- `custom_voice`：需 `speaker`（预设音色，见 `/tts/qwen3tts/speakers`，9 种），可选 `instruct_text`
- `voice_clone`：需 `clone_speaker_id`
- `voice_design`：需 `voice_design_prompt`（自然语言描述音色）
- `base`：默认音色
- 其他：`language`(默认 zh)、`streaming`(流式)

### VoxCPM — `/tts/voxcpm`
- `base`：默认音色
- `voice_design`：需 `voice_design_prompt`（可指定方言，如"四川话，中年女声"）
- `clone`：需 `clone_speaker_id`（Reference-only），可选 `control_prompt`（语速/情绪/风格）
- `ultimate_clone`：需 `clone_speaker_id` + 参考文本（Combined 模式）

### OmniVoice — `/tts/omnivoice`
- `voice_clone`：需 `clone_speaker_id`
- `voice_design`：需 `voice_design_prompt`（支持 12 种方言，格式"方言，性别"如"四川话，女"）
- `speed`：0.5~2.0（超出返回 400）

### CosyVoice — `/tts/cosyvoice`（独立服务）
- `zero_shot`：零样本克隆，需 `clone_speaker_id`
- `instruct`：指令控制说话风格，需 `instruct_text`（可基于参考音频）
- `cross_lingual`：跨语言音色迁移

### PilotTTS — `/tts/pilottts`
- `voice_clone`：需 `clone_speaker_id`
- `emotion`：需 `emotion`（happy/sad/angry/surprise/fear/disgust/serious/concern/blue/disdain/neutral 等 11 种）
- `dialect`：需 `language`（东北话/山东话/河南话/闽南语/上海话/重庆话等 14 种）
- `paralanguage`：副语言（笑声/哭声/呼吸/咳嗽）

### GPT-SoVITS — `/tts/gptsovits`（独立服务）
- `clone`：需 `clone_speaker_id`；可选 `version`（v1/v2/v2Pro/v2ProPlus/v3/v4）

### F5-TTS — `/tts/f5tts`
- `clone`：需 `clone_speaker_id`

### OpenVoice — `/tts/openvoice`
- `clone`：需 `clone_speaker_id`

### IndexTTS — `/tts/indextts`
- `free`：自由生成（可用 `clone_speaker_id`）
- `controlled`：可控生成（情感控制）

### FireRedTTS2 — `/tts/fireredtts`
- `clone`：需 `clone_speaker_id`（需有参考文本）
- `random`：随机音色

### ChatTTS — `/tts/chattts`
- `base`：随机生成（克隆效果差，已禁用克隆入口）
- 可调 `temperature` 等生成参数

## Python 调用示例

```python
import requests

BASE = "http://localhost:8000"

# 预设音色合成
resp = requests.post(f"{BASE}/tts/qwen3tts", data={
    "text": "你好，这是语音合成测试。",
    "mode": "custom_voice",
    "speaker": "vivian",
    "output_format": "url",
})
result = resp.json()
audio_url = BASE + result["audio_url"]
audio = requests.get(audio_url).content
with open("output.wav", "wb") as f:
    f.write(audio)
```

```python
import requests, time

BASE = "http://localhost:8000"

# 任务队列异步合成
submit = requests.post(f"{BASE}/tasks/submit", data={
    "model": "voxcpm",
    "mode": "voice_design",
    "text": "用沉稳的男声读这句话。",
    "voice_design_prompt": "中年男声，低沉",
}).json()
task_id = submit["task_id"]

while True:
    st = requests.get(f"{BASE}/tasks/{task_id}/status").json()
    if st["status"] in ("completed", "failed", "cancelled"):
        break
    time.sleep(3)

if st["status"] == "completed":
    audio = requests.get(BASE + st["audio_url"]).content
    open("out.wav", "wb").write(audio)
```

## 注意事项与常见坑

- **请求体是 form-data 不是 JSON**：同步 `/tts/*` 与 `/tasks/submit` 用 `Form` 参数，Python 用 `requests.post(url, data=...)` 而非 `json=...`；上传文件用 `files=`。
- **mode 名按算法走**：把 Qwen3-TTS 的 `voice_clone` 用到 VoxCPM 上会失败；VoxCPM 用 `clone`/`ultimate_clone`。
- **克隆前先注册说话人**：克隆类 mode 必须有 `clone_speaker_id`；直接传音频文件不被接受，统一走 `/speakers`。
- **参考文本影响克隆质量**：注册说话人时尽量填准确的 `reference_text`（可用 `/speakers/asr-upload` 自动识别）。无参考文本时部分算法会自动降级（如 Qwen3-TTS 切到 `x_vector_only_mode`）。
- **同步接口会阻塞**：GPU 推理期间该请求占用模型；高并发或批量请走任务队列 `/tasks/submit`，队列内置 GPU 锁 + 速率限制 + 模型级并发控制。
- **音频内容校验**：默认开启 `AUDIO_VERIFY`，生成后用 ASR 比对输入文本相似度，低于阈值会删除并标记 `error_code=AUDIO_VERIFY_FAILED`（可重试）。如需关闭设环境变量 `AUDIO_VERIFY_ENABLED=0`。
- **音频文件命名**：统一格式 `{model}_{mode}_{speaker}_{text摘要}_{timestamp}.wav`，存于 `outputs/`，通过 `/audio/<文件名>` 访问。
- **离线部署**：默认 `TRANSFORMERS_OFFLINE=1`，所有模型走本地 `models/` 目录；首次需手动下载模型。
- **多服务端口**：OmniVoice/CosyVoice/GPT-SoVITS 是独立进程，主服务通过 HTTP 转发，调用方只需访问主服务 `:8000` 即可，无需关心子端口。
- **返回的 `audio_url` 是相对路径**：需拼接 `http://<host>:8000` 前缀才能下载。

## 相关文件位置（供排查/扩展时参考）

- 后端主入口：`backend/main.py`
- 全局配置（端口/路径/模型路径）：`backend/config.py`
- 各算法路由：`backend/routers/tts/*.py`
- 说话人管理：`backend/routers/speakers.py`
- 任务队列 API：`backend/routers/task_queue.py`，核心 `backend/task_queue.py`，处理器 `backend/task_handlers.py`
- 批量生成：`backend/routers/batch.py`
- 系统/并发：`backend/routers/system.py`、`backend/routers/concurrency.py`、`backend/core/concurrency.py`
- 服务启停：`start_server.sh`
- 项目总说明：`README.md`
