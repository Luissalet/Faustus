"""The Hoard apps that ship as plugins.

Each is a standalone application with its own repository; what ships here is
Faustus's side of the contract, copied from the manifests the apps carry
(`scripts/sync_family_plugins.py`): the app's `faustus-plugin.json`, and one
`compatibility/<id>/faustus-plugin.json` per app it absorbed. These tests pin
what makes each one usable without hand configuration: it loads, a scan can
recognise it, it can be started from a profile, its MCP bridge is declared,
and a person can name it in a sentence.
"""
from __future__ import annotations

import json

import pytest

from src import plugins

#: Members with a server of their own (a sample across the port range; the
#: full list is whatever the apps declare).
FAMILY = {
    # id: (service in /api/health, default port, first word a person would say)
    "ledger": ("ledgers-hoard", 5180, "ledger"),
    "links": ("links-hoard", 5181, "links"),
    "people": ("peoples-hoard", 5182, "people"),
    "vulcan": ("vulcan-hoard", 5186, "vulcan"),
    "hypatia": ("hypatia-hoard", 5187, "hypatia"),
    "nightingale": ("nightingale-hoard", 5189, "nightingale"),
    "vitruvius": ("vitruvius-hoard", 5191, "vitruvius"),
    "cicero": ("cicero-hoard", 5194, "cicero"),
    "kafka": ("kafka-hoard", 5200, "kafka"),
    "pygmalion": ("pygmalion-hoard", 5202, "pygmalion"),
    "atlas": ("atlas-hoard", 5203, "atlas"),
    "prometheus": ("prometheus-hoard", 5205, "prometheus"),
    "coase": ("coases-hoard", 5219, "coase"),
    "talos": ("talos-hoard", 5220, "talos"),
    "hermes": ("hermes-hoard", 5221, "hermes"),
    "baird": ("bairds-hoard", 5232, "baird"),
    "darwin": ("darwins-hoard", 5233, "darwin"),
    "mopple": ("mopple-hoard", 5255, "mopple"),
}


#: Hoards folded into another app. Their plugin is the owner's compatibility
#: identity (same id, so existing connectors and names keep working): it
#: starts the owner's bridge, lives under the owner's address and has no
#: server of its own to launch.
ABSORBED = {
    # id: (owner id, first word a person would say)
    "tantalus": ("hermes", "tantalus"),
    "phileas": ("hermes", "phileas"),
    "argus": ("talos", "argus"),
    "echo": ("talos", "echo"),
    "funes": ("talos", "funes"),
    "cassandra": ("talos", "cassandra"),
    "galton": ("pygmalion", "galton"),
    "laplace": ("nightingale", "laplace"),
    "midas": ("coase", "midas"),
    "babel": ("vitruvius", "babel"),
    "lumiere": ("prospero", "lumiere"),
    "borges": ("writer", "borges"),
    "scheherazade": ("writer", "scheherazade"),
    "heron": ("vulcan", "heron"),
}


def _family(pid):
    plugin = plugins.get(pid)
    with open(plugin.path, encoding="utf-8-sig") as fh:
        return plugin, json.load(fh).get("x-family") or {}


def test_the_family_ships_and_loads_clean():
    loaded = plugins.load_all()
    assert loaded.errors == [], loaded.errors
    assert set(FAMILY) | set(ABSORBED) <= set(loaded.plugins)
    assert "scribe" not in loaded.plugins


@pytest.mark.parametrize("pid", sorted(FAMILY))
def test_each_member_is_recognisable_startable_and_bridged(pid):
    service, port, _word = FAMILY[pid]
    plugin = plugins.get(pid)
    assert plugin is not None
    assert service in plugin.identify.get("service", []), plugin.identify
    assert plugin.defaults.get("APP_URL") == f"http://127.0.0.1:{port}"
    assert plugin.ui_url in ("{APP_URL}", "{APP_URL}/"), "every Hoard app is a page, not a bare API"
    assert plugin.launch_hint and plugin.launch_hint.get("readiness"), "no profile can be offered without a launch hint"
    assert plugin.command and plugin.args, "the MCP bridge is what lends the tools"
    assert plugin.purpose, "plugins_list shows the purpose; an empty one leaves the model guessing"


@pytest.mark.parametrize("pid", sorted(ABSORBED))
def test_an_absorbed_member_is_bridged_through_its_owner(pid):
    owner, _word = ABSORBED[pid]
    plugin, family = _family(pid)
    assert family["absorbed_by"]["id"] == owner
    assert plugins.get(owner) is not None, "the owner ships too"
    owner_dir = plugin.placeholders[0]
    assert owner_dir.endswith("_DIR")
    assert owner_dir not in plugin.defaults, "the owner's folder is a value, never a guess"
    assert "COMPAT_DIR" not in plugin.placeholders
    assert not plugin.launch_hint, "an absorbed Hoard has no server of its own to start"
    assert plugin.command and plugin.args
    assert plugin.purpose


def test_the_standalone_ports_do_not_collide():
    """Two apps with servers of their own never share an address. A
    compatibility identity lives under its owner's address on purpose."""
    urls = {}
    for pid, plugin in plugins.load_plugins().items():
        url = plugin.defaults.get("APP_URL")
        if not url or "absorbed_by" in _family(pid)[1]:
            continue
        assert url not in urls, f"{pid} and {urls[url]} share {url}"
        urls[url] = pid


@pytest.mark.parametrize("pid", sorted(set(FAMILY) | set(ABSORBED)))
def test_a_person_can_name_each_member(pid):
    word = FAMILY[pid][2] if pid in FAMILY else ABSORBED[pid][1]
    named = {p.id for p in plugins.named_in(f"abre {word} y dime si responde")}
    assert pid in named


def test_midas_lives_in_coase_and_is_not_in_the_public_catalogue():
    from pathlib import Path

    plugin, family = _family("midas")
    assert family["absorbed_by"] == {"id": "coase", "module": "markets", "standalone": False,
                                     "repository": "https://github.com/Luissalet/CoasesHoard"}
    assert plugin.placeholders[0] == "COASE_DIR"
    catalog = json.loads((Path(__file__).parents[1] / "plugins" / "marketplace.json").read_text(encoding="utf-8"))
    assert "midas" not in {entry["id"] for entry in catalog["plugins"]}
