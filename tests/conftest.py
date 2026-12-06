"""pytest 公共夹具：每个测试使用独立临时 SQLite 库。"""

from __future__ import annotations

import pytest


@pytest.fixture
def client(tmp_path, monkeypatch):
    db_file = tmp_path / "test_stowage.db"
    monkeypatch.setenv("DB_PATH", str(db_file))

    from fastapi.testclient import TestClient

    from app.db import init_db
    from app.main import app

    init_db()
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def demo_payload():
    from app.demo_scenario import DEMO_REQUEST

    return DEMO_REQUEST
