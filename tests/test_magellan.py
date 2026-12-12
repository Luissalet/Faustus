from services.search import family_search


def test_web_sources_and_missing_service():
    def ask(query,**kw):
        assert kw["limit"]==3
        assert kw["engines"] == ["magellan"]
        return {"via":"magellan","hits":[{"title":"Map","url":"https://example.org","engine":"a+b"}]}
    assert family_search.search("maps",3,ask)[0]["_engines"] == ["a","b"]
    assert family_search.search("maps",3,lambda *a,**kw: {}) == []


def test_keyless_search_and_fallback_order(monkeypatch):
    from services.search import core
    monkeypatch.setattr(core, "_get_search_settings", lambda: {})
    assert core._build_provider_chain("duckduckgo") == ["magellan", "duckduckgo"]
    assert core._build_provider_chain("searxng") == ["magellan", "searxng", "duckduckgo"]
    assert core._build_provider_chain("brave")[0] == "brave"
    monkeypatch.setattr(family_search, "search", lambda q, n: [{"title":q}])
    assert core._call_provider("magellan", "atlas", 1) == [{"title":"atlas"}]
    assert not core._call_provider("magellan", "latest news", 1)
