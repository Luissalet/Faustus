from services.search import family_search


def test_web_sources_and_missing_service():
    def ask(query,**kw):
        assert kw["limit"]==3
        assert kw["engines"] == ["magellan"]
        return {"via":"magellan","hits":[{"title":"Map","url":"https://example.org","engine":"a+b"}]}
    assert family_search.search("maps",3,ask)[0]["_engines"] == ["a","b"]
    assert family_search.search("maps",3,lambda *a,**kw: {}) == []
