# VoXtream CPP 移植：乱码根因定位与长尺度 bug 修复（工作记录）

**日期**：2026-12-17 ~ 2026-12-18
**主线**：VoXtream3 全流式 TTS 的 audio.cpp C++ 移植（audiocpp-v097-build），修复生成乱码问题
**状态**：核心病灶已定位到 3 个真 bug，写入端修复已完成并编译通过；rebuild_cache 读取端待改，未部署

---

## 一、本阶段修复的完整时间线

### 第 1 轮：对拍方法修正（12-17 上午）
- **发现 python 贪心基线一直是错的**：`sample_top_k/top_p` 通过 `from ... import` 直接绑定进 `voxtream.utils.model` 命名空间，此前数个会话只 patch 了 `sampling` 模块属性——所有"python 贪心基线"实际是采样模式。正确 patch 点：`UM.sample_top_k/p`。
- 修正后 python 贪心基线首次生效：41 帧 3.2s 正常 EOS。

### 第 2 轮：注入对拍定位分叉（12-17 下午）
- 注入完美 golden codes 后：cpp frame0 完全对齐（sem=61、AR tokens 逐个相同），frame1 起分叉。
- 帧输入行分量分解：**cond 分支（b0）corr=0.61 分叉，uncond（b1）corr=0.999 完美** → 病灶在 cond 分支的 phone 行。
- （注意：当时 b1 的"分叉"后来证实是 dump 脚本 bug 造成的假象，实际 b1 也曾是好的——两个结论都记录，避免下次混淆。）

### 第 3 轮：误判与回滚（12-17 晚）
- 曾推断"python prefill 用全序列编码（call2），cpp 用 prompt-only 编码"并修改 session.cpp 的 extend 顺序 → **引入回归（frame0 都分叉）** → 已回滚并验证恢复。教训：cpp 的 prompt-only + 增量 extend 是对的。

### 第 4 轮：language 字段坑（12-17 晚）
- **今天所有对拍实验再次踩坑**：curl 请求没带 `"language":"cmn"`，中文走了英文 espeak 前端（phone_rows=224 vs python 121），cond 分支从源头错乱。
- 带 language 后：短句贪心 **3.0s 正常 EOS**（修复前 60s 跑满停滞）、采样模式 6.8s 正常（修复前 23s 爆炸）。

### 第 5 轮：三重裁决实验定位长尺度病灶（12-18 上午）★核心突破
1. **python + cpp 编码 codes 交叉实验**：把 cpp 自然编码的 codes 喂给 python 生成 → ASR sim=**0.867 完全可懂**（"这是刘氏语音合成的一次完整测试"）→ **cpp Mimi 编码器彻底洗清**，深层 RVQ 精度差异无害。
2. **长文本贪心对照**：python 228 帧 18.2s 正常结束；cpp 1084 帧跑满 max_seq、**78% 帧 pred_shift=0 停滞** → 长尺度行为崩溃实锤（短句正常是因为没跨窗口）。
3. **长文本 + 注入完美 codes 贪心**：cpp 依然 1268 帧崩溃 → **bug 确凿在 cpp 生成回路内部，与编码噪声无关**。

## 二、定位到的三个真 bug（stacks.cpp）

| # | bug | 影响 | 状态 |
|---|-----|------|------|
| 1 | `gen_inputs_` 布局错位：写入按 [b0行,b1行] 交错追加，读取按分支主序 `b*gen_frames*hidden` 寻址 | uncond 分支读到 cond 的历史帧，CFG 混合被污染——乱码直接来源 | **写入端已修**（改为分支主序），编译通过 |
| 2 | `tail_inputs_` 只声明、只读取、**从未写入** | KV 窗口滚动后已生成上下文全部丢失（"失忆"） | **写入端已补**（交错布局 + tail_limit 修剪），编译通过 |
| 3 | `rebuild_cache()` 簿记不一致：改写 `prompt_inputs_` 但 `frames_saved_`/`gen_inputs_`/`generated_` 未同步；`pos_offset_` 在 reset 后计算错误 | 窗口滚动后全窗口重跑的行数/位置全乱 | **未修**——读取端还是旧代码，与新写入布局不匹配，**当前代码不可部署** |

修复方案（含行号、布局图、推荐"截断重跑窗口 + overflow_ 计数器"方案、回归顺序）已完整写入记忆 `verstts-voxtream-lang-field-fix.md`。

## 三、验证状态一览

| 验证项 | 结果 |
|--------|------|
| Speaker encoder | ✅ corr=0.999999（此前会话，10 bug） |
| G2P 音素行 | ✅ 32/32 一致（此前会话） |
| 响度归一化（BS.1770） | ✅ codes 一致率 0%→98.9%（此前会话） |
| Mimi 编码器 | ✅ 交叉实验 ASR 0.867 |
| 短句贪心 | ✅ 3.0s 正常 EOS；注入 trace frame0-2 对齐 |
| 短句采样 | ⚠️ 6.8s 正常时长，ASR 0.13-0.16（受 bug1/2 影响） |
| 长句贪心 | ❌ 1084 帧崩溃（78% 停滞）——bug1/2/3 所致 |
| 长句采样 | ❌ ASR 0.081 |

## 四、剩余工作（按序）

1. **rebuild_cache 读取端改造**（方案在记忆里）：改为截断 gen_inputs_ 头部 + overflow_ 补偿，或至少让读取端匹配新交错布局
2. 三级回归：短句贪心（3.0s EOS + frame0-2 对齐）→ 长句贪心（~228 帧）→ 6 seed 采样 ASR（≥0.6）
3. 清理调试开关：VOXT_PE_DUMP / VOXT_FI_DUMP / VOXTREAM_INJECT_CODES / TRACE / DUMP_FRAMES / DUMP_CODES / DUMP_SPK / DUMP_DECODE / DUMP_MOG / phoneonly 无条件 dump（必删）；保留 VOXTREAM_GREEDY
4. 两树同步 → 部署 audiocpp-test（mv 原子替换）→ 三语言冒烟
5. 提交（dev 树的 acemusic 无关改动分开提交）
6. 清理 /tmp/vx（3.4M 脚本+golden）与 /tmp/vx_runtime（133M 布局）；恢复主服务 8390 正常

## 五、方法学教训（跨会话沉淀）

1. **对拍请求必须带 language 字段**——12-14 与 12-17 两次踩坑
2. **python patch 点要看 from-import 绑定**（sampling→utils.model；prompt→generator）
3. **服务器 /tmp 重启即清空**——对拍脚本必须可一键重建
4. **audiocpp server 启动**：/tmp 浅相对路径布局秒起，build 树深路径卡死；必须 CUDA_VISIBLE_DEVICES 指卡（config device 字段不生效）
5. **static ofstream dump 防御式写**：vector 可能为空 → .data() nullptr → SIGSEGV 静默杀进程
6. **长上下文失效模式**：本人在超长会话中反复出现"对不存在路径的重复工具调用"（已 4 次），一旦发现立即停手存档换会话

## 六、关键文件索引

- cpp 源码：`audiocpp-v097-build/src/community_models/voxtream/{stacks,session,phone_former,speaker_encoder}.cpp`（dev 树 `audio.cpp-src/...` 同步）
- golden 对拍脚本：`/tmp/vx/golden/py_full_dump.py`（可重建全部 golden：codes/phone_emb/帧输入/trace，约 3 分钟）
- 交叉实验脚本：`/tmp/vx/golden/py_cross_codes.py`
- 测试 server 布局：`/tmp/vx_runtime/`（bin/server_8399.json/logs）
- ASR 评测：voice_mos venv + `wenet.load_model('models/wenet')`，结果取 `.text`；评测脚本 `/tmp/vx/wer_eval.py`
- 详细记忆：`verstts-voxtream-lang-field-fix.md`（bug 分析 + rebuild 修复方案）、`verstts-voxtream-g2p-fixes.md`（前六会话）
