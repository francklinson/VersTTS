# 已下架 Python 引擎重新部署指南（2026-11-15）

以下 6 个 Python 版引擎已下架（前端 hidden + 权重删除），由 audio.cpp 同源 CPP 版替代。
后端代码（services/*_service.py、handler、start_server.sh 启停函数）**全部保留**，随时可回滚。

下载统一走 hf-mirror.com（直连 GitHub/HF 被重置）：`export HF_ENDPOINT=https://hf-mirror.com`

---

## 1. AuK（24G 权重；CPP 替代 → 引擎卡 audiocpp_auk）

**权重**：`models/AuK/`（ckpts/AuK 6.3G + ckpts/AuK-Flash 6.3G + ckpts/Qwen2.5-Omni-3B 12G）
**代码**：`models/AuK/src`（auk 包，`pip install -e models/AuK --no-deps` 装进 .venv，torch 2.8 实测兼容）
**下载命令**：
```bash
hf download tencent/AuK        --local-dir models/AuK/ckpts/AuK
hf download tencent/AuK-Flash  --local-dir models/AuK/ckpts/AuK-Flash
hf download Qwen/Qwen2.5-Omni-3B --local-dir models/AuK/ckpts/Qwen2.5-Omni-3B
# ModelScope 备选：modelscope download --model Tencent-Hunyuan/AuK ...
# 代码仓：github auk-project/AuK（src/ 与 docs/COOKBOOK.md 需要保留）
```
**部署**：start_server.sh `start-auk`（8018 微服务，19 模式，audio 字段是服务器路径非文件上传，instruction_params 为 JSON 字符串）

## 2. FireRedTTS3（20G 权重；CPP 替代 → audiocpp_firered3 / audioccpp_firered）

**权重**：`models/fireredtts/`（fireredtts3_base 8.0G + fireredtts3_instruct 7.9G + redae 3.6G + campp 29M + text_tokenizer 14M）
**代码**：`algorithms/FireRedTTS3/`（已入库不删）
**下载命令**：
```bash
hf download FireRedTeam/FireRedTTS3 --local-dir models/fireredtts/
# FastText 语言识别（可选）：curl -L -o algorithms/FireRedTTS3/fireredtts3/utils/llm_tn/models/lid.176.ftz \
#   https://dl.fbaipunct-files/supervised-models/lid.176.ftz
```
**部署**：start_server.sh `start-fireredtts3`（8012，需要 lib/transformers5 的 transformers 5.x；懒加载互斥，Base/Instruct 按模式切换）

## 3. Qwen3-TTS（18G 权重；CPP 替代 → audiocpp_qwen3）

**权重**：`models/Qwen3-TTS/Qwen/`（0.6B Base/CustomVoice 各 2.4G + 1.7B Base/CustomVoice/VoiceDesign 各 4.3G + Tokenizer 651M）
**下载命令**：
```bash
hf download Qwen/Qwen3-TTS-12Hz-0.6B-Base         --local-dir "models/Qwen3-TTS/Qwen/Qwen3-TTS-12Hz-0___6B-Base"
hf download Qwen/Qwen3-TTS-12Hz-0.6B-CustomVoice  --local-dir "models/Qwen3-TTS/Qwen/Qwen3-TTS-12Hz-0___6B-CustomVoice"
hf download Qwen/Qwen3-TTS-12Hz-1.7B-Base         --local-dir "models/Qwen3-TTS/Qwen/Qwen3-TTS-12Hz-1___7B-Base"
hf download Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice  --local-dir "models/Qwen3-TTS/Qwen/Qwen3-TTS-12Hz-1___7B-CustomVoice"
hf download Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign  --local-dir "models/Qwen3-TTS/Qwen/Qwen3-TTS-12Hz-1___7B-VoiceDesign"
hf download Qwen/Qwen3-TTS-Tokenizer-12Hz        --local-dir "models/Qwen3-TTS/Qwen/Qwen3-TTS-Tokenizer-12Hz"
# 注意目录名中 `.` 在下载时变成 `___`，是 HF hub 本地目录安全字符替换
```
**部署**：start_server.sh `start-qwen3tts`（需要 lib/transformers4 的 transformers 4.51.3 钉死版；torch_cache 重定向已在服务脚本处理）

## 4. CosyVoice（9.1G 权重；CPP 替代 → audiocpp_cosyvoice3）

**权重**：`models/CosyVoice/Fun-CosyVoice3-0.5B/`（9.1G，含 flow.pt/llm.pt/hift.pt 等）
**代码**：`algorithms/CosyVoice/`（已入库不删）
**下载命令**：
```bash
hf download FunAudioLLM/Fun-CosyVoice3-0.5B-2512 --local-dir models/CosyVoice/Fun-CosyVoice3-0.5B
# ModelScope 备选（服务里兜底逻辑用的 repo id）：FunAudioLLM/Fun-CosyVoice3-0.5B-2512
```
**部署**：start_server.sh `start-cosyvoice`（主 .venv 直接用）

## 5. Breeze TTS 2（7.2G 权重；CPP 替代 → audiocpp_breeze）

**权重**：`models/Breeze-TTS/Breeze-TTS-2/`（7.2G，含 audio_tokenizer/）
**代码**：`models/Breeze-TTS/breeze-tts/`（推理代码，breeze_infer + models 包）
**下载命令**：
```bash
hf download BreezeBlue/breeze-tts-2 --local-dir models/Breeze-TTS/Breeze-TTS-2
# 代码仓：github breezeblue-ai/breeze-tts → models/Breeze-TTS/breeze-tts/
```
**部署**：start_server.sh `start-breeze`（8317；qwen-tts 依赖装在 lib/breeze_deps 已保留；⚠️ 权重仅限非商用）

## 6. Ming-3.0-TTS（2.8G 权重；CPP 替代随机赛道 → audiocpp_ming3）

**权重**：`models/Ming-3.0-tts-0.5B/`（2.8G，含 campplus.onnx）
**代码**：`envs/Ming-3.0-tts/`（独立 venv 已保留不删）
**下载命令**：
```bash
hf download inclusionAI/Ming-3.0-tts-0.5B --local-dir models/Ming-3.0-tts-0.5B
# 代码仓：github inclusionAI/Ming-3.0-tts → envs/Ming-3.0-tts/
```
**部署**：start_server.sh `start-mingtts`（8323；独立 venv py3.11 + torch 2.6.0 + pynini 2.1.6）
**注意**：克隆赛道 CPP 版 TCF 退化（0.59 vs 0.71），若需回滚克隆质量，只需恢复此权重并 `start-mingtts`

---

## 回滚步骤（通用）

1. 按上表下载权重到指定目录
2. `./start_server.sh start-<engine>`（服务代码/handler/启停函数均未删除）
3. `frontend-vue/src/engines/index.ts` 去掉对应 `hidden: true`
4. `npm run build`（--cache /tmp）

## 不删的共享依赖

- `lib/`（transformers4/transformers5/breeze_deps/meanvc_deps 等）全部保留
- `algorithms/`（FireRedTTS3/CosyVoice 代码）保留
- `envs/`（Ming 独立 venv 等）保留
- `models/fireredtts/campp/campplus_voxceleb.bin` 等小文件随 fireredtts 目录整体删除，回滚时随主权重一起下载

---

# 追加下架（2026-12-05）

## 7. Drama 3（19G 权重；CPP 替代 → audiocpp_drama3）

**下架原因**：天梯榜从未成功参赛（两卡 ≥20GB+8GB 门槛，历次评测全失败）；CPP 版 audiocpp_drama3 已可用。
**权重**：`models/hf_cache/hub/models--fishaudio--drama-3-int4/`（19G，HF hub 缓存格式，snapshot a6f588691a）
**环境**：`envs/sglang-omni/`（13G 独立 venv，与 Higgs 共用，本次一并删除）
**下载命令**：
```bash
export HF_ENDPOINT=https://hf-mirror.com
hf download fishaudio/drama-3-int4 --cache-dir models/hf_cache
```
**部署**：start_server.sh `start-drama3`（8320/8321 supervisor，SGLang-Omni 服务化）
**回滚**：重建 envs/sglang-omni venv（drama3_service.py 头部注释有依赖清单）→ 恢复权重 → `start-drama3` → 前端去掉 hidden

## 8. Higgs TTS 3（9.5G 权重；CPP 替代 → audiocpp_higgs）

**下架原因**：从未参赛；Boson 非商用许可；冷启动 ~13 分钟（triton autotune + CUDA graph）运维成本高。
**权重**：`models/Higgs-TTS-3/`（higgs-tts-3-4b 8.7G + higgs-audio-v2-tokenizer 769M）
**下载命令**：
```bash
export HF_ENDPOINT=https://hf-mirror.com
hf download bosonai/Higgs-TTS-3-4B --local-dir models/Higgs-TTS-3/higgs-tts-3-4b
hf download bosonai/higgs-audio-v2-tokenizer --local-dir models/Higgs-TTS-3/higgs-audio-v2-tokenizer
```
**部署**：start_server.sh `start-higgs`（8324/8325，与 drama3 共用 envs/sglang-omni venv）
**回滚**：同 Drama 3（先重建 sglang-omni venv）
