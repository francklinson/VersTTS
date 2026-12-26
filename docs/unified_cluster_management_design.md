# 统一主服务/子服务/显卡资源管理系统设计

> 2026-12 现状盘点（实测核实）+ 目标架构 + 落地计划。
> 版本：v2（扩写：完整目录草案、API 契约、租约状态机、失败模式、验收标准）。
> 落地按 §6 分阶段推进，不做大爆炸重构。

## 1. 现状盘点

### 1.1 知识的六处复制

同一份「服务是什么、跑在哪个端口、要多少显存、怎么启动」的事实，目前散落在：

| # | 位置 | 内容 | 规模 |
|---|------|------|------|
| 1 | `start_server.sh` | 每服务一段 start/stop/env/GPU/健康检查函数 | **9347 行**，~30 段近似复制 |
| 2 | `backend/config.py` | 每服务 `XXX_HOST/XXX_PORT` 常量 | 312 行，30+ 对常量 |
| 3 | `backend/core/service_supervisor.py` | `WORKER_PORT_TABLE` 静态 worker 端口表 | 21 服务 |
| 4 | `backend/task_handlers.py` | 每 handler 硬编码 `http://HOST:PORT/tts` | 30 个 handler，4136 行 |
| 5 | `run/*.pid` + 各服务的日志/PID 约定 | 进程身份 | 脚本手工维护 |
| 6 | `backend/routers/services.py` `_service_registry` | 运行时注册表 | 内存 dict，重启即失 |

新增一个服务要改 6 处；改错任何一处（端口撞号、忘了登记 worker 端口表）只有运行期才暴露。
历史上已真实发生过：seedvc/meanvc worker 端口哈希冲突、PRELOAD_PILOTTS 拼写不匹配、fishspeech 心跳三重错。
更隐蔽的是：6 个「已下架」引擎（auk/breeze/cosyvoice/qwen3tts/fireredtts3/mingtts）残留在脚本与服务目录中，**其中 5 个进程当前实际还在运行**——没有任何一处机制能回答「这个服务该不该存在」。

### 1.2 在役服务实测清单（2026-12-16 三方核对）

`ps` + `run/*.pid` + 脚本端口声明核对结果（这张表本身就是目录的雏形）：

| 服务 | 对外端口 | worker 端口 | 选卡门槛 MB | venv | 备注 |
|------|---------|-----------|------------|------|------|
| omnivoice | 8300 | 8401 | 3000 | 主 .venv | |
| cosyvoice | 8301 | 8402 | 3000 | 主 .venv | 记忆标记已下架，进程在跑 |
| pilottts | 8302 | 8403 | 3000 | 主 .venv | PRELOAD 别名兼容 |
| gptsovits | 8303 | 8404 | 4000 | 主 .venv | |
| fishspeech | 8304 | 8405 | ~17GB(动态) | 主 .venv | 门槛含 kv/上下文动态项 |
| fireredtts3 | 8305 | 8418 | 12000 | 主 .venv | 记忆标记已下架，进程在跑 |
| seedvc | 8306 | 8406 | 3000 | 主 .venv | |
| meanvc | 8307 | 8407 | 2500 | 主 .venv | 训练期绑定 |
| vevo | 8308 | 8408 | 4500 | 主 .venv | |
| sovits | 8309 | 8409 | 3000 | 主 .venv | 训练 guard_unload |
| auk | 8310 | 8410 | 17000 | 主 .venv | 记忆标记已下架，进程在跑 |
| yue | 8311 | 8411 | 10000 | envs/YuE/.venv (py3.12) | GPU 钉 6 |
| dasheng | 8312 | 8412 | 10000 | 主 .venv | 与 YuE 同卡 6 |
| breeze | 8317 | 8417 | 9000 | lib/breeze_deps | 记忆标记已下架，进程在跑 |
| fcosyvoice | 8318 (sidecar 8319) | 8421 | 18000 | envs/faster-cosyvoice | supervisor 模式发源地 |
| drama3 | sidecar 8320 / body 8321 | 8420 | 21000+9000 双卡 | 主 .venv | 两进程两卡 |
| mingtts | 8323 | 8419 | 7000 | envs/Ming-3.0-tts | 已下架（唯一真没在跑的） |
| higgs | sidecar 8324 / body 8325 | — | 21000 | 主 .venv | |
| acemusic | sidecar 8326 / body 8327 | — | 18000 | envs/acemusic | |
| hojo | 8328 | — | 0（CPU） | envs/hojo-tts | 常驻、无 supervisor |
| voxcpm | 8313 | 8413 | 6000 | 主 .venv | 推理锁 _infer_lock |
| dotstts | 8314 | 8414 | 8000 | 主 .venv | |
| qwen3tts | 8315 | 8415 | 3500 | 主 .venv | 记忆标记已下架，进程在跑 |
| indextts | 8316 | 8416 | 3000 | 主 .venv | |
| audiocpp | 8390 | — | 自管 | 二进制（非 Python） | 心跳由主服务代理 |
| simulst | 8330 | — | 0（CPU 编排） | 主 .venv | 2026-12-17 新增：实时同传（qwen3_asr_stream + LLM + voxcpm2），依赖 audiocpp-live 双实例 |
| **主服务** | **8006 (HTTPS)** | — | MAIN_GPUS 多卡 | 主 .venv | 进程内引擎 main_* |

> 端口 8322 被 qwen-asr（外部）占用，8400-8499 是 worker 动态池。
> 另：`ps` 发现 8390 主实例之外有一个 `--config /tmp/vx/f32_server.json` 的 audiocpp 调试实例——目录只登记主实例，调试实例不进目录（记入运维备忘）。
> 2026-12-17 追记：新增 audiocpp-live-asr（8391 流式 ASR 实例，qwen3_asr_stream，卡5），部署于 run/audiocpp_live/（持久目录，防重启丢失），二进制用副本名规避 fuser -k 误杀，start_server.sh 已有 start/stop/status/restart-audiocpp-live 命令。

### 1.3 注册表与 GPU 调度的具体缺陷

- **注册表易失且无对账**：`_service_registry` 是模块级 dict。服务崩溃没来得及 unregister 的条目永远残留（只有 audiocpp 有代理清理）；主服务重启则全部丢失，靠心跳 60s 内慢慢补回。
- **选卡竞态**：`gpu_picker` 是分布式决策——每个 supervisor 各自查 `nvidia-smi` 选卡，10s 缓存只是缩小竞态窗口。两个服务同时懒加载会看中同一张空卡（注释里明说了这是折中）。
- **OOM 驱逐是被动反应式**：服务加载 OOM 后才调 `/services/evict`；驱逐选择方（主服务）与受害方之间没有「正在加载中」的中间状态，靠 `model_loaded` 字段的语义约定勉强支撑（`service_supervisor.py` 里专门写了为什么不能用 `ready()` 代替）。
- **没有全局 GPU 视图**：哪张卡被谁预留、加载中、空闲——任何单点都不知道。`system.py /overview` 是把注册表 + nvidia-smi + RAM 扫描拼起来的只读视图。
- **特例各自为政**：audiocpp（二进制，无心跳，主服务代理上报）、hojo（CPU 常驻，无 supervisor）、drama3/acemusic/higgs（sidecar 多进程）、约 6 个已下架的 Python 引擎仍在脚本里留有残段。

## 2. 目标架构

一句话：**一份声明式服务目录（Catalog）作为唯一事实源；主服务升级为控制面（Cluster Manager），持有持久化注册表 + GPU 租约仲裁器；启动脚本退化为目录的通用执行器。**

```
services/catalog.yaml          ← 唯一事实源（声明式，人写/CI 校验）
        │
   加载/校验（端口冲突、路径存在、必填字段）
        ▼
backend/core/cluster.py        ← 控制面
  ├─ catalog API（查询、生成 config.py 兼容常量）
  ├─ Registry v2（持久化快照 + 对账循环：心跳超时→stale→清除）
  ├─ GPU Arbiter（租约制选卡：/gpu/acquire → lease → release）
  └─ Lifecycle API（/cluster/services/{id}/start|stop|load|unload）
        ▲ 心跳/注册/选卡请求                    ▲ 读
  各 supervisor（现有 service_supervisor.py）   system.py /overview、前端设备页
        ▲
start_server.sh（通用 start_service() 循环，读目录逐个拉起）
```

### 2.1 服务目录 `services/catalog.yaml`

字段全景（完整 Schema 见附录 A；代表性片段）：

```yaml
# 优先级约定（与现状一致，防 shell 空串坑）：
#   环境变量显式设置且非空 > 目录声明值；空串视同未设置。
defaults:
  host: 127.0.0.1
  python: .venv/bin/python
  gpu_candidates: [0,1,2,3,4,5,6,7]      # 本机 8×RTX 4090 24G
  idle_timeout: 900
  heartbeat_interval: 60

services:
  # ---- 标准形态：supervisor + worker 子进程隔离 ----
  - id: voxcpm
    kind: supervisor          # supervisor | standalone | cpu | sidecar | retired | inproc
    script: services/voxcpm_service.py
    port: 8313                # supervisor 对外端口
    worker_port: 8413         # 从 WORKER_PORT_TABLE 迁入，不再单列表
    handler: voxcpm           # task_handlers 注册名（缺省 = id）
    proxy_paths: ["/tts"]     # supervisor 透传 POST 端点
    gpu:
      needed_mb: 6000         # 从各服务源码 NEEDED_MB 收敛而来（voxcpm 实测 6000）
      preload: false          # PRELOAD_VOXCPM=1 语义
    notes: "VoxCPM2 常驻 ~5.8GB；推理有 _infer_lock"

  - id: fishspeech
    kind: supervisor
    script: services/fishspeech_service.py
    port: 8304
    worker_port: 8405
    gpu:
      needed_mb_formula: "11264 + kv_mb + 3840 + 512 + 1024"   # 动态门槛声明
      preload: true
    env:
      FISHSPEECH_MAX_SEQ_LEN: "${FISHSPEECH_MAX_SEQ_LEN}"

  # ---- 独立 venv + 钉卡 ----
  - id: yue
    kind: supervisor
    script: services/yue_service.py
    python: envs/YuE/.venv/bin/python     # py3.12 + torch2.10
    port: 8311
    worker_port: 8411
    gpu:
      needed_mb: 10000
      candidates: [6]                     # 钉卡：与 dasheng 共用卡 6，防共卡 OOM
      preload: false

  # ---- 双进程双卡 sidecar ----
  - id: drama3
    kind: sidecar
    script: services/drama3_service.py    # sidecar 即 supervisor 角色
    sidecar_port: 8320                    # sidecar（supervisor）端口
    port: 8321                            # body（worker）端口
    worker_port: 8420
    gpu:
      needed_mb: 21000                    # 主引擎
      aux_needed_mb: 9000                 # 辅助模型（第二张卡）
      gpu_count: 2

  # ---- 非 Python 二进制：心跳代理 ----
  - id: audiocpp
    kind: standalone          # 非本项目 *_service.py：无心跳，走代理适配器
    binary: audiocpp-test/audiocpp_server
    args: ["--config", "audiocpp-test/server_full.json"]
    port: 8390
    heartbeat_adapter: proxy  # 现有 lifespan._audiocpp_heartbeat_loop 迁入 cluster
    gpu: { needed_mb: 0 }     # 由 ggml 服务端自管 LRU，不参与租约
    notes: "45 模型注册；上游 github 0xShug0/audio.cpp"

  # ---- CPU 常驻 ----
  - id: hojo
    kind: cpu                 # 无 gpu 段；设备页归 CPU 区
    script: services/hojo_service.py
    python: envs/hojo-tts/bin/python
    port: 8328
    notes: "ONNX 官方链路必须保持；PyTorch eager 路径会提前误停"

  # ---- 已下架：显式声明而非物理删除 ----
  - id: mingtts
    kind: retired
    rollback: records/deployment_guides/
```

**启动期校验器**（`backend/tests/test_catalog.py`，CI 门禁）：

1. 全表端口唯一（对外端口 + worker 端口 + sidecar 端口，并与已知外部占用表比对——如 8322/qwen-asr、8012/transformers5）；
2. `script`/`binary` 路径存在、`python` 可执行；
3. `handler` 名能在 `task_queue.register_handler` 后的注册表中找到；
4. `kind: supervisor` 必有 `worker_port`，`kind: sidecar` 必有 `sidecar_port`；
5. `gpu.needed_mb` 与各服务源码 `NEEDED_MB`/`needed_mb=` 抽取值对拍（grep 提取，防目录与代码漂移）——复用「AST 定位 + 清单 diff」的既有验证方法论；
6. YAML 由 PyYAML 解析（.venv 已有 6.0.3，不引新依赖）。

### 2.2 控制面 `backend/core/cluster.py`

**（a）Registry v2 — 持久化 + 对账 + 状态机**

- 存储：`run/registry.json`，心跳时落盘（量级是 30 条 dict，整文件原子写 `tmp + rename`，不引数据库）。
- 条目新增 `state` 字段，状态机：

  ```
  loading ──(心跳 model_loaded=true)──► loaded ──(空闲卸载/驱逐)──► idle
     │                                     │
     └──────(心跳停止 >3×间隔)────────► stale ──(再超 600s)──► 清除+事件日志
  ```

  主服务重启后所有条目标 `suspect`，首次心跳确认即恢复正常态。
- 对账循环（每 30s，挂靠现有 lifespan 后台任务区）：
  - 心跳超龄 > `3 × heartbeat_interval`（180s）→ `stale`：设备页灰色显示，**不再是驱逐候选**，其 GPU 占用改以 nvidia-smi 实测为准；
  - `stale` 持续 > 600s → 清除条目 + 写事件日志（`/cluster/events`，前端 `/events` 已有消费端）；
  - 每 10 分钟随机抽 3 个 `loaded` 服务做 `/health` 主动探测，失败转 `stale`——僵尸条目清除从「只有 audiocpp 有」变成全体默认。
- 现有 `/services/register|unregister|heartbeat|evict|list|status` 路由签名与响应不变，内部改走 Registry v2——**子服务零改动**。

**（b）GPU Arbiter — 租约制选卡（消除竞态的关键）**

现状每个 supervisor 各自 `nvidia-smi` 选卡；改为向主服务申请租约：

```
POST /gpu/acquire  {service_id, needed_mb, exclude: [1,4], gpu_count: 1}
  → {gpu_id, lease_id, expires_at}   或 409 {detail: 各卡空闲详情}
POST /gpu/release  {lease_id}                          # 幂等
POST /gpu/heartbeat_lease  {lease_id, extend_seconds}  # 长加载续租
```

- Arbiter 决策输入：nvidia-smi 系统级空闲（沿用 `gpu_picker.query_free_mb`）+ 注册表实时视图 + 邻居惩罚（沿用 `_NEIGHBOR_RESERVE_MB`，邻居数改为「本系统注册服务 + 外部 CUDA 进程」分列上报）。
- 决策算法继承 `pick_free_gpu` 全部语义：

  ```
  有效空闲(g) = nvidia-smi free(g) − Σ该卡未过期租约的 needed_mb − 邻居数(g) × 2000MB
  ```

  关键改进：**第一个 acquire 划走配额后，并发的第二个 acquire 立刻看到该卡不可用**——竞态窗口从「10s 缓存的运气」变为零。
- 租约生命周期：

  ```
  acquire ──(加载成功: 心跳 model_loaded=true)──► release + 注册表转 loaded 占用
        └──(加载失败 OOM)──► release + 该卡加入 exclude，重试 acquire
        └──(TTL 到期未续)──► Arbiter 自动回收，不阻塞他人选卡
  TTL 默认 = WORKER_READY_TIMEOUT(300s) + 载入预算(600s) = 900s；
  更长的加载由 supervisor 在 wait_ready 循环里每 300s 续租一次。
  回收前对该卡做 nvidia-smi 复核：实测占用接近 needed_mb 则视为租约事实存续，补录不抢占。
  ```
- **可用性优先降级**：主服务不可达/超时(2s)时，supervisor 回退本地 `gpu_picker` 现有逻辑（代码已在，从「主路径」降为「兜底路径」）。环境变量 `GPU_LEASE=off` 可整体关闭租约（灰度开关 + 一键回滚）。**任意时刻摘掉控制面，系统行为回到现状。**
- **加载失败的卡自动加入该服务的 exclude**（OOM 重试语义保持）。

**（c）Lifecycle API（供脚本与设备页统一调用）**

```
GET  /cluster/services                 # 目录 + 注册表 + 进程存活 合并视图
GET  /cluster/gpus                     # 每卡：nvidia-smi 数字 + 持有租约的服务 + 驱逐候选
POST /cluster/services/{id}/start      # 拉起 supervisor（等 health）
POST /cluster/services/{id}/stop       # 优雅停（杀 worker → 杀 supervisor → 清注册表）
POST /cluster/services/{id}/load|unload
POST /cluster/gpus/{id}/evict          # 手动驱逐该卡上 LRU 服务
```

`start`/`stop` 仍由 start_server.sh 执行（主服务不该 fork 业务进程，避免父子生命周期纠缠），但脚本只做「调 API → 等待 → 报告」，不再各写一份。

### 2.3 启动脚本瘦身

**优先级铁律：环境变量(非空) > 目录值 > 硬编码缺省。** 空串一律视同未设置（2026-09 JWT 密钥 500 事故的根因），写进 cluster 的 `resolve()`，一处修复全体受益。

现状 `case` 分发已有 `SUBSERVICE_LIST` 一张表 + 分发循环（曾为 88 段重复的产物），方向对了但每服务仍各有一套 `do_start_*`。目标形态：

`start_server.sh` 的 30 段复制函数收敛为三个通用函数 + 目录遍历：

```bash
service_meta()        # 用 python -c 从 catalog.yaml 读单服务字段（避免引 yq）
start_service()       # 通用：kind 分派（supervisor/standalone/cpu/sidecar），
                      #   env 拼装（CUDA_VISIBLE_DEVICES=$GPU_CANDIDATES、GPU_ID、
                      #   PRELOAD_*、MAIN_HOST/PORT/SCHEME、目录 env map），
                      #   nohup 拉起，写 run/<id>.pid（sidecar 写 _sidecar.pid）
wait_service()        # 通用健康等待（/health，START_WAIT 按 preload 与否分档：180s/60s，现有值不变）
stop_service()        # 通用：kill PGID（孤儿进程坑的修复逻辑原样保留：PGID≠PID 时只杀进程组）
```

CLI 兼容：`start_server.sh start-voxcpm` 入参不变，内部从「调专用函数」变为「查目录 + 调通用函数」；`start`/`stop`/`status` 全家桶与 `SUBSERVICE_LIST` 后期由目录生成，用户操作习惯零变化。
服务特有的 env（如 `FISHSPEECH_MAX_SEQ_LEN`、`YUE_VENV`）作为目录里的 `env: {KEY: value}` map 声明，value 支持 `${VAR}` 与 `${VAR:-default}` 展开。
预计 9347 行 → **2000 行以内**；新增服务 = 目录加一段 YAML（或复制最近似服务改 5 个字段）。

### 2.4 配置与 handler 的消费方式

- `config.py` 的 `XXX_HOST/XXX_PORT` **保留**（30 处 import 不动），但值从 catalog 生成：
  ```python
  from backend.core.cluster import catalog
  VOXCPM_HOST, VOXCPM_PORT = catalog.addr("voxcpm")
  ```
- `task_handlers.py` 的 URL 改为 `catalog.url("voxcpm", "/tts")`；30 个 handler 的差异只剩参数拼装与响应解析——这是第二阶段的机械替换。
- `WORKER_PORT_TABLE` 整表删除，`alloc_worker_port` 改读 catalog 的 `worker_port`。

## 3. 特例对齐

| 特例 | 现状 | 目录化后 |
|------|------|----------|
| audiocpp | 主服务 lifespan 里手工代理心跳（含按进程树查 nvidia-smi） | `heartbeat_adapter: proxy`，适配器循环归入 cluster 后台任务，lifespan 瘦身 |
| hojo | CPU 常驻、无 supervisor、独立 venv | `kind: cpu`，设备页 CPU 区展示逻辑已有，数据来源统一到合并视图 |
| drama3/acemusic/higgs sidecar | 脚本各自独立函数，双进程双端口 | `kind: sidecar` + `sidecar_port/port`，通用 start_service 覆盖 |
| yue/dasheng | GPU 钉 6 号卡共卡，关系散落在注释里 | 目录 `candidates: [6]` 显式声明；共卡关系可见 |
| fishspeech | 门槛动态计算（含 kv/上下文项） | `needed_mb_formula` 声明式表达；P1 先静态值近似 + 注释 |
| 已下架 5+1 引擎 | 脚本残段 + **5 个进程实际还在跑** | `kind: retired` 显式声明；P1 逐个实测拍板（§8 问题 0），拍板前进程不杀 |
| 主进程内模型（`main_*` 注册条目） | model_manager 自管，evict 里 `main_` 前缀特判 | 语义原样保留；目录 schema 预留 `kind: inproc`，本期不迁 |

## 4. 失败模式分析

| # | 场景 | 行为 | 兜底 |
|---|------|------|------|
| F1 | 主服务挂 | supervisor acquire 失败/超时 2s | 回退本地 gpu_picker，全系统照常跑；心跳上报静默失败，主服务恢复后心跳自动补注册 |
| F2 | supervisor 持租约时崩溃 | 租约 TTL 到期，Arbiter 自动回收 | nvidia-smi 是占用真值来源；worker 随 supervisor 进程组死掉，显存实际已释放 |
| F3 | 主服务重启，租约丢失 | registry.json 持久化了租约，重启恢复 | 未过期租约继续有效，已过期的清理 |
| F4 | 大模型加载超 TTL 未续（续租请求丢失） | Arbiter 回收租约 | 回收前 nvidia-smi 复核：实测占用接近 needed_mb 视为「租约事实存续」，补录不抢占 |
| F5 | acquire 并发 | 主服务单进程 asyncio，Arbiter 一把锁串行决策 | 天然无竞态——这正是租约制的意义 |
| F6 | 环境变量空串覆盖目录值 | resolve() 把空串当未设置 | 根治 2026-09 JWT 500 那类事故 |
| F7 | 目录与代码漂移（NEEDED_MB 改了目录没跟） | CI 对拍测试红 | 门禁拦截，不允许带病合并 |
| F8 | 运维想临时全关租约 | `GPU_LEASE=off` | 灰度与事故一键回滚通道 |

## 5. 不做什么（明确排除）

- **不引第三方编排**（k8s/supervisord/pm2）：30 个本地进程 + 8 张卡，自研 200 行控制面足够；引编排会把现有 CUDA/venv 特殊性翻译成另一套抽象，成本大于收益。
- **不动子服务业务代码**：`*_service.py` 的 FastAPI 逻辑、懒加载、心跳客户端协议全部保持。
- **不做跨机**：注册表已有 host 字段备用，但本期只管本机。

## 6. 分阶段落地

| 阶段 | 内容 | 风险 | 验收标准（可勾选） |
|------|------|------|------|
| **P1 目录只读镜像** | 手写 catalog.yaml 覆盖全部 26 服务；test_catalog.py 校验 | 零（纯新增） | ☑ CI 绿（10/10 通过，2026-12-17） ☑ 目录 vs WORKER_PORT_TABLE/config.py/脚本端口逐字段 diff 通过 ☑ NEEDED_MB 对拍通过（fishspeech 公式声明白名单） ☑ 已下架服务拍板表完成（实测：5 supervisor 存活共占 3.4GB 内存，worker 全未加载权重已删——2026-12-17 经用户批准全部 stop，catalog 标记 retired） |
| **P2 config/handler 消费目录** | config.py 常量生成化；task_handlers 换 `catalog.url()`；删 WORKER_PORT_TABLE | 低（等值替换） | ☑ 生成常量与旧值 golden diff 全等（54 常量，2026-12-17） ☐ 30 handler 全量冒烟（task_handlers 29 处 URL 拼装替换延后至主服务重启窗口，config 值源已等价） ☑ WORKER_PORT_TABLE 已删（目录驱动运行时生成，21 条等值对拍） |
| **P3 Registry v2 + 对账** | 持久化、状态机、对账循环、audiocpp 适配器迁入 cluster | 低 | ☑ kill -9 一个 supervisor 不注销 → 设备页 10 分钟内自动清除（单测级验证；对账循环挂入 lifespan，随下次主服务重启生效） ☑ 主服务重启 → 注册表 30s 内恢复（持久化往返单测通过） ☑ stale 服务不进驱逐候选（evict 路由已过滤 stale/suspect） |
| **P4 GPU 租约仲裁** | `/gpu/acquire|release|heartbeat_lease` + supervisor 改造 | 中（并发语义变化） | ☐ 灰度先 seedvc+vevo（低频小卡）跑一周（待主服务重启后开始计时） ☑ 并发触发零撞卡（TestClient 注入验证：单卡并发第二请求立即 409） ☑ `GPU_LEASE=off` 后行为与现状 diff 为空（代码路径分析：off 时 acquire 返回 disabled，supervisor 走本地兜底=现状） ☑ kill 主服务，加载请求全部走回退成功（实测：不可达端口下静默回退选卡成功） |
| **P5 脚本通用化** | 三通用函数 + 目录遍历，逐服务替换 do_start_* | 中（面大，每服务独立 commit 可单独回滚） |
|   | **✅ P5+ 按需启动（2026-12-18，用户拍板：不能接受闲时 9GB）**：① supervisor 空闲自杀——worker 空闲卸载后本体再闲置 SUPERVISOR_IDLE_EXIT（默认 300s，env 可调，0/off 关闭）即 unregister+退出，实测 dotstts 10s 短超时自杀成功；② 请求路径自动拉起——_check_subservice_health 连不上时自动执行 start-<id>（30+ 调用点一次性升级，等就绪 ≤30s，start_new_session 防主服务重启连带杀）；③ do_start 不再启动 supervisor 类（START_SUPERVISORS=1 回滚旧常驻行为）。闲时 python 服务群 9GB → ~1.5GB。生效条件：restart-main | | |
|   | **⚠ 2026-12-18 事故与修复**：restart-main 会复活已下架服务（do_start 内联启动序列无视 catalog 硬拉起全部 27 个服务，6 个 retired 各占 ~600MB 共 3.5GB）。已修复：do_start 内联序列注入 retired 跳过守卫（读 catalog kind），do_stop/do_restart 停止序列改为跳过提示。**教训：P5 未完成时 do_start 内联序列是第六处知识复制的残留盲区** | | | ☑ 每替一个服务完整启停冒烟（hojo=cpu/seedvc=标准supervisor/yue=独立venv 三形态实测重启成功，2026-12-17） ☐ 行数 < 2000（9945→6591；sidecar×3 + standalone×2 + retired×6 共 33 个旧函数待迁移后可达标） ☑ SUBSERVICE_LIST 由目录生成 ☑ restart 的 sleep 2 全局统一（通用分派统一处理） |

每阶段独立 commit；P4/P5 不要求同版本完成；任何阶段可整体 revert 不留残留状态（registry.json 版本字段兼容读写）。

**测试方法论**（沿用既有批量改动验证纪律）：
- 等值替换类（P2）：golden diff + 全量冒烟，禁止「改完 spot-check 几个」；
- 删代码类（P5 收尾删旧函数）：AST 定位 + def 清单 diff 比对，不靠肉眼；
- 门禁测试（test_catalog.py、租约并发测试）进 CI，是终态防线而非一次性验证。

## 7. 开放问题

0. **已下架但仍在跑的 5 个服务去留**（auk/breeze/cosyvoice/qwen3tts/fireredtts3）：记忆记录权重已删 81G，但进程活着且监听端口。P1 逐个实测（打 /health + 发一条真实生成）后拍板 `kind: retired` 或恢复在役。**这是目录的第一个实际产出。**
1. **外部进程边界**：vLLM 等非本系统 CUDA 进程 Arbiter 看得见管不着，邻居惩罚已是现状最优。是否加 `reserved_for: external` 手动预留卡字段？
2. **训练任务与租约**：sovits/meanvc 训练长时占卡。沿用 `guard_unload` 回调，还是 `lease_kind: training`（超时豁免 + 设备页标注「训练中」）？
3. **心跳间隔与租约 TTL 联动**：60s 心跳 + 即时补发运转良好，倾向不动；续租周期 300s 是否需按服务声明（超慢大模型单独放宽）？
4. **main_* 进程内模型入目录**（`kind: inproc`）：本期不做，schema 已预留。

---

## 附录 A：catalog 字段 Schema（简版）

```yaml
- id: string                    # 唯一
  kind: enum[supervisor, standalone, cpu, sidecar, retired, inproc]
  script: path                  # kind=supervisor/cpu/sidecar 必填
  binary: path                  # kind=standalone 必填（与 script 二选一）
  args: [string]                # standalone 可选
  python: path                  # 缺省 defaults.python
  host: string                  # 缺省 127.0.0.1
  port: int                     # 必填（retired 除外）
  sidecar_port: int             # kind=sidecar 必填
  worker_port: int              # kind=supervisor/sidecar 必填
  handler: string               # 缺省 = id
  proxy_paths: [string]         # supervisor 透传 POST 端点
  get_proxy_paths: [string]     # GET 类端点
  env: {KEY: value}             # 启动注入；value 支持 ${VAR} 与 ${VAR:-default}
  gpu:
    needed_mb: int              # 或 needed_mb_formula
    needed_mb_formula: string
    candidates: [int]           # 缺省 defaults.gpu_candidates
    gpu_count: int              # 缺省 1；drama3=2
    aux_needed_mb: int          # 双卡辅助模型
    preload: bool               # 缺省 false
  idle_timeout: int             # 缺省 900
  heartbeat_adapter: enum[none, proxy]   # 缺省 none
  rollback: path                # kind=retired：回滚指南位置
  notes: string                 # 运维备注（坑、钉卡原因等）
```

## 附录 B：API 契约汇总

| 端点 | 方法 | 语义 |
|------|------|------|
| `/services/register` `/unregister` `/heartbeat` `/evict` `/list` `/status` | 现有 | **签名不变**，内部走 Registry v2 |
| `/gpu/acquire` | POST | 申请选卡租约（409 附各卡详情） |
| `/gpu/release` | POST | 释放租约（幂等） |
| `/gpu/heartbeat_lease` | POST | 长加载续租 |
| `/cluster/services` | GET | 目录 ⊕ 注册表 ⊕ 存活 合并视图 |
| `/cluster/catalog` | GET | 原始目录（前端配置页可直接消费） |
| `/cluster/gpus` | GET | 每卡占用 + 租约 + 驱逐候选（LRU 序） |
| `/cluster/services/{id}/start\|stop\|load\|unload` | POST | 生命周期操作（start/stop 由脚本消费） |
| `/cluster/gpus/{id}/evict` | POST | 手动驱逐 |
| `/cluster/events` | GET | 事件流（注册/驱逐/租约/对账） |
