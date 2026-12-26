#!/usr/bin/env python3
"""
so-vits-svc 路由（歌声转换 SVC + 模型训练）
通过独立服务调用 so-vits-svc 4.x（contentvec + F0 + VITS，端口 8017）。

与 MeanVC/Seed-VC 的差异：音色来自训练好的模型本身（模型即音色），
不接受任意参考音频；主打歌声转换与高还原度角色音色，输出 44.1kHz。

单条转换统一走任务队列（/tasks/submit + 轮询）；本路由的同步 POST / 为
兼容/直连入口。训练管理（上传数据/启动/停止/状态）为透传端点，
训练不进任务队列（长跑后台任务由子服务状态机自管）。
"""

import time
import asyncio
import os
from datetime import datetime
import requests
from fastapi import APIRouter, Form, Request, HTTPException, UploadFile, File
from typing import Optional, List

from backend.logger_config import OperationLogger, system_logger
from backend.models import TTSResponse
from backend.core import audio_to_base64
from backend.core.audio_utils import build_meaningful_filename
from backend.config import OUTPUTS_DIR, SOVITS_HOST, SOVITS_PORT

router = APIRouter()

SOVITS_SERVICE_BASE = f"http://{SOVITS_HOST}:{SOVITS_PORT}"
SOVITS_SERVICE_URL = f"{SOVITS_SERVICE_BASE}/convert"
SOVITS_HEALTH_URL = f"{SOVITS_SERVICE_BASE}/health"

# 训练数据落地目录（与子服务约定一致：datasets/<训练名>/<说话人>/*.wav）
SOVITS_DATASETS_DIR = os.path.join("models", "sovits", "datasets")


def _check_sovits_service():
    """检查 so-vits-svc 独立服务是否运行"""
    try:
        response = requests.get(SOVITS_HEALTH_URL, timeout=3)
        return response.status_code == 200
    except Exception:
        return False



def _safe_detail(response, default: str) -> str:
    """评审 2567603 #218：错误体可能非 JSON（网关 502/504 的 HTML 页）"""
    try:
        return response.json().get("detail", default)
    except ValueError:
        return f"服务返回非 JSON 错误体（HTTP {response.status_code}）"

@router.post("/upload-source")
async def upload_source(file: UploadFile = File(...)):
    """上传内容音频（要转换的源音频），落地到 uploads/ 并返回服务端路径。

    前端先调用本端点拿到 path，再随 /tasks/submit 传入 source_audio 字段。
    """
    try:
        ext = os.path.splitext(file.filename or "source.wav")[1] or ".wav"
        os.makedirs("uploads", exist_ok=True)
        save_path = f"uploads/sovits_source_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}{ext}"
        data = await file.read()
        with open(save_path, "wb") as f:
            f.write(data)
        system_logger.info(f"【sovits】源音频已上传: {save_path} ({len(data)} bytes)")
        return {"success": True, "path": save_path}
    except Exception as e:
        system_logger.error(f"【sovits】上传源音频失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/models")
async def get_models():
    """模型列表（供前端下拉）：代理子服务的模型注册表。"""
    if not await asyncio.to_thread(_check_sovits_service):
        raise HTTPException(
            status_code=503,
            detail="so-vits-svc 独立服务未运行。请执行: ./start_server.sh start-sovits"
        )
    try:
        response = await asyncio.to_thread(requests.get, f"{SOVITS_SERVICE_BASE}/models", timeout=10)
        return response.json()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"获取模型列表失败: {e}")


@router.post("/train/upload")
async def train_upload(
        train_name: str = Form(..., description="训练名（数据集目录名）"),
        speaker: str = Form(..., description="说话人名（子目录名）"),
        files: List[UploadFile] = File(..., description="训练音频文件（任意常见格式）"),
):
    """上传训练音频，落地 models/sovits/datasets/<训练名>/<说话人>/。"""
    if not train_name.replace("-", "").replace("_", "").isalnum():
        raise HTTPException(status_code=400, detail="训练名仅允许字母数字-_")
    if not speaker.replace("-", "").replace("_", "").isalnum():
        raise HTTPException(status_code=400, detail="说话人名仅允许字母数字-_")
    try:
        dest_dir = os.path.join(SOVITS_DATASETS_DIR, train_name, speaker)
        os.makedirs(dest_dir, exist_ok=True)
        saved = []
        for f in files:
            ext = os.path.splitext(f.filename or "audio.wav")[1] or ".wav"
            if ext.lower() not in (".wav", ".mp3", ".m4a", ".flac", ".ogg", ".aac", ".opus", ".wma"):
                continue  # 静默跳过不支持的格式
            save_path = os.path.join(
                dest_dir, f"{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}{ext}")
            data = await f.read()
            with open(save_path, "wb") as w:
                w.write(data)
            saved.append(save_path)
        system_logger.info(f"【sovits 训练】数据上传: {train_name}/{speaker} "
                           f"共 {len(saved)} 个文件")
        return {"success": True, "saved": len(saved), "path": dest_dir}
    except Exception as e:
        system_logger.error(f"【sovits 训练】上传失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/train/datasets")
async def train_datasets():
    """已上传训练数据集列表（代理子服务）。"""
    try:
        response = await asyncio.to_thread(requests.get, f"{SOVITS_SERVICE_BASE}/train/datasets", timeout=10)
        return response.json()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"获取数据集列表失败: {e}")


@router.post("/train/start")
async def train_start(request: Request):
    """启动训练流水线（透传子服务）。"""
    if not await asyncio.to_thread(_check_sovits_service):
        raise HTTPException(
            status_code=503,
            detail="so-vits-svc 独立服务未运行。请执行: ./start_server.sh start-sovits"
        )
    try:
        form = await request.form()
        data = {k: str(v) for k, v in form.items()}
        response = await asyncio.to_thread(requests.post,
            f"{SOVITS_SERVICE_BASE}/train/start", data=data, timeout=30)
        if response.status_code != 200:
            raise HTTPException(status_code=response.status_code,
                                detail=_safe_detail(response, "启动训练失败"))
        return response.json()
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"启动训练失败: {e}")


@router.post("/train/stop")
async def train_stop():
    """停止训练（透传子服务）。"""
    try:
        response = await asyncio.to_thread(requests.post, f"{SOVITS_SERVICE_BASE}/train/stop", timeout=30)
        return response.json()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"停止训练失败: {e}")


@router.post("/train/resume")
async def train_resume(request: Request):
    """续训（透传子服务，预处理幂等 + checkpoint 断点续跑）。"""
    if not await asyncio.to_thread(_check_sovits_service):
        raise HTTPException(
            status_code=503,
            detail="so-vits-svc 独立服务未运行。请执行: ./start_server.sh start-sovits"
        )
    try:
        form = await request.form()
        data = {k: str(v) for k, v in form.items()}
        response = await asyncio.to_thread(requests.post,
            f"{SOVITS_SERVICE_BASE}/train/resume", data=data, timeout=30)
        if response.status_code != 200:
            raise HTTPException(status_code=response.status_code,
                                detail=_safe_detail(response, "续训失败"))
        return response.json()
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"续训失败: {e}")


@router.get("/train/status")
async def train_status():
    """训练状态轮询（透传子服务）。"""
    try:
        response = await asyncio.to_thread(requests.get, f"{SOVITS_SERVICE_BASE}/train/status", timeout=10)
        return response.json()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"获取训练状态失败: {e}")


@router.post("/")
async def voice_convert(
        request: Request,
        source_audio: str = Form(..., description="内容音频路径"),
        model_name: str = Form(..., description="模型名（models/sovits/<名称>/）"),
        speaker: str = Form(..., description="模型内说话人名"),
        trans: int = Form(0, description="变调（半音）"),
        f0_predictor: str = Form("rmvpe"),
        auto_predict_f0: bool = Form(False),
        shallow_diffusion: bool = Form(False),
        k_step: int = Form(100),
        second_encoding: bool = Form(False),
        slice_db: int = Form(-40),
        noice_scale: float = Form(0.4),
        output_format: str = Form("url"),
):
    """so-vits-svc 歌声转换 —— 通过独立服务（同步直连入口）"""
    start_time = time.time()
    client_ip = request.client.host if request.client else "unknown"

    try:
        request_params = {
            "source_audio": source_audio, "model_name": model_name,
            "speaker": speaker, "trans": trans, "f0_predictor": f0_predictor,
            "auto_predict_f0": auto_predict_f0,
            "shallow_diffusion": shallow_diffusion,
        }
        OperationLogger.log_api_request("/tts/sovits", "POST", request_params, client_ip)
        system_logger.info(f"【sovits】请求 | source: {source_audio} | model: {model_name} | "
                           f"speaker: {speaker} | trans={trans} f0p={f0_predictor}")

        if not await asyncio.to_thread(_check_sovits_service):
            raise HTTPException(
                status_code=503,
                detail="so-vits-svc 独立服务未运行。请执行: ./start_server.sh start-sovits"
            )

        if not source_audio or not os.path.exists(source_audio):
            raise HTTPException(status_code=400, detail=f"内容音频不存在: {source_audio}")

        # ---- 调用独立服务 ----
        data = {
            "source_audio": source_audio,
            "model_name": model_name,
            "speaker": speaker,
            "trans": str(trans),
            "f0_predictor": f0_predictor,
            "auto_predict_f0": str(bool(auto_predict_f0)),
            "shallow_diffusion": str(bool(shallow_diffusion)),
            "k_step": str(k_step),
            "second_encoding": str(bool(second_encoding)),
            "slice_db": str(slice_db),
            "noice_scale": str(noice_scale),
        }
        system_logger.info(f"【sovits】调用独立服务: {SOVITS_SERVICE_URL}")
        service_start = time.time()
        # 首次含懒加载可能较慢，放宽超时
        response = await asyncio.to_thread(requests.post, SOVITS_SERVICE_URL, data=data, timeout=300)
        service_duration = time.time() - service_start
        system_logger.info(f"【sovits】独立服务响应 | 状态码: {response.status_code} | "
                           f"耗时: {service_duration:.2f}s")

        if response.status_code != 200:
            # 评审 2567603 #218：错误体可能非 JSON（网关 502/504 的 HTML 页）
            try:
                error_detail = response.json().get("detail", "未知错误")
            except ValueError:
                error_detail = f"服务返回非 JSON 错误体（HTTP {response.status_code}）"
            raise HTTPException(status_code=response.status_code, detail=error_detail)

        result = response.json()
        if not result.get("success"):
            raise HTTPException(status_code=500, detail="so-vits-svc 转换失败")

        audio_path = result.get("audio_path")
        sample_rate = result.get("sample_rate", 44100)
        if not audio_path or not os.path.exists(audio_path):
            raise HTTPException(status_code=500, detail=f"音频文件未生成: {audio_path}")

        # 保存到 outputs（统一命名；源文件名做摘要）
        _src_base = os.path.splitext(os.path.basename(source_audio))[0]
        _text_digest = _src_base[:30]  # 复用 text 摘要位承载源音频名
        _filename = build_meaningful_filename("sovits", "convert", _text_digest,
                                              speaker_name=speaker)
        output_path = os.path.join(OUTPUTS_DIR, _filename)
        import shutil
        shutil.copy2(audio_path, output_path)

        # 清理服务端临时文件
        try:
            os.remove(audio_path)
        except Exception:
            pass

        total_duration = time.time() - start_time
        OperationLogger.log_tts_request("so-vits-svc", _src_base, {
            "service_duration": round(service_duration, 3),
            "total_duration": round(total_duration, 3),
        }, total_duration, "成功")
        system_logger.info(f"【sovits】完成 | 总耗时: {total_duration:.2f}s | 输出: {output_path}")

        if output_format == "base64":
            return TTSResponse(success=True, message="转换成功",
                               audio_base64=audio_to_base64(output_path),
                               sample_rate=sample_rate)
        return TTSResponse(success=True, message="转换成功",
                           audio_url=f"/audio/{os.path.basename(output_path)}",
                           sample_rate=sample_rate)

    except HTTPException:
        raise
    except Exception as e:
        total_duration = time.time() - start_time
        OperationLogger.log_error("sovits转换错误", str(e))
        OperationLogger.log_tts_request("so-vits-svc", source_audio, {}, total_duration, f"失败: {str(e)}")
        system_logger.error(f"【sovits】错误: {e}")
        raise HTTPException(status_code=500, detail=str(e))
