#!/usr/bin/env python3
"""
VersTTS 模块化后端服务主入口
支持: ChatTTS, CosyVoice, F5-TTS, Qwen3-TTS, OpenVoice, GPT-SoVITS, VoxCPM, IndexTTS, FireRedTTS2

使用方法:
    python -m backend.main
    或
    uvicorn backend.main:app --host 0.0.0.0 --port 8000
"""

import os
import sys

# ========== 离线部署环境变量配置 ==========
# 必须在导入任何依赖 HuggingFace 的库之前设置
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 设置项目内 HuggingFace 缓存目录（优先使用项目内缓存）
HF_CACHE_PATH = os.path.join(PROJECT_ROOT, "models", "hf_cache")
if os.path.exists(HF_CACHE_PATH):
    # 如果项目内有缓存目录，强制使用它
    os.environ['HF_HOME'] = HF_CACHE_PATH
    os.environ['HUGGINGFACE_HUB_CACHE'] = HF_CACHE_PATH
    os.environ['TRANSFORMERS_CACHE'] = os.path.join(PROJECT_ROOT, "models", "transformers_cache")
    print(f"[配置] 使用项目内 HF 缓存: {HF_CACHE_PATH}")

# 检查是否启用离线模式
if os.environ.get('TRANSFORMERS_OFFLINE') == '1' or os.environ.get('HF_HUB_OFFLINE') == '1':
    print("[离线部署] 检测到离线模式环境变量，禁用HuggingFace在线访问")
    os.environ['HF_HUB_OFFLINE'] = '1'
    os.environ['HF_DATASETS_OFFLINE'] = '1'
    os.environ['TRANSFORMERS_OFFLINE'] = '1'
    os.environ['HF_HUB_DISABLE_DOWNLOADS'] = '1'

# 打印当前缓存配置
if 'HF_HOME' in os.environ:
    print(f"[配置] HF_HOME: {os.environ['HF_HOME']}")

# ========== torch.compile 编译进程数限制 ==========
# VoxCPM 等引擎使用 torch.compile，Inductor 默认启动 min(32, CPU核数) 个
# compile_worker 子进程并行编译。设为 1 时走主进程内同步编译，不创建任何子进程。
# 代价: 首次冷启动编译变慢；命中 Inductor 磁盘缓存后的启动几乎不受影响。
# 必须在导入 torch 之前设置（import transformers 会间接导入 torch）
os.environ.setdefault('TORCHINDUCTOR_COMPILE_THREADS', '1')

# ========== Transformers 兼容性补丁 ==========
# 必须在导入 transformers 之前加载
try:
    import transformers

    # 添加 rope_config_validation (CosyVoice 需要)
    if not hasattr(transformers.modeling_rope_utils, 'rope_config_validation'):
        def rope_config_validation(config):
            pass

        transformers.modeling_rope_utils.rope_config_validation = rope_config_validation
        print("[API Server] CosyVoice rope_config_validation patch loaded")
except Exception as e:
    print(f"[API Server] Warning: Failed to load CosyVoice compatibility patch: {e}")

# ========== 路径配置 ==========
sys.path.insert(0, PROJECT_ROOT)

# PyJWT 安装在 lib/auth_deps（venv site-packages 属 root 不可写），
# 必须在 import backend.core.security 之前加入 sys.path。
_AUTH_DEPS = os.path.join(PROJECT_ROOT, "lib", "auth_deps")
if os.path.isdir(_AUTH_DEPS) and _AUTH_DEPS not in sys.path:
    sys.path.insert(0, _AUTH_DEPS)

# ========== 导入应用组件 ==========
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, RedirectResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException

from backend.logger_config import OperationLogger, system_logger, get_uvicorn_log_config
from backend.config import (
    PROJECT_ROOT, 
    setup_algorithm_paths, 
    ensure_directories,
    OUTPUTS_DIR
)
from backend.core import lifespan
from backend.routers import router as api_router

# 导入任务队列和处理器（启动时自动注册）
from backend.task_queue import task_queue
from backend import task_handlers

# 记录项目启动
OperationLogger.log_init_start()

# 设置算法路径
setup_algorithm_paths()

# ========== FastAPI 应用 ==========
app = FastAPI(
    title="VersTTS API (Modular)",
    description="统一文本转语音API服务 - 模块化重构版",
    version="2.0.0",
    lifespan=lifespan
)

# CORS 配置
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Session-ID", "X-RateLimit-Limit", "X-RateLimit-Remaining"]
)

# 并发控制中间件
from backend.core.concurrency import concurrency_middleware
app.middleware("http")(concurrency_middleware)

# 全局鉴权中间件：CAS 代理验密码签发的 JWT 校验（白名单放行登录/健康检查/静态资源）。
# 注意 FastAPI 中间件执行顺序：通过 app.middleware("http")(m) 添加的中间件，
# 后添加的先执行（最外层）。鉴权需先于并发限流，故在此后添加。
from backend.core.auth_middleware import auth_middleware
app.middleware("http")(auth_middleware)

# 前端静态资源缓存中间件：
# 1. HTML 强制 no-cache（/pages/*.html 无版本号查询参数，避免强缓存旧页面）。
# 2. /assets/ 下的 CSS/JS/图片/字体等设长缓存——这些资源在页面里均带 ?v= 版本号
#    引用（如 common.css?v=7），内容变更会同步更新版本号使 URL 改变，故可安全长缓存，
#    整页跳转时省去重复下载 44KB CSS / 17KB JS 等开销。
@app.middleware("http")
async def static_cache_middleware(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    # HTML 一律不缓存
    if path.endswith(".html"):
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
        return response
    # /assets/ 下非 HTML 静态资源长缓存（1 年）
    if path.startswith("/assets/"):
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return response

# 注册 API 路由
app.include_router(api_router)

# 静态文件服务 - 音频输出
if os.path.exists(OUTPUTS_DIR):
    app.mount("/audio", StaticFiles(directory=OUTPUTS_DIR), name="audio")

# 旧 frontend/ 已下线（2026-10-18，Vue 前端设为默认后）：不再挂载静态资源，
# 旧 URL 由下方路由 301 到 /app/ 对应页，目录保留在仓库中可随时回退。

# Vue 新前端（frontend-vue 构建产物）。/app/ 前缀提供 SPA，与旧 frontend/ 并存：
# 构建：cd frontend-vue && npm run build；访问 https://<host>:8006/app/
# SPA 回退：直接访问 /app/tasks 等深层路由时静态文件不存在，回退到 index.html
# 由 vue-router 接管（history 模式）。assets/ 下的真实资源仍走静态文件。
vue_dist_dir = os.path.join(PROJECT_ROOT, "frontend-vue", "dist")
if os.path.isdir(vue_dist_dir):
    class VueSPAFiles(StaticFiles):
        """404 时回退 index.html（SPA history 路由）。
        StaticFiles.get_response 对不存在的路径抛 starlette.exceptions.HTTPException(404)
        （不是 fastapi.HTTPException——那是它的子类，except 子类捕获不到基类实例），
        故按状态码捕获后改发 index.html。"""
        async def get_response(self, path: str, scope):
            try:
                return await super().get_response(path, scope)
            except StarletteHTTPException as exc:
                if exc.status_code == 404:
                    return await super().get_response("index.html", scope)
                raise

    app.mount("/app", VueSPAFiles(directory=vue_dist_dir, html=True), name="vue-app")

# 天梯榜示例音频（评测落盘的 wav，<audio> 标签无法带 Authorization 头，走静态挂载）
leaderboard_audio_dir = os.path.join(PROJECT_ROOT, "records", "leaderboard")
if os.path.isdir(leaderboard_audio_dir):
    app.mount("/leaderboard-audio", StaticFiles(directory=leaderboard_audio_dir), name="leaderboard-audio")


# ========== 根路由 - 默认进 Vue 前端（自带登录守卫，未登录跳 /app/login） ==========
@app.get("/")
async def root():
    """根路径重定向到 Vue 前端"""
    return RedirectResponse(url="/app/")


# ========== 旧前端 URL → Vue 前端 301（frontend/ 已下线，收藏夹/历史记录不失效） ==========
# 旧页面 → Vue 路由的映射。/pages/ 下其余页面（如 speaker.html）统归 /app/ 首页。
_LEGACY_PAGE_MAP = {
    "/index.html": "/app/",
    "/login.html": "/app/login",
    "/app.html": "/app/",
    "/pages/index.html": "/app/",
    "/pages/tasks.html": "/app/tasks",
    "/pages/leaderboard.html": "/app/leaderboard",
    "/pages/device.html": "/app/device",
    # 引擎页：通用引擎 → /app/engine/<key>，特殊视图按 Vue 路由
    "/pages/auk.html": "/app/auk",
    "/pages/breeze.html": "/app/engine/breeze",
    "/pages/cosyvoice.html": "/app/engine/cosyvoice",
    "/pages/dasheng.html": "/app/dasheng",
    "/pages/dotstts.html": "/app/engine/dotstts",
    "/pages/drama3.html": "/app/engine/drama3",
    "/pages/fcosyvoice.html": "/app/engine/fcosyvoice",
    "/pages/fireredtts3.html": "/app/engine/fireredtts3",
    "/pages/fishspeech.html": "/app/engine/fishspeech",
    "/pages/gptsovits.html": "/app/engine/gptsovits",
    "/pages/indextts.html": "/app/engine/indextts",
    "/pages/mingtts.html": "/app/engine/mingtts",
    "/pages/meanvc.html": "/app/vc/meanvc",
    "/pages/omnivoice.html": "/app/engine/omnivoice",
    "/pages/pilottts.html": "/app/engine/pilottts",
    "/pages/qwen3tts.html": "/app/engine/qwen3tts",
    "/pages/seedvc.html": "/app/vc/seedvc",
    "/pages/sovits.html": "/app/sovits",
    "/pages/vevo.html": "/app/vc/vevo",
    "/pages/voxcpm.html": "/app/engine/voxcpm",
    "/pages/yue.html": "/app/yue",
    "/pages/acemusic.html": "/app/acemusic",
    # 旧引擎无 Vue 对应页（模型未实现，正式项目中不可用），归首页
    "/pages/chattts.html": "/app/",
    "/pages/f5tts.html": "/app/",
    "/pages/fireredtts.html": "/app/",
    "/pages/openvoice.html": "/app/",
}


@app.api_route("/{legacy_path:path}", methods=["GET"], include_in_schema=False)
async def legacy_page_redirect(legacy_path: str):
    """旧 frontend/ 页面 301 到 Vue 前端对应路由；未知路径 404。
    仅处理 HTML 页面；旧 /assets/、/pages/ 下的 JS/CSS 一并归位避免 404 噪音。"""
    path = f"/{legacy_path}"
    if path in _LEGACY_PAGE_MAP:
        return RedirectResponse(url=_LEGACY_PAGE_MAP[path], status_code=301)
    # 旧页面引用的静态资源（common.js 等）：直接 204，浏览器反正已在跳转页
    if path.startswith(("/assets/", "/pages/")) and not path.endswith(".html"):
        return Response(status_code=204)
    if path.startswith("/pages/") and path.endswith(".html"):
        return RedirectResponse(url="/app/", status_code=301)
    # 本路由是 GET 兜底，会抢在 FastAPI 的自动补斜杠重定向之前命中
    # （如 /speakers 实际路由是 /speakers/）。先查补斜杠后是否存在真实
    # 路由，存在则 307 转发，恢复被本兜底路由遮蔽的斜杠重定向行为。
    redirected = path + "/"
    for route in app.routes:
        methods = getattr(route, "methods", None)
        if methods and "GET" in methods and getattr(route, "path", None) == redirected:
            return RedirectResponse(url=redirected, status_code=307)
    raise HTTPException(status_code=404, detail="页面不存在")


@app.get("/favicon.ico")
async def favicon():
    """网站图标——统一用 Vue 前端的 logo"""
    logo = os.path.join(vue_dist_dir, "logo.svg")
    if os.path.exists(logo):
        return FileResponse(logo, media_type="image/svg+xml")
    return Response(status_code=204)


# ========== 主函数 ==========
if __name__ == "__main__":
    import uvicorn
    
    # 确保必要的目录存在
    ensure_directories()
    
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", 8000))
    
    system_logger.info(f"【服务启动】启动VersTTS模块化服务 at {host}:{port}")
    
    uvicorn.run(
        "backend.main:app",
        host=host,
        port=port,
        reload=False,
        log_level="info",
        log_config=get_uvicorn_log_config(),
    )
