# 已下架引擎重新部署指南（2026-12-12）

## 1. Faster CosyVoice（18G；替代 → audiocosyvoice3 等同引擎 audiocpp_cosyvoice3）

**下架原因**：只有零样本克隆一种模式，功能被 audiocpp_cosyvoice3 完全覆盖
（后者 2026-12-12 新增方言/语气/语速/音量指令芯片与 instruct 模板，克隆 TCF 0.82
第一梯队、RTF 0.12）；且 vLLM 部署 17GB 显存门槛导致天梯榜长期缺席。

**删除的资产**：
- `envs/faster-cosyvoice/.venv/`（14G，uv venv，Python 3.12 + fork vLLM + flashinfer）
- `envs/faster-cosyvoice/models/`（3.1G：Fun-CosyVoice3-0.5B-2512-LLM-HF / Fun-CosyVoice3-0.5B-2512 / cosyvoice3_llm_dspark）
- `envs/faster-cosyvoice/.cache/uv/`（包缓存，2026-12-12 早前已删）

**保留的资产**（回滚不需要重装代码）：
- `envs/faster-cosyvoice/` git 仓库本体（源代码 + uv.lock，`uv sync --frozen` 可重建 venv）
- `services/fcosyvoice_service.py`（supervisor，8319 常驻 + 8319 拉起 fcv 本体 8318）
- 后端 handler（task_handlers.py handle_fcosyvoice_task）、start_server.sh start-fcosyvoice
- 前端配置（engines/index.ts fcosyvoice 条目，hidden: true 状态，去掉 hidden 即恢复）

**回滚步骤**：
```bash
cd envs/faster-cosyvoice
export UV_CACHE_DIR=$PWD/.cache/uv
uv sync --frozen          # 重建 venv（~14G，需下载）
# 模型权重（HF_ENDPOINT=https://hf-mirror.com）：
hf download yuekai/faster-cosyvoice --local-dir models   # 或按上游 README 分目录下载
./start_server.sh start-fcosyvoice
# 前端：engines/index.ts 删掉 fcosyvoice 条目的 hidden: true 后 npm run build
```

**上游**：https://github.com/yuekaizhang/faster-cosyvoice
（注意：前端 sourceUrl 写的是 yuekai/faster-cosyvoice，实际仓库为 yuekaizhang/faster-cosyvoice）

## 附：2026-12-12 同日修复（audiocpp options 归拢）

`_build_audiocpp_request` 把 spec 选项（template_name/emotion/dialect/language 等）发在
JSON 顶层，而 audio.cpp 服务端协议层只映射少数顶层字段 → 选项被静默丢弃，instruct/
情感/方言/编辑类模板全部兜底默认模板（无报错）。修复：发送前归拢进 options 子对象。
冒烟未暴露的原因：只测了 voice_clone，被丢弃的 template_name 恰好兜底同一模板。
