# 修复 fishspeech（及所有任务队列页面）轮询 403 导致永远显示"等待执行"

## 根因
- 后端 `get_user_id`（backend/routers/task_queue.py:114）用 `request.client.host`（客户端 IP）做任务归属鉴权。
- 日志证据：fishspeech 任务提交来自 `10.15.168.181`，但轮询 `/tasks/{id}/status` 来自 `127.0.0.1`（IP 漂移）。
- IP 不一致 → 后端返回 403 `无权访问此任务` → 前端 `data.status` 为 undefined，不匹配 completed/failed/processing 任何分支 → 永远停在"⏳ 任务已提交到队列，正在等待执行..."。
- 任务在后端实际已正常完成。

## 方案：前端注入稳定 X-User-ID，消除对 client IP 的依赖

### 改动 1：frontend/assets/js/common.js（唯一改动点）
在文件顶部（`const VersTTS = {...}` 之前）增加：

1. **会话级稳定 user_id**：从 `sessionStorage.getItem('versTTS_user_id')` 读取；若无则生成一个随机 ID（如 `uid_` + 随机串）并存入 sessionStorage。整个浏览器会话稳定。
2. **monkey-patch `window.fetch`**：保存原始 `fetch`，包装一层：
   - 只对**同源**请求注入 `X-User-ID` 头（避免影响跨域）。
   - 若调用方已显式设置 `X-User-ID`，不覆盖。
   - 其余行为完全不变（headers/body/method 透传）。
3. 暴露 `VersTTS.getUserId()` 供需要时读取。

### 为什么不动后端
- `get_user_id` 已优先读 `X-User-ID` 头（task_queue.py:117）。前端带上后，提交与轮询的 user_id 强制一致，彻底规避 IP 漂移。
- 不改鉴权语义，不放宽权限，安全等价。

### 影响面
- 所有引用 common.js 的 8 个任务队列页面（fishspeech/dotstts/gptsovits/omnivoice/qwen3tts/cosyvoice/voxcpm/pilottts）零改动即受益。
- login.html 不引用 common.js，不受影响。
- 不影响 FormData 上传（fetch 自动处理 Content-Type，额外加一个自定义头无副作用）。

### 验证
- 重启/刷新前端，提交一个 fishspeech 任务，观察：
  - 浏览器 Network 面板：提交与轮询请求均带 `X-User-ID` 头且值一致。
  - 不再返回 403；任务完成后前端正常显示结果。
- 后端日志：`GET /tasks/.../status` 返回 200。

### 不在本次范围
- 后端 `get_user_id` 的 IP 兜底逻辑保留（其它非 common.js 入口仍可用）。
- 不改各页面轮询代码。
