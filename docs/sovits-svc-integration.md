# so-vits-svc 4.1-Stable 集成文档（歌声转换 + 在线训练）

独立微服务 `sovits_service.py`（端口 **8017**），基于 so-vits-svc 4.1-Stable
（兼容 4.0 模型格式）。与 Seed-VC/MeanVC/Vevo 的「零样本音声转换」不同，
so-vits-svc 的音色来自**训练好的模型本身**——因此本项目同时集成了完整的
**训练流水线**（上传干声 → 预处理 → 训练 → 自动注册为可推理模型）。

## 与其他 VC 引擎的差异

| | Seed-VC / MeanVC / Vevo | so-vits-svc |
|---|---|---|
| 音色来源 | 参考音频（零样本） | 训练好的模型 |
| 是否需训练 | 否 | **是**（内置训练功能） |
| 强项 | 快速、任意目标音色 | 歌声转换（SVC），44.1kHz，音色高度还原 |
| 输出采样率 | 22~44kHz | 44.1kHz |
| 附加能力 | — | 浅层扩散提音质、特征检索索引（未集成） |

## 架构

```
前端 frontend/pages/sovits.html（转换/训练双页签）
  │  /tts/sovits/*（鉴权由全局 JWT 中间件把守）
  ▼
主服务 backend/routers/tts/sovits.py（代理/校验）
  │  转换单条走任务队列：/tasks/submit model=sovits
  │  训练直接透传（训练是长跑后台任务，有自己的状态机）
  ▼
微服务 sovits_service.py:8017
  ├─ 推理：/convert /models /model/status /model/unload（懒加载+LRU+空闲卸载）
  └─ 训练：/train/start /train/stop /train/resume /train/status /train/datasets
        └─ subprocess 流水线（上游 so-vits-svc 根目录内执行）
```

- 上游代码：`archive/extracted/so-vits-svc/`（整合包解压精简，删除 webui/
  flask/onnx/colab 等；`pretrain` 是指向 `models/sovits/pretrain` 的符号链接，
  因为上游写死相对路径 `pretrain/...`）
- 依赖：`lib/sovits_deps/`（fairseq 0.12.2 已打 6 补丁，详见该目录 README）
- 权重：`models/sovits/pretrain/`（contentvec/rmvpe/fcpe/nsf_hifigan）、
  `models/sovits/pre_trained_model/`（G_0/D_0 底模 + 扩散底模）

## 训练流水线（/train/start）

服务内置状态机（idle → preprocessing → training → [training_diffusion] →
done/failed），全部步骤在后台线程执行，前端轮询 `/train/status`：

1. **prepare_dataset**：`models/sovits/datasets/<训练名>/<说话人>/` 下任意
   常见格式音频 → 44.1kHz 单声道 wav → 拷入上游 `dataset/44k/`
2. **resample**：上游 `resample.py` 规范化（静音裁剪 + 峰值归一化，幂等）
3. **preprocess_flist_config**：渲染 `configs/config.json`（自动生成说话人
   字典 spk、vec768l12 编码器维度；注意上游只 open 不 makedirs，服务先建
   `filelists/` 目录）
4. **覆写训练超参**：epochs/batch_size/fp16 由请求参数覆盖模板值
5. **preprocess_hubert_f0**：contentvec 特征 `.soft.pt` + F0 `.f0.npy` +
   频谱（幂等，断点续跑自动跳过已有文件）
6. **train.py**：G/D 对抗训练（独立进程组 `start_new_session=True`，日志
   `logs/<训练名>/train.log`，/train/stop 用 killpg 整组终止）
7. 可选 **train_diff.py**：浅层扩散模型（use_diffusion=true 时）
8. **产出拷贝**：最大迭代号的 `G_*.pth` + `config.json`（+ `diffusion/`）→
   `models/sovits/<训练名>/`，**自动出现在 /models 列表**，无需重启

### 训练建议

- 数据：目标说话人干声（无伴奏无混响），50~200 条、每条 2~10 秒、共 30 分钟以上
- 轮数：200 起步听效果，音色不稳再加；4090 建议 batch_size=6
- 训练与推理共用 GPU：启动训练前服务自动卸载全部推理模型释放显存
- 断点续训：/train/resume（或再次 start 同名）——预处理幂等 + checkpoint 自动加载

## 已解决的兼容坑（记录备查）

| 坑 | 解法 |
|---|---|
| fairseq 0.12.2 与 Python 3.11 不兼容 | `scripts/patch_sovits_deps.py` 6 处补丁（重装依赖后必须重跑） |
| torch 2.6+ `weights_only=True` 拒载 contentvec | 服务进程 add_safe_globals；**训练子进程不继承** → `lib/sovits_deps/sitepatch/sitecustomize.py` 经 PYTHONPATH 自动生效 |
| 上游写死相对路径 `pretrain/...` | `archive/extracted/so-vits-svc/pretrain` 符号链接到 `models/sovits/pretrain`；推理全程 chdir 到上游根 |
| rmvpe/fcpe 在**首次推理时**才实例化（不在模型加载时） | chdir 范围覆盖整个 load+infer，而非仅加载 |
| **utils 遮蔽**：backend.logger_config 会把 GPT-SoVITS 加进 sys.path，其顶层 `utils.py` 遮蔽上游同名模块（`f0_to_coarse` 导入失败） | backend 导入完成后把 SOVITS_SRC 重新 insert(0) 并清除 sys.modules 中被错误缓存的上游同名顶层模块（与 Vevo 的 Amphion utils 偏移同型坑） |
| 上游 `preprocess_flist_config.py` 只 open 不 makedirs | 流水线先建 `filelists/` |
| 上游 `utils.py` 顶层 `import faiss` | faiss-cpu 装入 lib/sovits_deps（特征检索索引本体未集成） |

## 运维

```bash
./start_server.sh start-sovits     # 单独启动（懒加载，启动即就绪）
./start_server.sh status-sovits    # 健康/模型/训练状态
./start_server.sh stop-sovits      # 停止（含训练进程组）
./start_server.sh start            # 全量启动自动拉起（在 Vevo 之后）
```

- 显存：推理按需（单模型约 1.5GB）；训练峰值约 6-8GB（4090/batch 6/fp16）
- 空闲卸载：900s 无请求自动卸载推理模型；训练不受空闲卸载影响
- 日志：`logs/services/sovits.log`（服务）、
  `archive/extracted/so-vits-svc/logs/<训练名>/pipeline.log`（流水线）、
  `.../train.log`（训练 stdout）
- 环境变量：`SOVITS_HOST`（默认 127.0.0.1）、`SOVITS_PORT`（默认 8017）、
  `SOVITS_MAX_LOADED`（默认 2，最多同时驻留推理模型数）

## API 摘要（主服务侧，均需登录态）

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/tts/sovits/upload-source` | 上传源音频（内容/旋律载体） |
| GET | `/tts/sovits/models` | 可用模型列表（models/sovits/ 扫描） |
| POST | `/tts/sovits/` | 同步转换直连入口（调试用） |
| POST | `/tasks/submit` model=sovits | **单条转换标准入口**（任务队列） |
| POST | `/tts/sovits/train/upload` | 上传训练干声（train_name+speaker+files） |
| GET | `/tts/sovits/train/datasets` | 已上传数据集列表 |
| POST | `/tts/sovits/train/start` | 启动训练（同名幂等续训） |
| POST | `/tts/sovits/train/stop` | 停止训练（保留 checkpoint） |
| GET | `/tts/sovits/train/status` | 训练状态轮询（epoch/loss/日志尾） |

转换参数：`trans`（变调半音）、`f0_predictor`（rmvpe/fcpe/pm）、
`auto_predict_f0`（歌声开语音关）、`shallow_diffusion`（需模型含扩散分量）、
`k_step`（浅扩散步数 1-100）、`slice_db`、`noice_scale`。
