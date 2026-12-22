"""What a turn does around the model: the same answers as before, without the repeated work."""
import asyncio
import logging
import sqlite3
import time

import pytest


def test_a_request_is_embedded_once(tmp_path):
    import numpy as np
    from src.tool_index_memory import CachingEmbedder, EmbeddingCache
    asked = []

    class Client:
        model = "m"

        def encode(self, texts, normalize_embeddings=True):
            asked.append(list(texts))
            return np.ones((len(texts), 4), dtype=np.float32)

    embedder = CachingEmbedder(Client(), EmbeddingCache(str(tmp_path / "c.json"), "m"))
    first = embedder.encode(["hola"])
    assert (embedder.encode(["hola"]) == first).all() and asked == [["hola"]]
    embedder.encode(["a", "b"])
    assert len(asked) == 2 and not embedder.cache.save() or len(embedder.cache) == 0


def test_a_request_does_not_wait_for_the_catalogue(tmp_path):
    import threading
    import numpy as np
    from src.tool_index_memory import CachingEmbedder, EmbeddingCache
    gate = threading.Event()

    class Client:
        model = "m"

        def encode(self, texts, normalize_embeddings=True):
            if len(texts) > 1:
                gate.wait(10)
            return np.ones((len(texts), 4), dtype=np.float32)

    embedder = CachingEmbedder(Client(), EmbeddingCache(str(tmp_path / "c.json"), "m"))
    batch = threading.Thread(target=embedder.encode, args=(["x", "y"],))
    batch.start()
    started = time.monotonic()
    embedder.encode(["hola"])
    waited = time.monotonic() - started
    gate.set()
    batch.join()
    assert waited < 2


@pytest.fixture
def endpoints(tmp_path):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from core.database import Base, ModelEndpoint
    engine = create_engine(f"sqlite:///{tmp_path / 'e.db'}")
    Base.metadata.create_all(engine, tables=[ModelEndpoint.__table__])
    yield sessionmaker(bind=engine), ModelEndpoint
    engine.dispose()


def test_saved_endpoints_are_read_once_until_one_changes(endpoints, monkeypatch):
    from sqlalchemy import event
    from src import endpoint_table
    factory, Model = endpoints
    monkeypatch.setattr(endpoint_table, "TTL_S", 60.0)
    with factory() as db:
        db.add(Model(id="a", name="A", base_url="http://127.0.0.1:1/v1", api_key="k", endpoint_kind="local"))
        db.commit()
    asked = []
    event.listen(factory.kw["bind"], "before_cursor_execute", lambda *a: asked.append(a[2]))
    first = endpoint_table.rows(factory, Model)
    assert [(r.id, r.has_api_key, r.endpoint_kind) for r in first] == [("a", True, "local")]
    assert not hasattr(first[0], "api_key")
    endpoint_table.rows(factory, Model)
    assert len(asked) == 1
    with factory() as db:                                   # one saved through the ORM
        db.get(Model, "a").endpoint_kind = "api"
        db.commit()
    assert endpoint_table.rows(factory, Model)[0].endpoint_kind == "api"
    with factory() as db:                                   # and in bulk
        db.query(Model).filter(Model.id == "a").delete()
        db.commit()
    assert endpoint_table.rows(factory, Model) == []


def test_one_setting_is_a_copy_and_follows_a_double(monkeypatch):
    from src import settings
    monkeypatch.setattr(settings, "_current", lambda: ({"list": [1], "n": 3}, 0))
    settings.get_setting("list").append(2)
    assert settings.get_setting("list") == [1] and settings.get_setting("n") == 3 and settings.get_setting("no", "x") == "x"
    monkeypatch.setattr(settings, "load_settings", lambda: {"n": 9})
    assert settings.get_setting("n") == 9


def _manager(tools):
    from src.mcp_manager import McpManager
    manager = McpManager()
    manager._tools["srv"] = tools
    manager._connections["srv"] = {"status": "connected", "name": "Billing"}
    return manager


def test_live_contracts_are_hashed_only_when_they_differ(monkeypatch):
    from src import agent_loop, tool_schema_receipts as receipts
    tools = [{"name": f"t{i}", "description": f"d{i}", "input_schema": {"type": "object", "properties": {"a": {"type": "string"}}}} for i in range(400)]
    manager = _manager(tools)
    offered = manager.get_all_openai_schemas(only={"mcp__srv__t1", "mcp__srv__t2"})
    assert [s["function"]["name"] for s in offered] == ["mcp__srv__t1", "mcp__srv__t2"]
    assert offered == [s for s in manager.get_all_openai_schemas() if s["function"]["name"] in {"mcp__srv__t1", "mcp__srv__t2"}]
    hashed = []
    real = receipts.definition_hashes
    monkeypatch.setattr(receipts, "definition_hashes", lambda d: hashed.append(d["name"]) or real(d))
    assert agent_loop._refresh_live_mcp_schemas(offered, manager) is offered and hashed == []
    manager._tools["srv"] = tools[:2] + [{**tools[2], "input_schema": {"type": "object", "properties": {"b": {"type": "integer"}}}}] + tools[3:]
    fresh = agent_loop._refresh_live_mcp_schemas(offered, manager)
    assert fresh[0] is offered[0] and list(fresh[1]["function"]["parameters"]["properties"]) == ["b"]
    assert set(hashed) == {"mcp__srv__t2"}


def test_a_named_server_is_measured_only_when_picked(monkeypatch):
    from src import named_mcp_server as named
    manager = _manager([{"name": f"t{i}", "description": "d", "input_schema": {}} for i in range(5)])
    schemas = manager.get_all_openai_schemas()
    measured = []
    real = named._size
    monkeypatch.setattr(named, "_size", lambda s: measured.append(1) or real(s))
    assert named.named_server_tools("what does billing say", schemas) == {} and not measured
    assert len(named.named_server_tools("use the billing server", schemas)["srv"]) == 5 and len(measured) == 5


def test_small_databases_stay_in_wal(tmp_path):
    from core import quick_sqlite
    path = tmp_path / "s.sqlite3"
    ran = []

    def use():
        conn = sqlite3.connect(path)
        conn.set_trace_callback(lambda q: ran.append(q) if q.startswith("CREATE") else None)
        quick_sqlite.tune(conn, path)
        quick_sqlite.ensure(conn, path, "x", "CREATE TABLE IF NOT EXISTS t (a);")
        conn.execute("INSERT INTO t VALUES (1)")
        conn.commit()
        modes = conn.execute("PRAGMA journal_mode").fetchone()[0], conn.execute("PRAGMA synchronous").fetchone()[0]
        conn.close()
        return modes

    assert use() == ("wal", 1) and use() == ("wal", 1) and len(ran) == 1
    path.unlink()
    assert use() == ("wal", 1) and len(ran) == 2          # another file, its tables again


def test_bookkeeping_runs_off_the_loop_and_only_the_last_of_each():
    from core import later
    done = []

    async def turn():
        later.soon("hold", lambda: time.sleep(0.05))
        for n in range(20):
            later.soon("state", lambda n=n: done.append(n))
        assert done == []

    asyncio.run(turn())
    assert later.drain(5) and done[-1] == 19 and len(done) <= 2
    later.soon("state", lambda: done.append("now"))
    assert done[-1] == "now"


def test_background_log_keeps_order_text_and_redaction():
    from core import background_logging, log_safety
    lines = []

    class Sink(logging.Handler):
        def emit(self, record):
            lines.append(self.format(record))

    logger = logging.getLogger("test.background")
    logger.handlers, logger.propagate = [Sink()], False
    logger.setLevel(logging.INFO)
    try:
        assert background_logging.install(["test.background"]) == 1 and background_logging.install(["test.background"]) == 0
        log_safety.install_secret_redaction(["test.background"])
        state = {"n": 1}
        logger.info("state %s", state)
        state["n"] = 2
        logger.info("api_key=sk-abcdefghijklmnopqrstuvwxyz123456")
        for n in range(200):
            logger.info("line %d", n)
        logger.handlers[0].flush()
    finally:
        logger.handlers = []
    assert lines[0].endswith("state {'n': 1}") and "abcdefghijklmnop" not in lines[1]
    assert [line.rsplit(" ", 1)[1] for line in lines[2:]] == [str(n) for n in range(200)]


def test_background_log_writes_the_server_access_lines(capsys):
    import io

    from uvicorn.logging import AccessFormatter

    from core import background_logging, log_safety
    out = io.StringIO()
    sink = logging.StreamHandler(out)
    sink.setFormatter(AccessFormatter('%(client_addr)s "%(request_line)s" %(status_code)s', use_colors=False))
    logger = logging.getLogger("test.access")
    logger.handlers, logger.propagate = [sink], False
    logger.setLevel(logging.INFO)
    try:
        background_logging.install(["test.access"])
        log_safety.install_secret_redaction(["test.access"])
        logger.info('%s - "%s %s HTTP/%s" %d', "127.0.0.1:5", "GET", "/api/health", "1.1", 200)
        logger.handlers[0].flush()
    finally:
        logger.handlers = []
    assert out.getvalue().startswith('127.0.0.1:5 "GET /api/health HTTP/1.1" 200')
    assert "Logging error" not in capsys.readouterr().err


def test_opening_a_chat_ten_times_writes_it_once(monkeypatch):
    from core import session_manager as module
    commits = []

    class Row:
        last_accessed = None

    class Db:
        def query(self, *_): return self
        def filter(self, *_): return self
        def first(self): return Row()
        def commit(self): commits.append(1)
        def rollback(self): pass
        def close(self): pass

    monkeypatch.setattr(module, "SessionLocal", Db)
    manager = module.SessionManager.__new__(module.SessionManager)
    for _ in range(10):
        manager._touch_session("a")
    manager._touch_session("b")
    assert len(commits) == 2
