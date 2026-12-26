# audio.cpp 剩余算法接入 audio_city 规划

> 2026-11-14 起草。背景：audio.cpp（GGML 推理框架，本地源码 `VersTTS/audio.cpp-src/`，部署目录
> `VersTTS/audiocpp-test/`，服务 8390）共 141 个模型 spec。TTS/VC/音乐/音效类已由 VersTTS 项目
> 消化（TTS 30 个模型 + 本次新增 VC/音乐/音效 9 个）。本文档规划**剩余算法**接入
> `/mnt/test/scripts/audio_city/`（AudioMOS 降噪/音频修复服务，FastAPI，端口 32768 内 run.py）。

## 一、audio_city 现状与接入原则

audio_city 已有模块：restoration（降噪/去混响/超分）、separation（人声分离）、mss（音源分离）、
asr（funasr-llm / paraformer）、diarization（说话人日志）、tse（目标人声提取）、cocktail（鸡尾酒会
ASR）、aec（回声消除）、effects（音效处理）、pipeline（UE 蓝图式节点编排）、leaderboard（测评）。

**接入原则**：
1. audio.cpp 以**独立推理服务**（8390 或另起端口）方式提供，audio_city 后端只做 HTTP 客户端
   —— 不引入 C++ 依赖，不碰 audio_city 的 Python 环境。
2. 每类算法在 audio_city 侧新建一个 API 路由模块，沿用现有 TaskQueue + WebSocket 进度推送模式。
3. 算法注册沿用 registry 模式：每个 audio.cpp family 声明为一种算法 key，中文描述齐全。
4. 显存调度：audiocpp 服务 lazy_load + max_loaded_models 轮换，audio_city 无需感知 GPU。

## 二、算法分配（141 spec → audio_city 可用清单）

### 优先级 P0 —— 直接增强现有模块（同类替换/新增算法选项）

| audio.cpp family | 任务 | 对应 audio_city 模块 | 说明 |
|---|---|---|---|
| `htdemucs` / `htdemucs_6stems` | sep | **mss**（音源分离） | Demucs 系 drums/bass/vocals/other 六轨分离，补现有 MSS 算法 |
| `bs_roformer` / `mel_band_roformer` / `mossformer2` / `tf_gridnet` | sep | **separation**（人声分离）/ mss | SOTA 人声/伴奏分离，BS-Roformer 是目前 UVR 系最强 |
| `apollo` / `sam_audio` / `sidon` / `universr` / `reuse` / `realtime_reuse` | s2s | **restoration**（降噪/去混响/修复） | 新一代语音修复算法，替换/并列现有 ClearVoice 系 |
| `audiosr` | s2s | **restoration**（超分） | AudioSR 任意采样率带宽扩展，并列现有 MossFormer2 SR |
| `crisperwhisper` | asr+align | **asr** | 长音频高精度转写+词级时间戳 |
| `fun_asr_nano` / `sense_asr` | asr | **asr** | FunASR Nano / SenseVoice 中文 ASR，轻量低延迟 |
| `qwen3_asr` / `canary_asr` / `parakeet_tdt` / `nemotron_asr` 等（33 个 ASR） | asr | **asr**（算法清单扩容） | 按需启用，重点保留中文强的（qwen3/sense/fun_asr 系） |
| `sortformer_diar` / `sortformer_diar_v2` / `nemotron_3_diar` | diar | **diarization** | 说话人日志新算法 |
| `moss_transcribe_diarize` | asr+diar | **cocktail/diarization** | 转写+分离一体 |
| `mms_forced_aligner` / `qwen3_forced_aligner` | align | **asr**（新增对齐端点） | 音频↔文本强制对齐，pipeline 节点可用 |
| `ced` / `ast_audioset` / `lfm_d1_omni` | classify | **effects**（新增音频事件分类） | 音频事件检测/打标（笑声、掌声、警报声等） |
| `personaplex` | 说话人 | **tse**（目标人声提取） | 声纹识别辅助 TSE 注册 |

### 优先级 P1 —— 新能力模块（audio_city 尚无对应功能）

| audio.cpp family | 任务 | 建议新模块 | 说明 |
|---|---|---|---|
| `firered_vad` / `pulsevad` | vad | `vad.py` | 语音活动检测，pipeline 前置节点；也可服务 TSE/ASR 预切分 |
| `smart_turn` | turn | `turn.py` | 对话轮次检测（该不该接话），对话式应用前置 |
| `micro_wake_word` / `open_wake_word` / `sherpa_kws` | wake_word | `wakeword.py` | 端侧唤醒词，实时交互场景 |
| `owsm` / `owsm_ctm` / `crisperwhisper` | asr+翻译 | **asr**（扩容） | 语音翻译（OWSM 支持多语种译出） |
| `moonshine_asr` / `whistle_asr` / `gigaam_asr` 等 | asr | **asr**（扩容，按需） | 轻量端侧 ASR，批处理场景备选 |
| `supertonic` | 极低延迟 TTS | 留在 VersTTS | 不入 audio_city |

### 不接入（已被 VersTTS 消化或不适用）

- 全部 TTS/VC/克隆类（pilot_tts、cosyvoice3、xtts_v2、rvc、seed_vc、vevo2、meanvc2、tone_color_vc、chatterbox、miocodec）
- 音乐/音效生成类（yue2、heartmula、ace_step、midashenglm_gen、minimax_music3、controlfoley、stable_audio、minimax_h3、dramabox、soulx_flashhead、latentsync、liveavatar）
- 视频类（latentsync、liveavatar 与音频无关部分）
- 纯英文/小语种专用且中文场景用不上的，酌情不部署权重

## 三、实施方案

### 阶段 1：audiocpp 独立服务扩容（VersTTS 侧重）

1. 在 `audiocpp-test/server_full.json` 为 P0 算法注册条目（模型 GGUF 从 HF `audio-cpp/audio.cpp-gguf`
   下载，用 hf-mirror；每类先挑 1-2 个代表算起）。
2. 若与 VersTTS 主服务共用 8390 有显存争抢，可为 audio_city **另起一个 audiocpp 实例**
   （如 8391，独立 server 配置、独立 GPU），避免互相驱逐。

### 阶段 2：audio_city 后端接入

1. 新建 `backend/app/api/audiocpp_client.py`：封装 audiocpp 的 OpenAI 兼容端点
   （`/v1/audio/transcriptions`、`/v1/audio/speech`、`/v1/audio/separation` 等）。
2. 按模块逐个改造：
   - `mss.py` / `separation.py`：算法下拉加 audio.cpp 条目（htdemucs、bs_roformer…），请求转发；
   - `restoration.py`：加 s2s 系（apollo、universr、audiosr）；
   - `asr.py`：加转写/对齐条目；
   - `diarization.py`：加 sortformer 系。
3. 每个算法 key 在 registry 里登记中文描述、输入输出规格、参考链接。

### 阶段 3：pipeline 编排打通

- 把新算法注册为 pipeline 节点（VAD → 分离 → ASR → 打标 已可全链路 audio.cpp 化）。
- 天梯榜（leaderboard.py）补 audio.cpp 算法的客观指标测评（PESQ/STOI/SISDR 沿用现有引擎）。

### 阶段 4：前端

- audio_city 前端每个功能页的"算法选择"下拉补 audio.cpp 条目即可（配置驱动，无需新页面）。

## 四、首批落地清单（建议顺序）

1. **bs_roformer + htdemucs**（分离）—— 权重小、效果立竿见影、音频清洗刚需
2. **apollo（s2s 降噪修复）**—— restoration 扩容
3. **fun_asr_nano / sense_asr**（中文 ASR）—— asr 扩容
4. **sortformer_diar**（说话人日志）
5. **firered_vad + smart_turn**（实时链路前置）
6. **mms_forced_aligner**（对齐）

每批都走：下载 GGUF → server_full.json 注册 → curl 验证 → audio_city 路由接入 → 前端下拉。
