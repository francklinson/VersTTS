# VersTTS 环境与配置需求总览

> 更新：2026-10-22。本文档记录整套系统的运行环境、每个微服务的依赖与配置，
> 用于新机部署与环境重建。启动统一走 `./start_server.sh`（start / stop / status / restart 子命令）。

## 1. 硬件与基础环境

| 项 | 要求 |
|---|---|
| GPU | NVIDIA ≥8GB VRAM（推荐 RTX 4090 24GB ×8）；驱动 ≥ 590（CUDA 13.1） |
| CPU/RAM | 建议系统 RAM ≥ 256GB（AuK offload 需要 ~14GB CPU RAM 搬权重） |
| 磁盘 | 模型合计 ~200GB+，放 `/mnt/test`（不入 `.cache`） |
| Python | 主 `.venv` 为 **Python 3.11**（项目根 `.venv/`）；pyenv 3.12.13 仅临时借用于个别下载 |
| CUDA 栈 | 主 `.venv` torch **2.8.0+cu128**（见 §2 重要说明）；另有 cu13 栈 wheel 供部分服务使用 |
| 用户 | 以 `tplink` 用户运行，**勿用 sudo**；`~/.triton/cache`、`/tmp/torchinductor_*` 可能被 root 占用，代码已统一重定向缓存（§4） |

## 2. 主 .venv 依赖（Python 3.11）

- **torch 2.8.0+cu128 / torchaudio 2.8.0 / torchvision 0.23.0** —— 多个服务源码注释与 flash_attn ABI 实测确认的实际运行版本。
  ⚠️ `requirements_full.txt` 钉的 `torch==2.7.1+cu128` 是过时钉版，与 flash_attn 2.8.3 ABI 不匹配（`undefined symbol: SetDeviceEab`），**勿按文件回滚到 2.7.1**。
- transformers **4.57.3**（全局，约束 `>=4.57,<5.0`）+ `lib/transformers4`（4.51.3）+ `lib/transformers5`（5.14.1）按服务隔离注入
- flash_attn 2.8.3（2026-05-08 编译，需 torch ≥ 2.8 ABI）
- 完整清单见 `requirements_full.txt`（torch 三件套以上述实际版本为准）

### vendor 依赖目录 `lib/`
| 目录 | 内容 | 使用方 |
|---|---|---|
| transformers4 (4.51.3) | CosyVoice、PilotTTS、GPT-SoVITS |
| transformers5 (5.14.1) | OmniVoice |
| breeze_deps | qwen-tts 0.1.1 及运行时（含 3.11 ABI soxr） |
| dotstts_deps / indextts_deps / fishspeech_deps / meanvc_deps / seedvc_deps / sovits_deps / vevo_deps | 各服务 vendor 依赖 |
| auth_deps | PyJWT（CAS 认证） |
| wenet | ASR（天梯榜 WER） |

### 独立 venv（与主 .venv 隔离）
| venv | Python | torch | 服务 |
|---|---|---|---|
| `envs/YuE/.venv` | 3.12.13 | 2.10.0 | YuE2 歌曲生成（8311） |
| `envs/faster-cosyvoice/.venv` | 3.12.13 | 2.11.0 + vllm dev | Faster CosyVoice（8318，supervisor 8319） |
| `envs/sglang-omni/.venv` | 3.11 | 2.14.1+cu130 | Drama3 待部署（见 §6） |

## 3. 全局环境变量（start_server.sh 统一注入）

```
HF_HUB_OFFLINE=1 / TRANSFORMERS_OFFLINE=1     # 离线加载
HF_HOME=models/hf_cache                       # 项目内 HF 缓存
VERSTTS_CAS_ENABLED=true                      # CAS 代理验密码（https://tplogin.tp-link.com.cn）
VERSTTS_JWT_SECRET_KEY                        # 优先 env > .jwt_secret 文件 > 启动时自动生成持久化
VERSTTS_JWT_EXPIRE_MINUTES=1440
FISHSPEECH_MAX_SEQ_LEN=8192                   # KV 缓存长度；8K 峰值 ~19GB 可容 3.6GB 邻居
```

GPU 分配：所有服务启动时注入 `CUDA_VISIBLE_DEVICES / GPU_CANDIDATES / GPU_ID`，
懒加载时由 `backend/core/gpu_picker.py` 动态选最空闲卡（避开外部 vLLM 等占用）。

## 4. 缓存目录重定向（防 root 占用）

`~/.triton/cache`、`/tmp/torchinductor_<user>`、`~/.cache` 类目录可能被 root 进程建为 root 属主，
tplink 写入触发 PermissionError。以下服务代码内已统一 `setdefault` 重定向（新服务须照抄）：

```
TRITON_CACHE_DIR      → models/torch_cache/triton
TORCHINDUCTOR_CACHE_DIR → models/torch_cache/inductor
```
已应用：voxcpm / qwen3tts / dotstts / indextts / breeze（2026-10-22 补）。
fcosyvoice 另有 `FCV_DIR/.triton-cache` 专属重定向。

## 5. 微服务清单（19 个）

> 全部为 supervisor/worker 子进程隔离模式：supervisor 常驻（~0 显存），首次请求拉起 worker，
> 空闲 900s 自动卸载释放整卡。端口为 supervisor 端口。

| 服务 | 端口 | 显存需求 | transformers | 模型路径 | 特殊依赖/配置 |
|---|---|---|---|---|---|
| 主服务 | **8006** (HTTPS) | - | 4.57.3 | - | CAS+JWT 门禁；ssl/cert.pem 弱证书需 verify=False；`.jwt_secret` |
| omnivoice | 8300 | ~9GB | **5.x**(lib/transformers5) | models/OmniVoice/ | sys.path 注入 transformers5 |
| cosyvoice | 8301 | ~6GB | 4.51.3(lib/transformers4) | models/CosyVoice/ | |
| pilottts | 8302 | ~6GB | 4.51.3(lib/transformers4) | models/PilotTTS/ | |
| gptsovits | 8303 | ~10GB | 4.51.3(lib/transformers4) | models/GPT-SoVITS/ + algorithms/GPT-SoVITS/ | f5_tts 包遮蔽坑；V5 双版本 |
| fishspeech | 8304 | ~19GB(8K seq) | - | models/Fish-Speech/ | FISHSPEECH_MAX_SEQ_LEN；钉卡时防共卡 OOM |
| fireredtts3 | 8305 | ~14GB | **5.x**(主venv) | models/fireredtts/fireredtts3_{base,instruct} | 双权重不共享；懒加载互斥 |
| seedvc | 8306 | ~5GB | 4.57.3 | models/voice_conversion/models/FireKeeper--seed-vc-v1/ + wav2vec2-xls-r-300m | munch 在 lib/seedvc_deps；HF 离线化 |
| meanvc | 8307 | ~4GB | 4.57.3 | models/voice_conversion/models/ASLP-lab--MeanVC/ + wavlm(s3prl+finetune 双权重) | safetensors 版（TorchScript 被 torch2.8 拒载）；chunk_size=20 固定 |
| vevo | 8308 | 3.7GB | 4.57.3 | models/voice_conversion/models/amphion--Vevo/ + hubert_large_l18 | Amphion utils 遮蔽坑；HuBERT torchaudio 键名转换版 |
| sovits(SVC) | 8309 | ~8GB | 4.57.3 | models/sovits/<名称>/ 注册表扫描 | 训练子进程 weights_only 用 sitecustomize 解 |
| auk | 8310 | offload 峰值 17GB / 空闲 0.6GB | 4.57.3 | models/AuK/ckpts/{AuK,AuK-Flash,Qwen2.5-Omni-3B} | cpu_offload=True 硬编码（bf16 23GB 放不下 4090）；auk 包 `pip install -e --no-deps` |
| yue | 8311 | 独立venv | - | models/YuE2/{YuE2-3B,YuE2-Vae} | **envs/YuE/.venv (py3.12+torch2.10)**；不 import backend；GPU 钉 6 号卡防共卡 OOM |
| dasheng | 8312 | ~10GB | 4.57.3 | models/Dashang-AudioGen/(8.7GB safetensors, trust_remote_code) | t5+tokenizer 本地路径化；与 YuE 同卡 6 |
| voxcpm | 8313 | 6GB | 4.57.3 | models/VoxCPM/ | StaticKVCache 非线程安全 → 服务层 _infer_lock |
| dotstts | 8314 | 8GB | 4.57.3 | models/dotstts/ | 指令模式 [带指令文本] 前缀与 VoxCPM 同构 |
| qwen3tts | 8315 | 3.5GB | 4.57.3 | models/Qwen3-TTS/Qwen/Qwen3-TTS-12Hz-1___7B-Base | |
| indextts | 8316 | 3GB | 4.57.3 | models/IndexTTS/ | 子模型需绝对路径符号链接（勿相对路径） |
| breeze | 8317 | 9GB(eager 峰值7.4) | 4.57.3 | models/Breeze-TTS/{Breeze-TTS-2,breeze-tts} | lib/breeze_deps；sys.path 防仓库根 models 包遮蔽；权重**仅限非商用**；TRITON_CACHE_DIR（2026-10-22 补） |
| fcosyvoice | 8318(worker) / 8319(sup) | 整卡 ~150s 全量加载 | **独立venv** | envs/faster-cosyvoice/models/ | **envs/faster-cosyvoice/.venv (py3.12+torch2.11+vllm dev)**；返回 WAV 字节非 path；声音注册表内存易失；EngineCore 子进程遍历进程树才能找到 |

外部依赖服务：
- **AudioMOS**（端口 8002，外部 API，账号见记忆）——天梯榜质量评分；TTS 克隆场景用本地 `tcf_local.py`（CAM++/WeNet 在 models/wenet）替代参考分支。

## 6. 待部署：Drama 3（fishaudio，第 20 个服务候选）

- 模型：`fishaudio/drama-3-int4` 已下载至 `models/hf_cache/hub/models--fishaudio--drama-3-int4/`
  （35B MoE，GPTQ-int4，权重 22.1GB，引擎显存 20.8GB，GPTQ-Marlin 需 sm≥8.0）
- 运行环境：`envs/sglang-omni/.venv`（Python 3.11 + torch 2.14.1+cu130 + sglang 0.5.22，已装好）
- 启动（需 2 张空卡）：`sgl-omni serve --model-path <snap> --tts_engine.gpu 0 --tts_engine.gpu_memory_fraction 0.95 --preprocessing.gpu 1 --vocoder.gpu 1`
- 仅 triton attention backend；许可证 Fish Audio Community（非 Apache）
- ⚠️ 安装教训：会话若带 `VIRTUAL_ENV` 指向主 .venv，`uv pip install` 必须加 `--python <目标>/bin/python` 显式指定，否则装错环境

## 7. 部署检查清单（新机）

1. `git clone` 项目 + 恢复 `models/`（按 §5 表逐个放置权重，注意各服务 vendor 目录 lib/）
2. 建 `.venv`（py3.11）→ `pip install -r requirements_full.txt` → 校正 torch 三件套为 2.8.0+cu128（`--index-url https://download.pytorch.org/whl/cu128`，国内用 SJTU 镜像 `https://mirror.sjtu.edu.cn/pytorch-wheels/cu128/`，内网可用 `http://rdsource.tp-link.net/pypi/simple/` 但只有 CPU 版 torch）
3. 三个独立 venv：YuE（py3.12+torch2.10）、faster-cosyvoice（py3.12+torch2.11+vllm dev）、sglang-omni（py3.11+torch2.14，Drama3）
4. `flash_attn 2.8.3`：需与 torch 2.8 ABI 匹配的编译版
5. `.jwt_secret`：首次 `start_server.sh` 自动生成，或预置
6. CAS：内网默认启用，`VERSTTS_CAS_SERVER_URL` 可覆盖
7. `./start_server.sh status` 全绿 + 抽查 `/generate` 类接口实际出声
8. 运行时注意：外部进程（vLLM 等）占卡时动态选卡自动避开；`WORKER_PYTHON` 未设时 worker 会落到 PATH 的 pyenv 3.12 —— **手动拉起子服务必须 `export WORKER_PYTHON=$PWD/.venv/bin/python`**
