"""Start a headless, single-user Faustus server inside a Linux task container.

Used by the Harbor agent adapter (``faustus_agent.py``): the adapter copies a
self-contained Python runtime and this source tree to ``/opt/faustus``, then
runs this script in the background and drives the agent with
``scripts/faustus_run.py``.

    python serve_headless.py --port 7000 --data /tmp/faustus-data \
        --endpoint-url http://host:8002/v1 --model my-model

What it does before serving:

* sign-in off (one local user, the container is the sandbox), memory,
  retrieval and start-up warm-ups off, no connection to a vector store;
* registers the model endpoint given on the command line (or in
  ``FAUSTUS_ENDPOINT_URL`` / ``OPENAI_BASE_URL``) and makes it the default,
  with tool calling on;
* writes nothing outside ``--data``.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
APP_ROOT = Path(os.environ.get("FAUSTUS_APP_ROOT") or HERE.parent.parent)


def _args(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--port", type=int, default=int(os.environ.get("APP_PORT", "7000")))
    ap.add_argument("--data", default=os.environ.get("FAUSTUS_DATA_DIR", "/tmp/faustus-data"))
    ap.add_argument("--endpoint-url", default=os.environ.get("FAUSTUS_ENDPOINT_URL") or os.environ.get("OPENAI_BASE_URL") or "")
    ap.add_argument("--model", default=os.environ.get("FAUSTUS_MODEL", ""))
    ap.add_argument("--api-key", default=os.environ.get("FAUSTUS_ENDPOINT_KEY") or os.environ.get("OPENAI_API_KEY") or "")
    ap.add_argument("--settings", default=os.environ.get("FAUSTUS_SETTINGS_JSON", ""),
                    help="JSON object merged into settings.json before start")
    ap.add_argument("--agora-file-scope", default="", help="File scope supplied by the launching Hub")
    ap.add_argument("--hub-url", default="", help="Connect an Agora worker runtime to its owning Hub")
    ap.add_argument("--agora-studio", default="", metavar="AGENT",
                    help="Load the production studio shelf for this Agora worker")
    return ap.parse_args(argv)


def _write_settings(path: Path, updates: dict) -> None:
    settings = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    settings.update(updates)
    path.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8")


def main(argv=None) -> int:
    args = _args(argv)
    data = Path(args.data)
    data.mkdir(parents=True, exist_ok=True)
    settings_path = data / "settings.json"
    base_settings = {"warm_default_model": False, "memory_enabled": False, "auto_extract_memory": False,
                     "rag_enabled": False, "agent_auto_review": False}
    if args.settings:
        base_settings.update(json.loads(args.settings))
    if args.agora_file_scope:
        base_settings["tool_approval_mode"] = "auto"
    _write_settings(settings_path, base_settings)

    os.environ.update(
        AUTH_ENABLED="false", ODYSSEUS_DATA_DIR=str(data), DATABASE_URL="sqlite:///" + (data / "app.db").as_posix(),
        HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", CUDA_VISIBLE_DEVICES="", CHROMADB_HOST="127.0.0.1",
        CHROMADB_PORT="1", HOARD_HUB_URL=args.hub_url or os.environ.get("HOARD_HUB_URL") or "http://127.0.0.1:1",
        HOARD_EVENTS="0", HOARD_NOTIFY_DRY_RUN="1",
        ODYSSEUS_STARTUP_WARMUPS="0", ODYSSEUS_TOOL_INDEX_WARMUP="0", APP_PORT=str(args.port),
    )
    os.environ.setdefault("ODYSSEUS_INTERNAL_TOKEN", uuid.uuid4().hex)
    # Nobody types into a headless run: commands read /dev/null, not the terminal.
    os.environ.setdefault("FAUSTUS_BASH_STDIN_NULL", "1")
    if args.agora_studio and args.hub_url:
        os.environ["FAUSTUS_AGORA_STUDIO_WORKER"] = args.agora_studio
    else:
        os.environ.pop("FAUSTUS_AGORA_STUDIO_WORKER", None)
    # No built-in MCP server by default: each is a process of its own, and the
    # agent's coding tools are native (src/builtin_mcp.py, FAUSTUS_BUILTIN_MCP).
    os.environ.setdefault("FAUSTUS_BUILTIN_MCP", "none")
    sys.path.insert(0, str(APP_ROOT))
    os.chdir(APP_ROOT)

    import src.chroma_client  # noqa: E402

    def _no_vector_store(*_a, **_k):
        raise RuntimeError("the headless agent server has no vector store")

    src.chroma_client.get_chroma_client = _no_vector_store
    if args.agora_file_scope:
        from src import worker_file_scope
        worker_file_scope.configure(json.loads(args.agora_file_scope), app_state_dir=data)

    import app  # noqa: E402
    from core.database import SessionLocal, ModelEndpoint, McpServer  # noqa: E402

    if os.environ.get("FAUSTUS_AGORA_STUDIO_WORKER"):
        from src import skill_library
        from src.owner_identity import DEFAULT_LOCAL_OWNER

        @app.app.middleware("http")
        async def studio_storage_owner(request, call_next):
            # The dedicated listener is single-user. Its turns and installed
            # skills must agree on the owner even without a login cookie.
            request.state.current_user = DEFAULT_LOCAL_OWNER
            return await call_next(request)

        shelf = [row["slug"] for row in skill_library.list_library(DEFAULT_LOCAL_OWNER)
                 if "estudio" in row.get("tags", ())]
        result = skill_library.install(DEFAULT_LOCAL_OWNER, shelf)
        for row in result["results"]:
            if row["status"] not in ("installed", "skipped"):
                print(f"Studio skill {row['slug']}: {row['status']}", file=sys.stderr)

    if args.hub_url:
        # The listener has no person session. Dojo trusts the Hub that launched it.
        app.app.state.dojo_worker_token_file = os.environ.get("HOARD_HUB_TOKEN_FILE", "")
        # This runtime has separate data. Its connector uses the Hub's normal
        # MCP entry point and inherited configuration, including its token file.
        hub_python = os.environ.get("FAUSTUS_AGORA_HUB_PYTHON") or sys.executable
        hub_root = os.environ.get("FAUSTUS_AGORA_HUB_ROOT") or str(APP_ROOT.parent / "Hoards" / "Faustusables" / "Hoard Hub")
        connector_env = {key: os.environ[key] for key in
                         ("HOARD_HUB_URL", "HOARD_HUB_TOKEN_FILE", "HOARD_HUB_DATA_DIR") if os.environ.get(key)}
        connector_env["PYTHONPATH"] = hub_root
        with SessionLocal() as db:
            row = db.query(McpServer).filter(McpServer.id == "agora").first()
            if row is None:
                row = McpServer(id="agora", name="Agora", transport="stdio")
                db.add(row)
            row.command = hub_python
            row.args = json.dumps(["-m", "hoard_link.hub.mcp"])
            row.env = json.dumps(connector_env)
            row.is_enabled = True
            row.inherit_env = True
            db.commit()

    if args.endpoint_url:
        base = args.endpoint_url.rstrip("/")
        if not base.endswith("/v1"):
            base += "/v1"
        models = [args.model] if args.model else []
        with SessionLocal() as db:
            row = db.query(ModelEndpoint).filter(ModelEndpoint.id == "headless").first()
            if row is None:
                row = ModelEndpoint(id="headless", name="Agent endpoint", base_url=base)
                db.add(row)
            row.base_url = base
            row.is_enabled = True
            row.api_key = args.api_key or None
            row.endpoint_kind = "local"
            row.model_refresh_mode = "manual"
            row.supports_tools = True
            row.cached_models = json.dumps(models)
            row.pinned_models = json.dumps(models)
            db.commit()
        updates = {"default_endpoint_id": "headless"}
        if args.model:
            updates["default_model"] = args.model
        _write_settings(settings_path, updates)

    import uvicorn  # noqa: E402

    uvicorn.run(app.app, host="127.0.0.1", port=args.port, lifespan="on", log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
