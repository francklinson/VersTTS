#!/usr/bin/env python3
"""
VersTTS 认证路由 —— CAS 代理验密码登录 + 当前用户信息

端点：
- POST /auth/login   登录（CAS 启用走代理验密码；关闭走本地降级 admin）
- GET  /auth/config  免认证，前端据此切换登录页文案
- GET  /auth/me      返回当前登录用户（含 is_admin），前端据此控制管理 UI 显隐
"""

from datetime import timedelta
import hmac
import os
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from pydantic import BaseModel

from backend.config import CAS_ENABLED, JWT_EXPIRE_MINUTES
from backend.core.security import (
    User,
    create_access_token,
    get_current_user_from_request,
    register_cas_user,
    verify_cas_password,
)

router = APIRouter()

# 严格模式 OAuth2 scheme：仅认 Authorization 头（/auth/login 自身用 tokenUrl 标注）
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth/login", auto_error=False)


class Token(BaseModel):
    access_token: str
    token_type: str = "bearer"


# 本地降级登录开关与口令：禁止在源码中硬编码明文凭据（随仓库公开后任何人可凭固定
# 口令获得管理员权限）。必须显式开启并从环境变量注入口令，未配置则降级登录不可用。
LOCAL_FALLBACK_ENABLED = os.environ.get("CAS_LOCAL_FALLBACK_ENABLED", "0") == "1"
LOCAL_ADMIN_PASSWORD = os.environ.get("CAS_LOCAL_ADMIN_PASSWORD", "")


def _authenticate_local(username: str, password: str) -> Optional[User]:
    """CAS 关闭时的本地降级登录（开发/故障兜底）。

    仅在显式开启（CAS_LOCAL_FALLBACK_ENABLED=1）且配置了管理员口令
    （CAS_LOCAL_ADMIN_PASSWORD）时生效；口令用常量时间比较防止时序攻击。"""
    if not LOCAL_FALLBACK_ENABLED or not LOCAL_ADMIN_PASSWORD:
        return None
    # 评审 2567603 高危：hmac.compare_digest 的 str 参数仅支持 ASCII——
    # 用户输入非 ASCII 口令会抛 TypeError → 登录接口 500（外部可触发）。
    # 统一 encode 为 bytes 后比较。
    try:
        _pwd = (password or "").encode("utf-8")
        _expected = (LOCAL_ADMIN_PASSWORD or "").encode("utf-8")
    except (AttributeError, UnicodeEncodeError):
        return None
    if username == "admin" and hmac.compare_digest(_pwd, _expected):
        return User(username="admin", is_active=True, display_name="admin", is_admin=True)
    return None


@router.get("/config")
async def get_auth_config() -> dict:
    """免认证：前端据此决定显示 CAS 登录页还是本地登录页。"""
    return {"cas_enabled": CAS_ENABLED}


@router.post("/login", response_model=Token)
async def login(form_data: Annotated[OAuth2PasswordRequestForm, Depends()]) -> Token:
    """登录端点。
    - CAS 启用 → 代理验密码（模拟浏览器 POST CAS /login，TGC 判据）
    - CAS 关闭 → 本地降级 admin 登录
    成功后签发本系统自有 JWT。
    """
    username = form_data.username
    password = form_data.password

    if CAS_ENABLED:
        cas_info = verify_cas_password(username, password)
        if not cas_info:
            raise HTTPException(
                status_code=401, detail="用户名或密码错误",
                headers={"WWW-Authenticate": "Bearer"},
            )
        user_dict = register_cas_user(
            cas_info["username"], cas_info.get("email"), cas_info.get("display_name"))
        token_data = {
            "sub": user_dict["username"],
            "email": user_dict.get("email"),
            "name": user_dict.get("display_name"),
            "is_admin": user_dict.get("is_admin", False),
        }
    else:
        user = _authenticate_local(username, password)
        if not user:
            raise HTTPException(
                status_code=401, detail="用户名或密码错误",
                headers={"WWW-Authenticate": "Bearer"},
            )
        token_data = {
            "sub": user.username,
            "email": user.email,
            "name": user.display_name,
            "is_admin": user.is_admin,
        }

    access_token = create_access_token(
        data=token_data,
        expires_delta=timedelta(minutes=JWT_EXPIRE_MINUTES),
    )
    return Token(access_token=access_token)


@router.get("/me", response_model=User)
async def get_me(request: Request) -> User:
    """返回当前登录用户。鉴权由全局中间件保证（未登录已被 401 拦截）。"""
    user = getattr(request.state, "user", None)
    if user is None:
        # 兜底：中间件未命中（如路径白名单逻辑调整）时再尝试一次
        user = get_current_user_from_request(request)
    if user is None:
        raise HTTPException(
            status_code=401, detail="无法验证凭据",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


async def require_admin(request: Request) -> User:
    """管理员专属写操作的依赖：非管理员 → 403。
    鉴权登录态由全局中间件保证，此处仅校验 is_admin。"""
    user = getattr(request.state, "user", None)
    if user is None:
        user = get_current_user_from_request(request)
    if user is None:
        raise HTTPException(
            status_code=401, detail="无法验证凭据",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if not user.is_admin:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return user
