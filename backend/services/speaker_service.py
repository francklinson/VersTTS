#!/usr/bin/env python3
"""
说话人管理服务
与模型解耦的说话人管理模块
"""

import os
import copy
import time
import json
from typing import Optional, Dict
from datetime import datetime

from fastapi import HTTPException

from backend.logger_config import system_logger, OperationLogger
from backend.config import SPEAKERS_DIR, SPEAKERS_DB_FILE, PROJECT_ROOT


# 说话人 DB 内存缓存：list_tasks 等接口会对每个任务调 get_speaker_by_id，
# 若每次都 open + json.load 磁盘文件会产生 N 次磁盘读放大。这里基于文件 mtime
# 做缓存：save_speakers_db 写入后 mtime 变化，下次读取自动失效，无需显式清除。
_speakers_db_cache: Dict = {"data": None, "mtime": None}


def load_speakers_db() -> Dict:
    """加载说话人数据库（带 mtime 缓存）"""
    try:
        mtime = os.path.getmtime(SPEAKERS_DB_FILE)
    except OSError:
        # 文件不存在
        return {"speakers": [], "version": "1.0"}

    # 缓存始终保存「磁盘形态」（相对路径），保证读-改-写全链路相对路径不丢。
    # 返回给调用方时统一解析为绝对路径，下游（各 TTS handler / 下载接口）无感知，
    # 且缓存命中/未命中两条路径返回形态一致。
    def _resolve(speakers: list) -> list:
        for speaker in speakers:
            p = speaker.get("audio_path")
            if p and not os.path.isabs(p):
                speaker["audio_path"] = os.path.join(PROJECT_ROOT, p)
        return speakers

    # 缓存命中：mtime 未变则返回副本（而非内部缓存的可变引用）。
    # update_speaker/add_speaker 会拿到该引用并原地修改，若随后 save_speakers_db
    # 抛异常则缓存保留已就地修改但未落盘的脏数据；返回副本避免调用方污染缓存。
    if _speakers_db_cache["data"] is not None and _speakers_db_cache["mtime"] == mtime:
        return {"speakers": _resolve(copy.deepcopy(_speakers_db_cache["data"]["speakers"])),
                "version": _speakers_db_cache["data"].get("version", "1.0")}

    try:
        with open(SPEAKERS_DB_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
        _speakers_db_cache["data"] = copy.deepcopy(data)
        _speakers_db_cache["mtime"] = mtime
        return {"speakers": _resolve(data.get("speakers", [])), "version": data.get("version", "1.0")}
    except Exception as e:
        system_logger.error(f"【说话人管理】加载数据库失败: {e}")
        return {"speakers": [], "version": "1.0"}


def save_speakers_db(db: Dict) -> bool:
    """保存说话人数据库

    落盘前统一把 audio_path 归一化为相对项目根路径（幂等：已是相对路径的原样保留）。
    无论调用方手上的 db 来自缓存（磁盘形态）还是 load 的绝对形态，写出后文件里始终
    是相对路径，避免「加载时转绝对 → 全量写回」把机器专属绝对路径重新写回仓库（评审复验回归）。
    """
    try:
        for speaker in db.get("speakers", []):
            p = speaker.get("audio_path")
            speaker["audio_path"] = _to_relative_audio_path(p)
        with open(SPEAKERS_DB_FILE, 'w', encoding='utf-8') as f:
            json.dump(db, f, ensure_ascii=False, indent=2)
        # 主动失效缓存：覆盖写后 mtime 更新，但部分文件系统 mtime 精度为秒级，
        # 同秒内连续保存可能无法靠 mtime 区分，故显式清缓存确保下次读取刷新。
        _speakers_db_cache["data"] = None
        _speakers_db_cache["mtime"] = None
        return True
    except Exception as e:
        # 失败也清缓存，避免脏数据残留（调用方可能已就地修改 db 但未落盘）
        _speakers_db_cache["data"] = None
        _speakers_db_cache["mtime"] = None
        system_logger.error(f"【说话人管理】保存数据库失败: {e}")
        return False


def get_speaker_by_name(name: str) -> Optional[Dict]:
    """根据名称获取说话人"""
    db = load_speakers_db()
    for speaker in db["speakers"]:
        if speaker["name"] == name:
            return speaker
    return None


def get_speaker_by_id(speaker_id: str) -> Optional[Dict]:
    """根据ID获取说话人"""
    db = load_speakers_db()
    for speaker in db["speakers"]:
        if speaker["id"] == speaker_id:
            return speaker
    return None


def check_speaker_name_exists(name: str) -> bool:
    """检查说话人名称是否已存在"""
    return get_speaker_by_name(name) is not None


def _to_relative_audio_path(p: Optional[str]) -> Optional[str]:
    """audio_path 存库前转相对路径：项目根下的绝对路径去掉前缀，
    使 speakers_db.json 可跨机器提交（评审意见：不得含机器专属绝对路径）。
    项目根之外的路径原样保留（如外部挂载的参考音频）。"""
    if not p or not os.path.isabs(p):
        return p
    if p.startswith(PROJECT_ROOT + os.sep):
        return os.path.relpath(p, PROJECT_ROOT)
    return p


def add_speaker(name: str, embedding: Optional[str] = None,
                audio_path: Optional[str] = None,
                reference_text: Optional[str] = None) -> Dict:
    """添加新说话人（与模型解耦）

    Args:
        name: 说话人名称
        embedding: 说话人embedding (base64编码，可选，与模型解耦后可为None)
        audio_path: 参考音频路径
        reference_text: 参考音频对应的文本（可选）
    """
    db = load_speakers_db()

    speaker = {
        "id": f"spk_{int(time.time() * 1000)}",
        "name": name,
        "embedding": embedding,  # 可为None，与模型解耦
        "audio_path": _to_relative_audio_path(audio_path),
        "reference_text": reference_text,
        "created_at": datetime.now().isoformat(),
        "model_type": "universal"  # 改为通用类型，不再绑定特定模型
    }

    db["speakers"].append(speaker)

    if save_speakers_db(db):
        system_logger.info(
            f"【说话人管理】添加说话人成功: {name}, 文本: {reference_text[:30] if reference_text else '无'}")
        return speaker
    else:
        raise HTTPException(status_code=500, detail="保存说话人失败")


def delete_speaker(speaker_id: str) -> bool:
    """删除说话人"""
    db = load_speakers_db()
    original_count = len(db["speakers"])
    db["speakers"] = [s for s in db["speakers"] if s["id"] != speaker_id]

    if len(db["speakers"]) < original_count:
        save_speakers_db(db)
        system_logger.info(f"【说话人管理】删除说话人: {speaker_id}")
        return True
    return False


def update_speaker(speaker_id: str, **updates) -> Optional[Dict]:
    """更新说话人信息（如参考文本等）"""
    db = load_speakers_db()
    for speaker in db["speakers"]:
        if speaker["id"] == speaker_id:
            for key, value in updates.items():
                if key in ("reference_text", "name", "audio_path"):
                    speaker[key] = _to_relative_audio_path(value) if key == "audio_path" else value
            save_speakers_db(db)
            system_logger.info(f"【说话人管理】更新说话人: {speaker_id}, 字段: {list(updates.keys())}")
            return speaker
    return None
