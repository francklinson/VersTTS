#!/usr/bin/env python3
"""
TTS 路由模块
"""

from fastapi import APIRouter

from .chattts import router as chattts_router
from .cosyvoice import router as cosyvoice_router
from .f5tts import router as f5tts_router
from .qwen3tts import router as qwen3tts_router
from .openvoice import router as openvoice_router
from .gptsovits import router as gptsovits_router
from .voxcpm import router as voxcpm_router
from .indextts import router as indextts_router
from .fireredtts import router as fireredtts_router
from .fireredtts3 import router as fireredtts3_router
from .omnivoice import router as omnivoice_router
from .pilottts import router as pilottts_router
from .dotstts import router as dotstts_router
from .fishspeech import router as fishspeech_router
from .seedvc import router as seedvc_router
from .meanvc import router as meanvc_router
from .vevo import router as vevo_router
from .sovits import router as sovits_router
from .auk import router as auk_router
from .yue import router as yue_router
from .dasheng import router as dasheng_router
from .fcosyvoice import router as fcosyvoice_router
from .audiocpp_vc import router as audiocpp_vc_router
from .acemusic import router as acemusic_router

# TTS 主路由
router = APIRouter()

# 注册各引擎路由
router.include_router(chattts_router, prefix="/chattts")
router.include_router(cosyvoice_router, prefix="/cosyvoice")
router.include_router(f5tts_router, prefix="/f5tts")
router.include_router(qwen3tts_router, prefix="/qwen3tts")
router.include_router(openvoice_router, prefix="/openvoice")
router.include_router(gptsovits_router, prefix="/gptsovits")
router.include_router(voxcpm_router, prefix="/voxcpm")
router.include_router(indextts_router, prefix="/indextts")
router.include_router(fireredtts_router, prefix="/fireredtts")
router.include_router(fireredtts3_router, prefix="/fireredtts3")
router.include_router(omnivoice_router, prefix="/omnivoice")
router.include_router(pilottts_router, prefix="/pilottts")
router.include_router(dotstts_router, prefix="/dotstts")
router.include_router(fishspeech_router, prefix="/fishspeech")
router.include_router(seedvc_router, prefix="/seedvc")
router.include_router(meanvc_router, prefix="/meanvc")
router.include_router(vevo_router, prefix="/vevo")
router.include_router(sovits_router, prefix="/sovits")
router.include_router(auk_router, prefix="/auk")
router.include_router(yue_router, prefix="/yue")
router.include_router(dasheng_router, prefix="/dasheng")
router.include_router(fcosyvoice_router, prefix="/fcosyvoice")
router.include_router(audiocpp_vc_router, prefix="/audiocpp-vc")
router.include_router(acemusic_router, prefix="/acemusic")

__all__ = ['router']
