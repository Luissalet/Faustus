"""The test session never fetches models: an uncached embedder degrades instead."""
import os

import pytest


def test_session_is_offline():
    if os.environ.get("FAUSTUS_TEST_ALLOW_DOWNLOADS") == "1":
        pytest.skip("downloads explicitly allowed for this run")
    assert os.environ.get("HF_HUB_OFFLINE") == "1"
    assert os.environ.get("TRANSFORMERS_OFFLINE") == "1"


def test_uncached_tool_embedder_fails_without_fetching(tmp_path, monkeypatch):
    if os.environ.get("FAUSTUS_TEST_ALLOW_DOWNLOADS") == "1":
        pytest.skip("downloads explicitly allowed for this run")
    import socket

    from src import embedding_lanes

    def no_network(*args, **kwargs):
        raise AssertionError("a test tried to open a network connection")

    monkeypatch.setattr(socket, "create_connection", no_network)
    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setenv("FASTEMBED_CACHE_PATH", str(tmp_path))
    from src import constants, embeddings

    monkeypatch.setattr(constants, "FASTEMBED_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(embeddings, "FASTEMBED_CACHE_DIR", str(tmp_path))
    with pytest.raises(Exception) as caught:
        embedding_lanes._build_fastembed_client("jinaai/jina-embeddings-v2-base-es")
    assert "network connection" not in str(caught.value)
    assert not list(tmp_path.rglob("*.onnx"))
