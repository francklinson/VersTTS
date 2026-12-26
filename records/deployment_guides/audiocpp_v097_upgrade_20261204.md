# audio.cpp v0.9.4 → v0.9.7 升级部署记录（2026-12-04）

## 升级范围

上游 141 个提交（v0.9.5..v0.9.7），构建基于 `e220d21`（v0.9.7-57-g，2026-12-04 上游 HEAD）。

### 新增 TTS 方案（本次接入 4 个）

| 引擎 key | family | 权重 | 语言 | 验证 |
|---|---|---|---|---|
| `audiocpp_voxmel` | `voxmel_tts` | VoxMel-TTS-GGUF/voxmel-tts-0.6b-q8_0.gguf (0.97G) | zh/en | ✓ 合成+克隆 |
| `audiocpp_m5` | `m5_tts` | M5-TTS-GGUF/m5-tts-50m-voiceclone-q8_0.gguf (0.9G) | zh/yue/zh-Sichuan/en/de/fr/ja/ko | ✓ 中文克隆 |
| `audiocpp_tinyvoca` | `tiny_voca` | tiny-voca-GGUF/tiny-voca-orig.gguf (24M) | en only | ✓ |
| `audiocpp_kitten2mini` | `kitten_tts` | KittenTTS-GGUF/kitten-tts-2-mini-f32.gg38 (0.4G) | 内置音色 | ✓ |

### 新增歌声方案（权重需手工转换，转换中）

| 引擎 key | family | 状态 |
|---|---|---|
| `audiocpp_soulxsvs` | `soulx_singer` | 上游未发布预转换 GGUF，需 model.pt + convert 脚本转换；SVS 需音素对齐元数据（门槛高，暂不开放前端） |
| `audiocpp_soulxsvc` | `soulx_singer` | SVC（歌声转换）同样需转换 model-svc.pt + whisper-base + rmvpe |

### 本次未接入（非 TTS/VC 范畴或实验性）

- Fluid Speech Pro / GigaAM-v4 / Granite Speech 5.0（ASR）
- Voice Isolator（s2s 语音隔离）、Dettato/ROSVOT（MIDI 转录）
- Foundation-1（乐器采样生成，实验性）
- TalkingHead/DITTO（数字人，Apple Silicon 向）
- Kale-TTS、Libra、Phonon 新语言包等社区模型

## 关键变更适配

1. **task 枚举扩展**：`music` 成为 `gen` 的正式别名（`task_vocabulary.cpp`），`svc`/`midi` 成为一等 task。
   server 启动配置校验仍只认主枚举——**soulx_svs 条目 task 必须写 `gen` 不能写 `music`**（写 music 启动直接失败）。
2. **voice_ref 支持 inline base64**（`{"type":"base64","data":"..."}`，≤5MiB）——未来前端可免落盘直传参考音频。
3. **duration_sec 顶层字段转发修复**（#1453）。
4. **配置 schema 纯增量**：新增可选 `models_root`/`device_name`（按名选卡），旧 server_full.json 兼容。

## 构建要点（踩坑复现）

- 全新 configure 默认 `AUDIOCPP_BUILD_NATIVE_MODEL_MANAGER=OFF` → server_full.json 的 `ui_management: true` 启动即失败。
  必须按 [[verstts-audiocpp-rebuild-flags]] 的完整 configure 命令带 `-DAUDIOCPP_BUILD_NATIVE_MODEL_MANAGER=ON -DAUDIOCPP_USE_SYSTEM_OPENSSL=ON -DAUDIOCPP_DEPLOYMENT_BUILD=ON`。
- PilotTTS 本地补丁（audiocpp_v097_local_patches.diff：CMakeLists 注册 + earshot_vad GCC12 编译参数 + pilot_tts 源文件全套）在编译前已打入树中。
- 替换运行中二进制用 `install + mv`（Text file busy）。

## 下载坑

- **tiny-voca 权重不在主仓库**：在 `n4ze3m/tiny-voca`（作者仓库），路径 `gguf/tiny-voco-orig.gguf`。
- **KittenTTS2 Mini 无 Q8**：主仓库只有 `kitten-tts-2-mini-f32.gguf`；且该 GGUF 内嵌 spec family 是 **`kitten_tts` 不是 `kitten_tts2`**（server 配置和后端 FAMILY_MAP 都要用 kitten_tts）。
- **SoulX-Singer 无预转换 GGUF**：上游只发布 torch 权重（model.pt/model-svc.pt），转换需要源码仓库 phone_set.json + whisper-base + rmvpe.pt + audiocpp_gguf 工具 + torch/safetensors 环境。
- aria2 多线程下载 hf-mirror 的 Xet 桥偶发 SSL 握手失败（M5 97% 处断），重跑断点续传即可。

## 部署后状态

- 8390：45 模型（39 → 45），v0.9.7 e220d21，ui_management 正常
- 主服务与前端已重启，新引擎页已上线（4 TTS + SoulX-SVC 特殊视图）
- 回归验证：kitten2 / RVC / PilotTTS / voxcpm2 全通过
- 完整链路冒烟（/tasks/submit）：待 SMOKE_PASSWORD 跑 scripts/smoke_test_audiocpp.py（新增 4 TTS）+ smoke_test_audiocpp_tasks.py（新增 soulxsvc）
