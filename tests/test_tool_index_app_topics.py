"""A request finds the app it is about, and inside it the tool."""
import numpy as np
import pytest

from src import app_topics, tool_index
from src.tool_index import BACKEND_MEMORY, DEFAULT_TOOL_EMBED_MODEL, ToolIndex

WORDS = ("juego", "partida", "factura", "plazo", "calendario", "pantalla")


def vector(text):
    row = np.array([1.0 if word in text.lower() else 0.0 for word in WORDS] + [0.05])
    return row / np.linalg.norm(row)


class Collection:
    def __init__(self, docs):
        self.docs = docs

    def query(self, query_embeddings, n_results, include=None, **_):
        order = sorted(self.docs, key=lambda n: -float(vector(self.docs[n]) @ query_embeddings[0]))[:n_results]
        return {"metadatas": [[{"tool_name": n} for n in order]],
                "distances": [[1.0 - float(vector(self.docs[n]) @ query_embeddings[0]) for n in order]]}


class Lane:
    name, model = "tools", DEFAULT_TOOL_EMBED_MODEL

    def __init__(self, docs):
        self.collection = Collection(docs)

    def encode(self, texts):
        return np.array([vector(t) for t in texts])

    def count(self):
        return len(self.collection.docs)


@pytest.fixture
def index(monkeypatch):
    docs = {"mcp__g1__gamer_log_session": "Record a play session", "mcp__g1__gamer_list": "List the library entries",
            "mcp__k1__deadlines_list": "Plazo de una factura", "manage_calendar": "Calendario",
            "mcp__v1__panel_list": "Pantalla"}
    monkeypatch.setattr(app_topics, "TOPICS", {"gamerhoard": ("un juego y su partida",), "kafka": ("factura y plazo",)})
    monkeypatch.setattr(app_topics, "OWN", ("mi calendario",))
    ix = ToolIndex.__new__(ToolIndex)
    ix._lanes = [Lane(docs)]
    ix._corpus = {"builtin": {}, "mcp": docs}
    ix._app_servers = {"gamerhoard": "g1", "kafka": "k1"}
    monkeypatch.setattr(ToolIndex, "backend", property(lambda self: BACKEND_MEMORY))
    return ix


def test_the_app_of_the_request_puts_its_tools_forward(index):
    names = index._with_app_picks("apunta la partida de este juego nuevo", ["mcp__v1__panel_list", "x"], 4)
    assert names[0].startswith("mcp__g1__") and "mcp__v1__panel_list" in names and len(names) == 4


def test_a_request_for_faustus_itself_or_about_nothing_is_left_alone(index):
    given = ["manage_calendar", "x"]
    assert index._with_app_picks("mira en el calendario de mañana temprano", given, 4) == given
    assert index._with_app_picks("cuéntame algo sobre volcanes activos", given, 4) == given


def test_a_filter_and_a_missing_app_are_respected(index):
    assert index._with_app_picks("apunta la partida de este juego nuevo", ["x", "y"], 4,
                                 candidate_filter=lambda n: not n.startswith("mcp__g1__")) == ["x", "y"]
    index._app_servers = {"kafka": "k1"}
    assert index._with_app_picks("apunta la partida de este juego nuevo", ["x", "y"], 4) == ["x", "y"]


def test_topics_name_real_apps():
    from src import plugins
    assert set(app_topics.TOPICS) - set(plugins.load_plugins()) <= {"magellan"}
    assert tool_index.APP_TOPIC_FLOOR


# -- the first tools of the apps a request is about ---------------------------------------------------------------------

@pytest.fixture
def kit(index, monkeypatch):
    index._corpus["mcp"].update({"mcp__h1__hub_find": "Things of every app", "mcp__h1__hub_convert": "Turn into",
                                 "mcp__family__proposal_open": "Open a proposal", "mcp__k1__docs_list": "Contratos y papeles archivados"})
    index._app_servers["hoardhub"] = "h1"
    monkeypatch.setattr(app_topics, "SHARED", {"convert": ("pantalla",), "propose": ("calendario pantalla",)})
    monkeypatch.setattr(app_topics, "FIRST", {"kafka": ("docs_list", "deadlines_list", "gone_tool"), "gamerhoard": ("gamer_list",),
                                              "convert": ("hub_convert",), "propose": ("proposal_open",)})
    return index


def test_the_apps_of_a_request_bring_their_first_tools_and_the_search_over_everything(kit):
    assert kit.app_kit("factura y plazo de enero") == ["mcp__h1__hub_find", "mcp__k1__docs_list", "mcp__k1__deadlines_list"]


def test_each_part_of_an_errand_brings_its_own_app(kit):
    names = kit.app_kit("mira la factura con su plazo final. Apunta tambien la partida del juego nuevo")
    assert names[0] == "mcp__h1__hub_find" and set(names[1:]) == {"mcp__k1__docs_list", "mcp__k1__deadlines_list", "mcp__g1__gamer_list"}


def test_the_words_of_an_app_find_it_when_its_subjects_do_not(kit, monkeypatch):
    monkeypatch.setattr(tool_index, "APP_WORDS_WEIGHT", 0.8)            # these toy vectors give no closeness at all
    assert "mcp__k1__docs_list" in kit.app_kit("busca los contratos archivados sobre papeles")
    assert kit._app_words("contratos archivados").keys() == {"k1"}


def test_words_that_only_one_app_uses_find_it_alone_and_say_where_what_any_app_does_is_asked(kit, monkeypatch):
    asked = "la pantalla de siempre con los papeles archivados"
    assert "mcp__k1__docs_list" in kit.app_kit(asked)
    monkeypatch.setattr(tool_index, "APP_WORDS_ALONE", 2.0)
    assert "mcp__k1__docs_list" in kit.app_kit(asked)                  # nothing says which app but its own words
    monkeypatch.setattr(tool_index, "APP_WORDS_HINT", 2.0)
    assert "mcp__k1__docs_list" not in kit.app_kit(asked)


def test_what_the_hub_does_for_any_app_comes_with_its_tools_and_faustus_itself_brings_nothing(kit):
    assert kit.app_kit("la pantalla de siempre otra vez") == ["mcp__h1__hub_find", "mcp__h1__hub_convert", "mcp__family__proposal_open"]
    assert kit.app_kit("mira en mi calendario cualquier cosa") == []
    assert kit.app_kit("factura y plazo de enero", candidate_filter=lambda name: name.endswith("docs_list")) == ["mcp__k1__docs_list"]


def test_every_first_tool_belongs_to_an_app_or_to_what_the_hub_does():
    assert set(app_topics.FIRST) <= set(app_topics.TOPICS) | set(app_topics.SHARED) and set(app_topics.SHARED) <= set(app_topics.FIRST)
    assert max(len(names) for names in app_topics.FIRST.values()) <= 6


def test_a_turn_about_the_apps_carries_how_to_work_with_them_and_the_others_do_not():
    from src import agent_loop
    rules = agent_loop._domain_rules_for_tools({"mcp__h1__hub_find", "ask_user"})
    assert len(rules) == 1 and rules[0].startswith("## The person's apps") and agent_loop._domain_rule_names_for_tools({"mcp__h1__hub_find"}) == ["family"]
    assert agent_loop._domain_rules_for_tools({"ask_user", "update_plan", "web_search_x"}) == []
