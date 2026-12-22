"""Spanish, synthetic cross-session evidence probes inspired by LoCoMo.

No transcript extraction, question answering or date parsing is scored. Every
probe is one ordinary search, with a fixed clock and an explicit as_of date.
Run in a separate interpreter: the recall fixture replaces process globals.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple

from src.process_hidden import run_hidden


class Fact(NamedTuple):
    session: str
    text: str
    until: str = ""


SESSIONS = {
    "S1": "2025-11-18", "S2": "2025-11-27", "S3": "2025-12-05",
    "S4": "2025-12-12", "S5": "2025-12-20", "S6": "2026-01-03",
}
FACTS = {
    "obra": Fact("S1", "La obra elegida para el estreno del taller de teatro es La isla de cristal."),
    "preferencia": Fact("S1", "Para los avisos del taller de teatro prefiero el correo.", "2025-12-19"),
    "concierto": Fact("S1", "El concierto del coro será en el auditorio Azul."),
    "sala": Fact("S2", "Reservamos la sala Olmo para el estreno de La isla de cristal."),
    "reparto": Fact("S2", "Clara dirige el reparto de La isla de cristal."),
    "ensayo": Fact("S2", "El primer ensayo del taller de teatro será en la biblioteca."),
    "acceso": Fact("S3", "La entrada accesible a la sala Olmo está en la calle del Río."),
    "cartel": Fact("S3", "El cartel del estreno lo imprime el taller de serigrafía."),
    "luces": Fact("S3", "Nora prepara las luces de la sala Olmo."),
    "estreno": Fact("S4", "El estreno de La isla de cristal será el 24 de enero a las siete."),
    "turno": Fact("S4", "Clara recoge las llaves de la sala Olmo por la mañana.", "2026-01-02"),
    "aviso": Fact("S5", "Para los avisos del taller de teatro ahora prefiero un mensaje de texto."),
    "acceso_coro": Fact("S5", "La entrada accesible al auditorio Azul está en la calle del Sol."),
    "relevo": Fact("S6", "Nora recoge las llaves de la sala Olmo por la tarde."),
    "ensayo_coro": Fact("S6", "El coro ensaya en la biblioteca por la tarde."),
}


class Probe(NamedTuple):
    key: str
    as_of: str
    query: str
    expected: tuple[str, ...]


PROBES = (
    Probe("antes", "2025-12-19", "¿Cómo prefiero recibir los avisos del taller de teatro?", ("preferencia",)),
    Probe("ahora", "2025-12-20", "¿Cómo prefiero recibir los avisos del taller de teatro?", ("aviso",)),
    Probe("sesiones", "2025-11-30", "¿Qué obra estrena el taller de teatro y dónde es el primer ensayo?",
          ("obra", "ensayo")),
    Probe("agenda", "2025-12-15", "¿Dónde y cuándo será el estreno de La isla de cristal?",
          ("sala", "estreno")),
    Probe("acceso", "2025-12-18", "¿En qué calle está la entrada accesible a la sala del estreno de La isla de cristal?",
          ("sala", "acceso")),
    Probe("itinerario", "2026-01-10", "¿Por dónde se entra con silla de ruedas al estreno del taller de teatro?",
          ("obra", "sala", "acceso")),
    Probe("llaves_antes", "2026-01-02", "¿Quién recoge las llaves de la sala para La isla de cristal y en qué turno?",
          ("sala", "turno")),
    Probe("llaves_ahora", "2026-01-03", "¿Quién recoge las llaves de la sala para La isla de cristal y en qué turno?",
          ("sala", "relevo")),
)


def _at(day: str) -> datetime:
    return datetime.fromisoformat(day).replace(hour=12, tzinfo=timezone.utc)


def _score_case(probe: Probe, ranked: list[str], cuts: list[int]) -> dict:
    # Check the whole returned list even when the visible cutoff is smaller.
    forbidden = {key for key, fact in FACTS.items() if SESSIONS[fact.session] > probe.as_of
                 or (fact.until and fact.until < probe.as_of)}
    return {
        **probe._asdict(), "ranked": ranked[:max(cuts)],
        "leaks": [key for key in ranked if key in forbidden],
        "missing": {str(k): [key for key in probe.expected if key not in ranked[:k]] for k in cuts},
    }


def _evaluate(cuts: list[int]) -> dict:
    from src import memory_engine
    from src.bench.memory_recall import ANCHOR, _deterministic_ids, _isolated_engine

    evidence = {}
    cases = []
    with _isolated_engine():
        keys = {}
        with _deterministic_ids():
            for key, fact in FACTS.items():
                date = SESSIONS[fact.session]
                item = memory_engine.add_item(
                    fact.text, owner="demo", project="teatro", now=_at(date),
                    valid_from=_at(date).isoformat(),
                    valid_until=_at(fact.until).isoformat() if fact.until else None,
                    evidence=[{"kind": "chat", "session_id": fact.session, "ref": key}],
                )
                keys[item["id"]] = key
                evidence[key] = {"session": item["evidence"][0]["session_id"], "date": date,
                                 "until": fact.until, "text": item["text"]}

        for probe in PROBES:
            hits = memory_engine.search(probe.query, owner="demo", project="teatro", k=len(FACTS),
                                        now=ANCHOR, as_of=_at(probe.as_of), touch_hits=False)
            cases.append(_score_case(probe, [keys[hit["id"]] for hit in hits], cuts))

    return {
        "suite": "memory_sessions_es_v1", "embedder": "hash_fallback",
        "scope": "Synthetic evidence retrieval only. Explicit dates, one search, no generated answers.",
        "clock": ANCHOR.isoformat(), "evidence": evidence, "cases": cases,
        "leaks": sum(len(case["leaks"]) for case in cases),
        "complete": {str(k): sum(not case["missing"][str(k)] and not case["leaks"] for case in cases)
                     for k in cuts},
    }


def run_sessions(k_values=(1, 3, 5)) -> dict:
    """Run the same bounded worker for CLI, Studio and the memory MCP server."""
    cuts = sorted({int(k) for k in k_values})
    if not cuts or cuts[0] < 1 or cuts[-1] > len(FACTS):
        raise ValueError(f"Choose at least one cutoff between 1 and {len(FACTS)}")
    if getattr(sys, "frozen", False):
        raise RuntimeError("The memory benchmark requires a Python installation of Faustus.")
    try:
        # Isolate settings and journal before the worker imports the engine.
        # The parent also owns the temp tree when a worker exceeds its timeout.
        with tempfile.TemporaryDirectory(prefix="faustus_sessions_") as folder:
            result = run_hidden(
                [sys.executable, "-B", "-X", "utf8", "-c",
                 "from src.bench.memory_sessions import _worker; _worker()", *map(str, cuts)],
                env={**os.environ, "ODYSSEUS_DATA_DIR": folder, "TEMP": folder,
                     "TMP": folder, "TMPDIR": folder},
                cwd=Path(__file__).resolve().parents[2], timeout=30, check=True,
                stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8",
            )
        return json.loads(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise RuntimeError("The isolated memory benchmark failed or timed out.") from exc


def _worker() -> None:
    print(json.dumps(_evaluate([int(k) for k in sys.argv[1:]])))
