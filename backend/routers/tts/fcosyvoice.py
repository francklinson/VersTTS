"""Faster CosyVoice 路由。

yuekai/faster-cosyvoice：高性能 CosyVoice3（Fun-CosyVoice3-0.5B-2512）推理，
vLLM 投机解码 + FlashInfer DiT + packed batching，零样本克隆（参考音频+精确文字稿）。
服务本体是独立仓库自带的 faster-cosyvoice-server（OpenAI 兼容 /v1/audio/speech），
部署在 envs/faster-cosyvoice 独立 uv venv，模型启动即加载（~150s），GPU 钉死 7 号卡。

与原生 CosyVoice 服务（8301）的区别：那是标准 CosyVoice2 推理，这里是 vLLM 加速的
CosyVoice3，RTF 高一个量级（实测 RTFx 8-17），支持高并发流式，但没有 instruct 模式。
"""

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from typing import Optional

import aiohttp
import asyncio

from backend.config import FCOSYVOICE_HOST, FCOSYVOICE_SUPERVISOR_PORT
from backend.logger_config import system_logger

router = APIRouter()
logger = system_logger


class FcosyvoiceGenerateRequest(BaseModel):
    text: str                     # 要合成的文本
    ref_audio_path: str           # 参考音频的本地路径（服务端可直接读取）
    ref_text: str                 # 参考音频的精确文字稿
    seed: Optional[int] = None


async def _check_fcosyvoice_service():
    """健康检查：Faster CosyVoice 服务不可达时给出启动指引。

    注意该服务启动即全量加载模型（~150s），/health 在加载完成后才返回 200。
    """
    try:
        async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=5)) as session:
            async with session.get(
                    f"http://{FCOSYVOICE_HOST}:{FCOSYVOICE_SUPERVISOR_PORT}/health") as resp:
                if resp.status == 200:
                    return
                raise HTTPException(
                    status_code=503,
                    detail=f"Faster CosyVoice服务健康检查异常: HTTP {resp.status}")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=503,
            detail=f"Faster CosyVoice服务不可用: {e}。"
                   f"请先启动: ./start_server.sh start-fcosyvoice")


@router.post("/generate")
async def fcosyvoice_generate(req: FcosyvoiceGenerateRequest):
    """同步转发到 Faster CosyVoice 服务（8318）生成音频。

    返回 WAV 音频字节的 Base64（该服务返回原始音频而非文件路径，
    与其他返回 audio_path 的子服务不同）。
    """
    if not req.text or not req.text.strip():
        raise HTTPException(status_code=400, detail="文本不能为空")
    if not req.ref_audio_path or not req.ref_text or not req.ref_text.strip():
        raise HTTPException(
            status_code=400, detail="零样本克隆需要 ref_audio_path 和 ref_text")

    await _check_fcosyvoice_service()

    payload = {
        "input": req.text.strip(),
        "ref_audio": req.ref_audio_path,
        "ref_text": req.ref_text.strip(),
        "response_format": "wav",
        "stream": False,
    }
    if req.seed is not None:
        payload["seed"] = req.seed

    url = f"http://{FCOSYVOICE_HOST}:{FCOSYVOICE_SUPERVISOR_PORT}/generate"
    # 超时覆盖懒加载冷启动（~150s）+ 生成（RTFx 8+）
    timeout = aiohttp.ClientTimeout(total=600)

    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, json=payload) as response:
                if response.status != 200:
                    error_text = await response.text()
                    logger.error(f"【Fcosyvoice路由】服务错误: {error_text[:200]}")
                    raise HTTPException(
                        status_code=500,
                        detail=f"Faster CosyVoice服务错误: {error_text[:500]}")
                wav_bytes = await response.read()

        import base64
        logger.info(
            f"【Fcosyvoice路由】生成完成: {len(wav_bytes)} 字节 WAV (24kHz)")
        return {
            "success": True,
            "audio_wav_b64": base64.b64encode(wav_bytes).decode(),
            "sample_rate": 24000,
        }
    except HTTPException:
        raise
    except asyncio.TimeoutError:
        raise HTTPException(
            status_code=504, detail="Faster CosyVoice服务响应超时（600s）")
    except Exception as e:
        logger.error(f"【Fcosyvoice路由】请求失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))
