# Hojo CPP 移植工作交接文档

> 2026-12-18 · 本会话停止适配工作，此文档为唯一交接入口。
> 前置背景见记忆文件 `verstts-hojo-loop-parity.md` 与 `verstts-hojo-cpp-port-progress.md`。

## 一、项目状态总览

Hojo-TTS-Light V2 从 Python/ONNX 栈（8328 微服务）移植到 audio.cpp ggml 纯 CPU 实现。

| 阶段 | 状态 | 提交 |
|---|---|---|
| P0 组件对拍（DiT/Speaker/VAE/LM） | ✅ 全绿 | 02d19e7 等 |
| P0 精度收口（bf16 RNE 对齐） | ✅ 逐位一致 | 见 convert_hojo_gguf.py |
| P1 session 端到端组装 | ✅ 跑通 | a93ac5c |
| 性能优化两轮 | ✅ 135s→8.65s（0.30x realtime） | 0b36fc8, e213d00 |
| P2 部署上线（8391 实例） | ❌ 未开始 | — |
| P3 下线 8328 Python 栈 | ❌ 未开始 | — |

**验收核心结论（不要推翻）**：AR 闭环是混沌系统，跨实现逐帧对拍数学上不可达
（Python 自身注入 1e-6 扰动 32 帧后 corr 崩到 -0.17）。
**P2 验收标准必须是统计等价**：同 seed 生成音频对比听感/频谱/AudioMOS，
不做逐帧 corr。组件级对拍用 HOJO_USE_GOLDEN_LATENT / HOJO_USE_GOLDEN_PREV 开关。

## 二、代码位置

- 运行时：`audio.cpp-src/src/community_models/hojo/`（vae_runtime / speaker_encoder / session）
- 头文件：`audio.cpp-src/include/engine/community_models/hojo/session.h`
- 对拍工具：`audio.cpp-src/tools/community_models/hojo_session_compare.cpp`、`hojo_vae_compare.cpp`、`hojo_loop_compare.cpp`
- 转换器：`audio.cpp-src/tools/models/convert_hojo_gguf.py`（含 RNE bf16 舍入，勿改回掩码截断）
- GGUF 权重：`audiocpp-test/hojo_gguf/`（项目内路径，非 /mnt/test/scripts/VersTTS/ 层）
- 构建：`audio.cpp-src/build/acemusic`，`make hojo_session_compare`；OMP_NUM_THREADS=32
- tokenizer：`models/Hojo-TTS-Light-V2/tokenizer/tokenizer.model`（sentencepiece 静态库已链接）

### 对拍命令模板（从 build/acemusic 起）

```bash
export OMP_NUM_THREADS=32
./bin/hojo_vae_compare ../../../audiocpp-test/hojo_gguf/hojo-vae.gguf <wav24k.f32> <golden_dir>
./bin/hojo_session_compare ../../../audiocpp-test/hojo_gguf <tokenizer.model> <golden_dir>
```

注意相对路径是 **3 级** 上溯到 VersTTS/VersTTS；此前多次写错 4 级。

## 三、已验证的性能数据（2026-12-18）

- 端到端 2.56s 音频：wall 8.65s = encode_mu 4.9s + speaker 2.6s + AR loop ~1.5s
- Python 生产版基准：2.37s（37 帧，76 it/s）——CPP 还差约 3.6x
- 剩余热点：encode_mu 的 RU 块内存带宽（`auto h = x` 每层 106MB 拷贝）、
  speaker 的 ECAPA Res2 主干。两者要再快需转 ggml 图计算（结构性工程，未做）

## 四、性能优化的关键教训（复用时必读）

1. **并行不得改变浮点累加顺序**。transpose conv 的 gather 重写因重排加法顺序导致
   decode chunk corr 崩到 0.43；正确做法是按输出通道并行、通道内保持原求和顺序，
   可做到逐位一致（maxdiff 4e-9 不变）。
2. **热点反直觉**：encode_mu 中最大的不是 conv 而是 snake 激活的 `sin()` 调用
   （288000×92 次/块），按通道并行后大降。定位手段：perf 无权限（0 字节 data），
   用手工逐层计时二分。
3. 同理 pointwise/depthwise 展开只带来边际收益（~0.4s），先测再优化。

## 五、P2 待办清单（下一会话直接执行）

1. 注册 model_spec：参照 small_tts 在 `model_specs/` 加 hojo.json，
   CMakeLists 已含 session.cpp（无需动）；确认 `MODEL_SET=full` + `DEPLOYMENT_BUILD` 构建
2. 服务端接入：backend/task_handlers.py 的 hojo 条目指向 CPP 实例（8391 端口建议），
   参照 [[verstts-smalltts-frontend-integration]] 的 small_tts 接入模式
3. 前端：frontend-vue/src/engines/index.ts 配置驱动加引擎页；
   新 handler 需 restart-main
4. 验收：统计等价对比（同 seed 10 条文本 × 3 参考音色，频谱图 + AudioMOS 8002 链路）
5. 通过后 P3：下线 8328（另一会话拉起的 services/hojo_service.py，停它需协调），
   删 1.7GB envs/hojo-tts venv

## 六、会话操作纪律（血泪教训，接手者必守）

- **写文件前先 `ls` 验证目标目录**。本会话路径幻觉复发，在 /mnt/test/scripts/ 下
  产生了 6 个 `*placeholder*` 垃圾文件（含 19MB 误编译 ELF），已全部清理。
- **提交前必看 `git diff --cached --stat`**。本会话 `git add -A` 误卷入并行会话
  7574 行 voxtream 下架改动，靠 `reset --soft` 拆分挽救。
- 改 C++ 代码用 Edit 工具精确锚点，不用 python 正则拼字符串（曾留下多余括号）。
- /tmp 的 golden 目录（/tmp/hojo_golden）已删除，重建约需 10 分钟（跑 Python 侧 dump）。

## 七、资源清理记录（本次已执行）

- [x] /tmp/hojo_golden（3.4MB golden 对拍数据）已删
- [x] /tmp/hojo_session_out.f32（听感验收音频）已删——如需重验先跑 session_compare
- [x] /tmp/hojo_perf.data（0 字节）已删
- [x] 6 个路径幻觉占位文件已删（含仓库内 1 个断链符号链接）
- [x] 无残留 hojo_*_compare 进程；内存 available 468GB
- [ ] **保留**：8328 hojo_service.py（并行会话管理的生产服务，本会话不动）
- [ ] **保留**：audiocpp-test/hojo_gguf/ 权重与 models/Hojo-TTS-Light-V2/（P2 必需）
- [ ] **保留**：构建产物 build/acemusic/bin/hojo_*（P2 回归必需）

工作区剩余的 M 文件（services.py / simulst_stream.py / task_handlers.py /
start_server.sh / docs/unified_cluster_management_design.md）属于**统一集群管理
并行会话**，与 hojo 无关，未动。
