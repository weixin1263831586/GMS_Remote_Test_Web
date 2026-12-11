"""Worker data root placement: one data tree for the whole installation."""

from __future__ import annotations

from pathlib import Path

import pytest

from worker.config import _default_worker_data_root


def test_default_data_root_stays_inside_the_controller_data_tree(monkeypatch):
    """同机 Worker 默认落盘必须在 Controller 的 data 树内。"""
    monkeypatch.delenv("GMS_WORKER_DATA_ROOT", raising=False)
    root = _default_worker_data_root()
    assert root.name == "worker"
    assert root.parent.name == "data"


def test_default_data_root_honours_explicit_override(monkeypatch, tmp_path):
    """远程部署仍可通过环境变量指定自己的目录。"""
    monkeypatch.setenv("GMS_WORKER_DATA_ROOT", str(tmp_path / "remote-worker"))
    assert _default_worker_data_root() == tmp_path / "remote-worker"


def test_loaded_config_uses_the_shared_data_root_by_default(monkeypatch, tmp_path):
    """配置文件未写 data_root 时，加载结果与默认落点一致。"""
    monkeypatch.delenv("GMS_WORKER_DATA_ROOT", raising=False)
    config_file = tmp_path / "config.json"
    config_file.write_text(
        '{"worker_id": "w1", "controller_url": "https://controller.example.com:5001"}',
        encoding="utf-8",
    )
    token_file = tmp_path / "token"
    token_file.write_text("token-value\n", encoding="utf-8")
    token_file.chmod(0o600)
    monkeypatch.setenv("GMS_WORKER_CONFIG", str(config_file))

    from worker.config import WorkerConfig

    with pytest.raises(RuntimeError):
        # Controller URL without a token must fail closed rather than fall back.
        WorkerConfig.load()

    monkeypatch.setenv("GMS_WORKER_TOKEN", "token-value")
    config = WorkerConfig.load()
    assert Path(config.data_root) == _default_worker_data_root()
    assert config.data_root.name == "worker"
