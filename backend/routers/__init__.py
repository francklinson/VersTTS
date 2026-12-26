#!/usr/bin/env python3
"""
API 路由模块
"""

from fastapi import APIRouter

from .health import router as health_router
from .simul_proxy import router as simul_proxy_router
from .auth import router as auth_router
from .speakers import router as speakers_router
from .tts import router as tts_router
from .batch import router as batch_router
from .reference_voices import router as reference_voices_router
from .recording_scripts import router as recording_scripts_router
from .system import router as system_router
from .concurrency import router as concurrency_router
from .task_queue import router as task_queue_router
from .events import router as events_router
from .services import router as services_router
from .leaderboard import router as leaderboard_router

# 主路由
router = APIRouter()

# 注册子路由
router.include_router(health_router, tags=["Health"])
router.include_router(simul_proxy_router, tags=["Simul-Proxy"])
router.include_router(auth_router, prefix="/auth", tags=["Auth"])
router.include_router(speakers_router, prefix="/speakers", tags=["Speakers"])
router.include_router(tts_router, prefix="/tts", tags=["TTS"])
router.include_router(batch_router, prefix="/tts/batch", tags=["Batch"])
router.include_router(reference_voices_router, prefix="/reference_voices", tags=["Reference Voices"])
router.include_router(recording_scripts_router, prefix="/recording_scripts", tags=["Recording Scripts"])
router.include_router(system_router, prefix="/system", tags=["System"])
router.include_router(concurrency_router, prefix="/concurrency", tags=["Concurrency"])
router.include_router(task_queue_router, prefix="/tasks", tags=["Task Queue"])
router.include_router(events_router, prefix="/tasks", tags=["Task Events"])
router.include_router(services_router, prefix="/services", tags=["Services"])
router.include_router(leaderboard_router, prefix="/leaderboard", tags=["Leaderboard"])

__all__ = ['router']
