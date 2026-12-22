"""On-demand tool catalog for the agent (FAUSTUS).

Tool-RAG already picks a relevant subset instead of dumping every schema into
the prompt. Domain floors still inflate that subset — a coding turn with a
bound workspace plus an incidental "email" word used to ship 40–50 native
schemas. Dropping those extras would hide them; keeping them all burns the
window.

This module is the third path: a small always-on helper (`lookup_tools`) that
searches the same index the retriever uses, plus a compact catalog of the
tools this turn can run but whose full schemas were not loaded. Availability
stays the same — the names are in the prompt and remain executable — while
native function-call schemas shrink to the hot set.

Never removes a selected tool from the executable set. Partitioning only
decides which names get a full schema this round.
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

logger = logging.getLogger(__name__)

LOOKUP_TOOL = "lookup_tools"
_MAX_RETURN = 12
_DEFAULT_K = 8
#: How many of the working app's own matches lead a lookup from its panel.
_ORIGIN_FIRST = 4
_ONE_LINER_LIMIT = 160
_CATALOG_LIMIT = 80
_ELLIPSIS = "…"

#: How a listed tool is used, by transport: as text, through native calls, and
#: through native calls with a tool list that does not grow (src/late_tools.py).
CATALOG_INTRO = (
    "These tools are available this turn, but their full schemas are not loaded "
    f"(to save context). Call them with a fenced block, or call `{LOOKUP_TOOL}` "
    "with `query` or `names` to load native schemas for the next round:")
NATIVE_CATALOG_INTRO = (
    f"These tools are available this turn, but their schemas are not loaded. Call `{LOOKUP_TOOL}` with "
    "`names` (or a `query`) and you can call them in the next step:")
LATE_CATALOG_INTRO = (
    f"These tools are available too. Call `{LOOKUP_TOOL}` with `names` (or a `query`) to read the definition of "
    "the one you need, then run it with `use_tool`:")
READY_HINT = (
    "These tools are callable this turn. Use their function names and arguments. "
    "Native function schemas load on the next round.")

_DETAIL_SCHEMA = "schema"
_DETAIL_CATALOG = "catalog"


def one_liner(name: str, text: str = "") -> str:
    """First sentence of a tool description, clipped for a catalog row."""
    raw = (text or "").strip()
    if not raw:
        raw = _description_for(name)
    if not raw:
        return name
    cut = raw.split("\n", 1)[0].strip()
    dot = cut.find(". ")
    if 24 <= dot <= _ONE_LINER_LIMIT:
        cut = cut[: dot + 1]
    if len(cut) > _ONE_LINER_LIMIT:
        cut = cut[: _ONE_LINER_LIMIT].rstrip() + _ELLIPSIS
    return cut


def _description_for(name: str) -> str:
    try:
        from src.tool_index import BUILTIN_TOOL_DESCRIPTIONS
        text = BUILTIN_TOOL_DESCRIPTIONS.get(name) or ""
        if text:
            return str(text)
    except Exception:
        logger.debug("tool catalog: builtin description lookup failed for %s", name, exc_info=True)
    schema = schema_for(name)
    if schema:
        fn = schema.get("function") if isinstance(schema.get("function"), dict) else schema
        return str((fn or {}).get("description") or "")
    return ""


def schema_for(name: str) -> Optional[Dict[str, Any]]:
    """OpenAI-style function schema for a built-in or currently-connected MCP tool."""
    if not name:
        return None
    from src.mcp_family import catalog_name
    name = catalog_name(name)
    try:
        from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
        for entry in FUNCTION_TOOL_SCHEMAS:
            fn = entry.get("function") if isinstance(entry, dict) else None
            if isinstance(fn, dict) and fn.get("name") == name:
                return entry
    except Exception:
        logger.debug("tool catalog: native schema lookup failed for %s", name, exc_info=True)
    try:
        from src.tool_utils import get_mcp_manager
        mcp = get_mcp_manager()
        if mcp and hasattr(mcp, "get_all_openai_schemas"):
            for entry in mcp.get_all_openai_schemas({}) or []:
                fn = entry.get("function") if isinstance(entry, dict) else None
                if isinstance(fn, dict) and fn.get("name") == name:
                    return entry
    except Exception:
        logger.debug("tool catalog: MCP schema lookup failed for %s", name, exc_info=True)
    return None


def connected_mcp_tool_names() -> List[str]:
    """Qualified names (`mcp__<server>__<tool>`) of every connected MCP tool."""
    try:
        from src.tool_utils import get_mcp_manager
        mcp = get_mcp_manager()
        if mcp and hasattr(mcp, "get_all_openai_schemas"):
            out: List[str] = []
            for entry in mcp.get_all_openai_schemas({}) or []:
                fn = entry.get("function") if isinstance(entry, dict) else None
                name = str((fn or {}).get("name") or "")
                if name.startswith("mcp__"):
                    out.append(name)
            return out
    except Exception:
        logger.debug("tool catalog: MCP tool listing failed", exc_info=True)
    return []


def resolve_bare_name(name: str) -> List[str]:
    """The catalog names a bare tool name stands for.

    A plugin's tools reach the model as `mcp__<server>__<tool>`, but a skill,
    a doc or the user says `screen_activity`. Passed through as written, the
    bare name came back as a stub with no schema and a `promote` of a tool
    that does not exist — seen live: a 27B spent seven `lookup_tools` rounds
    (one per app, ~150 s) finding names a single call had already asked for.
    A name that is a real built-in or qualified tool is returned as is; a
    bare name that matches the tail of one or more connected MCP tools maps
    to those; anything else is passed through unchanged, as before."""
    from src.mcp_family import catalog_name
    bare = catalog_name(str(name or "").strip())
    if not bare:
        return []
    if bare.startswith("mcp__") or schema_for(bare) is not None:
        return [bare]
    suffix = f"__{bare}"
    matches = [n for n in connected_mcp_tool_names() if n.endswith(suffix)]
    return matches or [bare]


def _servers_of(names: Iterable[str]) -> Set[str]:
    return {n.split("__")[1] for n in map(str, names or ()) if n.startswith("mcp__") and n.count("__") >= 2}


def _nearest(choices: Sequence[str], in_hand: Sequence[Iterable[str]]) -> List[str]:
    """Of the tools of several connectors with one short name, that of the only connector the turn works with, or nothing.
    ``in_hand``: the tools the turn has called and, after them, the ones it has in front of it."""
    for names in in_hand or ():
        servers = _servers_of(names)
        same = [name for name in choices if _servers_of([name]) & servers]
        if same:
            return same if len(same) == 1 else []
    return []


def _with_companions(names: Sequence[str], permitted: Callable[[str], bool]) -> List[str]:
    """``names`` and, after them, the tools the same work needs in that app: who opens a proposal also adds to it and hands
    it over, and asking for each one apart costs a round of the model."""
    from src.app_topics import FIRST, SHARED
    out = list(names)
    connected: Optional[Set[str]] = None
    for name in names:
        prefix, _sep, short = name.rpartition("__")
        for subject in SHARED if prefix.startswith("mcp__") else ():
            if short not in FIRST.get(subject, ()):
                continue
            if connected is None:
                connected = set(connected_mcp_tool_names())
            out.extend(full for other in FIRST[subject]
                       if (full := f"{prefix}__{other}") in connected and full not in out and permitted(full))
    return out


def _app_label(name: str) -> str:
    """Which app a connector tool belongs to, as its description says it."""
    fn = (schema_for(name) or {}).get("function") or {}
    said = re.match(r"^\[MCP:([^\]]+)\]", str(fn.get("description") or ""), re.IGNORECASE)
    return said.group(1).split("(", 1)[0].strip() if said else ""


def catalog_entry(name: str, *, detail: str = _DETAIL_CATALOG) -> Dict[str, Any]:
    entry: Dict[str, Any] = {"name": name, "summary": one_liner(name)}
    if detail == _DETAIL_SCHEMA:
        schema = schema_for(name)
        if schema is not None:
            entry["schema"] = schema
    return entry


def partition_offer(
    relevant: Optional[Iterable[str]],
    *,
    hot_seed: Optional[Iterable[str]] = None,
    enabled: bool = True,
) -> Tuple[Set[str], Set[str]]:
    """Split the selected set into native-schema (hot) vs catalog (deferred).

    ``hot_seed`` is what retrieval / floors / named / forced already chose.
    Domain-map expansions beyond that seed stay executable but lose their
    full schema until ``lookup_tools`` promotes them. The helper itself is
    always hot.
    """
    selected = {str(n) for n in (relevant or ()) if n}
    selected.add(LOOKUP_TOOL)
    if not enabled or not selected:
        return selected, set()
    hot = {str(n) for n in (hot_seed or ()) if n}
    hot.add(LOOKUP_TOOL)
    hot &= selected
    deferred = selected - hot
    return hot, deferred


def compact_catalog_block(
    names: Iterable[str],
    *,
    disabled: Optional[Iterable[str]] = None,
    limit: int = _CATALOG_LIMIT,
) -> str:
    """Prompt section listing deferred tools as one-liners. Empty string if none."""
    blocked = {str(n) for n in (disabled or ()) if n}
    rows = []
    skipped = 0
    for name in sorted({str(n) for n in names if n}):
        if name == LOOKUP_TOOL or name in blocked:
            continue
        if len(rows) >= limit:
            skipped += 1
            continue
        rows.append(f"- `{name}` — {one_liner(name)}")
    if not rows:
        return ""
    extra = f"\n- …and {skipped} more. Call `{LOOKUP_TOOL}` with a query to search them." if skipped else ""
    return (
        "## More tools (catalog)\n" + CATALOG_INTRO + "\n"
        + "\n".join(rows)
        + extra
    )


def _keyword_hits(query: str) -> List[str]:
    """Tools a keyword hint names for ``query``, best first.

    The hint values are sets, and the caller truncates to ``k``: taken in
    iteration order, which of the thirteen email tools made the cut for
    "send an email to Alex" changed from one interpreter to the next (string
    hashing is salted per process), so `send_email` was in the list on some
    runs and not on others. Ranked instead: a tool whose own name repeats
    more of the query's words comes first ("send" + "email" → `send_email`),
    then the order of the hint groups, then the name.
    """
    if not query.strip():
        return []
    try:
        from src.tool_index import ToolIndex
        ql = query.lower()
        # Words of three letters or more: "to" would otherwise tie
        # `reply_to_email` with `send_email` for "send an email to Alex".
        words = {w for w in re.findall(r"[a-z0-9]+", ql) if len(w) >= 3}
        rank: Dict[str, tuple] = {}
        for group, (keywords, tools) in enumerate(ToolIndex._KEYWORD_HINTS.items()):
            if any(re.search(rf"\b{re.escape(kw)}\b", ql) for kw in keywords):
                for name in tools:
                    if name not in rank:
                        overlap = len(words & set(name.lower().split("_")))
                        rank[name] = (-overlap, group, name)
        return sorted(rank, key=rank.__getitem__)
    except Exception:
        logger.debug("tool catalog: keyword hints unavailable", exc_info=True)
        return []


_GENERIC_MCP_LABEL_WORDS = {
    "mcp", "server", "servers", "servidor", "servidores", "local", "tool", "tools",
    "sesion", "session", "sessions", "juego", "game", "games", "plugin", "connector", "conector",
    "aislado", "aislada", "aislados", "aisladas", "test", "tests", "prueba", "pruebas",
    "isolated", "instancia", "instance", "library", "biblioteca",
}


#: Family apps whose name is an ordinary word: "the writer" is not the app.
_ORDINARY_APP_WORDS = {"people", "writer", "silver", "ledger"}


def _app_words(label: str) -> Set[str]:
    """The words of a label a request has to contain. "Kafka's Hoard" answers
    to "Kafka": nobody says the whole name."""
    words = _label_tokens(label) - _GENERIC_MCP_LABEL_WORDS
    name = words - {"s", "hoard"}
    return name if {"s", "hoard"} <= words and name and not name & _ORDINARY_APP_WORDS else words


def _label_tokens(value: str) -> Set[str]:
    """Normalize label/operation words while preserving branded camel case."""
    folded = "".join(ch for ch in unicodedata.normalize("NFKD", str(value or "").casefold()) if not unicodedata.combining(ch))
    tokens = set(re.findall(r"[a-z0-9]+", folded))
    # Spanish/English plurals should match the same label operation term.
    normalized = {token[:-2] if token.endswith("es") and len(token) > 5 else token for token in tokens}
    if "sesion" in normalized:
        normalized.remove("sesion")
        normalized.add("session")
    return normalized


def _explicit_mcp_hits(query: str) -> List[str]:
    """Find and rank live MCP tools when the query names their schema label.

    The server identity comes from the real ``[MCP:<label>]`` schema prefix,
    rather than guessing from qualified ids or generic session/server words.
    """
    q_tokens = _label_tokens(query)
    if not q_tokens:
        return []
    try:
        from src.tool_utils import get_mcp_manager
        manager = get_mcp_manager()
        schemas = manager.get_all_openai_schemas({}) if manager and hasattr(manager, "get_all_openai_schemas") else []
    except Exception:
        logger.debug("tool catalog: explicit MCP label lookup failed", exc_info=True)
        return []

    try:
        formerly = {name: [label for _, label in rows] for name, rows in manager.alias_book().former.items()
                    if not name.startswith("mcp__family__")} if hasattr(manager, "alias_book") else {}
    except Exception:  # noqa: BLE001 - old labels are an extra
        formerly = {}
    targeted: List[Tuple[int, int, str]] = []
    for entry in schemas or []:
        fn = entry.get("function") if isinstance(entry, dict) else None
        name = str((fn or {}).get("name") or "")
        description = str((fn or {}).get("description") or "")
        if not name.startswith("mcp__"):
            continue
        prefix = re.match(r"^\[MCP:([^\]]+)\]", description, re.IGNORECASE)
        if not prefix:
            continue
        # A tool also answers to the apps it used to belong to: somebody who
        # asks for Borges means the library Writer now carries.
        labels = [prefix.group(1).split("(", 1)[0].strip(), *formerly.get(name, ())]
        # Requiring a distinctive label token prevents "local", "server" or
        # "sessions" alone from turning a generic task into an MCP pin.
        label_words = next((words for words in (_app_words(x) for x in labels)
                            if words and words.issubset(q_tokens)), None)
        if not label_words:
            continue
        tool_name = name.rsplit("__", 1)[-1]
        body = description[prefix.end():]
        operation_words = _label_tokens(f"{tool_name.replace('_', ' ')} {body}")
        operation_query = q_tokens - label_words - (_GENERIC_MCP_LABEL_WORDS - {"sesion", "session"})
        overlap = len(operation_query & operation_words)
        name_words = _label_tokens(tool_name.replace("_", " "))
        if "log" in name_words:
            name_words.update({"registrar", "register"})
        if "get" in name_words:
            name_words.update({"ficha", "consultar", "ver"})
        if "sessions" in name_words or "session" in name_words:
            name_words.update({"historial", "history"})
        name_overlap = len(operation_query & name_words)
        targeted.append((-name_overlap, -overlap, name))
    return [name for _, _, name in sorted(targeted)]


_WORD = re.compile(r"[A-Za-z]+|[^A-Za-z]+")


def _stemmed(text: str) -> str:
    """Light English stemming for the lexical lane, so "replace" finds "replacing"/"REPLACES" and "write" finds
    "writing": one inflection (-ing, -ed, -es, -s) and a final -e are dropped from words long enough to keep a stem."""
    out = []
    for part in _WORD.findall(str(text or "")):
        word = part.lower()
        if not word.isalpha() or len(word) < 5:
            out.append(word)
            continue
        for suffix in ("ing", "ed", "es", "s"):
            if word.endswith(suffix) and len(word) - len(suffix) >= 4:
                word = word[: -len(suffix)]
                break
        if word.endswith("e") and len(word) > 4:
            word = word[:-1]
        out.append(word)
    return "".join(out)


def _offline_mcp_hits(query: str, stem: bool = False) -> List[str]:
    """Rank the live plugin descriptions without constructing an embedder.

    A disconnected embedding service must not make a connected MCP tool
    disappear. The caller applies the normal permission filter and cap.
    """
    if not (_label_tokens(query) - _GENERIC_MCP_LABEL_WORDS):
        return []
    try:
        from src.tool_utils import get_mcp_manager
        from src.two_tier_search import bm25_scores
        manager = get_mcp_manager()
        schemas = manager.get_all_openai_schemas({}) if manager and hasattr(manager, "get_all_openai_schemas") else []
        docs = []
        for entry in schemas or []:
            fn = entry.get("function") if isinstance(entry, dict) else None
            name = str((fn or {}).get("name") or "")
            if name.startswith("mcp__"):
                text = f"{name.rsplit('__', 1)[-1].replace('_', ' ')} {(fn or {}).get('description') or ''}"
                docs.append((name, _stemmed(text) if stem else text))
        scores = bm25_scores(_stemmed(query) if stem else query, docs)
        return [name for name, score in sorted(scores.items(), key=lambda row: (-row[1], row[0])) if score > 0]
    except Exception:
        logger.debug("tool catalog: offline MCP search failed", exc_info=True)
        return []


def search_catalog(
    query: str = "",
    names: Optional[Sequence[str]] = None,
    *,
    k: int = _DEFAULT_K,
    disabled: Optional[Iterable[str]] = None,
    admin: bool = True,
    candidate_filter: Optional[Callable[[str], bool]] = None,
    offline_mcp_limit: Optional[int] = None,
    lexical_stem: bool = False,
) -> List[str]:
    """Ranked tool names for a natural-language query and/or exact names.

    ``lexical_stem`` matches inflections in the MCP lexical lane (used for the working app's own tools)."""
    blocked = {str(n) for n in (disabled or ()) if n}
    wanted = [str(n).strip() for n in (names or ()) if str(n).strip()]
    ordered: List[str] = []
    seen: Set[str] = set()

    def _add(name: str) -> None:
        if not name or name in seen or name in blocked:
            return
        if name != LOOKUP_TOOL and not admin and _non_admin_blocked(name):
            return
        if candidate_filter is not None and not candidate_filter(name):
            return
        if _code_only(name):
            return
        seen.add(name)
        ordered.append(name)

    for name in wanted:
        for resolved in resolve_bare_name(name):
            _add(resolved)

    q = (query or "").strip()
    retrieval_index: Any = None
    if q:
        retrieved: List[str] = []
        try:
            from src.tool_index import get_tool_index
            idx = get_tool_index()
            if idx is not None:
                supports_filter = False
                if candidate_filter is not None:
                    import inspect
                    try:
                        supports_filter = "candidate_filter" in inspect.signature(idx.retrieve).parameters
                    except (TypeError, ValueError):
                        pass  # Older index adapters retain their existing contract.
                options = {"candidate_filter": candidate_filter} if candidate_filter is not None and supports_filter else {}
                # An adapter that cannot filter is asked for exactly `k`
                # (its cutoff stays explicit); what the filter leaves short is
                # completed below from the permitted pool.
                retrieved = list(idx.retrieve(q, k=max(k, 1), **options))
                retrieval_index = idx
        except Exception:
            logger.debug("tool catalog: index retrieve failed", exc_info=True)
        # The embedding index can outlive a connector (a failed delete, a
        # server that renamed its tools); only names a live server offers
        # right now are callable, so nothing else is ever proposed.
        live_mcp: Optional[Set[str]] = None

        def _callable(name: str) -> bool:
            nonlocal live_mcp
            if not name.startswith("mcp__"):
                return True
            if live_mcp is None:
                live_mcp = set(connected_mcp_tool_names())
            return name in live_mcp

        # An explicit server name in the real schema is stronger intent than
        # broad keyword hints (for example, "sessions" matching task tools).
        for name in _explicit_mcp_hits(q):
            if _callable(name):
                _add(name)
        for name in _keyword_hits(q):
            if _callable(name):
                _add(name)
        # Semantic retrieval can be healthy while its top-k contains only
        # stale or unrelated built-ins. Always merge live MCP lexical matches
        # ahead of that list; the lexical lane returns only descriptions that
        # match the query, and _add still applies permissions and category.
        offline_mcp = _offline_mcp_hits(q, stem=lexical_stem)
        # Keep the lexical MCP lane complementary to native search rather
        # than letting a large connected catalog crowd built-ins out.
        offline_budget = (
            max(int(offline_mcp_limit), 1) if offline_mcp_limit is not None
            else min(max(int(k or _DEFAULT_K) // 2, 1), 4)
        )
        offline_added = 0
        for name in offline_mcp:
            if offline_added >= offline_budget:
                break
            if not _callable(name):
                continue
            before = len(ordered)
            _add(name)
            if len(ordered) > before:
                offline_added += 1
        for name in retrieved:
            if _callable(name):
                _add(name)
        if (retrieval_index is not None and candidate_filter is not None and len(ordered) < k
                and _completion_on()):
            # The permitted pool is reachable past the vector lane's 256-row
            # window: the lexical lane scans the whole corpus under the filter.
            try:
                for name in retrieval_index.lexical_retrieve(q, k=max(k, 1), candidate_filter=candidate_filter):
                    if _callable(name):
                        _add(name)
            except Exception:
                logger.debug("tool catalog: permitted-pool completion failed", exc_info=True)
        if not retrieved:
            from src.tool_index import BUILTIN_TOOL_DESCRIPTIONS
            for name in _keyword_fallback_order(q, BUILTIN_TOOL_DESCRIPTIONS):
                _add(name)

    if q and len(ordered) > 1:
        ordered = _break_lexical_tie(q, ordered, candidate_filter)

    return ordered[: max(1, min(int(k or _DEFAULT_K), _MAX_RETURN))]


def _keyword_fallback_order(query: str, descriptions: Mapping[str, str]) -> List[str]:
    """Last resort when no index is loaded: built-ins whose name or description share words with the query, the
    ones sharing the most words first (a word in the tool's name counts double), ties in catalogue order."""
    needle = query.lower()
    toks = [t for t in re.findall(r"\w+", needle) if len(t) > 3]
    scored: List[Tuple[int, int, str]] = []
    for pos, (name, desc) in enumerate(descriptions.items()):
        hay = f"{name} {desc}".lower()
        score = sum(1 for t in toks if t in hay) + sum(1 for t in toks if t in name.lower())
        if needle in hay:
            score += 2
        if score:
            scored.append((-score, pos, name))
    scored.sort()
    return [n for _, _, n in scored]


def _completion_on() -> bool:
    try:
        from src.chat_mode import get_setting  # pinned per chat while its turn runs
        return bool(get_setting("agent_tool_exposure", True))
    except Exception:
        return False


def _code_only(name: str) -> bool:
    try:
        from src.tool_exposure import code_only_names
        return bool(code_only_names([name]))
    except Exception:
        return False


def _break_lexical_tie(query: str, ordered: List[str],
                       candidate_filter: Optional[Callable[[str], bool]]) -> List[str]:
    """When the top three lexical scores tie, let a typed decision pick which
    tied tool is offered first (``typed_decision_tool_tie``, off by default).
    Only reorders; never adds or removes a tool. Any failure keeps the order."""
    try:
        from src import decision_forks
        if not decision_forks.fork_enabled(decision_forks.FORK_TOOL_TIE):
            return ordered
        from src.tool_index import get_tool_index, BUILTIN_TOOL_DESCRIPTIONS
        idx = get_tool_index()
        if idx is None or not hasattr(idx, "lexical_scores"):
            return ordered
        scored = idx.lexical_scores(query, k=3, candidate_filter=candidate_filter)
        tied = [n for n in decision_forks.tie_group(scored) if n in ordered]
        if len(tied) < 2:
            return ordered
        chosen = decision_forks.choose_first_sync(query, tied, BUILTIN_TOOL_DESCRIPTIONS)
        return decision_forks.apply_tie_choice(ordered, tied, chosen)
    except Exception:  # noqa: BLE001
        logger.debug("tool catalog: tie fork failed", exc_info=True)
        return ordered


def _non_admin_blocked(name: str) -> bool:
    try:
        from src.tool_security import NON_ADMIN_BLOCKED_TOOLS
        return name in NON_ADMIN_BLOCKED_TOOLS
    except Exception:
        return False


def suggest_close_matches(typo: str, pool: Iterable[str], *, n: int = 6) -> List[str]:
    """Close names from the catalog, not just the schemas already sent."""
    import difflib
    names = [str(x) for x in pool if x]
    if not typo or not names:
        return []
    close = list(difflib.get_close_matches(typo, names, n=n, cutoff=0.5))
    lower = typo.lower()
    close.extend(x for x in names if lower in x.lower() and x not in close)
    return list(dict.fromkeys(close))[:n]


# ── Categories (radar #319) ───────────────────────────────────────────────
# A hierarchical view of the catalog: `lookup_tools {}` or
# `{"categories": true}` lists the groups with a count and a few names, and
# `{"category": "email"}` lists that group. The groups are the agent's own
# domains (src/agent_loop._DOMAIN_TOOL_MAP), the git_* and board_* families
# and one group per connected MCP server (`mcp:<server>`), so a new plugin
# adds one line to the listing instead of its whole catalog.
_CATEGORY_LIST_LIMIT = 40


def _known_builtin(name: str) -> bool:
    try:
        from src.tool_index import BUILTIN_TOOL_DESCRIPTIONS
        if name in BUILTIN_TOOL_DESCRIPTIONS:
            return True
    except Exception:
        pass
    return schema_for(name) is not None


def tool_categories() -> Dict[str, List[str]]:
    groups: Dict[str, Set[str]] = {}
    try:
        from src.agent_loop import _DOMAIN_TOOL_MAP
        for domain, names in _DOMAIN_TOOL_MAP.items():
            groups.setdefault(domain, set()).update(names)
    except Exception:
        logger.debug("tool catalog: domain map unavailable", exc_info=True)
    try:
        from src.tool_index import BUILTIN_TOOL_DESCRIPTIONS
        for name in BUILTIN_TOOL_DESCRIPTIONS:
            if name.startswith("git_"):
                groups.setdefault("git", set()).add(name)
            elif name.startswith("board_"):
                groups.setdefault("project_board", set()).add(name)
    except Exception:
        pass
    out: Dict[str, List[str]] = {}
    for domain, names in groups.items():
        real = sorted(n for n in names if _known_builtin(n))
        if real:
            out[domain] = real
    for name in connected_mcp_tool_names():
        parts = name.split("__")
        if len(parts) >= 3:
            out.setdefault(f"mcp:{parts[1]}", []).append(name)
    return {k: sorted(v) for k, v in sorted(out.items())}


def _current_category(category: Any) -> str:
    """A category as asked, with the connector of a folded app replaced by the
    one that answers for it."""
    wanted = str(category or "").strip().lower()
    if wanted.startswith("mcp:"):
        from src.mcp_family import host_server
        return "mcp:" + host_server(wanted[4:])
    return wanted


def serve_categories(*, category: str = "", disabled: Optional[Iterable[str]] = None,
                     admin: bool = True, tool_policy: Any = None) -> Dict[str, Any]:
    from src.tool_discovery import is_permitted
    blocked = tuple(disabled or ())

    def _usable(n: str) -> bool:
        return is_permitted(n, disabled_tools=blocked, tool_policy=tool_policy, admin=admin)

    cats = {k: [n for n in v if _usable(n)] for k, v in tool_categories().items()}
    cats = {k: v for k, v in cats.items() if v}
    wanted = _current_category(category)
    if not wanted:
        return {
            "categories": [
                {"name": k, "count": len(v), "examples": v[:4]} for k, v in cats.items()
            ],
            "promote": [],
            "detail": "categories",
            "hint": 'Pick one with {"category": "<name>"}, or search with {"query": "..."}.',
        }
    if wanted == "mcp":
        servers = [
            {"name": key, "count": len(values), "examples": values[:4]}
            for key, values in sorted(cats.items()) if key.startswith("mcp:") and values
        ]
        # Include a bounded catalog across connected servers. The per-server
        # summaries retain the complete usable counts beyond this tool cap.
        catalog_names = sorted({name for key, values in cats.items() if key.startswith("mcp:") for name in values})
        names = catalog_names[:_CATEGORY_LIST_LIMIT]
        tools = [catalog_entry(name, detail=_DETAIL_CATALOG) for name in names]
        return {
            "category": "mcp",
            "servers": servers,
            "tools": tools,
            "promote": [tool["name"] for tool in tools],
            "detail": _DETAIL_CATALOG,
            "more": max(0, len(catalog_names) - len(names)),
            "hint": "Connected MCP server catalog. Choose a server category or search for a tool.",
        }
    key = wanted if wanted in cats else next(
        (k for k in cats if k.lower() == wanted or k.lower() == f"mcp:{wanted}"), "")
    if not key:
        return {
            "tools": [], "promote": [], "detail": _DETAIL_CATALOG,
            "hint": f"No category {category!r}. Known: " + ", ".join(cats),
        }
    names = cats[key][:_CATEGORY_LIST_LIMIT]
    tools = [catalog_entry(n, detail=_DETAIL_CATALOG) for n in names]
    return {
        "category": key,
        "tools": tools,
        "promote": [t["name"] for t in tools],
        "detail": _DETAIL_CATALOG,
        "more": max(0, len(cats[key]) - len(names)),
        "hint": "These tools are callable this turn; ask for {\"names\": [...], \"detail\": \"schema\"} to see arguments.",
    }


def serve(
    *,
    query: str = "",
    names: Optional[Sequence[str]] = None,
    detail: str = "",
    k: int = _DEFAULT_K,
    disabled: Optional[Iterable[str]] = None,
    admin: bool = True,
    tool_policy: Any = None,
    category: str = "",
    prefer_server: str = "",
    in_hand: Sequence[Iterable[str]] = (),
) -> Dict[str, Any]:
    """Search/index result the model can act on. Never executes the listed tools.

    ``prefer_server``: the MCP server of the app the user is working in (a Hoard
    panel turn). Its best matches are listed first, so "rename this" finds that
    app's tool before same-named tools of other apps or built-ins."""
    disabled = tuple(disabled or ())
    mode = (detail or "").strip().lower()
    if mode not in (_DETAIL_SCHEMA, _DETAIL_CATALOG):
        mode = _DETAIL_SCHEMA if names else _DETAIL_CATALOG
        if query and not names:
            mode = _DETAIL_SCHEMA
    from src.tool_discovery import is_permitted
    wanted_category = _current_category(category)

    def _in_category(name: str) -> bool:
        if wanted_category == "mcp":
            return name.startswith("mcp__")
        if not wanted_category.startswith("mcp:"):
            return True
        server = wanted_category[4:]
        return bool(server) and name.startswith(f"mcp__{server}__")

    # A short connector name is useful, but two permitted providers with the
    # same name are not an exact lookup. Return choices without silently
    # promoting whichever happens to appear first in the manager's listing.
    exact_names = []
    ambiguous = []
    for requested in names or []:
        choices = [n for n in resolve_bare_name(requested) if _in_category(n) and is_permitted(
            n, disabled_tools=disabled, tool_policy=tool_policy, admin=admin)]
        if not str(requested).startswith("mcp__") and len(choices) > 1:
            near = _nearest(choices, in_hand)
            if near:
                exact_names.extend(near)
                continue
            ambiguous.append({"requested": str(requested), "choices": sorted(set(choices)),
                              "apps": {n: label for n in sorted(set(choices))[:_CATEGORY_LIST_LIMIT] if (label := _app_label(n))}})
        else:
            exact_names.extend(choices)

    asked = len(exact_names)
    exact_names = _with_companions(exact_names, lambda n: is_permitted(
        n, disabled_tools=disabled, tool_policy=tool_policy, admin=admin))
    # Whoever names a tool that exists wants that one: filling up with what reads like the query costs thousands of tokens.
    found = search_catalog(
        "" if exact_names and not ambiguous else query, exact_names, k=int(k or _DEFAULT_K) + len(exact_names) - asked, disabled=disabled, admin=admin,
        candidate_filter=lambda name: _in_category(name) and is_permitted(
            name, disabled_tools=disabled, tool_policy=tool_policy, admin=admin,
        ),
        offline_mcp_limit=(max(1, min(int(k or _DEFAULT_K), _MAX_RETURN))
                           if wanted_category == "mcp" or wanted_category.startswith("mcp:") else None),
    )
    preferred = str(prefer_server or "").strip()
    if preferred and query and not wanted_category and not names:
        prefix = f"mcp__{preferred}__"
        own_k = max(1, min(int(k or _DEFAULT_K), _ORIGIN_FIRST))
        own = search_catalog(
            query, [], k=own_k, disabled=disabled, admin=admin,
            candidate_filter=lambda name: name.startswith(prefix) and is_permitted(
                name, disabled_tools=disabled, tool_policy=tool_policy, admin=admin),
            offline_mcp_limit=own_k, lexical_stem=True,
        )
        if own:
            found = own + [name for name in found if name not in own]
            found = found[:max(int(k or _DEFAULT_K), len(own))]
    tools = [catalog_entry(name, detail=mode) for name in found]
    payload: Dict[str, Any] = {
        "tools": tools,
        "promote": [t["name"] for t in tools],
        "detail": mode,
        "query": query,
    }
    if ambiguous:
        payload["ambiguous"] = ambiguous
        payload["hint"] = ("More than one permitted connector has that tool. Request one of the qualified choices explicitly: "
                           "`apps` says which app each one belongs to.")
    elif not tools:
        payload["hint"] = (
            "No matching tools. Try a shorter action phrase "
            '(e.g. "send email", "git commit", "list files").'
        )
    else:
        payload["hint"] = READY_HINT
    return payload


def execute_lookup(content: str, ctx: Optional[Mapping[str, Any]] = None) -> Tuple[str, Dict[str, Any]]:
    """Handler for the `lookup_tools` tool. Read-only catalog; no side effects."""
    ctx = ctx or {}
    raw = (content or "").strip()
    parsed: Any = {}
    if raw:
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            parsed = {"query": raw}
    if isinstance(parsed, str):
        parsed = {"query": parsed}
    if not isinstance(parsed, dict):
        return f"{LOOKUP_TOOL}: invalid", {
            "error": (
                f"{LOOKUP_TOOL} needs a JSON object with `query` (what you want to do) "
                "and/or `names` (exact tool names). Optional `detail`: catalog|schema."
            ),
            "exit_code": 1,
        }

    query = str(parsed.get("query") or parsed.get("q") or "").strip()
    names = parsed.get("names") or parsed.get("name") or []
    if isinstance(names, str):
        names = [names]
    if not isinstance(names, (list, tuple)):
        names = []
    detail = str(parsed.get("detail") or parsed.get("mode") or "").strip()
    if not detail and ctx.get("native_tools"):
        # Their definitions travel as native tools from the next round on: written here too, they would be paid twice.
        detail = _DETAIL_CATALOG
    try:
        k = int(parsed.get("k") or _DEFAULT_K)
    except (TypeError, ValueError):
        k = _DEFAULT_K

    category = str(parsed.get("category") or parsed.get("domain") or "").strip()
    wants_categories = bool(parsed.get("categories")) or (not query and not names and not category)

    admin = True
    try:
        from src.tool_security import owner_is_admin_or_single_user
        admin = bool(owner_is_admin_or_single_user(ctx.get("owner")))
    except Exception:
        admin = True

    # A model may include a guessed category alongside a concrete search.
    # Search intent wins: category labels are only for browsing, and a guess
    # such as "mcp" or "cookbook" must not hide matching MCP tools.
    if (category and not query and not names) or (wants_categories and not query and not names):
        payload = serve_categories(category=category, disabled=ctx.get("disabled_tools"), admin=admin,
                                   tool_policy=ctx.get("tool_policy"))
        if category:
            listed = ", ".join(payload.get("promote") or []) or "none"
            desc = f"{LOOKUP_TOOL}: {payload.get('category') or category}: {listed}"
        else:
            desc = f"{LOOKUP_TOOL}: {len(payload.get('categories') or [])} categories"
        return desc, {
            "output": json.dumps(payload, ensure_ascii=False, default=str),
            "exit_code": 0,
            LOOKUP_TOOL: payload,
            "promote": payload.get("promote") or [],
        }

    prefer_server = ""
    try:
        from src.hoard_copilot_turn import current_origin_server
        prefer_server = current_origin_server()
    except Exception:
        prefer_server = ""
    payload = serve(
        query=query,
        names=list(names),
        detail=detail,
        k=k,
        disabled=ctx.get("disabled_tools"),
        admin=admin,
        tool_policy=ctx.get("tool_policy"),
        category=category,
        prefer_server=prefer_server,
        in_hand=ctx.get("tools_in_hand") or (),
    )
    listed = ", ".join(payload.get("promote") or []) or "none"
    desc = f"{LOOKUP_TOOL}: {listed}"
    result = {
        "output": json.dumps(payload, ensure_ascii=False, default=str),
        "exit_code": 0,
        LOOKUP_TOOL: payload,
        "promote": payload.get("promote") or [],
    }
    return desc, result
