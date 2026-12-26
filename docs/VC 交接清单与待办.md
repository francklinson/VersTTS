# VC 开发交接清单与待办

> 更新时间：2026-09-06
> 供后续开发工具介入使用。相关文档：《voice-conversion-research.md》《VC 模型与代码清单.md》

---

## 一、交接总览（一句话）

除 **MeanVC 的 WavLM-Large 说话人模型下载不完整** 外，Seed-VC / MeanVC / SpeechT5 三套方案的**源码与主权重全部就位**。优先级：**Seed-VC v1 ＞ MeanVC ＞ SpeechT5**。

---

## 二、待办列表现状

| # | 项 | 状态 | 说明 |
|---|---|---|---|
| 1 | 补下载 `facebook/wav2vec2-xls-r-300m`（1.27G） | ❌ 待做 | **Seed-VC v1 内容编码器，v1 全链路唯一的缺失件**；ModelScope 有官方镜像，直接 `snapshot_download` |
| 2 | 续传 WavLM-Large（524M） | ❌ `.incomplete` | `mscope_extra/models/microsoft--wavlm-large/…/pytorch_model.bin.incomplete`，走 ModelScope 续传完成 |
| 3 | 安装依赖 | ❌ 待做 | 见第三节环境注意事项（`--no-deps`，勿动 torch 2.10） |
| 4 | 跑通 Seed-VC v1 推理 | ❌ 待做 | 主路径。权重已全、config 已匹配，补 XLS-R 即可 |
| 5 | 跑通 MeanVC 推理 | ❌ 待做 | 补 WavLM-Large 后走 `src/infer/infer_ref.py` |
| 6 | 跑通 SpeechT5 推理 | 🔶 部分 | 链路已验证（GPU 0.9s 生成有声信号），缺真实 512d speaker embedding（见第五节） |

---

## 三、环境注意事项（重要）

### 下载链路
- **模型权重一律走 ModelScope SDK**，且 `cache_dir=` 指向 `models/voice_conversion/`（系统 `~/.cache/modelscope` 为 root 所有，无权写入）。
- HuggingFace / Google Drive 不可达；GitHub API 未认证限 60 次/h。
- ModelScope 无搜索 API（网页是 SPA），可用 `snapshot_download` + 已知 ID 直接拉。

### 依赖安装
- 系统 Python 3.12.13（`~/.pyenv/versions/3.12.13/bin/python`），**不要建/用 .venv**（项目约定）。
- MeanVC `requirements.txt` pin 的是 `torch==2.5.1`，与系统 torch 2.10.0 冲突 → **用 `pip install -r requirements.txt --no-deps`** 单独装非 torch 依赖（x-transformers、einops、funasr 等）。
- funasr 权重（~2.7G）在 modelscope 上有，会随 SDK 自动拉取。
- torch 2.10 环境兼容性已验证：MeanVC 的 ASR（fastu2++.pt）与 vocoder（vocos.pt）可正常加载。
- **torchaudio.sox_effects 已被移除**（torchaudio 2.10），ModelScope pipeline 里依赖 sox 的示例代码会崩，走 seed-vc 自带 `modules/campplus/` 正向逻辑即可绕过。
- pyenv 环境有 `soundfile`；写推理脚本音频 I/O 建议用 soundfile（稳定跨后端）。

### Seed-VC 代码注意
- 仓库默认 `inference.py` / `inference_v2.py` / `seed_vc_wrapper.py` 指向 **v2（whisper）**；本机权重是 **v1（XLS-R）**。必须：
  ```
  --checkpoint models/voice_conversion/models/FireKeeper--seed-vc-v1/…/DiT_uvit_tat_xlsr_ema.pth
  --config    archive/seed-vc/configs/presets/config_dit_mel_seed_uvit_xlsr_tiny.yml
  ```
- `hf_utils.py` 走被墙的 HF（`load_custom_model_from_hf` 等），需改成 ModelScope 缓存路径的本地加载（对应补下载的 `facebook/wav2vec2-xls-r-300m`）。
- CAM++ 说话人提取：`modules/campplus/` 自带实现（audio → fbank → 192d vector），**不需要** modelscope pipeline。

---

## 四、已验证的结论（可直接复用）

- **ModelScope 下载链路实测可用**：28MB 文件 9 秒下完（~2.8MB/s）；`microsoft/speecht5_hifigan` 50.7MB 19 秒。
- **SpeechT5-VC 推理链路已跑通**：`pytorch_model.bin`（592M）+ `speecht5_hifigan`（49M）在 GPU 上加载成功并生成有效信号（用占位 embedding 输出 2.3s 有声 wav，rms≈100mV、峰值 0.625、98% 非零）。
  - 模型加载 0.4s，只有 `encode_positions.pe` 一个 UNEXPECTED 参数（正常现象）。
  - 但**占位/随机 embedding 会导致输出时长偏离源音频**（源 12s → 出 2.3s），说明真实说话人向量对解码长度和内容重建至关重要。
- **CUDA 可用**；磁盘空闲 2TB。
- **参考音频**：`speakers/` 下 11 个（男/女/小孩 ×多），48k 男声、24k 女声均为单声道 PCM，可直接作目标音色 ref（Seed-VC 内部会重采样）。

---

## 五、SpeechT5 speaker embedding 的专用问题

- `SpeechT5ForSpeechToSpeech` 需要 **512 维 speaker embedding**，官方用 `cmu-arctic-xvectors`（预计算 x-vector，`Matthijs/cmu-arctic-xvectors` 数据集）。
- 本机 CAM++ 输出 192 维 → **不能直接喂** SpeechT5。
- 可选方案：
  1. **预计算 x-vector**：`models/voice_conversion/models/*cmu-arctic-xvectors*` 目录骨架已在，从 ModelScope/AI-ModelScope 将实际文件补齐（种子已有 `AI-ModelScope--cmu-arctic-xvectors` 目录）。
  2. 192→512 线性映射/随机投影：可行但效果无保证，仅建议做对照。
- 结论：**SpeechT5 降级为对照验证用**；开发主力是 Seed-VC。

---

## 六、后续 SoVITS 系列（用户已排期，待试）

| 项目 | GitHub 地址 | ModelScope 镜像（已确认存在） |
|---|---|---|
| so-vits-svc（官方） | `https://github.com/svc-develop-team/so-vits-svc` | `PAI/so-vits-svc`（阿里 PAI，完整项目结构） |
| so-vits-svc-fork（维护版） | `https://github.com/voicepaw/so-vits-svc-fork` | — |
| GPT-SoVITS | `https://github.com/RVC-Boss/GPT-SoVITS` | `AIDub/GPT-SoVITS`（436 文件 ~6.5G）、`AI-ModelScope/GPT-SoVITS`（35 文件 ~5.5G） |
| So-VITS-SVC 4.1 | — | `LeeAPeng/So-VITS-SVC4.1`（含 Windows 打包，偏重） |
| RVC | `https://github.com/RVC-Project/Retrieval-Based-Voice-Conversion-WebUI` | ❌ ModelScope 未见收录 |

---

## 七、建议执行顺序（给后续工具）

1. **补下载 XLS-R 300M**（`facebook/wav2vec2-xls-r-300m`）＋ 续传 WavLM-Large → 两个缺失依赖齐。
2. **优先跑通 Seed-VC v1**：改 `hf_utils.py` 本地加载 XLS-R → `inference.py --checkpoint <v1> --config <xlsr_tiny>` → 用 `speakers/参考女声1.wav` 验证中文转换效果。
3. **再跑通 MeanVC**：续传 WavLM → `src/infer/infer_ref.py`（注意 `init_sv_model` 的本地化改造）。
4. **最后对照 SpeechT5**：补齐 x-vector 后复测真实说话人向量效果。
5. 中文场景确认后，按需进入 **SoVITS 系列**。