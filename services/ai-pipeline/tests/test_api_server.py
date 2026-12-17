"""
Tests unitarios para la API local de FastAPI (servidor para Electron GUI).
"""

import os
import sys

# Asegurar importación de api.server independientemente del directorio de ejecución
CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
PARENT_DIR = os.path.dirname(CURRENT_DIR)
if PARENT_DIR not in sys.path:
    sys.path.insert(0, PARENT_DIR)

from fastapi.testclient import TestClient
import pytest

from api.server import app


@pytest.fixture
def client(tmp_path, monkeypatch):
    import api.server as server
    from core.db import ProfilerRepository, init_database

    db_path = str(tmp_path / "profiler.db")
    init_database(db_path)
    monkeypatch.setattr(server, "STORAGE_DIR", str(tmp_path))
    monkeypatch.setattr(server, "AVATARS_DIR", str(tmp_path / "avatars"))
    monkeypatch.setattr(server, "DB_PATH", db_path)
    monkeypatch.setattr(server, "repo", ProfilerRepository(db_path))

    with TestClient(app) as c:
        yield c


def test_api_status(client):
    res = client.get("/api/status")
    assert res.status_code == 200
    data = res.json()
    assert "hardware" in data
    assert "cpu_percent" in data["hardware"]
    assert "gpu" in data["hardware"]
    assert "daemons" in data
    assert "recorder" in data["daemons"]
    assert "watcher" in data["daemons"]


def test_api_global_stats(client):
    res = client.get("/api/stats/global")
    assert res.status_code == 200
    data = res.json()
    assert "total_sessions_analyzed" in data
    assert "total_speaking_hours" in data
    assert "leaderboard" in data
    assert isinstance(data["leaderboard"], list)


def test_api_users_list(client):
    res = client.get("/api/users")
    assert res.status_code == 200
    users = res.json()
    assert isinstance(users, list)
    if len(users) > 0:
        u = users[0]
        assert "user_id" in u
        assert "username" in u
        assert "display_name" in u


def test_api_user_detail(client):
    res_list = client.get("/api/users")
    users = res_list.json()
    if users:
        target_id = users[0]["user_id"]
        res = client.get(f"/api/users/{target_id}")
        assert res.status_code == 200
        data = res.json()
        assert data["user_id"] == target_id
        assert "big_five" in data
        assert "communication_style" in data


def test_api_pipeline_logs(client):
    res = client.get("/api/pipeline/logs")
    assert res.status_code == 200
    data = res.json()
    assert "is_running" in data
    assert "logs" in data
    assert isinstance(data["logs"], list)


def test_api_social_graph(client):
    res = client.get("/api/stats/social-graph")
    assert res.status_code == 200
    data = res.json()
    assert "nodes" in data
    assert "edges" in data
    assert "stats" in data
    assert isinstance(data["nodes"], list)
    assert isinstance(data["edges"], list)
