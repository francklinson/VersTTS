# 实时同传（SimulST）部署文档

> 2026-12-21 整理。**当前状态：全链路已删除**（效果未达上线标准，用户决定下架）。
> 本文档是唯一保留物——记录方案设计与资源清单，重启时按此重建。

## 0. 已删除资源清单（2026-12-21）

| 资源 | 原路径 |
|---|---|
| 编排服务代码 | `services/simulst_service.py`（406 行） |
| 主服务代理路由 | `backend/routers/simulst.py`、`backend/routers/simulst_stream.py` |
| 前端视图/路由/入口 | `frontend-vue/src/views/SimulstView.vue`、router 与 engines 条目 |
| audiocpp-live 双实例部署盘 | `run/audiocpp_live/`（134 MB，含 8390-live TTS + 8391 ASR） |
| ASR 流式权重 | `audiocpp-test/models/Qwen3-ASR-1.7B-GGUF/`（6.1 GB，f16+q8 仅同传消费） |
| catalog 条目 | simulst、audiocpp-live-asr（已删） |
| start_server.sh | SIMULST_*/AUDIOCPP_LIVE_* 变量段、is_simulst_running、catalog_meta、audiocpp-live 三函数、帮助文本（共 ~190 行） |
| lifespan standalone 守护 | audiocpp-live-asr 拉起逻辑（框架保留，cmd_map 已清空） |

**保留未删**：VoxCPM2 q8 权重（2.75 GB，平台 8390 主实例共享）；`smoke_8330.py` 冒烟脚本（本文档同目录）。

## 1. 方案概述

普通话语音 → 粤语/英语语音的句级流式同传。零训练，全部现成组件编排：

```
浏览器 mic (16k PCM)
   │ WebSocket
   ▼
主服务 8006  /simulst/ws        （薄代理：JWT 鉴权 + 透传）
   ▼
8330 simulst_service            （编排核心：切句/清洗/翻译调度，常驻，无模型）
   ├──► 8391 audio.cpp ASR      qwen3_asr_stream（SSE 流式逐词，热态首字 2.7s）
   ├──► LLM 网关                Local-Qwen3.6-35B-A3B few-shot 翻译（5s 超时+重试+原文兜底）
   └──► 8390 audio.cpp TTS      voxcpm2 q8（粤/英/普通话单引擎，48kHz WAV）
   ▲
   └── segment 消息（译文+b64 音频+耗时）回流前端逐句播放
```

### 关键设计决策（踩坑记录）

| 决策 | 原因 |
|---|---|
| 独立 8330 服务而非挂在主服务 | 改切句/清洗逻辑只 restart-simulst，不动主服务 |
| ASR 用 qwen3_asr_stream 弃 voxtral | voxtral 中文音频稳定幻觉输出意大利语（q8 量化+语言自检缺陷）；sense_asr_stream 16.6s、nemotron/confucius 无输出，qwen3_asr_stream 2.7s 追加式带标点最优 |
| 英语 prompt 用 system+few-shot 同构 | 单串拼接 prompt 会被 NoThink 模型复读模板原文 |
| LLM 失败回退原文 | 企业网关偶发 5-10s 毛刺，翻译失败不能断音频流 |
| 语气词清洗 `_clean_clause` | ASR 输出"嗯。 嗯。。"碎片，按标点切段剥除 FILLER_CHARS，纯语气词子句丢弃 |
| 相邻重复子句去重 | ASR 碎片重叠 / 口头禅重复只翻一次 |

### 切句策略

- 标点切句：ASR 增量文本遇 `，。！？；,!?;` 切出子句（≥8 字才提交翻译）
- 硬切兜底：无标点段累积 20 字强制切
- 前端 VAD pause 信号：停顿时补句号触发 flush
- stop 信号：force flush 全部残余

## 2. 组件与端口

| 组件 | 端口 | 形态 | catalog 条目 |
|---|---|---|---|
| 主服务（WS 代理） | 8006 | uvicorn HTTPS | main |
| simulst 编排服务 | 8330 | 常驻编排型（无 supervisor/GPU 语义，对齐 hojo 先例） | simulst (kind: standalone) |
| audio.cpp TTS 实例 | 8390 | standalone（audiocpp 主实例，48 模型全家桶，同传只用其中 voxcpm2） | audiocpp |
| audio.cpp ASR 实例 | 8391 | standalone（同传专用，等 CPU 部署二进制） | audiocpp-live-asr |

## 3. 硬盘资源占用

### 同传方案独占（若只部署同传，最小集）

| 资源 | 大小 | 路径 |
|---|---|---|
| VoxCPM2 q8 TTS 权重 | **2.75 GB** | `audiocpp-test/models/VoxCPM2-GGUF/voxcpm2-q8_0.gguf` |
| Qwen3-ASR-1.7B f16 流式权重 | **3.81 GB** | `audiocpp-test/models/Qwen3-ASR-1.7B-GGUF/qwen3-asr-1.7b-f16.gguf` |
| audio.cpp 服务二进制 | ~133 MB | `audiocpp-test/audiocpp_server`（CUDA 构建） |
| 同传代码（三处） | <50 KB | `services/simulst_service.py` (406 行) + `backend/routers/simulst_stream.py` (87 行) + `frontend-vue/src/views/SimulstView.vue` (224 行) |
| **独占合计** | **≈6.7 GB** | |

### 共享资源说明

- **8390 主实例是 48 模型全家桶**（服务全平台），同传只消费其中 voxcpm2。
  audiocpp-test 全目录 254 GB 是平台级资产，不计入同传成本。
- **LLM 翻译零本地资源**——走企业 litellm 网关
  （`LLM_BASE_URL=https://llmapp.tp-link.com.cn:4000`，模型 Local-Qwen3.6-35B-A3B-Project-NoThink，
  key 从 `ANTHROPIC_AUTH_TOKEN` 环境变量读取）。
- **8391 实例部署盘**（`run/audiocpp_live/`，134 MB）是主二进制的隔离副本 + 独立配置。
- 运行时资源：8330 纯编排常驻约 59 MB 内存、0 GPU；8390/8391 各占一张卡
  （voxcpm2 推理时 ~3 GB 显存，ASR 流式 ~1.5 GB；空闲时按 audio.cpp 模型管理策略卸载）。

## 4. 部署步骤

前置：主服务栈已按 `./start_server.sh start` 起来（audiocpp 8390 随全家桶）。

```bash
# 1. ASR 实例（standalone 守护由主服务 lifespan 负责，掉线 2 轮自动拉起）
./start_server.sh start-audiocpp-live     # 同时起 8391(ASR)+8390-live(TTS，若需要)

# 2. 同传编排服务
./start_server.sh start-simulst

# 3. 验证
curl http://127.0.0.1:8330/health
# 期望: {"status":"ok","asr":true,"tts":true,"model":"Local-Qwen3.6-35B-A3B-Project-NoThink"}
```

环境变量（均有默认值，一般不用动）：

| 变量 | 默认 | 说明 |
|---|---|---|
| `SIMULST_PORT` | 8330 | 编排服务端口 |
| `AUDIOCPP_ASR_URL` | `http://127.0.0.1:8391` | ASR 实例地址 |
| `AUDIOCPP_TTS_URL` | `http://127.0.0.1:8390` | TTS 实例地址 |
| `SIMULST_ASR_STREAM_MODEL` | `qwen3_asr_stream` | ASR 模型 id |
| `LLM_BASE_URL` | 企业网关 | litellm 地址 |
| `LLM_MODEL` | Local-Qwen3.6-35B-A3B-Project-NoThink | 翻译模型 |
| `ANTHROPIC_AUTH_TOKEN` | （须提供） | 网关 key |

## 5. 冒烟测试

```bash
# 会话级冒烟脚本（模拟前端：start→推 PCM→收 segment）
.venv/bin/python /tmp/smoke_8330.py
# 成功输出形如:
# [ 14.4s] segment#5: 我们一起去公园散步吧。 -> 我哋一齐去公园散步啦。 (llm 0.48s tts 0.67s)
```

验收要点：ASR 首字 ≤3s；llm 正常 0.2-1.3s（网关毛刺时 10s 超时走原文兜底）；
无"嗯。"碎片；无重复子句；粤语正字（嘅/唔/係/哋）。

## 6. 已知缺陷（下架原因，待优化）

1. **粤语腔调**：VoxCPM2 粤语是书面正字朗读，非口语腔调
2. **音质**：部分输出有电音感
3. **译文质量**：依赖网关 35B few-shot，长句偶尔生硬
4. **识别错字**：qwen3_asr_stream 专有名词偶错

## 7. 前端恢复上线

当前 `frontend-vue/src/engines/index.ts` 中 simulst 条目带 `hidden: true`
（视图/路由/8330 服务全部保留）。恢复：

```bash
# 删掉 engines/index.ts 中 simulst 的 hidden: true 及注释，然后：
cd frontend-vue && npm run build --cache /tmp/npm-cache
# 直接访问 /app/ 生效，无需重启主服务
```
