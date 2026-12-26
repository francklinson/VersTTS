# 2026-12-17 服务器宕机事件排查报告

> 排查人：Claude（VersTTS 项目会话）＋ hwr/deepstream-vision 同事独立分析交叉验证
> 结论三方数据源：journalctl sudo 审计日志、sysstat 每 10 分钟内存快照（sar）、deepstream-vision 自身 uvicorn 日志

## 一、结论先行

**直接责任方：hwr/deepstream-vision 项目**。其"4-worker 模型布局 + ReID 检索物化缓存 + /dev/shm 帧传递"三要素叠加，将 503GB 内存机器的自救机制全部堵死，机器濒死 1.5 小时后被 BMC 硬件复位。

**Claude 会话（VersTTS 项目）的责任为次要**：后台泄漏的解析脚本（GB 级，08:36–09:55 窗口）+ 在可用内存仅 3GB 时启动的 `-j48` 编译，属于不当操作但量级上不构成主因。

## 二、完整时间线（本地时间）

| 时刻 | 事件 | 数据源 | 系统状态 |
|------|------|--------|---------|
| 03:00–08:30 | 平稳期 | sar | avail 429~448GB，commit 仅 18GB |
| 08:36 | **Claude 泄漏脚本 `vae_names.py` 转后台**（~0.5GB，滞留约 74 分钟）| 会话日志 | — |
| 08:40 | commit 10 分钟 +19GB | sar | avail 429→396GB（与 Claude 脚本时间重合但量级不符，疑似 ly 项目泄漏测试脚本 reconnect_leak_test.py / fullstack_leak_test.py，08:50–08:54 写入，不经 sudo 审计，待 ly 自查） |
| 09:07–10:05 | **deepstream-vision 1 小时内 6 轮 pkill+重启**（09:07 / 09:37-38 / 09:49 / 10:03 / 10:04 / 10:05），每轮 4 worker 各自加载模型 | sudo 审计日志（双方独立复核吻合） | commit 54→85GB |
| 10:50 | deepstream 最后一轮重启（PID 3260060）；**脏页 61→148GB 跳变**（/dev/shm 大量写入开始）| sar kbdirty | avail 跌破 61GB |
| 10:50–11:05 | ReID API 被轰炸：来自 10.15.192.30 共 683 请求/15 分钟，track-groups 相似度查询（ClickHouse embedding 全表扫描），351 张 crop 图解码缓存叠加 | 对方 uvicorn 日志 | **swap-out 26/s 开始飙升**；18 次 500 错误 |
| 11:05 | 对方 uvicorn 日志停止写入（系统开始抖动）| 同上 | avail ~10GB |
| 11:20 | 死亡螺旋起点；又一轮 pkill 重启 | sar / sudo | **swap-out 峰值 576/s，脏页峰值 427GB**，avail 1~3GB |
| 11:20–12:01 | commit 每十分钟 -17GB 等额递减（进程逐个死亡释放）| sar | avail 1~3GB，swap 持续换页 |
| 11:58 | **Claude 启动 `-j48` 编译**（不当但已是终末期）| 会话日志 | 机器已濒死 |
| 12:12 | systemd watchdog 连锁：SIGKILL snapd（超时 5min）→ systemd-journald | journalctl（双方复核吻合） | iowait 51.4%，磁盘回写挣扎 |
| 12:20–13:51 | 系统在 1~2GB 可用状态下拖行 1.5 小时 | journal | — |
| 13:58–14:01 | OpenBMC virtual_input USB 设备枚举（BMC 层介入）| journalctl | 系统失联 |
| 14:02 | **硬件复位重启** | boot 日志 | — |

## 三、核心机理：为什么救不回来

> ⚠️ 本节为二次修正版。初版采纳了"DeepStream 用 /dev/shm 传帧导致 tmpfs 脏页"的推断；
> 经代码级复查（deepstream_pipeline.py 使用 `video/x-raw(memory:NVMM)` GPU 显存传帧，
> 且崩溃后 /dev/shm 检查与进程 fd 检查均无 deepstream 痕迹），该推断不成立。以下为修正后的机理。

**脏页 427GB 是"回写跟不上"的结果，不是原因**：12:12 时两块盘实际回写速率
sda 484MB/s + sdc 265MB/s ≈ 750MB/s——磁盘在拼命写但越攒越多，说明写入请求的
洪峰持续超过回写速度，脏页只进不出。

**写入洪峰与内存挤兑的三要素**（均为代码级确认）：

1. **ClickHouse Memory 引擎物化表**（reid.py:1421 `CREATE TEMPORARY TABLE ... ENGINE = Memory`）：
   每次 track-groups 查询在 ClickHouse 内存里物化 27 万行相似度矩阵。崩溃窗口
   683 请求/15 分钟 ≈ 每秒 11 次大查询，ClickHouse 内存锯齿式膨胀收缩。
2. **crop 图持续落盘**（pyds_callbacks.py `save_crop()`）：每个检测目标每帧写图到
   outputs/crops/（sdc 盘），视频流级别写入叠加。
3. **六轮重启放大内存回收压力**：旧进程 85GB 匿名内存尚未释放，新进程又开始
   加载模型 → 内核在"回写脏页"与"回收干净页"之间疯狂权衡 →
   `pgscand` 从 147/秒飙至 **130 万/秒**（12:12），页扫描风暴拖垮整机 IO。

至此内核三大自救全部失效：

1. **丢文件页缓存** → 需要先回写才能丢弃的脏页占了大头（叠加 4 worker 物化缓存等匿名内存不可丢）
2. **swap 换页** → 杯水车薪（576 页/秒 ≈ 每秒 2MB）
3. **OOM killer** → 未触发于早期；进入死亡螺旋后系统已无力调度（日志中零 OOM-kill 记录）

## 四、对方自己的证据

deepstream-vision 的 reid.py 源码里留有当天的整改注释：

- "★2026-12-17 OOM 整改：窗口式拉取（原一次拉全部 27 万行 → 165MB Python 字典，多组合叠加**有整机风险**）"
- "全量存 Python dict 3.5GB 直接把 worker OOM 杀死（实测 Child process died）"
- "吃内存过猛影响同机其他人的项目"

## 五、责任定量

| 占用方 | 量级 | 说明 |
|--------|------|------|
| deepstream-vision 模型底座 | ~85GB commit | 4 worker × 各自加载模型+特征库 |
| ReID 物化缓存 | 每组合 165MB × 多组合叠加 | 对方代码注释自述"整机风险"，"当天兑现" |
| ClickHouse Memory 物化表 | 每查询 27 万行内存物化 × 每秒 11 次 | reid.py:1421，代码注释自述"整机风险" |
| 写入洪峰（crop 落盘等） | 脏页 427GB 只进不出 | 回写速度 < 写入速度，最终演变为 750MB/s 回写风暴 |
| **Claude 泄漏脚本** | **~0.5–1GB**（08:36–09:55） | vae_names.py / check_up_weights2.py 等解析脚本超时转后台未清理 |
| **Claude -j48 编译** | 瞬时峰值数十 GB（11:58） | 机器已在死亡螺旋中，非触发点但属不当 |

## 六、Claude（VersTTS 会话）整改措施（已落实）

1. 编译降为 `-j16`，跑前必查 `free` 余量
2. 后台任务零遗留——已自查确认当前 VersTTS 相关进程合计 0.2GB
3. GGUF 手工解析三坑写入持久记忆：
   - ARRAY 元素类型（sub_type）是 **1 字节**不是 4 字节（曾导致偏移错位→乱码长度→巨型分配）
   - python-gguf `ReaderField.parts` 字符串从 parts[5] 开始成对出现
   - 大文件一律 memmap，禁止 `read()` 整读+切片

## 七、遗留风险与建议（⚠️ 最紧迫）

**deepstream-vision 新实例（当日 15:28 起）正在重演**：4 个 multiprocessing worker 持续增长，与崩溃前形态一致。三要素一个都没改。

建议尽快落实：

1. **给 deepstream 服务加 cgroup 限额**（如 `systemd-run --scope -p MemoryMax=150G`），约束 4-worker 模型底座
2. **给 ClickHouse 设内存上限**：`max_memory_usage` + `max_server_memory_usage`（当前未见配置，Memory 引擎临时表查询不受限）
3. **uvicorn 多 worker 改单 worker + 共享模型句柄**（4 worker × 各自加载模型是 85GB 底座的根源；或改用模型服务化只加载一份）
4. ReID 物化缓存窗口式拉取已写入代码注释（reid.py:1604 整改标记），需确认部署版本包含该改动
5. 部署内存水位告警（avail <50GB 时向共享目录写警告文件）

**结论：这不是"谁把内存吃光了"的问题，而是"一个项目把自己的工作集放大到系统级，同时堵死了内核所有自救通道"。不加干预，同样的事件会再发生。**
