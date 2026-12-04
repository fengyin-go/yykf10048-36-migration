"""业务路由汇总：专用协议路由先注册，通用资源路由兜底。

回执迁移路由含固定路径 POST /api/callback，必须排在通用 /api/{module} 之前，
否则旧协议受理端点会被动态资源路由抢先匹配。
"""
from __future__ import annotations

from app.routers import receipt, resource

ROUTERS = [receipt, resource]
