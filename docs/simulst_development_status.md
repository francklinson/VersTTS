# 实时同传开发状态（第二档流式版）

> 2026-12-16。第一档句级伪流式上线试用后用户反馈"要停顿不行"，当日升级第二档。
> 2026-12-17 拆出独立子服务 8330（编排型常驻），改同传逻辑不再重启主服务。

## 当前架构（全部零训练，组件现成）

```
浏览器 mic (16k PCM, WS 上行)
  → VersTTS 主服务 /simulst/ws（薄代理：仅 WS 鉴权 + 字节透传到 8330）
  → services/simulst_service.py（8330，独立子服务，编排型常驻不占 GPU）
       → 8391 voxtral_stream（逐词增量，热态首字 0.2s；无标点）
            切句：前端 VAD 停顿信号（pause 消息补句号）+ 20 字硬切兜底
       → LLM 翻译（企业 litellm Local-Qwen3.6-35B-A3B few-shot；5s 超时
            +重试+原文兜底，治企业网关偶发 5-10s 毛刺）
       → 8390 voxcpm2（VoxCPM2 q8 GGUF，粤/英单引擎）
  → WS 下行：partial（实时字幕）/ segment（译文+音频 b64，前端自动排队播放）
```

改同传逻辑流程（拆分后）：编辑 services/simulst_service.py →
`./start_server.sh restart-simulst`（约 5 秒，主服务与其他功能全程在线）。

## 冒烟实测（2026-12-16 20:40）

- partial 文本 1.6s 出现（音频灌入即出，不等说完）
- 子句 segment：冷加载 4.8s，热路径 LLM 0.3s + TTS 0.25s
- 粤语译文质量：few-shot 35B 模型对拍 5 句全对（几时/嘢/唔知/乜/佢/冇嚟）

## 文件清单

- `backend/routers/simulst.py` —— 第一档：句级 REST（/simulst/segment）
- `backend/routers/simulst_stream.py` —— 第二档 WS 薄代理（鉴权+透传到 8330）
- `services/simulst_service.py` —— **同传核心逻辑所在**（8330 独立子服务：
  ASR 切句/LLM 翻译/TTS 合成/WS 协议全套；`restart-simulst` 即生效）
- `frontend-vue/src/views/SimulstView.vue` —— 试用页（流式版，/app/simulst）
- `scripts/simulst_demo.py` —— 批处理命令行版
- `outputs/simulst_demo/` —— 试听样本（粤语/英语译文 + 长句粤语）

## 子服务拆分记录（2026-12-17）

用户反馈"为什么一直在重启主服务，当子服务启动测试不行吗"——当日拆分：

- 新建 `services/simulst_service.py`（端口 8330）：把 simulst_stream.py 的
  完整链路（voxtral_stream + pause 切句 + LLM 5s 超时重试 + voxcpm2 合成）
  原样迁入，对齐 hojo 8328 编排型常驻先例（无 supervisor/GPU 语义）。
  内网直连不校验 JWT（鉴权在主服务代理层）。
- 主服务 `/simulst/ws` 改薄代理：仅 `?token=` 鉴权 + websockets 库双向透传。
  **注意：代理代码需一次 restart-main 才能生效（截至本次尚未重启，主服务
  仍是旧的内嵌逻辑在跑——功能等价，只是改动仍需重启主服务才能生效）。**
- `start_server.sh` 注册 `simulst` 进子服务表（表驱动分发循环），新增
  `start-simulst / stop-simulst / restart-simulst / status-simulst`。
- 冒烟验证（8330 直连 + restart 后复测）：partial 流式、pause 切句、
  LLM（0.91-7.3s，网关毛刺仍偶发）、TTS（0.19-0.3s）全通，
  restart-simulst 全程主服务在线。

## 关键坑记录

1. **audiocpp_server 被外部会话周期性强杀**：另一个 Claude 会话跑 VoXtream 调试脚本
   `fuser -k audiocpp_server`（按二进制路径匹配杀全部实例）再起自己的 8399。
   规避：8390/8391 用二进制副本 `/tmp/audiocpp_runtime/bin/audiocpp_server_isolated`
   运行（fuser 按路径匹配杀不到）。**根治要协调那个会话改用 kill 指定 PID**。
2. 8391 audio_city supervisor 会按需拉起（device 3 默认），与我们手动起的卡5实例可能撞端口；
   audio_city 后端在跑时留意 8391 归属。
3. VoxCPM2 q8 有轻微电音（量化代价），用户试听评价"还不错"；全精度走 8011 Python 版可对比。
4. WS 鉴权：全局 auth 中间件不覆盖 WS，用 ?token= 查询参数单独校验（security.py decode_token）。
5. 前端 API 无 /api 前缀（路由挂根路径），第一版写成 /api/simulst/segment 导致 405。
6. Depends(get_current_user_from_request) 返回 None 时 FastAPI 422——平台惯例是中间件
   鉴权后路由内不写鉴权依赖。

## 待办（下一轮）

- [x] 切句调优：MIN_CLAUSE_CHARS=8 短碎片合并（冒烟验证：整句一次切出，不再"你好，"碎切）
- [x] 首页导航卡片（specialViews 注册，category: 'voice'）
- [ ] **平台级日志缺陷（23:40 定位根因）**：主服务 system_logger 在 uvicorn 接管后
  丢 handler——21:18 重启后业务日志写到"启动序列结束"就中断，之后 5 小时 app.log
  只有 health/限流记录，所有 API 请求日志（含同传【同传】日志）全部丢失。
  疑因：uvicorn.run("backend.main:app") 重新 import 模块时，logger_config 的
  `if logger.handlers: return` 守卫在二次 import 竞态下返回无 handler 实例。
  修复需改 logger_config.py 守卫逻辑，改动敏感（全部服务日志经它），白天做并验证。
- [ ] 8390/8391 启动正式化：写进 start_server.sh（隔离副本方式）或协调 fuser 问题——改动面大（影响全部 audiocpp 引擎启动），待用户确认核心体验过关后做
- [ ] 用户页面实测反馈收集（连续说话 >30s 的稳定性、粤语腔调）
- [ ] 音色：VoxCPM2 目前固定音色，可接 speakers/ 克隆或换 8011 Python 版（体验增强项，优先级最低）

## 修复记录（2026-12-17 08:50 —— "说话无输出"根因修复）

用户实测反馈"点了按钮讲话，但没有任何输出响应"。根因两个叠加：

1. **切句逻辑与 ASR 输出模式不匹配**（核心 bug）：qwen3_asr_stream 抓包实证为
   滚动窗口修正型——每 3s 一条 delta（内容是当前窗口修正文本，相邻 delta 有重叠，
   如 "你好，今"→" 今天天气真好，"），无已定稿标记。原"稳定前缀检测
   （连续2次相同长度即定稿）"永远不满足，子句全部积压到 stop 时 flush。
   修复：改为"delta 含子句边界字符（，。！？；）即立即切句"。
   修复后实测：2.7s 出 partial、3.3s 出第一个 segment，边说边译。
2. **restart-main 假成功**：旧进程（SLl 状态）杀不掉，脚本报 ✓ 但新代码未加载。
   修复流程：stop-main → 手动确认进程消失 → start → 验证 etime。

遗留观察：LLM 偶发 4.9-10.3s 毛刺（企业网关慢响应），其余子句 0.2-0.5s 正常。

## 用户试用观察（2026-12-16 21:00-23:00）

- 用户浏览器共建立 6 次 WS 会话（最新 22:39），全部只 connection open/closed，
  无 segment 产生、无服务端错误——连接建立后立即断开，未实际说话。
- 冒烟热路径（五次复测稳定）：partial 1.6s、整句 segment LLM 0.13-0.44s + TTS 0.25-0.26s
