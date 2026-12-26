#!/usr/bin/env python3
"""
VersTTS 全局鉴权中间件

对所有 API 请求校验 JWT（CAS 代理验密码签发），白名单路径放行。
策略（见 cas-auth-integration-guide.md + 项目决策）：
- 白名单：前端静态页/资源、/health、登录相关、静态音频挂载 /audio/、SSE。
- 其余所有 API：从 Authorization 头或 ?token= 取 JWT；失败 → 401；成功 →
  把重建的 User 挂到 request.state.user，供下游端点读取（替代逐个 Depends）。
- 管理员写接口的 is_admin 校验由各端点用 require_admin 依赖单独把关，
  不在中间件里硬编码 admin 路径列表。
"""

from fastapi import Request
from fastapi.responses import JSONResponse

from backend.config import CAS_ENABLED
from backend.core.security import get_current_user_from_request

# 路径前缀白名单（这些路径不校验 JWT）
# 说明：登录页/根路径/挂载目录（/assets /pages /audio）无需鉴权；
# /health 每页初始化都调且无敏感信息，免认证；
# /auth/login、/auth/config 是登录流程本身，必须免认证。
# 注意：/app/ 页面本体免认证放行——真正的登录态校验由 Vue 路由守卫
#       （检查 token + 调 /auth/me）兜底。原因：浏览器地址栏直达
#       window.location.href 跳转均无法携带自定义 Authorization 头
#       （token 存在 localStorage），服务端对页面导航请求永远拿不到 token；
#       若服务端强制 302 跳登录，会与 login 页「有 token 跳首页」逻辑互相
#       踢回，形成无限刷新。故页面放行，靠 JS + API 层 401 把关。
# 旧 frontend/ 已下线（2026-10-18）：/index.html、/pages/ 等路径现在是
# 301 重定向到 /app/，不再返回页面内容，留在白名单仅减少跳转前的 401 噪音。
PUBLIC_PREFIXES = (
    "/audio/",          # <audio>/下载走此静态挂载，无法设 Authorization 头
    "/leaderboard-audio/",  # 天梯榜示例音频，同为 <audio> 静态挂载
    "/pages/",          # 旧 frontend/ 页面路径：现在是 301 到 /app/，放行让跳转可达
    "/app/",            # Vue 前端 SPA 静态资源（html=True 挂载）；
                        # 页面放行，靠 JS + API 层 401 把关
    "/favicon.ico",
    "/simul/",          # Simul-interpreter 反代：独立系统自带 token 鉴权
                        # （SIMUL_ACCESS_TOKEN 未设时本机开放），主服务只做转发
    "/services/",       # 内部服务间通信：子服务/主进程内模型向主服务注册+心跳，
                        # 无法携带用户 JWT（非浏览器请求），CAS 接入前本就免鉴权。
                        # 放行 register/heartbeat/evict/list/status 等资源管理接口。
)

PUBLIC_EXACT_PATHS = {
    "/",
    "/login.html",   # 旧页面路径：301 → /app/login
    "/index.html",   # 旧页面路径：301 → /app/
    "/app.html",     # 旧页面路径：301 → /app/
    "/app",          # Vue SPA 无尾斜杠访问；带斜杠走 /app/ 前缀放行
    "/simul",
    "/health",
    "/auth/login",
    "/auth/config",
}


def _is_public(path: str) -> bool:
    if path in PUBLIC_EXACT_PATHS:
        return True
    for p in PUBLIC_PREFIXES:
        if path.startswith(p):
            return True
    return False


async def auth_middleware(request: Request, call_next):
    """全局 JWT 鉴权门禁。"""
    path = request.url.path

    # 白名单直接放行
    if _is_public(path):
        return await call_next(request)

    # 校验 JWT（Authorization 头优先，回退 ?token=）
    user = get_current_user_from_request(request)
    if user is None:
        return JSONResponse(
            status_code=401,
            content={"detail": "未登录或登录已过期"},
            headers={"WWW-Authenticate": "Bearer"},
        )

    # 注入当前用户，供下游端点用 request.state.user 读取
    request.state.user = user
    return await call_next(request)
