# VC 模型与代码清单

> 更新时间：2026-09-06（以本机实际目录核对为准）
> 相关文档：《voice-conversion-research.md》《VC 交接清单与待办.md》

模型权重统一放在：
```
/mnt/test/scripts/VersTTS/VersTTS/models/voice_conversion/
```
（ModelScope SDK 用 `cache_dir=` 指向此目录，绕过系统 `/home/tplink/.cache/modelscope` 的 root 权限坑）

---

## 一、源码（用户已下载，全部就位）

| 源码 | 位置 | 版本/说明 |
|---|---|---|
| **Seed-VC**（Plachtaa/seed-vc） | `archive/seed-vc/`（约 47MB，含 git log 2 commits） | 最新 master。含 `app_vc.py`、`inference.py`、`inference_v2.py`、`seed_vc_wrapper.py`、`modules/`、`configs/` |
| **MeanVC**（ASLP-lab/MeanVC） | `archive/extracted/MeanVC-main/`（zip 解压） | 完整，推理入口 `src/infer/infer_ref.py` |
| **SpeechT5**（microsoft/SpeechT5） | `archive/extracted/SpeechT5-main/`（zip 解压） | fairseq 训练版；**推理走 transformers**（`SpeechT5ForSpeechToSpeech`），直接用已下权重，不需要原仓库代码 |

> 备注：Seed-VC 官方仓库默认 `inference.py` / `inference_v2.py` 指向 **v2**（whisper 内容编码器），但本机下载的是 **v1**（XLS-R）。已有仓库自带 `config_dit_mel_seed_uvit_xlsr_tiny.yml` 与 v1 权重精确匹配，推理时必须显式 `--checkpoint <本地v1权重> --config <…/config_dit_mel_seed_uvit_xlsr_tiny.yml>`。
> 另：仓库里有一份 `seed_vc_wrapper.py`（22KB，比官方干净），但写死 v2 路径，需小改指向 v1。

---

## 二、模型权重（ModelScope 下载，已就位）

### Seed-VC v1（`FireKeeper/seed-vc-v1`，约 250M）

| 文件 | 实际路径 | 大小 | 说明 |
|---|---|---|---|
| 主模型 | `models/FireKeeper--seed-vc-v1/snapshots/master/Plachta/Seed-VC/DiT_uvit_tat_xlsr_ema.pth` | 136M | **v1 DiT 主模型**（与 v1 config 精确匹配） |
| 声码器 | `…/FunAudioLLM/CosyVoice-300M/hift.pt` | 79M | CosyVoice-HiFiGAN |
| 说话人提取 | `…/funasr/campplus/campplus_cn_common.bin` | 27M | CAM++（192d，中文特训） |

对应官方 v1 config：`archive/seed-vc/configs/presets/config_dit_mel_seed_uvit_xlsr_tiny.yml`
`pretrained_model: "DiT_uvit_tat_xlsr_ema.pth"` ✅ 与权重文件名一致。

### MeanVC（`ASLP-lab/MeanVC`，约 240M）

| 文件 | 实际路径 | 大小 | 说明 |
|---|---|---|---|
| ASR 内容特征 | `models/ASLP-lab--MeanVC/snapshots/master/fastu2++.pt` | 88M | 内容编码器（funasr 系） |
| 扩散模型 | `…/model_200ms.safetensors` | 54M | 主模型（200ms 分块） |
| 扩散模型（备份格式） | `…/meanvc_200ms.pt` | 54M | 同上，pt 格式 |
| 声码器 | `…/vocos.pt` | 32M | Vocos |

对应官方 config：`…/config.json`（sd 分块 120ms/200ms/40ms 配置在仓库多份 config 中）。

### SpeechT5-VC（`microsoft/speecht5_vc`，约 670M）

| 文件 | 实际路径 | 大小 | 说明 |
|---|---|---|---|
| 主模型 | `models/microsoft--speecht5_vc/snapshots/master/pytorch_model.bin` | 592M | 标准 HF 权重，`SpeechT5ForSpeechToSpeech` 直接加载 |
| 声码器 | `models/microsoft--speecht5_hifigan/snapshots/master/pytorch_model.bin` | 49M | `SpeechT5HifiGan` |

> 依赖 `cmu-arctic-xvectors` / `speecht5_speaker_xvectors`：`models/` 下已有对应的 snapshot 目录骨架，但**实际 x-vector 文件尚未下载**（见《VC 交接清单与待办.md》）。

### 说话人模型（需求侧顺带下载）

| 模型 | 实际路径 | 大小 | 说明 |
|---|---|---|---|
| CAM++（iic 官方） | `models/iic--speech_campplus_sv_zh-cn_16k-common/snapshots/master/campplus_cn_common.bin` | 27M | 192d 中文说话人向量，**Seed-VC 可直接用** |
| CAM++（mscope_cache 副本） | `mscope_cache/models/iic--speech_campplus_sv_zh-cn_16k-common/…/campplus_cn_common.bin` | 27M | 冗余副本 |
| speaker x-vector 系 | `models/` 下 `*xvector*` 目录 | — | **仅骨架，文件未下** |

---

## 三、唯一缺口 ⚠️

| 缺口 | 路径 | 说明 |
|---|---|---|
| **WavLM-Large（MeanVC 说话人模型）** | `mscope_extra/models/microsoft--wavlm-large/snapshots/master/pytorch_model.bin.incomplete`（524M，`.incomplete` 标记） | 下载中断未完成。MeanVC 的 `init_sv_model('wavlm_large', …)` 内部走 `torch.hub.load('s3prl/s3prl', 'wavlm_large')`（被墙的 GitHub/HF），官方更要求 `wavlm_large_finetune.pth`（Google Drive，不可达） |

> 注意：`model_200ms.safetensors` + `meanvc_200ms.pt` 是 MeanVC 主模型**两种格式的同一份权重**（各 54M），不是两份不同内容。

---

## 四、内容编码器 / 外部依赖（待补或已查明）

| 依赖 | 用途 | 可获取性 |
|---|---|---|
| **`facebook/wav2vec2-xls-r-300m`**（1.27G） | Seed-VC v1 内容编码器（v1 唯一外部依赖） | ✅ **ModelScope 有官方镜像**，需下载 |
| `microsoft/wavlm-large`（~1.2G） | MeanVC 说话人特征提取器 | ⚠️ ModelScope 有（`microsoft/wavlm-large`），当前下载不完整，需**续传** |
| `campplus`（funasr 版） | Seed-VC 说话人提取 | ✅ seed-vc 代码自带 + iic 官方已下载 |
| `wavlm_large_finetune.pth` | MeanVC 官方要求的微调说话人模型 | ❌ Google Drive 不可达，需找 ModelScope 镜像或替代 |

---

## 五、参考音频（现成可用）

`/mnt/test/scripts/VersTTS/VersTTS/speakers/` 下 11 个，可直接作为 Seed-VC/MeanVC 的目标音色参考：

| 文件 | 说明 |
|---|---|
| `speaker_1778225851_男声1.wav`（48kHz 12s）、`speaker_1784433408_参考男声1.wav` | 男声 |
| `speaker_1778305781_女声1.wav`（24kHz 6.9s）、`speaker_1784433423_参考女声1.wav` | 女声 |
| `speaker_1784447326_小孩哥1.wav` … `_小孩哥5.wav`、`_小孩姐1.wav` | 小孩（5 男 1 女） |
| `speaker_1784508253_444.wav`、`speakers_db.json` | 其他 / 说话人库索引 |

---

## 六、目录结构速览

```
models/voice_conversion/
├── models/
│   ├── FireKeeper--seed-vc-v1/            # Seed-VC v1 权重（DiT + hift + campplus）
│   ├── ASLP-lab--MeanVC/                  # MeanVC 权重（fastu2++/diffusion/vocos）
│   ├── microsoft--speecht5_vc/            # SpeechT5-VC 主模型
│   ├── microsoft--speecht5_hifigan/       # SpeechT5 声码器
│   ├── iic--speech_campplus_sv_zh-cn_16k-common/   # CAM++ 说话人模型
│   ├── *.cmu-arctic-xvectors / *speaker_xvectors/  # x-vector 骨架（未下文件）
│   └── ...
├── mscope_cache/                          # 早期 cache_dir（部分冗余）
├── mscope_extra/                          # 补充下载
│   └── models/microsoft--wavlm-large/     # ⚠️ incomplete
└── archive/（实际在 VersTTS/archive/ 下）
    ├── seed-vc/                           # Seed-VC 源码
    └── extracted/{MeanVC-main, SpeechT5-main}/   # MeanVC / SpeechT5 源码
```