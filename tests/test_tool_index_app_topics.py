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
