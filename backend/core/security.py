#!/usr/bin/env python3
"""
VersTTS 安全层 —— CAS 代理验密码 + JWT 签发/校验

方案见 cas-auth-integration-guide.md：
- 代理验密码：模拟浏览器向 CAS /login 提交账号密码，依据 set-cookie 是否含 TGC 判定成功。
- 成功后签发本系统自有 JWT，全程无需 CAS 系统注册、无需验票。
- 用户表为内存 dict（CAS 用户动态注册，服务重启后清空，靠 JWT claim 重建）。

注意：PyJWT 安装在 lib/auth_deps（venv site-packages 属 root 不可写），
由 backend/main.py 在启动时把该目录加入 sys.path，故此处直接 import jwt。
"""

import re
from datetime import datetime, timedelta, timezone
from typing import Optional

import jwt
from pydantic import BaseModel

from backend.config import (
    CAS_SERVER_URL,
    JWT_SECRET_KEY,
    JWT_EXPIRE_MINUTES,
    admin_email_set,
)
from backend.logger_config import system_logger

# JWT 算法
JWT_ALGORITHM = "HS256"

# 内存用户表：{ username: { username, hashed_password, is_active, email, display_name, is_admin } }
# CAS 用户验证成功后动态写入（幂等）。服务重启后清空，靠 JWT claim 兼容。
_users_db: dict = {}


class User(BaseModel):
    """当前登录用户（从 JWT claim 重建）。"""
    username: str
    is_active: bool = True
    email: Optional[str] = None
    display_name: Optional[str] = None
    is_admin: bool = False


def get_users_db() -> dict:
    """获取内存用户表（供 register_cas_user 写入）。"""
    return _users_db


def verify_cas_password(username: str, password: str) -> Optional[dict]:
    """
    代理验密码：模拟浏览器 POST 到 CAS /login。
    成功判据：响应含 TGC cookie（仅状态码不够——空密码也返回 200 但无 TGC）。
    成功返回 {"username", "email", "display_name"}；失败/异常返回 None。
    超时/网络异常返回 None（不抛断服务，降级为登录失败）。
    """
    import httpx

    cas_url = CAS_SERVER_URL.rstrip("/")
    timeout = httpx.Timeout(10.0, connect=8.0)
    try:
        with httpx.Client(timeout=timeout, follow_redirects=False) as client:
            # 1) GET /login 取 execution token（页面隐藏字段）
            resp = client.get(f"{cas_url}/login")
            if resp.status_code != 200:
                system_logger.warning(f"[CAS] GET /login 异常状态 {resp.status_code}")
                return None
            m = re.search(r'name="execution"\s+value="([^"]+)"', resp.text)
            if not m:
                system_logger.warning("[CAS] 登录页未找到 execution token")
                return None
            execution = m.group(1)

            # 2) POST /login 提交账号密码
            #    CAS 要求 username 为完整邮箱，仅前缀会被判 401。此处自动补全域名。
            cas_user = username if "@" in username else f"{username}@tp-link.com.cn"
            resp = client.post(f"{cas_url}/login", data={
                "username": cas_user,
                "password": password,
                "execution": execution,
                "_eventId": "submit",
            })

            # 成功判据：set-cookie 含 TGC
            set_cookie = resp.headers.get("set-cookie", "")
            if "TGC=" not in set_cookie:
                system_logger.info(f"[CAS] 登录失败 user={cas_user} status={resp.status_code}")
                return None

            system_logger.info(f"[CAS] 登录成功 user={cas_user} status={resp.status_code}")
            # username 用邮箱前缀作系统内唯一标识；email 用完整邮箱供白名单匹配
            uid = cas_user.split("@")[0]
            return {"username": uid, "email": cas_user, "display_name": uid}
    except httpx.TimeoutException:
        system_logger.warning(f"[CAS] 验证超时 username={username}")
        return None
    except Exception as e:
        # 异常只记 user 不记 password（明文密码经过业务系统内存，见 guide §7）
        system_logger.warning(f"[CAS] 验证异常 username={username}: {e}")
        return None


def register_cas_user(username: str, email: Optional[str], display_name: Optional[str]) -> dict:
    """CAS 验证成功后把用户动态写入内存用户表（幂等）。
    is_admin 由邮箱是否在白名单内决定。返回该用户 dict。"""
    db = get_users_db()
    is_admin = bool(email) and email.strip().lower() in admin_email_set()
    db[username] = {
        "username": username,
        "hashed_password": "",   # CAS 用户不走本地密码校验
        "is_active": True,
        "email": email,
        "display_name": display_name or username,
        "is_admin": is_admin,
    }
    return db[username]


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    """签发 JWT。data 应含 sub/email/name/is_admin 等 claim。"""
    to_encode = dict(data)
    expire = datetime.now(timezone.utc) + (
        expires_delta or timedelta(minutes=JWT_EXPIRE_MINUTES)
    )
    to_encode["exp"] = expire
    return jwt.encode(to_encode, JWT_SECRET_KEY, algorithm=JWT_ALGORITHM)


def decode_token(token: str) -> Optional[dict]:
    """解码并校验 JWT，返回完整 payload dict；无效/过期返回 None。"""
    try:
        return jwt.decode(token, JWT_SECRET_KEY, algorithms=[JWT_ALGORITHM])
    except jwt.PyJWTError:
        return None


def _user_from_payload(payload: dict) -> Optional[User]:
    """从 JWT payload 重建 User。
    优先取 claim（email/name/is_admin）；claim 缺失时回退查内存用户表
    （兼容旧 token / 服务重启后内存表清空的场景）。"""
    username = payload.get("sub")
    if not username:
        return None
    email = payload.get("email")
    display_name = payload.get("name")
    is_admin = payload.get("is_admin")
    # claim 缺失时回退内存表（旧 token 兼容）
    if is_admin is None or email is None:
        user_dict = get_users_db().get(username)
        if user_dict:
            email = email or user_dict.get("email")
            display_name = display_name or user_dict.get("display_name")
            is_admin = user_dict.get("is_admin", False)
        else:
            is_admin = bool(is_admin)  # 既无 claim 又无内存记录，用 claim 兜底
    return User(
        username=username,
        is_active=payload.get("is_active", True),
        email=email,
        display_name=display_name,
        is_admin=bool(is_admin),
    )


def get_current_user_from_request(request) -> Optional[User]:
    """从请求的 Authorization 头或 ?token= 查询参数取 JWT 并重建 User。
    无/无效 token 返回 None（不抛异常，由调用方决定 401）。
    供全局鉴权中间件与可选依赖共用。"""
    # 1) Authorization: Bearer <token>
    auth = request.headers.get("authorization") or request.headers.get("Authorization")
    token = None
    if auth and auth.lower().startswith("bearer "):
        token = auth.split(" ", 1)[1].strip()
    # 2) 回退 ?token= 查询参数（仅限无法设置 Authorization 头的端点：<audio>/下载/SSE）
    #    将 JWT 放入 URL 会出现在访问日志、浏览器历史、Referer 中，存在泄露与重放风险，
    #    故收敛暴露面：仅 SSE/音频/下载等确需的路径允许从 URL 取 token，其余路径拒绝。
    if not token:
        token = request.query_params.get("token")
        if token and not request.url.path.endswith(("/tasks/events", "/audio", "/download")):
            return None
    if not token:
        return None
    payload = decode_token(token)
    if payload is None:
        return None
    return _user_from_payload(payload)
