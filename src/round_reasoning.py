"""Per-round reasoning budget for agent turns.

Measured on the exam run of 26-09-2026 (local 27B, llama-server): every
round spent its whole 4096-token reasoning budget, at ~8.5 tokens/s, so a
round cost ~9 minutes and the prompt prefill only 25-50 s of that. Most of
those rounds were execution steps after the plan was already set ("fetch the
remaining coordinates, then compute"), where the model re-walked reasoning it
had written the round before (the newest round's reasoning stays in the
prompt).

``agent_followup_reasoning_budget`` caps the budget of those follow-up
rounds. The first round keeps the full budget, and so does any round that
follows a tool failure, a refusal or a harness note, because that is where
the model has something new to think about. 0 (the default) leaves every
round as it was; the value is meant to be set after an A/B on the eval
harness, not guessed.

``agent_followup_thinking`` goes one step further for the same rounds:
``off`` (the default since 15-12-2026) sends them with thinking off, ``full``
keeps it. Measured in the harness tournament of 15-12 on the shared DeepSeek
endpoint: a run that thought on every round wrote five times the output
tokens of harnesses that never think (10k against 2k on a thirty-document
task, 19 minutes against 2), with no better score, because a budget does not
bind on servers that ignore ``reasoning_budget``. The first round, any round
after trouble or a harness note, and every turn whose mode the person chose
keep thinking.

``auto`` (the default since 17-12-2026) decides per route: follow-up rounds
think when the prompt still carries the turn's earlier reasoning
(``src/turn_reasoning.py`` measures that on the server), and run without
thinking when it does not. The 15-12 measurement was taken with only the
newest round's reasoning in the prompt, so every thinking round re-derived the
turn from nothing. With the earlier reasoning kept, the same model writes one
line on a routine round and a long deliberation where a decision is made, and
those decisions are where the turns it was losing went wrong: on the tasks it
lost, every rule check had been made with no reasoning at all.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Mapping, Optional, Tuple

SETTING_KEY = "agent_followup_reasoning_budget"
THINKING_SETTING_KEY = "agent_followup_thinking"
THINKING_MODES = ("auto", "off", "full")
DEFAULT_THINKING_MODE = "auto"


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def tool_result_is_trouble(result: Any) -> bool:
    """A tool result the next round has to think about: an error, a non-zero
    exit, a refusal or an argument problem."""
    if not isinstance(result, Mapping):
        return False
    if result.get("blocked") or result.get("argument_errors"):
        return True
    if result.get("error"):
        return True
    if result.get("success") is False:
        return True
    code = result.get("exit_code")
    return isinstance(code, int) and not isinstance(code, bool) and code != 0


def followup_overrides(
    gen_overrides: Optional[Mapping[str, Any]],
    *,
    round_num: int,
    trouble: bool,
    pinned: bool,
    get_setting: Callable[[str, Any], Any],
    keeps_reasoning: bool = False,
) -> Tuple[Optional[Dict[str, Any]], Optional[int]]:
    """The overrides to send for this round and the budget applied (None when
    unchanged). Never mutates ``gen_overrides``; never raises a budget.

    ``keeps_reasoning``: the prompt this round is sent with still carries the
    reasoning of the turn's earlier rounds (measured or verified on the route).
    """
    if not isinstance(gen_overrides, Mapping) or not gen_overrides:
        return (dict(gen_overrides) if isinstance(gen_overrides, Mapping) else gen_overrides), None
    cap = _int(get_setting(SETTING_KEY, 0))
    if pinned or trouble or round_num <= 1:
        return dict(gen_overrides), None
    mode = followup_thinking_mode(get_setting)
    if mode == "auto":
        mode = "full" if keeps_reasoning else "off"
    if gen_overrides.get("think") is True and mode == "off":
        out = {k: v for k, v in gen_overrides.items() if k not in ("reasoning_budget", "reasoning_effort")}
        out["think"] = False
        return out, 0
    if cap <= 0:
        return dict(gen_overrides), None
    if gen_overrides.get("think") is not True:
        return dict(gen_overrides), None
    current = _int(gen_overrides.get("reasoning_budget"))
    if current and current <= cap:
        return dict(gen_overrides), None
    out = dict(gen_overrides)
    out["reasoning_budget"] = cap
    return out, cap


def followup_thinking_mode(get_setting: Callable[[str, Any], Any]) -> str:
    """``auto``, ``off`` or ``full``: whether routine follow-up rounds of a thinking turn think."""
    try:
        value = str(get_setting(THINKING_SETTING_KEY, DEFAULT_THINKING_MODE) or DEFAULT_THINKING_MODE).strip().lower()
    except Exception:  # noqa: BLE001 - settings unavailable
        return DEFAULT_THINKING_MODE
    return value if value in THINKING_MODES else DEFAULT_THINKING_MODE


def harness_note_pending(messages: Any) -> bool:
    """True when the harness added a note since the model's last message (a
    nudge, a verification result, a cut-off carry): that round has something
    new to weigh, so it keeps the full budget."""
    if not isinstance(messages, list):
        return False
    for msg in reversed(messages):
        if not isinstance(msg, Mapping):
            continue
        if msg.get("role") == "assistant":
            return False
        if msg.get("_harness_note") and not msg.get("_harness_note_light"):
            return True
    return False


def truncated_thinking_overrides(
    gen_overrides: Optional[Mapping[str, Any]], *, attempt: int,
    max_tokens: int, light_budget: int = 1024,
) -> Dict[str, Any]:
    """Recover a local thinking-only length stop inside existing retry limits.

    First keep low-effort reasoning with at least half the output budget left
    for the answer/tools. If that also gives no output, turn thinking off.
    Caller excludes explicit user choices and visible partial answers.
    """
    out = dict(gen_overrides or {})
    if attempt >= 2:
        out["think"] = False
        out.pop("reasoning_budget", None)
    else:
        cap = max(1, min(_int(light_budget) or 1024, (_int(max_tokens) or 2048) // 2))
        current = _int(out.get("reasoning_budget"))
        out.update(think=True, reasoning_effort="low", reasoning_budget=min(current, cap) if current > 0 else cap)
    return out
