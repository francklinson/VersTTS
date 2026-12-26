"""Dasheng-AudioGen 音频生成路由。

小米 Dasheng-AudioGen：文本 → 语音/音乐/音效/环境声统一生成。
与 YuE2 互补：YuE2 只能生成整首"歌"，本模型按场景生成任意类型音频
（提示音/敲门声/鸟鸣/背景乐等）。输入是结构化 prompt：
  <|caption|> 场景描述（必填，开头）
  <|speech|> 说话人风格  <|asr|> 语音内容
  <|sfx|> 音效  <|music|> 音乐  <|env|> 环境音（均可选）
描述性标签用英文，<|asr|> 用目标语言。
"""

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from typing import Optional

import aiohttp
import asyncio

from backend.config import DASHENG_HOST, DASHENG_PORT
from backend.logger_config import system_logger

router = APIRouter()
logger = system_logger


class DashengGenerateRequest(BaseModel):
    prompt: str                      # 完整结构化 prompt（<|caption|> 开头）
    num_steps: Optional[int] = 25
    guidance_scale: Optional[float] = 5.0
    seed: Optional[int] = None


async def _check_dasheng_service():
    """健康检查：Dasheng 微服务不可达时给出启动指引。"""
    try:
        async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=5)) as session:
            async with session.get(
                    f"http://{DASHENG_HOST}:{DASHENG_PORT}/health") as resp:
                if resp.status == 200:
                    return
                raise HTTPException(
                    status_code=503,
                    detail=f"Dasheng服务健康检查异常: HTTP {resp.status}")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=503,
            detail=f"Dasheng服务不可用: {e}。"
                   f"请先启动: ./start_server.sh start-dasheng")


@router.post("/generate")
async def dasheng_generate(req: DashengGenerateRequest):
    """同步转发到 Dasheng 微服务（8020）生成音频。"""
    if not req.prompt or not req.prompt.strip():
        raise HTTPException(status_code=400, detail="prompt 不能为空")
    if not req.prompt.strip().startswith("<|caption|>"):
        raise HTTPException(
            status_code=400,
            detail="prompt 必须以 <|caption|> 开头（结构化标签格式）")

    await _check_dasheng_service()

    form = aiohttp.FormData()
    form.add_field('prompt', req.prompt.strip())
    form.add_field('num_steps', str(req.num_steps or 25))
    form.add_field('guidance_scale', str(req.guidance_scale or 5.0))
    if req.seed is not None:
        form.add_field('seed', str(req.seed))

    url = f"http://{DASHENG_HOST}:{DASHENG_PORT}/generate"
    # 首次含懒加载（~60s）+ 生成（秒级音频 ~10-30s），放宽超时
    timeout = aiohttp.ClientTimeout(total=600)

    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, data=form) as response:
                if response.status != 200:
                    error_text = await response.text()
                    logger.error(f"【Dasheng路由】服务错误: {error_text[:200]}")
                    raise HTTPException(
                        status_code=500,
                        detail=f"Dasheng服务错误: {error_text[:500]}")
                result = await response.json()
                if not result.get("success"):
                    raise HTTPException(
                        status_code=500,
                        detail=result.get("detail") or "Dasheng生成失败")
                logger.info(f"【Dasheng路由】生成完成: "
                            f"{result.get('duration')}s, "
                            f"{result.get('audio_path')}")
                return result
    except HTTPException:
        raise
    except asyncio.TimeoutError:
        raise HTTPException(status_code=504, detail="Dasheng服务响应超时（600s）")
    except Exception as e:
        logger.error(f"【Dasheng路由】请求失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))
