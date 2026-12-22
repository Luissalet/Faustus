"""
chroma_client.py

Singleton ChromaDB HTTP client.
Connects to a ChromaDB instance running as a standalone service.
"""

import importlib.util
import os
import socket
import logging

logger = logging.getLogger(__name__)

_client = None

# A short connect probe so an unreachable ChromaDB fails fast instead of
# blocking on the OS connection timeout (~30-60s, WinError 10060 on Windows),
# which otherwise stalls app startup. Tunable via CHROMADB_CONNECT_TIMEOUT.
_CONNECT_TIMEOUT = float(os.getenv("CHROMADB_CONNECT_TIMEOUT", "2.0"))


def _port_open(host: str, port: int, timeout: float = None) -> bool:
    """Return True if a TCP connection to host:port succeeds within timeout."""
    try:
        with socket.create_connection((host, port), timeout=timeout or _CONNECT_TIMEOUT):
            return True
    except OSError:
        return False


def get_chroma_client():
    """Get or create the singleton ChromaDB HTTP client.

    Raises RuntimeError with a clear install hint if the `chromadb` package
    is not installed — it's an optional dependency (RAG + memory vectors).
    """
    global _client, _client_addr
    if _client is not None:
        return _client

    if importlib.util.find_spec("chromadb") is None:
        raise RuntimeError(
            "ChromaDB integration is not installed. Install the optional "
            "dependency with: pip install chromadb-client"
        )

    host = os.getenv("CHROMADB_HOST", "localhost")
    port = int(os.getenv("CHROMADB_PORT", "8100"))

    # SEC-04/QA-29: ChromaDB holds and searches user content (memory + RAG
    # vectors); an operator who points CHROMADB_HOST at a remote host is
    # sending that content off-box just like a reranker or embedding
    # endpoint would, so the same privacy policy is consulted first.
    from src.privacy_policy import assert_outbound
    assert_outbound("chroma", f"{host}:{port}")

    if not _port_open(host, port):
        raise RuntimeError(
            f"ChromaDB is not reachable at {host}:{port}. Start the ChromaDB "
            f"service (e.g. `docker compose up chromadb`) or set CHROMADB_HOST / "
            f"CHROMADB_PORT to point at a running instance."
        )

    import chromadb  # with its telemetry it takes a second: only when somebody answers
    client = chromadb.HttpClient(host=host, port=port)

    # Health check before caching — if the port is open but the service isn't
    # healthy yet (e.g. still starting), don't poison the singleton with a dead
    # client; leave _client unset so the next call retries.
    client.heartbeat()
    _client = client
    _client_addr = (host, port)
    logger.info(f"ChromaDB connected: {host}:{port}")
    return _client


def reset_client():
    """Reset the singleton (e.g. after config change)."""
    global _client, _client_addr
    _client = None
    _client_addr = None


# Where the cached client points; set together with `_client`.
_client_addr = None


def server_reachable(timeout: float = 1.0):
    """Is the ChromaDB server behind the cached client still answering?

    None when no client was ever connected (nothing to ask: the stores' own
    flags are the answer). The stores flip their `healthy` flag only when an
    operation fails, so without this a ChromaDB that stops after startup
    (Docker Desktop closed) keeps reading as healthy.
    """
    addr = _client_addr
    if _client is None or addr is None:
        return None
    return _port_open(addr[0], addr[1], timeout=timeout)
