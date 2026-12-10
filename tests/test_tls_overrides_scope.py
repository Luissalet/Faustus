"""Scope tests for src/tls_overrides.

#722 / PR #769 added an opt-in extra CA bundle (LLM_CA_BUNDLE) for
private-CA LLM providers. The whole point is that the override stays
SCOPED — it must extend trust for the intended outbound LLM provider
requests only, and never:

  - touch arbitrary URL fetching (web_fetch, document downloads, generic
    httpx.get from any other module),
  - touch browser-facing TLS (anything our app serves over HTTPS),
  - weaken httpx's process-wide defaults,
  - silently disable certificate verification.

These tests prove that. They enumerate the call sites of `llm_verify()`
in the source tree and assert they match an allowlist; they verify the
override module itself never reaches for the well-known "skip TLS
verification" knobs; and they pin the safe default (verify=True) when
LLM_CA_BUNDLE is unset.

If a future change threads `llm_verify()` into a non-LLM HTTP path, the
first test fails and the contributor either has to justify the new
caller (and add it to ALLOWED_CALLERS with a comment) or revert. That
keeps the security-sensitive helper hard to misuse.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


# Files that legitimately need llm_verify() applied to their outbound
# httpx calls because the URL is an LLM provider's API. Every caller here
# is a discrete LLM HTTP entry point and intentional. Any addition must
# come with its own justification in code review.
ALLOWED_CALLERS = frozenset({
    "src/llm_core.py",          # shared AsyncClient used by stream_llm
    "routes/model_routes.py",   # _probe_endpoint + _ping_endpoint
    # Stateless global inference reaches only the owner-visible configured LLM
    # endpoint, with the same provider CA as normal model inference.
    "routes/global_model_routes.py",
    # Settings → Local models: /api/tags, /api/ps, /api/show, /api/pull … on
    # the same Ollama endpoints model_routes probes — an Ollama behind a TLS
    # reverse proxy with a private CA needs the same bundle here as there.
    "routes/local_models_routes.py",
    # VRAM admission control (L27) probes the same local Ollama endpoints
    # model_routes/local_models_routes talk to (its own /api/ps poll before
    # admitting a load) — the identical private-CA-behind-a-reverse-proxy
    # case, so it needs the same bundle.
    "src/vram_admission.py",
    # "Create a config from what is already running": probes a llama.cpp
    # server's own /props on a given port so the owner does not retype what
    # the running server already knows (engines.discover_from_port). Same
    # engine, same reverse proxy, same private CA as model_routes' probe --
    # read-only, and it creates nothing (22-09-2026).
    "src/engines.py",
    # The runner providers' JSON reads (runner_providers._get_json) against
    # those same local engine endpoints. Identical case (22-09-2026).
    "src/runner_providers.py",
    # The swarm's read of a llama-server's own /slots and /props to size how
    # many calls it can run at once (swarm/capacity._get_json): the same
    # local engine endpoints, read-only (25-09-2026).
    "src/swarm/capacity.py",
    # Typed decisions post a chat completion to the configured model
    # endpoint (typed_decision._post): an LLM provider call like
    # llm_core's, with the same private CA when that endpoint sits behind
    # a TLS reverse proxy (23-09-2026).
    "src/typed_decision.py",
    # The training inventory reads model status from configured LLM provider endpoints.
    "src/dojo/runner.py",
})


#: Folders that hold no project code: a virtualenv inside the checkout (the
#: Windows install keeps `venv/` there) made a whole-tree `rglob` read tens
#: of thousands of third-party files and time out.
_SKIP_DIRS = {".git", "venv", ".venv", "env", "node_modules", "__pycache__", "data",
              "logs", ".claude", "worktrees", "dist", "build", ".mypy_cache", ".pytest_cache"}


def _repo_python_files():
    import os as _os
    for root, dirs, files in _os.walk(REPO):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS and not d.startswith(".")]
        for name in files:
            if name.endswith(".py"):
                yield Path(root) / name


def _grep_files(pattern: str) -> set[str]:
    """Return the set of repo-relative .py file paths whose body matches
    `pattern`. Skips tests, the override module itself, and worktree
    scratch dirs."""
    rx = re.compile(pattern)
    hits: set[str] = set()
    for path in _repo_python_files():
        rel = path.relative_to(REPO).as_posix()
        if rel.startswith("tests/"):
            continue
        if rel == "src/tls_overrides.py":  # definition site, not a caller
            continue
        if rel.startswith(".claude/") or "/.claude/" in rel:
            continue
        try:
            body = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if rx.search(body):
            hits.add(rel)
    return hits


def test_llm_verify_only_used_in_allowlisted_files():
    """llm_verify() must only be consumed by the LLM provider HTTP path.

    The extra CA bundle is scoped to the two known LLM HTTP entry points.
    If a future PR threads llm_verify() into web_fetch, search providers,
    embeddings, gallery downloads, webhook delivery, or any other
    arbitrary-URL caller, that's a scope expansion and a security review.
    Adding a file to ALLOWED_CALLERS requires a written justification.
    """
    callers = _grep_files(r"\bllm_verify\s*\(")
    unexpected = callers - ALLOWED_CALLERS
    missing = ALLOWED_CALLERS - callers
    assert not unexpected, (
        f"llm_verify() called from unexpected file(s): {sorted(unexpected)}. "
        f"Expected scope: {sorted(ALLOWED_CALLERS)}. If the new caller is an "
        "LLM provider HTTP entry point, add it to ALLOWED_CALLERS with a "
        "comment; if it's not, do not thread the extra CA bundle into it."
    )
    assert not missing, (
        f"llm_verify() no longer called from {sorted(missing)} — the "
        "extra CA bundle integration regressed or the allowlist is stale."
    )


def test_tls_overrides_does_not_weaken_global_tls():
    """src/tls_overrides must never reach for a TLS-weakening knob.

    Several common ways to silently weaken TLS in Python:
      - ssl._create_default_https_context = ssl._create_unverified_context
      - ssl._create_unverified_context (used as a default)
      - urllib3.disable_warnings(...)
      - httpx.AsyncClient(verify=False) (anywhere — must stay verify=True
        or an SSLContext)
      - requests.packages.urllib3.disable_warnings(...)

    The override module must only EXTEND trust by loading an additional
    bundle into an ssl.SSLContext built on top of the system default. It
    must never silently disable verification.
    """
    body = (REPO / "src" / "tls_overrides.py").read_text(encoding="utf-8")
    forbidden = [
        r"_create_default_https_context\s*=",
        r"_create_unverified_context",
        r"disable_warnings",
        r"verify\s*=\s*False",
    ]
    for pat in forbidden:
        assert not re.search(pat, body), (
            f"src/tls_overrides.py contains forbidden pattern {pat!r}. "
            "The extra CA bundle must only ADD trust, never weaken it."
        )


def test_llm_verify_default_is_true_when_env_unset():
    """When LLM_CA_BUNDLE is unset, llm_verify() must return True so httpx
    falls through to its built-in trust store. This is the safe default —
    operators have to opt in to get any change at all."""
    os.environ.pop("LLM_CA_BUNDLE", None)
    import importlib

    import src.tls_overrides as mod
    importlib.reload(mod)
    assert mod.llm_verify() is True, (
        f"Default llm_verify() must be True (httpx built-in trust store); "
        f"got {mod.llm_verify()!r}. An accidental non-True default would "
        "turn an opt-in extension into a process-wide change."
    )


def test_llm_verify_falls_back_to_true_for_missing_bundle_file():
    """Pointing LLM_CA_BUNDLE at a non-existent path must NOT raise and
    must fall back to verify=True (system trust). A misconfigured env var
    on a deploy box should never produce a silently TLS-disabled process."""
    os.environ["LLM_CA_BUNDLE"] = "/nonexistent/path/extra-roots.pem"
    try:
        import importlib

        import src.tls_overrides as mod
        importlib.reload(mod)
        assert mod.llm_verify() is True
    finally:
        os.environ.pop("LLM_CA_BUNDLE", None)
