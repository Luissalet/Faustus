"""The embedding cache keeps the vectors of tools whose server is away, and writes only when something changed."""
import json
import os
import threading
import time

import numpy as np

import src.tool_index_memory as tim
from src.tool_index_memory import EmbeddingCache


def test_a_start_that_indexes_part_of_the_catalogue_keeps_the_rest(tmp_path):
    path = str(tmp_path / "cache.json")
    first = EmbeddingCache(path, "m")
    first.remember("builtin tool", np.ones(4))
    first.remember("mcp tool", np.full(4, 2.0))
    first.save()

    restarted = EmbeddingCache(path, "m")
    restarted.remember("builtin tool", np.ones(4))             # its connector has not come up yet
    restarted.save()
    assert EmbeddingCache(path, "m").lookup("mcp tool") is not None


def test_nothing_new_writes_nothing_and_old_vectors_leave(tmp_path, monkeypatch):
    path = str(tmp_path / "cache.json")
    cache = EmbeddingCache(path, "m")
    cache.remember("a", np.ones(4))
    cache.save()
    stamp = os.stat(path).st_mtime_ns
    again = EmbeddingCache(path, "m")
    again.remember("a", np.ones(4))
    assert again.save() and os.stat(path).st_mtime_ns == stamp

    today = tim._today()
    monkeypatch.setattr(tim, "_today", lambda: today + tim.KEEP_DAYS + 1)
    later = EmbeddingCache(path, "m")
    later.remember("b", np.ones(4))
    later.save()
    left = EmbeddingCache(path, "m")
    assert left.lookup("a") is None and left.lookup("b") is not None


def test_the_file_of_the_previous_version_is_read(tmp_path):
    path = tmp_path / "cache.json"
    key = tim.embedding_cache_key("m", "a")
    path.write_text(json.dumps({"version": 1, "model": "m", "dimension": 3, "entries": {key: [0.1, 0.2, 0.3]}}))
    cache = EmbeddingCache(str(path), "m")
    np.testing.assert_allclose(cache.lookup("a"), [0.1, 0.2, 0.3], atol=1e-6)
    cache.save()
    np.testing.assert_allclose(EmbeddingCache(str(path), "m").lookup("a"), [0.1, 0.2, 0.3], atol=1e-6)


def test_turns_that_arrive_during_the_first_pass_do_not_start_their_own(monkeypatch):
    from src.tool_index import ToolIndex
    index = ToolIndex.__new__(ToolIndex)
    passes, go = [], threading.Event()

    def one(self, manager, disabled=None):
        passes.append(1)
        go.wait(5)
    monkeypatch.setattr(ToolIndex, "_index_mcp_tools", one)
    running = threading.Thread(target=index.index_mcp_tools, args=(object(),))
    running.start()
    while not passes:
        time.sleep(0.01)
    for _ in range(5):
        index.index_mcp_tools(object())
    go.set()
    running.join()
    assert len(passes) == 1
    index.index_mcp_tools(object())
    assert len(passes) == 2
