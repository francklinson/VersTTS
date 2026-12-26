# 子服务子进程隔离改造（全量 18 服务，照 fcosyvoice supervisor 模式）

## 背景与目标

动态选卡每次换卡会在旧卡上留一份 ~400MB CUDA 上下文，进程内无法销毁（CUDA 无运行中销毁
context 的安全 API），只有进程退出才回收。fcosyvoice 已验证的解法：**模型加载/推理跑在子
进程里，卸载 = 杀子进程**，上下文归零。

## 架构（照抄 fcosyvoice 的 supervisor/worker 二层结构）

```
改造前（进程内）：
breeze_service.py 进程 = FastAPI + 模型 + CUDA 上下文（换卡叠加残留）

改造后（supervisor/worker）：
breeze_service.py（supervisor，8317，不 import torch，~0 显存）
  ├─ 选卡（gpu_picker 查询原语，不改 CUDA_VISIBLE_DEVICES 限制）
  ├─ 拉起 worker 子进程：CUDA_VISIBLE_DEVICES=<选中卡> <python> <service>_service.py --worker --port <动态端口>
  ├─ 透明转发全部业务端点到 worker（/generate /convert /tts ...）
  ├─ 空闲 900s 杀子进程（上下文彻底归零）
  ├─ 心跳上报（nvidia-smi 按进程树统计，即现有 query_self_voice_mb 逻辑）
  └─ /model/unload = 杀子进程（OOM 驱逐链路语义不变）
worker 子进程（动态端口 8400-8499）
  └─ 现有 FastAPI 全部业务逻辑 + 模型，改动最小（见下）
```

## 关键设计决策

1. **单文件，`--worker` 参数分叉**：不新增 worker 文件。每个 `*_service.py` 顶部检测
   `--worker` argv：有则跳过 supervisor 逻辑直接跑现有业务 app（现状代码几乎原样），
   无则跑 supervisor app。主服务/启动脚本仍只认识这一份文件。

2. **worker 端口动态分配**（8400-8499，复用 fcosyvoice 经验：worker 端口不需要固定，
   supervisor 自己知道）。**对外端口不变**——主服务 task_handlers、前端、批量路由全部
   继续打 8300-8319 supervisor 端口，零改动。

3. **转发用 httpx/aiohttp 代理**：supervisor 把业务端点（除 /health /model/load
   /model/unload /model/status /services 心跳类）原样转发到 worker（Form/JSON/文件字段
   透传）。fcosyvoice 是单端点手写转发；这里是通用 proxy 装饰器，一次写好 18 处复用。

4. **选卡注入方式变化**：现在 worker 是 supervisor 拉起的子进程，选卡结果通过
   `CUDA_VISIBLE_DEVICES=<选中卡>` 注入子进程环境（fcosyvoice 同款）。worker 内
   gpu_picker 的 ensure_gpu_for_load 变为单卡直通（可见卡=选中卡）。**不改候选卡范围**
   ——supervisor 每次 spawn 前重新跑 gpu_picker 全候选选卡。

5. **状态类端点 supervisor 自己实现**：/health（worker 存活探测 + worker /health 转发）、
   /model/status（worker 在跑 + 注册表数据聚合）、/model/unload（杀进程）。语义与现有
   主服务驱逐/倒计时链路完全兼容（idle_timeout 心跳字段保留）。

6. **sovits 训练特例**：训练 subprocess 由 worker 内管理（现状不变），训练期间
   idle 卸载跳过（现状已有 _train_state 判断，保留）。训练状态查询 /train/status
   在 worker 被杀后由 supervisor 返回上次缓存状态 + "未运行"。训练开始会触发 worker
   拉起，所以训练数据不会丢。

7. **yue 特例**：独立 venv（envs/YuE/.venv py3.12），worker 拉起命令用 YUE_VENV 解释器
   （start_server.sh 已有该变量，supervisor 读环境变量）。

8. **冷启动代价**：worker spawn + 模型加载，比进程内懒加载多 ~2-5s 进程创建开销。
   可接受（fcosyvoice 已验证 240s 加载场景无碍）。

9. **preload 兼容**：start_server.sh 的 PRELOAD_* 通过现有 /model/load 端点触发
   supervisor 拉起 worker，无需改脚本逻辑。

## 实施步骤（分批提交，每批冒烟验证）

### 第一批：公共 supervisor 框架 + 试点 2 个服务
1. 新建 `backend/core/service_supervisor.py`：通用 supervisor 库
   - spawn/kill worker 进程树（psutil 组杀，fcosyvoice _kill_fcv 移植）
   - 动态端口分配（8400-8499 探测空闲）
   - 通用端点转发代理（Form/JSON 透传）
   - idle 循环 + 心跳（含 idle_timeout 字段、unload_in 倒计时链路）
   - 选卡（gpu_picker 查询原语按路径加载，supervisor 不 import torch）
2. 改造 `breeze_service.py`（8317）：拆 supervisor 入口 + worker 入口
   （`--worker` 分叉），删进程内模型代码的 supervisor 路径引用
3. 改造 `dasheng_service.py`（8312）：同上（这两个是上下文叠加最严重的：breeze
   换过 3 次卡、dasheng 残留过 10.4GB 僵尸缓存）
4. 重启这两个服务，冒烟：生成 → 倒计时 → 到期自动杀 → nvidia-smi 归零验证

### 第二批：推广到其余 13 个标准服务
cosyvoice/dotstts/voxcpm/qwen3tts/indextts/gptsovits/omnivoice/pilottts/
fireredtts3/seedvc/vevo/meanvc/auk/fishspeech（fishspeech 的 _need_mb 动态门槛
逻辑搬到 supervisor）

### 第三批：特例服务
- yue（独立 venv 解释器）
- sovits（训练端点状态缓存 + 训练期间不杀 worker）

### 第四批：收尾
- `start_server.sh`：restart 清理 worker 残留进程（do_stop 已按进程组杀，确认覆盖）
- `backend/routers/system.py` `_service_ram_mb_by_pattern`：worker 进程 cmdline
  仍是 `*_service.py --worker`，归组逻辑兼容（`endswith("_service.py")` 不变，验证）
- 全量冒烟 `scripts/smoke_all_engories.py` + 设备管理页核对（显存列、倒计时列、
  卸载后归零——这次是真正归零，上下文不再残留）

## 风险与对策
- **转发代理的字段丢失**（Form 文件字段、大小写）：通用代理写完后用冒烟脚本全字段
  打一遍；smoke_all_engines 已覆盖 36 用例
- **worker 崩溃即服务不可用**（原来进程内崩溃也一样）；supervisor 加 respawn-on-demand
  （下次请求自动重新拉起，fcosyvoice ensure_loaded 同款语义）
- **sovits 训练中断**：训练期间 idle 跳过已有；手动 /model/unload 在训练进行中返回
  400 拒绝（新增守卫）
- **18 个服务全改的回归面**：分批提交 + 每批冒烟，最后全量 smoke

## 实施进度

### 第一批 ✅（2026-10-17，commit 4491f55）
- [x] backend/core/service_supervisor.py（WorkerProc + build_supervisor_app）
- [x] breeze_service.py 改造完成并 E2E 验证
- [x] dasheng_service.py 改造完成并 E2E 验证
- [x] 冒烟：生成✅ 心跳(vram 8240MB/倒计时)✅ 主动卸载零残留✅
      SIGKILL worker 后 respawn-on-demand✅
- [ ] 到期自动杀（900s idle）验证 —— 进行中

### 第二批 ✅（2026-10-17，commit 1c02414）
- [x] 14 个标准服务全部迁移（cosyvoice/dotstts/voxcpm/qwen3tts/indextts/
      gptsovits/omnivoice/pilottts/fireredtts3/seedvc/vevo/meanvc/auk/fishspeech）
- [x] 框架修复：worker 端口按服务名确定性分配（并发 spawn TOCTOU 竞态）；
      心跳 model_loaded 改读 worker /health 真实权重状态（防加载中被误驱逐）
- [x] gptsovits worker 分支 cuda:0（local_index 单卡必炸）
- [x] 冒烟 12/14 通过（auk/fishspeech 需 17GB 空闲卡，待补测）
- [ ] voxcpm base 模式 device-side assert 为存量 bug（voice_design 正常），另行排查

### 第三批 ✅（2026-10-17，commit a8df1bb）
- [x] yue：supervisor 以文件路径加载框架（不依赖 backend 包），worker 用独立
      venv 解释器（YuE/.venv py3.12+torch2.10）；E2E 歌曲生成 24.76s ✅
- [x] sovits：训练守卫（guard_unload 查 worker /train/status，训练态拒绝
      idle 杀与 OOM 驱逐）+ GET 代理（/models /train/status /train/datasets，
      未运行时 503 不拉起）；E2E 注册/心跳 ✅
- [x] gptsovits GET 代理 /versions ✅
- [x] 框架修复：_proxy 成功转发后刷新 worker.last_used（vevo/meancv 曾
      unload_in=0 秒杀循环）；GET 代理 handler 改 async 直调（原
      lambda+ensure_future 在 AnyIO 线程炸 "no current event loop"）
- [x] 自然 900s 到期验证 ✅（后台检查确认 worker 全灭、nvidia-smi 零残留）

### 第四批 ✅（2026-10-17）
- [x] 框架修复：get_proxy_paths=None 时 for 循环炸 TypeError（16 服务启动
      即崩）——改 `or []`
- [x] 全量部署：18 个 supervisor 全部运行新框架，注册表 19 项心跳正常，
      空闲态全部 vram=0，nvidia-smi 零残留（GPU 上只剩外部进程）
- [x] 冒烟：breeze tts_plain 经主服务任务队列 → supervisor → worker 全链路 ✅
      （worker 落 GPU7，model_loaded=true，last_used 刷新，900s 倒计时跳动）
- [x] fcosyvoice supervisor 重启拉平到新框架（8319）
- [x] start_server.sh do_restart 链路复查无误：restart 本身成功（主服务与
      子服务都正确拉起），16 服务崩因就是 get_proxy_paths TypeError；
      此前误判的"46 天主进程"实为外部 58273 端口服务（pyenv python）
- [ ] auk/fishspeech 冒烟待补（需 ≥17GB 空闲卡）
- [ ] sovits convert 冒烟待补（需已训练模型）
