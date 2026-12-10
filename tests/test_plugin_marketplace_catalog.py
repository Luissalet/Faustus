"""Versioned repository catalogue and shipped manifests; no clones or network."""
import json
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from src import plugin_marketplace, plugins

ROOT = Path(__file__).parents[1] / "plugins"
CATALOG = json.loads((ROOT / "marketplace.json").read_text(encoding="utf-8"))


def test_catalog_schema_unique_ids_and_public_clone_urls():
    assert CATALOG["schema"] == 1
    entries = CATALOG["plugins"]
    assert sorted(row["id"] for row in plugin_marketplace._catalog(ROOT.parent)) == sorted(entry["id"] for entry in entries)
    assert len({entry["id"] for entry in entries}) == len(entries)
    for entry in entries:
        assert set(entry) == {"id", "repository_url", "required"}
        assert type(entry["required"]) is bool
        url = urlsplit(entry["repository_url"])
        assert url.scheme == "https" and url.hostname == "github.com"
        assert url.username is None and url.password is None
        assert not url.query and not url.fragment
        assert url.path.endswith(".git") and len(url.path.strip("/").split("/")) == 2


def test_required_entry_is_the_repository_that_supplies_hoardlink_and_hub():
    required = [entry for entry in CATALOG["plugins"] if entry["required"]]
    assert required == [{"id": "hoardhub", "repository_url": "https://github.com/Luissalet/HoardLink.git", "required": True}]
    plugin = plugins.parse_manifest(json.loads((ROOT / "hoardhub" / "plugin.json").read_text(encoding="utf-8")))
    assert "HOARDLINK_DIR" in plugin.placeholders
    assert "hoard_link.hub" in plugin.launch_hint["argv"]


@pytest.mark.parametrize("entry", CATALOG["plugins"], ids=lambda entry: entry["id"])
def test_each_catalog_entry_has_a_real_valid_shipped_manifest(entry):
    manifest = ROOT / entry["id"] / "plugin.json"
    parsed = plugins.parse_manifest(json.loads(manifest.read_text(encoding="utf-8")), path=str(manifest))
    assert parsed.id == entry["id"]


def test_new_manifests_load_via_real_loader_without_user_data(tmp_path, monkeypatch):
    monkeypatch.setattr(plugins, "builtin_dir", lambda: str(ROOT))
    monkeypatch.setattr(plugins, "user_dir", lambda: str(tmp_path / "empty-user-plugins"))
    loaded = plugins.load_all()
    assert loaded.errors == [] and loaded.shadowed == []
    assert {entry["id"] for entry in CATALOG["plugins"]} <= set(loaded.plugins)


def test_verified_home_and_story_repositories_are_optional_catalog_entries():
    entries = {entry["id"]: entry for entry in CATALOG["plugins"]}
    assert entries["homehoard"] == {"id": "homehoard",
        "repository_url": "https://github.com/Luissalet/HomeHoard.git", "required": False}
    assert entries["scheherazade"] == {"id": "scheherazade",
        "repository_url": "https://github.com/Luissalet/ScheherazadesHoard.git", "required": False}
    assert entries["tantalus"] == {"id": "tantalus",
        "repository_url": "https://github.com/Luissalet/TantalusHoard.git", "required": False}
    assert entries["phileas"] == {"id": "phileas",
        "repository_url": "https://github.com/Luissalet/PhileasHoard.git", "required": False}


def test_independent_watch_and_book_repositories_are_excluded():
    entries = CATALOG["plugins"]
    independent = {"watch", "watchhoard", "book", "bookhoard", "mybookhoard"}
    assert independent.isdisjoint({entry["id"].casefold() for entry in entries})
    repository_names = {urlsplit(entry["repository_url"]).path.rsplit("/", 1)[-1]
        .removesuffix(".git").casefold() for entry in entries}
    assert independent.isdisjoint(repository_names)


def test_cookhoard_is_a_real_app_with_a_stdio_bridge():
    # CookHoard 0.2 ships its own local app (port 5210) and keeps the stdio bridge Faustus starts.
    raw = json.loads((ROOT / "cookhoard" / "plugin.json").read_text(encoding="utf-8"))
    plugin = plugins.parse_manifest(raw)
    assert plugin.app_url_default == "http://127.0.0.1:5210" and plugin.health_path == "/api/health"
    assert plugin.launch_hint and plugin.transport == "stdio" and plugin.command == "node"
    assert plugin.args[0].endswith("apps/mcp/bootstrap.mjs")


def test_gamerhoard_is_a_real_app_with_a_stdio_bridge():
    # GamerHoard ships its own local web app (port 5207) and keeps the stdio bridge over its library file.
    raw = json.loads((ROOT / "gamerhoard" / "plugin.json").read_text(encoding="utf-8"))
    plugin = plugins.parse_manifest(raw)
    assert plugin.app_url_default == "http://127.0.0.1:5207" and plugin.health_path == "/api/health"
    assert plugin.identify.get("service") == ["gamerhoard"] and plugin.launch_hint
    assert plugin.transport == "stdio" and plugin.command == "node"
    assert plugin.args[0].endswith("mcp/server.mjs")
