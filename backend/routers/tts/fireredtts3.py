#!/usr/bin/env python3
"""
FireRedTTS3 路由
通过独立服务调用 FireRedTTS3（需要 transformers 5.x，端口 8013）。

支持四类模式：
  - clone         : 零样本声音克隆（24 语种 + 21 中文方言），需 speaker_id
  - voice_design  : 自然语言音色设计（无需参考音频）
  - semantic_edit : 语义编辑（改词/插入/删除），需上传待编辑音频
  - acoustic_edit : 声学编辑（语速/音高/音量），需上传待编辑音频

单条生成统一走任务队列（/tasks/submit + 轮询）；本路由的同步 POST / 作为
兼容/直连入口，并提供建音频上传端点 /upload-audio 供前端编辑模式落地音频。
"""

import time
import asyncio
import os
from datetime import datetime
import requests
import soundfile as sf
from fastapi import APIRouter, Form, Request, HTTPException, UploadFile, File
from typing import Optional

from backend.logger_config import OperationLogger, system_logger
from backend.models import TTSResponse
from backend.services import get_speaker_by_id
from backend.core import audio_to_base64
from backend.core.audio_utils import build_meaningful_filename
from backend.config import OUTPUTS_DIR, FIREREDTTS3_HOST, FIREREDTTS3_PORT

router = APIRouter()

FIREREDTTS3_SERVICE_URL = f"http://{FIREREDTTS3_HOST}:{FIREREDTTS3_PORT}/tts"
FIREREDTTS3_HEALTH_URL = f"http://{FIREREDTTS3_HOST}:{FIREREDTTS3_PORT}/health"

# 语种选项（前端展示用）：None=自动；其余为 FireRedTTS3 支持的 lang tag
SUPPORTED_LANGUAGES = {
    "auto": None,
    "中文": "Chinese",
    "英语": "English",
    "粤语": "Cantonese",
    "日语": "Japanese",
    "韩语": "Korean",
    "阿拉伯语": "Arabic",
    "捷克语": "Czech",
    "荷兰语": "Dutch",
    "芬兰语": "Finnish",
    "法语": "French",
    "德语": "German",
    "希腊语": "Greek",
    "印地语": "Hindi",
    "印尼语": "Indonesian",
    "意大利语": "Italian",
    "波兰语": "Polish",
    "葡萄牙语": "Portuguese",
    "罗马尼亚语": "Romanian",
    "俄语": "Russian",
    "西班牙语": "Spanish",
    "泰语": "Thai",
    "土耳其语": "Turkish",
    "乌克兰语": "Ukrainian",
    "越南语": "Vietnamese",
    # 21 中文方言
    "安徽话": "ZH_Anhui", "福建话": "ZH_Fujian", "甘肃话": "ZH_Gansu",
    "贵州话": "ZH_Guizhou", "河北话": "ZH_Hebei", "河南话": "ZH_Henan",
    "湖北话": "ZH_Hubei", "湖南话": "ZH_Hunan", "江西话": "ZH_Jiangxi",
    "辽宁话": "ZH_Liaoning", "闽南话": "ZH_Minnan", "宁夏话": "ZH_Ningxia",
    "陕西话": "ZH_Shaanxi", "山东话": "ZH_Shandong", "上海话": "ZH_Shanghai",
    "山西话": "ZH_Shanxi", "四川话": "ZH_Sichuan", "天津话": "ZH_Tianjin",
    "温州话": "ZH_Wenzhou", "吴语": "ZH_Wu", "云南话": "ZH_Yunnan",
}


def _check_fireredtts3_service():
    """检查 FireRedTTS3 独立服务是否运行"""
    try:
        response = requests.get(FIREREDTTS3_HEALTH_URL, timeout=3)
        return response.status_code == 200
    except Exception:
        return False


@router.post("/upload-audio")
async def upload_audio(file: UploadFile = File(...)):
    """上传待编辑音频（语义/声学编辑用），落地到 uploads/ 并返回服务端路径。

    前端编辑模式先调用本端点拿到 path，再随 /tasks/submit 传入 edit_audio 字段。
    """
    try:
        ext = os.path.splitext(file.filename or "edit.wav")[1] or ".wav"
        os.makedirs("uploads", exist_ok=True)
        save_path = f"uploads/fireredtts3_edit_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}{ext}"
        data = await file.read()
        with open(save_path, "wb") as f:
            f.write(data)
        system_logger.info(f"【FireRedTTS3】编辑音频已上传: {save_path} ({len(data)} bytes)")
        return {"success": True, "path": save_path}
    except Exception as e:
        system_logger.error(f"【FireRedTTS3】上传音频失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/languages")
async def list_languages():
    """返回支持的语种/方言映射（前端下拉用）"""
    return {"languages": SUPPORTED_LANGUAGES}


@router.post("/")
async def tts_fireredtts3(
        request: Request,
        text: str = Form(...),
        mode: str = Form("clone"),
        clone_speaker_id: Optional[str] = Form(None),
        voice_design_prompt: Optional[str] = Form(None),
        edit_instruction: Optional[str] = Form(None),
        edit_audio: Optional[str] = Form(None),
        language: Optional[str] = Form(None),
        n_timesteps: int = Form(10),
        inference_cfg: float = Form(2.0),
        seed: int = Form(1234),
        stop_threshold: float = Form(0.5),
        cross_fade_ms: float = Form(50.0),
        output_format: str = Form("url"),
        ref_audio_file: Optional[UploadFile] = File(None),
):
    """FireRedTTS3 语音合成 —— 通过独立服务（同步直连入口）"""
    start_time = time.time()
    client_ip = request.client.host if request.client else "unknown"
    ref_path = None
    speaker = None
    _cleanup_paths = []  # 临时文件清理清单

    try:
        request_params = {
            "text_preview": text[:50], "mode": mode,
            "clone_speaker_id": clone_speaker_id,
            "voice_design_prompt": voice_design_prompt[:50] if voice_design_prompt else None,
            "edit_instruction": edit_instruction[:50] if edit_instruction else None,
            "language": language, "n_timesteps": n_timesteps,
            "inference_cfg": inference_cfg, "seed": seed,
        }
        OperationLogger.log_api_request("/tts/fireredtts3", "POST", request_params, client_ip)
        system_logger.info(f"【FireRedTTS3】请求 | 模式: {mode} | 文本: {text[:50]}...")

        if not await asyncio.to_thread(_check_fireredtts3_service):
            raise HTTPException(
                status_code=503,
                detail="FireRedTTS3 独立服务未运行。请执行: ./start_server.sh start-fireredtts3"
            )

        # ---- 解析参考音频（clone 模式） ----
        ref_text = None
        if mode == "clone":
            if clone_speaker_id:
                speaker = get_speaker_by_id(clone_speaker_id)
                if not speaker:
                    raise HTTPException(status_code=404, detail=f"说话人不存在: {clone_speaker_id}")
                ref_path = speaker.get("audio_path")
                ref_text = speaker.get("reference_text")
                if not ref_path or not os.path.exists(ref_path):
                    raise HTTPException(status_code=404, detail=f"参考音频不存在: {ref_path}")
                if not ref_text:
                    raise HTTPException(status_code=400, detail="该说话人缺少参考文本，请在说话人管理中补充")
            elif ref_audio_file:
                ref_path = f"uploads/fireredtts3_ref_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}.wav"
                with open(ref_path, "wb") as f:
                    f.write(await ref_audio_file.read())
                _cleanup_paths.append(ref_path)
            else:
                raise HTTPException(status_code=400, detail="clone 模式需要 clone_speaker_id 或上传参考音频")

        # ---- 编辑模式必须有 edit_audio 路径 ----
        if mode in ("semantic_edit", "acoustic_edit"):
            if not edit_audio or not os.path.exists(edit_audio):
                raise HTTPException(status_code=400, detail=f"{mode} 模式需要有效的 edit_audio 路径")
            if not edit_instruction:
                raise HTTPException(status_code=400, detail=f"{mode} 模式需要 edit_instruction")

        # ---- 音色设计必须有描述 ----
        if mode == "voice_design" and not voice_design_prompt:
            raise HTTPException(status_code=400, detail="voice_design 模式需要 voice_design_prompt")

        # 语言标签透传：前端可能传中文名或 lang tag；统一转 lang tag
        lang_tag = SUPPORTED_LANGUAGES.get(language) if language in SUPPORTED_LANGUAGES else language
        if lang_tag == "" or lang_tag == "auto":
            lang_tag = None

        # ---- 调用独立服务 ----
        data = {
            "text": text, "mode": mode,
            "language": lang_tag or "",
            "n_timesteps": n_timesteps,
            "inference_cfg": inference_cfg,
            "seed": seed,
            "stop_threshold": stop_threshold,
            "cross_fade_ms": cross_fade_ms,
        }
        if mode == "clone":
            data["ref_audio"] = ref_path
            data["ref_text"] = ref_text or ""
        elif mode == "voice_design":
            data["voice_design_prompt"] = voice_design_prompt
        else:  # 编辑
            data["edit_instruction"] = edit_instruction
            data["edit_audio"] = edit_audio

        system_logger.info(f"【FireRedTTS3】调用独立服务: {FIREREDTTS3_SERVICE_URL}")
        service_start = time.time()
        # 编辑/长文本推理可能较慢（含懒加载），放宽超时
        timeout = 300 if mode in ("semantic_edit", "acoustic_edit") else 180
        response = await asyncio.to_thread(requests.post, FIREREDTTS3_SERVICE_URL, data=data, timeout=timeout)
        service_duration = time.time() - service_start
        system_logger.info(f"【FireRedTTS3】独立服务响应 | 状态码: {response.status_code} | 耗时: {service_duration:.2f}s")

        if response.status_code != 200:
            # 评审 2567603 #218：错误体可能非 JSON（网关 502/504 的 HTML 页）
            try:
                error_detail = response.json().get("detail", "未知错误")
            except ValueError:
                error_detail = f"服务返回非 JSON 错误体（HTTP {response.status_code}）"
            raise HTTPException(status_code=response.status_code, detail=error_detail)

        result = response.json()
        if not result.get("success"):
            raise HTTPException(status_code=500, detail="FireRedTTS3 合成失败")

        audio_path = result.get("audio_path")
        gen_text = result.get("gen_text")
        sample_rate = result.get("sample_rate", 24000)
        if not audio_path or not os.path.exists(audio_path):
            raise HTTPException(status_code=500, detail=f"音频文件未生成: {audio_path}")

        # 保存到 outputs（统一命名）
        _spk_name = speaker.get("name") if speaker else None
        _instruct = None
        if mode == "voice_design":
            _instruct = voice_design_prompt
        elif mode in ("semantic_edit", "acoustic_edit"):
            _instruct = edit_instruction
        _filename = build_meaningful_filename("fireredtts3", mode, text,
                                              speaker_name=_spk_name, instruct_prompt=_instruct)
        output_path = os.path.join(OUTPUTS_DIR, _filename)
        audio_data, sr = sf.read(audio_path)
        sf.write(output_path, audio_data, samplerate=sr)

        # 清理服务端临时文件
        try:
            os.remove(audio_path)
        except Exception:
            pass
        _cleanup_paths.clear()  # 已成功归档，标记无需再清理

        total_duration = time.time() - start_time
        OperationLogger.log_tts_request("FireRedTTS3", text, {
            "mode": mode, "service_duration": round(service_duration, 3),
            "total_duration": round(total_duration, 3),
        }, total_duration, "成功")
        system_logger.info(f"【FireRedTTS3】完成 | 总耗时: {total_duration:.2f}s | 输出: {output_path}")

        if output_format == "base64":
            return TTSResponse(success=True, message="合成成功",
                               audio_base64=audio_to_base64(output_path),
                               sample_rate=sample_rate, gen_text=gen_text)
        return TTSResponse(success=True, message="合成成功",
                           audio_url=f"/audio/{os.path.basename(output_path)}",
                           sample_rate=sample_rate, gen_text=gen_text)

    except HTTPException:
        raise
    except Exception as e:
        total_duration = time.time() - start_time
        OperationLogger.log_error("FireRedTTS3合成错误", str(e))
        OperationLogger.log_tts_request("FireRedTTS3", text, {"mode": mode}, total_duration, f"失败: {str(e)}")
        system_logger.error(f"【FireRedTTS3】错误: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        # 无论成功/异常都清理上传的临时参考音频，避免 uploads/ 残留
        for p in _cleanup_paths:
            try:
                os.remove(p)
            except Exception:
                pass
