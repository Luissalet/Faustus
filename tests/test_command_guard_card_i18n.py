"""Exercise the Studio approval copy with the backend's actual guard messages."""
import json
from pathlib import Path
import shutil
import subprocess

import pytest

from src import command_guard
from src.tool_approvals import _approval_card_question
from src.tool_capabilities import GUARD_FAILURE_DENIAL

ROOT = Path(__file__).resolve().parents[1]
CHECK = ROOT / "studio/checks/command-guard-i18n.check.mjs"


def test_command_guard_cards_cover_both_languages(monkeypatch):
    if not shutil.which("node") or not (ROOT / "node_modules/esbuild/lib/main.js").is_file():
        pytest.skip("node and esbuild required")

    def card(denial):
        assert denial
        return {
            "question": _approval_card_question(denial, "preview {rule} — sample"),
            "description": denial,
        }

    # No real commands, files or stored bypasses are used. For the display
    # contract, exercise CAUTION rules too, although enforcement only puts
    # DANGEROUS and CRITICAL matches on an approval card.
    monkeypatch.setattr(command_guard, "is_allowlisted", lambda _command: None)
    monkeypatch.setattr(command_guard, "consume_one_shot", lambda _command: False)
    monkeypatch.setattr(command_guard, "append_receipt", lambda **_kwargs: None)
    with monkeypatch.context() as classify:
        classify.setattr(command_guard, "tier_at_least", lambda *_args: True)
        rules = []
        for pack, pack_rules in command_guard._PACKS.items():
            for rule, tier, _pattern in pack_rules:
                decision = command_guard.GuardDecision(tier, rule, pack, "fragment {tier}")
                classify.setattr(command_guard, "classify_tool", lambda *_args, **_kwargs: decision)
                denial = command_guard.gate_check("bash", "fixture", mode="enforce")["denial"]
                rules.append({"rule": decision.rule_id, "tier": tier, **card(denial)})

    degraded = [
        card(command_guard._degraded_denial("python", command_guard._degraded_reason_text(code)))
        for code in ("budget", "error", "")
    ]
    degraded.extend([
        card(command_guard._degraded_denial("python", "the guard itself failed")),
        card(GUARD_FAILURE_DENIAL),
    ])
    completed = subprocess.run(
        ["node", str(CHECK)],
        cwd=ROOT,
        input=json.dumps({"rules": rules, "degraded": degraded}),
        encoding="utf-8",
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert f"{len(rules)} rules and {len(degraded)} degraded cases in both languages" in completed.stdout
