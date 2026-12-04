"""测试夹具：在导入任何 app 模块之前把仓库指向独立临时 sqlite。"""
from __future__ import annotations

import os
import tempfile

import pytest

# 必须在 import app.* 之前生效：store 单例在导入时按该变量定位数据库。
_TMP_DIR = tempfile.mkdtemp(prefix="workbench-test-")
os.environ["WORKBENCH_DB"] = os.path.join(_TMP_DIR, "test.sqlite3")

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
from app.services.receipt import (  # noqa: E402
    ACCEPTANCE_TABLE,
    CALLBACK_TABLE,
    DELIVERY_TABLE,
    ROUND_TABLE,
    receipt_service,
)
from app.store import store  # noqa: E402


@pytest.fixture()
def client():
    return TestClient(app)


@pytest.fixture()
def service():
    return receipt_service


@pytest.fixture()
def clean_tables():
    """每个用例前清空迁移状态表，保留通用模块的 seed 数据。"""
    with store.edit_many(
        [ACCEPTANCE_TABLE, DELIVERY_TABLE, ROUND_TABLE, CALLBACK_TABLE]
    ) as snapshot:
        for name in (ACCEPTANCE_TABLE, DELIVERY_TABLE, ROUND_TABLE):
            snapshot[name].clear()
        # 回执清单只清迁移产生的带受理凭据记录，保留 seed 的三条样例。
        snapshot[CALLBACK_TABLE] = [
            row for row in snapshot[CALLBACK_TABLE] if "受理凭据" not in row
        ]
    yield
