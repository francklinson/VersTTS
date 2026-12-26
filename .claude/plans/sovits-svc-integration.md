# so-vits-svc 4.0 集成方案

## 调研结论

整合包是 **so-vits-svc 4.1-Stable 代码（兼容 4.0 模型）+ 预训练组件**，共 8.3GB，其中：

- **没有已训练的 SVC 主模型**：`logs/44k/`、`checkpoints/`、`models/` 全是空目录。so-vits-svc 是框架项目，`G_xxx.pth` 主模型必须用户自己训练（README 明确声明）。**集成后需要用户提供训练好的模型才能转换**。
- 有全套推理组件权重（`pretrain/`）：contentvec 编码器（189MB）、rmvpe（368MB）/fcpe（69MB）F0 预测器、nsf_hifigan 声码器（56MB）。
- `workenv/` 是 ~11GB 的 Windows Python 3.8 运行环境（含 fairseq site-packages），Linux 上无用，**不解压**。
- 有效代码只有 ~290 个文件 / 约 1MB（不含 workenv、__pycache__）。

### 技术可行性（已实测验证，不是推测）

在 .venv（Python 3.11.11 / torch 2.8.0 / numpy 2.4.4）下：

1. **fairseq 0.12.2 打补丁后可用**。原始包在 py3.11 下有三处 dataclass "mutable default" 报错 + hydra_init 读不到 default_factory。补丁（改 `lib/sovits_deps` 内的安装产物，不动 venv）：
   - `fairseq/dataclass/configs.py`：`FairseqConfig` 的 13 个子 config 字段改 `field(default_factory=...)`
   - `fairseq/models/transformer/transformer_config.py`：`encoder`/`decoder`/`quant_noise` 三处同样改法
   - `fairseq/dataclass/initialize.py`：`hydra_init` 兼容 `default_factory`（MISSING 跳过或调用 factory）
   - 装依赖链：fairseq（源码编译，已有 omegaconf 2.3.0/hydra 1.3.2 可复用）+ bitarray + sacrebleu + portalocker + tabulate + colorama + lxml（sacrebleu 运行时依赖）
2. **contentvec 权重实际加载成功**：`checkpoint_utils.load_model_ensemble_and_task` 加载 `pretrain/checkpoint_best_legacy_500.pt`（旧格式 pickle），需 `torch.serialization.add_safe_globals([fairseq.data.dictionary.Dictionary])` 绕过 torch 2.6+ 默认 `weights_only=True`；`extract_features(output_layer=12)` 输出 `[1, 49, 768]` 正确。
3. **rmvpe.pt 可直接 `weights_only=True` 加载**（纯 state_dict）。
4. **parsec 依赖**：parselmouth（pm F0 预测器）pip 可装；librosa 0.11 + numpy 2.4 兼容（代码里只用了 `librosa.load/to_mono/feature.rms/filters.mel`，无 np.float 等废弃别名，仅 `vencoder/wavlm/WavLM.py:126` 有一处 `np.int`——不 import wavlm 编码器则不触发，按需修复）。
5. **torch.load 全部需要 `weights_only=False` 或补参数**：`utils.py:157 load_checkpoint`（SVC 主模型 G_xxx.pth）、`modules/F0Predictor/rmvpe/inference.py:19`、`vdecoder/nsf_hifigan/{models,utils}.py`、`cluster/__init__.py`。svc 4.0 的 G_xxx.pth 含完整 optimizer/iteration 结构，要按旧格式加载。
6. 其他已有：pyworld、sklearn、soundfile、einops 在 .venv 里已存在。**缺且需装**：fairseq 全家桶 + praat-parselmouth（共约 83MB 装到 lib/sovits_deps）。faiss 仅特征检索路径需要（pickle 索引），聚类是 sklearn——首期都不装，特征检索/聚类留接口不实现（用户没训练这两个组件时原代码也是自动跳过的）。

### 训练链路调研（本次新增需求）

整合包训练部分完整可用，流程是四个脚本串行：

1. `resample.py`——数据集重采样到 44.1kHz + 静音裁剪 + 峰值归一化（多进程，librosa/scipy，无新依赖）
2. `preprocess_flist_config.py`——按 `dataset/44k/<说话人>/*.wav` 目录结构生成 train/val filelist + **从 configs_template 渲染 config.json/diffusion.yaml**（自动填 spk 字典、n_speakers、speech_encoder 对应的维度 768/256/1024）。loguru 已在 venv
3. `preprocess_hubert_f0.py`——逐音频提取 contentvec 特征(`.soft.pt`) + F0(`.f0.npy`) + 频谱(`.spec.pt`) [+ 可选 vol/mel 扩散特征]。**复用推理侧同样的 fairseq+contentvec 链路（补丁通用）**，ProcessPoolExecutor 多进程分卡
4. `train.py`——VITS 主模型训练（G/D 对抗，DDP 多卡 mp.spawn，单卡可用）。依赖 `tensorboard`（venv 缺，实测装 tensorboard + absl-py/grpcio/markdown 到 lib/sovits_deps 后 SummaryWriter 写入 OK）
5. 可选：`train_diff.py`（浅扩散模型，标准 torch 训练，无需 DDP）、`train_index.py`（特征检索索引，faiss——**可选装**）

训练脚本均为 2023 年原版代码风格（写死相对路径 `configs/config.json`、`./logs/<model>`、`dataset/44k`），直接跑需 cd 到 so-vits-svc 目录用 argparse。**适配方式：不改上游脚本，在 sovits_service.py 里用 subprocess 按序拉起四个脚本（cwd=so-vits-svc 根，环境变量/临时 config 控制路径），训练状态轮询子进程 + tail train.log 提取 epoch/loss。**

训练时长预期：4090 单卡、100 条 10s 音频约几十分钟~数小时量级（epoch 数用户可配）。显存训练 ~6-8GB（batch_size 6 默认），推理服务空闲卸载后同卡可跑训练。

### 与本项目同类功能的关系

项目里已有两个音声转换服务：Seed-VC（8014，零样本、参考音频选音色）和 MeanVC（8015）。so-vits-svc 的差异定位：

| | Seed-VC / MeanVC | so-vits-svc |
|---|---|---|
| 音色来源 | 任意参考音频（零样本） | **训练好的模型里的固定音色**（模型即音色） |
| 典型用途 | 说话人音色迁移 | **歌声转换（SVC）**、高度还原的特定角色音色 |
| 输出采样率 | 16k~24k | **44.1k** |

## 设计决策（已确认）

- **多模型目录 + 按请求选择**：扫描 `models/sovits/<音色名>/` 目录，每个目录一个训练好的模型（`G_*.pth` + `config.json`，可选 `kmeans_*.pt` / `feature_and_index.pkl` / `diffusion/`）。前端下拉选择，服务端按模型懒加载 + LRU 空闲卸载。以后训练新模型放目录即可，无需重启。
- **含浅层扩散**：模型目录有 `diffusion/model_*.pt + config.yaml` 时自动启用浅扩散（前端可开关 + k_step 二次编码选项）；没有则隐藏该选项走纯 VITS。

## 实施步骤

### 1. 解压代码 + 权重就位

- 解压 zip 中除 `workenv/`、`__pycache__/`、`.github/`、`.idea/`、`dataset*/`、`ffmpeg/`、`logs/`、`checkpoints/` 外的代码到 `archive/extracted/so-vits-svc/`（**包含训练脚本**：`resample.py`、`preprocess_flist_config.py`、`preprocess_hubert_f0.py`、`train.py`、`train_diff.py`、`train_index.py`、`data_utils.py`、`configs_template/`，加推理所需的 `inference/`、`modules/`、`vencoder/`、`diffusion/`、`vdecoder/`、`cluster/`、`models.py`、`utils.py`，约 1MB）。
- `pretrain/` 四个权重（contentvec/rmvpe/fcpe/nsf_hifigan 共 ~670MB）解压到 `models/sovits/pretrain/`（绝对路径引用，不依赖 so-vits-svc 相对 cwd）。训练用底模解压 `pre_trained_model/768l12/G_0.pth + D_0.pth`（vec768l12 对应底模，~390MB）和 `pre_trained_model/diffusion/768l12/model_0.pt`（~320MB）到 `models/sovits/pre_trained_model/`——底模让小数据集也能收敛，这比从零训练实用得多。
- 其余 encoder 底模（hubertsoft/whisper-ppg/tiny 等 ~2.5GB）**不解压**，只支持 vec768l12 主线。

### 2. 依赖落地 `lib/sovits_deps/`

按上面实测步骤固化：
- `pip install --no-deps --target lib/sovits_deps fairseq==0.12.2 bitarray sacrebleu portalocker tabulate colorama lxml praat-parselmouth tensorboard absl-py grpcio markdown`（tensorboard 及其依赖仅训练路径需要，实测 SummaryWriter 写入可用）
- 打三个 py3.11 兼容补丁（configs.py / transformer_config.py / initialize.py），补丁脚本存 `scripts/patch_sovits_deps.py`（可重跑幂等），补丁说明写进 `lib/sovits_deps/README.md`。
- 在 `requirements_full.txt` 追加注释行说明来源。

### 3. 独立微服务 `sovits_service.py`（端口 8016，仿 meanvc_service.py）

- 启动时 `sys.path` 注入 `lib/sovits_deps` + `archive/extracted/so-vits-svc`（其 `inference/infer_tool.py` 顶层 `import cluster/utils/models`，必须以 so-vits-svc 根为 cwd 或注入根路径）。
- `torch.serialization.add_safe_globals([Dictionary])` 在 import fairseq 后执行（模块顶层）。
- **模型注册表**：`GET /models` 扫描 `models/sovits/*/`，识别每个目录的 `{spk_name, g_path, config_path, diffusion: bool, speakers: [...]}`（spk 名单来自 config.json 的 `spk` 字段——一个模型可含多个说话人）。
- **懒加载缓存**：`dict[model_name, Svc]` + `_infer_lock` 串行（同 meanvc）；超过 `SOVITS_MAX_LOADED=2` 个模型时 LRU 卸载最久未用的；空闲 15 分钟整体卸载（同现有 IDLE_TIMEOUT 机制）。
- **改造 Svc 类加载入口**：不直接用 `inference/infer_tool.py` 的 `Svc.__init__`（它写死 `pretrain/` 相对路径），而是服务内写薄封装：复制 `Svc.__init__` 的加载逻辑但传绝对路径的 `vec_path`；`slice_inference` 原样调用。torch.load 的 `weights_only=False` 通过 monkeypatch `utils.load_checkpoint` / rmvpe / nsf_hifigan 的加载点（或在服务内自写 load_checkpoint 替代）。**不修改 archive/extracted 下的上游代码**（除不可避免的 np.int 一类单行修复，逐处记录）。
- `POST /convert`：`source_audio`（内容音频路径）+ `model_name` + `speaker`（模型内说话人名）+ `trans`（半音，±12）+ `f0_predictor`(默认 rmvpe) + `auto_predict_f0`（语音转换开、歌声关）+ `shallow_diffusion` + `k_step`(默认100) + `second_encoding` + `slice_db`(-40) + `noice_scale`(0.4)。输出 44.1k wav 到 /tmp。
- 心跳注册/注销/空闲卸载/`/model/load` `/model/unload` `/model/status` 全套与 meanvc 同构。

### 3b. 训练功能（sovits_service.py 内新增训练管理端点）

训练数据约定：`models/sovits/datasets/<训练名>/` 下按说话人分目录放原始音频（任意采样率）：
```
models/sovits/datasets/my-voice/
  └── speaker/            # 单说话人就一个目录；多说话人多个目录
      ├── a.mp3
      └── b.wav
```

训练流水线端点（同一时间只允许一个训练任务，用独立 `_train_lock`；训练启动前自动卸载推理模型释放显存——训练 ~6-8GB 与推理 ~2-3GB 不能同卡并存）：

- `POST /train/start`：参数 `train_name`（必填，同时作为产出模型名）、`epochs`（默认 200）、`batch_size`（默认 6）、`fp16`（默认 true）、`use_diffusion`（默认 false）、`f0_predictor`（默认 rmvpe）。流程 subprocess 串行拉起：resample → preprocess_flist_config（渲染 config.json；底模 G_0/D_0 拷入 logs/<train_name>）→ preprocess_hubert_f0（提特征，幂等可续）→ train.py（`-m logs/<train_name>`）。训练完成后**自动拷贝最终 G_*.pth + config.json [+ diffusion/model_*.pt + config.yaml] 到 `models/sovits/<train_name>/`**，推理侧模型列表立即可见。
- `POST /train/stop`：终止训练进程组，保留已有 checkpoint（train.py 支持 load latest checkpoint 断点续训）。
- `GET /train/status`：`{state: idle|preprocessing|training|done|failed, epoch, total_epochs, latest_checkpoint, loss曲线尾部, log_tail}`——轮询子进程存活 + 解析 train.log。
- `POST /train/resume`：等价 start，预处理幂等（特征文件存在即跳过）自动续跑。

训练子进程环境：`PYTHONPATH=lib/sovits_deps`、`CUDA_VISIBLE_DEVICES` 继承、cwd=so-vits-svc 根。tensorboard 事件文件写入 logs/<train_name>/（上游默认行为，不额外暴露 UI，loss 数据从 train.log 解析即可）。

### 4. 主服务接入（四件套，照 meanvc 模式）

- `backend/config.py`：`SOVITS_HOST/PORT(8016)`。
- `backend/routers/tts/sovits.py`：`POST /tts/sovits/upload-source`（复用上传落地）+ `GET /tts/sovits/models`（代理子服务模型列表）+ 训练数据上传 `POST /tts/sovits/train/upload`（多文件上传，落地 `models/sovits/datasets/<训练名>/<说话人>/`）+ 训练控制透传（`POST /train/start|stop|resume`、`GET /train/status`）+ 同步直连 `POST /`（兼容入口）。说话人库不适用（音色来自模型不来自参考音频），无 upload-target。
- `backend/routers/tts/__init__.py`：注册路由前缀 `/sovits`。
- `backend/task_handlers.py`：`handle_sovits_task`（健康检查→POST /convert→落地 outputs，无内容校验），`register_all_handlers` 注册 `"sovits"`。
- `backend/task_queue.py`：并发槽位（`"sovits": 1`，同 seedvc/meanvc 注释风格）、模型映射、超时 30s→任务超时按现有 per-model 表加条目。

### 5. 启动脚本 `start_server.sh`

照 meanvc 全套：`SOVITS_GPU/SOVITS_HOST/SOVITS_PORT(8016)/.sovits.pid/logs/services/sovits.log` 配置块、`is_sovits_running/do_start_sovits/do_stop_sovits/do_restart_sovits/do_status_sovits`、usage 帮助文本、`start` 全家桶流程（含 PRELOAD 开关）、`stop/restart` 级联。GPU 默认 auto→SLOT0 卡（与 seedvc/meanvc 同卡，显存预算 ~2-3GB/模型）。

### 6. 前端 `frontend/pages/sovits.html`

以 meanvc.html 为模板改，页面分两个标签页：**转换 / 训练**。

转换页：
- 源音频上传区（同款拖拽+点击）。
- **模型选择下拉**（页面加载时 `apiFetch GET /tts/sovits/models` 拉取；目录为空时显示引导文案）+ 模型内说话人二级下拉（单说话人模型自动选中）。
- 参数区：变调滑条（-12~+12 半音）、F0 预测器选择（rmvpe/pm/fcpe）、自动音高预测开关（附“歌声转换请关闭”提示）、浅扩散开关（模型含 diffusion 时才显示）+ k_step、slice_db 高级项。
- 提交走 `/tasks/submit`（model=sovits，text 占位用源音频名，同 meanvc 模式）+ 轮询。

训练页：
- 训练名输入 + 说话人名输入 + 音频文件多选上传（拖拽区，调用 train/upload）。
- 参数：epochs / batch_size / fp16 / 是否训练浅扩散模型。
- 「开始训练 / 续训 / 停止」按钮 + 状态区（轮询 `/tts/sovits/train/status`，显示当前阶段、epoch 进度条、最新 loss；训练完成后提示模型已出现在转换页下拉中）。
- 训练须知提示：建议每说话人 ≥50 条、每条 2~15 秒干声；训练时长与数据量成正比；训练期间推理不可用（共用 GPU）。
- `frontend/index.html` 加模型卡片（🎵 图标，"so-vits-svc 歌声转换”）。

### 7. 文档

`docs/` 新增 sovits 集成说明：模型放置约定（`models/sovits/<名称>/G_xxx.pth + config.json [+ diffusion/model_0.pt + config.yaml]`）、训练模型外部获取方式（本项目不做训练）、依赖补丁说明、端口/GPU 配置。

## 验证方式

- 服务自检：`sovits_service.py` 启动、`/health` OK、`GET /models` 返回列表结构正确、心跳注册成功。
- **训练冒烟测试（无需用户数据）**：上传少量音频（几条即可）跑一遍完整流水线（epochs 调成 1-2），验证 resample→预处理→训练→产出拷贝全链路 + `/train/status` 状态机；产出的 G_*.pth 虽无实用音色但可直接用于推理链路冒烟（加载、转换、44.1k 输出）。即**训练功能本身解决了“没有已训练模型无法端到端验证”的问题**。
- 正式效果验证：用户上传目标人声数据（每说话人 ≥50 条推荐量级）训练后转换验证。

## 风险与说明

- fairseq 补丁是对 lib/sovits_deps 安装产物打的，`pip install` 重装会丢失——`scripts/patch_sovits_deps.py` 幂等可续跑补丁，README 写明。
- 一个模型多个说话人时前端二级下拉；说话人名来自 config.json `spk` 字段。
- 4.0/4.1 模型兼容性由上游代码处理（4.0 需 config 里加 `speech_encoder` 字段，文档说明）。
- **训练显存与时长**：4090 单卡 batch_size=6 约 6-8GB、每 epoch 分钟级（数据量相关）；训练与推理互斥（训练前自动卸载推理模型），训练期间该卡上其他子服务不受影响（sovits 用独立 slot 卡）。
- 训练脚本是 2023 年上游原版，靠 subprocess + cwd 隔离运行，不在 FastAPI 进程内 import——上游代码缺陷（如有）不污染主服务进程。
- faiss（特征检索索引训练 train_index.py）本阶段不集成，属可选增强。
