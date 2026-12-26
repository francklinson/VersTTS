"""pytest 收集期兜底：backend.config 在 import 时强制要求 VERSTTS_JWT_SECRET_KEY，
未设置（CI 裸环境）时先注入测试占位值，避免 collection error。
必须放在项目根：backend/__init__.py 会连带 import backend.config，
tests 子目录内的 conftest 加载时机太晚。"""
import os

if not os.environ.get("VERSTTS_JWT_SECRET_KEY"):
    os.environ["VERSTTS_JWT_SECRET_KEY"] = "unit-test-placeholder-secret-do-not-use-in-prod"
