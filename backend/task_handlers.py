#!/usr/bin/env python3
"""
任务处理器模块
为任务队列注册各种TTS模型的处理函数
"""

import os

# P2（统一集群管理）：服务 URL 从目录生成（等值替换，值与旧 HOST/PORT 拼接完全一致）
from backend.core.cluster import catalog as _catalog
import sys
import asyncio
import json
import re
import time
from typing import Dict, Any, List, Optional
from datetime import datetime

from backend.task_queue import task_queue, TaskRecord, TaskStatus
from backend.logger_config import system_logger
from backend.config import OUTPUTS_DIR
from backend.core.audio_utils import save_temp_audio, verify_and_cleanup
from backend.services import get_speaker_by_id


def _pack_batch_results(audio_files: List[str], audio_urls: List[str], prefix: str) -> Dict[str, Any]:
    """将批量生成的音频打包成 ZIP 并返回结果"""
    import zipfile
    # 含日期+时分秒+毫秒，避免同引擎多个批量任务同秒提交或不同日期同时分秒生成同名 zip
    # 导致后者覆盖前者、先前下载包丢失。
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    zip_name = f"{prefix}_batch_{timestamp}.zip"
    zip_path = os.path.join(OUTPUTS_DIR, zip_name)
    with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zf:
        for filename in audio_files:
            file_path = os.path.join(OUTPUTS_DIR, filename)
            if os.path.exists(file_path):
                zf.write(file_path, filename)
    batch_results = [{"url": url, "filename": f} for url, f in zip(audio_urls, audio_files)]
    return {
        'audio_file': zip_path,
        'audio_url': f"/audio/{zip_name}",
        'batch_results': batch_results
    }


def _extract_instruct(params: Dict[str, Any]) -> Optional[str]:
    """从任务参数中提取指令文本，供文件命名使用。

    字段名因模型/模式而异，按优先级取首个非空值：
    instruct_text → control_prompt → voice_design_prompt
    （与 backend.routers.task_queue._extract_instruct_prompt 保持一致）
    """
    if not params:
        return None
    for key in ('instruct_text', 'control_prompt', 'voice_design_prompt'):
        val = params.get(key)
        if val and str(val).strip():
            return str(val).strip()
    return None


def _generate_meaningful_filename(model: str, mode: str, text: str, index: int = 0, batch_total: int = 1,
                                   speaker_name: str = None, prefix: str = None,
                                   instruct_prompt: str = None) -> str:
    """
    生成有意义的音频文件名（任务队列路径）。

    薄封装：转发到 backend.core.audio_utils.build_meaningful_filename，
    与即时生成路径（save_temp_audio）共用同一命名规则，避免两套逻辑漂移。

    格式: {prefix}_{model}_{mode}_{指令摘要}_{speaker}_{text摘要}_{HHMMSS}{_NNofMM}.wav
    """
    from backend.core.audio_utils import build_meaningful_filename
    return build_meaningful_filename(
        model=model, mode=mode, text=text, index=index, batch_total=batch_total,
        speaker_name=speaker_name, prefix=prefix, instruct_prompt=instruct_prompt
    )


def _as_float(v, default: float) -> float:
    """容错 float 转换：非法输入（非数字字符串/空串/None）回退默认值，避免 ValueError 中断整批任务。"""
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _as_int(v, default: int) -> int:
    """容错 int 转换：非法输入回退默认值，避免 ValueError 中断整批任务。"""
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


async def handle_voxcpm_task(task: TaskRecord) -> Dict[str, Any]:
    """处理VoxCPM任务 — 通过独立服务调用"""
    try:
        import aiohttp
        from backend.services import get_speaker_by_id
        from backend.config import VOXCPM_HOST, VOXCPM_PORT
        from backend.task_queue import task_queue

        await _check_subservice_health(
            VOXCPM_HOST, VOXCPM_PORT,
            "VoxCPM", "./start_server.sh start-voxcpm"
        )

        params = task.params or {}
        batch_count = params.get('batch_count', 1)

        if batch_count > 1:
            # 设置批量任务总数
            task.batch_total = batch_count
            task.batch_completed = 0
            task_queue._save_task(task)

            from backend.routers.batch import _batch_generate_voxcpm

            def _progress_callback(completed: int, total: int):
                task_queue.update_batch_progress(task.task_id, completed, total)

            result = await _batch_generate_voxcpm(
                text=task.text,
                mode=task.mode,
                count=batch_count,
                speaker_id=params.get('speaker_id'),
                voice_design_prompt=params.get('voice_design_prompt'),
                control_prompt=params.get('control_prompt'),
                progress_callback=_progress_callback,
                cfg_value=_as_float(params.get('cfg_value'), 2.0),
                inference_timesteps=_as_int(params.get('inference_timesteps'), 10),
            )
            audio_files = result.get('audio_files', [])
            audio_urls = result.get('audio_urls', [])
            if not audio_files:
                raise Exception(
                    f"批量 {batch_count} 条全部失败：" + ("; ".join(result.get("errors") or []) or "原因未知，详见服务日志"))
            return _pack_batch_results(audio_files, audio_urls, "voxcpm")

        # 单次生成：解析说话人参考音频后转发子服务
        speaker_id = params.get('speaker_id')
        speaker_name = None
        ref_path = None
        speaker_ref_text = None
        if speaker_id:
            speaker = get_speaker_by_id(speaker_id)
            if speaker:
                speaker_name = speaker.get("name")
                ref_path = speaker.get("audio_path")
                speaker_ref_text = speaker.get("reference_text")
                if ref_path and not os.path.exists(ref_path):
                    raise ValueError(f"参考音频不存在: {ref_path}")

        form_data = aiohttp.FormData()
        form_data.add_field('text', task.text)
        form_data.add_field('mode', task.mode)
        form_data.add_field('cfg_value', str(_as_float(params.get('cfg_value'), 2.0)))
        form_data.add_field('inference_timesteps', str(_as_int(params.get('inference_timesteps'), 10)))

        if ref_path:
            form_data.add_field('reference_wav_path', ref_path)
        if speaker_ref_text:
            form_data.add_field('prompt_text', speaker_ref_text)

        _control_prompt = params.get('control_prompt')
        if _control_prompt:
            form_data.add_field('control_prompt', _control_prompt)
        _voice_design_prompt = params.get('voice_design_prompt')
        if _voice_design_prompt:
            form_data.add_field('voice_design_prompt', _voice_design_prompt)

        url = _catalog.url("voxcpm", "/tts")
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=300)) as session:
            async with session.post(url, data=form_data) as response:
                if response.status != 200:
                    error_text = await response.text()
                    raise Exception(f"VoxCPM服务错误: {error_text}")
                result = await response.json()
                if not result.get("success"):
                    raise Exception(result.get("detail", "VoxCPM生成失败"))

                audio_path = result.get('audio_path')
                if not audio_path or not os.path.exists(audio_path):
                    raise Exception(f"VoxCPM返回的音频文件不存在: {audio_path}")

                filename = _generate_meaningful_filename("voxcpm", task.mode, task.text,
                                                         speaker_name=speaker_name,
                                                         instruct_prompt=_extract_instruct(params))
                dest_path = os.path.join(OUTPUTS_DIR, filename)
                import shutil
                shutil.copy2(audio_path, dest_path)

                # 内容校验（需求2）：不达标则删文件并抛 AudioVerifyError
                verify_and_cleanup(dest_path, task.text, model_tag="VoxCPM")

                return {
                    'audio_file': dest_path,
                    'audio_url': f"/audio/{filename}"
                }

    except Exception as e:
        system_logger.error(f"【任务处理器】VoxCPM任务失败: {e}")
        raise


async def handle_qwen3tts_task(task: TaskRecord) -> Dict[str, Any]:
    """处理Qwen3-TTS任务 — 通过独立服务调用"""
    try:
        import aiohttp
        from backend.task_queue import task_queue
        from backend.config import QWEN3TTS_HOST, QWEN3TTS_PORT

        await _check_subservice_health(
            QWEN3TTS_HOST, QWEN3TTS_PORT,
            "Qwen3-TTS", "./start_server.sh start-qwen3tts"
        )

        params = task.params or {}
        batch_count = params.get('batch_count', 1)

        if batch_count > 1:
            task.batch_total = batch_count
            task.batch_completed = 0
            task_queue._save_task(task)

            from backend.routers.batch import _batch_generate_qwen3tts

            def _progress_callback(completed: int, total: int):
                task_queue.update_batch_progress(task.task_id, completed, total)

            result = await _batch_generate_qwen3tts(
                text=task.text,
                mode=task.mode,
                count=batch_count,
                speaker_id=params.get('speaker_id'),
                speaker=params.get('speaker'),
                voice_design_prompt=params.get('voice_design_prompt'),
                progress_callback=_progress_callback,
            )
            audio_files = result.get('audio_files', [])
            audio_urls = result.get('audio_urls', [])
            if not audio_files:
                raise Exception(
                    f"批量 {batch_count} 条全部失败：" + ("; ".join(result.get("errors") or []) or "原因未知，详见服务日志"))
            return _pack_batch_results(audio_files, audio_urls, "qwen3tts")

        # 单次生成：解析说话人参考音频后转发子服务
        speaker_id = params.get('speaker_id')
        speaker_name = None
        ref_path = None
        ref_text = None
        if task.mode == "voice_clone":
            if not speaker_id:
                raise ValueError("voice_clone 模式需要 speaker_id")
            speaker_info = get_speaker_by_id(speaker_id)
            if not speaker_info:
                raise ValueError(f"说话人不存在: {speaker_id}")
            ref_path = speaker_info.get("audio_path")
            ref_text = speaker_info.get("reference_text", "")
            speaker_name = speaker_info.get("name")
            if not ref_path or not os.path.exists(ref_path):
                raise ValueError(f"参考音频不存在: {ref_path}")
        elif task.mode == "custom_voice":
            speaker_name = params.get('speaker') or params.get('speaker_id') or 'vivian'

        form_data = aiohttp.FormData()
        form_data.add_field('text', task.text)
        form_data.add_field('mode', task.mode)

        if speaker_name and task.mode == "custom_voice":
            form_data.add_field('speaker', speaker_name)
        _instruct_text = params.get('instruct_text', '')
        if _instruct_text:
            form_data.add_field('instruct_text', _instruct_text)
        _voice_design_prompt = params.get('voice_design_prompt')
        if _voice_design_prompt:
            form_data.add_field('voice_design_prompt', _voice_design_prompt)
        if ref_path:
            form_data.add_field('ref_audio_path', ref_path)
        if ref_text:
            form_data.add_field('ref_text', ref_text)

        url = _catalog.url("qwen3tts", "/tts")
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=300)) as session:
            async with session.post(url, data=form_data) as response:
                if response.status != 200:
                    error_text = await response.text()
                    raise Exception(f"Qwen3-TTS服务错误: {error_text}")
                result = await response.json()
                if not result.get("success"):
                    raise Exception(result.get("detail", "Qwen3-TTS生成失败"))

                audio_path = result.get('audio_path')
                if not audio_path or not os.path.exists(audio_path):
                    raise Exception(f"Qwen3-TTS返回的音频文件不存在: {audio_path}")

                filename = _generate_meaningful_filename("qwen3tts", task.mode, task.text,
                                                         speaker_name=speaker_name,
                                                         instruct_prompt=_extract_instruct(params))
                dest_path = os.path.join(OUTPUTS_DIR, filename)
                import shutil
                shutil.copy2(audio_path, dest_path)

                verify_and_cleanup(dest_path, task.text, model_tag="Qwen3-TTS")

                return {
                    'audio_file': dest_path,
                    'audio_url': f"/audio/{filename}"
                }

    except Exception as e:
        system_logger.error(f"【任务处理器】Qwen3-TTS任务失败: {e}")
        raise


_start_locks: Dict[str, asyncio.Lock] = {}
def _start_lock(sid: str) -> asyncio.Lock:
    return _start_locks.setdefault(sid, asyncio.Lock())

async def _check_subservice_health(host: str, port: int, name: str, start_cmd: str) -> None:
    """检查子服务是否在线；未在线时自动拉起并等待就绪（按需启动）。

    按需启动（2026-12-18 统一集群管理 P5+）：supervisor 类服务不再常驻，
    闲时由空闲自杀机制退出（service_supervisor.py SUPERVISOR_IDLE_EXIT），
    首个业务请求到达这里时自动执行 start_cmd 拉起（进程启动 ~3s，
    之后走原有 worker 懒加载路径），用户无感知。

    注意：超时必须转为 ConnectionError（而非放任 asyncio.TimeoutError 上抛），
    否则会被任务队列 _execute_task 的 except asyncio.TimeoutError 误判为
    "任务执行超时（720秒）"，掩盖真实原因（子服务未启动）。
    """
    import aiohttp
    health_url = f"http://{host}:{port}/health"

    async def _probe() -> bool:
        try:
            timeout = aiohttp.ClientTimeout(total=3)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(health_url) as resp:
                    return resp.status == 200
        except Exception as exc:
            # 评审 2567603 #339：不留死寂——至少 debug 级可追溯
            system_logger.debug(f"健康检查失败 {health_url}: {exc}")
            return False

    if await _probe():
        return

    # 未在线：自动拉起（只在 start_cmd 是本仓库 start_server.sh 的按需命令时；
    # 提示类文本的旧调用不会误触发执行）
    if start_cmd.startswith("./start_server.sh start-"):
        import subprocess
        m = re.match(r"\./start_server\.sh start-([a-z0-9_-]+)", start_cmd)
        # 评审 2567603 #353：解析失败显式报错，不执行 start-None
        if not m:
            raise ConnectionError(
                f"{name} 服务未在线，且启动命令无法解析: {start_cmd}")
        svc = m.group(1)
        # 评审 2567603 高危 #355：并发任务可同时进入拉起路径（同模型并发>1），
        # 各自 Popen 会重复拉起 supervisor（端口/pid 冲突）。per-service 互斥 +
        # 锁内二次探测：后来的调用者复用第一个调用者的拉起结果。
        async with _start_lock(svc):
            if await _probe():
                return   # 前一个并发调用已拉起成功
            system_logger.info(
                f"【按需启动】{name} 服务未在线 ({host}:{port})，自动拉起: {start_cmd}")
            project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            # 评审 2567603 #339：输出不丢弃——落日志文件，启动失败可诊断
            autostart_log = os.path.join(project_root, "run", f"{svc}.autostart.log")
            log_f = open(autostart_log, "ab")
            proc = subprocess.Popen(
                ["bash", "./start_server.sh", f"start-{svc}"],
                cwd=project_root,
                stdout=log_f, stderr=subprocess.STDOUT,
                start_new_session=True)  # 脱离主服务进程组，重启主服务不连带杀死
            # 等待 supervisor /health 就绪（进程启动+uvicorn bind，不含模型加载）
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                if await _probe():
                    log_f.close()
                    # proc.pid 是 bash wrapper（数秒后退出），真实 supervisor PID 在
                    # run/<svc>.pid——读出来记录，避免排查时被误导
                    real_pid = None
                    try:
                        with open(os.path.join(project_root, "run", f"{svc}.pid")) as f:
                            real_pid = f.read().strip()
                    except Exception:
                        pass
                    system_logger.info(
                        f"【按需启动】{name} 服务已就绪"
                        f" (PID {real_pid or proc.pid})")
                    return
                await asyncio.sleep(0.5)
            log_f.close()
            raise ConnectionError(
                f"{name} 服务自动拉起后 30s 内未就绪 ({host}:{port})。\n"
                f"请手动检查：{start_cmd}（详见 run/{svc}.autostart.log）"
            )

    raise ConnectionError(
        f"{name} 服务未启动或无法连接 ({host}:{port})。\n"
        f"请手动启动：{start_cmd}"
    )


async def handle_omnivoice_task(task: TaskRecord) -> Dict[str, Any]:
    """处理OmniVoice任务"""
    try:
        import aiohttp

        from backend.config import OMNIVOICE_HOST, OMNIVOICE_PORT
        await _check_subservice_health(
            OMNIVOICE_HOST, OMNIVOICE_PORT,
            "OmniVoice", "./start_server.sh start-omnivoice"
        )

        params = task.params or {}
        batch_count = params.get('batch_count', 1)

        if batch_count > 1:
            # 设置批量任务总数
            task.batch_total = batch_count
            task.batch_completed = 0
            task_queue._save_task(task)

            from backend.routers.batch import _batch_generate_omnivoice

            # 定义进度回调函数
            def _progress_callback(completed: int, total: int):
                task_queue.update_batch_progress(task.task_id, completed, total)

            result = await _batch_generate_omnivoice(
                text=task.text,
                mode=task.mode,
                count=batch_count,
                speaker_id=params.get('speaker_id'),
                voice_design_prompt=params.get('voice_design_prompt') or params.get('control_prompt'),
                num_steps=_as_int(params.get('num_steps'), 25),
                speed=params.get('speed', 1.0),
                progress_callback=_progress_callback
            )
            audio_files = result.get('audio_files', [])
            audio_urls = result.get('audio_urls', [])
            if not audio_files:
                raise Exception(
                    f"批量 {batch_count} 条全部失败：" + ("; ".join(result.get("errors") or []) or "原因未知，详见服务日志"))
            return _pack_batch_results(audio_files, audio_urls, "omnivoice")

        # 获取参数
        speaker_id = params.get('speaker_id')
        voice_design = params.get('voice_design_prompt')
        speed = params.get('speed', 1.0)
        num_steps = _as_int(params.get('num_steps'), 25)
        if not 1 <= num_steps <= 100:
            raise ValueError(f"无效的 num_steps: {num_steps}（1-100）")

        # 构建表单数据
        form_data = aiohttp.FormData()
        form_data.add_field('text', task.text)
        form_data.add_field('mode', task.mode)
        form_data.add_field('speed', str(speed))
        form_data.add_field('num_steps', str(num_steps))

        # 获取说话人参考音频
        if speaker_id:
            speaker = get_speaker_by_id(speaker_id)
            if speaker:
                audio_path = speaker.get("audio_path")
                ref_text = speaker.get("reference_text")
                if audio_path:
                    form_data.add_field('ref_audio', audio_path)
                if ref_text:
                    form_data.add_field('ref_text', ref_text)

        if voice_design:
            form_data.add_field('voice_design_prompt', voice_design)

        # 调用OmniVoice服务
        url = _catalog.url("omnivoice", "/tts")

        async with aiohttp.ClientSession() as session:
            async with session.post(url, data=form_data) as response:
                if response.status != 200:
                    error_text = await response.text()
                    raise Exception(f"OmniVoice服务错误: {error_text}")

                result = await response.json()

                if not result.get("success"):
                    raise Exception(result.get("message", "OmniVoice生成失败"))

                audio_path = result.get('audio_path')
                if not audio_path or not os.path.exists(audio_path):
                    raise Exception(f"OmniVoice返回的音频文件不存在: {audio_path}")

                # 使用有意义的文件名并复制到 outputs 目录
                filename = _generate_meaningful_filename("omnivoice", task.mode, task.text,
                                                         instruct_prompt=_extract_instruct(params))
                dest_path = os.path.join(OUTPUTS_DIR, filename)
                import shutil
                shutil.copy2(audio_path, dest_path)

                # 内容校验（需求2）：不达标则删 outputs 文件并抛 AudioVerifyError。
                verify_and_cleanup(dest_path, task.text, model_tag="OmniVoice")

                return {
                    'audio_file': dest_path,
                    'audio_url': f"/audio/{filename}"
                }

    except Exception as e:
        system_logger.error(f"【任务处理器】OmniVoice任务失败: {e}")
        raise


async def handle_cosyvoice_task(task: TaskRecord) -> Dict[str, Any]:
    """处理CosyVoice任务"""
    try:
        import aiohttp
        from backend.services import get_speaker_by_id

        from backend.config import COSYVOICE_HOST, COSYVOICE_PORT
        await _check_subservice_health(
            COSYVOICE_HOST, COSYVOICE_PORT,
            "CosyVoice", "./start_server.sh start-cosyvoice"
        )

        # 检查文本长度，CosyVoice 需要至少3个字符
        if len(task.text.strip()) < 3:
            raise ValueError(f"CosyVoice 需要至少3个字符的文本，当前只有 {len(task.text.strip())} 个字符")

        params = task.params or {}
        batch_count = params.get('batch_count', 1)

        if batch_count > 1:
            # 设置批量任务总数
            task.batch_total = batch_count
            task.batch_completed = 0
            task_queue._save_task(task)

            from backend.routers.batch import _batch_generate_cosyvoice

            # 定义进度回调函数
            def _progress_callback(completed: int, total: int):
                task_queue.update_batch_progress(task.task_id, completed, total)

            result = await _batch_generate_cosyvoice(
                text=task.text,
                mode=task.mode,
                count=batch_count,
                speaker_id=params.get('speaker_id'),
                # instruct 模式的指令文本：批量生成器只有 control_prompt 一个入口
                # （内部映射为 instruct_text），与单条链路（下方 or fallback）对齐
                control_prompt=params.get('instruct_text') or params.get('control_prompt'),
                progress_callback=_progress_callback,
                speed=float(params.get('speed', 1.0))
            )
            audio_files = result.get('audio_files', [])
            audio_urls = result.get('audio_urls', [])
            if not audio_files:
                raise Exception(
                    f"批量 {batch_count} 条全部失败：" + ("; ".join(result.get("errors") or []) or "原因未知，详见服务日志"))
            return _pack_batch_results(audio_files, audio_urls, "cosyvoice")

        speaker_id = params.get('speaker_id')
        instruct_text = params.get('instruct_text') or params.get('control_prompt')

        # 构建表单数据
        form_data = aiohttp.FormData()
        form_data.add_field('text', task.text)
        form_data.add_field('mode', task.mode)
        form_data.add_field('speed', str(params.get('speed', 1.0)))

        # 获取说话人参考音频
        if speaker_id:
            speaker = get_speaker_by_id(speaker_id)
            if speaker:
                audio_path = speaker.get("audio_path")
                ref_text = speaker.get("reference_text")
                if audio_path:
                    form_data.add_field('prompt_wav_path', audio_path)
                if ref_text:
                    form_data.add_field('prompt_text', ref_text)

        # instruct 模式需要指令文本
        if task.mode == 'instruct' and instruct_text is not None:
            form_data.add_field('instruct_text', instruct_text)

        # 调用CosyVoice服务
        url = _catalog.url("cosyvoice", "/tts")

        async with aiohttp.ClientSession() as session:
            async with session.post(url, data=form_data) as response:
                if response.status != 200:
                    error_text = await response.text()
                    raise Exception(f"CosyVoice服务错误: {error_text}")

                result = await response.json()

                if not result.get("success"):
                    raise Exception(result.get("message", "CosyVoice生成失败"))

                audio_path = result.get('audio_path')
                if not audio_path or not os.path.exists(audio_path):
                    raise Exception(f"CosyVoice返回的音频文件不存在: {audio_path}")

                # 使用有意义的文件名并复制到 outputs 目录
                filename = _generate_meaningful_filename("cosyvoice", task.mode, task.text,
                                                         instruct_prompt=_extract_instruct(params))
                dest_path = os.path.join(OUTPUTS_DIR, filename)
                import shutil
                shutil.copy2(audio_path, dest_path)

                # 内容校验（需求2）：不达标则删 outputs 文件并抛 AudioVerifyError。
                # instruct 模式（含方言指令）发音由指令控制，普通话 ASR 无法正确识别，
                # 用更宽松的阈值，仅拦截明显生成错误，避免方言语音被误杀。
                from backend.config import AUDIO_VERIFY_INSTRUCT_THRESHOLD
                _verify_thresh = AUDIO_VERIFY_INSTRUCT_THRESHOLD if task.mode == 'instruct' else None
                verify_and_cleanup(dest_path, task.text, model_tag="CosyVoice",
                                    threshold=_verify_thresh)

                return {
                    'audio_file': dest_path,
                    'audio_url': f"/audio/{filename}"
                }

    except Exception as e:
        system_logger.error(f"【任务处理器】CosyVoice任务失败: {e}")
        raise


async def handle_pilottts_task(task: TaskRecord) -> Dict[str, Any]:
    """处理PilotTTS任务 — 通过独立服务调用"""
    try:
        import aiohttp
        from backend.services import get_speaker_by_id
        from backend.config import PILOTTS_HOST, PILOTTS_PORT

        await _check_subservice_health(
            PILOTTS_HOST, PILOTTS_PORT,
            "PilotTTS", "./start_server.sh start-pilottts"
        )

        params = task.params or {}
        batch_count = params.get('batch_count', 1)

        if batch_count > 1:
            task.batch_total = batch_count
            task.batch_completed = 0
            task_queue._save_task(task)

            from backend.routers.batch import _batch_generate_pilottts

            def _progress_callback(completed: int, total: int):
                task_queue.update_batch_progress(task.task_id, completed, total)

            result = await _batch_generate_pilottts(
                text=task.text,
                mode=task.mode,
                count=batch_count,
                speaker_id=params.get('speaker_id'),
                emotion=params.get('emotion'),
                language=params.get('language', 'zh'),
                progress_callback=_progress_callback
            )
            audio_files = result.get('audio_files', [])
            audio_urls = result.get('audio_urls', [])
            if not audio_files:
                raise Exception(
                    f"批量 {batch_count} 条全部失败：" + ("; ".join(result.get("errors") or []) or "原因未知，详见服务日志"))
            return _pack_batch_results(audio_files, audio_urls, "pilottts")

        # 获取说话人
        speaker_id = params.get('speaker_id')
        speaker_name = None
        ref_path = None
        if speaker_id:
            speaker = get_speaker_by_id(speaker_id)
            if speaker:
                ref_path = speaker.get("audio_path")
                speaker_name = speaker.get("name")
            if not ref_path or not os.path.exists(ref_path):
                raise ValueError(f"参考音频不存在: {ref_path}")

        # 构建请求数据
        form_data = aiohttp.FormData()
        form_data.add_field('text', task.text)
        form_data.add_field('mode', task.mode)
        form_data.add_field('ref_path', ref_path)
        form_data.add_field('language', params.get('language', 'zh'))

        emotion = params.get('emotion')
        if task.mode == "emotion" and emotion:
            form_data.add_field('emotion', emotion)

        # 调用 PilotTTS 独立服务
        url = _catalog.url("pilottts", "/tts")

        async with aiohttp.ClientSession() as session:
            async with session.post(url, data=form_data, timeout=aiohttp.ClientTimeout(total=300)) as response:
                if response.status != 200:
                    error_text = await response.text()
                    raise Exception(f"PilotTTS服务错误: {error_text}")

                result = await response.json()

                if not result.get("success"):
                    raise Exception(result.get("message", "PilotTTS生成失败"))

                audio_path = result.get('audio_path')
                if not audio_path or not os.path.exists(audio_path):
                    raise Exception(f"PilotTTS返回的音频文件不存在: {audio_path}")

                # 使用有意义的文件名并复制到 outputs 目录（emotion 视为情感指令）
                filename = _generate_meaningful_filename("pilottts", task.mode, task.text,
                                                         speaker_name=speaker_name,
                                                         instruct_prompt=emotion)
                dest_path = os.path.join(OUTPUTS_DIR, filename)
                import shutil
                shutil.copy2(audio_path, dest_path)

                # 内容校验（需求2）：不达标则删 outputs 文件并抛 AudioVerifyError。
                verify_and_cleanup(dest_path, task.text, model_tag="PilotTTS")

                return {
                    'audio_file': dest_path,
                    'audio_url': f"/audio/{filename}"
                }

    except Exception as e:
        system_logger.error(f"【任务处理器】PilotTTS任务失败: {e}")
        raise


async def handle_gptsovits_task(task: TaskRecord) -> Dict[str, Any]:
    """处理GPT-SoVITS任务 — 通过独立服务调用"""
    try:
        import aiohttp
        from backend.services import get_speaker_by_id
        from backend.config import GPTSOVITS_HOST, GPTSOVITS_PORT

        await _check_subservice_health(
            GPTSOVITS_HOST, GPTSOVITS_PORT,
            "GPT-SoVITS", "./start_server.sh start-gptsovits"
        )

        params = task.params or {}
        batch_count = params.get('batch_count', 1)
        version = params.get('version', 'v2')

        if batch_count > 1:
            task.batch_total = batch_count
            task.batch_completed = 0
            task_queue._save_task(task)

            from backend.routers.batch import _batch_generate_gptsovits

            def _progress_callback(completed: int, total: int):
                task_queue.update_batch_progress(task.task_id, completed, total)

            result = await _batch_generate_gptsovits(
                text=task.text,
                mode=task.mode,
                count=batch_count,
                speaker_id=params.get('speaker_id'),
                version=version,
                progress_callback=_progress_callback,
                gen_params=params
            )
            audio_files = result.get('audio_files', [])
            audio_urls = result.get('audio_urls', [])
            if not audio_files:
                raise Exception(
                    f"批量 {batch_count} 条全部失败：" + ("; ".join(result.get("errors") or []) or "原因未知，详见服务日志"))
            return _pack_batch_results(audio_files, audio_urls, "gptsovits")

        # 单次生成
        speaker_id = params.get('speaker_id')
        speaker_name = None
        ref_path = None
        prompt_text = None

        if speaker_id:
            speaker = get_speaker_by_id(speaker_id)
            if speaker:
                ref_path = speaker.get("audio_path")
                prompt_text = speaker.get("reference_text")
                speaker_name = speaker.get("name")
            if not ref_path or not os.path.exists(ref_path):
                raise ValueError(f"参考音频不存在: {ref_path}")
            if not prompt_text:
                raise ValueError("该说话人缺少参考文本，请在说话人管理中补充参考文本")

        # 构建请求数据
        form_data = aiohttp.FormData()
        form_data.add_field('text', task.text)
        form_data.add_field('text_lang', 'zh')
        form_data.add_field('prompt_text', prompt_text)
        form_data.add_field('prompt_lang', 'zh')
        form_data.add_field('ref_audio_path', ref_path)
        form_data.add_field('version', version)
        form_data.add_field('output_format', 'url')
        # 透传进阶采样参数（前端控件经 /tasks/submit 透传进 params）
        # speed → 服务端字段 speed_factor；其余字段名与服务端一致
        form_data.add_field('speed_factor', str(params.get('speed', 1.0)))
        form_data.add_field('top_k', str(params.get('top_k', 15)))
        form_data.add_field('top_p', str(params.get('top_p', 1.0)))
        form_data.add_field('temperature', str(params.get('temperature', 1.0)))
        form_data.add_field('text_split_method', str(params.get('text_split_method', 'cut5')))
        # V5 采样参数（可选）：不传时子服务按版本取默认（v5turbo=4步/cfg0，v5dev=32步/cfg1.30）
        if params.get('sample_steps') is not None:
            form_data.add_field('sample_steps', str(params.get('sample_steps')))
        if params.get('cfg_rate') is not None:
            form_data.add_field('cfg_rate', str(params.get('cfg_rate')))

        # 调用 GPT-SoVITS 独立服务
        url = _catalog.url("gptsovits", "/tts")

        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120)) as session:
            async with session.post(url, data=form_data) as response:
                if response.status != 200:
                    error_text = await response.text()
                    raise Exception(f"GPT-SoVITS服务错误: {error_text}")

                result = await response.json()

                if not result.get("success"):
                    raise Exception(result.get("message", "GPT-SoVITS生成失败"))

                audio_path = result.get('audio_path')
                if not audio_path or not os.path.exists(audio_path):
                    raise Exception(f"GPT-SoVITS返回的音频文件不存在: {audio_path}")

                # 读取音频保存到 outputs 目录
                import soundfile as sf
                from backend.core import save_temp_audio
                audio_data, sample_rate = sf.read(audio_path)
                filename = _generate_meaningful_filename("gptsovits", task.mode, task.text,
                                                         speaker_name=speaker_name)
                dest_path = os.path.join(OUTPUTS_DIR, filename)
                sf.write(dest_path, audio_data, sample_rate)

                # 清理子服务临时文件
                try:
                    os.remove(audio_path)
                except Exception:
                    pass

                # 内容校验（需求2）：不达标则删 outputs 文件并抛 AudioVerifyError，
                # 由任务队列 _execute_task 捕获标记为可重试失败。
                verify_and_cleanup(dest_path, task.text, model_tag="GPT-SoVITS")

                return {
                    'audio_file': dest_path,
                    'audio_url': f"/audio/{filename}"
                }

    except Exception as e:
        system_logger.error(f"【任务处理器】GPT-SoVITS任务失败: {e}")
        raise


async def handle_dotstts_task(task: TaskRecord) -> Dict[str, Any]:
    """处理dots.tts任务 — 通过独立服务调用"""
    try:
        import aiohttp
        from backend.task_queue import task_queue
        from backend.config import DOTSTTS_HOST, DOTSTTS_PORT

        await _check_subservice_health(
            DOTSTTS_HOST, DOTSTTS_PORT,
            "dots.tts", "./start_server.sh start-dotstts"
        )

        params = task.params or {}
        batch_count = params.get('batch_count', 1)

        if batch_count > 1:
            task.batch_total = batch_count
            task.batch_completed = 0
            task_queue._save_task(task)

            from backend.routers.batch import _batch_generate_dotstts

            def _progress_callback(completed: int, total: int):
                task_queue.update_batch_progress(task.task_id, completed, total)

            result = await _batch_generate_dotstts(
                text=task.text,
                mode=task.mode,
                count=batch_count,
                speaker_id=params.get('speaker_id'),
                num_steps=_as_int(params.get('num_steps'), 16),
                guidance_scale=_as_float(params.get('guidance_scale'), 1.2),
                speaker_scale=_as_float(params.get('speaker_scale'), 1.5),
                language=params.get('language'),
                progress_callback=_progress_callback,
                instruct_prompt=_extract_instruct(params),
            )
            audio_files = result.get('audio_files', [])
            audio_urls = result.get('audio_urls', [])
            if not audio_files:
                raise Exception(
                    f"批量 {batch_count} 条全部失败：" + ("; ".join(result.get("errors") or []) or "原因未知，详见服务日志"))
            return _pack_batch_results(audio_files, audio_urls, "dotstts")

        # 单次生成：解析说话人参考音频后转发子服务
        speaker_id = params.get('speaker_id')
        speaker_name = None
        ref_path = None
        prompt_text = None
        if speaker_id:
            speaker = get_speaker_by_id(speaker_id)
            if speaker:
                speaker_name = speaker.get("name")
                ref_path = speaker.get("audio_path")
                prompt_text = speaker.get("reference_text")

        form_data = aiohttp.FormData()
        form_data.add_field('text', task.text)
        form_data.add_field('mode', task.mode)
        form_data.add_field('num_steps', str(_as_int(params.get('num_steps'), 16)))
        form_data.add_field('guidance_scale', str(_as_float(params.get('guidance_scale'), 1.2)))
        form_data.add_field('speaker_scale', str(_as_float(params.get('speaker_scale'), 1.5)))

        _language = params.get('language')
        if _language:
            form_data.add_field('language', _language)

        _instruct_prompt = _extract_instruct(params)
        if _instruct_prompt:
            form_data.add_field('instruct_prompt', _instruct_prompt)

        if task.mode == "voice_clone" and ref_path:
            form_data.add_field('prompt_audio_path', ref_path)
            if prompt_text:
                form_data.add_field('prompt_text', prompt_text)

        url = _catalog.url("dotstts", "/tts")
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=300)) as session:
            async with session.post(url, data=form_data) as response:
                if response.status != 200:
                    error_text = await response.text()
                    raise Exception(f"dots.tts服务错误: {error_text}")
                result = await response.json()
                if not result.get("success"):
                    raise Exception(result.get("detail", "dots.tts生成失败"))

                audio_path = result.get('audio_path')
                if not audio_path or not os.path.exists(audio_path):
                    raise Exception(f"dots.tts返回的音频文件不存在: {audio_path}")

                filename = _generate_meaningful_filename("dotstts", task.mode, task.text,
                                                         speaker_name=speaker_name,
                                                         instruct_prompt=_instruct_prompt)
                dest_path = os.path.join(OUTPUTS_DIR, filename)
                import shutil
                shutil.copy2(audio_path, dest_path)

                # 内容校验：instruct 模式（含方言/风格化指令）发音由指令控制，
                # 普通话 ASR 无法正确识别，用 INSTRUCT 宽松阈值，仅拦截明显生成错误
                from backend.config import AUDIO_VERIFY_INSTRUCT_THRESHOLD
                _verify_thresh = AUDIO_VERIFY_INSTRUCT_THRESHOLD if task.mode == "instruct" else None
                verify_and_cleanup(dest_path, task.text, model_tag="dots.tts",
                                    threshold=_verify_thresh)

                return {
                    'audio_file': dest_path,
                    'audio_url': f"/audio/{filename}"
                }

    except Exception as e:
        system_logger.error(f"【任务处理器】dots.tts任务失败: {e}")
        raise


async def handle_fishspeech_task(task: TaskRecord) -> Dict[str, Any]:
    """处理Fish-Speech任务 — 通过独立服务调用"""
    try:
        import aiohttp
        from backend.config import FISHSPEECH_HOST, FISHSPEECH_PORT

        await _check_subservice_health(
            FISHSPEECH_HOST, FISHSPEECH_PORT,
            "Fish-Speech", "./start_server.sh start-fishspeech"
        )

        params = task.params or {}
        batch_count = params.get('batch_count', 1)

        if batch_count > 1:
            # 设置批量任务总数
            task.batch_total = batch_count
            task.batch_completed = 0
            task_queue._save_task(task)

            from backend.routers.batch import _batch_generate_fishspeech

            def _progress_callback(completed: int, total: int):
                task_queue.update_batch_progress(task.task_id, completed, total)

            result = await _batch_generate_fishspeech(
                text=task.text,
                mode=task.mode,
                count=batch_count,
                clone_speaker_id=params.get('speaker_id'),
                reference_text=params.get('reference_text'),
                temperature=params.get('temperature', 0.8),
                top_p=params.get('top_p', 0.8),
                repetition_penalty=params.get('repetition_penalty', 1.1),
                progress_callback=_progress_callback
            )
            audio_files = result.get('audio_files', [])
            audio_urls = result.get('audio_urls', [])
            if not audio_files:
                raise Exception(
                    f"批量 {batch_count} 条全部失败：" + ("; ".join(result.get("errors") or []) or "原因未知，详见服务日志"))
            return _pack_batch_results(audio_files, audio_urls, "fishspeech")

        # 单次生成
        clone_speaker_id = params.get('speaker_id')
        speaker_name = None
        speaker_ref_text = None
        if clone_speaker_id:
            speaker = get_speaker_by_id(clone_speaker_id)
            if speaker:
                speaker_name = speaker.get("name")
                speaker_ref_text = speaker.get("reference_text")

        # 构建请求数据
        form_data = aiohttp.FormData()
        form_data.add_field('text', task.text)
        form_data.add_field('mode', task.mode)
        form_data.add_field('temperature', str(params.get('temperature', 0.8)))
        form_data.add_field('top_p', str(params.get('top_p', 0.8)))
        form_data.add_field('repetition_penalty', str(params.get('repetition_penalty', 1.1)))

        if clone_speaker_id:
            form_data.add_field('clone_speaker_id', clone_speaker_id)
        if speaker_ref_text:
            form_data.add_field('reference_text', speaker_ref_text)

        # 调用 Fish-Speech 独立服务
        url = _catalog.url("fishspeech", "/tts")

        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=180)) as session:
            async with session.post(url, data=form_data) as response:
                if response.status not in (200, 201):
                    error_text = await response.text()
                    raise Exception(f"Fish-Speech服务错误: {error_text}")

                result = await response.json()

                audio_path = result.get('audio_path')
                if not audio_path or not os.path.exists(audio_path):
                    raise Exception(f"Fish-Speech返回的音频文件不存在: {audio_path}")

                sample_rate = result.get('sample_rate', 44100)

                # 使用有意义的文件名并复制到 outputs 目录
                filename = _generate_meaningful_filename("fishspeech", task.mode, task.text,
                                                         speaker_name=speaker_name)
                dest_path = os.path.join(OUTPUTS_DIR, filename)
                import shutil
                shutil.copy2(audio_path, dest_path)

                # 内容校验
                verify_and_cleanup(dest_path, task.text, model_tag="Fish-Speech")

                return {
                    'audio_file': dest_path,
                    'audio_url': f"/audio/{filename}"
                }

    except Exception as e:
        system_logger.error(f"【任务处理器】Fish-Speech任务失败: {e}")
        raise


async def handle_indextts_task(task: TaskRecord) -> Dict[str, Any]:
    """处理IndexTTS任务 — 通过独立服务调用"""
    try:
        import aiohttp
        from backend.task_queue import task_queue
        from backend.config import INDEXTTS_HOST, INDEXTTS_PORT

        await _check_subservice_health(
            INDEXTTS_HOST, INDEXTTS_PORT,
            "IndexTTS", "./start_server.sh start-indextts"
        )

        params = task.params or {}
        batch_count = params.get('batch_count', 1)

        if batch_count > 1:
            task.batch_total = batch_count
            task.batch_completed = 0
            task_queue._save_task(task)

            from backend.routers.batch import _batch_generate_indextts

            def _progress_callback(completed: int, total: int):
                task_queue.update_batch_progress(task.task_id, completed, total)

            result = await _batch_generate_indextts(
                text=task.text,
                mode=task.mode,
                count=batch_count,
                speaker_id=params.get('speaker_id'),
                emotion_text=params.get('emotion_text'),
                progress_callback=_progress_callback,
                temperature=_as_float(params.get('temperature'), 0.8),
                top_p=_as_float(params.get('top_p'), 0.8),
                top_k=_as_int(params.get('top_k'), 30),
                emo_alpha=_as_float(params.get('emo_alpha'), 0.6),
            )
            audio_files = result.get('audio_files', [])
            audio_urls = result.get('audio_urls', [])
            if not audio_files:
                raise Exception(
                    f"批量 {batch_count} 条全部失败：" + ("; ".join(result.get("errors") or []) or "原因未知，详见服务日志"))
            return _pack_batch_results(audio_files, audio_urls, "indextts")

        # 单次生成：解析说话人参考音频后转发子服务
        speaker_id = params.get('speaker_id')
        ref_path = None
        speaker_name = None
        if speaker_id:
            speaker = get_speaker_by_id(speaker_id)
            if speaker:
                ref_path = speaker.get("audio_path")
                speaker_name = speaker.get("name")
        if not ref_path or not os.path.exists(ref_path):
            raise ValueError(f"参考音频不存在: {ref_path}")

        _emotion_text = params.get('emotion_text')

        form_data = aiohttp.FormData()
        form_data.add_field('text', task.text)
        form_data.add_field('spk_audio_prompt', ref_path)
        form_data.add_field('temperature', str(_as_float(params.get('temperature'), 0.8)))
        form_data.add_field('top_p', str(_as_float(params.get('top_p'), 0.8)))
        form_data.add_field('top_k', str(_as_int(params.get('top_k'), 30)))
        if _emotion_text and _emotion_text.strip():
            form_data.add_field('emotion_text', _emotion_text)
            form_data.add_field('emo_alpha', str(_as_float(params.get('emo_alpha'), 0.6)))

        url = _catalog.url("indextts", "/tts")
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=300)) as session:
            async with session.post(url, data=form_data) as response:
                if response.status != 200:
                    error_text = await response.text()
                    raise Exception(f"IndexTTS服务错误: {error_text}")
                result = await response.json()
                if not result.get("success"):
                    raise Exception(result.get("detail", "IndexTTS生成失败"))

                audio_path = result.get('audio_path')
                if not audio_path or not os.path.exists(audio_path):
                    raise Exception(f"IndexTTS返回的音频文件不存在: {audio_path}")

                filename = _generate_meaningful_filename("indextts", task.mode, task.text,
                                                         speaker_name=speaker_name,
                                                         instruct_prompt=_emotion_text)
                dest_path = os.path.join(OUTPUTS_DIR, filename)
                import shutil
                shutil.copy2(audio_path, dest_path)

                verify_and_cleanup(dest_path, task.text, model_tag="IndexTTS")

                return {
                    'audio_file': dest_path,
                    'audio_url': f"/audio/{filename}"
                }

    except Exception as e:
        system_logger.error(f"【任务处理器】IndexTTS任务失败: {e}")
        raise


async def handle_fireredtts_task(task: TaskRecord) -> Dict[str, Any]:
    """处理 FireRedTTS2 任务 — 直接调用引擎（与 indextts/voxcpm 同构，无独立子服务）"""
    try:
        import torchaudio
        from backend.engines import get_fireredtts2_model
        from backend.task_queue import task_queue, progress_updater

        params = task.params or {}
        batch_count = params.get('batch_count', 1)

        if batch_count > 1:
            import asyncio
            from backend.routers.batch import _batch_generate_fireredtts
            loop = asyncio.get_running_loop()

            task.batch_total = batch_count
            task.batch_completed = 0
            task_queue._save_task(task)

            def _progress_callback(completed: int, total: int):
                progress_updater.update_progress(
                    task_queue.update_batch_progress,
                    task.task_id, completed, total
                )

            _terminal = {TaskStatus.FAILED.value, TaskStatus.CANCELLED.value}

            def _cancel_check():
                return task.status in _terminal

            result = await loop.run_in_executor(
                None, _batch_generate_fireredtts,
                task.text, task.mode, batch_count,
                params.get('speaker_id'),
                float(params.get('temperature', 0.9)),
                int(params.get('topk', 30)),
                _progress_callback,
                _cancel_check
            )
            audio_files = result.get('audio_files', [])
            audio_urls = result.get('audio_urls', [])
            if not audio_files:
                raise Exception(
                    f"批量 {batch_count} 条全部失败：" + ("; ".join(result.get("errors") or []) or "原因未知，详见服务日志"))
            return _pack_batch_results(audio_files, audio_urls, "fireredtts")

        def _sync_generate():
            _speaker_id = params.get('speaker_id')
            _temperature = float(params.get('temperature', 0.9))
            _topk = int(params.get('topk', 30))

            _ref_path = None
            _prompt_text = None
            _speaker_name = None
            if task.mode == "clone" and _speaker_id:
                _speaker = get_speaker_by_id(_speaker_id)
                if _speaker:
                    _ref_path = _speaker.get("audio_path")
                    _prompt_text = _speaker.get("reference_text")
                    _speaker_name = _speaker.get("name")
                if not _ref_path or not os.path.exists(_ref_path):
                    raise ValueError(f"参考音频不存在: {_ref_path}")
                if not _prompt_text:
                    raise ValueError("该说话人缺少参考文本，请在说话人管理中补充参考文本")
            elif task.mode == "clone" and not _ref_path:
                raise ValueError("FireRedTTS 克隆模式需要提供 speaker_id")

            _model = get_fireredtts2_model()

            _filename = _generate_meaningful_filename("fireredtts", task.mode, task.text,
                                                       speaker_name=_speaker_name)
            _audio_path = os.path.join(OUTPUTS_DIR, _filename)

            if task.mode == "clone" and _ref_path:
                _audio = _model.generate_monologue(
                    text=task.text,
                    prompt_wav=_ref_path,
                    prompt_text=_prompt_text,
                    temperature=_temperature,
                    topk=_topk
                )
            else:  # random 模式
                _audio = _model.generate_monologue(
                    text=task.text,
                    temperature=_temperature,
                    topk=_topk
                )

            # 采样率 24000Hz（与路由一致），音频移至 CPU 后保存
            if hasattr(_audio, 'cpu'):
                _audio = _audio.cpu()
            torchaudio.save(_audio_path, _audio, 24000)

            verify_and_cleanup(_audio_path, task.text, model_tag="FireRedTTS")

            import torch as _torch
            if _torch.cuda.is_available():
                del _audio
                from backend.core import cleanup_memory
                cleanup_memory()

            return {
                'audio_file': _audio_path,
                'audio_url': f"/audio/{_filename}"
            }

        import asyncio
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, _sync_generate)

    except Exception as e:
        system_logger.error(f"【任务处理器】FireRedTTS任务失败: {e}")
        raise


async def handle_chattts_task(task: TaskRecord) -> Dict[str, Any]:
    """处理 ChatTTS 任务 — 直接调用引擎（随机音色，无 speaker_id），与即时路由同构。

    仅支持单条生成（该页面无批量 UI）。逻辑对照 backend/routers/tts/chattts.py。
    """
    try:
        from backend.engines import get_chattts_model
        from backend.core import preprocess_text_for_chattts, cleanup_memory, log_gpu_memory_usage

        params = task.params or {}

        def _sync_generate():
            import torch
            _temperature = float(params.get('temperature', 0.3))
            _top_P = float(params.get('top_P', 0.7))
            _top_K = int(float(params.get('top_K', 20)))

            # 预处理文本（与即时路由一致）
            _original_text = task.text
            _text = preprocess_text_for_chattts(task.text)

            chat = get_chattts_model()

            # 随机说话人
            spk_emb = chat.sample_random_speaker()

            # 限制 temperature 最小值 0.1
            safe_temperature = max(_temperature, 0.1)

            infer_params = chat.InferCodeParams(
                spk_emb=spk_emb,
                temperature=safe_temperature,
                top_P=_top_P,
                top_K=_top_K,
            )

            wavs = chat.infer(
                [_text],
                stream=False,
                params_infer_code=infer_params,
            )

            audio_data = wavs[0]
            if isinstance(audio_data, torch.Tensor):
                audio_data = audio_data.cpu().numpy()
            if audio_data.ndim > 1:
                audio_data = audio_data.squeeze()

            # save_temp_audio 内含音量归一化与 verify_and_cleanup 内容校验
            sr = 24000
            audio_path = save_temp_audio(audio_data, sr, prefix="chattts", text=_original_text)

            # 清理显存
            if torch.cuda.is_available():
                del wavs, audio_data
                cleanup_memory()
                log_gpu_memory_usage("ChatTTS")

            return {
                'audio_file': audio_path,
                'audio_url': f"/audio/{os.path.basename(audio_path)}"
            }

        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, _sync_generate)

    except Exception as e:
        system_logger.error(f"【任务处理器】ChatTTS任务失败: {e}")
        raise


async def handle_f5tts_task(task: TaskRecord) -> Dict[str, Any]:
    """处理 F5-TTS 任务 — 直接调用引擎。逻辑对照 backend/routers/tts/f5tts.py。

    仅支持单条生成（该页面无批量 UI）。参考音频优先取 speaker_id 关联音频，
    否则回退默认参考（与即时路由一致）。
    """
    try:
        from backend.engines import get_f5tts_model
        from backend.core import cleanup_memory, log_gpu_memory_usage
        from backend.config import DEFAULT_F5TTS_REF_ZH, DEFAULT_F5TTS_REF_EN, DEFAULT_F5TTS_TEXT_ZH, DEFAULT_F5TTS_TEXT_EN

        params = task.params or {}

        def _sync_generate():
            import torch
            _speaker_id = params.get('speaker_id')
            _nfe_step = int(float(params.get('nfe_step', 32)))
            _cfg_strength = float(params.get('cfg_strength', 2.0))
            _speed = float(params.get('speed', 1.0))

            ref_path = None
            use_ref_text = None

            if _speaker_id:
                _speaker = get_speaker_by_id(_speaker_id)
                if not _speaker:
                    raise ValueError(f"说话人不存在: {_speaker_id}")
                ref_path = _speaker.get("audio_path")
                if not ref_path or not os.path.exists(ref_path):
                    raise ValueError(f"说话人音频文件不存在: {ref_path}")
                use_ref_text = _speaker.get("reference_text", "")
                if not use_ref_text:
                    raise ValueError("该说话人没有参考文本")
            else:
                # 默认参考音频（按中英文判断，与即时路由一致）
                has_chinese = any('\u4e00' <= char <= '\u9fff' for char in task.text)
                if has_chinese and os.path.exists(DEFAULT_F5TTS_REF_ZH):
                    ref_path = DEFAULT_F5TTS_REF_ZH
                    use_ref_text = DEFAULT_F5TTS_TEXT_ZH
                else:
                    ref_path = DEFAULT_F5TTS_REF_EN
                    use_ref_text = DEFAULT_F5TTS_TEXT_EN

            f5tts = get_f5tts_model()
            wav, sr, _ = f5tts.infer(
                ref_file=ref_path,
                ref_text=use_ref_text,
                gen_text=task.text,
                nfe_step=_nfe_step,
                cfg_strength=_cfg_strength,
                speed=_speed,
            )

            audio_path = save_temp_audio(wav, sr, prefix="f5tts", text=task.text)

            if torch.cuda.is_available():
                cleanup_memory()
                log_gpu_memory_usage("F5-TTS")

            return {
                'audio_file': audio_path,
                'audio_url': f"/audio/{os.path.basename(audio_path)}"
            }

        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, _sync_generate)

    except Exception as e:
        system_logger.error(f"【任务处理器】F5-TTS任务失败: {e}")
        raise


async def handle_openvoice_task(task: TaskRecord) -> Dict[str, Any]:
    """处理 OpenVoice 任务 — 直接调用引擎（TTS + 音色转换）。逻辑对照 backend/routers/tts/openvoice.py。

    仅支持单条生成（该页面无批量 UI）。参考音色优先取 speaker_id 关联音频，否则用默认音色。
    """
    try:
        from backend.engines import get_openvoice_models

        params = task.params or {}

        def _sync_generate():
            import soundfile as sf
            _speaker_id = params.get('speaker_id')
            _style = params.get('style', 'default')
            _speed = float(params.get('speed', 1.0))
            _tau = float(params.get('tau', 0.3))
            _speaker = params.get('speaker', 'default')

            model_info = get_openvoice_models(use_v2=True)
            tts_model = model_info["tts"]
            converter = model_info["converter"]
            source_se = model_info["source_se"]

            # 参考音色编码
            ref_path = None
            if _speaker_id:
                _speaker_data = get_speaker_by_id(_speaker_id)
                if not _speaker_data:
                    raise ValueError(f"说话人不存在: {_speaker_id}")
                ref_path = _speaker_data.get("audio_path")
                if not ref_path or not os.path.exists(ref_path):
                    raise ValueError(f"说话人音频文件不存在: {ref_path}")

            if ref_path:
                target_se = converter.extract_se([ref_path])
            else:
                target_se = source_se.get("zh", source_se.get("en"))

            # TTS 生成源音频
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            src_path = os.path.join(OUTPUTS_DIR, f"openvoice_tmp_{timestamp}.wav")
            tts_model.tts(task.text, src_path, speaker=_speaker, language='Chinese', speed=_speed)

            # 音色转换
            save_path = os.path.join(OUTPUTS_DIR, f"openvoice_{timestamp}.wav")
            converter.convert(
                audio_src_path=src_path,
                src_se=source_se.get("zh", source_se.get("en")),
                tgt_se=target_se,
                output_path=save_path,
                message="@MyShell",
                tau=_tau,
            )

            # 清理临时文件
            if os.path.exists(src_path):
                os.remove(src_path)

            # 读取并统一保存（save_temp_audio 内含归一化 + 内容校验）
            audio_data, sr = sf.read(save_path)
            audio_path = save_temp_audio(audio_data, sr, prefix="openvoice", text=task.text)

            import torch as _torch
            if _torch.cuda.is_available():
                from backend.core import cleanup_memory, log_gpu_memory_usage
                cleanup_memory()
                log_gpu_memory_usage("OpenVoice")

            return {
                'audio_file': audio_path,
                'audio_url': f"/audio/{os.path.basename(audio_path)}"
            }

        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, _sync_generate)

    except Exception as e:
        system_logger.error(f"【任务处理器】OpenVoice任务失败: {e}")
        raise


async def handle_fireredtts3_task(task: TaskRecord) -> Dict[str, Any]:
    """处理 FireRedTTS3 任务 —— 通过独立 HTTP 服务（8013，transformers 5.x）。

    与 OmniVoice 同构：健康检查 → POST /tts → 取回 audio_path → 落地 outputs。
    支持四类模式：clone / voice_design / semantic_edit / acoustic_edit。
    """
    try:
        import aiohttp

        from backend.config import FIREREDTTS3_HOST, FIREREDTTS3_PORT, AUDIO_VERIFY_INSTRUCT_THRESHOLD
        await _check_subservice_health(
            FIREREDTTS3_HOST, FIREREDTTS3_PORT,
            "FireRedTTS3", "./start_server.sh start-fireredtts3"
        )

        params = task.params or {}
        batch_count = params.get('batch_count', 1)

        # 编辑类不支持批量（每次编辑针对特定音频）
        if batch_count > 1 and task.mode in ("semantic_edit", "acoustic_edit"):
            raise ValueError("语义/声学编辑模式不支持批量生成")

        if batch_count > 1:
            task.batch_total = batch_count
            task.batch_completed = 0
            task_queue._save_task(task)

            from backend.routers.batch import _batch_generate_fireredtts3

            def _progress_callback(completed: int, total: int):
                task_queue.update_batch_progress(task.task_id, completed, total)

            result = await _batch_generate_fireredtts3(
                text=task.text,
                mode=task.mode,
                count=batch_count,
                speaker_id=params.get('speaker_id'),
                voice_design_prompt=params.get('voice_design_prompt'),
                language=params.get('language'),
                n_timesteps=int(params.get('n_timesteps', 10)),
                inference_cfg=float(params.get('inference_cfg', 2.0)),
                seed=int(params.get('seed', 1234)),
                stop_threshold=float(params.get('stop_threshold', 0.5)),
                cross_fade_ms=float(params.get('cross_fade_ms', 50.0)),
                progress_callback=_progress_callback,
            )
            audio_files = result.get('audio_files', [])
            audio_urls = result.get('audio_urls', [])
            if not audio_files:
                raise Exception(
                    f"批量 {batch_count} 条全部失败：" + ("; ".join(result.get("errors") or []) or "原因未知，详见服务日志"))
            return _pack_batch_results(audio_files, audio_urls, "fireredtts3")

        # ---- 单条生成 ----
        # 解析参数
        speaker_id = params.get('speaker_id')
        voice_design_prompt = params.get('voice_design_prompt')
        # 编辑指令：优先取专用字段，回退到 task.text（前端编辑模式可直接把指令填入文本框）
        edit_instruction = (params.get('edit_instruction')
                            or params.get('instruct_text')
                            or params.get('control_prompt'))
        edit_audio = params.get('edit_audio')
        language = params.get('language')
        n_timesteps = int(params.get('n_timesteps', 10))
        inference_cfg = float(params.get('inference_cfg', 2.0))
        seed = int(params.get('seed', 1234))
        stop_threshold = float(params.get('stop_threshold', 0.5))
        cross_fade_ms = float(params.get('cross_fade_ms', 50.0))

        # 克隆模式：取 speaker 参考音频与文本
        ref_audio = None
        ref_text = None
        if task.mode == "clone":
            if not speaker_id:
                raise ValueError("FireRedTTS3 克隆模式需要 speaker_id")
            speaker = get_speaker_by_id(speaker_id)
            if not speaker:
                raise ValueError(f"说话人不存在: {speaker_id}")
            ref_audio = speaker.get("audio_path")
            ref_text = speaker.get("reference_text")
            if not ref_audio or not os.path.exists(ref_audio):
                raise ValueError(f"参考音频不存在: {ref_audio}")
            if not ref_text:
                raise ValueError("该说话人缺少参考文本，请在说话人管理中补充")

        # 编辑模式：必须提供编辑音频
        if task.mode in ("semantic_edit", "acoustic_edit"):
            if not edit_audio or not os.path.exists(edit_audio):
                raise ValueError(f"{task.mode} 模式需要有效的 edit_audio 路径")
            if not edit_instruction:
                # 回退：编辑模式允许把指令直接填入主文本框
                edit_instruction = task.text
            if not edit_instruction:
                raise ValueError(f"{task.mode} 模式需要 edit_instruction")
        if task.mode == "voice_design" and not voice_design_prompt:
            raise ValueError("voice_design 模式需要 voice_design_prompt")

        # 构建表单数据
        form_data = aiohttp.FormData()
        form_data.add_field('text', task.text)
        form_data.add_field('mode', task.mode)
        form_data.add_field('language', language or '')
        form_data.add_field('n_timesteps', str(n_timesteps))
        form_data.add_field('inference_cfg', str(inference_cfg))
        form_data.add_field('seed', str(seed))
        form_data.add_field('stop_threshold', str(stop_threshold))
        form_data.add_field('cross_fade_ms', str(cross_fade_ms))

        if task.mode == "clone":
            form_data.add_field('ref_audio', ref_audio)
            form_data.add_field('ref_text', ref_text or '')
        elif task.mode == "voice_design":
            form_data.add_field('voice_design_prompt', voice_design_prompt)
        else:  # 编辑
            form_data.add_field('edit_instruction', edit_instruction)
            form_data.add_field('edit_audio', edit_audio)

        url = _catalog.url("fireredtts3", "/tts")
        # 编辑/含懒加载首响应可能较慢
        timeout = aiohttp.ClientTimeout(total=300 if task.mode in ("semantic_edit", "acoustic_edit") else 180)

        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, data=form_data) as response:
                if response.status != 200:
                    error_text = await response.text()
                    raise Exception(f"FireRedTTS3服务错误: {error_text}")

                result = await response.json()
                if not result.get("success"):
                    raise Exception(result.get("message", "FireRedTTS3生成失败"))

                audio_path = result.get('audio_path')
                gen_text = result.get('gen_text')
                if not audio_path or not os.path.exists(audio_path):
                    raise Exception(f"FireRedTTS3返回的音频文件不存在: {audio_path}")

                filename = _generate_meaningful_filename(
                    "fireredtts3", task.mode, task.text,
                    instruct_prompt=_extract_instruct(params) or edit_instruction,
                )
                dest_path = os.path.join(OUTPUTS_DIR, filename)
                import shutil
                shutil.copy2(audio_path, dest_path)
                try:
                    os.remove(audio_path)
                except Exception:
                    pass

                # 内容校验：
                # - clone：用默认阈值（普通话基准）
                # - voice_design：风格化发音，用 INSTRUCT 阈值
                # - 编辑类：编辑后内容与输入文本不一致，跳过校验
                if task.mode == "clone":
                    verify_and_cleanup(dest_path, task.text, model_tag="FireRedTTS3")
                elif task.mode == "voice_design":
                    verify_and_cleanup(dest_path, task.text, model_tag="FireRedTTS3-Design",
                                       threshold=AUDIO_VERIFY_INSTRUCT_THRESHOLD)
                # 编辑类不校验

                ret = {
                    'audio_file': dest_path,
                    'audio_url': f"/audio/{filename}",
                }
                if gen_text:
                    ret['gen_text'] = gen_text
                return ret

    except Exception as e:
        system_logger.error(f"【任务处理器】FireRedTTS3任务失败: {e}")
        raise


async def handle_seedvc_task(task: TaskRecord) -> Dict[str, Any]:
    """处理 Seed-VC 音声转换任务 —— 通过独立 HTTP 服务（8014）。

    与 FireRedTTS3 同构：健康检查 → POST /vc → 取回 audio_path → 落地 outputs。
    输入是音频而非文本：source_audio（内容）+ speaker_id 或 target_audio（目标音色）。
    输出内容与源音频一致，无可对照文本，不做内容校验（verify_and_cleanup）。
    """
    try:
        import aiohttp

        from backend.config import SEEDVC_HOST, SEEDVC_PORT
        await _check_subservice_health(
            SEEDVC_HOST, SEEDVC_PORT,
            "Seed-VC", "./start_server.sh start-seedvc"
        )

        params = task.params or {}

        # ---- 解析源音频（必须） ----
        source_audio = params.get('source_audio')
        if not source_audio or not os.path.exists(source_audio):
            raise ValueError(f"需要有效的内容音频 source_audio: {source_audio}")

        # ---- 解析目标音色参考（speaker_id 优先，否则自定义 target_audio） ----
        speaker = None
        target_audio = params.get('target_audio')
        speaker_id = params.get('speaker_id')
        if speaker_id:
            speaker = get_speaker_by_id(speaker_id)
            if not speaker:
                raise ValueError(f"说话人不存在: {speaker_id}")
            target_audio = speaker.get("audio_path")
        if not target_audio or not os.path.exists(target_audio):
            raise ValueError(f"需要有效的目标音色参考音频: {target_audio}")

        # ---- 推理参数（容错转换） ----
        diffusion_steps = _as_int(params.get('diffusion_steps'), 30)
        length_adjust = _as_float(params.get('length_adjust'), 1.0)
        inference_cfg_rate = _as_float(params.get('inference_cfg_rate'), 0.7)

        form_data = aiohttp.FormData()
        form_data.add_field('source_audio', source_audio)
        form_data.add_field('target_audio', target_audio)
        form_data.add_field('diffusion_steps', str(diffusion_steps))
        form_data.add_field('length_adjust', str(length_adjust))
        form_data.add_field('inference_cfg_rate', str(inference_cfg_rate))

        url = _catalog.url("seedvc", "/vc")
        # 首次含懒加载（~10-20s）+ 推理，放宽超时
        timeout = aiohttp.ClientTimeout(total=300)

        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, data=form_data) as response:
                if response.status != 200:
                    error_text = await response.text()
                    raise Exception(f"Seed-VC服务错误: {error_text}")

                result = await response.json()
                if not result.get("success"):
                    raise Exception(result.get("message", "Seed-VC转换失败"))

                audio_path = result.get('audio_path')
                if not audio_path or not os.path.exists(audio_path):
                    raise Exception(f"Seed-VC返回的音频文件不存在: {audio_path}")

                # 文件名：源音频名摘要复用 text 摘要位
                _spk_name = speaker.get("name") if speaker else None
                _src_base = os.path.splitext(os.path.basename(source_audio))[0][:30]
                filename = _generate_meaningful_filename(
                    "seedvc", "convert", _src_base, speaker_name=_spk_name,
                )
                dest_path = os.path.join(OUTPUTS_DIR, filename)
                import shutil
                shutil.copy2(audio_path, dest_path)
                try:
                    os.remove(audio_path)
                except Exception:
                    pass

                # 音声转换不做内容校验：输出内容=源音频内容，无对照文本
                return {
                    'audio_file': dest_path,
                    'audio_url': f"/audio/{filename}",
                }

    except Exception as e:
        system_logger.error(f"【任务处理器】Seed-VC任务失败: {e}")
        raise


async def handle_sovits_task(task: TaskRecord) -> Dict[str, Any]:
    """处理 so-vits-svc 歌声转换任务 —— 通过独立 HTTP 服务（8017）。

    与 Seed-VC/MeanVC 同构：健康检查 → POST /convert → 取回 audio_path → 落地 outputs。
    输入是音频而非文本：source_audio（内容）+ model_name + speaker（模型内说话人）。
    音色来自训练好的模型本身，无可对照文本，不做内容校验（verify_and_cleanup）。
    """
    try:
        import aiohttp

        from backend.config import SOVITS_HOST, SOVITS_PORT
        await _check_subservice_health(
            SOVITS_HOST, SOVITS_PORT,
            "so-vits-svc", "./start_server.sh start-sovits"
        )

        params = task.params or {}

        # ---- 解析源音频（必须） ----
        source_audio = params.get('source_audio')
        if not source_audio or not os.path.exists(source_audio):
            raise ValueError(f"需要有效的内容音频 source_audio: {source_audio}")

        # ---- 模型与说话人（必须，音色来自模型本身） ----
        model_name = params.get('model_name')
        speaker = params.get('speaker')
        if not model_name or not speaker:
            raise ValueError("需要 model_name（模型名）与 speaker（模型内说话人名）")

        # ---- 推理参数（容错转换） ----
        trans = _as_int(params.get('trans'), 0)
        f0_predictor = params.get('f0_predictor') or 'rmvpe'
        auto_predict_f0 = str(params.get('auto_predict_f0', False)).lower() == 'true'
        shallow_diffusion = str(params.get('shallow_diffusion', False)).lower() == 'true'
        k_step = _as_int(params.get('k_step'), 100)
        slice_db = _as_int(params.get('slice_db'), -40)
        noice_scale = _as_float(params.get('noice_scale'), 0.4)

        form_data = aiohttp.FormData()
        form_data.add_field('source_audio', source_audio)
        form_data.add_field('model_name', model_name)
        form_data.add_field('speaker', speaker)
        form_data.add_field('trans', str(trans))
        form_data.add_field('f0_predictor', f0_predictor)
        form_data.add_field('auto_predict_f0', str(auto_predict_f0).lower())
        form_data.add_field('shallow_diffusion', str(shallow_diffusion).lower())
        form_data.add_field('k_step', str(k_step))
        form_data.add_field('slice_db', str(slice_db))
        form_data.add_field('noice_scale', str(noice_scale))

        url = _catalog.url("sovits", "/convert")
        # 首次含懒加载（contentvec+模型 ~20s）+ 推理，放宽超时
        timeout = aiohttp.ClientTimeout(total=300)

        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, data=form_data) as response:
                if response.status != 200:
                    error_text = await response.text()
                    raise Exception(f"so-vits-svc服务错误: {error_text}")

                result = await response.json()
                if not result.get("success"):
                    raise Exception(result.get("message", "so-vits-svc转换失败"))

                audio_path = result.get('audio_path')
                if not audio_path or not os.path.exists(audio_path):
                    raise Exception(f"so-vits-svc返回的音频文件不存在: {audio_path}")

                # 文件名：源音频名摘要复用 text 摘要位；说话人名进 speaker 位
                _src_base = os.path.splitext(os.path.basename(source_audio))[0][:30]
                filename = _generate_meaningful_filename(
                    "sovits", "convert", _src_base, speaker_name=speaker,
                )
                dest_path = os.path.join(OUTPUTS_DIR, filename)
                import shutil
                shutil.copy2(audio_path, dest_path)
                try:
                    os.remove(audio_path)
                except Exception:
                    pass

                # 音声转换不做内容校验：输出内容=源音频内容，无对照文本
                return {
                    'audio_file': dest_path,
                    'audio_url': f"/audio/{filename}",
                }

    except Exception as e:
        system_logger.error(f"【任务处理器】so-vits-svc任务失败: {e}")
        raise


async def handle_meanvc_task(task: TaskRecord) -> Dict[str, Any]:
    """处理 MeanVC 音声转换任务 —— 通过独立 HTTP 服务（8015）。

    与 Seed-VC 同构：健康检查 → POST /vc → 取回 audio_path → 落地 outputs。
    输入是音频而非文本：source_audio（内容）+ speaker_id 或 target_audio（目标音色）。
    输出内容与源音频一致，无可对照文本，不做内容校验（verify_and_cleanup）。
    """
    try:
        import aiohttp

        from backend.config import MEANVC_HOST, MEANVC_PORT
        await _check_subservice_health(
            MEANVC_HOST, MEANVC_PORT,
            "MeanVC", "./start_server.sh start-meanvc"
        )

        params = task.params or {}

        # ---- 解析源音频（必须） ----
        source_audio = params.get('source_audio')
        if not source_audio or not os.path.exists(source_audio):
            raise ValueError(f"需要有效的内容音频 source_audio: {source_audio}")

        # ---- 解析目标音色参考（speaker_id 优先，否则自定义 target_audio） ----
        speaker = None
        target_audio = params.get('target_audio')
        speaker_id = params.get('speaker_id')
        if speaker_id:
            speaker = get_speaker_by_id(speaker_id)
            if not speaker:
                raise ValueError(f"说话人不存在: {speaker_id}")
            target_audio = speaker.get("audio_path")
        if not target_audio or not os.path.exists(target_audio):
            raise ValueError(f"需要有效的目标音色参考音频: {target_audio}")

        # ---- 推理参数（容错转换；chunk_size 为模型训练期绑定值，不可调，服务端固定 20） ----
        steps = _as_int(params.get('steps'), 2)

        form_data = aiohttp.FormData()
        form_data.add_field('source_audio', source_audio)
        form_data.add_field('target_audio', target_audio)
        form_data.add_field('steps', str(steps))

        url = _catalog.url("meanvc", "/vc")
        # 首次含懒加载（~20s）+ 推理，放宽超时
        timeout = aiohttp.ClientTimeout(total=300)

        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, data=form_data) as response:
                if response.status != 200:
                    error_text = await response.text()
                    raise Exception(f"MeanVC服务错误: {error_text}")

                result = await response.json()
                if not result.get("success"):
                    raise Exception(result.get("message", "MeanVC转换失败"))

                audio_path = result.get('audio_path')
                if not audio_path or not os.path.exists(audio_path):
                    raise Exception(f"MeanVC返回的音频文件不存在: {audio_path}")

                # 文件名：源音频名摘要复用 text 摘要位
                _spk_name = speaker.get("name") if speaker else None
                _src_base = os.path.splitext(os.path.basename(source_audio))[0][:30]
                filename = _generate_meaningful_filename(
                    "meanvc", "convert", _src_base, speaker_name=_spk_name,
                )
                dest_path = os.path.join(OUTPUTS_DIR, filename)
                import shutil
                shutil.copy2(audio_path, dest_path)
                try:
                    os.remove(audio_path)
                except Exception:
                    pass

                # 音声转换不做内容校验：输出内容=源音频内容，无对照文本
                return {
                    'audio_file': dest_path,
                    'audio_url': f"/audio/{filename}",
                }

    except Exception as e:
        system_logger.error(f"【任务处理器】MeanVC任务失败: {e}")
        raise


async def handle_vevo_task(task: TaskRecord) -> Dict[str, Any]:
    """处理 Vevo 音声转换任务 —— 通过独立 HTTP 服务（8016）。

    与 Seed-VC / MeanVC 同构：健康检查 → POST /vc → 取回 audio_path → 落地 outputs。
    输入是音频而非文本：source_audio（内容）+ speaker_id 或 target_audio（目标音色）。
    输出内容与源音频一致，无可对照文本，不做内容校验（verify_and_cleanup）。
    """
    try:
        import aiohttp

        from backend.config import VEVO_HOST, VEVO_PORT
        await _check_subservice_health(
            VEVO_HOST, VEVO_PORT,
            "Vevo", "./start_server.sh start-vevo"
        )

        params = task.params or {}

        # ---- 解析源音频（必须） ----
        source_audio = params.get('source_audio')
        if not source_audio or not os.path.exists(source_audio):
            raise ValueError(f"需要有效的内容音频 source_audio: {source_audio}")

        # ---- 解析目标音色参考（speaker_id 优先，否则自定义 target_audio） ----
        speaker = None
        target_audio = params.get('target_audio')
        speaker_id = params.get('speaker_id')
        if speaker_id:
            speaker = get_speaker_by_id(speaker_id)
            if not speaker:
                raise ValueError(f"说话人不存在: {speaker_id}")
            target_audio = speaker.get("audio_path")
        if not target_audio or not os.path.exists(target_audio):
            raise ValueError(f"需要有效的目标音色参考音频: {target_audio}")

        # ---- 推理参数（容错转换；flow_matching_steps 反扩散步数，默认 32） ----
        flow_matching_steps = _as_int(params.get('flow_matching_steps'), 32)

        form_data = aiohttp.FormData()
        form_data.add_field('source_audio', source_audio)
        form_data.add_field('target_audio', target_audio)
        form_data.add_field('flow_matching_steps', str(flow_matching_steps))

        url = _catalog.url("vevo", "/vc")
        # 首次含懒加载（~15s）+ 推理，放宽超时
        timeout = aiohttp.ClientTimeout(total=300)

        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, data=form_data) as response:
                if response.status != 200:
                    error_text = await response.text()
                    raise Exception(f"Vevo服务错误: {error_text}")

                result = await response.json()
                if not result.get("success"):
                    raise Exception(result.get("message", "Vevo转换失败"))

                audio_path = result.get('audio_path')
                if not audio_path or not os.path.exists(audio_path):
                    raise Exception(f"Vevo返回的音频文件不存在: {audio_path}")

                # 文件名：源音频名摘要复用 text 摘要位
                _spk_name = speaker.get("name") if speaker else None
                _src_base = os.path.splitext(os.path.basename(source_audio))[0][:30]
                filename = _generate_meaningful_filename(
                    "vevo", "convert", _src_base, speaker_name=_spk_name,
                )
                dest_path = os.path.join(OUTPUTS_DIR, filename)
                import shutil
                shutil.copy2(audio_path, dest_path)
                try:
                    os.remove(audio_path)
                except Exception:
                    pass

                # 音声转换不做内容校验：输出内容=源音频内容，无对照文本
                return {
                    'audio_file': dest_path,
                    'audio_url': f"/audio/{filename}",
                }

    except Exception as e:
        system_logger.error(f"【任务处理器】Vevo任务失败: {e}")
        raise


# AuK 任务模式白名单（与服务端 auk_service.MODE_SPECS 一致）
AUK_MODES = {
    "zeroshot_tts", "instruct_tts",
    "content_edit", "lyric_edit",
    "pitch_edit", "speed_edit", "volume_edit",
    "emotion_edit", "timbre_edit", "deaccent",
    "nonverbal_remove", "nonverbal_add",
    "whisper_to_normal", "normal_to_whisper",
    "speech_enhance", "speech_separation", "music_separation",
    "target_speaker_extraction", "raw",
}

# AuK instruction_params 里各模式的已知结构化字段（超出的字段并入透传，
# 服务端 _build_instruction 只取自己需要的键，多余键无害）
AUK_KNOWN_PARAM_KEYS = {
    "text", "voice_description", "original_text", "new_text",
    "original_lyric", "new_lyric", "direction", "semitones",
    "speed", "decibels", "emotion", "timbre_description",
    "sound_type", "position", "enhance_mode", "issue_type",
    "speaker_order", "extract_mode", "speaker_content",
    "raw_instruction", "gen_seconds", "seed", "model_variant",
}


async def handle_auk_task(task: TaskRecord) -> Dict[str, Any]:
    """处理 AuK 语音生成/编辑任务 —— 通过独立 HTTP 服务（8018）。

    AuK 是统一指令接口的生成+编辑基础模型：18 种任务模式共用一个
    POST /generate 端点，由 mode 决定指令模板。输入因模式而异：
      - zeroshot_tts：参考音频（speaker_id 说话人库 或 ref_audio 上传）+ text
      - instruct_tts：纯文本（voice_description + text）
      - 其余编辑/增强模式：source_audio 源音频 + 结构化参数
    输出无可对照文本（或时长受 gen_seconds 控制），不做内容校验。
    """
    try:
        import aiohttp

        from backend.config import AUK_HOST, AUK_PORT
        await _check_subservice_health(
            AUK_HOST, AUK_PORT,
            "AuK", "./start_server.sh start-auk"
        )

        params = task.params or {}

        # mode 由 /tasks/submit 放进 TaskRecord.mode（不在 params 里），兼容两种来源
        mode = task.mode or params.get('mode')
        if not mode or mode not in AUK_MODES:
            raise ValueError(f"无效的 AuK 任务模式: {mode}（支持: {', '.join(sorted(AUK_MODES))}）")

        # ---- 解析音频（模式相关性在服务端校验，这里只做存在性检查） ----
        audio = params.get('source_audio') or params.get('ref_audio')
        speaker_id = params.get('speaker_id')
        if speaker_id and not audio:
            # 零样本克隆走说话人库
            speaker = get_speaker_by_id(speaker_id)
            if not speaker:
                raise ValueError(f"说话人不存在: {speaker_id}")
            audio = speaker.get("audio_path")
            if not audio or not os.path.exists(audio):
                raise ValueError(f"说话人参考音频不存在: {audio}")
        if audio and not os.path.exists(audio):
            raise ValueError(f"音频文件不存在: {audio}")

        # ---- 收集结构化参数（服务端拼指令模板用） ----
        # 前端把结构化参数打包成 instruction_params JSON 字符串提交；
        # 兼容两种形式：JSON 字符串 / 直接平铺在 params 顶层
        instruction_params = {}
        raw_ip = params.get('instruction_params')
        if raw_ip:
            if isinstance(raw_ip, str):
                try:
                    instruction_params = json.loads(raw_ip) or {}
                except (json.JSONDecodeError, TypeError):
                    raise ValueError("instruction_params 不是合法的 JSON 字符串")
            elif isinstance(raw_ip, dict):
                instruction_params = dict(raw_ip)
        for k, v in params.items():
            if k in AUK_KNOWN_PARAM_KEYS and k not in ("gen_seconds", "seed", "model_variant"):
                if v is not None and str(v).strip() != "":
                    instruction_params[k] = v if not isinstance(v, str) else v.strip()

        form_data = aiohttp.FormData()
        form_data.add_field('mode', mode)
        form_data.add_field('instruction_params', json.dumps(instruction_params, ensure_ascii=False))
        form_data.add_field('audio', audio or "")
        if params.get('gen_seconds'):
            form_data.add_field('gen_seconds', str(_as_float(params.get('gen_seconds'), 0.0)))
        if params.get('seed') not in (None, ""):
            form_data.add_field('seed', str(_as_int(params.get('seed'), 0)))
        form_data.add_field('model_variant', params.get('model_variant') or "flash")

        url = _catalog.url("auk", "/generate")
        # 首次含懒加载（~20s）+ Base 变体推理可达 60s+，放宽超时
        timeout = aiohttp.ClientTimeout(total=300)

        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, data=form_data) as response:
                if response.status != 200:
                    error_text = await response.text()
                    raise Exception(f"AuK服务错误: {error_text}")

                result = await response.json()
                if not result.get("success"):
                    raise Exception(result.get("detail") or result.get("message") or "AuK生成失败")

                audio_path = result.get('audio_path')
                if not audio_path or not os.path.exists(audio_path):
                    raise Exception(f"AuK返回的音频文件不存在: {audio_path}")

                instruction = result.get('instruction') or mode
                filename = _generate_meaningful_filename(
                    "auk", mode, instruction[:60],
                )
                dest_path = os.path.join(OUTPUTS_DIR, filename)
                import shutil
                shutil.copy2(audio_path, dest_path)
                try:
                    os.remove(audio_path)
                except Exception:
                    pass

                # AuK 输出不做内容校验：编辑/增强类任务无对照文本，
                # TTS 类任务时长由 gen_seconds 控制
                return {
                    'audio_file': dest_path,
                    'audio_url': f"/audio/{filename}",
                    'instruction': instruction,
                    'duration': result.get('duration'),
                }

    except Exception as e:
        system_logger.error(f"【任务处理器】AuK任务失败: {e}")
        raise


async def handle_yue_task(task: TaskRecord) -> Dict[str, Any]:
    """处理 YuE2 歌曲生成任务 —— 通过独立 HTTP 服务（8019）。

    与 Seed-VC / MeanVC / Vevo 同构：健康检查 → POST /generate → 取回
    audio_path → 落地 outputs。输入是歌词+风格而非文本/音频：
      - style：风格描述（语言/曲风/人声/乐器/BPM），由 params.style 提供
      - lyrics：歌词（[Verse]/[Chorus] 段落标记），复用 task.text 承载
      - cot：乐谱规划模式 full/melody/off（默认 full）
    输出是整首歌曲，无逐句对照文本，不做内容校验（verify_and_cleanup）。
    """
    try:
        import aiohttp

        from backend.config import YUE_HOST, YUE_PORT
        await _check_subservice_health(
            YUE_HOST, YUE_PORT,
            "YuE", "./start_server.sh start-yue"
        )

        params = task.params or {}

        # ---- 歌词（必须）：任务 text 字段承载，兼容 params.lyrics ----
        lyrics = task.text or params.get('lyrics')
        if not lyrics or not lyrics.strip():
            raise ValueError("歌词不能为空")

        # ---- 风格（必须） ----
        style = params.get('style')
        if not style or not style.strip():
            raise ValueError("需要有效的风格描述 style")

        # ---- 推理参数 ----
        # cot 由 /tasks/submit 放进 TaskRecord.mode（前端表单的 mode 字段），
        # 兼容 params.cot 两种来源（与 AuK 的 mode 处理同构）
        cot = task.mode or params.get('cot') or "full"
        if cot not in ("full", "melody", "off"):
            raise ValueError(f"无效的 cot 模式: {cot}（支持 full/melody/off）")
        abc = params.get('abc')
        if abc and cot == "off":
            raise ValueError("外部 ABC 乐谱要求 cot=full 或 melody")

        form_data = aiohttp.FormData()
        form_data.add_field('style', style.strip())
        form_data.add_field('lyrics', lyrics.strip())
        form_data.add_field('cot', cot)
        if params.get('seed') not in (None, ""):
            form_data.add_field('seed', str(_as_int(params.get('seed'), 0)))
        if abc:
            form_data.add_field('abc', abc)

        url = _catalog.url("yue", "/generate")
        # 首次含懒加载（~15s）+ 整首歌生成 30-60s，放宽超时
        timeout = aiohttp.ClientTimeout(total=600)

        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, data=form_data) as response:
                if response.status != 200:
                    error_text = await response.text()
                    raise Exception(f"YuE服务错误: {error_text}")

                result = await response.json()
                if not result.get("success"):
                    raise Exception(result.get("detail") or result.get("message") or "YuE生成失败")

                audio_path = result.get('audio_path')
                if not audio_path or not os.path.exists(audio_path):
                    raise Exception(f"YuE返回的音频文件不存在: {audio_path}")

                # 文件名：风格描述摘要复用 text 摘要位
                filename = _generate_meaningful_filename(
                    "yue", cot, style[:60],
                )
                dest_path = os.path.join(OUTPUTS_DIR, filename)
                import shutil
                shutil.copy2(audio_path, dest_path)
                try:
                    os.remove(audio_path)
                except Exception:
                    pass

                # 歌曲输出无逐句对照文本，不做内容校验
                return {
                    'audio_file': dest_path,
                    'audio_url': f"/audio/{filename}",
                    'duration': result.get('duration'),
                    'truncated': result.get('truncated'),
                }

    except Exception as e:
        system_logger.error(f"【任务处理器】YuE任务失败: {e}")
        raise


async def handle_breeze_task(task: TaskRecord) -> Dict[str, Any]:
    """处理 Breeze TTS 2 任务 —— 通过独立 HTTP 服务（8317）。

    BreezeBlue Breeze TTS 2 四模式：
      tts_plain       纯文本合成（无参考、无指令）
      voice_design    音色设计（voice_design_prompt 作指令，建议 cfg_scale=4）
      voice_clone     语音克隆（speaker_id 解析参考音频+精确文字稿）
      voice_direction 克隆+指令控制（参考音频 + control_prompt 作指令，建议 cfg_scale=4）
    文本可内联声音事件标签：中文 [笑][咳嗽][清嗓子][叹气]，英文 (laugh)(cough) 等。
    """
    try:
        import aiohttp

        from backend.config import BREEZE_HOST, BREEZE_PORT
        await _check_subservice_health(
            BREEZE_HOST, BREEZE_PORT,
            "Breeze TTS", "./start_server.sh start-breeze"
        )

        params = task.params or {}
        batch_count = params.get('batch_count', 1)

        if batch_count > 1:
            task.batch_total = batch_count
            task.batch_completed = 0
            task_queue._save_task(task)

            from backend.routers.batch import _batch_generate_breeze

            def _progress_callback(completed: int, total: int):
                task_queue.update_batch_progress(task.task_id, completed, total)

            result = await _batch_generate_breeze(
                text=task.text,
                mode=task.mode,
                count=batch_count,
                speaker_id=params.get('speaker_id'),
                voice_design_prompt=params.get('voice_design_prompt'),
                control_prompt=params.get('control_prompt'),
                cfg_scale=_as_float(params.get('cfg_scale'), None),
                progress_callback=_progress_callback,
            )
            audio_files = result.get('audio_files', [])
            audio_urls = result.get('audio_urls', [])
            if not audio_files:
                raise Exception(
                    f"批量 {batch_count} 条全部失败：" + ("; ".join(result.get("errors") or []) or "原因未知，详见服务日志"))
            return _pack_batch_results(audio_files, audio_urls, "breeze")

        # ---- 指令来源映射 ----
        instruction = None
        if task.mode in ("voice_design", "voice_direction"):
            instruction = params.get('voice_design_prompt') or params.get('control_prompt')
            if not instruction or not instruction.strip():
                raise ValueError(f"{task.mode} 模式需要音色描述或指令文本")

        # ---- 克隆参考音频解析（voice_clone / voice_direction） ----
        ref_path = None
        ref_text = None
        speaker_name = None
        if task.mode in ("voice_clone", "voice_direction"):
            speaker_id = params.get('speaker_id')
            if not speaker_id:
                raise ValueError(f"{task.mode} 模式需要 speaker_id")
            speaker_info = get_speaker_by_id(speaker_id)
            if not speaker_info:
                raise ValueError(f"说话人不存在: {speaker_id}")
            ref_path = speaker_info.get("audio_path")
            ref_text = speaker_info.get("reference_text", "")
            speaker_name = speaker_info.get("name")
            if not ref_path or not os.path.exists(ref_path):
                raise ValueError(f"参考音频不存在: {ref_path}")
            if not ref_text:
                raise ValueError(f"说话人 {speaker_name} 缺少参考文字稿（精确 transcript）")

        # ---- 采样参数透传 ----
        cfg_scale = _as_float(params.get('cfg_scale'), None)
        if cfg_scale is None:
            # 设计/指令模式官方推荐 cfg=4 强化指令跟随；克隆/纯文本默认 1
            cfg_scale = 4.0 if task.mode in ("voice_design", "voice_direction") else 1.0
        elif not 0 < cfg_scale <= 20:
            raise ValueError(f"无效的 cfg_scale: {cfg_scale}（0-20）")
        seed = _as_int(params.get('seed'), None)

        form_data = aiohttp.FormData()
        form_data.add_field('text', task.text)
        form_data.add_field('mode', task.mode)
        if instruction:
            form_data.add_field('instruction', instruction.strip())
        if ref_path:
            form_data.add_field('ref_audio_path', ref_path)
            form_data.add_field('ref_text', ref_text)
        form_data.add_field('cfg_scale', str(cfg_scale))
        if seed is not None:
            form_data.add_field('seed', str(seed))

        url = _catalog.url("breeze", "/generate")
        # 首次含懒加载（~30s）+ 生成（RTF~2），放宽超时
        timeout = aiohttp.ClientTimeout(total=600)

        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, data=form_data) as response:
                if response.status != 200:
                    error_text = await response.text()
                    raise Exception(f"Breeze服务错误: {error_text[:500]}")

                result = await response.json()
                if not result.get("success"):
                    raise Exception(result.get("detail") or "Breeze生成失败")

                audio_path = result.get('audio_path')
                if not audio_path or not os.path.exists(audio_path):
                    raise Exception(f"Breeze返回的音频文件不存在: {audio_path}")

                filename = _generate_meaningful_filename(
                    "breeze", task.mode, task.text,
                    speaker_name=speaker_name,
                    instruct_prompt=instruction,
                )
                dest_path = os.path.join(OUTPUTS_DIR, filename)
                import shutil
                shutil.copy2(audio_path, dest_path)
                try:
                    os.remove(audio_path)
                except Exception:
                    pass

                # 内容校验：
                # - tts_plain / voice_clone：默认阈值（普通话基准）
                # - voice_design / voice_direction：指令控制发音，普通话 ASR 对方言/风格化
                #   发音识别率骤降，用宽松 INSTRUCT 阈值（与 CosyVoice instruct、
                #   FireRedTTS3 voice_design 同一先例）
                # - 指令含方言/外语关键词（粤语、四川话、英语…）：模型按指令换语言/口音
                #   读普通话文本，普通话 ASR 必然全错，跳过校验避免整批误杀
                _verify_thresh = None
                _verify_enabled = None
                if task.mode in ("voice_design", "voice_direction") and instruction:
                    from backend.config import AUDIO_VERIFY_INSTRUCT_THRESHOLD
                    _verify_thresh = AUDIO_VERIFY_INSTRUCT_THRESHOLD
                    # 方言判定：指令里出现「X话/X语」类芯片词或英文要求时跳过
                    _dialect_hint = any(
                        kw in instruction for kw in (
                            '粤语', '四川话', '东北话', '河南话', '陕西话', '台湾话',
                            '上海话', '闽南语', '湖南话', '湖北话', '客家话', '英语',
                            '法语', '日语', '韩语', '西班牙语', '方言', 'dialect',
                            'English', 'accent',
                        )
                    )
                    if _dialect_hint:
                        _verify_enabled = False
                        system_logger.info(
                            f"【校验】Breeze 指令含方言/外语关键词，跳过 ASR 校验 | 指令='{instruction[:50]}'"
                        )
                verify_and_cleanup(dest_path, task.text, model_tag="Breeze",
                                    threshold=_verify_thresh, enabled=_verify_enabled)

                return {
                    'audio_file': dest_path,
                    'audio_url': f"/audio/{filename}",
                    'duration': result.get('duration'),
                    'sample_rate': result.get('sample_rate', 24000),
                    'mode': task.mode,
                    'cfg_scale': cfg_scale,
                }

    except Exception as e:
        system_logger.error(f"【任务处理器】Breeze任务失败: {e}")
        raise


async def handle_mingtts_task(task: TaskRecord) -> Dict[str, Any]:
    """处理 Ming-3.0-tts 任务 —— 通过独立 HTTP 服务（8323）。

    蚂蚁 inclusionAI Ming-3.0-tts-0.5B（MIT）七模式：
      tts          零样本克隆（speaker_id 解析参考音频+精确文字稿，use_spk_emb）
      voice_design 音色设计（style 自然语言描述凭空创造音色）
      freeform     自然语言指令控制（instruction）
      emotion      情感控制（高兴/悲伤/愤怒/恐惧/厌恶/惊讶/中性）
      dialect      方言（川渝方言 chuanyu / 粤语 cantonese）
      ip           内置付费级音色（灵小柔/US_Emma 等）
      basic        基础属性控制（speed/pitch/volume）
    文本可内联 14 种副语言标签：[Laughter][Cough][Sigh][Breathing][Uhm] 等。
    """
    try:
        import aiohttp

        from backend.config import MINGTTS_HOST, MINGTTS_PORT
        await _check_subservice_health(
            MINGTTS_HOST, MINGTTS_PORT,
            "Ming-3.0-tts", "./start_server.sh start-mingtts"
        )

        params = task.params or {}
        batch_count = params.get('batch_count', 1)

        if batch_count > 1:
            task.batch_total = batch_count
            task.batch_completed = 0
            task_queue._save_task(task)

            from backend.routers.batch import _batch_generate_mingtts

            def _progress_callback(completed: int, total: int):
                task_queue.update_batch_progress(task.task_id, completed, total)

            result = await _batch_generate_mingtts(
                text=task.text,
                mode=task.mode,
                count=batch_count,
                speaker_id=params.get('speaker_id'),
                style=params.get('voice_design_prompt') or params.get('style'),
                instruction=params.get('control_prompt') or params.get('instruction'),
                emotion=params.get('emotion'),
                dialect=params.get('dialect'),
                ip=params.get('ip'),
                speed=params.get('speed_attribute'),
                pitch=params.get('pitch'),
                volume=params.get('volume'),
                seed=_as_int(params.get('seed'), None),
                progress_callback=_progress_callback,
            )
            audio_files = result.get('audio_files', [])
            audio_urls = result.get('audio_urls', [])
            if not audio_files:
                raise Exception(
                    f"批量 {batch_count} 条全部失败：" + ("; ".join(result.get("errors") or []) or "原因未知，详见服务日志"))
            return _pack_batch_results(audio_files, audio_urls, "mingtts")

        # ---- 克隆参考音频解析（tts） ----
        ref_path = None
        ref_text = None
        speaker_name = None
        if task.mode == "tts":
            speaker_id = params.get('speaker_id')
            if not speaker_id:
                raise ValueError("tts 克隆模式需要 speaker_id")
            speaker_info = get_speaker_by_id(speaker_id)
            if not speaker_info:
                raise ValueError(f"说话人不存在: {speaker_id}")
            ref_path = speaker_info.get("audio_path")
            ref_text = speaker_info.get("reference_text", "")
            speaker_name = speaker_info.get("name")
            if not ref_path or not os.path.exists(ref_path):
                raise ValueError(f"参考音频不存在: {ref_path}")
            if not ref_text:
                raise ValueError(f"说话人 {speaker_name} 缺少参考文字稿（精确 transcript）")

        # ---- 指令/参数来源映射 ----
        style = params.get('voice_design_prompt') or params.get('style')
        instruction = params.get('control_prompt') or params.get('instruction')
        if task.mode == "voice_design" and not (style and style.strip()):
            raise ValueError("voice_design 模式需要音色描述")
        if task.mode == "freeform" and not (instruction and instruction.strip()):
            raise ValueError("freeform 模式需要 instruction 指令")

        form_data = aiohttp.FormData()
        form_data.add_field('text', task.text)
        form_data.add_field('mode', task.mode)
        if ref_path:
            form_data.add_field('ref_audio_path', ref_path)
            form_data.add_field('ref_text', ref_text)
        if task.mode == "voice_design" and style:
            form_data.add_field('style', style.strip())
        if task.mode == "freeform" and instruction:
            form_data.add_field('instruction', instruction.strip())
        if task.mode == "emotion":
            form_data.add_field('emotion', params.get('emotion', '中性'))
        if task.mode == "dialect":
            form_data.add_field('dialect', params.get('dialect', 'cantonese'))
        if task.mode == "ip":
            form_data.add_field('ip', params.get('ip', '灵小柔'))
        if task.mode == "basic":
            for key, form_key in (("speed_attribute", "speed"), ("pitch", "pitch"), ("volume", "volume")):
                v = params.get(key)
                if v:
                    form_data.add_field(form_key, str(v))
        seed = _as_int(params.get('seed'), None)
        if seed is not None:
            form_data.add_field('seed', str(seed))

        url = _catalog.url("mingtts", "/generate")
        # 首次含懒加载（~60s）+ 生成，放宽超时
        timeout = aiohttp.ClientTimeout(total=600)

        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, data=form_data) as response:
                if response.status != 200:
                    error_text = await response.text()
                    raise Exception(f"MingTTS服务错误: {error_text[:500]}")

                result = await response.json()
                if not result.get("success"):
                    raise Exception(result.get("detail") or "MingTTS生成失败")

                audio_path = result.get('audio_path')
                if not audio_path or not os.path.exists(audio_path):
                    raise Exception(f"MingTTS返回的音频文件不存在: {audio_path}")

                filename = _generate_meaningful_filename(
                    "mingtts", task.mode, task.text,
                    speaker_name=speaker_name,
                    instruct_prompt=style or instruction or params.get('ip') or params.get('emotion'),
                )
                dest_path = os.path.join(OUTPUTS_DIR, filename)
                import shutil
                shutil.copy2(audio_path, dest_path)
                try:
                    os.remove(audio_path)
                except Exception:
                    pass

                # 内容校验：
                # - tts：普通话基准阈值（无指令控制）
                # - voice_design/freeform：指令控制发音，普通话 ASR 对风格化发音
                #   识别率骤降，用宽松 INSTRUCT 阈值（与 Breeze/CosyVoice 先例一致）
                # - dialect：粤语/川渝方言输出，普通话 ASR 必然全错，直接跳过
                # - ip/basic/emotion：普通文本+控制属性，基准阈值
                _verify_thresh = None
                _verify_enabled = None
                if task.mode == "dialect":
                    _verify_enabled = False
                    system_logger.info("【校验】MingTTS 方言模式，跳过 ASR 校验")
                elif task.mode in ("voice_design", "freeform"):
                    _instr = style or instruction or ""
                    from backend.config import AUDIO_VERIFY_INSTRUCT_THRESHOLD
                    _verify_thresh = AUDIO_VERIFY_INSTRUCT_THRESHOLD
                    # 方言/外语关键词判定：模型按指令换语言/口音，普通话 ASR 必然全错
                    if any(kw in _instr for kw in (
                            '粤语', '四川话', '东北话', '河南话', '陕西话', '台湾话',
                            '上海话', '闽南语', '湖南话', '湖北话', '客家话', '英语',
                            '法语', '日语', '韩语', '西班牙语', '方言', 'dialect',
                            'English', 'accent',
                    )):
                        _verify_enabled = False
                        system_logger.info(
                            f"【校验】MingTTS 指令含方言/外语关键词，跳过 ASR 校验 | 指令='{_instr[:50]}'"
                        )
                verify_and_cleanup(dest_path, task.text, model_tag="MingTTS",
                                    threshold=_verify_thresh, enabled=_verify_enabled)

                return {
                    'audio_file': dest_path,
                    'audio_url': f"/audio/{filename}",
                    'duration': result.get('duration'),
                    'sample_rate': result.get('sample_rate', 44100),
                    'mode': task.mode,
                }

    except Exception as e:
        system_logger.error(f"【任务处理器】MingTTS任务失败: {e}")
        raise


async def handle_dasheng_task(task: TaskRecord) -> Dict[str, Any]:
    """处理 Dasheng-AudioGen 音频生成任务 —— 通过独立 HTTP 服务（8020）。

    小米 Dasheng-AudioGen：文本 → 语音/音乐/音效/环境声统一生成。
    与 YuE2 互补（YuE2 只能生成整首"歌"；本模型生成提示音/音效/
    背景乐等任意类型音频）。输入是结构化 prompt：
      - prompt：必须以 <|caption|> 开头；描述性标签（caption/speech/
        sfx/music/env）用英文，<|asr|> 用目标语言
      - num_steps：去噪步数（默认 25）
      - guidance_scale：引导强度（默认 5.0）
    输出为场景音频，无逐句对照文本，不做内容校验（verify_and_cleanup）。
    """
    try:
        import aiohttp

        from backend.config import DASHENG_HOST, DASHENG_PORT
        await _check_subservice_health(
            DASHENG_HOST, DASHENG_PORT,
            "Dasheng", "./start_server.sh start-dasheng"
        )

        params = task.params or {}

        # ---- prompt（必须）：任务 text 字段承载，兼容 params.prompt ----
        prompt = task.text or params.get('prompt')
        if not prompt or not prompt.strip():
            raise ValueError("prompt 不能为空")
        if not prompt.strip().startswith("<|caption|>"):
            raise ValueError("prompt 必须以 <|caption|> 开头（结构化标签格式）")

        # ---- 推理参数 ----
        num_steps = _as_int(params.get('num_steps'), 25)
        if not 1 <= num_steps <= 100:
            raise ValueError(f"无效的 num_steps: {num_steps}（1-100）")
        guidance_scale = params.get('guidance_scale')
        if guidance_scale not in (None, ""):
            guidance_scale = float(guidance_scale)
            if not 0 <= guidance_scale <= 20:
                raise ValueError(f"无效的 guidance_scale: {guidance_scale}（0-20）")
        else:
            guidance_scale = 5.0

        form_data = aiohttp.FormData()
        form_data.add_field('prompt', prompt.strip())
        form_data.add_field('num_steps', str(num_steps))
        form_data.add_field('guidance_scale', str(guidance_scale))
        if params.get('seed') not in (None, ""):
            form_data.add_field('seed', str(_as_int(params.get('seed'), 0)))

        url = _catalog.url("dasheng", "/generate")
        # 首次含懒加载（~60s）+ 生成 10-30s，放宽超时
        timeout = aiohttp.ClientTimeout(total=600)

        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, data=form_data) as response:
                if response.status != 200:
                    error_text = await response.text()
                    raise Exception(f"Dasheng服务错误: {error_text}")

                result = await response.json()
                if not result.get("success"):
                    raise Exception(result.get("detail") or result.get("message") or "Dasheng生成失败")

                audio_path = result.get('audio_path')
                if not audio_path or not os.path.exists(audio_path):
                    raise Exception(f"Dasheng返回的音频文件不存在: {audio_path}")

                # 文件名：音效描述（caption）放入 text 摘要位
                caption = prompt.strip().split("<|caption|>")[-1].split("<|")[0].strip()
                filename = _generate_meaningful_filename(
                    "dasheng", task.mode, caption[:40] or "audio",
                )  # noqa: E501
                dest_path = os.path.join(OUTPUTS_DIR, filename)
                import shutil
                shutil.copy2(audio_path, dest_path)
                try:
                    os.remove(audio_path)
                except Exception:
                    pass

                # 场景音频无逐句对照文本，不做内容校验
                return {
                    'audio_file': dest_path,
                    'audio_url': f"/audio/{filename}",
                    'duration': result.get('duration'),
                    'sample_rate': result.get('sample_rate', 16000),
                }

    except Exception as e:
        system_logger.error(f"【任务处理器】Dasheng任务失败: {e}")
        raise


async def handle_fcosyvoice_task(task: TaskRecord) -> Dict[str, Any]:
    """处理 Faster CosyVoice 任务 —— 通过懒加载监管服务（8319）。

    yuekai/faster-cosyvoice：vLLM 投机解码加速的 CosyVoice3 零样本克隆。
    与原生 CosyVoice（8301）的区别：标准 CosyVoice2 vs vLLM 加速的 CosyVoice3，
    RTF 高一个量级（RTFx 8-17），支持高并发流式；但只有零样本克隆一种模式
    （必须提供参考音频+精确文字稿），没有 instruct / cross_lingual。

    链路：8319 supervisor 的 /generate（透明转发 fcv 本体 /v1/audio/speech，
    未加载时先冷启动 ~150s）。返回原始 WAV 字节而非 audio_path —— handler
    需自行落盘。声音注册表是服务内存缓存、重启即失，故每次请求内联传
    ref_audio 本地路径。
    """
    try:
        import aiohttp

        from backend.config import (FCOSYVOICE_HOST, FCOSYVOICE_PORT,
                                    FCOSYVOICE_SUPERVISOR_PORT)
        # 健检查 supervisor（常驻）；fcv 本体由它懒加载
        await _check_subservice_health(
            FCOSYVOICE_HOST, FCOSYVOICE_SUPERVISOR_PORT,
            "Faster CosyVoice", "./start_server.sh start-fcosyvoice"
        )

        params = task.params or {}
        batch_count = params.get('batch_count', 1)

        if batch_count > 1:
            task.batch_total = batch_count
            task.batch_completed = 0
            task_queue._save_task(task)

            from backend.routers.batch import _batch_generate_fcosyvoice

            def _progress_callback(completed: int, total: int):
                task_queue.update_batch_progress(task.task_id, completed, total)

            result = await _batch_generate_fcosyvoice(
                text=task.text,
                count=batch_count,
                speaker_id=params.get('speaker_id'),
                seed=_as_int(params.get('seed'), None),
                progress_callback=_progress_callback,
            )
            audio_files = result.get('audio_files', [])
            audio_urls = result.get('audio_urls', [])
            if not audio_files:
                raise Exception(
                    f"批量 {batch_count} 条全部失败：" + ("; ".join(result.get("errors") or []) or "原因未知，详见服务日志"))
            return _pack_batch_results(audio_files, audio_urls, "fcosyvoice")

        # ---- 克隆参考音频解析（唯一模式 voice_clone） ----
        speaker_id = params.get('speaker_id')
        if not speaker_id:
            raise ValueError("Faster CosyVoice 零样本克隆需要 speaker_id")
        speaker_info = get_speaker_by_id(speaker_id)
        if not speaker_info:
            raise ValueError(f"说话人不存在: {speaker_id}")
        ref_path = speaker_info.get("audio_path")
        ref_text = speaker_info.get("reference_text", "")
        speaker_name = speaker_info.get("name")
        if not ref_path or not os.path.exists(ref_path):
            raise ValueError(f"参考音频不存在: {ref_path}")
        if not ref_text:
            raise ValueError(f"说话人 {speaker_name} 缺少参考文字稿（精确 transcript）")

        # ---- 采样参数透传 ----
        seed = _as_int(params.get('seed'), None)

        payload = {
            "input": task.text,
            "ref_audio": ref_path,          # 服务接受本地路径（内网可信部署）
            "ref_text": ref_text,
            "response_format": "wav",
            "stream": False,
        }
        if seed is not None:
            payload["seed"] = seed

        url = f"http://{_catalog.host('fcosyvoice')}:{_catalog.field('fcosyvoice', 'supervisor_port')}/generate"
        # 超时覆盖懒加载冷启动（~150s 选卡+加载）+ 生成（RTFx 8+）
        timeout = aiohttp.ClientTimeout(total=600)

        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, json=payload) as response:
                if response.status != 200:
                    error_text = await response.text()
                    raise Exception(f"Faster CosyVoice服务错误: {error_text[:500]}")
                wav_bytes = await response.read()

        if not wav_bytes or len(wav_bytes) < 44:
            raise Exception("Faster CosyVoice返回的 WAV 为空")

        filename = _generate_meaningful_filename(
            "fcosyvoice", "voice_clone", task.text,
            speaker_name=speaker_name,
        )
        dest_path = os.path.join(OUTPUTS_DIR, filename)
        with open(dest_path, 'wb') as f:
            f.write(wav_bytes)

        # 内容校验：普通话基准阈值（零样本克隆无指令控制，不放宽）
        verify_and_cleanup(dest_path, task.text, model_tag="Fcosyvoice")

        return {
            'audio_file': dest_path,
            'audio_url': f"/audio/{filename}",
            'sample_rate': 24000,
            'mode': 'voice_clone',
        }

    except Exception as e:
        system_logger.error(f"【任务处理器】Faster CosyVoice任务失败: {e}")
        raise


async def handle_drama3_task(task: TaskRecord) -> Dict[str, Any]:
    """处理 Drama 3 任务 —— 通过懒加载监管服务（8320）。

    Fish Audio Drama 3：35B MoE TTS（3B active，int4 量化 20.8GB engine），
    经 SGLang-Omni 服务化（sgl-omni serve，两卡分置：engine 独占一张 +
    preprocessing/vocoder 共置一张）。80+ 语言，零样本克隆。
    语义编辑（previous_takes）服务端当前只支持 speaker 0，暂不开放页面。

    链路：8320 supervisor 的 /generate（透明转发 sgl-omni 本体
    /v1/audio/speech，未加载时先冷启动 ~3-8 分钟选两张卡）。
    返回原始 WAV 字节而非 audio_path —— handler 自行落盘。
    """
    try:
        import aiohttp

        from backend.config import DRAMA3_HOST, DRAMA3_SUPERVISOR_PORT
        # 健检查 supervisor（常驻）；sgl-omni 本体由它懒加载
        await _check_subservice_health(
            DRAMA3_HOST, DRAMA3_SUPERVISOR_PORT,
            "Drama 3", "./start_server.sh start-drama3"
        )

        params = task.params or {}
        batch_count = params.get('batch_count', 1)

        if batch_count > 1:
            task.batch_total = batch_count
            task.batch_completed = 0
            task_queue._save_task(task)

            from backend.routers.batch import _batch_generate_drama3

            def _progress_callback(completed: int, total: int):
                task_queue.update_batch_progress(task.task_id, completed, total)

            result = await _batch_generate_drama3(
                text=task.text,
                mode=task.mode,
                count=batch_count,
                speaker_id=params.get('speaker_id'),
                seed=_as_int(params.get('seed'), None),
                temperature=_as_float(params.get('temperature'), None),
                top_p=_as_float(params.get('top_p'), None),
                progress_callback=_progress_callback,
            )
            audio_files = result.get('audio_files', [])
            audio_urls = result.get('audio_urls', [])
            if not audio_files:
                raise Exception(
                    f"批量 {batch_count} 条全部失败：" + ("; ".join(result.get("errors") or []) or "原因未知，详见服务日志"))
            return _pack_batch_results(audio_files, audio_urls, "drama3")

        # ---- 采样参数透传 ----
        seed = _as_int(params.get('seed'), None)
        temperature = _as_float(params.get('temperature'), None)
        top_p = _as_float(params.get('top_p'), None)

        payload = {
            "input": task.text,
            "response_format": "wav",
            "stream": False,
        }
        if seed is not None:
            payload["seed"] = seed
        if temperature is not None:
            payload["temperature"] = temperature
        if top_p is not None:
            payload["top_p"] = top_p

        # ---- 模式分流：voice_clone 需参考音频+精确文字稿；tts_plain 直发 ----
        speaker_name = None
        if task.mode == "voice_clone":
            speaker_id = params.get('speaker_id')
            if not speaker_id:
                raise ValueError("Drama 3 克隆模式需要 speaker_id")
            speaker_info = get_speaker_by_id(speaker_id)
            if not speaker_info:
                raise ValueError(f"说话人不存在: {speaker_id}")
            ref_path = speaker_info.get("audio_path")
            ref_text = speaker_info.get("reference_text", "")
            speaker_name = speaker_info.get("name")
            if not ref_path or not os.path.exists(ref_path):
                raise ValueError(f"参考音频不存在: {ref_path}")
            if not ref_text:
                raise ValueError(f"说话人 {speaker_name} 缺少参考文字稿（精确 transcript）")
            payload["references"] = [{"audio_path": ref_path, "text": ref_text}]
        elif task.mode != "tts_plain":
            raise ValueError(f"Drama 3 不支持的模式: {task.mode}")

        url = f"http://{_catalog.host('drama3')}:{_catalog.field('drama3', 'sidecar_port')}/generate"
        # 超时覆盖懒加载冷启动（~3-8 分钟）+ 生成
        timeout = aiohttp.ClientTimeout(total=1200)

        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, json=payload) as response:
                if response.status != 200:
                    error_text = await response.text()
                    raise Exception(f"Drama 3服务错误: {error_text[:500]}")
                wav_bytes = await response.read()

        if not wav_bytes or len(wav_bytes) < 44:
            raise Exception("Drama 3返回的 WAV 为空")

        filename = _generate_meaningful_filename(
            "drama3", task.mode, task.text,
            speaker_name=speaker_name,
        )
        dest_path = os.path.join(OUTPUTS_DIR, filename)
        with open(dest_path, 'wb') as f:
            f.write(wav_bytes)

        # 内容校验：普通话基准阈值（克隆/纯文本均无指令控制，不放宽）
        verify_and_cleanup(dest_path, task.text, model_tag="Drama3")

        return {
            'audio_file': dest_path,
            'audio_url': f"/audio/{filename}",
            'mode': task.mode,
        }

    except Exception as e:
        system_logger.error(f"【任务处理器】Drama 3任务失败: {e}")
        raise


async def handle_higgs_task(task: TaskRecord) -> Dict[str, Any]:
    """处理 Higgs TTS 3 任务 —— 通过懒加载监管服务（8324）。

    Boson AI Higgs TTS 3：4B Qwen3 backbone 自回归 TTS，102 语言
    （中文在第一档 WER/CER<5），24kHz 输出，零样本克隆（ref_text 可选，
    提供转写提升克隆保真度）。行内控制 token 直接拼在文本里：
      <|emotion:elation|> 情绪 21 种（emotion:<name>）
      <|style:singing|> 风格 3 种（singing/shouting/whispering）
      <|sfx:cough> 音效 9 种（cough/laughter/crying/...，需紧跟拟声词）
      <|prosody:speed_very_slow|> 韵律（speed/pitch/pause/expressive 档位）
    故前端三模式（tts_plain/voice_clone/control）在 API 层面同构，
    control 的 token 已由前端拼进 text，此处统一按 tts_plain 转发。

    链路：8324 supervisor 的 /generate（透明转发 sgl-omni 本体
    /v1/audio/speech，未加载时先冷启动 ~2-13 分钟选一张卡）。
    克隆用 ref_audio（本地路径，supervisor 已设 --allowed-local-media-path）
    + ref_text（可选，与 drama3 的 references 列表 API 不同）。
    返回原始 WAV 字节而非 audio_path —— handler 自行落盘。
    """
    try:
        import aiohttp

        from backend.config import HIGGS_HOST, HIGGS_SUPERVISOR_PORT
        # 健检查 supervisor（常驻）；sgl-omni 本体由它懒加载
        await _check_subservice_health(
            HIGGS_HOST, HIGGS_SUPERVISOR_PORT,
            "Higgs TTS 3", "./start_server.sh start-higgs"
        )

        params = task.params or {}
        batch_count = params.get('batch_count', 1)

        if batch_count > 1:
            task.batch_total = batch_count
            task.batch_completed = 0
            task_queue._save_task(task)

            from backend.routers.batch import _batch_generate_higgs

            def _progress_callback(completed: int, total: int):
                task_queue.update_batch_progress(task.task_id, completed, total)

            result = await _batch_generate_higgs(
                text=task.text,
                mode=task.mode,
                count=batch_count,
                speaker_id=params.get('speaker_id'),
                seed=_as_int(params.get('seed'), None),
                temperature=_as_float(params.get('temperature'), None),
                top_p=_as_float(params.get('top_p'), None),
                progress_callback=_progress_callback,
            )
            audio_files = result.get('audio_files', [])
            audio_urls = result.get('audio_urls', [])
            if not audio_files:
                raise Exception(
                    f"批量 {batch_count} 条全部失败：" + ("; ".join(result.get("errors") or []) or "原因未知，详见服务日志"))
            return _pack_batch_results(audio_files, audio_urls, "higgs")

        # ---- 采样参数透传 ----
        seed = _as_int(params.get('seed'), None)
        temperature = _as_float(params.get('temperature'), None)
        top_p = _as_float(params.get('top_p'), None)

        payload = {
            "input": task.text,
            "response_format": "wav",
            "stream": False,
        }
        if seed is not None:
            payload["seed"] = seed
        if temperature is not None:
            payload["temperature"] = temperature
        if top_p is not None:
            payload["top_p"] = top_p

        # ---- 模式分流：voice_clone 传 ref_audio/ref_text；其余模式直发 ----
        speaker_name = None
        if task.mode == "voice_clone":
            speaker_id = params.get('speaker_id')
            if not speaker_id:
                raise ValueError("Higgs TTS 3 克隆模式需要 speaker_id")
            speaker_info = get_speaker_by_id(speaker_id)
            if not speaker_info:
                raise ValueError(f"说话人不存在: {speaker_id}")
            ref_path = speaker_info.get("audio_path")
            ref_text = speaker_info.get("reference_text", "")
            speaker_name = speaker_info.get("name")
            if not ref_path or not os.path.exists(ref_path):
                raise ValueError(f"参考音频不存在: {ref_path}")
            payload["ref_audio"] = ref_path
            # ref_text 可选（提供则提升克隆保真度），缺失不阻断
            if ref_text:
                payload["ref_text"] = ref_text
        elif task.mode not in ("tts_plain", "control"):
            raise ValueError(f"Higgs TTS 3 不支持的模式: {task.mode}")

        url = f"http://{_catalog.host('higgs')}:{_catalog.field('higgs', 'sidecar_port')}/generate"
        # 超时覆盖懒加载冷启动（首次 ~13 分钟）+ 生成
        timeout = aiohttp.ClientTimeout(total=1500)

        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, json=payload) as response:
                if response.status != 200:
                    error_text = await response.text()
                    raise Exception(f"Higgs TTS 3服务错误: {error_text[:500]}")
                wav_bytes = await response.read()

        if not wav_bytes or len(wav_bytes) < 44:
            raise Exception("Higgs TTS 3返回的 WAV 为空")

        filename = _generate_meaningful_filename(
            "higgs", task.mode, task.text,
            speaker_name=speaker_name,
        )
        dest_path = os.path.join(OUTPUTS_DIR, filename)
        with open(dest_path, 'wb') as f:
            f.write(wav_bytes)

        # 内容校验：普通话基准阈值；control 模式文本含控制 token，
        # ASR 校验按原文比对会失败，需剥离 token 后再校验
        verify_text = task.text
        if task.mode == "control" and "<|" in task.text:
            import re as _re
            verify_text = _re.sub(r"<\|[^|>]*\|>", "", task.text).strip()
            verify_text = verify_text or task.text
        verify_and_cleanup(dest_path, verify_text, model_tag="HiggsTTS3")

        return {
            'audio_file': dest_path,
            'audio_url': f"/audio/{filename}",
            'mode': task.mode,
        }

    except Exception as e:
        system_logger.error(f"【任务处理器】Higgs TTS 3任务失败: {e}")
        raise


async def handle_acemusic_task(task: TaskRecord) -> Dict[str, Any]:
    """处理 ACE-Music 歌曲生成任务 —— 通过懒加载监管服务（8326）。

    ACE-Music V1 Flash（TimeDomain，2026-12）：caption（结构化风格描述）+
    歌词 → 48kHz 24bit 立体声完整歌曲。WildSongBench 开源榜第一（6.582，
    高于 YuE2 的 6.494），vLLM looped LM + DiT + 音频解码器。

    字段映射（与 YuE handler 同构）：
      - caption：params.caption（结构化分行描述，质量关键——见
        verstts-acemusic-prompt-style 记忆；一句话 caption 会漂移成电音）
      - lyrics：task.text 承载，兼容 params.lyrics
      - duration：params.duration（秒，默认 60，≤600）
      - seed：params.seed；abc：mode 或 params.abc（默认开）
    输出是整首歌曲，无逐句对照文本，不做内容校验（verify_and_cleanup）。

    链路：8326 supervisor 的 /generate（长任务接口，内部完成
    提交 session → 轮询 events → 下载 flac 落盘；首次请求触发懒加载
    冷启动选卡）。超时按 duration 动态放宽（duration*4+900s）。
    """
    # 评审复检第 5 项：Python 版（8326 supervisor）已于 2026-12-21 下架
    # （commit 136a352 删 venv/权重；catalog kind: retired；start-acemusic
    # 已从分发表移除）。本 handler 保留供 A/B 对比回滚，但运行环境不存在——
    # 直接快速失败并给出迁移提示，不再空等 30s 自动拉起后报无法连接。
    from backend.core.cluster import catalog as _cat
    if (_cat.field("acemusic", "kind") == "retired"):
        raise ConnectionError(
            "ACE-Music Python 版已下架（catalog: retired）。"
            "请使用现役的 ACE-Music_CPP（audiocpp 8390，引擎 key "
            "audiocpp_acemusic）——同模型 CPP 移植版，前端入口在音乐分类。"
        )

    try:
        import aiohttp

        from backend.config import ACEMUSIC_HOST, ACEMUSIC_SUPERVISOR_PORT
        await _check_subservice_health(
            ACEMUSIC_HOST, ACEMUSIC_SUPERVISOR_PORT,
            "ACE-Music", "./start_server.sh start-acemusic"
        )

        params = task.params or {}

        # ---- 歌词（必须）：任务 text 字段承载，兼容 params.lyrics ----
        lyrics = task.text or params.get('lyrics')
        if not lyrics or not lyrics.strip():
            raise ValueError("歌词不能为空")

        # ---- 风格描述（必须） ----
        caption = params.get('caption')
        if not caption or not caption.strip():
            raise ValueError("需要有效的风格描述 caption")

        # ---- 推理参数 ----
        # 评审复检二轮第 4 项：_as_float 对数值 0 原样返回（0.0），随后区间
        # 检查会抛 ValueError——与上轮注释"0 回退 60"不符（评审实测复现）。
        # 显式定义语义：None/空串/非数字串/0 都视为"未指定"回退默认 60s，
        # 保留原实现 `params.get('duration') or 60` 的 0→60 兼容行为
        #（服务端不接受 0 秒歌曲，显式报错会打断批量任务）。
        duration = _as_float(params.get('duration'), 60.0)
        if duration == 0:
            duration = 60.0
        if not (0.08 <= duration <= 600):
            raise ValueError("duration 须在 0.08–600 秒")
        # abc 由 /tasks/submit 放进 TaskRecord.mode（前端表单的 mode 字段），
        # 兼容 params.abc 两种来源（与 YuE 的 cot 处理同构）
        abc_raw = task.mode or params.get('abc')
        abc = str(abc_raw).lower() not in ("false", "0", "off", "no") if abc_raw is not None else True

        payload = {
            "caption": caption.strip(),
            "lyrics": lyrics.strip(),
            "duration": duration,
            "abc": abc,
        }
        seed = _as_int(params.get('seed'), None)
        if seed is not None:
            payload["seed"] = seed

        url = f"http://{_catalog.host('acemusic')}:{_catalog.field('acemusic', 'sidecar_port')}/generate"
        # 超时覆盖懒加载冷启动（~2-5 分钟）+ 生成（duration*4+900s 兜底）
# 评审 2567603：与 task_queue._TASK_TIMEOUT_PER_UNIT['acemusic']=3240 对齐，
# 内层最长 600*4+900=3300 < 外层 120+3240=3360，不再被外层误杀
        timeout = aiohttp.ClientTimeout(total=duration * 4 + 900)

        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, json=payload) as response:
                if response.status != 200:
                    error_text = await response.text()
                    raise Exception(f"ACE-Music服务错误: {error_text[:500]}")
                result = await response.json()
                if not result.get("success"):
                    raise Exception(result.get("message") or "ACE-Music生成失败")

                audio_path = result.get('audio_path')
                if not audio_path or not os.path.exists(audio_path):
                    raise Exception(f"ACE-Music返回的音频文件不存在: {audio_path}")

                filename = _generate_meaningful_filename(
                    "acemusic", "song" if abc else "noabc", caption[:60],
                )
                dest_path = os.path.join(OUTPUTS_DIR, filename)
                import shutil
                shutil.copy2(audio_path, dest_path)
                try:
                    os.remove(audio_path)
                except Exception:
                    pass

                # 歌曲输出无逐句对照文本，不做内容校验
                return {
                    'audio_file': dest_path,
                    'audio_url': f"/audio/{filename}",
                    'duration': result.get('duration'),
                    'session_id': result.get('session_id'),
                }

    except Exception as e:
        system_logger.error(f"【任务处理器】ACE-Music任务失败: {e}")
        raise




# ==================== audio.cpp 统一处理器（ggml 单服务承载 19 个中文方案） ====================
# 设计文档：/mnt/test/scripts/VersTTS/audiocpp-test/frontend_design_19zh.md
# 冒烟实测（2026-11-11，19/19 通过）：smoke_results_zh.json

# 引擎 key → audio.cpp 模型注册表（server_full.json 中的 id）
AUDIOCPP_MODEL_MAP = {
    "audiocpp_audio8":     "audiocpp_audio8",
    "audiocpp_confucius4": "audiocpp_confucius4",
    "audiocpp_firered":    "audiocpp_firered_audio",
    "audiocpp_drama3":     "audiocpp_drama3",
    "audiocpp_glm":        "audiocpp_glm_tts",
    "audiocpp_higgs":      "audiocpp_higgs",
    "audiocpp_indextts2":  "audiocpp_indextts2",
    "audiocpp_indextts25": "audiocpp_indextts25",
    "audiocpp_kitten2":    "audiocpp_kitten2",
    "audiocpp_magpie":     "audiocpp_magpie",
    "audiocpp_mosslocal":  "audiocpp_moss_local",
    "audiocpp_mossnano":   "audiocpp_moss_nano",
    "audiocpp_mossttsd":   "audiocpp_moss_ttsd",
    "audiocpp_mossvgen":   "audiocpp_moss_voicegen",
    "audiocpp_omnivoice":  "audiocpp_omnivoice",
    "audiocpp_outetts":    "audiocpp_outetts",
    "audiocpp_vibevoice":  "audiocpp_vibevoice",
    "audiocpp_voxcpm1":    "audiocpp_voxcpm1",
    "audiocpp_xtts2":      "audiocpp_xtts2",
    # ---- CPP 版（与 Python 微服务同源的方案） ----
    "audiocpp_breeze":     "breeze",
    "audiocpp_dots":       "dotstts",
    "audiocpp_firered3":   "fireredtts3",
    "audiocpp_cosyvoice3": "cosyvoice3",
    "audiocpp_ming3":      "ming3",
    "audiocpp_qwen3":      "qwen3tts_vdes",
    "audiocpp_voxcpm2":    "voxcpm2",
    "audiocpp_fish":       "fish",
    "audiocpp_auk":        "auk",
    "audiocpp_pilot":      "pilot",
    # ---- v0.9.7 新增原生方案 ----
    "audiocpp_voxmel":     "audiocpp_voxmel",
    "audiocpp_m5":         "audiocpp_m5",
    "audiocpp_tinyvoca":   "audiocpp_tinyvoca",
    "audiocpp_kitten2mini": "audiocpp_kitten2mini",
    # ---- small_tts 4.6M 轻量多语言 TTS（audio.cpp 社区模型移植，本地实验） ----
    "audiocpp_smalltts":   "small_tts",
}

# engine_key → audio.cpp 模型 family（对应 model_specs/<family>.json 的 request 选项白名单）
AUDIOCPP_FAMILY_MAP = {
    "audiocpp_audio8":    "audio8_tts",
    "audiocpp_confucius4": "confucius4_tts",
    "audiocpp_firered":   "firered_audio",
    "audiocpp_drama3":    "fish_drama3",
    "audiocpp_glm":       "glm_tts",
    "audiocpp_higgs":     "higgs_audio_tts",
    "audiocpp_indextts2": "index_tts2",
    "audiocpp_indextts25": "index_tts2",
    "audiocpp_kitten2":   "kitten_tts2",
    "audiocpp_magpie":    "magpie_tts",
    "audiocpp_mosslocal": "moss_tts_local",
    "audiocpp_mossnano":  "moss_tts_nano",
    "audiocpp_mossttsd":  "moss_ttsd",
    "audiocpp_mossvgen":  "moss_voicegen",
    "audiocpp_omnivoice": "omnivoice",
    "audiocpp_outetts":   "outetts",
    "audiocpp_vibevoice": "vibevoice",
    "audiocpp_voxcpm1":   "voxcpm1",
    "audiocpp_xtts2":     "xtts_v2",
    # ---- CPP 版 family ----
    "audiocpp_breeze":     "breeze_tts",
    "audiocpp_dots":       "dots_tts",
    "audiocpp_firered3":   "fireredtts3",
    "audiocpp_cosyvoice3": "cosyvoice3",
    "audiocpp_ming3":      "ming3_tts",
    "audiocpp_qwen3":      "qwen3_tts",
    "audiocpp_voxcpm2":    "voxcpm2",
    "audiocpp_fish":       "fish_audio",
    "audiocpp_auk":        "auk",
    "audiocpp_pilot":      "pilot_tts",
    # ---- v0.9.7 新增原生方案 ----
    "audiocpp_voxmel":     "voxmel_tts",
    "audiocpp_m5":         "m5_tts",
    "audiocpp_tinyvoca":   "tiny_voca",
    "audiocpp_kitten2mini": "kitten_tts",
    # ---- small_tts ----
    "audiocpp_smalltts":   "small_tts",
}

# ---- audio.cpp 非语音任务（VC 人声转换 / MUSIC 音乐生成 / SFX 音效生成）----
# 这些走 /v1/tasks/run（JSON 进 JSON 出，audio base64），而非 /v1/audio/speech。
# 输入输出形态与 TTS 不同：
#   - vc：源音频路径（task.params.audio 或 audio_url 下载）+ 目标音色（voice_ref）
#   - music：text 作为 prompt，lyrics/tags 走 options
#   - sfx：text 作为音效描述 prompt
# 输出不做 ASR 内容校验（非语音内容）。
AUDIOCPP_TASK_MODEL_MAP = {
    # task=vc 人声转换
    "audiocpp_rvc":         ("rvc",         "vc"),
    "audiocpp_seedvc":      ("seed_vc",     "vc"),
    "audiocpp_meanvc2":     ("meanvc2",     "vc"),
    "audiocpp_tonecolorvc": ("tone_color_vc", "vc"),
    "audiocpp_vevo2":       ("vevo2",       "vc"),   # vevo2 兼多路由（vc/svc/edit 等），默认 vc
    # task=music 音乐生成
    "audiocpp_heartmula":   ("heartmula",   "music"),
    "audiocpp_midashenglm": ("midashenglm", "music"),
    "audiocpp_acestep":     ("ace_step",    "music"),
    "audiocpp_acemusic":    ("acemusic",    "music"),
    # task=sfx 音效生成
    "audiocpp_controlfoley": ("controlfoley", "sfx"),
    # ---- v0.9.7 新增：SoulX-Singer 歌声合成/歌声转换 ----
    "audiocpp_soulxsvs":    ("soulx_svs",    "music"),
    "audiocpp_soulxsvc":    ("soulx_svc",    "svc"),
}
# engine_key → family（spec 白名单）
AUDIOCPP_TASK_FAMILY_MAP = {
    "audiocpp_rvc":         "rvc",
    "audiocpp_seedvc":      "seed_vc",
    "audiocpp_meanvc2":     "meanvc2",
    "audiocpp_tonecolorvc": "tone_color_vc",
    "audiocpp_vevo2":       "vevo2",
    "audiocpp_heartmula":   "heartmula",
    "audiocpp_midashenglm": "midashenglm_gen",
    "audiocpp_acestep":     "ace_step",
    "audiocpp_acemusic":    "acemusic",
    "audiocpp_controlfoley": "controlfoley",
    "audiocpp_soulxsvs":    "soulx_singer",
    "audiocpp_soulxsvc":    "soulx_singer",
}
# 各 family 的任务专属选项（模型 spec 的 request options 名集合）
# 参考 audiocpp-test/model_specs/*.json + 各模型 session 的 find_option 调用
AUDIOCPP_TASK_TOP_FIELDS = {
    "rvc": {"semitone_shift", "speaker_id", "output_sample_rate", "rms_mix_rate",
            "unvoiced_protection", "split_query_sec", "split_center_sec"},
    "seed_vc": {"duration_scale", "num_inference_steps", "inference_guidance_scale",
                "intelligibility_guidance_scale", "similarity_guidance_scale",
                "voice_anonymization", "auto_f0_adjust", "semitone_shift", "seed"},
    "meanvc2": {"seed"},
    "tone_color_vc": {"seed", "temperature"},
    "vevo2": {"source_audio", "target_voice", "prosody_ref", "style_ref",
              "target_text", "style_ref_text", "duration_sec", "temperature",
              "top_k", "top_p", "repetition_penalty", "seed", "route"},
    "heartmula": {"lyrics", "tags", "duration_sec", "temperature", "top_k",
                  "guidance_scale", "num_inference_steps", "seed"},
    "midashenglm_gen": {"duration_sec", "guidance_scale", "seed"},
    "ace_step": {"lyrics", "language", "duration_sec", "seed", "negative_prompt",
                 "bpm", "keyscale", "timesignature", "track_name", "route"},
    "acemusic": {"caption", "lyrics", "duration", "steps", "sampler", "seed"},
    "controlfoley": {"duration_sec", "num_inference_steps", "guidance_scale",
                     "negative_prompt", "seed"},
    # soulx_singer：svc（歌声转换）+ svs（歌声合成，走 music/gen）
    # SVS 需 reference_metadata_file/target_metadata_file（音素对齐元数据），
    # 对非专业用户门槛过高，暂只开放 SVC；元数据字段仍列入白名单供 API 直调
    "soulx_singer": {"num_steps", "guidance_scale", "seed", "pitch_shift",
                     "auto_pitch_shift", "reference_metadata_file",
                     "target_metadata_file", "control"},
}

# build_request_from_json（app/cli/request.cpp:392-536）会折叠进
# request.options 的顶层键 —— 这些键放 payload 顶层即生效；
# 不在此列的 family 专属键必须放 payload.options，否则被静默丢弃
AUDIOCPP_TASK_FOLDED_TOP_FIELDS = frozenset({
    "language", "task_route", "route", "source_audio", "target_voice",
    "prosody_ref", "style_ref", "target_text", "style_ref_text",
    "lyrics", "track_name", "speaker", "duration_sec", "duration_seconds",
    "repainting_start", "repainting_end", "repaint_mode", "repaint_strength",
    "seed", "max_tokens", "max_steps", "temperature", "top_k", "top_p",
    "repetition_penalty", "do_sample", "num_beams", "guidance_scale",
    "num_inference_steps", "text_chunk_size", "text_chunk_mode",
    "audio_chunk_seconds", "audio_chunk_mode", "return_timestamps",
    "use_prosody_code", "predict_target_prosody", "use_pitch_shift",
    "source_shift_steps", "prosody_shift_steps", "style_shift_steps",
    "target_duration_seconds", "reference_duration_seconds",
    "reference_text", "instruct",
    # voice/style 条件字段（顶层折叠为 VoiceCondition/StyleCondition）
    "voice_id", "style_language", "emotion", "speaking_rate",
    "pitch_shift", "energy_scale",
})


def _load_audiocpp_family_options() -> Dict[str, set]:
    """从 audiocpp-test 的 model_specs/*.json 读取各 family 允许的请求选项名集合。

    audio.cpp 服务端对未声明的请求选项直接 500（如 vibevoice 不支持 speed），
    因此后端必须按 family 白名单过滤透传的采样参数。
    规格文件与二进制内嵌规格同源（v0.9.4），冒烟 19/19 验证一致。
    加载失败时返回空 dict → 调用方退回不过滤（保持旧行为，可诊断）。
    """
    import json as _json
    spec_dir = "/mnt/test/scripts/VersTTS/audiocpp-test/model_specs"
    result: Dict[str, set] = {}
    try:
        for fn in os.listdir(spec_dir):
            if not fn.endswith(".json"):
                continue
            try:
                with open(os.path.join(spec_dir, fn), encoding="utf-8") as f:
                    spec = _json.load(f)
                family = spec.get("family")
                opts = {o.get("name") for o in spec.get("options", {}).get("request", []) if o.get("name")}
                if family:
                    result[family] = opts
            except (OSError, ValueError):
                continue
    except OSError:
        pass
    return result


# 全局缓存（进程启动时加载一次；spec 文件不随运行时变化）
_AUDIOCPP_FAMILY_OPTIONS: Dict[str, set] = _load_audiocpp_family_options()

# 各引擎的克隆模式约定（模式值 → 是否需要 speaker 参考音频）
# "tts" 家族的自动音色模式不需要参考；clone/voice_clone 需要。
# 必填 reference_text 的引擎在 _build_audiocpp_request 里单独校验。
AUDIOCPP_CLONE_MODES = {"voice_clone", "clone", "tts_clone", "dialogue", "podcast", "semantic_edit", "acoustic_edit"}
# voice_ref + reference_text 双件套必填的引擎（server 强校验，实测 500）
AUDIOCPP_STRICT_REFTEXT = {"audiocpp_glm", "audiocpp_kitten2", "audiocpp_outetts"}
# 克隆必填但 reference_text 可选的引擎
AUDIOCPP_NEED_REFONLY = {"audiocpp_indextts2", "audiocpp_confucius4", "audiocpp_drama3", "audiocpp_mossttsd"}

# 透传到 audio.cpp 的数值/布尔选项（前端 FormData 字段名与 spec 选项名一致）
_AUDIOCPP_NUMERIC_OPTS = {
    'num_inference_steps', 'guidance_scale', 'flow_guidance_scale', 'temperature', 'top_p', 'top_k',
    'min_p', 'repetition_penalty', 'num_beams', 'length_penalty', 'duration_scale', 'duration_sec',
    'interval_silence_ms', 'emotion_alpha', 'speed', 'seed', 'pitch_shift', 'pitch_range', 'max_tokens', 'max_mel_tokens',
    'text_chunk_size', 'cross_fade_duration_sec', 'edge_fade_duration_sec', 'edge_pad_duration_sec',
    'text_temperature', 'text_top_p', 'text_top_k', 'active_codebooks',
    'retry_badcase_max_times', 'retry_badcase_ratio_threshold', 'min_tokens', 'repetition_window',
    'max_length_times', 'stream_frames_per_event', 'allow_incomplete_generation', 'filter_nan_logits',
    'use_emotion_text', 'use_random_emotion', 'enable_thinking', 'do_sample', 'denoise',
    'preprocess_prompt', 'postprocess_output',
}
_AUDIOCPP_STRING_OPTS = {
    'language', 'voice_id', 'voice', 'preset', 'emotion_text', 'emotion_vector', 'instruct', 'template_name',
    'reference_language', 'text_chunk_mode', 'reference_text', 'voice_samples',
}
# spec 未覆盖到的 family 走这个兜底集合（宽松：允许全部数值/字符串选项名）
_AUDIOCPP_FALLBACK_OPTS: set = _AUDIOCPP_NUMERIC_OPTS | _AUDIOCPP_STRING_OPTS

# 评审 2567603 #3612：audio.cpp 协议顶层字段白名单（原在函数体内每请求重建）
_PROTO_TOP_LEVEL = frozenset({
    "model", "input", "voice", "voice_ref", "voice_samples",
    "seed", "temperature", "top_k", "top_p", "max_tokens", "max_steps",
    "repetition_penalty", "guidance_scale", "num_inference_steps",
    "instruct", "instructions", "options", "busy_timeout_ms",
})


def _build_audiocpp_request(task: TaskRecord, params: Dict[str, Any]) -> Dict[str, Any]:
    """把 FormData 参数映射为 audio.cpp /v1/audio/speech 请求体。

    职责：
    1. 模式 → 文本模板（vibevoice 的 Speaker 行格式 / mossttsd 的 [S1] 标签由前端直接产出，此处透传）
    2. 克隆模式 → speaker_id 解析为 voice_ref{type:path}（+reference_text 透传）
    3. 数值选项字符串 → 强类型转换（FormData 全是字符串）
    """
    engine_key = task.model
    # IndexTTS2 版本切换（前端 select 提交 version=audiocpp_indextts25 时改走 2.5 权重）：
    # 2.0/2.5 是同一 family 的两个 GGUF 包，此前 version 参数被丢弃，选 2.5 仍跑 2.0
    version = (params or {}).get("version")
    if engine_key == "audiocpp_indextts2" and version == "audiocpp_indextts25":
        engine_key = "audiocpp_indextts25"
    ac_model = AUDIOCPP_MODEL_MAP[engine_key]
    payload: Dict[str, Any] = {"model": ac_model, "input": task.text}

    # ---- 克隆参考解析 ----
    mode = task.mode or "tts"
    need_ref = mode in AUDIOCPP_CLONE_MODES
    # vibevoice 播客 / mossttsd 对白：参考可选（留空的说话人由模型随机起音色），voice_samples 由前端组装
    if engine_key == "audiocpp_vibevoice" or (engine_key == "audiocpp_mossttsd" and mode == "dialogue"):
        need_ref = False
    # CPP 版 CosyVoice3 的 instruct 模板服务端必校验参考音频
    # （上游 Python 版 instruct2 可无参考，CPP 移植未保留该自由度，缺 voice_ref 直接 500）
    if engine_key == "audiocpp_cosyvoice3" and mode == "instruct":
        need_ref = True
    speaker_name = None
    if need_ref:
        speaker_id = params.get('speaker_id')
        if not speaker_id:
            raise ValueError(f"{engine_key} 的 {mode} 模式需要选择说话人")
        speaker_info = get_speaker_by_id(speaker_id)
        if not speaker_info:
            raise ValueError(f"说话人不存在: {speaker_id}")
        ref_path = speaker_info.get("audio_path")
        ref_text = speaker_info.get("reference_text", "")
        speaker_name = speaker_info.get("name")
        if not ref_path or not os.path.exists(ref_path):
            raise ValueError(f"参考音频不存在: {ref_path}")
        payload["voice_ref"] = {"type": "path", "path": ref_path}
        # reference_text 是否放行由 family spec 白名单自动判定（spec 未声明该选项的
        # 服务端直接 500: unknown request option）。实测不支持的有 auk/xtts_v2/pilot_tts/
        # confucius4_tts/magpie_tts 等——克隆只需参考音频。
        # 例外：ming3 spec 虽声明 reference_text，但实测与说话人参考稿组合会输出
        # 0.3s 空音频（参考稿内容与参考音频非逐字对应时解码崩溃）——克隆不放行。
        _family_opts = set() if engine_key == "audiocpp_ming3" else \
            _AUDIOCPP_FAMILY_OPTIONS.get(
                AUDIOCPP_FAMILY_MAP.get(engine_key, ""), set())
        if "reference_text" in _family_opts and ref_text:
            payload["reference_text"] = ref_text
        elif engine_key in AUDIOCPP_STRICT_REFTEXT and "reference_text" in _family_opts:
            raise ValueError(
                f"说话人「{speaker_name}」缺少参考文字稿——{engine_key} 克隆要求逐字匹配的转录文本")

    # ---- 对话类引擎的参考解析（vibevoice 播客 / mossttsd 对白） ----
    # 服务端 v0.9.4 实测：voice_samples 选项被接受但不参与条件生成（输出与无参考比特级相同，
    # 不存在的路径也返回 200）——多说话人独立克隆实际不可用。有效通道是 voice_ref：
    # 全局 speaker conditioning，所有说话人共享该参考的音色倾向。
    # 前端约定：对话模式传 speaker_id（单说话人，映射 voice_ref）；留空 = 各说话人随机音色。
    if not need_ref and (engine_key == "audiocpp_vibevoice" or
                         (engine_key == "audiocpp_mossttsd" and mode == "dialogue")):
        ref_speaker_id = params.get('speaker_id')
        if ref_speaker_id:
            spk = get_speaker_by_id(ref_speaker_id)
            if not spk:
                raise ValueError(f"说话人不存在: {ref_speaker_id}")
            p = spk.get("audio_path")
            if not p or not os.path.exists(p):
                raise ValueError(f"参考音频不存在: {p}")
            payload["voice_ref"] = {"type": "path", "path": p}
            # reference_text 按 family spec 白名单放行（vibevoice 等不支持，注入会被 500）
            _fam_opts = _AUDIOCPP_FAMILY_OPTIONS.get(
                AUDIOCPP_FAMILY_MAP.get(engine_key, ""), set())
            ref_text = spk.get("reference_text", "")
            if ref_text and "reference_text" in _fam_opts:
                payload["reference_text"] = ref_text
            speaker_name = spk.get("name")

    # ---- 引擎特化 ----
    if engine_key == "audiocpp_xtts2":
        # XTTS 默认 language=en，中文必须显式 zh-cn（否则中文按英文发音规则读）
        payload.setdefault("language", params.get('language') or "zh-cn")
    if engine_key == "audiocpp_firered" and mode in ("semantic_edit", "acoustic_edit"):
        # 服务端模板路由（实测 2026-11-12）：edit 模式必须显式 template_name，
        # 否则按 tts_clone 兜底 → input 被当新文本读出来，输出只剩"唉"之类的碎片。
        # 正确语义：voice_ref 指向"待编辑的原音频"（克隆分支已解析 speaker_id 注入），
        # reference_text 为原文稿，input 作为编辑指令（如"把黑眼圈改成眼袋"或替换后的新句子）。
        payload["template_name"] = mode  # semantic_edit / acoustic_edit
    if engine_key == "audiocpp_ming3":
        # Ming3 CPP 版模板路由（实测 2026-11-13）：
        # - voice_clone：不设 template_name（服务端按 voice_ref 自动路由 tts 模板），
        #   且带 voice_ref 时服务端拒绝一切结构化控制属性（speed/pitch/volume/
        #   emotion/dialect/voice_id）→ "does not accept structured controls" 500；
        #   通用路由兜底注入的 speed=1.0 也必须剔除
        # - 其余模式：mode 名直接映射 template_name（emotion/dialect/ip/voice_design/freeform/basic）
        if mode not in ("voice_clone", "tts"):
            payload["template_name"] = mode
        else:
            for k in ("speed", "pitch", "volume", "emotion", "dialect", "voice_id"):
                payload.pop(k, None)
    if engine_key == "audiocpp_cosyvoice3":
        # CosyVoice3 模板：zero_shot 克隆 / instruct 指令（服务端模板路由）
        payload["template_name"] = {"voice_clone": "zero_shot", "tts": "zero_shot",
                                    "instruct": "instruct"}.get(mode, mode)
    if engine_key == "audiocpp_firered3":
        # FireRedTTS3 CPP 模板：instruct_tts 生成 / voice_design 设计 / 语义与声学编辑
        payload["template_name"] = {"voice_clone": "instruct_tts", "tts": "instruct_tts",
                                    "voice_design": "voice_design",
                                    "semantic_edit": "semantic_edit",
                                    "acoustic_edit": "acoustic_edit"}.get(mode, mode)
    if engine_key == "audiocpp_dots":
        # dots.tts CPP 模板：tts 常规合成 / instruction_tts 指令；克隆由 voice_ref 区分
        payload["template_name"] = {"voice_clone": "tts", "tts": "tts",
                                    "instruct": "instruction_tts"}.get(mode, mode)
    if engine_key == "audiocpp_auk":
        # AuK CPP 实测坑：text 必须是完整上游指令（零样本模板），
        # 裸文本会被当作转写指令输出参考文本。后端统一拼模板。
        if mode in ("voice_clone", "tts"):
            payload["input"] = f'Say the following with the same voice: "{task.text}"'
    if engine_key == "audiocpp_fish" and mode in ("voice_clone", "tts"):
        # Fish 需要 reference_text 与 voice_ref 配套（缺则服务端 500）
        if not payload.get("reference_text"):
            speaker_id = params.get('speaker_id')
            if speaker_id:
                spk = get_speaker_by_id(speaker_id)
                if spk and spk.get("reference_text"):
                    payload["reference_text"] = spk["reference_text"]
    if engine_key == "audiocpp_vibevoice":
        # Speaker 行格式强校验 ^Speaker\s+(\d+)\s*:\s*(.*)$，无匹配直接 500
        if not any(line.lstrip().startswith("Speaker") for line in task.text.splitlines()):
            raise ValueError("VibeVoice 文本必须是 `Speaker 1: 台词` 行格式（每行一个说话人）")
    if engine_key == "audiocpp_mossvgen":
        # 音色铸造：instruct 必填（音色描述），text 作为新音色的念白样本
        instruct = params.get('instruct') or params.get('voice_design_prompt')
        if not instruct or not str(instruct).strip():
            raise ValueError("音色设计模式需要音色描述（instruct）")

    # ---- 选项透传（FormData 字符串 → 强类型） ----
    # 按 family 白名单过滤：audio.cpp 服务端对未声明的选项直接 500
    # （实测坑：通用路由给所有任务塞了 speed=1.0，vibevoice 不支持 speed 就炸）
    _allowed = _AUDIOCPP_FAMILY_OPTIONS.get(
        AUDIOCPP_FAMILY_MAP.get(engine_key, ""), _AUDIOCPP_FALLBACK_OPTS)
    _allowed = _allowed | {"voice_ref", "voice_samples"}  # 克隆件套
    # reference_text 已由 spec 白名单自动覆盖（spec 声明了才在 _allowed 里；
    # 未声明的 family 如 auk/xtts_v2/pilot_tts/confucius4_tts/magpie_tts 会被自动过滤）。
    for key, val in (params or {}).items():
        if val is None or str(val).strip() == "":
            continue
        if key in ("speaker_id", "batch_count", "voice_sample_ids"):
            continue
        # Ming3 克隆模式：带 voice_ref 时服务端拒绝一切结构化控制属性，
        # 引擎特化里已 pop，透传阶段也不能再放进来（speed=1.0 兜底注入就在 params 里）
        if (engine_key == "audiocpp_ming3" and (mode or "tts") in ("voice_clone", "tts")
                and key in ("speed", "pitch", "volume", "emotion", "dialect", "voice_id")):
            continue
        if engine_key == "audiocpp_xtts2" and key == "language" and key in payload:
            continue  # language 已在引擎特化里 setdefault 过
        if key not in _allowed:
            system_logger.warning(f"【audio.cpp】{engine_key}: 丢弃 family 不支持的选项 {key}={val}")
            continue
        # ming3 克隆：reference_text 与参考音频非逐字对应时解码崩溃（见上方克隆分支注释）
        if engine_key == "audiocpp_ming3" and key == "reference_text" and (mode or "tts") in AUDIOCPP_CLONE_MODES:
            continue
        if key in _AUDIOCPP_NUMERIC_OPTS:
            sval = str(val).strip()
            try:
                payload[key] = int(sval) if re.fullmatch(r"-?\d+", sval) else float(sval)
            except ValueError:
                pass  # 非数值丢弃（如 seed 留空随机）
        elif key in _AUDIOCPP_STRING_OPTS:
            payload[key] = str(val)

    # Magpie spec 默认 language=en，中文文本不显式传 zh 会走英文前端 → 内容乱码
    # （2026-11-14 冒烟 AUDIO_VERIFY_FAILED，直连加 language=zh 后 wenet 转写全对）。
    # 放在透传之后：用户显式选了语言则以用户为准。
    if engine_key == "audiocpp_magpie" and "language" not in payload:
        if any('一' <= c <= '鿿' for c in (task.text or "")):
            payload["language"] = "zh"

    # ---- spec 选项归拢进 options 子对象（2026-12-12 实测修复）----
    # audio.cpp 服务端协议层只映射少数顶层字段（seed/temperature/top_k/top_p/max_tokens/
    # max_steps/repetition_penalty/guidance_scale/num_inference_steps/instruct），
    # 其余 spec 选项（template_name/emotion/dialect/language/reference_text...）发顶层会被
    # 静默丢弃 → 模板路由兜底默认模板，instruct/方言/情感类模式全部静默失效（无报错）。
    # 冒烟未暴露：只测了 voice_clone，被丢弃的 template_name 恰好兜底到同一模板。
    options_obj = dict(payload.get("options") or {})
    for key in list(payload.keys()):
        if key not in _PROTO_TOP_LEVEL:
            options_obj[key] = payload.pop(key)
    if options_obj:
        payload["options"] = options_obj

    return payload, speaker_name


async def _audiocpp_speak_with_oom_retry(session, url: str, payload: Dict[str, Any]) -> bytes:
    """POST /v1/audio/speech，OOM（显存分配失败）时自动卸载驻留模型重试。

    audio.cpp v0.9.4 实测：GPU 显存不足时直接 500，不驱逐已加载模型；
    开启 ui_management 后 POST /v1/models/unload {"id":...} 可逐个卸载。
    策略：捕获 OOM → 查询已加载列表 → 卸载除目标模型外的驻留模型 → 重试一次。
    """
    # 评审 2567603 #3635：URL 由调用方传入（_catalog.url），此处无需 config 导入
    for attempt in range(2):
        async with session.post(url, json=payload) as response:
            if response.status == 200:
                return await response.read()
            error_text = await response.text()
        # 仅对显存分配类失败做卸载重试（buffer/CUDA allocate/out of memory）
        is_oom = any(k in error_text for k in
                     ("failed to allocate", "out of memory", "cudaMalloc"))
        if not is_oom or attempt > 0:
            raise Exception(f"audio.cpp 服务错误: {error_text[:500]}")
        system_logger.warning(f"【audio.cpp】显存不足，尝试卸载驻留模型后重试: {error_text[:200]}")
        target_model = payload.get("model")
        try:
            async with session.get(_catalog.url("audiocpp", "/v1/models")) as r:
                models = (await r.json()).get("data", [])
            loaded = [m["id"] for m in models
                      if m.get("loaded") and m.get("id") != target_model]
            for mid in loaded:
                async with session.post(
                    _catalog.url("audiocpp", "/v1/models/unload"),
                    json={"id": mid},
                ) as r:
                    system_logger.info(f"【audio.cpp】OOM 自动卸载 {mid}: {(await r.text())[:100]}")
        except Exception as e:
            system_logger.warning(f"【audio.cpp】OOM 卸载流程异常（放弃重试直接抛错）: {e}")
            raise Exception(f"audio.cpp 服务错误: {error_text[:500]}")
    raise Exception("audio.cpp 服务错误: 未知（OOM 重试后仍失败）")


async def handle_audiocpp_task(task: TaskRecord) -> Dict[str, Any]:
    """统一处理 19 个 audio.cpp 中文方案任务 —— 单服务（8390）+ lazy_load 显存轮换。

    所有引擎共用 audiocpp_server 一个 OpenAI 兼容端点；
    模型间切换由服务端 max_loaded_models=2 自动驱逐，无需后端干预。
    """
    import aiohttp

    try:
        from backend.config import AUDIOCPP_HOST, AUDIOCPP_PORT
        await _check_subservice_health(
            AUDIOCPP_HOST, AUDIOCPP_PORT,
            "audio.cpp", "./start_server.sh start-audiocpp"
        )

        params = task.params or {}
        batch_count = params.get('batch_count', 1)

        if batch_count > 1:
            task.batch_total = batch_count
            task.batch_completed = 0
            task_queue._save_task(task)

            from backend.routers.batch import _batch_generate_audiocpp

            def _progress_callback(completed: int, total: int):
                task_queue.update_batch_progress(task.task_id, completed, total)

            result = await _batch_generate_audiocpp(
                model=task.model,
                text=task.text,
                mode=task.mode,
                count=batch_count,
                speaker_id=params.get('speaker_id'),
                extra_params=params,
                progress_callback=_progress_callback,
            )
            audio_files = result.get('audio_files', [])
            audio_urls = result.get('audio_urls', [])
            if not audio_files:
                raise Exception(
                    f"批量 {batch_count} 条全部失败：" + ("; ".join(result.get("errors") or []) or "原因未知，详见服务日志"))
            return _pack_batch_results(audio_files, audio_urls, "audiocpp")

        payload, speaker_name = _build_audiocpp_request(task, params)

        url = _catalog.url("audiocpp", "/v1/audio/speech")
        # 首次含懒加载（drama3 24.6GB 全量加载 ~90s）+ 生成，放宽超时
        timeout = aiohttp.ClientTimeout(total=900)

        async with aiohttp.ClientSession(timeout=timeout) as session:
            wav_bytes = await _audiocpp_speak_with_oom_retry(session, url, payload)

            if not wav_bytes or len(wav_bytes) < 44 or wav_bytes[:4] != b"RIFF":
                raise Exception("audio.cpp 返回的 WAV 为空或格式异常")

            # 采样率/时长解析（WAV 头 24-28 字节）
            import struct
            sample_rate = struct.unpack("<I", wav_bytes[24:28])[0]
            byte_rate = struct.unpack("<I", wav_bytes[28:32])[0]
            duration = round((len(wav_bytes) - 44) / byte_rate, 2) if byte_rate else None

            filename = _generate_meaningful_filename(
                task.model, task.mode, task.text,
                speaker_name=speaker_name,
                instruct_prompt=_extract_instruct(params),
            )
            dest_path = os.path.join(OUTPUTS_DIR, filename)
            with open(dest_path, 'wb') as f:
                f.write(wav_bytes)

            # 内容校验：与批量抽卡共用同一套策略（见 audiocpp_verify_policy）
            from backend.core.audio_utils import audiocpp_verify_policy
            _verify_text, _verify_thresh, _verify_enabled = audiocpp_verify_policy(task.model, task.mode, task.text)
            verify_and_cleanup(dest_path, _verify_text, model_tag=f"audio.cpp({task.model})",
                                threshold=_verify_thresh, enabled=_verify_enabled)

        return {
            'audio_file': dest_path,
            'audio_url': f"/audio/{filename}",
            'duration': duration,
            'sample_rate': sample_rate,
            'mode': task.mode,
        }

    except Exception as e:
        system_logger.error(f"【任务处理器】audio.cpp 任务失败（{task.model}）: {e}")
        raise


# ==================== audio.cpp 任务型端点（VC/MUSIC/SFX）====================

def _build_audiocpp_task_run_request(task: TaskRecord, params: Dict[str, Any]) -> Dict[str, Any]:
    """把 FormData 参数映射为 audio.cpp /v1/tasks/run 请求体。

    与 speech 端点的差异（app/cli/request.cpp build_request_from_json）：
    - 源音频走顶层 "audio"（服务器路径）；目标音色走 "voice_ref"{type:path}
    - 音乐/音效的文本（prompt/lyrics/tags）走顶层 "text" + 各 family 专属顶层字段
    - 采样参数走顶层（seed/temperature/guidance_scale/num_inference_steps 等）
    """
    engine_key = task.model
    ac_model, ac_task = AUDIOCPP_TASK_MODEL_MAP[engine_key]
    family = AUDIOCPP_TASK_FAMILY_MAP[engine_key]
    payload: Dict[str, Any] = {"model": ac_model}

    mode = task.mode or ac_task  # 默认模式 = 任务类型（vc/music/sfx/svc）

    # ---- VC/SVC：源音频 + 目标音色 ----
    # svc（歌声转换，如 SoulX-Singer SVC）与 vc 输入形态相同：
    # 源音频（演唱干声）+ 目标音色参考，仅任务枚举不同
    if ac_task in ("vc", "svc"):
        # 源音频：source_audio（上传落地路径，与现有 VC 引擎字段一致）；
        # audio_path/audio 为兼容别名；/audio/ 前缀映射到 outputs
        src_audio = params.get('source_audio') or params.get('audio_path') or params.get('audio')
        if not src_audio:
            raise ValueError(f"{engine_key} 需要源音频（source_audio）")
        if src_audio.startswith("/audio/"):
            src_audio = os.path.join(OUTPUTS_DIR, os.path.basename(src_audio))
        elif not os.path.isabs(src_audio):
            # 相对路径按主服务 cwd 解析（上传端点历史返回值）——
            # audio.cpp 服务端按它自己的 cwd 解析相对路径，会指向不存在的位置
            src_audio = os.path.abspath(src_audio)
        if not os.path.exists(src_audio):
            raise ValueError(f"源音频不存在: {src_audio}")
        payload["audio"] = src_audio
        # 目标音色：优先上传的目标音频（target_audio），否则说话人库 speaker_id
        target_audio = params.get('target_audio')
        if target_audio and not os.path.isabs(target_audio):
            target_audio = os.path.abspath(target_audio)
        if target_audio and os.path.exists(target_audio):
            payload["voice_ref"] = {"type": "path", "path": target_audio}
        else:
            speaker_id = params.get('speaker_id')
            if speaker_id:
                spk = get_speaker_by_id(speaker_id)
                if not spk:
                    raise ValueError(f"说话人不存在: {speaker_id}")
                ref_path = spk.get("audio_path")
                if not ref_path or not os.path.exists(ref_path):
                    raise ValueError(f"目标音色参考音频不存在: {ref_path}")
                payload["voice_ref"] = {"type": "path", "path": ref_path}
        # vevo2 的路由选项（tts/music/vc/edit/svc/s2s）
        if engine_key == "audiocpp_vevo2" and params.get('route'):
            payload["route"] = params['route']

    # ---- MUSIC：prompt / lyrics / tags ----
    elif ac_task == "music":
        if task.text:
            # heartmula 只认 tags（风格标签），text 就是 tags；
            # midashenglm/ace_step 认 text（prompt 描述）
            if family == "heartmula":
                payload.setdefault("options", {})["tags"] = task.text
            else:
                payload["text"] = task.text
        if params.get('lyrics'):
            payload["lyrics"] = params['lyrics']
        if params.get('tags'):
            payload.setdefault("options", {})["tags"] = params['tags']
        # negative_prompt/lyrics/language/task 专属字段一律进 options：
        # build_request_from_json 只折叠固定白名单的顶层键（request.cpp:392-536），
        # 模型 session（ace_step/controlfoley 的 request_parser）从 request.options 读取
        if params.get('negative_prompt'):
            payload.setdefault("options", {})["negative_prompt"] = params['negative_prompt']
        if params.get('lyrics'):
            payload.setdefault("options", {})["lyrics"] = params['lyrics']
        if params.get('language'):
            # 顶层 language 折叠为 text_input.language（tags/prompt 语言），
            # 歌词语言必须走 options.language
            payload.setdefault("options", {})["language"] = params['language']
        if params.get('tags'):
            payload.setdefault("options", {})["tags"] = params['tags']
        if engine_key == "audiocpp_acestep" and mode:
            payload.setdefault("options", {})["route"] = "text2music"

    # ---- SFX：音效描述 prompt ----
    else:  # sfx
        if task.text:
            payload["text"] = task.text
        if params.get('negative_prompt'):
            payload.setdefault("options", {})["negative_prompt"] = params['negative_prompt']

    # ---- family 专属选项 → payload.options ----
    # 模型 session（rvc/seed_vc/soulx_singer/ace_step 等）统一从 request.options
    # 读取各自字段；build_request_from_json 只折叠固定白名单的顶层键
    # （request.cpp:392-536：language/route/source_audio/…/seed/temperature/
    #   guidance_scale/num_inference_steps 等），其余顶层键静默丢弃。
    # 因此：被折叠识别的键放顶层，其余 family 专属键一律进 options。
    _folded_top = AUDIOCPP_TASK_FOLDED_TOP_FIELDS   # request.cpp 会折叠的顶层键
    _fam_allowed = AUDIOCPP_TASK_TOP_FIELDS.get(family, set())
    for key, val in (params or {}).items():
        if val is None or str(val).strip() == "":
            continue
        if key in ("speaker_id", "batch_count", "audio_path", "audio", "source_audio",
                   "target_audio", "lyrics", "tags", "negative_prompt", "language",
                   "route", "voice_sample_ids"):
            continue  # 已在上面处理或不透传
        if key not in _fam_allowed:
            system_logger.warning(f"【audio.cpp 任务】{engine_key}: 丢弃 family 不支持的选项 {key}={val}")
            continue
        # 数值强转（FormData 全是字符串）；空值已在循环入口过滤
        #（评审 2567603 #3867：原 if not sval 守卫与入口条件等价、永不可达）
        sval = str(val).strip()
        if key in ("voice_anonymization", "auto_f0_adjust", "auto_pitch_shift", "enable_thinking"):
            coerced: Any = sval.lower() in ("true", "1", "on")
        elif re.fullmatch(r"-?\d+", sval):
            coerced = int(sval)
        elif re.fullmatch(r"-?\d+\.\d+", sval):
            coerced = float(sval)
        else:
            coerced = sval
        # seed 保险丝：顶层 seed 必须是非负整数，否则丢弃（留空=随机的语义；
        # 任何非数字形态透传都会被 audio.cpp 以 400 拒绝）
        if key == "seed" and not (isinstance(coerced, int) and coerced >= 0):
            continue
        if key in _folded_top:
            payload[key] = coerced
        else:
            # 未被折叠的 family 专属键 → options，模型侧 find_option 才能读到
            payload.setdefault("options", {})[key] = coerced

    return payload


async def _run_audiocpp_task_once(payload: Dict[str, Any], task: "TaskRecord"):
    """单次调用 audio.cpp /v1/tasks/run，落地 WAV，返回 (文件路径, 时长, 采样率)。"""
    import aiohttp
    import base64 as _b64

    # 评审 2567603 #3894：URL 走 catalog，原 config 导入已无引用
    url = _catalog.url("audiocpp", "/v1/tasks/run")
    # 音乐生成（120s 歌）实测可达数分钟；懒加载大模型另计，上限 20 分钟
    timeout = aiohttp.ClientTimeout(total=1200)

    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(url, json=payload) as resp:
            body_text = await resp.text()
            if resp.status != 200:
                raise Exception(f"audio.cpp 任务服务错误({resp.status}): {body_text[:300]}")
            result = json.loads(body_text)

    audio_b64 = result.get("audio")
    if not audio_b64:
        raise Exception(f"audio.cpp 任务未返回音频: {json.dumps(result, ensure_ascii=False)[:300]}")
    wav_bytes = _b64.b64decode(audio_b64)
    if len(wav_bytes) < 44 or wav_bytes[:4] != b"RIFF":
        raise Exception("audio.cpp 任务返回的 WAV 数据异常")

    import struct
    sample_rate = result.get("sample_rate") or struct.unpack("<I", wav_bytes[24:28])[0]
    byte_rate = struct.unpack("<I", wav_bytes[28:32])[0]
    duration = round((len(wav_bytes) - 44) / byte_rate, 2) if byte_rate else None

    # 文件名：VC 用源音频名，音乐/音效用文本摘要
    _src = (task.params or {}).get('source_audio') or (task.params or {}).get('audio_path')
    base_name = os.path.splitext(os.path.basename(_src))[0] if _src else None
    filename = _generate_meaningful_filename(
        task.model, task.mode, task.text, speaker_name=base_name,
        instruct_prompt=_extract_instruct(task.params),
    )
    dest_path = os.path.join(OUTPUTS_DIR, filename)
    with open(dest_path, 'wb') as f:
        f.write(wav_bytes)
    return dest_path, duration, sample_rate


async def handle_audiocpp_task_run(task: TaskRecord) -> Dict[str, Any]:
    """audio.cpp VC/音乐/音效任务 —— /v1/tasks/run 端点（JSON 进 JSON 出）。

    与 speech handler 的差异：
    - 端点 /v1/tasks/run，响应 JSON：{audio: base64(wav), sample_rate, channels}
    - 输出不做 ASR 内容校验（VC 保内容、音乐/音效无文本基准）
    - 超时更宽：音乐生成动辄 2-5 分钟
    - 支持 batch_count（音乐/音效批量抽卡）：逐条生成并上报进度
    """
    try:
        from backend.config import AUDIOCPP_HOST, AUDIOCPP_PORT
        await _check_subservice_health(
            AUDIOCPP_HOST, AUDIOCPP_PORT,
            "audio.cpp", "./start_server.sh start-audiocpp"
        )

        params = task.params or {}
        payload = _build_audiocpp_task_run_request(task, params)

        batch_count = params.get('batch_count', 1)
        if batch_count and int(batch_count) > 1:
            batch_count = int(batch_count)
            task.batch_total = batch_count
            task.batch_completed = 0
            task_queue._save_task(task)

            audio_files: List[str] = []
            audio_urls: List[str] = []
            errors: List[str] = []
            import random as _random
            for i in range(batch_count):
                try:
                    _payload = dict(payload)
                    # 抽卡多样性：未显式指定 seed 时每条换随机种子
                    if _payload.get("seed") is None and not params.get('seed'):
                        _payload["seed"] = _random.randint(0, 2**31 - 1)
                    dest_path, _dur, _sr = await _run_audiocpp_task_once(_payload, task)
                    audio_files.append(dest_path)
                    audio_urls.append(f"/audio/{os.path.basename(dest_path)}")
                except Exception as e:
                    errors.append(f"第{i + 1}条: {e}")
                task_queue.update_batch_progress(task.task_id, i + 1, batch_count)

            if not audio_files:
                raise Exception(
                    f"批量 {batch_count} 条全部失败：" + ("; ".join(errors) or "原因未知，详见服务日志"))
            return _pack_batch_results(audio_files, audio_urls, "audiocpp")

        dest_path, duration, sample_rate = await _run_audiocpp_task_once(payload, task)

        # 不做 ASR 内容校验：VC 内容与源一致但音色变了；音乐/音效无文本基准

        return {
            'audio_file': dest_path,
            'audio_url': f"/audio/{os.path.basename(dest_path)}",
            'duration': duration,
            'sample_rate': sample_rate,
            'mode': task.mode,
        }

    except Exception as e:
        system_logger.error(f"【任务处理器】audio.cpp 任务失败（{task.model}）: {e}")
        raise


def register_all_handlers():
    """注册所有任务处理器"""
    task_queue.register_handler("voxcpm", handle_voxcpm_task)
    task_queue.register_handler("qwen3tts", handle_qwen3tts_task)
    task_queue.register_handler("omnivoice", handle_omnivoice_task)
    task_queue.register_handler("cosyvoice", handle_cosyvoice_task)
    task_queue.register_handler("pilottts", handle_pilottts_task)
    task_queue.register_handler("gptsovits", handle_gptsovits_task)
    task_queue.register_handler("dotstts", handle_dotstts_task)
    task_queue.register_handler("fishspeech", handle_fishspeech_task)
    task_queue.register_handler("indextts", handle_indextts_task)
    task_queue.register_handler("fireredtts", handle_fireredtts_task)
    task_queue.register_handler("fireredtts3", handle_fireredtts3_task)
    task_queue.register_handler("chattts", handle_chattts_task)
    task_queue.register_handler("f5tts", handle_f5tts_task)
    task_queue.register_handler("openvoice", handle_openvoice_task)
    task_queue.register_handler("seedvc", handle_seedvc_task)
    task_queue.register_handler("meanvc", handle_meanvc_task)
    task_queue.register_handler("sovits", handle_sovits_task)
    task_queue.register_handler("vevo", handle_vevo_task)
    task_queue.register_handler("auk", handle_auk_task)
    task_queue.register_handler("yue", handle_yue_task)
    task_queue.register_handler("dasheng", handle_dasheng_task)
    task_queue.register_handler("breeze", handle_breeze_task)
    task_queue.register_handler("fcosyvoice", handle_fcosyvoice_task)
    task_queue.register_handler("drama3", handle_drama3_task)
    task_queue.register_handler("higgs", handle_higgs_task)
    task_queue.register_handler("acemusic", handle_acemusic_task)
    task_queue.register_handler("mingtts", handle_mingtts_task)
    # audio.cpp 19 个中文方案共用一个 handler
    for _engine_key in AUDIOCPP_MODEL_MAP:
        task_queue.register_handler(_engine_key, handle_audiocpp_task)
    # audio.cpp VC/音乐/音效任务共用 tasks/run handler
    for _engine_key in AUDIOCPP_TASK_MODEL_MAP:
        task_queue.register_handler(_engine_key, handle_audiocpp_task_run)

    system_logger.info("【任务处理器】所有处理器已注册")


# 启动时自动注册
register_all_handlers()
